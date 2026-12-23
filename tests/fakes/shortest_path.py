"""Deterministic shortest-path scenarios over the real agent loop and FakeLLMServer.

A scenario is one scripted path through the real ``AIAgent.run_conversation`` loop,
the real tool registry and the recording loopback provider. The harness measures what
the *harness* controls deterministically: main/aux request counts, tool-call mistakes
(invalid names, deferral-gate refusals, unavailable/hidden calls, repeats, tool errors),
tool-result and surface token sizes, cache-hit simulation and prompt-prefix stability.

It does NOT measure model intelligence or real provider billing; counts are chars/4
estimates matching the repo-wide estimator.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from tests.e2e.core.history._helpers import (
    NO_BACKGROUND_REVIEW,
    OFFLINE_CONFIG,
    InProcessSession,
    prefix_breaks,
    tools_breaks,
)
from tests.fakes.fake_llm_provider import (
    FakeLLMServer,
    Response,
    Text,
    ToolCall,
    _chars_per_token,
    _estimate_request_tokens,
    is_compression_request,
    write_hermes_home,
)

INVALID_TOOL_MARKERS = (
    "does not exist. Available tools:",
    "Tool call rejected: the tool name was empty",
)
GATE_REFUSAL_MARKER = "Call tool_search first"
UNAVAILABLE_MARKER = "is currently unavailable (server disconnected or removed)"
HIDDEN_MARKER = "is hidden in this session"


def estimate_request_tokens(obj: Any) -> int:
    """chars/4 estimate of a JSON-serializable request/body fragment."""
    return _estimate_request_tokens(obj)


def estimate_tokens(obj: Any) -> int:
    """Alias used by the plan's metric formulas."""
    return _estimate_request_tokens(obj)


@dataclass(frozen=True)
class Budget:
    max_main_requests: int
    max_tool_calls: int = 0
    max_invalid_tool_calls: int = 0
    max_gate_refusals: int = 0
    max_repeated_calls: int = 0
    max_unavailable_calls: int = 0
    max_tool_errors: int = 0
    max_tool_result_tokens_peak: int | None = None
    max_turn_tool_tokens: int | None = None
    max_surface_tokens: int | None = None
    allowed_compactions: int = 0
    max_compaction_requests: int | None = None
    require_prefix_stable: bool = True


@dataclass
class Scenario:
    name: str
    policy: Callable[[dict[str, Any]], Response]
    budget: Budget
    config_extra: str = ""
    turns: Sequence[str] = ("do the task",)
    setup: Callable[[Path, Path], None] | None = None
    verify: Callable[[ScenarioResult], None] | None = None
    context_length: int = 128000
    aux: Callable[[dict[str, Any]], Response] | None = None
    extra_toolsets: Sequence[str] = ()
    between_turns: Callable[[Any, Path, int], None] | None = None
    # Build the agent with the joined (inline) delegation variant, as a gateway session
    # configured `delegation.gateway_mode: inline`; children then return inside the call.
    inline_delegation: bool = False


@dataclass
class ScenarioResult:
    name: str
    main: list[dict[str, Any]]
    aux: list[dict[str, Any]]
    final_response: str
    result: dict[str, Any]
    metrics: dict[str, Any]


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "") for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    if content is None:
        return ""
    return str(content)


def last_tool_result(body: dict[str, Any]) -> str:
    """Text of the newest role=tool message in a request body."""
    for msg in reversed(body.get("messages") or []):
        if isinstance(msg, dict) and msg.get("role") == "tool":
            return _text_of(msg.get("content"))
    return ""


def tools_in_request(body: dict[str, Any]) -> list[str]:
    """Names in a request body's tools[] array."""
    names: list[str] = []
    for td in body.get("tools") or []:
        if not isinstance(td, dict):
            continue
        fn = td.get("function") if isinstance(td.get("function"), dict) else td
        name = fn.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return names


def all_tool_events(main: list[dict[str, Any]]) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """Union over every main request: tool_call_id -> (name, args_json) and -> result text."""
    calls: dict[str, tuple[str, str]] = {}
    results: dict[str, str] = {}
    for body in main:
        for msg in body.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "assistant":
                for tc in msg.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    tc_id = str(tc.get("id") or "")
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    name = str(fn.get("name") or "")
                    args = fn.get("arguments")
                    args_text = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)
                    if tc_id:
                        calls.setdefault(tc_id, (name, args_text))
            elif msg.get("role") == "tool":
                tc_id = str(msg.get("tool_call_id") or "")
                if tc_id and tc_id not in results:
                    results[tc_id] = _text_of(msg.get("content"))
    return calls, results


class ShortestPath:
    """Steps are tried in order on each request; the first non-None Response wins.

    Each step is ``fn(body) -> Response | None``. After all steps, returns ``Text(done)``.
    """

    def __init__(self, *steps: Callable[[dict[str, Any]], Response | None], done: str = "done"):
        self.steps = steps
        self.done = done

    def __call__(self, body: dict[str, Any]) -> Response:
        for step in self.steps:
            resp = step(body)
            if resp is not None:
                return resp
        return Text(self.done)


def _conversation_key(body: dict[str, Any]) -> str:
    """Identity of the conversation one request belongs to: its system-prompt bytes.

    A delegated child agent talks to the same FakeLLMServer with its own (shorter)
    system prompt, so its requests interleave with the parent's in ``main_requests``.
    """
    msgs = body.get("messages") or []
    if msgs and isinstance(msgs[0], dict) and msgs[0].get("role") == "system":
        return json.dumps(msgs[0], sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return ""


def _conversation_runs(requests: list[dict[str, Any]]) -> list[list[tuple[int, dict[str, Any]]]]:
    """Split *requests* into runs of consecutive requests from the same conversation.

    Prefix/cache stability is a property of ONE conversation's stream: comparing a
    parent request against an interleaved child request would report the child's
    different tools[]/system prompt as a parent prefix break.
    """
    runs: list[list[tuple[int, dict[str, Any]]]] = []
    prev_key: str | None = None
    for idx, body in enumerate(requests):
        key = _conversation_key(body)
        if not runs or key != prev_key:
            runs.append([])
        runs[-1].append((idx, body))
        prev_key = key
    return runs


def _stream_breaks(requests: list[dict[str, Any]], fn: Callable[[list[dict[str, Any]]], list[tuple[int, str]]],
                   ) -> list[tuple[int, str]]:
    """``fn`` (prefix_breaks / tools_breaks) applied per conversation run, absolute indices."""
    out: list[tuple[int, str]] = []
    for run in _conversation_runs(requests):
        bodies = [body for _, body in run]
        for local_i, reason in fn(bodies):
            out.append((run[local_i][0], reason))
    return out


def _canonical_args(raw: Any) -> str:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(raw)


def compute_metrics(srv: FakeLLMServer, result: dict[str, Any]) -> dict[str, Any]:
    main = srv.main_requests()
    aux = srv.aux_requests()
    calls, results = all_tool_events(main)

    invalid: list[tuple[str, str]] = []
    gate: list[tuple[str, str]] = []
    unavailable: list[tuple[str, str]] = []
    tool_errors: dict[str, int] = {}
    offending: list[str] = []

    for tid, text in results.items():
        tool_name = calls.get(tid, ("", ""))[0] or tid
        if any(marker in text for marker in INVALID_TOOL_MARKERS):
            invalid.append((tool_name, text))
            offending.append(f"{tool_name}: {text[:500]}")
        if GATE_REFUSAL_MARKER in text:
            gate.append((tool_name, text))
            offending.append(f"{tool_name}: {text[:500]}")
        if UNAVAILABLE_MARKER in text or HIDDEN_MARKER in text:
            unavailable.append((tool_name, text))
            offending.append(f"{tool_name}: {text[:500]}")
        parsed = None
        try:
            parsed = json.loads(text.strip()) if isinstance(text, str) else None
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and parsed.get("error"):
            tool_errors[tool_name] = tool_errors.get(tool_name, 0) + 1
            offending.append(f"{tool_name}: {text[:500]}")

    pair_counts: Counter[tuple[str, str]] = Counter()
    for tid, (name, args) in calls.items():
        pair_counts[(name, _canonical_args(args))] += 1
    repeated_pairs = [pair for pair, count in pair_counts.items() if count > 1]
    repeated_calls = sum(count - 1 for count in pair_counts.values() if count > 1)

    surface_tokens_peak = max(
        (estimate_request_tokens({"tools": body.get("tools")}) for body in main), default=0)
    tool_result_tokens_peak = max(
        (estimate_request_tokens({"content": text}) for text in results.values()), default=0)
    turn_tool_tokens_peak = 0
    for body in main:
        total = 0
        for msg in body.get("messages") or []:
            if isinstance(msg, dict) and msg.get("role") == "tool":
                total += max(1, int((len(_text_of(msg.get("content"))) + 3) // max(1, int(_chars_per_token() or 4))))
        turn_tool_tokens_peak = max(turn_tool_tokens_peak, total)

    prompt_tokens = cached_tokens = completion_tokens = 0
    for record in srv.requests:
        if record.get("kind") != "main":
            continue
        usage = record.get("usage") or {}
        prompt_tokens += int(usage.get("prompt_tokens") or 0)
        cached_tokens += int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        completion_tokens += int(usage.get("completion_tokens") or 0)
    uncached_tokens = max(0, prompt_tokens - cached_tokens)

    breaks = _stream_breaks(main, prefix_breaks)
    t_breaks = _stream_breaks(main, tools_breaks)
    compaction_requests = len(srv.requests_by_label("compression"))
    tool_error_total = sum(tool_errors.values())
    mistakes_total = (
        len(invalid) + len(gate) + len(unavailable) + repeated_calls + tool_error_total
    )
    metrics: dict[str, Any] = {
        "main_requests": len(main),
        "aux_requests": len(aux),
        "compaction_requests": compaction_requests,
        "tool_calls": len(calls),
        "invalid_tool_calls": len(invalid),
        "gate_refusals": len(gate),
        "unavailable_calls": len(unavailable),
        "repeated_calls": repeated_calls,
        "repeated_pairs": [f"{n}({json.loads(a) if a.startswith('{') else a})" for n, a in repeated_pairs[:5]],
        "tool_errors": tool_errors,
        "tool_errors_total": tool_error_total,
        "mistakes_total": mistakes_total,
        "surface_tokens_peak": surface_tokens_peak,
        "tool_result_tokens_peak": tool_result_tokens_peak,
        "turn_tool_tokens_peak": turn_tool_tokens_peak,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "uncached_tokens": uncached_tokens,
        "completion_tokens": completion_tokens,
        "prefix_breaks": breaks,
        "prefix_break_count": len(breaks),
        "tools_breaks": t_breaks,
        "surface_names_changed": len(t_breaks),
        "offending_results": offending[:5],
    }
    return metrics


def _fail(name: str, metric: str, expected: Any, actual: Any, metrics: dict[str, Any]) -> None:
    detail = ""
    if metrics.get("offending_results"):
        detail = f"; first offending result: {metrics['offending_results'][0][:500]}"
    elif metrics.get("prefix_breaks"):
        detail = f"; first break: {metrics['prefix_breaks'][0]}"
    raise AssertionError(
        f"[{name}] {metric}: expected {expected}, got {actual}{detail}"
    )


def assert_budget(result: ScenarioResult, budget: Budget) -> None:
    m = result.metrics
    name = result.name
    if m["main_requests"] > budget.max_main_requests:
        _fail(name, "main_requests", f"<= {budget.max_main_requests}", m["main_requests"], m)
    if budget.max_tool_calls > 0 and m["tool_calls"] > budget.max_tool_calls:
        _fail(name, "tool_calls", f"<= {budget.max_tool_calls}", m["tool_calls"], m)
    if m["invalid_tool_calls"] > budget.max_invalid_tool_calls:
        _fail(name, "invalid_tool_calls", f"<= {budget.max_invalid_tool_calls}", m["invalid_tool_calls"], m)
    if m["gate_refusals"] > budget.max_gate_refusals:
        _fail(name, "gate_refusals", f"<= {budget.max_gate_refusals}", m["gate_refusals"], m)
    if m["repeated_calls"] > budget.max_repeated_calls:
        _fail(name, "repeated_calls", f"<= {budget.max_repeated_calls}", m["repeated_calls"], m)
    if m["unavailable_calls"] > budget.max_unavailable_calls:
        _fail(name, "unavailable_calls", f"<= {budget.max_unavailable_calls}", m["unavailable_calls"], m)
    if m["tool_errors_total"] > budget.max_tool_errors:
        _fail(name, "tool_errors_total", f"<= {budget.max_tool_errors}", m["tool_errors_total"], m)
    if budget.max_tool_result_tokens_peak is not None and m["tool_result_tokens_peak"] > budget.max_tool_result_tokens_peak:
        _fail(name, "tool_result_tokens_peak", f"<= {budget.max_tool_result_tokens_peak}",
              m["tool_result_tokens_peak"], m)
    if budget.max_turn_tool_tokens is not None and m["turn_tool_tokens_peak"] > budget.max_turn_tool_tokens:
        _fail(name, "turn_tool_tokens_peak", f"<= {budget.max_turn_tool_tokens}",
              m["turn_tool_tokens_peak"], m)
    if budget.max_surface_tokens is not None and m["surface_tokens_peak"] > budget.max_surface_tokens:
        _fail(name, "surface_tokens_peak", f"<= {budget.max_surface_tokens}",
              m["surface_tokens_peak"], m)
    if budget.max_compaction_requests is not None and m["compaction_requests"] > budget.max_compaction_requests:
        _fail(name, "compaction_requests", f"<= {budget.max_compaction_requests}",
              m["compaction_requests"], m)
    if budget.require_prefix_stable:
        allowed = max(0, int(budget.allowed_compactions))
        if len(m["prefix_breaks"]) > allowed:
            _fail(name, "prefix_breaks", f"<= {allowed}", len(m["prefix_breaks"]), m)
        if allowed == 0 and m["surface_names_changed"] > 0:
            _fail(name, "surface_names_changed", 0, m["surface_names_changed"], m)


def run_scenario(scenario: Scenario, tmp_path: Path) -> ScenarioResult:
    """Run one scenario through the real agent loop; asserts its budget and optional verify."""
    ws = tmp_path / "ws"
    home = tmp_path / "home"
    ws.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    if scenario.setup is not None:
        scenario.setup(ws, home)
    # check_fn verdicts are TTL-cached per (probe, profile scope) -- not per HERMES_HOME.
    # A previous scenario in the same process ran against a different config.yaml, so its
    # verdicts (e.g. connectors_available -> manage_connections) must not leak into this one.
    try:
        from tools.registry import invalidate_check_fn_cache
        invalidate_check_fn_cache()
    except Exception:
        pass

    def _policy(record: dict[str, Any]) -> Response:
        body = record.get("body") if isinstance(record, dict) else None
        return scenario.policy(body or {})

    aux_responder = None
    if scenario.aux is not None:
        def aux_responder(record: dict[str, Any]) -> Response:
            body = record.get("body") if isinstance(record, dict) else None
            return scenario.aux(body or {})

    extra = OFFLINE_CONFIG + NO_BACKGROUND_REVIEW + (scenario.config_extra or "")
    prev_home = os.environ.get("HERMES_HOME")
    prev_cwd = os.getcwd()
    with FakeLLMServer(
        _policy,
        aux=aux_responder,
        usage_mode="estimate",
        cache_sim=True,
        label_aux=lambda rec: "compression" if is_compression_request(rec.get("body") or {}) else "aux",
    ) as srv:
        try:
            os.environ["HERMES_HOME"] = str(home)
            os.chdir(ws)
            write_hermes_home(home, srv.base_url, extra_config=extra,
                              context_length=scenario.context_length)
            from hermes_state import SessionDB  # local import: avoid module-level product import
            from hermes_cli.config import load_config
            from hermes_cli.tools_config import _get_platform_tools
            from run_agent import AIAgent

            db = SessionDB(db_path=home / "state.db")
            try:
                toolsets = sorted(set(_get_platform_tools(load_config(), "cli")) | set(scenario.extra_toolsets))
                from tools.delegate_tool_config import gateway_delegation_inline_scope
                with gateway_delegation_inline_scope(bool(scenario.inline_delegation)):
                    agent = AIAgent(
                        provider="custom", base_url=srv.base_url, api_key="sk-fake-e2e",
                        model="fake-model", session_db=db, session_id=f"sp-{scenario.name}",
                        quiet_mode=True, platform="cli", enabled_toolsets=toolsets,
                    )
                history: list[dict[str, Any]] = []
                result: dict[str, Any] = {}
                try:
                    for turn_idx, text in enumerate(scenario.turns):
                        result = agent.run_conversation(text, conversation_history=history, task_id=f"sp-{scenario.name}")
                        history = result.get("messages") or history
                        if scenario.between_turns is not None:
                            scenario.between_turns(agent, home, turn_idx)
                finally:
                    try:
                        agent.close()
                    finally:
                        db.close()
            except Exception:
                raise
        finally:
            os.chdir(prev_cwd)
            if prev_home is None:
                os.environ.pop("HERMES_HOME", None)
            else:
                os.environ["HERMES_HOME"] = prev_home

        metrics = compute_metrics(srv, result)
        final_response = str(result.get("final_response") or "")
        out = ScenarioResult(
            name=scenario.name,
            main=srv.main_requests(),
            aux=srv.aux_requests(),
            final_response=final_response,
            result=result,
            metrics=metrics,
        )
    assert_budget(out, scenario.budget)
    if scenario.verify is not None:
        scenario.verify(out)
    return out
