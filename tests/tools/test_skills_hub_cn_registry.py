"""Signed community registry contracts, using independent keys and a real HTTP transport."""

import json
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from rich.console import Console

from hermes_cli import skills_hub as cli
from hermes_cli.config import load_config
from hermes_cli.skills_config import get_disabled_skills
from hermes_constants import get_hermes_home
from tests.tools.cn_registry_server import BLOBS, PREFIX, ROOT, SNAPSHOT, digest, iso, manifest_hash, public, sign
from tools import skills_hub_cn_registry as cn
from tools.skills_hub import HubLockFile
from tools.skills_hub_cn_registry import CnRegistrySkillSource, RegistryError, check_revoked_skills
from tools.skills_hub_search import create_source_router, parallel_search_sources

pytest_plugins = ["tests.tools.cn_registry_server"]


@pytest.mark.parametrize(("option", "value"), [
    ("ENABLED", "false"), ("ENABLED", "0"), ("URL", ""), ("URL", "http://registry.example.org"),
    ("ROOT_KEY", ""), ("ROOT_KEY", "bad"), ("ROOT_KEY", "YQ=="), ("ROOT_KEY", "-----BEGIN PUBLIC KEY-----"),
])
def test_incomplete_config_never_connects(registry, monkeypatch, option, value):
    monkeypatch.setenv(PREFIX + option, value)
    monkeypatch.setattr(cn, "build_httpx_client", lambda **kw: pytest.fail("unexpected client"))
    source = CnRegistrySkillSource()
    assert not source.is_available()
    assert source.browse() == source.search("sample") == source.check_revoked_skills() == []
    assert source.inspect("cn/sample") is None and source.fetch("cn/sample") is None
    assert not source.state_path.exists()
    assert "cn-registry" not in {s.source_id() for s in create_source_router()}
    assert not registry.requests


def test_no_config_is_off(monkeypatch):
    for option in ("ENABLED", "URL", "MIRRORS", "ROOT_KEY"):
        monkeypatch.delenv(PREFIX + option, raising=False)
    assert not CnRegistrySkillSource().is_available()


def test_env_overrides_pem_spki_and_mirror_fallback(registry, monkeypatch):
    registry.configure(enabled=False, root_public_key="", url="", mirrors=["https://other.example.org/"])
    key = registry.root_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    for option, value in (("ROOT_KEY", key), ("ENABLED", "true"), ("URL", registry.url),
                          ("MIRRORS", f"{registry.url}/, {registry.url}/mirror/")):
        monkeypatch.setenv(PREFIX + option, value)
    registry.errors[ROOT] = 302
    source = CnRegistrySkillSource()
    assert source.is_available() and not registry.requests
    bundle = source.fetch("cn/sample")
    assert bundle is not None and bundle.files == registry.contents
    assert registry.requests[:2] == [(ROOT, None), ("/mirror" + ROOT, None)]
    assert all(path != "/redirected" for path, _ in registry.requests)


def test_signed_fetch_and_cross_instance_304(registry):
    source = CnRegistrySkillSource()
    assert source.fetch("other/sample") is None and source.inspect("cn/../sample") is None
    assert not registry.requests
    assert source.search("文档")[0].extra["title_zh"] == "示例技能"
    assert source.state_path == get_hermes_home() / "skills/.hub/index-cache/cn-registry-state.json"
    state = json.loads(source.state_path.read_text())
    assert (state["root_revision"], state["snapshot_revision"], state["etag"]) == (3, 4, registry.etag)
    registry.requests.clear()
    source = CnRegistrySkillSource()
    meta = source.inspect("cn/sample")
    assert meta is not None and meta.name == "sample"
    assert registry.requests == [(ROOT, None), (SNAPSHOT, registry.etag)]
    bundle = source.fetch("cn/sample")
    assert bundle is not None
    assert (bundle.source, bundle.identifier, bundle.trust_level) == ("cn-registry", "cn/sample", "trusted")
    assert bundle.files == registry.contents
    assert bundle.metadata["content_hash"] == registry.skill["content_hash"]
    assert {url for url, _ in registry.requests if url.startswith(BLOBS)} == {
        BLOBS + digest(content) for content in registry.contents.values()}


@pytest.mark.parametrize("target", ["root", "snapshot"])
@pytest.mark.parametrize("problem", [
    "signature", "schema", "bool", "revision", "future", "expired", "too_long", "duplicate",
    "non_ascii", "unsafe_int", "nan", "float", "key",
])
def test_bad_envelope_cannot_publish(registry, target, problem):
    doc, path = (registry.root, ROOT) if target == "root" else (registry.snapshot, SNAPSHOT)
    changes = {
        "schema": {"schema": 2}, "bool": {"schema": True}, "revision": {"revision": 0},
        "future": {"issued_at": iso(registry.now + timedelta(days=1))},
        "expired": {"issued_at": iso(registry.now - timedelta(days=1)), "expires": iso(registry.now)},
        "too_long": {"expires": iso(registry.now + timedelta(days=366 if target == "root" else 8))},
        "non_ascii": {"extra": {"名称": "test"}},
        "float": {"extra": 1.5}, "nan": {"extra": float("nan")}, "unsafe_int": {"extra": 2**53},
    }
    doc.update(changes.get(problem, {}))
    if problem == "key":
        if target == "root":
            doc["delegations"]["skills"]["public_key"] = public(registry.root_key)
        else:
            doc["key_id"] = "wrong"
    registry.sign()
    if problem == "duplicate":
        registry.responses[path] = b'{"schema":1,' + registry.responses[path][1:]
    if problem == "signature":
        registry.responses[path] = sign(doc, registry.key if target == "root" else registry.root_key)
    source = CnRegistrySkillSource()
    assert source.browse() == []
    with pytest.raises(RegistryError):
        source.fetch("cn/sample")
    assert not any(path.startswith(BLOBS) for path, _ in registry.requests)


@pytest.mark.parametrize("problem", ["tree", "missing", "path", "size", "sha", "bad_revoked", "bad_index"])
def test_snapshot_and_targets_fail_closed(registry, problem):
    if problem == "bad_revoked":
        registry.revoked["entries"] = [{**registry.rule(), "action": "remove"}]
        registry.publish()
    elif problem == "bad_index":
        registry.index["entries"].append(registry.skill)
        registry.publish()
    else:
        targets = registry.snapshot["targets"]
        if problem == "sha":
            path = targets["index"]["path"]
            registry.responses[path] = registry.responses[path][:-1] + b" "
        else:
            edits = {
                "tree": lambda: registry.snapshot.update(root="config"),
                "missing": lambda: targets.pop("revoked"),
                "path": lambda: targets["index"].update(path="/other"),
                "size": lambda: targets["revoked"].update(bytes=targets["revoked"]["bytes"] + 1),
            }
            edits[problem]()
        registry.sign()
    with pytest.raises(RegistryError):
        CnRegistrySkillSource().fetch("cn/sample")
    assert not any(path.startswith(BLOBS) for path, _ in registry.requests)


@pytest.mark.parametrize("target", ["root", "snapshot"])
@pytest.mark.parametrize("change", ["rollback", "reuse"])
def test_revision_floors_survive_restart(registry, target, change):
    source = CnRegistrySkillSource()
    assert source.browse()
    doc = getattr(registry, target)
    if change == "rollback":
        doc["revision"] -= 1
    else:
        doc["extra"] = "changed"
    registry.sign()
    with pytest.raises(RegistryError):
        CnRegistrySkillSource().fetch("cn/sample")
    state = json.loads(source.state_path.read_text())
    assert (state["root_revision"], state["snapshot_revision"]) == (3, 4)
    assert not any(path.startswith(BLOBS) for path, _ in registry.requests)


def test_signed_floor_persisted_even_when_target_download_fails(registry):
    source = CnRegistrySkillSource()
    registry.errors[registry.snapshot["targets"]["revoked"]["path"]] = 503
    assert not source.browse()
    registry.errors.clear()
    registry.snapshot["revision"] -= 1
    registry.sign()
    assert not CnRegistrySkillSource().browse()


@pytest.mark.parametrize("field", ["index", "revoked", "snapshot"])
def test_304_never_trusts_modified_cache(registry, field):
    source = CnRegistrySkillSource()
    assert source.browse()
    data = json.loads(source.state_path.read_text())
    if field == "snapshot":
        data[field]["key_id"] = "bad"
    else:
        data[field] += " "
    source.state_path.write_text(json.dumps(data))
    with pytest.raises(RegistryError):
        source.fetch("cn/sample")
    assert all(not path.startswith(BLOBS) for path, _ in registry.requests)
    assert not source.browse()


def test_expired_cache_read_only_even_on_304(registry, monkeypatch):
    registry.revoked["entries"] = [registry.rule("warn")]
    registry.publish()
    source = CnRegistrySkillSource()
    assert not source.browse()[0].extra["stale_expired"]
    now = registry.now.timestamp() + 7 * 86400
    monkeypatch.setattr(cn, "time", SimpleNamespace(time=lambda: now))
    assert source.search("资料")[0].extra["stale_expired"]
    assert (SNAPSHOT, registry.etag) in registry.requests
    registry.errors[ROOT] = 503
    assert source.browse()[0].extra["stale_expired"]
    with pytest.raises(RegistryError, match="expired"):
        source.fetch("cn/sample")
    assert not any(path.startswith(BLOBS) for path, _ in registry.requests)


@pytest.mark.parametrize("path", [
    "../other", "dir/../other", "/abs", "dir//file", "docs/./readme", "dir\\file", "x:y",
    "nested/\nfile", "file\x7f", "file\x80", "skill.md", "SKILL.md/child", "x./file", "abc ",
])
def test_path_validation_before_blobs(registry, path):
    registry.skill["files"][0]["path"] = path
    registry.skill["content_hash"] = manifest_hash(registry.skill["files"])
    registry.publish()
    with pytest.raises(RegistryError):
        CnRegistrySkillSource().fetch("cn/sample")
    assert not any(path.startswith(BLOBS) for path, _ in registry.requests)


@pytest.mark.parametrize("problem", ["oversize", "total", "negative", "boolean", "hash", "sha", "missing"])
def test_manifest_limits_and_aggregate_hash(registry, problem):
    files = registry.skill["files"]
    if problem == "total":
        files[0]["bytes"] = files[1]["bytes"] = 256 * 1024
        files.append({**files[0], "path": "extra", "bytes": 1})
    elif problem == "missing":
        files.pop()
    elif problem == "sha":
        files[0]["sha256"] = "Z" * 64
    elif problem != "hash":
        files[0]["bytes"] = {"oversize": 256 * 1024 + 1, "negative": -1, "boolean": True}[problem]
    registry.skill["content_hash"] = "0" * 64 if problem == "hash" else manifest_hash(files)
    registry.publish()
    with pytest.raises(RegistryError):
        CnRegistrySkillSource().fetch("cn/sample")
    assert not any(path.startswith(BLOBS) for path, _ in registry.requests)


@pytest.mark.parametrize("change", ["short", "long", "modified"])
def test_blob_length_and_digest(registry, change):
    data = registry.contents["SKILL.md"]
    registry.responses[BLOBS + digest(data)] = {
        "short": data[:-1], "long": data + b"\n", "modified": b"x" + data[1:],
    }[change]
    with pytest.raises(RegistryError):
        CnRegistrySkillSource().fetch("cn/sample")
    assert not HubLockFile().list_installed()


def test_circuit_breaker_after_two_failures_and_half_open(registry, monkeypatch):
    now = int(registry.now.timestamp())
    monkeypatch.setattr(cn, "time", SimpleNamespace(time=lambda: now))
    registry.errors[ROOT] = 503
    for attempt in (1, 2):
        assert CnRegistrySkillSource().browse() == []
        assert len(registry.requests) == attempt
    for delay in (1800, 3600, 7200, 14400, 21600, 21600):
        source = CnRegistrySkillSource()
        assert not source.is_available()
        count = len(registry.requests)
        now += delay - 1
        assert not source.browse() and len(registry.requests) == count
        now += 1
        assert source.is_available()
        if delay == 21600 and count == 7:
            registry.errors.clear()
        source.browse()
        assert len(registry.requests) > count
    assert CnRegistrySkillSource().is_available()
    assert json.loads(source.state_path.read_text())["mirrors"] == {}


def test_mirror_does_not_reset_other_circuit_or_inherit_opaque_etag(registry):
    registry.configure(mirrors=[registry.url + "/mirror"])
    source = CnRegistrySkillSource()
    assert source.browse()
    registry.errors[BLOBS + digest(registry.contents["SKILL.md"])] = 503
    for _ in range(2):
        bundle = source.fetch("cn/sample")
        assert bundle is not None and bundle.files == registry.contents
    assert ("/mirror" + SNAPSHOT, None) in registry.requests
    registry.requests.clear()
    assert source.browse()
    assert registry.requests == [("/mirror" + ROOT, None), ("/mirror" + SNAPSHOT, registry.etag)]


@pytest.mark.parametrize("rule", ["specific", "wildcard", "other", "warn"])
def test_revocation_matches_signed_content_without_deleting(registry, rule):
    content_hash = registry.skill["content_hash"]
    installed = get_hermes_home() / "skills/sample/SKILL.md"
    installed.parent.mkdir(parents=True)
    installed.write_text("local copy")
    HubLockFile().record_install("sample", "cn-registry", "cn/sample", "trusted", "safe", "sha256:local",
                                 "sample", ["SKILL.md"], metadata={"content_hash": content_hash})
    action = "warn" if rule == "warn" else "disable"
    target = {"wildcard": "*", "other": "0" * 64}.get(rule, content_hash)
    registry.revoked["entries"] = [registry.rule(action, target)]
    registry.publish()
    warnings = check_revoked_skills()
    assert warnings == ([] if rule == "other" else [{
        "identifier": "cn/sample", "name": "sample", "action": action,
        "reason_zh": "已撤销", "issued_at": iso(registry.now),
    }])
    disabled = get_disabled_skills(load_config())
    if rule in {"specific", "wildcard"}:
        assert disabled == {"existing", "sample"}
        with pytest.raises(RegistryError, match="已撤销"):
            CnRegistrySkillSource().fetch("cn/sample")
        assert not any(path.startswith(BLOBS) for path, _ in registry.requests)
    else:
        assert disabled == {"existing"}
        bundle = CnRegistrySkillSource().fetch("cn/sample")
        assert bundle is not None and bundle.files == registry.contents
    assert installed.read_text() == "local copy" and HubLockFile().get_installed("sample")


def test_signed_install_quarantine_scan_guard_and_revocation(registry):
    target = get_hermes_home() / "skills/sample"
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text("mine")
    out = StringIO()
    console = Console(file=out, width=150, force_terminal=False)
    assert cli.do_install("cn/sample", skip_confirm=True, console=console) is False
    assert "--force" in out.getvalue() and (target / "SKILL.md").read_text() == "mine"
    assert cli.do_install("cn/sample", force=True, console=console)
    entry = HubLockFile().get_installed("sample")
    assert entry is not None
    assert entry["metadata"]["content_hash"] == registry.skill["content_hash"]
    assert entry["scan_provenance"]["scanner_version"]
    assert entry["scan_provenance"]["trust_level"] == "trusted"
    assert (target / "SKILL.md").read_bytes() == registry.contents["SKILL.md"]
    assert not list((target.parent / ".hub/quarantine").iterdir())

    registry.revoked["entries"] = [registry.rule()]
    registry.snapshot["revision"] += 1
    registry.publish()
    assert cli.do_install("cn/sample", force=True, console=console) is False
    assert "已撤销" in out.getvalue()
    assert (target / "SKILL.md").read_bytes() == registry.contents["SKILL.md"]


def test_router_uses_local_official_and_explicit_other_sources(registry, monkeypatch):
    from tools import skills_hub_search as search

    sources = create_source_router()
    assert isinstance(sources[0], CnRegistrySkillSource) and sources[0].source_id() == "cn-registry"
    calls = []
    monkeypatch.setattr(search, "_load_hermes_index", lambda: calls.append("index"))
    monkeypatch.setattr(search.OptionalSkillSource, "_list_remote_skill_dirs", lambda self: calls.append("live") or {})
    monkeypatch.setattr(search.GitHubSource, "search", lambda *a, **kw: calls.append("github") or [])
    results, counts, _ = parallel_search_sources(sources, query="示例")
    assert set(counts) == {"cn-registry", "official"} and results[0].identifier == "cn/sample"
    assert calls == []
    parallel_search_sources(sources, query="xyz", source_filter="github")
    assert "github" in calls and "index" not in calls
    registry.errors[ROOT] = 503
    sources[0].browse()
    sources[0].browse()
    assert not sources[0].is_available()
    assert "hermes-index" in {s.source_id() for s in search._select_active_sources(sources, "all")}
    assert "index" in calls


def test_rotation_requires_snapshot_signed_by_the_new_delegate(registry):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    source = CnRegistrySkillSource()
    assert source.browse()
    next_key = Ed25519PrivateKey.generate()
    registry.root["revision"] += 1
    registry.root["delegations"]["skills"] = {"key_id": "next", "public_key": public(next_key)}
    registry.sign()
    # A 304 cannot extend trust in a key no longer delegated by this root.
    with pytest.raises(RegistryError):
        source.fetch("cn/sample")
    assert registry.requests[-1] == (SNAPSHOT, registry.etag)
    registry.key = next_key
    registry.snapshot.update(key_id="next", revision=5)
    registry.sign()
    assert CnRegistrySkillSource().fetch("cn/sample") is not None


def test_configured_root_change_cannot_read_previous_cache(registry, monkeypatch):
    assert CnRegistrySkillSource().browse()
    monkeypatch.setenv(PREFIX + "ROOT_KEY", public(registry.key))
    assert not CnRegistrySkillSource().browse()


@pytest.mark.require_symlinks
def test_force_cannot_redirect_install_via_category(registry, tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    (target / "sample").mkdir()
    sentinel = target / "sample" / "SKILL.md"
    sentinel.write_text("preserve")
    skills = get_hermes_home() / "skills"
    skills.mkdir(exist_ok=True)
    (skills / "category").symlink_to(target, target_is_directory=True)
    assert cli.do_install("cn/sample", category="category", force=True, console=Console(quiet=True)) is False
    assert sentinel.read_text() == "preserve"


def test_installed_marker_still_protected_on_update(registry):
    console = Console(quiet=True)
    assert cli.do_install("cn/sample", skip_confirm=True, console=console)
    folder = get_hermes_home() / "skills/sample"
    marker = folder / ".hermes-bundled-skill.json"
    marker.write_text("{}")
    assert cli.do_install("cn/sample", skip_confirm=True, reinstall_existing=True, console=console) is False
    assert marker.read_text() == "{}"
    assert cli.do_install("cn/sample", force=True, skip_confirm=True, console=console) is True
    assert not marker.exists()
