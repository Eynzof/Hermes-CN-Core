"""One benchmark cell: task x arm x model x rep (repaired for post-v52 single browser_exec).

Usage:
    python3 single_run.py <arm> <task_key> <model> <rep>
    python3 single_run.py --self-check        # offline arm/config/schema smoke check (no API key, no CDP)

Arms:
    pr               classic browser_exec (explicit browser.workflow.mode=classic)
    prns             same as pr, with schema description stripped to _description_header() only
                     (ablation isolating _HELPERS_DIGEST via _dynamic_schema_overrides)
    visual           browser_exec visual workflow (browser.workflow.mode=visual) on BUBENCH_PR_TREE
    classic_explicit alias of pr kept for explicit classic-vs-classic parity checks
    base             historical pre-v52 built-in browser_* toolset: ONLY runs when BUBENCH_BASE_TREE
                     explicitly points at a non-stub historical checkout (never silently degrades on
                     post-v52 trees where built-in browser_* were removed).

Environment:
    BUBENCH_ROOT       workspace dir (default: dir containing this script)
    BUBENCH_BASE_TREE  checkout used for historical ``base`` arm only
    BUBENCH_PR_TREE    checkout used for pr/prns/visual arms
    BUBENCH_TASKS      tasks json (default: $BUBENCH_ROOT/tasks/hard.json)
    BENCH_CDP_URL      CDP endpoint for this process (default http://127.0.0.1:9333; sharing one
                       BENCH_CDP_URL across parallel arms makes them contend for one Chrome — pass a
                       distinct port per arm when running arms concurrently).

Prints one line: ``RESULT_JSON:{...}`` consumed by orchestrate.py.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_CDP_URL = "http://127.0.0.1:9333"
CURRENT_TREE_ARMS = ("pr", "prns", "visual", "classic_explicit")


def _is_frozen_browser_stub(browser_tool_path: Path) -> bool:
    try:
        text = browser_tool_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return ("Frozen old-updater compatibility stub" in text
            or "warm_agent_browser_npx_cache" in text
            or not text.strip())


def worktree_for_arm(arm: str, environ: dict | None = None) -> str:
    """Checkout path for *arm*; fails fast for historical base on a post-v52 tree."""
    env = os.environ if environ is None else environ
    if arm == "base":
        base = (env.get("BUBENCH_BASE_TREE") or "").strip()
        if not base:
            raise ValueError("arm 'base' requires explicit BUBENCH_BASE_TREE pointing to a pre-v52 checkout "
                             "with built-in browser_* tools; current core trees no longer ship them")
        bt = Path(base) / "tools" / "browser_tool.py"
        if not bt.is_file() or _is_frozen_browser_stub(bt):
            raise ValueError(f"arm 'base' checkout {base} has the frozen post-v52 browser_tool.py stub, "
                             "not built-in browser_* tools; refusing to run an empty control arm")
        return base
    if arm not in CURRENT_TREE_ARMS:
        raise ValueError(f"Unknown browser benchmark arm {arm!r}; expected one of {CURRENT_TREE_ARMS + ('base',)}")
    pr_tree = (env.get("BUBENCH_PR_TREE") or "").strip()
    if not pr_tree:
        raise ValueError(f"arm {arm!r} requires BUBENCH_PR_TREE (checkout containing browser_exec)")
    return pr_tree


def browser_config_for_arm(arm: str, cdp_url: str) -> dict:
    """Valid v52+ browser config section for an arm (never uses removed browser.backend)."""
    if arm not in CURRENT_TREE_ARMS and arm != "base":
        raise ValueError(f"Unknown browser benchmark arm {arm!r}")
    mode = "visual" if arm == "visual" else "classic"
    cfg = {
        "cdp_url": cdp_url or DEFAULT_CDP_URL,
        "workflow": {"mode": mode},
    }
    if arm == "base":
        cfg.pop("workflow", None)  # historical pre-v52 trees predate browser.workflow
    return cfg


def _schema_wrapper_for_prns(bu):
    orig = bu._dynamic_schema_overrides

    def prns_overrides():
        return {**orig(), "description": bu._description_header()}

    return orig, prns_overrides


@contextlib.contextmanager
def apply_arm_schema_overrides(arm: str, bu=None):
    """Apply per-arm schema mutation where model_tools actually reads it; restore on exit."""
    if bu is None:
        import tools.browser_use_cli as bu
    if arm != "prns":
        yield bu
        return

    from tools.registry import registry
    orig_fn, wrapper = _schema_wrapper_for_prns(bu)
    entry = registry.get_entry("browser_exec")
    old_entry_dyn = getattr(entry, "dynamic_schema_overrides", None) if entry is not None else None

    from model_tools import _clear_tool_defs_cache

    bu._dynamic_schema_overrides = wrapper
    if entry is not None:
        entry.dynamic_schema_overrides = wrapper
    try:
        _clear_tool_defs_cache()
        yield bu
    finally:
        bu._dynamic_schema_overrides = orig_fn
        if entry is not None:
            entry.dynamic_schema_overrides = old_entry_dyn
        _clear_tool_defs_cache()


def _clear_cfg_caches() -> None:
    from hermes_cli import config as hc
    from hermes_cli import config_effective as ce
    from model_tools import _clear_tool_defs_cache

    hc._LOAD_CONFIG_CACHE.clear()
    hc._RAW_CONFIG_CACHE.clear()
    ce._EFFECTIVE_CACHE.clear()
    _clear_tool_defs_cache()


def _expected_arm_description(arm: str, bu, header: str) -> str:
    if arm == "prns":
        return header
    if arm == "visual":
        return header + bu._workflow_digest(header) + bu._HELPERS_DIGEST
    return header + bu._HELPERS_DIGEST


def _verify_arm_offline(arm: str, cdp: str, tmp_home: str) -> dict:
    from hermes_cli.config import atomic_config_write, load_config, migrate_config
    import tools.browser_use_cli as bu

    expected_mode = "visual" if arm == "visual" else "classic"
    bc = browser_config_for_arm(arm, cdp)
    os.environ["HERMES_HOME"] = tmp_home
    cfg_path = Path(tmp_home) / "config.yaml"
    existing = {}
    if cfg_path.exists():
        import hermes_yaml as yaml
        loaded_raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8-sig"))
        existing = loaded_raw if isinstance(loaded_raw, dict) else {}
    atomic_config_write(cfg_path, {**existing, "browser": bc})
    _clear_cfg_caches()
    migrate_config(interactive=False, quiet=True)
    _clear_cfg_caches()
    loaded = load_config()
    assert loaded["browser"]["workflow"]["mode"] == expected_mode, (arm, loaded["browser"])
    assert loaded["browser"].get("cdp_url") == (cdp or DEFAULT_CDP_URL) and "backend" not in loaded["browser"]

    with apply_arm_schema_overrides(arm, bu):
        ov = bu._dynamic_schema_overrides()
        desc = ov["description"]
        header = bu._description_header()
        assert desc == _expected_arm_description(arm, bu, header), f"{arm} schema description mismatch"
        assert desc.startswith(bu._HEADER_BASE) and "call final_result" not in desc
        params = ov.get("parameters") or bu.BROWSER_EXEC_SCHEMA["parameters"]
        assert params["required"] == ["code"]
        props = params["properties"]
        static_props = bu.BROWSER_EXEC_SCHEMA["parameters"]["properties"]
        wf_keys = {"goal", "readback", "save", "save_requested", "todo", "final_result"}
        if expected_mode == "visual":
            assert wf_keys.issubset(props.keys()) and "parameters" in ov, f"{arm} missing visual workflow params"
        else:
            assert not (wf_keys & props.keys()) and not (wf_keys & static_props.keys()), (
                f"{arm} leaked visual params into classic schema")
    return {"mode": expected_mode, "browser": bc, "description_len": len(desc), "schema_ok": True,
            "config_mode": loaded["browser"]["workflow"]["mode"]}


def offline_self_check(environ: dict | None = None) -> dict:
    """Offline arm/config/schema smoke check: verifies real load_config and schema overrides, no API key/CDP."""
    import shutil

    env = dict(os.environ)
    if environ:
        env.update(environ)
    env.setdefault("BUBENCH_PR_TREE", str(Path(__file__).resolve().parents[2]))
    cdp = env.get("BENCH_CDP_URL") or DEFAULT_CDP_URL
    tmp_home = tempfile.mkdtemp(prefix="bu-selfcheck-")
    had_home = "HERMES_HOME" in os.environ
    old_home = os.environ.get("HERMES_HOME")
    per_arm = {}
    try:
        for arm in CURRENT_TREE_ARMS:
            info = _verify_arm_offline(arm, cdp, tmp_home)
            info["worktree"] = worktree_for_arm(arm, env)
            per_arm[arm] = info
    finally:
        if had_home and old_home is not None:
            os.environ["HERMES_HOME"] = old_home
        else:
            os.environ.pop("HERMES_HOME", None)
        try:
            _clear_cfg_caches()
        finally:
            shutil.rmtree(tmp_home, ignore_errors=True)
    return {**per_arm, "arms": dict(per_arm), "ok": True, "schema_verified": True, "config_verified": True}


def _write_cell_metrics_file(env: dict, root: str, row: dict) -> str:
    out_dir = env.get("BUBENCH_RESULTS_DIR") or os.path.join(root, "results", "cells")
    os.makedirs(out_dir, exist_ok=True)
    safe_model = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(row.get("model") or "model"))
    fname = f"{row['arm']}-{row['task']}-{safe_model}-{row['rep']}.metrics.json"
    path = Path(out_dir) / fname
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return str(path)


def _collect_flow_metrics(hh: str) -> tuple[dict, dict | None]:
    root = Path(hh) / "cache" / "browser-use" / "flows"
    totals: dict = {}
    status_counts: dict = {}
    last_ver = None
    if not root.is_dir():
        return {}, None
    for metrics_file in root.glob("*/metrics.json"):
        try:
            data = json.loads(metrics_file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for k, v in (data.get("totals") or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k != "status_counts":
                totals[k] = totals.get(k, 0) + v
        for sk, sv in (data.get("status_counts") or {}).items():
            status_counts[sk] = status_counts.get(sk, 0) + (sv if isinstance(sv, int) else 0)
    for ver_file in sorted(root.glob("*/verification.json")):
        try:
            ver = json.loads(ver_file.read_text(encoding="utf-8-sig"))
            if isinstance(ver, dict):
                last_ver = ver
        except (OSError, ValueError):
            continue
    return {"totals": totals, "status_counts": status_counts}, last_ver


def _ok_oracle(text: str, task: dict) -> bool:
    if task.get("oracle_all"):
        return all(re.search(re.escape(x), text, re.IGNORECASE) for x in task["oracle_all"])
    return any(re.search(re.escape(x), text, re.IGNORECASE) for x in task.get("oracle_any", []))


def _run_cell(arm: str, task_key: str, model: str, rep: str, env: dict) -> dict:
    # Validate arm/tree BEFORE touching home or importing agent modules (fail fast).
    wt = worktree_for_arm(arm, env)
    root = env.get("BUBENCH_ROOT", os.path.dirname(os.path.abspath(__file__)))
    tasks_path = env.get("BUBENCH_TASKS", os.path.join(root, "tasks", "hard.json"))
    with open(tasks_path, encoding="utf-8") as f:
        tasks = json.load(f)
    task = tasks[task_key]

    home = tempfile.mkdtemp(prefix=f"buhome-{arm}-")
    hh = os.path.join(home, ".hermes")
    os.makedirs(os.path.join(hh, "logs"), exist_ok=True)
    cdp = env.get("BENCH_CDP_URL", DEFAULT_CDP_URL)
    cfg = {
        "model": {"provider": "openrouter", "default": model},
        "browser": browser_config_for_arm(arm, cdp),
        "display": {"quiet": True},
    }
    import hermes_yaml as yaml
    with open(os.path.join(hh, "config.yaml"), "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f)
    os.environ["HERMES_HOME"] = hh
    for k in ("BROWSER_USE_API_KEY", "FIRECRAWL_API_KEY", "NOUS_API_KEY", "TAVILY_API_KEY", "SERPER_API_KEY"):
        os.environ.pop(k, None)
    os.environ["BU_CDP_URL"] = cdp
    os.environ["PATH"] = os.path.expanduser("~/.local/bin") + os.pathsep + os.environ.get("PATH", "")

    sys.path.insert(0, wt)
    import logging
    logging.disable(logging.CRITICAL)
    import run_agent
    _loaded = os.path.normcase(os.path.normpath(run_agent.__file__))
    _want = os.path.normcase(os.path.normpath(wt))
    assert _loaded.startswith(_want), f"wrong tree: {run_agent.__file__} (wanted {wt})"

    from run_agent import AIAgent
    _or_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if _or_key:
        agent_auth = {"base_url": "https://openrouter.ai/api/v1", "api_key": _or_key, "provider": "openrouter"}
    else:
        tok = os.environ.get("BUBENCH_NOUS_TOKEN", "").strip()
        if not tok:
            raise SystemExit("no OPENROUTER_API_KEY and no Nous auth available")
        agent_auth = {
            "base_url": os.environ.get("BUBENCH_NOUS_BASE_URL", "https://inference-api.nousresearch.com/v1"),
            "api_key": tok, "provider": "nous",
        }

    t0 = time.time()
    error = None
    final = ""
    messages = []
    with apply_arm_schema_overrides(arm):
        agent = AIAgent(
            **agent_auth, model=model, max_iterations=30, quiet_mode=True,
            skip_context_files=True, skip_memory=True,
            enabled_toolsets=["browser", "terminal"], save_trajectories=False,
        )
        schema_desc_len = sum(
            len(json.dumps(t["function"]))
            for t in (agent.tools or []) if t.get("function", {}).get("name", "").startswith("browser")
        )
        try:
            result = agent.run_conversation(task["prompt"])
            final = (result.get("final_response") or "") if isinstance(result, dict) else str(result)
            messages = result.get("messages", []) if isinstance(result, dict) else []
        except Exception as exc:  # health: allow BLE001 -- benchmark cell records agent failure in result JSON
            error = f"{type(exc).__name__}: {exc}"
            messages = getattr(agent, "messages", []) or []

    wall = time.time() - t0
    tool_calls = []
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = (tc.get("function") or {}).get("name") if isinstance(tc, dict) else None
                if fn:
                    tool_calls.append(fn)

    flow_metrics, ver_doc = _collect_flow_metrics(hh)
    prompt_toks = int(getattr(agent, "session_prompt_tokens", 0) or 0)
    completion_toks = int(getattr(agent, "session_completion_tokens", 0) or 0)
    cache_read = int(getattr(agent, "session_cache_read_tokens", 0) or 0)
    api_calls = int(getattr(agent, "session_api_calls", 0) or 0) or len(
        [m for m in messages if isinstance(m, dict) and m.get("role") == "assistant"])
    row = {
        "arm": arm,
        "workflow_mode": cfg["browser"].get("workflow", {}).get("mode", "classic"),
        "workflow_metrics": flow_metrics, "verification": ver_doc,
        "task": task_key, "model": model, "rep": int(rep),
        "ok": bool(final) and _ok_oracle(final, task) and error is None,
        "wall_s": round(wall, 1),
        "prompt_tokens": prompt_toks,
        "completion_tokens": completion_toks,
        "input_tokens": int(getattr(agent, "session_input_tokens", 0) or 0) or prompt_toks,
        "output_tokens": int(getattr(agent, "session_output_tokens", 0) or 0) or completion_toks,
        "total_tokens": int(getattr(agent, "session_total_tokens", 0) or 0),
        "cache_read_tokens": cache_read,
        "cache_write_tokens": int(getattr(agent, "session_cache_write_tokens", 0) or 0),
        "cache_hit_rate": (cache_read / prompt_toks) if prompt_toks > 0 else 0.0,
        "estimated_cost_usd": float(getattr(agent, "session_estimated_cost_usd", 0.0) or 0.0),
        "cost_status": getattr(agent, "session_cost_status", "unknown"),
        "api_calls": api_calls,
        "tool_calls": len(tool_calls), "tool_call_names": tool_calls,
        "browser_schema_chars": schema_desc_len,
        "error": error, "final_snippet": (final or "")[-400:],
    }
    row["cell_metrics_file"] = _write_cell_metrics_file(env, root, row)
    return row


def main(argv: list[str] | None = None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--self-check":
        summary = offline_self_check()
        print(json.dumps({"ok": True, "schema_verified": summary["schema_verified"],
                          "config_verified": summary["config_verified"], "arms": summary["arms"]},
                         ensure_ascii=False))
        return 0
    if len(args) != 4:
        raise SystemExit("Usage: single_run.py <arm> <task_key> <model> <rep> | --self-check")
    arm, task_key, model, rep = args
    out = _run_cell(arm, task_key, model, rep, os.environ)
    print("RESULT_JSON:" + json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main() or 0)
