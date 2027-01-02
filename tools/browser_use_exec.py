"""Visual-mode ``browser_exec`` orchestration (only reached when mode == 'visual').

Classic ``browser_exec`` never enters this module. All host state is persisted under
``<flow_dir>`` before subprocess launch where required by the budget/freeze contract.
"""

from __future__ import annotations

import copy
import logging
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from hermes_constants import get_hermes_home, hermes_home_key
from tools import browser_use_cli as bu
from tools.browser_harness_dirs import daemon_identity
from tools.browser_launcher_holders import records_lock
from tools.browser_use_contract import ContractError
from tools.browser_use_flow import (
    apply_and_record_readback,
    focused_supervisor_for_task,
    pending_dialogs_for_task,
    prior_frame_for_readback,
    recovery_is_read_only,
    save_flow,
    settle_inflight_uploads,
    write_progress_json,
)
from tools.browser_use_flow_budget import (
    RESERVED_SAVE_MESSAGE,
    budget_snapshot,
    closeout_budget,
    code_digest,
    repeated_in_closeout_hit,
    save_reserved_hit,
)
from tools.browser_use_flow_io import atomic_write_json, flow_dir_for, load_flow
from tools.browser_use_flow_local import run_local_report
from tools.browser_use_flow_post import post_process_batch
from tools.browser_use_flow_pre import visual_entry_refusal
from tools.browser_use_gate import PolicyGate
from tools.browser_use_guard import guard_config_from_workflow, inject_guard_supervisor
from tools.browser_use_preamble import render_preamble
from tools.registry import tool_error

logger = logging.getLogger(__name__)


def _gate_error(msg: str, code: str, status: str = "rejected", budget: Optional[dict] = None) -> str:
    extra = {"budget": budget} if budget else {}
    return tool_error(msg, code=code, status=status, commands=0, **extra)


def _runtime_visual(cfg: dict) -> bool:
    native = bu._lazy_call("tools.vision_tools", "_should_use_native_vision_fast_path", False, "")
    lp = bu._lazy_call("tools.browser_lightpanda", "lightpanda_engine_status", (False, ""), "")
    is_lp = bool(isinstance(lp, (tuple, list)) and lp and lp[0])
    return bool(native and not is_lp)


def _has_len2(v: Any) -> bool:
    return isinstance(v, (list, tuple)) and len(v) == 2 and bool(v[0]) and bool(v[1])


def _valid_coord_frame(frame: Any) -> bool:
    return (isinstance(frame, dict) and _has_len2(frame.get("model_size"))
            and _has_len2(frame.get("css_viewport")) and _has_len2(frame.get("orig_size")))


def _flow_has_unknown_uploads(flow_dir: Path) -> bool:
    from tools.browser_use_flow_io import read_json
    data = read_json(flow_dir / "uploads.json", None)
    if not isinstance(data, dict):
        return False
    return any(
        isinstance(m, dict) and any(st in ("unknown", "in_flight") for st in m.values())
        for m in data.values()
    )


def _fresh_prior_frame(flow: dict, cfg: dict, task_id: Optional[str] = None, flow_dir: Any = None) -> bool:
    """Reusable main frame: file exists, URL unchanged, fresh enough, no pending dialog, no unknown upload."""
    f = flow.get("frame")
    if not isinstance(f, dict) or not f.get("sha256") or not f.get("path"):
        return False
    if not Path(f["path"]).is_file():
        return False
    if flow.get("last_url") and flow.get("last_url") != f.get("url"):
        return False
    max_age = float(cfg.get("frame_seconds") if cfg.get("frame_seconds") is not None else 180)
    if max_age <= 0 or (time.time() - float(f.get("captured_at") or 0)) > max_age:
        return False
    if pending_dialogs_for_task(task_id):
        return False
    fd = Path(flow_dir) if flow_dir is not None else Path(f["path"]).parent.parent
    return not _flow_has_unknown_uploads(fd)


def _routed_is_real_profile(env: Optional[dict]) -> bool:
    if not env or not env.get("BU_CDP_URL"):
        return False
    try:
        from tools.browser_launcher import get_browser
        from tools.browser_session_real_profile import real_profile_key
        rb = get_browser(real_profile_key())
        return bool(rb is not None and getattr(rb, "cdp_url", None) == env.get("BU_CDP_URL"))
    except (ImportError, KeyError, TypeError):
        return False


def _pin_viewport_allowed(runtime_visual: bool, cfg_browser: dict, local: bool,
                          env: Optional[dict] = None) -> bool:
    """Pin only on non-override, non-real-profile visual routes; never resize user-watched Chrome."""
    if not runtime_visual or local:
        return False
    override = bu._quiet(lambda: _raw_cdp_override(), "", "cdp override lookup failed")
    if override or cfg_browser.get("cdp_url") or _routed_is_real_profile(env):
        return False
    return not (env and env.get("_hermes_operator_cdp_env"))


def _raw_cdp_override() -> str:
    from tools.browser_session_cdp import get_cdp_override_raw
    return str(get_cdp_override_raw() or "")


def _make_upload_manager(flow_dir: Path, task_id: Optional[str], workspace: Optional[str],
                         cfg: dict, browser_fs_mode: str, session_id: Optional[str] = None,
                         session: str = ""):
    if not (cfg.get("upload_ledger") and cfg.get("mode") == "visual"):
        return None
    from tools.browser_use_uploads import UploadLedgerManager
    return UploadLedgerManager(
        flow_dir=flow_dir, task_id=task_id, workspace=workspace,
        extra_roots=list(cfg.get("upload_allowed_roots") or []),
        max_bytes=int(float(cfg.get("max_upload_mb") or 100) * 1024 * 1024),
        browser_fs_mode=browser_fs_mode, session_id=session_id, session=session,
    )


def _browser_fs_mode(local_sidecar: bool, local: bool, cfg_browser: dict) -> str:
    if cfg_browser.get("cdp_url") or bu._quiet(_raw_cdp_override, "", ""):
        return "remote_or_unknown"
    if _terminal_placement_is_container():
        return "remote_or_unknown"
    if local_sidecar or local:
        return "host_local"
    from tools.browser_session_cloud import get_cloud_provider
    if get_cloud_provider() is not None:
        return "remote_or_unknown"
    if bu._lazy_call("tools.browser_lightpanda", "using_lightpanda_engine", False, ""):
        return "remote_or_unknown"
    return "host_local"


def _terminal_placement_is_container() -> bool:
    def probe() -> bool:
        from tools.bot_desktop.placement import resolve
        pl = resolve()
        return str(getattr(pl, "where", "")) == "terminal"
    return bool(bu._quiet(probe, False, "placement probe failed"))


def run_visual_exec(*, code: str, session: str = "", timeout_s: int = 300,
                    task_id: Optional[str] = None, local: bool = False,
                    goal: Optional[str] = None, readback: Optional[dict] = None,
                    save: bool = False, save_requested: bool = False,
                    todo: Optional[str] = None, final_result: Optional[dict] = None,
                    session_id: Optional[str] = None):
    refusal = visual_entry_refusal(code, session=session, goal=goal, readback=readback, save=save,
                                  save_requested=save_requested, todo=todo, final_result=final_result)
    if refusal:
        return refusal
    cfg = bu._workflow_cfg()
    owning_home = str(get_hermes_home())
    fd = flow_dir_for(session_id=session_id, task_id=task_id, session=session, home=owning_home)
    with records_lock(fd, blocking=False) as held:
        if not held:
            return _gate_error("Another browser batch is already running for this task; retry after it finishes.",
                               "browser_busy")
        return _locked_batch(
            fd=fd, cfg=cfg, code=code, session=session or "", timeout_s=timeout_s,
            task_id=task_id, local=bool(local), goal=goal, readback=readback, save=bool(save),
            save_requested=bool(save_requested), todo=todo, final_result=final_result,
            session_id=session_id, owning_home=owning_home)


def _locked_batch(*, fd: Path, cfg: dict, code: str, session: str, timeout_s: int,
                  task_id: Optional[str], local: bool, goal: Optional[str],
                  readback: Optional[dict], save: bool, save_requested: bool,
                  todo: Optional[str], final_result: Optional[dict],
                  session_id: Optional[str], owning_home: str):
    flow = load_flow(fd)
    if not (fd / "readbacks.json").exists():
        atomic_write_json(fd / "readbacks.json", [])
    flow["key"] = {"session_id": session_id or "", "task_id": task_id or "default", "session": session}
    runtime_visual = _runtime_visual(cfg)
    used = int(flow.get("counters", {}).get("batches_used") or 0)
    limit = max(0, int(cfg.get("max_requests") or 0))

    freeze_resp = _freeze_check(fd, flow, code, final_result)
    if freeze_resp is not None:
        return freeze_resp

    flow["save_requested"] = bool(flow.get("save_requested")) or bool(save_requested)
    if goal:
        flow["goal"] = goal[:200]
    if todo is not None:
        flow["todo"] = todo
    save_flow(fd, flow)
    write_progress_json(fd, flow)

    if final_result is None and limit > 0 and used >= limit:
        return _gate_error("Browser workflow request budget exhausted; report final_result with code='' honestly.",
                           "budget_exhausted")

    changed_pre, rb_err = _apply_tool_param_readback(fd, flow, readback)
    if rb_err is not None:
        return rb_err
    save_flow(fd, flow)
    write_progress_json(fd, flow)

    if final_result is not None or code.strip() == "":
        return run_local_report(fd, flow, cfg, goal=goal, final_result=final_result,
                                session=session, runtime_visual=runtime_visual)

    budget_pre = closeout_budget(limit, used, bool(flow.get("save_requested")))
    if save_reserved_hit(flow_save_requested=bool(flow.get("save_requested")), save=save,
                         code=code, limit=limit, used=used):
        return _gate_error(RESERVED_SAVE_MESSAGE, "save_reserved", budget=budget_pre)
    if repeated_in_closeout_hit(budget=budget_pre, save=save, code=code, flow=flow,
                                code_hash=code_digest(code)):
        return _gate_error("Repeated program in closeout budget; change action or report honestly.",
                           "repeated_in_closeout", budget=budget_pre)

    return _route_and_spawn(
        fd=fd, flow=flow, cfg=cfg, code=code, session=session, timeout_s=timeout_s,
        task_id=task_id, local=local, goal=goal, save=save, session_id=session_id,
        owning_home=owning_home, runtime_visual=runtime_visual,
        used_before=used, limit=limit, readback_changed_pre=changed_pre)


def _freeze_check(fd: Path, flow: dict, code: str, final_result: Optional[dict]) -> Optional[str]:
    rec_ro = recovery_is_read_only(fd, flow)
    frozen = bool(flow.get("frozen")) or rec_ro
    if not frozen:
        return None
    if code.strip() == "" and final_result is not None:
        return None
    if rec_ro or flow.get("freeze_reason") == "recovery":
        return _gate_error("A previous action's effect is unknown; inspect the retained browser and run host "
                           "reconcile (/browser reconcile) before further input.",
                           "recovery_read_only", status="blocked")
    return _gate_error("Browser handoff is recorded for this flow; end browser work and report final_result, "
                       "or run host /browser resume to continue.", "frozen_handoff", status="blocked")


def _apply_tool_param_readback(fd: Path, flow: dict, readback: Optional[dict]) -> tuple[bool, Optional[str]]:
    if not readback:
        return False, None
    pre_f = prior_frame_for_readback(flow)
    if pre_f is None:
        return False, _gate_error("Readback requires a prior observed frame from this flow; run a batch that "
                                  "returns a viewport screenshot first.", "readback_no_prior_frame")
    try:
        changed, _ack = apply_and_record_readback(fd, flow, readback, pre_f)
        return changed, None
    except ContractError as exc:
        return False, _gate_error(str(exc), "invalid_readback")


def _resolve_route_env(code: str, session: str, task_id: Optional[str], local: bool, route_key: str) -> dict:
    verdict = bu._code_url_verdict(code)
    if verdict.blocked:
        return {"error": tool_error(verdict.blocked)}
    local_sidecar = verdict.local_sidecar if bu._URL_RE.search(code) else bu._exec_route_is_sidecar.get(route_key, False)
    cmd = bu._find_cli()
    if not cmd:
        return {"error": tool_error("browser-harness is missing from Hermes's Python environment. "
                                   "Run `hermes update` to re-sync it.")}
    env = bu._base_subprocess_env()
    had_operator_cdp = bu._has_cdp_env(env)
    if session:
        env["BU_NAME"] = session
    env, route_err, local_sidecar, generation = bu._route_exec_current(
        env, session, task_id, bool(local), local_sidecar, route_key)
    if route_err:
        return {"error": tool_error(route_err)}
    if local_sidecar:
        env["BU_NAME"] = bu._sidecar_daemon_name(session)
    bu._exec_route_is_sidecar[route_key] = local_sidecar
    local_engine = env.pop(bu._BOT_DESKTOP_BROWSER_SENTINEL, None)
    bu._exec_local_engine.set(local_engine)
    private_browser = env.pop(bu._PRIVATE_BROWSER_SENTINEL, None)
    from tools.browser_use_shot import ACTIVATE_NEVER
    activate_mode = env.pop(bu._CLOUD_BROWSER_SENTINEL, None) or ACTIVATE_NEVER
    workspace = bu._workspace_dir(task_id)
    if workspace:
        env["BH_AGENT_WORKSPACE"] = workspace
    if "BU_AUTOSPAWN" not in env and bu.is_legacy_browser_use_cloud_config(bu._read_browser_cfg()):
        env["BU_AUTOSPAWN"] = "1"
    return {
        "env": env, "cmd": cmd, "local_sidecar": local_sidecar, "generation": generation,
        "private_browser": bool(private_browser), "bot_desktop": bool(local_engine),
        "activate_mode": activate_mode, "workspace": workspace, "had_operator_cdp": had_operator_cdp,
    }


def _route_and_spawn(*, fd: Path, flow: dict, cfg: dict, code: str, session: str,
                     timeout_s: int, task_id: Optional[str], local: bool, goal: Optional[str],
                     save: bool, session_id: Optional[str], owning_home: str,
                     runtime_visual: bool, used_before: int, limit: int,
                     readback_changed_pre: bool):
    route_key = bu._backend_cache_key(task_id, session)
    r = _resolve_route_env(code, session, task_id, local, route_key)
    if "error" in r:
        return r["error"]

    bnum = used_before + 1
    flow["counters"]["batches_used"] = bnum
    save_flow(fd, flow)  # budget consumed and persisted BEFORE Popen (crash/timeout cannot refund)

    outer_timeout = bu._clamp_timeout(timeout_s)
    batch_cfg_s = float(cfg.get("batch_timeout_s") or 120)
    inner_s = min(batch_cfg_s, outer_timeout - 15) if outer_timeout >= 30 else outer_timeout * 0.8
    inner_s = max(0.5, inner_s)

    bdir, fdir = fd / "batches", fd / "frames"
    code_path = bdir / f"batch-{bnum:04d}.code.py"
    code_path.write_text(code, encoding="utf-8")
    page_budget = budget_snapshot(limit, used_before, bool(flow.get("save_requested")))
    page_state = {
        "progress": {"todo": flow.get("todo") or "", "pending_goals": flow.get("pending_goals") or {}},
        "url": flow.get("last_url") or "", "viewport": flow.get("viewport") or {},
        "budget": page_budget or {}, "frame_sha256": (flow.get("frame") or {}).get("sha256") or "",
        "readback": flow.get("readback") or {},
    }
    atomic_write_json(fd / "page_state.json", page_state)

    guard_cfg = guard_config_from_workflow(cfg)
    inject_guard_supervisor(task_id, guard_cfg.get("script") or "")

    browser_cfg = bu._read_browser_cfg()
    vp = cfg.get("viewport") or {}
    pin_vp = (_pin_viewport_allowed(runtime_visual, browser_cfg, local, r["env"])
              and not r.get("had_operator_cdp") and bool(vp.get("width") and vp.get("height")))
    pre_frame = copy.deepcopy(flow.get("frame"))
    coord_mode = "model" if (runtime_visual and _valid_coord_frame(pre_frame)) else "css"

    upload_mgr = _make_upload_manager(fd, task_id, r["workspace"], cfg,
                                      _browser_fs_mode(r["local_sidecar"], local, browser_cfg),
                                      session_id=session_id, session=session)
    upload_ledger_on = upload_mgr is not None
    page_cfg = {
        "flow_dir": str(fd), "code_path": str(code_path),
        "batch_json_path": str(bdir / f"batch-{bnum:04d}.json"),
        "batch_partial_json_path": str(bdir / f"batch-{bnum:04d}.partial.json"),
        "ctx_path": str(fd / "ctx.json"), "page_state_path": str(fd / "page_state.json"),
        "frame_base": str(fdir / f"frame-{bnum:04d}.orig"),
        "frame_meta_path": str(fdir / f"frame-{bnum:04d}.json"),
        "frame_seq": bnum, "prev_frame": pre_frame or {}, "prev_readback": flow.get("readback") or {},
        "coordinate_mode": coord_mode, "runtime_visual": runtime_visual,
        "pin_viewport": bool(pin_vp), "activate_for_capture": bool(pin_vp),
        "viewport": {"width": vp.get("width"), "height": vp.get("height")},
        "device_scale_factor": cfg.get("device_scale_factor") or 1,
        "capture_frame": bool(runtime_visual),
        "force_initial_frame": not _fresh_prior_frame(flow, cfg, task_id=task_id, flow_dir=fd),
        "pre_last_url": flow.get("last_url") or "",
        "deadline_s": inner_s, "outer_remaining_s": outer_timeout,
        "gate": None, "guard": guard_cfg, "upload_ledger": upload_ledger_on,
        "max_upload_mb": cfg.get("max_upload_mb") or 100,
        "page_budget": page_budget, "max_requests": limit,
        "handoff": flow.get("handoff"), "recovery": flow.get("recovery"),
    }

    deadline_mono = time.monotonic() + inner_s
    gate = PolicyGate(task_id=task_id or "default", local_sidecar=r["local_sidecar"], flow_dir=fd,
                      owning_home=owning_home, upload_manager=upload_mgr,
                      remaining_timeout=lambda: max(0.05, deadline_mono - time.monotonic()))
    gate_spec = gate.start()
    page_cfg["gate"] = gate_spec
    r["env"]["BU_POLICY_GATE"] = gate_spec
    r["env"]["BU_REARM_BLOCK"] = "1"
    atomic_write_json(bdir / f"batch-{bnum:04d}.request.json", {"page_cfg": page_cfg, "code_path": str(code_path)})

    started_epoch = time.time()
    try:
        stdin_payload = _child_stdin(code_path, session, r["private_browser"], page_cfg)
        dispatched = _run_child(cmd=r["cmd"], stdin_payload=stdin_payload, env=r["env"],
                                timeout=outer_timeout, task_id=task_id, bot_desktop=r["bot_desktop"],
                                activate_mode=r["activate_mode"], upload_ledger=upload_ledger_on,
                                generation=r["generation"])
    finally:
        gate.close()

    job = {
        "flow_dir": fd, "flow": flow, "cfg": cfg, "page_cfg": page_cfg, "model_code": code,
        "goal": goal, "save": save, "task_id": task_id, "session_id": session_id,
        "session": session, "workspace": r["workspace"], "pre_frame": pre_frame,
        "pre_url": page_state["url"], "pre_last_url": flow.get("last_url") or "",
        "runtime_visual": runtime_visual, "upload_mgr": upload_mgr,
        "batch_started_epoch": started_epoch,
        "local_sidecar": r["local_sidecar"], "readback_changed_pre": readback_changed_pre,
        "proc": dispatched.get("proc"), "timed_out": bool(dispatched.get("timed_out")),
        "extra_fields": bu._take_real_profile_note(route_key),
    }
    if dispatched.get("launch_error"):
        settle_inflight_uploads(fd, manager=upload_mgr)
        return tool_error(f"Failed to launch browser-use CLI: {dispatched['launch_error']}")
    job["stdout_raw"] = (dispatched.get("proc").stdout if dispatched.get("proc") is not None else "") or ""
    return post_process_batch(job)


def _child_stdin(code_path: Path, session: str, private_browser: bool, page_cfg: dict) -> str:
    from tools.browser_use_compact import COMPACT_HELPERS_PREAMBLE
    prefix = (bu._OWN_TAB_PREAMBLE if (session and not private_browser) else "") + COMPACT_HELPERS_PREAMBLE
    return prefix + render_preamble(page_cfg)


def _run_child(*, cmd, stdin_payload: str, env: dict, timeout: int, task_id: Optional[str],
               bot_desktop: bool, activate_mode: str, upload_ledger: bool, generation: int) -> dict:
    from agent.periodic_scheduler import schedule
    from tools.browser_use_shot import harness_command

    child_cmd = harness_command(cmd, activate=activate_mode, upload_guard=upload_ledger)

    def dispatch() -> dict:
        bu._attach_vault_supervisor(env, task_id)
        focused_supervisor_for_task(task_id)
        with bu._driven_daemons_lock:
            bu._driven_daemons[daemon_identity(env)] = hermes_home_key()
        owning = schedule(lambda: bu._own_harness_daemon_until_owned(env), bu._OWN_DURING_CALL_S)
        try:
            return {"proc": bu._run_cli_killing_process_group(child_cmd, stdin_payload, env, timeout)}
        except subprocess.TimeoutExpired:
            return {"timed_out": True}
        except OSError as exc:
            return {"launch_error": str(exc)}
        finally:
            owning.cancel(wait=5)
            bu._record_driven_tab(env, task_id)

    if bot_desktop:
        from tools.browser_session import run_fenced
        dispatched = run_fenced({"features": {"local": True}}, dispatch)
    else:
        dispatched = dispatch()
    bu._reload_if_republished(env, generation)
    bu._own_harness_daemon(env)
    return dispatched
