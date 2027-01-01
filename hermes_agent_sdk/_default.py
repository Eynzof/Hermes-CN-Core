"""Module-level helpers over one lazily-created default :class:`Session`.

These mirror kimi's ``prompt`` / ``prompt_async`` / ``clear_default_context`` /
``compact_default_context`` scripting API: the first :func:`prompt` builds a default session
from the active profile's config, and later calls reuse it (and its conversation history)
until :func:`clear_default_context` or :func:`close_session`.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Callable

from hermes_agent_sdk._session import Session

_lock = threading.RLock()
_default_session: Session | None = None


def get_default_session() -> Session | None:
    """Return the process-wide default session, or ``None`` if none is active."""
    with _lock:
        session = _default_session
        if session is not None and session.closed:
            return None
        return session


def _get_or_create_default_session(**options: Any) -> Session:
    global _default_session
    with _lock:
        session = _default_session
        if session is None or session.closed:
            session = Session(**options)
            _default_session = session
        return session


def create_session(**options: Any) -> Session:
    """Create a new independent session; does not replace the default one.

    Takes the same keyword arguments as :class:`hermes_agent_sdk.Session`.
    """
    return Session(**options)


def prompt(
    prompt_str: str,
    session: Session | None = None,
    *,
    stream_callback: Callable[..., Any] | None = None,
    task_id: str | None = None,
    **turn_kwargs: Any,
) -> str:
    """Send *prompt_str* to *session* (or the default session) and return the response text.

    The default session is created on first use from the profile config and reused on
    later calls, so consecutive prompts share one conversation context.
    """
    target = session if session is not None else _get_or_create_default_session()
    return target.prompt(prompt_str, stream_callback=stream_callback, task_id=task_id, **turn_kwargs)


async def prompt_async(
    prompt_str: str,
    session: Session | None = None,
    *,
    stream_callback: Callable[..., Any] | None = None,
    task_id: str | None = None,
    **turn_kwargs: Any,
) -> str:
    """Async wrapper around :func:`prompt` (runs the blocking turn in a worker thread)."""
    return await asyncio.to_thread(
        prompt, prompt_str, session, stream_callback=stream_callback, task_id=task_id, **turn_kwargs
    )


def clear_default_context() -> None:
    """Drop the default session's context (creating a fresh default session if needed).

    The current history and agent are discarded and a new session id is started; the next
    :func:`prompt` begins an empty conversation with a fresh agent.
    """
    global _default_session
    with _lock:
        session = _default_session
        if session is None or session.closed:
            _default_session = Session()
            return
    session.clear()


def compact_default_context(
    *,
    focus: str | None = None,
    keep_last: int | None = None,
    preview: bool = False,
) -> Any:
    """Compact the default session's context in place; no-op when there is no default session.

    Returns the ``CompressResult`` (or ``None`` when nothing is compactable).
    """
    session = get_default_session()
    if session is None:
        return None
    return session.compact(focus=focus, keep_last=keep_last, preview=preview)


def clear_context(session: Session | None = None) -> None:
    """Alias of :func:`clear_default_context` / ``session.clear()``."""
    if session is None:
        clear_default_context()
    else:
        session.clear()


def compact_context(session: Session | None = None, **kwargs: Any) -> Any:
    """Alias of :func:`compact_default_context` / ``session.compact()``."""
    if session is None:
        return compact_default_context(**kwargs)
    return session.compact(**kwargs)


def cancel_prompt(session: Session | None = None) -> bool:
    """Interrupt the running prompt of *session* (or the default session); see ``Session.cancel``."""
    target = session if session is not None else get_default_session()
    if target is None:
        return False
    return target.cancel()


def close_session(session: Session | None = None) -> None:
    """Close *session* and release its resources; ``None`` closes the default session.

    Closing the default session by either form also clears the default pointer.
    """
    global _default_session
    with _lock:
        if session is None:
            target = _default_session
            _default_session = None
        else:
            target = session
            if _default_session is target:
                _default_session = None
    if target is not None:
        target.close()


def print_usage(session: Session | None = None) -> None:
    """Print a one-line usage summary for *session* (or the default session)."""
    target = session if session is not None else get_default_session()
    if target is None:
        print("No active session.")
        return
    usage = target.usage()
    parts = [
        f"Session {usage['session_id']}",
        f"model={usage['model'] or '?'}",
        f"messages={usage['messages']}",
        f"requests={usage['requests']}",
        f"tokens={usage['total_tokens']:,} (in {usage['input_tokens']:,} / out {usage['output_tokens']:,})",
    ]
    if usage.get("context_percent") is not None:
        parts.append(
            f"context={usage['context_percent']}% ({usage['context_used']:,}/{usage['context_max']:,})"
        )
    print(" | ".join(parts))
