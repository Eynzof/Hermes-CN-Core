"""/browser subcommand table and local handlers (sibling of cli_commands_mixin.py).

Kept outside ``cli_commands_mixin.py`` to honor the facade file-size ratchet. Handlers
late-import mixin helpers at call time so existing monkeypatch seams stay intact.
"""

from __future__ import annotations

import shlex
from typing import Any

from hermes_constants import get_hermes_home
from hermes_cli.cli_commands_session_tools import _say_block, _t

OPTION_FLAGS = {
    "--task-id": "task_id", "--session": "session", "--work-id": "work_id", "--url": "url",
}


def parse_browser_action_options(rest: str) -> dict[str, Any]:
    """Parse --task-id X, --session Y, --work-id W, --all and optional positional URL."""
    out: dict[str, Any] = {"all_matching": False}
    tokens = shlex.split(rest or "", posix=True)
    positional = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--all":
            out["all_matching"] = True
            i += 1
            continue
        if tok in OPTION_FLAGS and i + 1 < len(tokens):
            out[OPTION_FLAGS[tok]] = tokens[i + 1]
            i += 2
            continue
        positional.append(tok)
        i += 1
    if positional and "url" not in out:
        out["url"] = " ".join(positional)
    return out


def _say_messages(messages: list[str]) -> None:
    lines = [f"   {m}" for m in (messages or []) if m]
    _say_block(*(lines or [f"   {_t('browser.status_gateway_default')}"]))


def local_resume(cli, rest: str) -> None:
    from tools.browser_use_flow_recovery import resume_handoff

    opts = parse_browser_action_options(rest)
    out = resume_handoff(owning_home=str(get_hermes_home()), session_id=getattr(cli, "session_id", None),
                         task_id=opts.get("task_id"), session=opts.get("session"),
                         all_matching=bool(opts.get("all_matching")))
    _say_messages(out.get("messages") or [])


def local_reconcile(cli, rest: str) -> None:
    from tools.browser_use_flow_recovery import reconcile_recovery

    opts = parse_browser_action_options(rest)
    out = reconcile_recovery(owning_home=str(get_hermes_home()), session_id=getattr(cli, "session_id", None),
                             task_id=opts.get("task_id"), session=opts.get("session"),
                             clear_upload_work=opts.get("work_id"),
                             all_matching=bool(opts.get("all_matching")))
    _say_messages(out.get("messages") or [])


def local_rearm(cli, rest: str) -> None:
    from tools.browser_use_connection_guard import rearm_connection

    opts = parse_browser_action_options(rest)
    out = rearm_connection(endpoint=opts.get("url"), task_id=opts.get("task_id"))
    _say_messages(out.get("messages") or [])


def _mixin():
    from hermes_cli import cli_commands_mixin as m
    return m


def _local_connect(cli, rest: str) -> None:
    from hermes_cli.browser_connect import DEFAULT_BROWSER_CDP_URL
    from tools.browser_use_connection_guard import (
        ConnectionGuardRefused, connection_attempt, connection_guard_enabled)

    url = (rest or "").strip() or DEFAULT_BROWSER_CDP_URL
    if not connection_guard_enabled():
        _mixin()._browser_connect(cli, url)
        return
    try:
        with connection_attempt(url):
            _mixin()._browser_connect(cli, url)
    except ConnectionGuardRefused as exc:
        _say_messages([str(exc)])


def _local_disconnect(cli, rest: str) -> None:
    _mixin()._browser_disconnect(cli)


def _local_status(cli, rest: str) -> None:
    _mixin()._browser_status()


# Ordered dict drives both subcommand dispatch and the /browser usage lines order.
BROWSER_SUBCOMMANDS = {
    "connect": _local_connect,
    "disconnect": _local_disconnect,
    "status": _local_status,
    "resume": local_resume,
    "reconcile": local_reconcile,
    "rearm": local_rearm,
}

BROWSER_EXTRA_USAGE = {
    "resume": "resume       Clear a handoff freeze on the browser host (optional --task-id, --session, --all)",
    "reconcile": "reconcile    Clear recovery read-only freeze (optional --task-id, --work-id, --all)",
    "rearm": "rearm        Reset latched connection guard state (optional endpoint URL)",
}


def browser_usage_lines(t) -> list[str]:
    """Usage text for ``/browser`` reusing existing locale keys (no new catalog keys)."""
    head = t("browser.usage").replace("status", "status|resume|reconcile|rearm", 1)
    rows = [f"   {t(f'browser.usage_{sub}')}" for sub in ("connect", "disconnect", "status")]
    rows.extend(f"   {BROWSER_EXTRA_USAGE[sub]}" for sub in ("resume", "reconcile", "rearm"))
    return [head, "", *rows]
