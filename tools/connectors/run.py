"""The one lifecycle every ``manage_connections`` operation follows, whatever the target kind.

``run_operation`` mints the op, registers it in ``live``, lets the kind prepare its targets (a
managed mint, an MCP configuration check), emits the card through the session callback, then loops:
sleep on ``op.wake`` for at most one tick, run the kind's ``observe`` hook, settle when every
target is resolved or the deadline passes. ``connection.respond`` reaches the loop by transitioning
the op through ``live`` and setting ``wake``; ``/stop`` sets the thread interrupt flag."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence

if TYPE_CHECKING:
    from tools.connectors.gateway.wire import ConnectorInitiator

from tools.connectors import live
from tools.connectors.contract import SettleReason
from tools.connectors.operation import ConnectionOperation, Target

UNKNOWN_TARGET = "unknown_target"
MIXED_KINDS = "mixed_kinds"
LINK_STILL_VALID = "link_still_valid"
SETTLED = "settled"
NOT_ALLOWED = "not_allowed"
REFUSED = "refused"

WATCH_INTERVAL_SECONDS = 5.0
# The interrupt flag has no wake hook, so the tick sleep is sliced and the flag read each slice.
_WAKE_SLICE_SECONDS = 0.25

Callback = Callable[[dict[str, Any]], Optional[str]]

# [CN-fork] P-137: Hermes CN Desktop draws no connection card, so an operation opened for it waited out
# the 600 s deadline (F-16 / F-18). A callback that can tell (``renderable``, set by the TUI gateway
# from the client's ``connection_cards`` capability) and says no gets the action refused before any
# operation, mint, OAuth flow or config change. Callbacks without ``renderable`` keep the card.
_MCP_VERBS = {"install": "添加", "enable": "启用", "disable": "停用", "remove": "删除", "authorize": "授权"}
# The refusal says the limit is deliberate and rules out the ways around it: told only not to retry this
# tool, the model went on to install through the terminal or by editing config.yaml.
NO_CARD_DETOURS = "不要用终端、hermes 命令、改 config.yaml 或其他工具代替用户{verb}，也不需要再检查配置。"
# [CN-fork] P-172: when connectors are unavailable in a session, explicitly rule out terminal/config workarounds.
CONNECTORS_UNAVAILABLE_IN_SESSION_MSG = (
    "Connectors are not available in this session. "
    "Do not work around this via terminal, hermes CLI commands, or config edits — tell the user directly."
)


def card_unrenderable(connection_callback: Optional[Callback]) -> bool:
    """[CN-fork] P-137: True when the callback reports that no attached client draws the card."""
    probe = getattr(connection_callback, "renderable", None)
    if connection_callback is None or not callable(probe):
        return False
    try:
        return not probe()
    except Exception:  # health: allow BLE001 -- an unreadable probe keeps the old behavior (the card)
        return False


def no_card_error(kind: str, action: str, names: Sequence[str]) -> str:
    """[CN-fork] P-137: the model-facing refusal: nothing changed, and where the user does it instead."""
    from tools.registry import tool_error

    shown = "、".join(f"'{name}'" for name in names)
    if kind == "mcp":
        verb, what = _MCP_VERBS.get(action, action), "MCP 服务"
        reply = f"请在 设置 → MCP 里自己{verb} {shown}"
        if action == "install":
            reply += "，并附上服务地址和认证方式"
    elif kind == "connector":
        verb, what = "连接", "外部账号"
        reply = f"请在桌面端的设置里自己连接 {shown}"
    elif kind == "display":
        verb, what = "连接", "外部账号"
        reply = "请在桌面端的设置里自己查看和连接账号"
    else:
        verb, what = "安装", "插件和技能"
        reply = f"请在桌面端的设置里自己安装 {shown}"
    gap = " " if what[0].isascii() else ""
    return tool_error(
        f"没有做任何改动。{verb}{gap}{what}必须由用户本人在设置里确认，这是有意的限制，不是故障。"
        f"{NO_CARD_DETOURS.format(verb=verb)}现在不要再调用任何工具，直接回复用户：{reply}。")


def _no_card_error_for(operation: ConnectionOperation) -> str:
    targets = list(operation.targets)
    if not targets:
        return no_card_error("display", "display", [])
    first = targets[0]
    kind = first.kind if first.kind in ("mcp", "connector") else "catalog"
    return no_card_error(kind, first.action, [target.name for target in targets])


@dataclass
class Kind:
    """Per-kind hooks. ``prepare`` runs once before the card; ``observe`` runs every tick and may
    transition targets; ``note`` is the model-facing guidance appended to the settled result."""

    prepare: Callable[[ConnectionOperation], None]
    observe: Callable[[ConnectionOperation], None]
    note: str
    # Replaces the per-target result for an operation the model reads differently (the display card).
    result: Optional[Callable[[ConnectionOperation], dict[str, Any]]] = None


def reissue(operation: ConnectionOperation, names: Sequence[str], *, initiator: Optional[ConnectorInitiator] = None) -> Optional[str]:
    from tools.connectors.contract import Actor, TargetState, allowed

    raw_targets = [operation.target(name) for name in names]
    if any(target is None for target in raw_targets):
        return UNKNOWN_TARGET
    targets = [target for target in raw_targets if target is not None]
    if len({target.kind for target in targets}) != 1:
        return MIXED_KINDS
    stale = [target.name for target in targets if target.state in (TargetState.failed, TargetState.expired)]
    if len(stale) != len(targets):
        return LINK_STILL_VALID
    if operation.settled:
        return SETTLED
    if any(allowed(target.kind, target.state, TargetState.initiated) is None for target in targets):
        return NOT_ALLOWED
    if targets[0].kind == "connector":
        from tools.connectors.managed import CARD_RETRY, managed_client, mint

        client = managed_client(creates_guest=True, initiator=initiator or CARD_RETRY, call=operation.call)
        mint(client, operation, stale, reinitiate=True, actor=Actor.user)
        return None
    from tools.connectors import catalog
    from tools.connectors.mcp import retry

    rerun = catalog.retry if catalog.owns(operation.op_id) else retry
    return REFUSED if rerun(operation, stale) else None


def apply_answer(operation: ConnectionOperation, raw: str) -> None:
    """Hand the card's answer to the module running this operation (a catalog install or an MCP
    one); a managed operation's card only skips and continues, which the MCP fold also covers."""
    from tools.connectors import catalog, display, mcp

    if isinstance(operation, display.DisplayOperation):
        display.apply_answer(operation, raw)
        return
    (catalog.apply_answer if catalog.owns(operation.op_id) else mcp.apply_answer)(operation, raw)


def respond(operation: ConnectionOperation, raw: str) -> bool:
    """The card's answer: apply it, settle once every target is resolved, close a settled operation. Returns whether it settled; raises ``IllegalTransition`` for an answer the operation refuses."""
    apply_answer(operation, raw)
    if not operation.settled and operation.all_resolved:
        operation.settle(SettleReason.all_resolved)
    if operation.settled:
        live.close(operation)
    return operation.settled


def run_operation(
    targets: list[Target],
    kind: Kind,
    *,
    session_key: str,
    tool_call_id: Optional[str],
    connection_callback: Optional[Callback],
    tick_seconds: Optional[float] = None,
    with_urls_in_result: bool,
    call: Optional[Any] = None,
) -> str:
    """Block the tool thread until the operation settles; return the tool's JSON string."""
    return open_and_drive(
        ConnectionOperation(targets, session_key=session_key, tool_call_id=tool_call_id, call=call),
        kind,
        connection_callback=connection_callback,
        tick_seconds=tick_seconds,
        with_urls_in_result=with_urls_in_result,
    )


def open_and_drive(
    operation: ConnectionOperation,
    kind: Kind,
    *,
    connection_callback: Optional[Callback],
    tick_seconds: Optional[float] = None,
    with_urls_in_result: bool,
) -> str:
    """Register ``operation`` as the session's open one and drive it; one open per session."""
    if card_unrenderable(connection_callback):  # [CN-fork] P-137: before the op, its prepare and the card
        return _no_card_error_for(operation)
    try:
        live.open(operation)
    except live.OperationAlreadyOpen as exc:
        from tools.registry import tool_error

        return tool_error(
            f"a connection operation is already open in this session ({exc.existing.op_id}); it settles "
            "when the user finishes with the card, on Continue, or at its deadline. Do not start another."
        )
    return drive_operation(
        operation,
        kind,
        connection_callback=connection_callback,
        tick_seconds=tick_seconds,
        with_urls_in_result=with_urls_in_result,
    )


def drive_operation(
    operation: ConnectionOperation,
    kind: Kind,
    *,
    connection_callback: Optional[Callback],
    tick_seconds: Optional[float] = None,
    with_urls_in_result: bool,
) -> str:
    try:
        kind.prepare(operation)
        operation.settle_if_all_resolved()
        if connection_callback is not None and not operation.settled:
            connection_callback(operation.request_payload())
        _watch(operation, kind, tick_seconds)
    finally:
        live.close(operation)
    if kind.result is not None:
        return json.dumps(kind.result(operation), ensure_ascii=False)
    payload = operation.result(with_urls=with_urls_in_result)
    payload["status"] = "settled"
    payload["note"] = kind.note
    return json.dumps(payload, ensure_ascii=False)


def _watch(operation: ConnectionOperation, kind: Kind, tick_seconds: Optional[float]) -> None:
    from tools.context import is_interrupted

    tick = WATCH_INTERVAL_SECONDS if tick_seconds is None else tick_seconds
    while not operation.settled:
        if is_interrupted():
            operation.settle(SettleReason.interrupt)
            return
        if time.time() >= operation.deadline_at:
            operation.settle(SettleReason.deadline)
            return
        kind.observe(operation)
        # The card or the clock may have settled the op during the read; its result is frozen.
        if operation.settled or operation.settle_if_all_resolved():
            return
        _sleep_until_wake(operation, tick)


def _sleep_until_wake(operation: ConnectionOperation, tick: float) -> None:
    """Sleep up to one tick, leaving early on ``wake``, the deadline, or the interrupt flag."""
    from tools.context import is_interrupted

    until = min(time.time() + tick, operation.deadline_at)
    while not operation.settled and not is_interrupted():
        remaining = until - time.time()
        if remaining <= 0:
            break
        if operation.wake.wait(min(_WAKE_SLICE_SECONDS, remaining)):
            break
    operation.wake.clear()
