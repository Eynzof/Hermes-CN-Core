"""``Session``: one stateful agent conversation driven synchronously from a script."""

from __future__ import annotations

import asyncio
import os
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Sequence

from hermes_agent_sdk._errors import SDKError, SessionClosedError, TurnFailedError
from hermes_agent_sdk._options import DEFAULT_PLATFORM, resolve_config_defaults
from hermes_agent_sdk._workspace import bind_workspace

_USAGE_COUNTERS = {
    "input_tokens": "session_input_tokens",
    "output_tokens": "session_output_tokens",
    "total_tokens": "session_total_tokens",
    "cache_read_tokens": "session_cache_read_tokens",
    "cache_write_tokens": "session_cache_write_tokens",
    "reasoning_tokens": "session_reasoning_tokens",
}


def _new_session_id() -> str:
    from hermes_state_ids import new_session_id

    return new_session_id()


def _normalize_cwd(cwd: str | os.PathLike[str] | None) -> str | None:
    if cwd is None:
        return None
    path = Path(cwd).expanduser()
    if not path.is_dir():
        raise ValueError(f"cwd does not exist or is not a directory: {cwd!s}")
    return str(path.resolve())


class Session:
    """A scriptable Hermes agent session (stateful across prompts, synchronous).

    Wraps one :class:`run_agent.AIAgent` and keeps the OpenAI-format conversation history
    between :meth:`prompt` calls, like ``kimi_agent_sdk.Session``. The heavy agent is created
    lazily on the first prompt (or the first access to :attr:`agent`), so constructing a
    session is cheap and does not touch the network.

    Basic usage::

        from hermes_agent_sdk import Session

        with Session(cwd=".") as session:
            print(session.prompt("Summarize the repository layout."))
            session.compact()          # summarize earlier context in place
            print(session.prompt("Now list the entry points."))
            session.clear()            # drop the context and rotate the session id

    All keyword arguments other than the ones documented below are forwarded to
    :class:`run_agent.AIAgent` (callbacks, ``fallback_model``, ``skip_memory``,
    ``skip_context_files``, ...). ``skip_background_review`` defaults to ``True`` so a script
    turn never spawns the post-turn review fork (extra LLM calls) unless asked.
    """

    def __init__(
        self,
        *,
        model: str | None = None,
        provider: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        api_mode: str | None = None,
        session_id: str | None = None,
        cwd: str | os.PathLike[str] | None = None,
        enabled_toolsets: Sequence[str] | None = None,
        disabled_toolsets: Sequence[str] | None = None,
        max_iterations: int | None = None,
        run_budget_seconds: float | None = None,
        persist: bool = False,
        session_db: Any = None,
        quiet: bool = True,
        platform: str = DEFAULT_PLATFORM,
        **agent_options: Any,
    ) -> None:
        """Create a session.

        Args:
            model: Model name; ``None`` reads ``model.default`` from the profile config.
            provider: Provider name; ``None`` reads ``model.provider`` (or ``auto``).
            base_url: Explicit provider endpoint (usually resolved from config/env).
            api_key: Explicit provider key (usually resolved from config/env).
            api_mode: Force ``chat_completions`` / ``codex_responses`` / ``anthropic_messages``.
            session_id: Session identifier (default: a new timestamp id). Also used as the
                turn's ``task_id`` so per-session tool state (cwd, dedup, guards) stays aligned.
            cwd: Workspace directory for every turn; relative file paths and terminal commands
                resolve inside it. ``None`` keeps the process cwd / launch environment.
            enabled_toolsets: Toolsets to expose. ``None`` uses the profile's
                ``platform_toolsets.cli`` list (same as a CLI session); ``[]`` exposes no tools.
            disabled_toolsets: Toolsets removed from the enabled set.
            max_iterations: Max tool-calling iterations per turn (default: config
                ``agent.max_turns``, unlimited when unset).
            run_budget_seconds: Soft wall-clock budget for one turn (default from config).
            persist: Store the transcript in the profile's ``state.db`` so
                :meth:`resume` / ``hermes sessions`` can see it. ``False`` keeps the session
                in memory only.
            session_db: An explicit ``SessionDB`` handle (implies persistence; the caller
                keeps ownership and closes it).
            quiet: Silence agent status output on stdout (default True). Streaming callbacks
                and tool callbacks passed via ``agent_options`` still fire.
            platform: Session source label recorded in state.db (default ``"sdk"``).
            **agent_options: Forwarded verbatim to ``AIAgent``.

        Raises:
            ValueError: When *cwd* is not an existing directory.
        """
        defaults = resolve_config_defaults()
        self._cwd = _normalize_cwd(cwd)
        self._quiet = bool(quiet)
        self._session_id = str(session_id).strip() if session_id else _new_session_id()
        self._closed = False
        self._agent: Any = None
        self._history: list[dict[str, Any]] = []
        self._last_result: dict[str, Any] | None = None
        self._lock = threading.RLock()
        self._turn_active = threading.Event()
        self._session_db = session_db
        self._owns_db = False
        if session_db is None and persist:
            from hermes_constants import get_hermes_home
            from hermes_state_registry import acquire

            self._session_db = acquire(get_hermes_home() / "state.db")
            self._owns_db = True
        options = dict(agent_options)
        options.setdefault("skip_background_review", True)
        if quiet:
            options.setdefault("quiet_mode", True)
            options.setdefault("tool_progress_mode", "off")
        options["model"] = model if model is not None else defaults["model"]
        options["provider"] = provider if provider is not None else defaults["provider"]
        if base_url is not None:
            options["base_url"] = base_url
        if api_key is not None:
            options["api_key"] = api_key
        if api_mode is not None:
            options["api_mode"] = api_mode
        options["enabled_toolsets"] = (
            defaults["enabled_toolsets"] if enabled_toolsets is None else list(enabled_toolsets)
        )
        if disabled_toolsets is not None:
            options["disabled_toolsets"] = list(disabled_toolsets)
        options["max_iterations"] = (
            max_iterations if max_iterations is not None else defaults["max_iterations"]
        )
        budget = run_budget_seconds if run_budget_seconds is not None else defaults["run_budget_seconds"]
        if budget is not None:
            options["run_budget_seconds"] = budget
        options["platform"] = platform
        self._agent_options = options

    # -- identity / read-only views -----------------------------------------------------

    @property
    def id(self) -> str:
        """Current session id (changes after :meth:`clear` and after a session rotation)."""
        return self._session_id

    @property
    def session_id(self) -> str:
        """Alias of :attr:`id` (Hermes naming)."""
        return self._session_id

    @property
    def closed(self) -> bool:
        """True after :meth:`close`."""
        return self._closed

    @property
    def history(self) -> list[dict[str, Any]]:
        """A shallow copy of the OpenAI-format conversation history."""
        return list(self._history)

    @property
    def last_result(self) -> dict[str, Any] | None:
        """The raw ``run_conversation`` result dict of the last turn (``None`` before one)."""
        return self._last_result

    @property
    def model(self) -> str:
        """Effective model name."""
        if self._agent is not None:
            return str(getattr(self._agent, "model", "") or "")
        return str(self._agent_options.get("model") or "")

    @property
    def provider(self) -> str:
        """Effective provider name."""
        if self._agent is not None:
            return str(getattr(self._agent, "provider", "") or "")
        return str(self._agent_options.get("provider") or "")

    @property
    def agent(self) -> Any:
        """The underlying ``AIAgent`` (created on first access)."""
        with self._lock:
            if self._closed:
                raise SessionClosedError("session is closed")
            return self._ensure_agent()

    # -- turns --------------------------------------------------------------------------

    def prompt(
        self,
        text: str,
        *,
        stream_callback: Callable[..., Any] | None = None,
        task_id: str | None = None,
        **turn_kwargs: Any,
    ) -> str:
        """Run one turn and return the assistant's final response text.

        ``stream_callback`` receives per-text-delta callbacks (same contract as
        ``AIAgent.run_conversation``). ``turn_kwargs`` are forwarded to ``run_conversation``
        (e.g. ``system_message``, ``prelude``).

        Raises:
            TurnFailedError: The turn ended with ``failed=True``; the raw result is on
                ``exc.result`` (the transcript is still kept in :attr:`history`).
            SessionClosedError: The session was closed.
        """
        result = self.run(text, stream_callback=stream_callback, task_id=task_id, **turn_kwargs)
        if result.get("failed"):
            raise TurnFailedError(result)
        return str(result.get("final_response") or "")

    async def aprompt(
        self,
        text: str,
        *,
        stream_callback: Callable[..., Any] | None = None,
        task_id: str | None = None,
        **turn_kwargs: Any,
    ) -> str:
        """Async wrapper around :meth:`prompt` (runs the blocking turn in a worker thread)."""
        return await asyncio.to_thread(
            self.prompt, text, stream_callback=stream_callback, task_id=task_id, **turn_kwargs
        )

    def run(
        self,
        text: str,
        *,
        stream_callback: Callable[..., Any] | None = None,
        task_id: str | None = None,
        **turn_kwargs: Any,
    ) -> dict[str, Any]:
        """Run one turn and return the raw ``run_conversation`` result dict.

        The same signature as :meth:`prompt`; never raises :class:`TurnFailedError` so a
        caller can inspect ``failed`` / ``interrupted`` / ``completed`` directly.
        """
        if not isinstance(text, str):
            raise TypeError("prompt text must be a string")
        if not text.strip():
            raise ValueError("prompt text must be non-empty")
        with self._lock:
            if self._closed:
                raise SessionClosedError("session is closed")
            agent = self._ensure_agent()
            with bind_workspace(self._cwd):
                self._turn_active.set()
                try:
                    result = agent.run_conversation(
                        text,
                        conversation_history=list(self._history),
                        task_id=task_id or self._session_id,
                        stream_callback=stream_callback,
                        **turn_kwargs,
                    )
                finally:
                    self._turn_active.clear()
                    # A cancel() racing with turn completion can publish the interrupt after the turn
                    # finalizer cleared the flag; clear it so it cannot abort the next turn.
                    if getattr(agent, "_interrupt_requested", False):
                        with suppress(Exception):
                            agent.clear_interrupt()
            if isinstance(result, dict):
                messages = result.get("messages")
                if isinstance(messages, list):
                    self._history = list(messages)
                self._last_result = result
                self._sync_agent_session_id(agent)
            return result

    def cancel(self, message: str | None = None, *, hard_cancel: bool = False) -> bool:
        """Ask the currently running turn to stop; safe to call from another thread.

        Returns True when a turn was active and the interrupt request was published, False
        when no turn is running (including between turns), no agent has been built, or the
        session is closed. A call between turns never leaks into the next turn.
        """
        agent = self._agent
        if self._closed or agent is None or not self._turn_active.is_set():
            return False
        return bool(agent.interrupt(message, hard_cancel=hard_cancel))

    # -- context management -------------------------------------------------------------

    def clear(self) -> None:
        """Drop the conversation context and start over.

        Discards :attr:`history`, shuts down the current agent and rotates :attr:`id`. The
        next prompt builds a fresh agent under the new session id (a new state.db row when
        persisting).
        """
        with self._lock:
            if self._closed:
                raise SessionClosedError("session is closed")
            old = self._agent
            self._agent = None
            self._history = []
            self._last_result = None
            self._session_id = _new_session_id()
            if old is not None:
                old.close()

    def compact(
        self,
        *,
        focus: str | None = None,
        keep_last: int | None = None,
        preview: bool = False,
    ) -> Any:
        """Summarize earlier context in place (the CLI ``/compress`` operation).

        Args:
            focus: Optional topic hint telling the summarizer what to preserve.
            keep_last: Keep the most recent N exchanges verbatim (partial compression);
                ``None`` compresses the whole history.
            preview: Report what would happen without mutating the session.

        When compression rotates the session id, :attr:`id` follows it and session-scoped
        state (yolo / MCP spend) moves to the new id, as in the CLI ``/compress``.

        Returns:
            The ``agent.conversation_compression_manual.CompressResult``, or ``None`` when
            there is no agent/history yet or fewer than ``MIN_MESSAGES`` messages.
        """
        from agent.conversation_compression import finalize_context_engine_compression_notification
        from agent.conversation_compression_manual import MIN_MESSAGES, CompressRequest, compress_now

        with self._lock:
            if self._closed:
                raise SessionClosedError("session is closed")
            if self._agent is None or len(self._history) < MIN_MESSAGES:
                return None
            if keep_last is not None and int(keep_last) < 1:
                raise ValueError("keep_last must be >= 1")
            request = CompressRequest(
                preview=bool(preview),
                partial=keep_last is not None,
                keep_last=int(keep_last) if keep_last is not None else 2,
                focus_topic=focus or None,
            )
            agent = self._agent
            try:
                result = compress_now(agent, self._history, request, task_id=self._session_id)
            except Exception:
                finalize_context_engine_compression_notification(agent, committed=False)
                raise
            if result.status != "compressed":
                return result
            self._history = list(result.after_messages)
            if self._sync_agent_session_id(agent) and self._session_db is not None:
                agent._flush_messages_to_session_db(self._history, None)
            finalize_context_engine_compression_notification(agent, committed=True)
            return result

    def _sync_agent_session_id(self, agent: Any) -> bool:
        """Adopt a session id rotated by compression, moving session-scoped state with it."""
        agent_sid = getattr(agent, "session_id", None)
        new_id = str(agent_sid) if agent_sid else ""
        if not new_id or new_id == self._session_id:
            return False
        from tools.approval_yolo import transfer_session_yolo

        transfer_session_yolo(self._session_id, new_id)
        self._session_id = new_id
        return True

    # -- persistence --------------------------------------------------------------------

    @classmethod
    def resume(cls, session_id: str, **options: Any) -> Session:
        """Reopen a persisted session and load its transcript into :attr:`history`.

        Opens the profile's ``state.db`` unless an explicit ``session_db`` is passed (or
        ``persist=True`` is already implied). The next prompt continues under the same session
        id. Raises ``SDKError`` when the session row does not exist.
        """
        options["session_id"] = session_id
        options.setdefault("persist", True)
        session = cls(**options)
        try:
            session._restore_history(session._session_id)
        except BaseException:
            session.close()
            raise
        return session

    def _restore_history(self, session_id: str) -> None:
        db = self._session_db
        if db is None:
            raise SDKError("Session.resume() needs persistence (pass persist=True or session_db=...)")
        if db.get_session(session_id) is None:
            raise SDKError(f"session not found: {session_id}")
        self._history = list(db.get_messages_as_conversation(session_id) or [])

    # -- usage / lifecycle --------------------------------------------------------------

    def usage(self) -> dict[str, Any]:
        """Token, cost and context counters for this session.

        Keys: ``session_id``, ``model``, ``provider``, ``messages``, ``requests``,
        ``input_tokens``, ``output_tokens``, ``total_tokens``, ``cache_read_tokens``,
        ``cache_write_tokens``, ``reasoning_tokens``, ``estimated_cost_usd``,
        ``cost_status`` plus ``context_used`` / ``context_max`` / ``context_percent`` once a
        request has reported provider usage.
        """
        info: dict[str, Any] = {
            "session_id": self._session_id,
            "model": self.model,
            "provider": self.provider,
            "messages": len(self._history),
            "requests": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "estimated_cost_usd": 0.0,
            "cost_status": "unknown",
        }
        agent = self._agent
        if agent is not None:
            info["requests"] = int(getattr(agent, "session_api_calls", 0) or 0)
            for key, attr in _USAGE_COUNTERS.items():
                info[key] = int(getattr(agent, attr, 0) or 0)
            info["estimated_cost_usd"] = float(getattr(agent, "session_estimated_cost_usd", 0.0) or 0.0)
            info["cost_status"] = str(getattr(agent, "session_cost_status", "unknown") or "unknown")
            from agent.context_breakdown import context_usage_fields

            info.update(context_usage_fields(getattr(agent, "context_compressor", None)))
        return info

    def close(self) -> None:
        """Shut down the agent and release any DB handle this session opened (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            agent, self._agent = self._agent, None
            owns_db, self._owns_db = self._owns_db, False
            db, self._session_db = self._session_db, None
            try:
                if agent is not None:
                    agent.close()
            finally:
                if owns_db and db is not None:
                    from hermes_state_registry import release

                    release(db)

    def _ensure_agent(self) -> Any:
        if self._agent is None:
            from run_agent import AIAgent

            options = dict(self._agent_options)
            options["session_id"] = self._session_id
            if self._session_db is not None:
                options["session_db"] = self._session_db
            if self._cwd:
                options["cwd"] = self._cwd
            agent = AIAgent(**options)
            if self._quiet:
                agent.suppress_status_output = True
            self._agent = agent
        return self._agent

    # -- context manager / repr ----------------------------------------------------------

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"<Session id={self._session_id} model={self.model!r} closed={self._closed}>"
