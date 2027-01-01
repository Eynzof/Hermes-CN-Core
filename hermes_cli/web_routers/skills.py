"""Skills dashboard routes.

Two routers because global route order matters: ``hub_router`` (skills-hub
install/search/scan) was registered before the profiles router include in
web_server, the plain skills CRUD ``router`` after it — each is mounted at its
original registration point.  Shared helpers are reached via the late-binding
seam so ``monkeypatch.setattr(<owning module>, ...)`` keeps working.
"""

import asyncio
import codecs
import json
import os
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from starlette.concurrency import run_in_threadpool
from hermes_constants import get_hermes_home, profile_name_for_home
from tools.skills_hub_models import _validate_bundle_rel_path

from hermes_cli.web_read_coalescing import coalesced_read

from hermes_cli.web_deps import late
from hermes_cli.web_server_profiles import _hub_action_name, _installed_hub_identifiers
from hermes_cli.web_models import (
    BundledSkillsSwitch, SkillContentUpdate, SkillCreate, SkillInstallRequest, SkillLock, SkillToggle,
    SkillSyncRequest, SkillUninstallRequest, SkillsUpdateRequest)
from hermes_cli.web_routers._common import (
    _profile_scope, config_write_scope, destructive_profile, http_failure, log as _log,
    require, scoped_to_thread, spawn_profile_action)

hub_router = APIRouter()
router = APIRouter()

_config_profile_scope = late("_config_profile_scope", "hermes_cli.web_server_profiles")
load_config = late("load_config", "hermes_cli.config")
# Labels per hub source id (matches `hermes skills search` provenance); keep in
# sync with create_source_router()'s source list.
_SKILL_HUB_SOURCE_LABELS = {
    "cn-registry": "中文社区技能库",
    "official": "Official catalog",
    "hermes-index": "Hermes Index",
    "skills-sh": "skills.sh",
    "well-known": "Well-Known",
    "url": "Direct URL",
    "github": "GitHub",
    "clawhub": "ClawHub",
    "lobehub": "LobeHub",
    "browse-sh": "browse.sh",
}


def _hub_sources(profile: Optional[str]):
    """Source router built under ``profile``'s config scope."""
    from tools.skills_hub_search import create_source_router

    with _config_profile_scope(profile):
        return create_source_router()


def _resolve_hub_skill(ident: str, profile: Optional[str]):
    """``(meta, bundle, source)`` for a hub identifier, resolved under ``profile``'s scope."""
    from hermes_cli.skills_hub import _resolve_source_meta_and_bundle
    from tools.skills_hub_search import create_source_router

    with _config_profile_scope(profile):
        sources = create_source_router()
        return _resolve_source_meta_and_bundle(ident, sources)


# Sources subsumed by an available hermes-index (progressive per-source fan-out
# skips them: ~70 GitHub calls per keystroke saved). Keep in sync with
# parallel_search_sources' _api_source_ids.
_API_SOURCE_IDS = frozenset({"github", "skills-sh", "clawhub", "lobehub", "well-known"})


def _flag(obj, attr: str) -> bool:
    """``bool(getattr(obj, attr, False))``; a raising property reads as False."""
    try:
        return bool(getattr(obj, attr, False))
    except Exception:
        return False


def _skill_meta_to_payload(m) -> dict:
    payload = {
        "name": m.name, "description": m.description, "source": m.source,
        "identifier": m.identifier, "trust_level": m.trust_level, "repo": m.repo,
        "tags": list(m.tags or [])}
    if m.source == "cn-registry":
        for key in ("title_zh", "summary_zh", "category", "bundled", "version", "license", "stale_expired"):
            payload[key] = m.extra[key]
    return payload


def _clear_skills_prompt_cache() -> None:
    """Best-effort: invalidate the skills system-prompt snapshot after a write.

    Mirrors what ``skill_manage`` does so a dashboard-authored skill is picked
    up by the next session without a manual cache reset.
    """
    try:
        from agent.prompt_builder import clear_skills_system_prompt_cache
        clear_skills_system_prompt_cache(clear_snapshot=True)
    except Exception:
        pass


@hub_router.post("/api/skills/hub/install")
async def install_skill_hub(body: SkillInstallRequest, profile: Optional[str] = None):
    identifier = require(body.identifier, "identifier is required")
    target_profile = body.profile or profile
    return spawn_profile_action(
        target_profile, ["skills", "install", identifier, "--yes"],
        _hub_action_name("install", identifier, target_profile), log_msg="Failed to spawn skills install",
        prefix="Failed to install skill")


@hub_router.post("/api/skills/hub/uninstall")
async def uninstall_skill_hub(body: SkillUninstallRequest, profile: Optional[str] = None):
    name = require(body.name, "name is required")
    target_profile = body.profile or profile
    return spawn_profile_action(
        target_profile, ["skills", "uninstall", name, "--yes"],
        _hub_action_name("uninstall", name, target_profile), log_msg="Failed to spawn skills uninstall",
        prefix="Failed to uninstall skill")


@hub_router.post("/api/skills/hub/update")
async def update_skills_hub(
    body: Optional[SkillsUpdateRequest] = None, profile: Optional[str] = None):
    return spawn_profile_action(
        (body.profile if body else None) or profile, ["skills", "update"], "skills-update",
        log_msg="Failed to spawn skills update", prefix="Failed to update skills")


def _check_hub_updates(profile: Optional[str]):
    from tools.skills_hub_install import check_for_skill_updates

    with _config_profile_scope(profile):
        rows = check_for_skill_updates()
        return {"updates": [
            {k: row.get(k, "") for k in ("name", "identifier", "source")}
            for row in rows if row.get("status") == "update_available"]}


_check_hub_updates = coalesced_read(
    _check_hub_updates, thread_runner=lambda func: run_in_threadpool(func))


@hub_router.get("/api/skills/hub/updates")
async def list_skill_hub_updates(profile: Optional[str] = None):
    with http_failure("skills hub update check failed", 502, "Update check failed"):
        return await _check_hub_updates(profile)


_OFFLINE_OFFICIAL_ERROR_STATUS = {
    "invalid_identifier": 400,
    "ambiguous": 400,
    "not_found": 404,
    "upstream_stub": 422,
}

_PROFILE_SKILLS_STATE_PATHS: tuple[tuple[str, ...], ...] = (
    (".skills_prompt_snapshot.json",),
    ("skills",),
    ("skills", ".hub"),
    ("skills", ".hub", "lock.json"),
    ("skills", ".hub", "lock.json.lock"),
    ("skills", ".hub", "taps.json"),
    ("skills", ".hub", "taps.json.lock"),
    ("skills", ".hub", "install.lock"),
    ("skills", ".hub", "quarantine"),
    ("skills", ".hub", "index-cache"),
    ("skills", ".hub", "audit.log"),
    ("skills", ".hub", ".ignore"),
    ("skills", ".usage.json"),
    ("skills", ".usage.json.lock"),
    ("skills", ".bundled_manifest"),
    ("skills", ".curator_suppressed"),
    ("skills", ".archive"),
    ("skills", ".curator_backups"),
    ("skills", ".locks"),
)
_PROFILE_INTERNAL_STATE_DIRS: tuple[tuple[str, ...], ...] = (
    ("skills", ".hub"),
    ("skills", ".locks"),
)


@contextmanager
def _offline_profile_home_scope(profile: Optional[str]):
    """Bind ``profile``'s ``HERMES_HOME`` with an empty local secret scope (never hydrates external secrets)."""
    from agent.runtime_scope import bind_state, scope_for_profile
    from hermes_cli.web_server_profiles import (
        _is_current_profile, _resolve_profile_dir, get_process_hermes_home,
    )
    from hermes_constants import get_hermes_home_override
    from tui_gateway.launch_profile_policy import activate_multi_profile_hosting

    process_home = get_process_hermes_home()
    if _is_current_profile(profile):
        profile_dir = get_hermes_home() if get_hermes_home_override() else None
    else:
        profile_dir = _resolve_profile_dir((profile or "").strip())
    effective_home = profile_dir or process_home
    if profile_dir is not None and profile_dir.resolve() != process_home.resolve():
        activate_multi_profile_hosting()
    with bind_state(
        scope_for_profile(effective_home),
        secrets={},
        hydrate_secrets=False,
        terminal=False,
    ):
        yield effective_home


def _assert_no_redirected_children(state_dir: Path, label: str) -> None:
    """Refuse any symlink/junction child (existing or dangling) inside an internal state directory."""
    from tools.skills_hub_install import _is_path_redirect

    if not state_dir.is_dir() or _is_path_redirect(state_dir):
        return
    try:
        with os.scandir(state_dir) as scan:
            for entry in scan:
                if _is_path_redirect(Path(entry.path)):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Refusing redirected skills state entry '{label}/{entry.name}': "
                               "symlink/junction is not allowed.",
                    )
    except OSError as exc:
        raise HTTPException(
            status_code=400, detail=f"Could not inspect skills state directory '{label}': {exc}"
        ) from exc


def _assert_safe_profile_skills_tree(
    profile_home: Path, paths: tuple[tuple[str, ...], ...] = _PROFILE_SKILLS_STATE_PATHS
) -> None:
    """Walk each state path from *profile_home* refusing any symlink/junction redirect or home escape."""
    from tools.skills_hub_install import _is_path_redirect

    home_root = profile_home.resolve()
    for parts in paths:
        cur = profile_home
        for part in parts:
            cur = cur / part
            if _is_path_redirect(cur):
                raise HTTPException(
                    status_code=400,
                    detail=f"Refusing redirected skills path '{'/'.join(parts)}': symlink/junction is not allowed.",
                )
            if not cur.exists():
                continue
            try:
                if not cur.resolve().is_relative_to(home_root):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Refusing skills path '{'/'.join(parts)}' escaping profile home.",
                    )
            except OSError as exc:
                raise HTTPException(
                    status_code=400, detail=f"Could not verify skills path '{'/'.join(parts)}': {exc}"
                ) from exc
    for rel_parts in _PROFILE_INTERNAL_STATE_DIRS:
        _assert_no_redirected_children(profile_home.joinpath(*rel_parts), "/".join(rel_parts))


def _assert_safe_official_catalog_targets(profile_home: Path, catalog_rels: list[str]) -> None:
    """Refuse redirected category or target dirs under ``skills/`` for lock entries and catalog skills."""
    from tools.skills_hub import HubLockFile
    from tools.skills_hub_install import _is_path_redirect, _resolve_lock_install_path

    skills_dir = profile_home / "skills"
    if not skills_dir.exists():
        return
    skills_root = skills_dir.resolve()
    for entry in HubLockFile().list_installed():
        entry_name = entry.get("name") or ""
        if not entry_name:
            continue
        try:
            _resolve_lock_install_path(entry.get("install_path") or "", entry_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    seen: set[Path] = set()
    for rel in catalog_rels:
        cur = skills_dir
        for part in rel.split("/"):
            if not part or part in (".", ".."):
                continue
            cur = cur / part
            if cur in seen:
                continue
            seen.add(cur)
            if _is_path_redirect(cur):
                raise HTTPException(
                    status_code=400,
                    detail=f"Refusing redirected skills path '{rel}': symlink/junction is not allowed.",
                )
            if cur.exists() and not cur.resolve().is_relative_to(skills_root):
                raise HTTPException(
                    status_code=400,
                    detail=f"Refusing skills path '{rel}' escaping skills root.",
                )


def _assert_no_redirect_below(root: Path, target: Path, label: str) -> None:
    """Refuse any symlink/junction segment between *root* and *target* (inclusive)."""
    from tools.skills_hub_install import _is_path_redirect

    if _is_path_redirect(root):
        raise HTTPException(status_code=400, detail=f"Refusing redirected skills root for '{label}'.")
    try:
        rel = target.relative_to(root)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"Skill '{label}' path does not sit directly inside skills root."
        ) from exc
    cur = root
    for part in rel.parts:
        cur = cur / part
        if _is_path_redirect(cur):
            raise HTTPException(
                status_code=400,
                detail=f"Refusing redirected skill path '{rel.as_posix()}': symlink/junction is not allowed.",
            )
    try:
        if not target.resolve().is_relative_to(root.resolve()):
            raise HTTPException(status_code=400, detail=f"Skill '{label}' resolves outside skills root.")
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Could not verify path for '{label}': {exc}") from exc


def _read_usage_raw_strict(skills_dir: Path) -> dict:
    """Read ``skills/.usage.json`` strictly: missing -> {}, non-object or corrupt -> ValueError."""
    usage_path = skills_dir / ".usage.json"
    if not usage_path.exists():
        return {}
    data = json.loads(usage_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{usage_path} holds a JSON {type(data).__name__}, not an object")
    return data


def _assert_usage_allows_mutation(candidates: set[str], label: str, *, check_pinned: bool) -> None:
    """Fail closed (409) when ``.usage.json`` is unreadable/malformed or any alias is locked (or pinned)."""
    from tools.skills_hub import _skills_dir

    try:
        raw = _read_usage_raw_strict(_skills_dir())
    except (OSError, ValueError) as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot modify skill '{label}': skills/.usage.json is unreadable ({exc}).",
        ) from exc
    for key in sorted(candidates):
        if key not in raw:
            continue
        rec = raw[key]
        if not isinstance(rec, dict):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot modify skill '{label}': malformed usage record for '{key}' in skills/.usage.json.",
            )
        if rec.get("locked"):
            raise HTTPException(
                status_code=409,
                detail=f"Skill '{label}' is locked and cannot be modified or deleted. Unlock it first.",
            )
        if check_pinned and rec.get("pinned"):
            raise HTTPException(
                status_code=409,
                detail=f"Skill '{label}' is pinned and cannot be deleted. Unpin it first.",
            )


def _acquire_hub_lock(stack: ExitStack, label: str) -> None:
    """Acquire the target profile's ``hub_install_lock()`` into *stack* (409 on timeout, 503 on OS failure)."""
    from tools.skills_hub_install import hub_install_lock

    try:
        stack.enter_context(hub_install_lock())
    except TimeoutError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        _log.warning("Failed to acquire hub install lock for %s", label, exc_info=True)
        raise HTTPException(
            status_code=503,
            detail=f"Could not acquire Skills Hub install lock for '{label}': {exc}",
        ) from exc


def _is_absent_or_empty_dir(path: Path) -> bool:
    """True only when *path* does not exist at all, or is a non-redirected completely empty directory."""
    from tools.skills_hub_install import _is_path_redirect

    if _is_path_redirect(path):
        return False
    if not path.exists():
        return True
    if not path.is_dir():
        return False
    try:
        return next(path.iterdir(), None) is None
    except OSError:
        return False


def _check_existing_official_install(bundle, install_rel_path: str) -> Optional[dict]:
    """Return an idempotent payload if *bundle* is intact on disk, raise 409/400 on conflict/non-empty target, else None."""
    from tools.skill_usage import _read_bundled_names
    from tools.skills_hub import HubLockFile
    from tools.skills_hub_install import _resolve_lock_install_path

    try:
        target_dir = _resolve_lock_install_path(install_rel_path, bundle.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    existing = HubLockFile().get_installed(bundle.name)
    if existing is not None:
        existing_source = existing.get("source", "")
        existing_id = existing.get("identifier", "")
        if existing_source != "official" or existing_id != bundle.identifier:
            raise HTTPException(
                status_code=409,
                detail=f"Skill '{bundle.name}' is already installed from '{existing_source}:{existing_id}'.",
            )
        existing_rel = existing.get("install_path") or ""
        if not existing_rel:
            raise HTTPException(
                status_code=409,
                detail=f"Skill '{bundle.name}' has an incomplete lock entry; refusing to overwrite.",
            )
        try:
            existing_dir = _resolve_lock_install_path(existing_rel, bundle.name)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if existing_dir.is_dir() and (existing_dir / "SKILL.md").is_file():
            return {
                "ok": True,
                "name": bundle.name,
                "identifier": bundle.identifier,
                "install_path": existing_rel,
                "already_installed": True,
                "message": f"Official skill '{bundle.name}' is already installed at {existing_rel}.",
            }
        # Only auto-heal when both the recorded install dir and target dir are absent or truly empty
        # and no target alias is locked/corrupt.
        if not _is_absent_or_empty_dir(existing_dir):
            raise HTTPException(
                status_code=409,
                detail=f"Recorded install directory '{existing_rel}' is missing SKILL.md but still contains files; "
                       "refusing to overwrite user data.",
            )
        if not _is_absent_or_empty_dir(target_dir):
            raise HTTPException(
                status_code=409,
                detail=f"Target directory '{install_rel_path}' already exists and is not empty; refusing to overwrite.",
            )
        _assert_usage_allows_mutation(
            {bundle.name, install_rel_path, existing_rel, target_dir.name, existing_dir.name},
            bundle.name,
            check_pinned=False,
        )
        return None

    if bundle.name in _read_bundled_names():
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{bundle.name}' is a bundled skill; refusing to overwrite.",
        )
    if not _is_absent_or_empty_dir(target_dir):
        raise HTTPException(
            status_code=409,
            detail=f"Target directory '{install_rel_path}' already exists and is not managed by "
                   f"'{bundle.identifier}'.",
        )
    _assert_usage_allows_mutation({bundle.name, install_rel_path, target_dir.name}, bundle.name, check_pinned=False)
    return None


def _install_official_skill_offline_sync(identifier: str, target_profile: Optional[str]) -> dict:
    """Strictly offline synchronous install of one local official optional skill."""
    from tools.skills_guard import scan_skill, should_allow_install
    from tools.skills_hub import _skills_dir, append_audit_log, ensure_hub_dirs
    from tools.skills_hub_install import discard_quarantine, install_from_quarantine, quarantine_bundle
    from tools.skills_hub_official import OfflineOfficialSkillError, OptionalSkillSource

    try:
        bundle = OptionalSkillSource().fetch_local(identifier)
    except OfflineOfficialSkillError as exc:
        raise HTTPException(status_code=_OFFLINE_OFFICIAL_ERROR_STATUS.get(exc.code, 400), detail=str(exc)) from exc

    category = "/".join(bundle.identifier.split("/")[1:-1])
    install_rel_path = f"{category}/{bundle.name}" if category else bundle.name

    with _offline_profile_home_scope(target_profile) as effective_home:
        _assert_safe_profile_skills_tree(effective_home)
        ensure_hub_dirs()
        with ExitStack() as stack:
            _acquire_hub_lock(stack, bundle.identifier)
            _assert_safe_profile_skills_tree(effective_home)
            if (already := _check_existing_official_install(bundle, install_rel_path)) is not None:
                return already
            try:
                q_path = quarantine_bundle(bundle)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            try:
                result = scan_skill(q_path, source="official", trust_level="builtin")
                allowed, reason = should_allow_install(result, force=False)
                if allowed is not True:
                    append_audit_log(
                        "BLOCKED", bundle.name, bundle.source, bundle.trust_level,
                        result.verdict, f"{len(result.findings)}_findings",
                    )
                    raise HTTPException(
                        status_code=422,
                        detail=f"Security scan blocked '{bundle.identifier}': {reason}",
                    )
                try:
                    install_dir = install_from_quarantine(q_path, bundle.name, category, bundle, result)
                except ValueError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
            finally:
                discard_quarantine(q_path)
            rel_installed = install_dir.resolve().relative_to(_skills_dir().resolve()).as_posix()
        _clear_skills_prompt_cache()

    return {
        "ok": True,
        "name": bundle.name,
        "identifier": bundle.identifier,
        "install_path": rel_installed,
        "already_installed": False,
        "message": f"Installed official skill '{bundle.name}' to {rel_installed}.",
    }


@hub_router.get("/api/skills/hub/official")
async def list_official_skills(profile: Optional[str] = None, offline_only: bool = False):
    """The ENTIRE optional-skills catalog (local scan), marked installed for ``profile``."""

    def _run():
        from tools.skills_hub_official import OptionalSkillSource

        catalog = OptionalSkillSource().list_local()
        catalog_rels = [
            (m.identifier or "").split("/", 1)[-1]
            for m in catalog
            if "/" in (m.identifier or "")
        ]
        with _offline_profile_home_scope(profile) as effective_home:
            _assert_safe_profile_skills_tree(effective_home)
            _assert_safe_official_catalog_targets(effective_home, catalog_rels)
            installed = _installed_hub_identifiers(profile)
        out = []
        for m in catalog:
            offline_available = m.trust_level == "builtin"
            if offline_only and not offline_available:
                continue
            payload = _skill_meta_to_payload(m)
            ident = payload.get("identifier") or ""
            # identifier format: official/<category>/<skill> — surface the
            # category for row subtitles.
            rel = ident.split("/", 1)[-1] if "/" in ident else ident
            payload["category"] = rel.split("/", 1)[0] if "/" in rel else "general"
            payload["installed"] = ident in installed
            payload["offline_available"] = offline_available
            out.append(payload)
        return {"skills": out}

    with http_failure("official skills catalog listing failed", 502, "Official catalog failed"):
        return await asyncio.to_thread(_run)


@hub_router.post("/api/skills/hub/official/install")
async def install_official_skill_offline(body: SkillInstallRequest, profile: Optional[str] = None):
    """[CN-fork] P-215: strictly offline synchronous install of a local official optional skill."""
    identifier = require(body.identifier, "identifier is required")
    target_profile = body.profile or profile
    with http_failure("offline official skill install failed", 500, "Failed to install official skill"):
        return await asyncio.to_thread(_install_official_skill_offline_sync, identifier, target_profile)


@hub_router.get("/api/skills/hub/sources")
async def list_skills_hub_sources(profile: Optional[str] = None):
    """Configured skill-hub sources + installed-skill provenance (scoped to
    ``profile``), so the Browse-hub tab has something before a search runs."""

    def _run():
        sources = _hub_sources(profile)
        from tools.skills_hub_cn_registry import CnRegistrySkillSource

        # Include opted-in but incomplete configurations as unavailable without
        # routing any searches to them. Bind writes to the requested profile.
        with _config_profile_scope(profile):
            registry = next((src for src in sources if src.source_id() == "cn-registry"), None)
            if registry is None:
                registry = CnRegistrySkillSource()
                if registry.config.enabled:
                    sources = [registry, *sources]
            status = registry.status() if registry.config.enabled else None
        prefer_registry = bool(status and registry.is_available())
        out = []
        index_available = False
        featured = []
        for src in sources:
            sid = src.source_id()
            entry = {"id": sid, "label": _SKILL_HUB_SOURCE_LABELS.get(sid, sid)}
            if sid == "cn-registry" and status:
                entry.update(status)
            # GitHub exposes a rate-limit flag; the index an availability flag.
            if sid == "github":
                entry["rate_limited"] = _flag(src, "is_rate_limited")
            if sid == "hermes-index":
                index_available = not prefer_registry and _flag(src, "is_available")
                entry["available"] = index_available
                # Empty-query search on the index returns featured/popular skills.
                if index_available:
                    try:
                        featured = [
                            _skill_meta_to_payload(m) for m in src.search("", limit=12)]
                    except Exception:
                        featured = []
            out.append(entry)
        # Which sources are worth searching individually (see _API_SOURCE_IDS).
        for entry in out:
            entry["searchable"] = (entry["id"] in {"cn-registry", "official"} if prefer_registry
                                   else not (index_available and entry["id"] in _API_SOURCE_IDS))
        return {
            "sources": out, "index_available": index_available, "featured": featured,
            "installed": _installed_hub_identifiers(profile)}

    with http_failure("skills hub sources listing failed", 502, "Hub sources failed"):
        return await asyncio.to_thread(_run)


@hub_router.get("/api/skills/hub/search")
async def search_skills_hub(
    q: str = "", source: str = "all", limit: int = 20, profile: Optional[str] = None):
    """Search the skill hub across all configured sources (network-bound)."""
    query = (q or "").strip()
    browse = source == "cn-registry" and not query
    if not query and not browse:
        return {"results": [], "source_counts": {}, "timed_out": [], "installed": {}}

    def _run():
        from tools.skills_hub_search import parallel_search_sources

        capped = min(max(limit, 1), 100 if browse else 50)
        with _config_profile_scope(profile):
            sources = _hub_sources(profile)
            all_results, source_counts, timed_out = parallel_search_sources(
                sources, query=query, source_filter=source or "all", overall_timeout=30,
                per_source_limits={"cn-registry": capped})

        # Dedupe by identifier, preferring higher trust (mirrors unified_search).
        _rank = {"builtin": 2, "trusted": 1, "community": 0}
        seen = {}
        for r in all_results:
            prev = seen.get(r.identifier)
            if prev is None or _rank.get(r.trust_level, 0) > _rank.get(prev.trust_level, 0):
                seen[r.identifier] = r
        deduped = list(seen.values())[:capped]

        return {
            "results": [_skill_meta_to_payload(m) for m in deduped], "source_counts": source_counts,
            "timed_out": timed_out, "installed": _installed_hub_identifiers(profile)}

    with http_failure("skills hub search failed", 502, "Hub search failed"):
        return await asyncio.to_thread(_run)


async def _hub_lookup(fn, ident: str, log_msg: str, prefix: str):
    """Run ``fn`` off-loop; any failure -> 502 ``"<prefix>: <exc>"``, None -> 404."""
    with http_failure(log_msg, 502, prefix):
        result = await asyncio.to_thread(fn)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Skill not found: {ident}")
    return result


_PREVIEW_BYTES = 256 * 1024


def _preview_file(file: str, files: dict[str, str | bytes]) -> dict:
    """Select only a manifest member. Never interpret a request as a host path."""
    value = files.get(file)
    if not isinstance(value, (bytes, str)):
        raise HTTPException(status_code=404, detail="File not found in skill bundle")
    data = value.encode("utf-8", "surrogatepass") if isinstance(value, str) else value
    truncated = len(data) > _PREVIEW_BYTES
    content = None
    if b"\0" not in data:
        # Validate the whole member in bounded chunks. Keep only complete code
        # points in the first chunk, even if a character spans the byte limit.
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            content = decoder.decode(data[:_PREVIEW_BYTES], final=not truncated)
            for start in range(_PREVIEW_BYTES, len(data), _PREVIEW_BYTES):
                end = start + _PREVIEW_BYTES
                decoder.decode(data[start:end], final=end >= len(data))
        except UnicodeDecodeError:
            content = None
    return {"file": file, "content": content, "size_bytes": len(data),
            "truncated": truncated, "is_binary": content is None}


@hub_router.get("/api/skills/hub/preview")
async def preview_skill_hub(identifier: str = "", profile: Optional[str] = None, file: Optional[str] = None):
    """Preview a skill manifest or one UTF-8 file (binary content is null), without installing."""
    ident = require(identifier, "identifier is required")
    if file is not None:
        try:
            if "\0" in file or _validate_bundle_rel_path(file) != file:
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid relative skill file path") from None

    def _run():
        meta, bundle, _src = _resolve_hub_skill(ident, profile)
        if not bundle and not meta:
            return None

        files = (bundle.files or {}) if bundle else {}
        if file is not None:
            return _preview_file(file, files)

        skill_md = files.get("SKILL.md") or ""
        if isinstance(skill_md, bytes):
            try:
                skill_md = skill_md.decode("utf-8")
            except UnicodeDecodeError:
                skill_md = "(binary file)"

        m = meta or bundle
        return {
            "name": getattr(m, "name", ident), "description": getattr(m, "description", "") or "",
            "source": getattr(m, "source", "") or "",
            "identifier": getattr(m, "identifier", ident) or ident,
            "trust_level": getattr(m, "trust_level", "community") or "community",
            "repo": getattr(m, "repo", None), "tags": list(getattr(m, "tags", None) or []),
            "skill_md": skill_md, "files": sorted(files.keys())}

    return await _hub_lookup(_run, ident, "skills hub preview failed", "Hub preview failed")


@hub_router.get("/api/skills/hub/scan")
async def scan_skill_hub(identifier: str = "", profile: Optional[str] = None):
    """Install-time security scan of a hub skill WITHOUT installing it (the CLI's
    ``scan_skill`` / ``should_allow_install`` pipeline on a quarantined bundle);
    scoped to ``profile`` so the bundle resolves where an install would."""
    ident = require(identifier, "identifier is required")

    def _run():
        from tools.skills_hub_install import discard_quarantine, quarantine_bundle
        from tools.skills_guard import scan_skill, should_allow_install

        from hermes_cli.skills_hub import _scan_source_for_install

        # Config scope, not _profile_scope: quarantine + scan resolve through get_hermes_home(),
        # and holding _SKILLS_PROFILE_LOCK across the fetch would stall every dashboard request.
        with _config_profile_scope(profile):
            meta, bundle, matched_source = _resolve_hub_skill(ident, profile)
            if not bundle:
                return None

            scan_source, scan_trust = _scan_source_for_install(bundle, meta, ident, matched_source)

            tier1 = None
            q_path = quarantine_bundle(bundle)
            try:
                result = scan_skill(q_path, source=scan_source, trust_level=scan_trust)
                # Advisory SkillEvaluator Tier 1 second opinion: optional binary,
                # never blocks, errors degrade to no data (same as the CLI installer).
                try:
                    from tools.skillevaluator_scan import run_tier1_scan, tier1_advisory_enabled
                    if tier1_advisory_enabled():
                        t1 = run_tier1_scan(q_path)
                        if t1.available:
                            tier1 = {
                                "passed": t1.passed,
                                "incomplete_checks": t1.incomplete_checks,
                                "findings": [
                                    {
                                        "check": f.check, "validator": f.validator,
                                        "severity": f.severity, "message": f.message,
                                        "file": f.file, "line": f.line,
                                        "secrets_class": f.is_secrets_class}
                                    for f in t1.findings]}
                except Exception:
                    _log.debug("Tier 1 advisory scan skipped", exc_info=True)
            finally:
                discard_quarantine(q_path)

        # `allowed` may be None ("ask") for agent-created/dangerous gates.
        allowed, reason = should_allow_install(result, force=False)
        findings = [
            {
                "severity": f.severity, "category": f.category, "file": f.file,
                "line": f.line, "description": f.description}
            for f in result.findings]
        counts = {sev: 0 for sev in ("critical", "high", "medium", "low")}
        for f in result.findings:
            if f.severity in counts:
                counts[f.severity] += 1

        return {
            "name": result.skill_name,
            "identifier": ident,
            "source": result.source,
            "trust_level": result.trust_level,
            "verdict": result.verdict,
            "summary": result.summary,
            "policy": "allow" if allowed is True else "ask" if allowed is None else "block",
            "policy_reason": reason,
            "findings": findings,
            "severity_counts": counts,
            "tier1": tier1,  # None when the optional scanner isn't installed/enabled
        }

    return await _hub_lookup(_run, ident, "skills hub scan failed", "Hub scan failed")


@router.get("/api/skills")
async def get_skills(profile: Optional[str] = None, include_meta: bool = False):
    """Keep the list response by default. Metadata mode also covers profiles with no skills."""
    from agent.skill_utils import is_required_skill
    from tools.skills_hub import _skills_dir
    from tools.skills_sync import NO_BUNDLED_SKILLS_MARKER
    from tools.skills_tool import find_all_skills
    from hermes_cli.skills_config import get_disabled_skills
    from tools.skill_usage import (
        _external_skill_names, _read_bundled_names, _read_hub_installed_names, activity_count, load_usage)

    def _run():
        with _config_profile_scope(profile):
            opted_out = (get_hermes_home() / NO_BUNDLED_SKILLS_MARKER).exists()
            config = load_config()
            disabled = get_disabled_skills(config)
            skills = find_all_skills(skip_disabled=True)
            usage = load_usage()
            pinned = {name for name, record in usage.items() if record.get("pinned")}
            skills_root = _skills_dir().resolve()
            # Set-based provenance (same classification as skill_usage.provenance,
            # without a per-skill manifest read): hub > bundled > external > agent.
            # "external" is mounted from skills.external_dirs and absent locally —
            # externally authored, NOT learned. "agent" covers agent-authored AND
            # local hand-made skills — the ones the user may edit/delete from the
            # UI; external skills keep their in-place foreground edit rights
            # regardless of label (commit 8c8fc6c1ec).
            bundled_names = _read_bundled_names()
            hub_names = _read_hub_installed_names()
            hub_paths, hub_path_names = _hub_installed_resolved_paths()
            unmapped_hub_names = hub_names - hub_path_names
            external_names = _external_skill_names() - bundled_names - hub_names
            locked_dirs, dir_by_name = _locked_index()
        for s in skills:
            s["opt_out_bundled_skills"] = opted_out
            required = is_required_skill(s["name"])
            s["locked"] = dir_by_name.get(s["name"], s["name"]) in locked_dirs
            s["required"] = required
            s["enabled"] = True if required else (s["name"] not in disabled)
            s["usage"] = activity_count(usage.get(s["name"], {}))
            row_path: Optional[Path] = None
            if s.get("source_path"):
                with suppress(OSError):
                    row_path = Path(s["source_path"]).resolve()
            s["pinned"] = False
            if pinned:
                rel = (row_path.relative_to(skills_root).as_posix()
                       if row_path is not None and row_path.is_relative_to(skills_root) else None)
                entry = hub_paths.get(row_path, {}) if row_path else {}
                aliases = _skill_policy_candidates(s["name"], row_path, rel, entry.get("name"), entry)
                s["pinned"] = not pinned.isdisjoint(aliases)
            is_hub = (
                (row_path in hub_paths or s["name"] in unmapped_hub_names)
                if row_path is not None
                else (s["name"] in hub_names)
            )
            s["provenance"] = (
                "hub" if is_hub
                else "bundled" if s["name"] in bundled_names
                else "external" if s["name"] in external_names
                else "agent")
        if include_meta:
            return {"skills": skills, "opt_out_bundled_skills": opted_out}
        return skills

    return await asyncio.to_thread(_run)


@router.post("/api/skills/sync")
async def sync_bundled_skills(body: Optional[SkillSyncRequest] = None, profile: Optional[str] = None):
    """Sync this profile's bundle, preserving its opt-out unless explicitly cleared."""
    from tools.skills_sync import NO_BUNDLED_SKILLS_MARKER, sync_profile_skills

    def _run():
        home = get_hermes_home()
        _assert_safe_profile_skills_tree(home)
        try:
            result = sync_profile_skills(clear_opt_out=body.clear_opt_out if body else False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Profile no longer exists.") from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=409, detail="Another skill installation is in progress.") from exc
        _clear_skills_prompt_cache()
        return {
            "ok": True, "profile": profile_name_for_home(home) or "custom",
            "copied": result["copied"], "updated": result["updated"], "skipped": result["skipped"],
            "opt_out_bundled_skills": (home / NO_BUNDLED_SKILLS_MARKER).exists(),
        }

    with http_failure("Bundled skills sync failed", 500, detail="Could not sync bundled skills."):
        return await scoped_to_thread(profile, _run)


def _hub_installed_resolved_paths() -> tuple[dict[Path, dict], set[str]]:
    """Index the active profile's hub entries once for both provenance and usage aliases."""
    from tools.skills_hub import HubLockFile
    from tools.skills_hub_install import _resolve_lock_install_path

    resolved_paths: dict[Path, dict] = {}
    lock_names: set[str] = set()
    with suppress(Exception):
        for entry in HubLockFile().list_installed():
            entry_name = entry.get("name") or ""
            if not entry_name:
                continue
            with suppress(ValueError, OSError):
                resolved_paths[_resolve_lock_install_path(entry.get("install_path") or "", entry_name)] = entry
                lock_names.add(entry_name)
    return resolved_paths, lock_names


def _locked_index() -> tuple[set, dict]:
    """(locked directory names, load name -> directory name) for the ``locked`` row flag.
    Locks are keyed by the skill's DIRECTORY (what the write guards resolve to) while rows
    carry the load name. A corrupt sidecar reads as unlocked here (``locked_skill_names`` is
    best-effort); the write guards decide enforcement."""
    from tools.skill_usage import locked_skill_names
    locked = set(locked_skill_names())
    if not locked:
        return set(), {}
    from tools.skills_tool import _skill_catalog
    return locked, {e["load_name"]: e["path"].parent.name
                    for e in _skill_catalog(skip_disabled=True) if e.get("load_name")}


@router.put("/api/skills/lock")
async def lock_skill(body: SkillLock, profile: Optional[str] = None):
    """Lock/unlock a skill against AGENT edits (same record as ``hermes curator lock``).
    The user's own edits (this dashboard's editor, their editor) stay allowed."""
    from tools import skill_usage
    from tools.skill_manager_tool import _find_skill

    def _run():
        with config_write_scope(body.profile or profile):
            existing = _find_skill(body.name)
            if existing is None:
                raise HTTPException(status_code=404, detail=f"Skill '{body.name}' not found.")
            key = existing["path"].name
            if not skill_usage.set_locked(key, body.locked):
                verb = "lock" if body.locked else "unlock"
                raise HTTPException(
                    status_code=500,
                    detail=f"Could not {verb} '{key}': skills/.usage.json is damaged or not writable.")
        return {"ok": True, "name": body.name, "locked": body.locked}

    return await asyncio.to_thread(_run)


@router.put("/api/skills/toggle")
async def toggle_skill(body: SkillToggle, profile: Optional[str] = None):
    from agent.skill_utils import is_required_skill
    from hermes_cli.skills_config import get_disabled_skills, save_disabled_skills

    def _run():
        if not body.enabled and is_required_skill(body.name):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "required_skill_locked",
                    "skill": body.name,
                    "message": f"技能「{body.name}」为系统必选技能，无法停用。",
                },
            )
        with config_write_scope(body.profile or profile):
            config = load_config()
            disabled = get_disabled_skills(config)
            if body.enabled:
                disabled.discard(body.name)
            else:
                disabled.add(body.name)
            save_disabled_skills(config, disabled)
        return {"ok": True, "name": body.name, "enabled": body.enabled}

    return await asyncio.to_thread(_run)


@router.get("/api/skills/bundled")
async def get_bundled_skills_switch(profile: Optional[str] = None):
    """[CN-fork] P-150: whether every built-in skill is switched off, and what "restore" goes back to."""
    from hermes_cli.bundled_skills_switch import switch_status

    return await scoped_to_thread(profile, lambda: switch_status(load_config()))


@router.put("/api/skills/bundled")
async def set_bundled_skills_switch(body: BundledSkillsSwitch, profile: Optional[str] = None):
    """[CN-fork] P-150: switch all built-in skills, or one category's *names*, with a single config write."""
    from hermes_cli.bundled_skills_switch import apply_switch

    def _run():
        with config_write_scope(body.profile or profile):
            try:
                return {"ok": True, **apply_switch(load_config(), body.action, body.names)}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    return await asyncio.to_thread(_run)


@router.get("/api/skills/content")
async def get_skill_content(name: str, profile: Optional[str] = None):
    """Raw SKILL.md text for the dashboard editor."""
    from tools.skill_manager_tool import _find_skill

    def _read():
        found = _find_skill(name)
        if not found:
            raise HTTPException(status_code=404, detail=f"Skill '{name}' not found.")
        skill_md = found["path"] / "SKILL.md"
        if not skill_md.exists():
            raise HTTPException(status_code=404, detail=f"Skill '{name}' has no SKILL.md.")
        try:
            content = skill_md.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {"name": name, "content": content, "path": str(skill_md)}

    return await scoped_to_thread(profile, _read)


@router.post("/api/skills")
async def create_skill(body: SkillCreate, profile: Optional[str] = None):
    """Create a skill via the agent's ``skill_manage`` write path, minus the
    write-approval gate — an authenticated dashboard write IS the user.
    Profile from the body or ``?profile=``, like the rest of ``/api/skills``."""
    from tools.skill_manager_tool import _create_skill

    result = await scoped_to_thread(
        body.profile or profile, lambda: _create_skill(body.name, body.content, body.category or None))
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Failed to create skill."))
    _clear_skills_prompt_cache()
    return result


@router.put("/api/skills/content")
async def update_skill_content(body: SkillContentUpdate, profile: Optional[str] = None):
    """Replace the SKILL.md of an existing skill (full rewrite) from the editor."""
    from tools.skill_manager_tool import _edit_skill

    result = await scoped_to_thread(body.profile or profile, lambda: _edit_skill(body.name, body.content))
    if not result.get("success"):
        err = result.get("error", "Failed to update skill.")
        status = 404 if "not found" in str(err).lower() else 400
        raise HTTPException(status_code=status, detail=err)
    _clear_skills_prompt_cache()
    return result


def _validate_delete_skill_name(raw_name: str) -> str:
    """Validate ``DELETE /api/skills?name=...`` against empty and traversal inputs."""
    from utils.path_safety import has_traversal_component

    if raw_name != raw_name.strip():
        raise HTTPException(status_code=400, detail="Skill names cannot start or end with whitespace.")
    skill_name = require(raw_name, "name is required")
    if (
        "\x00" in skill_name
        or "\\" in skill_name
        or ":" in skill_name
        or skill_name.startswith("/")
        or has_traversal_component(skill_name)
    ):
        raise HTTPException(status_code=400, detail=f"Invalid skill name: '{skill_name}'.")
    return skill_name


def _read_catalog_skill_names(skill_md: Path, fallback: str) -> tuple[str, Optional[str]]:
    """Parse ``SKILL.md`` frontmatter identically to ``GET /api/skills`` (YAML + ``MAX_NAME_LENGTH``).

    Returns ``(catalog_name, raw_name_if_truncated)``.
    """
    from agent.skill_utils import parse_frontmatter
    from tools.skills_tool_plugin import MAX_NAME_LENGTH, _read_skill_text

    try:
        frontmatter, _body = parse_frontmatter(_read_skill_text(skill_md)[:4000])
    except OSError:
        return fallback[:MAX_NAME_LENGTH], None
    raw = frontmatter.get("name")
    if isinstance(raw, str) and raw:
        truncated = raw[:MAX_NAME_LENGTH]
        return truncated, (raw if len(raw) > MAX_NAME_LENGTH else None)
    if raw is not None and not isinstance(raw, (dict, list, bool)):
        text = str(raw)
        if text:
            truncated = text[:MAX_NAME_LENGTH]
            return truncated, (text if len(text) > MAX_NAME_LENGTH else None)
    return fallback[:MAX_NAME_LENGTH], None


def _index_hub_locks(skill_name: str):
    """Return ``(hub_by_resolved, orphan_entries, dirty_orphan_entries)`` for ``HubLockFile``."""
    from tools.skills_hub import HubLockFile
    from tools.skills_hub_install import _resolve_lock_install_path

    hub_by_resolved: dict[Path, tuple[str, dict]] = {}
    orphan_entries: list[tuple[str, dict, str, Path]] = []
    dirty_orphan_entries: list[tuple[str, dict, str, Path]] = []
    for entry in HubLockFile().list_installed():
        entry_name = entry.get("name") or ""
        if not entry_name:
            continue
        entry_rel = entry.get("install_path") or ""
        try:
            entry_path = _resolve_lock_install_path(entry_rel, entry_name)
        except ValueError as exc:
            if skill_name in (entry_name, entry_rel):
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            continue
        if entry_path.is_dir() and (entry_path / "SKILL.md").is_file():
            hub_by_resolved[entry_path] = (entry_name, entry)
        elif _is_absent_or_empty_dir(entry_path):
            orphan_entries.append((entry_name, entry, entry_rel, entry_path))
        else:
            dirty_orphan_entries.append((entry_name, entry, entry_rel, entry_path))
    return hub_by_resolved, orphan_entries, dirty_orphan_entries


def _scan_delete_candidates(skill_name: str):
    """Scan local and external skill roots for targets matching *skill_name*."""
    from agent.skill_utils import get_all_skills_dirs, is_external_skill_path
    from tools.skill_manager_tool import _iter_skill_dirs, _skills_dir

    local_root = _skills_dir().resolve()
    local_matches: dict[Path, tuple[Path, Path, str]] = {}
    external_matches: dict[Path, tuple[Path, Path]] = {}
    explicit_path = "/" in skill_name

    for root in get_all_skills_dirs():
        if not root.exists():
            continue
        is_local_root = root.resolve() == local_root
        is_ext_root = (not is_local_root) and is_external_skill_path(root)
        for skill_dir in _iter_skill_dirs(root):
            rel_posix = skill_dir.relative_to(root).as_posix()
            if explicit_path:
                matched = is_local_root and rel_posix == skill_name
            else:
                fm_name, _raw_full = _read_catalog_skill_names(skill_dir / "SKILL.md", fallback=skill_dir.name)
                matched = skill_dir.name == skill_name or fm_name == skill_name
            if not matched:
                continue
            resolved = skill_dir.resolve()
            if is_ext_root or is_external_skill_path(skill_dir):
                external_matches.setdefault(resolved, (skill_dir, root))
            else:
                local_matches.setdefault(resolved, (skill_dir, root, rel_posix))
    return local_matches, external_matches


def _resolve_delete_target(
    skill_name: str,
) -> tuple[Optional[Path], Optional[Path], Optional[str], Optional[str], Optional[dict]]:
    """Disambiguate *skill_name* across local agent, hub, and external roots.

    Returns ``(skill_dir, containing_root, rel_posix, lock_key, lock_entry)``.
    Raises 409 when a bare selector matches multiple distinct local/hub skills
    or points to a non-empty hub directory missing ``SKILL.md``.
    """
    hub_by_resolved, orphan_entries, dirty_orphan_entries = _index_hub_locks(skill_name)
    local_matches, external_matches = _scan_delete_candidates(skill_name)
    explicit = "/" in skill_name
    orphan_matches = [o for o in orphan_entries if (o[2] == skill_name if explicit else o[0] == skill_name)]
    dirty_matches = [d for d in dirty_orphan_entries if (d[2] == skill_name if explicit else d[0] == skill_name)]
    if len(local_matches) + len(orphan_matches) + len(dirty_matches) > 1:
        labels = sorted(
            [rel for _dir, _root, rel in local_matches.values()]
            + [f"{rel or name} (hub)" for name, _entry, rel, _path in (*orphan_matches, *dirty_matches)]
        )
        raise HTTPException(
            status_code=409,
            detail=f"Ambiguous skill name '{skill_name}' matches multiple skills ({', '.join(labels)}); "
                   "specify the full relative path.",
        )
    if len(dirty_matches) == 1:
        entry_name, _entry, entry_rel, _entry_path = dirty_matches[0]
        raise HTTPException(
            status_code=409,
            detail=f"Hub skill '{entry_name}' directory '{entry_rel or entry_name}' is missing SKILL.md "
                   "but still contains files; refusing to delete user data.",
        )
    if len(local_matches) == 1:
        resolved, (skill_dir, root, rel_posix) = next(iter(local_matches.items()))
        hub_hit = hub_by_resolved.get(resolved)
        return (
            skill_dir,
            root,
            rel_posix,
            hub_hit[0] if hub_hit else None,
            hub_hit[1] if hub_hit else None,
        )
    if len(orphan_matches) == 1:
        entry_name, entry, entry_rel, entry_path = orphan_matches[0]
        if entry_path.exists():
            from tools.skills_hub import _skills_dir

            return entry_path, _skills_dir().resolve(), entry_rel or entry_name, entry_name, entry
        return None, None, entry_rel or entry_name, entry_name, entry
    if external_matches:
        skill_dir, root = next(iter(external_matches.values()))
        return skill_dir, root, None, None, None
    return None, None, None, None, None


def _skill_policy_candidates(
    skill_name: str,
    skill_dir: Optional[Path],
    rel_posix: Optional[str],
    lock_key: Optional[str],
    lock_entry: Optional[dict] = None,
) -> set[str]:
    """Every alias under which a skill may be recorded in required, bundled, or usage sidecars."""
    candidates = {skill_name, Path(skill_name).name}
    if rel_posix:
        candidates.add(rel_posix)
    if lock_key:
        candidates.add(lock_key)
    if lock_entry and lock_entry.get("install_path"):
        candidates.add(str(lock_entry["install_path"]))
    if skill_dir is not None:
        candidates.add(skill_dir.name)
        skill_md = skill_dir / "SKILL.md"
        if skill_md.is_file():
            catalog_name, raw_full = _read_catalog_skill_names(skill_md, fallback=skill_dir.name)
            candidates.add(catalog_name)
            if raw_full:
                candidates.add(raw_full)
    return {c for c in candidates if c}


def _surviving_skill_usage_keys() -> set[str]:
    """Usage keys still claimed by surviving local or hub-registered skills in the active profile."""
    from tools.skill_manager_tool import _iter_skill_dirs, _skills_dir
    from tools.skills_hub import HubLockFile

    keys: set[str] = set()
    with suppress(Exception):
        for entry in HubLockFile().list_installed():
            if entry_name := entry.get("name"):
                keys.add(str(entry_name))
            if entry_rel := entry.get("install_path"):
                keys.add(str(entry_rel))
    local_root = _skills_dir()
    if local_root.exists():
        for skill_dir in _iter_skill_dirs(local_root):
            keys.add(skill_dir.name)
            keys.add(skill_dir.relative_to(local_root).as_posix())
            skill_md = skill_dir / "SKILL.md"
            if skill_md.is_file():
                catalog_name, raw_full = _read_catalog_skill_names(skill_md, fallback=skill_dir.name)
                keys.add(catalog_name)
                if raw_full:
                    keys.add(raw_full)
    return keys


def _assert_skill_deletable(
    skill_name: str,
    skill_dir: Optional[Path],
    containing_root: Optional[Path],
    rel_posix: Optional[str],
    lock_key: Optional[str],
    lock_entry: Optional[dict],
) -> set[str]:
    """Enforce required, existence, redirect, bundled, external, and locked/pinned redlines (fail closed)."""
    from agent.skill_utils import is_external_skill_path, is_required_skill
    from tools import skill_usage

    candidates = _skill_policy_candidates(skill_name, skill_dir, rel_posix, lock_key, lock_entry)
    if any(is_required_skill(c) for c in candidates):
        raise HTTPException(
            status_code=403,
            detail=f"Skill '{skill_name}' is a required system skill and cannot be deleted.",
        )
    if lock_key is None and skill_dir is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_name}' not found.")
    if lock_key is None and skill_dir is not None and is_external_skill_path(skill_dir):
        raise HTTPException(
            status_code=403,
            detail=f"External skill '{skill_name}' lives in an external directory and cannot be deleted.",
        )
    if skill_dir is not None and containing_root is not None:
        _assert_no_redirect_below(containing_root, skill_dir, skill_name)
    bundled_names = skill_usage._read_bundled_names()
    if any(c in bundled_names for c in candidates):
        raise HTTPException(
            status_code=403,
            detail=f"Bundled skill '{skill_name}' cannot be deleted; disable it instead.",
        )
    _assert_usage_allows_mutation(candidates, skill_name, check_pinned=True)
    return candidates


def _delete_hub_skill_locked(skill_name: str, lock_key: str, profile_home: Path) -> str:
    """Uninstall a hub-registered skill under ``hub_install_lock()`` after re-checking all guards."""
    from tools.skills_hub_install import uninstall_skill

    with ExitStack() as stack:
        _acquire_hub_lock(stack, lock_key)
        _assert_safe_profile_skills_tree(profile_home)
        skill_dir, root, rel_posix, live_key, live_entry = _resolve_delete_target(skill_name)
        if live_entry is None or live_key is None:
            raise HTTPException(status_code=404, detail=f"Skill '{skill_name}' not found.")
        _assert_skill_deletable(skill_name, skill_dir, root, rel_posix, live_key, live_entry)
        ok, msg = uninstall_skill(live_key)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return msg


def _delete_agent_skill_locked(skill_name: str, lock_target: str, profile_home: Path) -> str:
    """Synchronously delete a local user/agent skill under its mutation lock (foreground hard delete)."""
    from tools import skill_usage
    from tools.skill_manager_tool import _delete_skill, _skill_mutation_lock
    from tools.skill_provenance import reset_current_write_origin, set_current_write_origin

    with _skill_mutation_lock(lock_target):
        _assert_safe_profile_skills_tree(profile_home)
        skill_dir, root, rel_posix, live_key, live_entry = _resolve_delete_target(skill_name)
        if live_entry is not None and live_key is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Skill '{skill_name}' ownership changed to hub; retry delete.",
            )
        candidates_to_forget = _assert_skill_deletable(skill_name, skill_dir, root, rel_posix, None, None)
        delete_selector = rel_posix or skill_name
        origin_token = set_current_write_origin("foreground")
        try:
            result = _delete_skill(delete_selector)
        finally:
            reset_current_write_origin(origin_token)
        if not result.get("success"):
            err = str(result.get("error") or f"Failed to delete skill '{skill_name}'.")
            low = err.lower()
            status = (
                403 if "essential" in low
                else 409 if ("pinned" in low or "locked" in low)
                else 404 if "not found" in low
                else 400
            )
            raise HTTPException(status_code=status, detail=err)
        surviving_keys = _surviving_skill_usage_keys()
        for key in candidates_to_forget - surviving_keys:
            with suppress(Exception):
                skill_usage.forget(key)
        return str(result.get("message") or f"Skill '{skill_name}' deleted.")


def _delete_skill_sync(skill_name: str, target_profile: Optional[str]) -> dict:
    with _offline_profile_home_scope(target_profile) as effective_home:
        _assert_safe_profile_skills_tree(effective_home)
        skill_dir, root, rel_posix, lock_key, lock_entry = _resolve_delete_target(skill_name)
        _assert_skill_deletable(skill_name, skill_dir, root, rel_posix, lock_key, lock_entry)
        if lock_entry is not None and lock_key is not None:
            msg = _delete_hub_skill_locked(skill_name, lock_key, effective_home)
            provenance = "hub"
        else:
            lock_target = (skill_dir.name if skill_dir is not None else skill_name)
            msg = _delete_agent_skill_locked(skill_name, lock_target, effective_home)
            provenance = "agent"
        _clear_skills_prompt_cache()

    return {"ok": True, "name": skill_name, "provenance": provenance, "message": msg}


@router.delete("/api/skills")
async def delete_skill(name: str = "", profile: Optional[str] = None):
    """[CN-fork] P-215: synchronously delete a user-created or hub-installed skill in ``profile``."""
    skill_name = _validate_delete_skill_name(name)
    target_profile = destructive_profile(profile, "DELETE /api/skills")
    with http_failure("skill delete failed", 500, "Failed to delete skill"):
        return await asyncio.to_thread(_delete_skill_sync, skill_name, target_profile)
