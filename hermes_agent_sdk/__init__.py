"""Hermes Agent SDK: scriptable callers over Hermes' built-in tools.

A small synchronous API in the spirit of ``kimix.utils.prompting`` / ``kimi_agent_sdk``:

* :func:`prompt` / :func:`prompt_async` — send one prompt to a lazily created default session.
* :func:`clear_default_context` / :func:`compact_default_context` — reset or summarize that
  session's context between prompts.
* :class:`Session` — the explicit stateful session class (``prompt``, ``run``, ``clear``,
  ``compact``, ``cancel``, ``usage``, ``resume``, ``close``), usable as a context manager.

Quick start::

    from hermes_agent_sdk import prompt, clear_default_context, compact_default_context

    print(prompt("List the Python entry points of this repository."))
    print(prompt("Which one runs the CLI?"))   # same conversation context
    compact_default_context()                  # summarize earlier context in place
    clear_default_context()                    # start a fresh conversation

    from hermes_agent_sdk import Session

    with Session(cwd="./some-project", model="...", persist=True) as session:
        answer = session.prompt("Run the test suite and summarize failures.")
        print(answer, session.usage())

See ``hermes_agent_sdk/README.md`` for the full usage guide (Chinese).
"""

from hermes_agent_sdk._default import (
    cancel_prompt,
    clear_context,
    clear_default_context,
    close_session,
    compact_context,
    compact_default_context,
    create_session,
    get_default_session,
    print_usage,
    prompt,
    prompt_async,
)
from hermes_agent_sdk._errors import SDKError, SessionClosedError, TurnFailedError
from hermes_agent_sdk._session import Session

__all__ = [
    "SDKError",
    "Session",
    "SessionClosedError",
    "TurnFailedError",
    "cancel_prompt",
    "clear_context",
    "clear_default_context",
    "close_session",
    "compact_context",
    "compact_default_context",
    "create_session",
    "get_default_session",
    "print_usage",
    "prompt",
    "prompt_async",
]
