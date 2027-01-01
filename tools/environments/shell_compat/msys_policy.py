r"""Per-command MSYS argv path-conversion policy for native Windows tools.

Git Bash / MSYS2 rewrites arguments that look like POSIX paths (``/FO``,
``/TN``, ``/c/x``, ``/d/...``) into native ``C:/...`` spellings before a
*native* Windows program starts.  That conversion is helpful for programs that
take filesystem paths (``python -m app /d/work/input dir`` must receive
``D:/work/input dir``), but it corrupts single-slash switches of native Windows
tools (``tasklist /FO`` becomes ``C:/Program Files/Git/FO``).

The Bash tool therefore used to disable conversion unconditionally for every
command (``MSYS_NO_PATHCONV=1`` + ``MSYS2_ARG_CONV_EXCL=*``), which fixed the
slash-switch tools but broke POSIX path arguments held in shell variables for
every other native program.  This module decides *per command* whether the
command invokes one of the known slash-flag native tools
(:data:`~tools.environments.shell_compat.native_flags._NATIVE_SLASH_TOOLS`),
or an unlisted native ``.exe`` / ``...\Windows\...`` program spelled with a
single-slash switch.

Detection runs over the lossless tolerant shell IR
(:mod:`tools.environments.shell_compat.parser`) so quoting, pipelines, command
lists, compound bodies, command substitutions and runtime-reparsed embedded
scripts (``bash -c '...'``) are all understood — never a raw regex.  Simple
executable wrappers (``env``, ``timeout``, ``nohup``, ...) and conditional
keywords (``if``/``while``/``do``) are unwrapped before the command word is
classified, and the tool name may be a full path with an optional ``.exe``.
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from agent.re_compat import re

from .native_flags import (
    _CONDITION_KEYWORDS,
    _DEGRADED_PIPELINE_FORBIDDEN,
    _NATIVE_SLASH_TOOLS,
    _is_array_literal_compound,
    _tool_name,
)

__all__ = [
    "msys_path_conversion_disabled",
    "native_slash_tool_name",
]

#: Recursion bound for the tolerant-IR walk (pathological nesting).
_MAX_WALK_DEPTH = 16

#: One single-slash Windows switch: ``/FO``, ``/c``, ``/TN:name``.  A second
#: ``/`` after the leading one would make the word a POSIX path, not a switch.
_SINGLE_SLASH_SWITCH_RE = re.compile(r"^/[A-Za-z][A-Za-z0-9_-]*(?::[^/]*)?$")

#: An absolute path inside a Windows installation tree (``C:\\Windows\\...``).
_WINDOWS_DIR_RE = re.compile(r"^[A-Za-z]:/windows/", re.IGNORECASE)

#: Wrapper command words whose operand is the real command.  ``watch`` is
#: excluded: its operand is a quoted script, parsed into an EmbeddedScriptNode
#: and visited separately.
_UNWRAP_WRAPPERS = frozenset(
    {
        "builtin",
        "command",
        "coproc",
        "env",
        "exec",
        "nohup",
        "sudo",
        "time",
        "timeout",
        "stdbuf",
        "nice",
        "xargs",
    }
)


def _unwrap_command(
    words: list[object], source: str
) -> Optional[tuple[str, list[object]]]:
    """Return ``(name, command_words)`` after keywords/wrappers, else ``None``.

    ``command_words`` starts at the real command word: ``[tool, *arguments]``.
    """
    from .nested_shells import _skip_wrapper_prefix

    current = list(words)
    hops = 0
    while current and hops < 16:
        hops += 1
        head = current[0]
        rest = current[1:]
        raw = source[head.span.start : head.span.end]
        name = _tool_name(raw, getattr(head, "literal_value", None))
        if not name:
            return None
        if name in _CONDITION_KEYWORDS and rest:
            current = rest
            continue
        if name in _UNWRAP_WRAPPERS and rest:
            index = _skip_wrapper_prefix(name, rest, source)
            if index is None:
                return None
            current = rest[index:]
            continue
        return name, current
    return None


def _word_text(word: object, source: str) -> Optional[str]:
    """Literal-ish spelling of one word for flag classification (quotes removed)."""
    raw = source[word.span.start : word.span.end]
    text = raw.strip()
    if not text:
        return None
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    return text or None


def _unlisted_slash_tool(command_words: list[object], source: str) -> bool:
    """True for an UNLISTED native ``.exe`` / ``...\\Windows\\...`` tool run with a ``/flag``.

    Keeps the per-command opt-out working for native Windows tools missing
    from :data:`_NATIVE_SLASH_TOOLS`: the command word ends in ``.exe`` or is
    an absolute path under a Windows directory, and an argument is spelled
    like a single-slash switch (no second ``/``, so POSIX paths never match).
    """
    text = _word_text(command_words[0], source)
    if not text:
        return False
    normalized = text.replace("\\", "/")
    if not (normalized.lower().endswith(".exe") or _WINDOWS_DIR_RE.match(normalized)):
        return False
    for word in command_words[1:]:
        arg = _word_text(word, source)
        if arg is not None and _SINGLE_SLASH_SWITCH_RE.match(arg):
            return True
    return False


def _command_uses_slash_tool(words: list[object], source: str) -> Optional[str]:
    unwrapped = _unwrap_command(words, source)
    if unwrapped is None:
        return None
    name, command_words = unwrapped
    if name in _NATIVE_SLASH_TOOLS:
        return name
    if _unlisted_slash_tool(command_words, source):
        return name
    return None


def _walk(node: object, source: str, depth: int) -> Optional[str]:  # health: allow CC -- faithful port of the upstream shell_compat scanner; the IR dispatch stays one walker
    """Return the first native slash-flag tool name invoked, else ``None``."""
    if depth > _MAX_WALK_DEPTH:
        return None
    from .models import NodeKind

    kind = node.kind
    if kind == NodeKind.COMMAND:
        command = node
        word = getattr(command, "command_word", None)
        if word is not None:
            hit = _command_uses_slash_tool(
                [word, *getattr(command, "arguments", ())], source
            )
            if hit is not None:
                return hit
        # Runtime-reparsed quoted scripts (``bash -c '...'``, ``eval '...'``,
        # ``watch '...'``): their inner ScriptNode owns its own source string.
        for embedded in getattr(command, "embedded", ()) or ():
            inner = getattr(embedded, "inner", None)
            if inner is not None:
                hit = _walk(inner, getattr(inner, "source", ""), depth + 1)
                if hit is not None:
                    return hit
        for expansion in getattr(command, "expansions", ()) or ():
            hit = _walk(expansion, source, depth + 1)
            if hit is not None:
                return hit
        return None
    if kind == NodeKind.PIPELINE:
        commands = node.commands
        if commands and all(
            getattr(child, "kind", None) == NodeKind.WORD for child in commands
        ):
            # Degraded tiling: one simple command stored as bare words.  Only
            # trust it when the span cannot hold two logical commands.
            span_text = source[node.span.start : node.span.end]
            if not any(ch in _DEGRADED_PIPELINE_FORBIDDEN for ch in span_text):
                return _command_uses_slash_tool(list(commands), source)
            return None
        for child in commands:
            hit = _walk(child, source, depth + 1)
            if hit is not None:
                return hit
        return None
    if kind == NodeKind.EXPANSION:
        child = node.child
        if child is not None:
            return _walk(child, source, depth + 1)
        return None
    if kind in (NodeKind.EMBEDDED, NodeKind.HEREDOC, NodeKind.RAW):
        # Heredoc bodies are data; Embedded nodes are walked from their parent
        # command (with their own inner source string).
        return None
    for attr in ("children", "commands"):
        for child in getattr(node, attr, ()) or ():
            hit = _walk(child, source, depth + 1)
            if hit is not None:
                return hit
    if kind == NodeKind.COMPOUND:
        if _is_array_literal_compound(node, source):
            return None
        for _part_name, part in node.parts:
            hit = _walk(part, source, depth + 1)
            if hit is not None:
                return hit
    return None


def native_slash_tool_name(source: str) -> Optional[str]:
    """Return the first known slash-flag native tool invoked by *source*."""
    if not source or not source.strip():
        return None
    try:
        from .parser import parse

        script = parse(source)
        return _walk(script, source, 0)
    except Exception:  # pragma: no cover - never break the shell tool  # health: allow BLE001 -- parser promise: malformed input never raises; this boundary must never break a shell call
        return None


def msys_path_conversion_disabled(source: str) -> bool:
    """True when *source* invokes a native tool whose ``/flag`` switches MSYS
    argument path conversion would rewrite into ``C:/.../flag`` paths.

    For all other commands path conversion stays enabled so native programs
    receive converted Windows paths for POSIX-looking path arguments.
    """
    return native_slash_tool_name(source) is not None
