"""Opt-in, signed, content-addressed community skill registry for Skills Hub."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from agent.httpx_clients import build_httpx_client
from hermes_cli import config as cli_config
from hermes_cli.auth import _file_lock
from hermes_cli.config_backend import CONFIG_MUTATION_LOCK, ConfigBackendUnavailable
from hermes_cli.skills_config import get_disabled_skills, save_disabled_skills
from tools.skills_hub_models import (
    SkillBundle, SkillMeta, SkillSource, _matches_query, _validate_bundle_rel_path, hub,
)
from utils.files import atomic_json_write

logger = logging.getLogger(__name__)
_PREFIX = "HERMES_CN_SKILLS_REGISTRY_"
_SOURCE = "cn-registry"
_ID = re.compile(r"cn/([a-z0-9][a-z0-9._-]*)")
_SHA = re.compile(r"[0-9a-f]{64}")
_MAX_FILE = 256 * 1024
_TARGET_LIMITS = {"index": 16 * 1024 * 1024, "revoked": 4 * 1024 * 1024}
_LOCK = threading.local()
_BAD_DATA = (ValueError, TypeError, KeyError, RecursionError, InvalidSignature, UnsupportedAlgorithm)


class RegistryError(ValueError):
    """An install refusal that can be shown to the user."""


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _public_key(value: str) -> Ed25519PublicKey:
    _require(isinstance(value, str), "Invalid public key")
    if value.startswith("-----BEGIN PUBLIC KEY-----"):
        key = serialization.load_pem_public_key(value.encode("ascii"))
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError("Expected Ed25519 SPKI")
        return key
    return Ed25519PublicKey.from_public_bytes(base64.b64decode(value, validate=True))


def _base_url(value: str) -> str:
    if not isinstance(value, str) or re.search(r"[\s\\?#\x00-\x1f\x7f-\x9f]", value):
        return ""
    try:
        url = urlsplit(value)
        if not url.hostname or url.username is not None or url.port == 0:
            return ""
        if url.scheme == "https" or (url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"}):
            return str(httpx.URL(value)).rstrip("/")
    except (ValueError, httpx.InvalidURL):
        return ""
    return ""


@dataclass(frozen=True)
class _Config:
    enabled: bool = False
    urls: tuple[str, ...] = ()
    key: Ed25519PublicKey | None = None

    @classmethod
    def load(cls) -> _Config:
        try:
            skills = cli_config.load_config().get("skills")
        except (ConfigBackendUnavailable, OSError, ValueError):
            return cls()
        raw = skills.get("cn_registry") if isinstance(skills, dict) else None
        cfg = raw if isinstance(raw, dict) else {}
        enabled = os.getenv(_PREFIX + "ENABLED")
        if not (enabled.lower() in {"1", "true"} if enabled is not None else cfg.get("enabled") is True):
            return cls()
        primary = _base_url(os.getenv(_PREFIX + "URL", cfg.get("url", "")))
        if not primary:
            return cls(enabled=True)
        try:
            key = _public_key(os.getenv(_PREFIX + "ROOT_KEY", cfg.get("root_public_key", "")))
        except (ValueError, UnsupportedAlgorithm):
            return cls(enabled=True)
        mirrors = cfg.get("mirrors", [])
        if _PREFIX + "MIRRORS" in os.environ:
            mirrors = [v.strip() for v in os.environ[_PREFIX + "MIRRORS"].split(",")]
        urls = [primary]
        if isinstance(mirrors, list):
            urls.extend(url for value in mirrors if (url := _base_url(value)))
        return cls(True, tuple(dict.fromkeys(urls)), key)


def _reject_number(value: str) -> None:
    raise ValueError("Only safe integers are supported")


def _unique(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        _require(key not in result, "Duplicate JSON key")
        result[key] = value
    return result


def _decode(raw: bytes) -> dict:
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                     parse_float=_reject_number, parse_constant=_reject_number)
    _require(isinstance(doc, dict), "Expected JSON object")
    return doc


def _canonical(value: Any) -> bytes:
    """The publisher's JCS subset. Check nested keys, including delegations and targets."""
    def check(item: Any) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                _require(key.isascii(), "Non-ASCII envelope key")
                check(child)
        elif isinstance(item, list):
            for child in item:
                check(child)
        elif type(item) is int:
            _require(abs(item) < 2**53, "Unsafe integer")

    check(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _timestamp(value: str) -> int:
    _require(bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value)),
             "Expected UTC timestamp")
    return int(datetime.fromisoformat(value).timestamp())


def _schema(doc: dict) -> None:
    _require(isinstance(doc, dict) and type(doc.get("schema")) is int and doc["schema"] == 1, "Invalid schema")


def _verify(doc: dict, key: Ed25519PublicKey, days: int, cached: bool) -> int:
    _schema(doc)
    _require(type(doc["revision"]) is int and doc["revision"] > 0, "Invalid revision")
    _require(isinstance(doc["key_id"], str) and bool(doc["key_id"]), "Invalid key ID")
    payload = {k: v for k, v in doc.items() if k != "signature"}
    key.verify(base64.b64decode(doc["signature"], validate=True), _canonical(payload))
    issued, expires = _timestamp(doc["issued_at"]), _timestamp(doc["expires"])
    _require(0 < expires - issued <= days * 86400 and issued <= time.time(), "Invalid validity period")
    if not cached and time.time() >= expires:
        raise RegistryError("Registry metadata expired. Refusing installation or update.")
    return expires


def _accept(state: dict, name: str, doc: dict) -> None:
    """Advance each signed floor independently, even if the next download fails."""
    floor = name + "_revision"
    previous = state.get(floor, 0)
    _require(type(previous) is int and doc["revision"] >= previous, "Registry rollback")
    if doc["revision"] == previous:
        _require(_canonical(doc) == _canonical(state[name]), "Reused registry revision")
    else:
        state[floor], state[name] = doc["revision"], doc
        if name == "snapshot":
            for key in ("index", "revoked", "etag", "etag_url"):
                state.pop(key, None)


def _root(state: dict, doc: dict, key: Ed25519PublicKey, *, cached: bool) -> tuple[str, Ed25519PublicKey, int]:
    expiry = _verify(doc, key, 365, cached)
    delegate = doc["delegations"]["skills"]
    key_id = delegate["key_id"]
    _require(isinstance(key_id, str) and bool(key_id), "Invalid skills delegation")
    signer = Ed25519PublicKey.from_public_bytes(base64.b64decode(delegate["public_key"], validate=True))
    if "config" in doc["delegations"]:
        other = doc["delegations"]["config"]
        _require(other["public_key"] != delegate["public_key"], "Shared signing key")
    _accept(state, "root", doc)
    return key_id, signer, expiry


def _descriptor(item: dict, limit: int) -> tuple[str, int]:
    sha, size = item["sha256"], item["bytes"]
    _require(bool(_SHA.fullmatch(sha)), "Invalid SHA-256")
    _require(type(size) is int and 0 <= size <= limit, "Invalid file size")
    return sha, size


def _snapshot(state: dict, doc: dict, delegate: tuple[str, Ed25519PublicKey, int], *, cached: bool) -> int:
    key_id, signer, root_expiry = delegate
    expiry = _verify(doc, signer, 7, cached)
    _require(doc["key_id"] == key_id and doc["root"] == "skills", "Wrong snapshot signer or tree")
    _require(isinstance(doc["targets"], dict) and doc["targets"].keys() == _TARGET_LIMITS.keys(),
             "Missing index or revocation list")
    for name, limit in _TARGET_LIMITS.items():
        item = doc["targets"][name]
        sha, _ = _descriptor(item, limit)
        _require(item["path"] == f"/skills/v1/{name}/{sha}.json", "Non-canonical target path")
    _accept(state, "snapshot", doc)
    return min(expiry, root_expiry)


def _check_bytes(raw: bytes, item: dict) -> None:
    _require(len(raw) == item["bytes"] and hashlib.sha256(raw).hexdigest() == item["sha256"],
             "Registry length or SHA-256 mismatch")


def _entries(raw: bytes, target: dict) -> list[dict]:
    _check_bytes(raw, target)
    doc = _decode(raw)
    _schema(doc)
    _require(isinstance(doc["entries"], list), "Invalid entries")
    return doc["entries"]


def _revocations(rows: list[dict]) -> list[dict]:
    for row in rows:
        _require(bool(_ID.fullmatch(row["identifier"])), "Invalid revoked identifier")
        _require(row["content_hash"] == "*" or bool(_SHA.fullmatch(row["content_hash"])), "Invalid content hash")
        _require(row["action"] in {"warn", "disable"}, "Invalid revocation action")
        _require(isinstance(row["reason_zh"], str) and bool(row["reason_zh"].strip()), "Missing revocation reason")
        _require(isinstance(row.get("version", ""), str), "Invalid revocation version")
        _timestamp(row["issued_at"])
    return rows


@dataclass(frozen=True)
class _Catalog:
    entries: dict[str, dict]
    revoked: list[dict]
    expires: int

    @property
    def stale_expired(self) -> bool:
        return time.time() >= self.expires

    def matches(self, identifier: str, digest: str) -> list[dict]:
        return [r for r in self.revoked
                if r["identifier"] == identifier and r["content_hash"] in ("*", digest)]

    def meta(self, row: dict) -> SkillMeta:
        fields = ("title_zh", "summary_zh", "category", "version", "license", "content_hash")
        extra = {key: row.get(key, "") for key in fields}
        extra.update(bundled=row.get("bundled", False), stale_expired=self.stale_expired)
        return SkillMeta(name=row["name"], description=row.get("description") or extra["summary_zh"],
                         source=_SOURCE, identifier=row["identifier"], trust_level="trusted",
                         tags=row.get("tags", []), extra=extra)


def _catalog(state: dict, index: bytes, revoked: bytes, expires: int) -> _Catalog:
    targets = state["snapshot"]["targets"]
    deny = _revocations(_entries(revoked, targets["revoked"]))
    entries = {}
    for row in _entries(index, targets["index"]):
        ident = row["identifier"]
        match = _ID.fullmatch(ident)
        _require(match is not None and row["name"] == match[1] and ident not in entries, "Invalid or duplicate skill")
        _require(bool(_SHA.fullmatch(row["content_hash"])), "Missing skill content hash")
        text_fields = ("title_zh", "summary_zh", "category", "description", "version", "license")
        _require(all(isinstance(row.get(k, ""), str) for k in text_fields), "Invalid skill metadata")
        _require(isinstance(row.get("bundled", False), bool), "Invalid bundled flag")
        tags = row.get("tags", [])
        _require(isinstance(tags, list) and all(isinstance(tag, str) for tag in tags), "Invalid tags")
        entries[ident] = row
    return _Catalog(entries, deny, expires)


def _manifest(row: dict) -> list[dict]:
    """Validate the whole file plan before requesting the first blob."""
    files = row["files"]
    _require(isinstance(files, list) and bool(files), "Empty skill")
    plan, names, directories = [], set(), set()
    total = 0
    for item in files:
        path = item["path"]
        _require(_validate_bundle_rel_path(path) == path and not re.search(r"[\\:\x00-\x1f\x7f-\x9f]", path),
                 "Invalid registry file path")
        parts = unicodedata.normalize("NFC", path).casefold().split("/")
        _require(all(part.rstrip(". ") == part for part in parts), "Ambiguous registry path")
        name = "/".join(parts)
        _require(name not in names and name not in directories, "Registry path collision")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            _require(parent not in names, "Registry path collision")
            directories.add(parent)
        names.add(name)
        sha, size = _descriptor(item, _MAX_FILE)
        total += size
        _require(total <= 2 * _MAX_FILE, "Skill exceeds 512 KiB")
        plan.append({"bytes": size, "path": path, "sha256": sha})
    _require(any(item["path"] == "SKILL.md" for item in plan), "Missing SKILL.md")
    plan.sort(key=lambda item: item["path"])
    _require(hashlib.sha256(_canonical(plan)).hexdigest() == row["content_hash"], "Skill content hash mismatch")
    return plan


@dataclass(frozen=True)
class _Download:
    data: bytes
    etag: str = ""
    not_modified: bool = False


def _get(client: httpx.Client, url: str, limit: int, etag: str = "") -> _Download:
    headers = {"If-None-Match": etag} if etag else {}
    with client.stream("GET", url, headers=headers, follow_redirects=False) as response:
        if etag and response.status_code == 304:
            return _Download(b"", etag, not_modified=True)
        _require(response.status_code == 200, f"Unexpected registry status {response.status_code}")
        data = bytearray()
        for chunk in response.iter_bytes(chunk_size=65536):
            _require(len(data) + len(chunk) <= limit, "Oversized registry response")
            data.extend(chunk)
        return _Download(bytes(data), response.headers.get("etag", ""))


def _refresh(client: httpx.Client, url: str, state: dict, key: Ed25519PublicKey) -> _Catalog:
    root = _get(client, url + "/keys/v1/root.json", 64 * 1024)
    delegate = _root(state, _decode(root.data), key, cached=False)
    etag = state.get("etag", "") if url == state.get("etag_url") else ""
    response = _get(client, url + "/skills/v1/snapshot.json", 1024 * 1024, etag)
    doc = state["snapshot"] if response.not_modified else _decode(response.data)
    expires = _snapshot(state, doc, delegate, cached=False)
    if response.not_modified:
        # 304 confirms freshness only. Both the signing delegation and the exact
        # target bytes still have to verify under the newly fetched root.
        return _cached_targets(state, expires)
    data = {}
    for name, item in doc["targets"].items():
        data[name] = _get(client, url + item["path"], item["bytes"]).data
    catalog = _catalog(state, data["index"], data["revoked"], expires)
    # Decoding then re-serializing a target could change whitespace and invalidate its digest.
    state.update(index=data["index"].decode("utf-8"), revoked=data["revoked"].decode("utf-8"),
                 etag=response.etag, etag_url=url)
    return catalog


def _cached_targets(state: dict, expires: int) -> _Catalog:
    _require(all(isinstance(state[k], str) for k in _TARGET_LIMITS), "Invalid cached targets")
    return _catalog(state, state["index"].encode("utf-8"), state["revoked"].encode("utf-8"), expires)


def _cached_catalog(state: dict, key: Ed25519PublicKey) -> _Catalog | None:
    try:
        delegate = _root(state, state["root"], key, cached=True)
        expires = _snapshot(state, state["snapshot"], delegate, cached=True)
        return _cached_targets(state, expires)
    except _BAD_DATA:
        return None


class _Revoked(RegistryError):
    pass


def _bundle(client: httpx.Client, url: str, catalog: _Catalog, identifier: str) -> SkillBundle | None:
    if catalog.stale_expired:
        raise RegistryError("Registry metadata expired. Refusing installation or update.")
    row = catalog.entries.get(identifier)
    if row is None:
        return None
    for rule in catalog.matches(identifier, row["content_hash"]):
        if rule["action"] == "disable":
            raise _Revoked(f"{identifier} disabled: {rule['reason_zh']}")
    files: dict[str, str | bytes] = {}
    for item in _manifest(row):
        raw = _get(client, url + "/skills/v1/blobs/sha256/" + item["sha256"], item["bytes"]).data
        _check_bytes(raw, item)
        files[item["path"]] = raw
    if catalog.stale_expired:
        raise RegistryError("Registry metadata expired during download. Refusing installation or update.")
    return SkillBundle(name=row["name"], files=files, source=_SOURCE, identifier=identifier,
                       trust_level="trusted", metadata=catalog.meta(row).extra)


def _ready(state: dict, urls: tuple[str, ...]) -> list[str]:
    now = time.time()
    return [url for url in urls if state["mirrors"].get(url, {}).get("open_until", 0) <= now]


def _failure(state: dict, url: str) -> None:
    mirror = state["mirrors"].setdefault(url, {})
    count = mirror["failures"] = mirror.get("failures", 0) + 1
    # The first opening is after two failures. Each failed half-open probe
    # doubles the wait from 30 minutes to a maximum of 6 hours.
    if count >= 2:
        k = count - 1
        mirror["open_until"] = int(time.time()) + min(1800 * 2 ** min(k - 1, 4), 21600)


def _sync(state: dict, config: _Config, identifier: str) -> tuple[_Catalog | None, SkillBundle | None]:
    if config.key is None:
        return None, None
    last_error = None
    for url in _ready(state, config.urls):
        try:
            with build_httpx_client(base_url=url, timeout=httpx.Timeout(10, connect=3),
                                    headers={"Accept-Encoding": "identity"}) as client:
                catalog = _refresh(client, url, state, config.key)
                bundle = _bundle(client, url, catalog, identifier) if identifier else None
        except _Revoked:
            state["mirrors"].pop(url, None)
            raise
        except (*_BAD_DATA, httpx.HTTPError, httpx.InvalidURL, OSError, ImportError) as exc:
            logger.debug("Registry mirror failed verification or download: %s", exc)
            _failure(state, url)
            last_error = exc
            continue
        state["mirrors"].pop(url, None)
        return catalog, bundle

    cached = _cached_catalog(state, config.key)
    if identifier:
        if (cached and cached.stale_expired) or isinstance(last_error, RegistryError):
            raise RegistryError("Registry metadata expired. Refusing installation or update.")
        raise RegistryError("Cannot verify registry metadata or files. Refusing installation or update.")
    return cached, None


def _installed_warnings(catalog: _Catalog) -> list[dict]:
    warnings, disable = [], set()
    for entry in hub().HubLockFile().list_installed():
        if entry.get("source") != _SOURCE:
            continue
        # Hub's top-level content_hash is the local scan hash, not the signed manifest hash.
        digest = (entry.get("metadata") or {}).get("content_hash", entry.get("content_hash"))
        for rule in catalog.matches(entry.get("identifier"), digest):
            warnings.append({key: rule[key] for key in ("identifier", "action", "reason_zh", "issued_at")}
                            | {"name": entry["name"]})
            if rule["action"] == "disable":
                disable.add(entry["name"])
    if disable and not catalog.stale_expired:
        with CONFIG_MUTATION_LOCK:
            config = cli_config.load_config()
            current = get_disabled_skills(config)
            if disable - current:
                save_disabled_skills(config, current | disable)
    return warnings


class CnRegistrySkillSource(SkillSource):
    SOURCE_ID = _SOURCE
    TRUST_LEVEL = "trusted"

    def __init__(self):
        self.config = _Config.load()
        self.state_path = hub()._index_cache_dir() / "cn-registry-state.json"

    @property
    def configured(self) -> bool:
        return self.config.enabled and self.config.key is not None and bool(self.config.urls)

    def _state(self) -> dict:
        try:
            state = _decode(self.state_path.read_bytes())
        except FileNotFoundError:
            return {"mirrors": {}}
        _require(isinstance(state.get("mirrors"), dict), "Invalid registry state")
        for mirror in state["mirrors"].values():
            _require(isinstance(mirror, dict) and type(mirror.get("failures")) is int
                     and type(mirror.get("open_until", 0)) is int, "Invalid circuit breaker state")
        for name in ("root", "snapshot"):
            if name in state:
                _require(isinstance(state[name], dict) and state[name]["revision"] == state[name + "_revision"],
                         "Inconsistent registry revision")
        return state

    def is_available(self) -> bool:
        """Local routing decision only. An elapsed breaker permits a probe under the file lock."""
        if not self.configured:
            return False
        try:
            return bool(_ready(self._state(), self.config.urls))
        except (*_BAD_DATA, OSError):
            return False

    def _load(self, identifier: str = "") -> tuple[_Catalog | None, SkillBundle | None]:
        if not self.configured:
            return None, None
        try:
            # CLI and dashboard share both revision floors. Never read-modify-write
            # those from different generations or run concurrent half-open probes.
            with _file_lock(self.state_path.with_suffix(".lock"), _LOCK, 30, "Registry cache busy"):
                state = self._state()
                try:
                    return _sync(state, self.config, identifier)
                finally:
                    atomic_json_write(self.state_path, state, indent=None, mode=0o600, fsync_dir=True)
        except RegistryError:
            raise
        except (*_BAD_DATA, OSError) as exc:
            if identifier:
                raise RegistryError("Cannot verify registry state. Refusing installation or update.") from exc
            logger.debug("Registry state unavailable: %s", exc)
            return None, None

    def search(self, query: str, limit: int = 10) -> list[SkillMeta]:
        catalog, _ = self._load()
        if not catalog or limit <= 0:
            return []
        results = []
        for row in catalog.entries.values():
            meta = catalog.meta(row)
            if _matches_query(query.strip().lower(), meta.name, meta.identifier, meta.description, meta.tags,
                              meta.extra["title_zh"], meta.extra["summary_zh"], meta.extra["category"]):
                results.append(meta)
                if len(results) >= limit:
                    break
        return results

    def browse(self, limit: int = 100) -> list[SkillMeta]:
        return self.search("", limit)

    def inspect(self, identifier: str) -> SkillMeta | None:
        if not _ID.fullmatch(identifier):
            return None
        catalog, _ = self._load()
        if catalog and identifier in catalog.entries:
            return catalog.meta(catalog.entries[identifier])
        return None

    def resolve(self, identifier: str) -> tuple[SkillMeta | None, SkillBundle | None]:
        """Preview and install must describe exactly the same signed snapshot."""
        if not _ID.fullmatch(identifier):
            return None, None
        catalog, bundle = self._load(identifier)
        if not catalog or not bundle:
            return None, None
        return catalog.meta(catalog.entries[identifier]), bundle

    def fetch(self, identifier: str) -> SkillBundle | None:
        return self.resolve(identifier)[1]

    def check_revoked_skills(self) -> list[dict]:
        catalog, _ = self._load()
        return _installed_warnings(catalog) if catalog else []

    def status(self) -> dict:
        catalog, _ = self._load()
        return {
            "available": bool(catalog) and self.is_available(),
            "count": len(catalog.entries) if catalog else 0,
            "stale_expired": bool(catalog and catalog.stale_expired),
            "revoked": _installed_warnings(catalog) if catalog else [],
        }


def check_revoked_skills() -> list[dict]:
    """Apply authenticated registry disables to this profile, preserving all installed files."""
    return CnRegistrySkillSource().check_revoked_skills()
