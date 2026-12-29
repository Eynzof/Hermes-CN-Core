"""P-047 / P-212: CLI 委派检测与实时输出流（Claude Code / Codex / DSH / Gemini CLI）。

hermes 通过 ``claude-code`` / ``codex`` / ``dsh`` / ``gemini-cli`` 技能把编码任务委派给
外部 CLI —— 本质是模型经 ``terminal`` 工具执行 ``claude -p …`` / ``codex exec …`` /
``dsh headless …`` / ``gemini -p …``。工具调用本身没有任何"这是一次委派"的结构化标记，
桌面端只能看到普通 tool.start / tool.complete。本模块在 gateway 侧补齐这一语义：

- ``classify_cli_delegation``：纯函数命令分类器，识别 terminal 命令是否为一次
  CLI 委派（含 ``cd X &&`` / env 前缀 / ``bash -lc`` / 管道 等包装形态）。
- 归一化解析：把 Claude Code 的 ``--output-format stream-json``、Codex 的
  ``--json``、DSH 的 ``--json`` 与 Gemini CLI 的 ``-o stream-json``/``-o json``
  解析为统一的时间线子事件（init/text/tool_use/result/raw）。
- ``DelegationTracker``：跟踪委派生命周期并发出三个事件——

    delegation.cli.started    tool.start 分类命中即发（前后台皆有）
    delegation.cli.output     前后台委派；watcher 线程 ≤2Hz 合并冲刷
    delegation.cli.completed  终态（completed/failed/killed/lost），前台在
                              tool.complete 时发，后台在进程退出时发

关联键 ``delegation_id == tool_call_id``（即 tool.start 的 ``tool_id``），
桌面端据此把同一张工具卡"升级"为品牌化委派卡而不是双渲染。

后台输出不新建轮询：搭 ``process_registry.on_output`` 既有推流钩子的车
（旧侧车 ``session_notifications._wire_desktop_sinks`` 与 Canonical Gateway
``gateway/local_desktop_ui._install_process_sinks`` 均链式喂给本 tracker），
由单例 watcher 线程做合并冲刷与终态检测；Canonical Gateway 多档案场景按条目
绑定独立的 ``scope`` / ``emit`` / ``is_alive``，避免跨 profile 串流。

显式非目标：tmux 交互式委派（无稳定进程可绑）不产生 delegation 事件；
``process(action="submit")`` 的输入不回显进事件流。
"""
from __future__ import annotations


import contextlib
import json
import logging
import re
import shlex
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

CLAUDE_AGENT = "claude-code"
CODEX_AGENT = "codex"
DSH_AGENT = "dsh"
GEMINI_AGENT = "gemini"

# ── 分类器 ────────────────────────────────────────────────────────────────

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# 这些 basename 开头的段落不视为委派（远端/多路复用器里跑的 CLI 无法跟踪）。
_EXCLUDED_LEADERS = {"tmux", "ssh", "scp", "mosh"}

# 可透明剥掉的包装命令（保守列表；剥不干净就当普通命令处理，宁可漏不误报）。
_TRANSPARENT_WRAPPERS = {"nohup", "time", "caffeinate", "stdbuf", "nice", "timeout", "env"}

_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}

# claude 的运维子命令 / 全局开关：出现即判定"不是委派"。
_CLAUDE_UTILITY_SUBCOMMANDS = {
    "auth", "login", "logout", "doctor", "update", "upgrade", "install", "uninstall",
    "config", "mcp", "migrate-installer", "setup-token", "plugin", "plugins",
    "auto-mode", "agents", "logs", "stop", "kill", "rm", "purge", "gateway", "import",
}
# codex 的非委派子命令（exec/review/resume 之外的一律运维）。
_CODEX_DELEGATION_SUBCOMMANDS = {"exec", "e", "review", "resume"}
_CODEX_UTILITY_SUBCOMMANDS = {
    "login", "logout", "auth", "mcp", "proto", "completion", "debug",
    "apply", "sandbox", "cloud", "features", "doctor", "env",
    "plugin", "app", "app-server", "remote-control", "update", "agents",
    "queue", "archive", "unarchive", "delete", "exec-server", "help",
}

# dsh 的非委派子命令与常驻 profile（仅 headless 视为编码委派）。
_DSH_UTILITY_SUBCOMMANDS = {
    "plugin", "plugins", "auth", "login", "logout", "config",
    "doctor", "update", "upgrade", "install", "uninstall", "mcp", "help",
    "web", "acp", "desktop", "sdk", "sdk-preset", "sdk-minimal", "cua-mcp",
}
_DSH_LAUNCHER_VALUE_FLAGS = {
    "--profile", "-p", "--patch", "--from-default-profile", "-C", "--cwd", "--cd",
}
_DSH_VALUE_FLAGS = _DSH_LAUNCHER_VALUE_FLAGS | {
    "--session-id", "--permission-mode", "--approval-policy", "--add-dir",
    "--model", "-m", "--effort", "--max-turns", "--output-format", "-o",
}

# gemini 的运维开关 / 子命令与取值型 flag。
_GEMINI_UTILITY_FLAGS = {
    "--list-sessions", "--delete-session", "--list-extensions", "--show-memory-usage",
}
_GEMINI_UTILITY_SUBCOMMANDS = {
    "mcp", "extensions", "extension", "hooks", "skills",
    "auth", "login", "logout", "config", "doctor", "update", "install", "uninstall", "help",
}
_GEMINI_VALUE_FLAGS = {
    "-p", "--prompt", "-i", "--prompt-interactive",
    "-m", "--model", "-o", "--output-format",
    "--approval-mode", "--include-directories",
    "-r", "--resume", "--allowed-mcp-server-names", "--allowed-tools",
    "-e", "--extensions", "--policy", "--admin-policy",
    "--session-id", "-C", "--cwd",
}
_GEMINI_SANDBOX_VALUES = {
    "true", "false", "1", "0", "docker", "podman", "seatbelt",
    "sandbox-exec", "none", "auto", "default",
}

_VERSION_HELP_FLAGS = {"--version", "-v", "--help", "-h", "-V"}

# 取值型 flag：解析 prompt 位置参数时要把它们的值跳过去。
_CLAUDE_VALUE_FLAGS = {
    "--output-format", "--input-format", "--max-turns", "--model",
    "--resume", "-r", "--session-id", "--allowedTools", "--allowed-tools",
    "--disallowedTools", "--disallowed-tools", "--append-system-prompt",
    "--append-system-prompt-file", "--system-prompt", "--system-prompt-file",
    "--json-schema", "--add-dir", "--mcp-config",
    "--permission-mode", "--permission-prompt-tool", "--permission-prompts",
    "--settings", "--setting-sources", "--agents", "--agent",
    "--fallback-model", "--betas", "--effort", "-n", "--name",
    "--max-budget-usd", "--tools", "--plugin-dir", "--plugin-url",
    "--debug-file", "--file", "--autocompact", "--environment",
    "--system-prompt-snapshot", "--teammate-mode",
    "--remote-control-session-name-prefix",
}
_CODEX_VALUE_FLAGS = {
    "--model", "-m", "--sandbox", "-s", "--cd", "-C",
    "--output-last-message", "-o", "--output-schema", "--profile", "-p",
    "--image", "-i", "--base", "--commit", "--title",
    "--effort", "-c", "--config", "--add-dir", "-a", "--ask-for-approval",
    "--color", "--enable", "--disable", "--web-search",
    "--reasoning-summary", "--verbosity", "--service-tier",
    "--approvals-reviewer", "--local-provider", "--remote",
    "--remote-auth-token-env", "--env", "--thread-source",
    "--cyber-access-program",
}

PROMPT_EXCERPT_CAP = 200
COMMAND_CAP = 2000

_MAX_SHELL_RECURSION = 3


@dataclass(frozen=True)
class DelegationSpec:
    """一次已识别的 CLI 委派的静态描述（分类结果，纯数据）。"""

    agent: str                     # CLAUDE_AGENT | CODEX_AGENT | DSH_AGENT | GEMINI_AGENT
    mode: str                      # print | exec | review | resume | headless | interactive
    prompt_excerpt: str            # ≤200 字符，单行化
    workdir: Optional[str]         # args.workdir 优先，其次命令内 `cd X &&`
    flags: dict                    # output_format/json/model/… + background/pty


def _oneline(text: str, cap: int) -> str:
    return re.sub(r"\s+", " ", str(text)).strip()[:cap]


def _static_workdir(value: Any) -> Optional[str]:
    """Return only a directory value that is resolved before shell execution."""
    text = str(value or "").strip()
    if not text or "$" in text or "`" in text:
        return None
    return text


_WINDOWS_EXECUTABLE_SUFFIXES = (".cmd", ".exe")


def _basename(token: str) -> str:
    return re.split(r"[\\/]", token.strip())[-1]


def _normalize_command_name(token: str) -> str:
    """Return lowercased basename with at most one trailing Windows ``.cmd`` / ``.exe`` suffix stripped."""
    name = _basename(token).lower()
    for suffix in _WINDOWS_EXECUTABLE_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


_SHELL_DELIMITERS = frozenset("|&;()<>")
_WINDOWS_PATH_START_FORBIDDEN = _SHELL_DELIMITERS | frozenset("\"'*?\\")
_WINDOWS_REL_PATH_START_EXTRA = frozenset("._-@+~[")
_POSIX_ESCAPED_METACHARS = _SHELL_DELIMITERS | frozenset("\"'*?")


def _is_valid_abs_windows_path_start_char(ch: str) -> bool:
    return not ch.isspace() and ch not in _WINDOWS_PATH_START_FORBIDDEN


def _is_valid_rel_windows_path_start_char(ch: str) -> bool:
    return ch.isalnum() or ch in _WINDOWS_REL_PATH_START_EXTRA


def _is_unquoted_windows_path_start(command: str, idx: int) -> bool:
    """True when *command[idx:]* begins an unquoted Windows path (``X:\\...``, ``\\\\...``, ``.\\...``, ``..\\...``)."""
    n = len(command)
    if (
        idx + 3 < n
        and command[idx].isalpha()
        and command[idx + 1] == ":"
        and command[idx + 2] == "\\"
        and _is_valid_abs_windows_path_start_char(command[idx + 3])
    ):
        return True
    if command.startswith("\\\\", idx) and idx + 2 < n and _is_valid_abs_windows_path_start_char(command[idx + 2]):
        return True
    for prefix in (".\\", "..\\"):
        end = idx + len(prefix)
        if command.startswith(prefix, idx) and end < n and _is_valid_rel_windows_path_start_char(command[end]):
            return True
    return False


def _append_windows_path_token(command: str, start: int, out: list[str]) -> int:
    """Emit an unquoted Windows path token into *out*, keeping POSIX escaped metacharacters intact."""
    i, n = start, len(command)
    while i < n and not command[i].isspace() and command[i] not in _SHELL_DELIMITERS and command[i] not in ("'", '"'):
        if command[i] == "\\" and i + 1 < n and command[i + 1] in _POSIX_ESCAPED_METACHARS:
            out.append(command[i : i + 2])
            i += 2
            continue
        out.append("\\\\" if command[i] == "\\" else command[i])
        i += 1
    return i


def _preserve_unquoted_windows_paths(command: str) -> str:
    """Double backslashes inside unquoted Windows path tokens so POSIX ``shlex`` keeps path separators intact."""
    if "\\" not in command:
        return command
    out: list[str] = []
    n, i, quote, at_token_start = len(command), 0, "", True
    while i < n:
        ch = command[i]
        if quote == "'":
            out.append(ch)
            if ch == "'":
                quote = ""
            at_token_start = False
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                out.append(command[i : i + 2])
                i += 2
            else:
                out.append(ch)
                if ch == '"':
                    quote = ""
                i += 1
            at_token_start = False
        elif ch in ("'", '"'):
            out.append(ch)
            quote, at_token_start = ch, False
            i += 1
        elif ch.isspace() or ch in _SHELL_DELIMITERS:
            out.append(ch)
            at_token_start = True
            i += 1
        elif at_token_start and _is_unquoted_windows_path_start(command, i):
            i = _append_windows_path_token(command, i, out)
            at_token_start = False
        elif ch == "\\" and i + 1 < n:
            out.append(command[i : i + 2])
            at_token_start = False
            i += 2
        else:
            out.append(ch)
            at_token_start = ch == "="
            i += 1
    return "".join(out)


def _tokenize(command: str) -> list[str]:
    """POSIX 分词，`|&;()<>` 作为独立 token；保留未引号包裹的 Windows 路径分隔符；引号不平衡时回退空白切分。"""
    prepared = _preserve_unquoted_windows_paths(command)
    lex = shlex.shlex(prepared, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        return list(lex)
    except ValueError:
        return command.split()


def _split_segments(tokens: list[str]) -> list[list[str]]:
    """按 `&&` `||` `;` `|` `(` `)` 与重定向边界切成独立命令段。"""
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        # 控制/重定向标点（`&&` `|` `;` `>` `2>` `>&` …）一律作为段边界；
        # 重定向目标会自然落进一个不会命中分类的哑段。
        if tok and all(ch in "|&;()<>" for ch in tok):
            if current:
                segments.append(current)
                current = []
            continue
        current.append(tok)
    if current:
        segments.append(current)
    return segments


def _strip_wrappers(words: list[str]) -> list[str]:
    """剥掉前导 env 赋值与透明包装命令，返回真正的命令词序列。"""
    i = 0
    n = len(words)
    while i < n:
        w = words[i]
        if _ENV_ASSIGN_RE.match(w):
            i += 1
            continue
        base = _basename(w)
        if base == "env":
            i += 1
            while i < n and _ENV_ASSIGN_RE.match(words[i]):
                i += 1
            continue
        if base == "timeout":
            i += 1
            # timeout [-k dur] [--signal SIG] DURATION cmd…
            while i < n and words[i].startswith("-"):
                i += 2 if words[i] in ("-k", "--kill-after", "-s", "--signal") else 1
            if i < n:
                i += 1  # DURATION
            continue
        if base == "nice":
            i += 1
            if i < n and words[i] == "-n":
                i += 2
            continue
        if base == "stdbuf":
            i += 1
            while i < n and words[i].startswith("-"):
                i += 1
            continue
        if base in _TRANSPARENT_WRAPPERS:
            i += 1
            continue
        break
    return words[i:]


def _split_before_double_dash(rest: list[str]) -> list[str]:
    """Return only option tokens before ``--`` (end-of-options terminator)."""
    try:
        return rest[:rest.index("--")]
    except ValueError:
        return rest


def _parse_flag_walk(
    rest: list[str], value_flags: set[str], int_flags: set[str] | None = None
) -> tuple[dict, list[str]]:
    """通用 flag 游走：返回 (采集到的取值 flag, 位置参数列表)。"""
    values: dict[str, str] = {}
    positionals: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            positionals.extend(rest[i + 1:])
            break
        if tok in value_flags:
            if i + 1 < len(rest) and not rest[i + 1].startswith("-"):
                values[tok] = rest[i + 1]
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("-") and tok != "-" and "=" in tok:
            name, _, val = tok.partition("=")
            if name in value_flags:
                values[name] = val
            i += 1
            continue
        if tok.startswith("-") and tok != "-":
            i += 1
            continue
        positionals.append(tok)
        i += 1
    return values, positionals


def _find_first_positional_index(
    rest: list[str],
    value_flags: set[str],
    optional_value_flags: dict[str, Callable[[str], bool]] | None = None,
) -> int:
    """Return index of the first positional token before ``--``, or ``-1``."""
    idx = 0
    while idx < len(rest):
        tok = rest[idx]
        if tok == "--":
            return -1
        if tok.startswith("-") and tok != "-":
            opt_pred = optional_value_flags.get(tok) if optional_value_flags else None
            has_next = idx + 1 < len(rest) and not rest[idx + 1].startswith("-")
            takes_value = has_next and (
                tok in value_flags or (opt_pred is not None and opt_pred(rest[idx + 1]))
            )
            idx += 2 if takes_value else 1
            continue
        return idx
    return -1


def _strip_stdin_dash(token: str) -> str:
    return "" if token == "-" else token


def _classify_claude(words: list[str], args: dict) -> Optional[DelegationSpec]:
    rest = words[1:]
    pre_dd = _split_before_double_dash(rest)
    tokens = set(pre_dd)
    if tokens & _VERSION_HELP_FLAGS:
        return None
    # 首个位置参数若是运维子命令（claude mcp list / claude update …）→ 非委派。
    # print 模式下位置参数是 prompt（`claude -p mcp` 是提示词），不做此判定。
    print_mode = bool({"-p", "--print"} & tokens)
    if not print_mode:
        first_idx = _find_first_positional_index(rest, _CLAUDE_VALUE_FLAGS)
        if first_idx >= 0 and rest[first_idx] in _CLAUDE_UTILITY_SUBCOMMANDS:
            return None

    values, positionals = _parse_flag_walk(rest, _CLAUDE_VALUE_FLAGS)

    continue_mode = bool({"-c", "--continue"} & tokens)
    resume_id = values.get("--resume") or values.get("-r")
    resume_mode = continue_mode or resume_id is not None or "--resume" in tokens or "-r" in tokens

    flags: dict[str, Any] = {
        "background": bool(args.get("background")),
        "pty": bool(args.get("pty")),
    }
    if print_mode:
        flags["print"] = True
    output_format = values.get("--output-format")
    if output_format:
        flags["output_format"] = output_format
    if values.get("--model"):
        flags["model"] = values["--model"]
    if values.get("--effort"):
        flags["effort"] = values["--effort"]
    if values.get("--max-turns"):
        try:
            flags["max_turns"] = int(values["--max-turns"])
        except ValueError:
            pass
    if resume_id:
        flags["resume_session"] = resume_id
    if continue_mode:
        flags["continue"] = True
    if "--include-partial-messages" in tokens:
        flags["include_partial_messages"] = True
    if "--verbose" in tokens:
        flags["verbose"] = True
    if "--dangerously-skip-permissions" in tokens:
        flags["dangerously_skip_permissions"] = True

    prompt = _strip_stdin_dash(positionals[0]) if positionals else ""
    mode = "resume" if resume_mode else ("print" if print_mode else "interactive")
    return DelegationSpec(
        agent=CLAUDE_AGENT,
        mode=mode,
        prompt_excerpt=_oneline(prompt, PROMPT_EXCERPT_CAP),
        workdir=None,
        flags=flags,
    )


def _classify_codex(words: list[str], args: dict) -> Optional[DelegationSpec]:
    rest = words[1:]
    pre_dd = _split_before_double_dash(rest)
    tokens = set(pre_dd)
    if tokens & _VERSION_HELP_FLAGS:
        return None

    subcommand = ""
    sub_index = -1
    first_idx = _find_first_positional_index(rest, _CODEX_VALUE_FLAGS)
    if first_idx >= 0:
        tok = rest[first_idx]
        if tok in _CODEX_UTILITY_SUBCOMMANDS:
            return None
        if tok in _CODEX_DELEGATION_SUBCOMMANDS:
            subcommand = "exec" if tok == "e" else tok
            sub_index = first_idx

    scan = rest[:sub_index] + rest[sub_index + 1:] if sub_index >= 0 else rest
    values, positionals = _parse_flag_walk(scan, _CODEX_VALUE_FLAGS)

    flags: dict[str, Any] = {
        "background": bool(args.get("background")),
        "pty": bool(args.get("pty")),
    }
    if "--json" in tokens:
        flags["json"] = True
    if "--full-auto" in tokens:
        flags["full_auto"] = True
    if {"--yolo", "--dangerously-bypass-approvals-and-sandbox"} & tokens:
        flags["yolo"] = True
    if values.get("--sandbox") or values.get("-s"):
        flags["sandbox"] = values.get("--sandbox") or values.get("-s")
    if values.get("--model") or values.get("-m"):
        flags["model"] = values.get("--model") or values.get("-m")
    if values.get("--effort"):
        flags["effort"] = values["--effort"]

    workdir = _static_workdir(values.get("--cd") or values.get("-C"))
    prompt = _strip_stdin_dash(positionals[0]) if positionals else ""
    mode = subcommand or "interactive"
    if mode == "resume":
        # `codex resume <session-id> [prompt]`：首位置参数是会话 id。
        if positionals:
            flags["resume_session"] = positionals[0]
            prompt = _strip_stdin_dash(positionals[1]) if len(positionals) > 1 else ""
    return DelegationSpec(
        agent=CODEX_AGENT,
        mode=mode,
        prompt_excerpt=_oneline(prompt, PROMPT_EXCERPT_CAP),
        workdir=workdir,
        flags=flags,
    )


def _classify_dsh(words: list[str], args: dict) -> Optional[DelegationSpec]:
    """Classify ``dsh headless …`` / ``dsh --profile <p> headless …`` invocations."""
    rest = words[1:]
    pre_dd = _split_before_double_dash(rest)
    tokens = set(pre_dd)
    if tokens & _VERSION_HELP_FLAGS:
        return None
    if any(tok.startswith("--dump-") for tok in pre_dd):
        return None

    first_idx = _find_first_positional_index(rest, _DSH_LAUNCHER_VALUE_FLAGS)
    headless_index = -1
    if first_idx >= 0:
        first_pos = rest[first_idx]
        if first_pos in _DSH_UTILITY_SUBCOMMANDS:
            return None
        if first_pos == "headless":
            headless_index = first_idx

    scan = rest[:headless_index] + rest[headless_index + 1:] if headless_index >= 0 else rest
    values, positionals = _parse_flag_walk(scan, _DSH_VALUE_FLAGS)

    profile = values.get("--profile") or values.get("-p")
    # Only explicit `headless` subcommand or `--profile headless` counts as headless delegation
    # (`--from-default-profile headless` with another profile like `web` is NOT headless).
    if headless_index < 0 and profile != "headless":
        return None

    flags: dict[str, Any] = {
        "background": bool(args.get("background")),
        "pty": bool(args.get("pty")),
    }
    if "--json" in tokens:
        flags["json"] = True
    if profile:
        flags["profile"] = profile
    if values.get("--permission-mode"):
        flags["permission_mode"] = values["--permission-mode"]
    if values.get("--approval-policy"):
        flags["approval_policy"] = values["--approval-policy"]
    model = values.get("--model") or values.get("-m")
    if model:
        flags["model"] = model
    resume_id = values.get("--session-id")
    if resume_id:
        flags["resume_session"] = resume_id

    workdir = _static_workdir(values.get("--cwd") or values.get("-C") or values.get("--cd"))
    prompt_words = [] if positionals == ["-"] else positionals
    prompt = " ".join(prompt_words)
    mode = "resume" if resume_id else "headless"
    return DelegationSpec(
        agent=DSH_AGENT,
        mode=mode,
        prompt_excerpt=_oneline(prompt, PROMPT_EXCERPT_CAP),
        workdir=workdir,
        flags=flags,
    )


def _is_gemini_sandbox_value(value: str) -> bool:
    return value.lower() in _GEMINI_SANDBOX_VALUES


_GEMINI_OPTIONAL_VALUE_FLAGS: dict[str, Callable[[str], bool]] = {
    "--sandbox": _is_gemini_sandbox_value,
    "-s": _is_gemini_sandbox_value,
}


def _parse_gemini_flags(rest: list[str]) -> tuple[dict[str, str], list[str], set[str], Any]:
    """Walk Gemini CLI flags, supporting both boolean ``--sandbox`` and value ``--sandbox docker``."""
    values: dict[str, str] = {}
    positionals: list[str] = []
    flags_seen: set[str] = set()
    sandbox_val: Any = None
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            positionals.extend(rest[i + 1:])
            break
        if tok in ("-s", "--sandbox"):
            flags_seen.add(tok)
            if i + 1 < len(rest) and not rest[i + 1].startswith("-") and _is_gemini_sandbox_value(rest[i + 1]):
                sandbox_val = rest[i + 1]
                i += 2
            else:
                sandbox_val = True
                i += 1
            continue
        if tok.startswith("-") and tok != "-" and "=" in tok:
            name, _, val = tok.partition("=")
            flags_seen.add(name)
            if name in ("-s", "--sandbox"):
                sandbox_val = val or True
            elif name in _GEMINI_VALUE_FLAGS:
                values[name] = val
            i += 1
            continue
        if tok in _GEMINI_VALUE_FLAGS:
            flags_seen.add(tok)
            if i + 1 < len(rest) and not rest[i + 1].startswith("-"):
                values[tok] = rest[i + 1]
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("-") and tok != "-":
            flags_seen.add(tok)
            i += 1
            continue
        positionals.append(tok)
        i += 1
    return values, positionals, flags_seen, sandbox_val


def _classify_gemini(words: list[str], args: dict) -> Optional[DelegationSpec]:
    """Classify ``gemini -p …`` / ``gemini --prompt …`` / ``gemini --resume …`` / positional prompt."""
    rest = words[1:]
    values, positionals, flags_seen, sandbox_val = _parse_gemini_flags(rest)
    if flags_seen & (_VERSION_HELP_FLAGS | _GEMINI_UTILITY_FLAGS):
        return None

    prompt_val = values.get("--prompt") or values.get("-p")
    has_prompt_flag = prompt_val is not None or bool({"-p", "--prompt"} & flags_seen)
    resume_id = values.get("--resume") or values.get("-r")
    has_resume = resume_id is not None or bool({"-r", "--resume"} & flags_seen)

    if not has_prompt_flag:
        first_idx = _find_first_positional_index(rest, _GEMINI_VALUE_FLAGS, _GEMINI_OPTIONAL_VALUE_FLAGS)
        if first_idx >= 0 and rest[first_idx] in _GEMINI_UTILITY_SUBCOMMANDS:
            return None

    flags: dict[str, Any] = {
        "background": bool(args.get("background")),
        "pty": bool(args.get("pty")),
    }
    if has_prompt_flag:
        flags["print"] = True
    output_format = values.get("--output-format") or values.get("-o")
    if output_format:
        flags["output_format"] = output_format
    model = values.get("--model") or values.get("-m")
    if model:
        flags["model"] = model
    approval_mode = values.get("--approval-mode")
    if approval_mode:
        flags["approval_mode"] = approval_mode
    if {"-y", "--yolo"} & flags_seen or approval_mode == "yolo":
        flags["yolo"] = True
    if sandbox_val is not None:
        flags["sandbox"] = sandbox_val
    if resume_id:
        flags["resume_session"] = resume_id

    raw_prompt = prompt_val if prompt_val is not None else (positionals[0] if positionals else "")
    prompt = _strip_stdin_dash(raw_prompt)
    mode = "resume" if has_resume else ("print" if (has_prompt_flag or prompt) else "interactive")
    workdir = _static_workdir(values.get("--cwd") or values.get("-C"))
    return DelegationSpec(
        agent=GEMINI_AGENT,
        mode=mode,
        prompt_excerpt=_oneline(prompt, PROMPT_EXCERPT_CAP),
        workdir=workdir,
        flags=flags,
    )


_SEGMENT_CLASSIFIERS: dict[str, Callable[[list[str], dict], Optional[DelegationSpec]]] = {
    "claude": _classify_claude,
    "codex": _classify_codex,
    "dsh": _classify_dsh,
    "gemini": _classify_gemini,
}


def _classify_segment(
    words: list[str], args: dict, depth: int
) -> Optional[DelegationSpec]:
    words = _strip_wrappers(words)
    if not words:
        return None
    base = _normalize_command_name(words[0])
    if base in _EXCLUDED_LEADERS:
        return None
    if base in _SHELLS:
        # bash|sh|zsh -c / -lc '<payload>' → 递归分类 payload 字符串。
        if depth >= _MAX_SHELL_RECURSION:
            return None
        for idx in range(1, len(words)):
            tok = words[idx]
            if re.match(r"^-[A-Za-z]*c[A-Za-z]*$", tok) and idx + 1 < len(words):
                return _classify_command(words[idx + 1], args, depth + 1)
            if not tok.startswith("-"):
                break
        return None
    classifier = _SEGMENT_CLASSIFIERS.get(base)
    return classifier(words, args) if classifier is not None else None


def _classify_command(
    command: str, args: dict, depth: int = 0
) -> Optional[DelegationSpec]:
    tokens = _tokenize(command)
    segments = _split_segments(tokens)
    pending_workdir: Optional[str] = None
    for seg in segments:
        stripped = _strip_wrappers(seg)
        if len(stripped) >= 2 and _basename(stripped[0]) == "cd":
            pending_workdir = stripped[1]
            continue
        spec = _classify_segment(seg, args, depth)
        if spec is not None:
            workdir = (
                _static_workdir(args.get("workdir"))
                or spec.workdir
                or _static_workdir(pending_workdir)
            )
            if workdir != spec.workdir:
                spec = DelegationSpec(
                    agent=spec.agent,
                    mode=spec.mode,
                    prompt_excerpt=spec.prompt_excerpt,
                    workdir=workdir,
                    flags=spec.flags,
                )
            return spec
    return None


def classify_cli_delegation(command: str, args: dict | None = None) -> Optional[DelegationSpec]:
    """判定 terminal 命令是否为一次 Claude Code / Codex / DSH / Gemini CLI 委派。

    识别不到（或属于运维/排除形态）返回 None。分类是尽力而为的启发式：
    宁可漏报（普通 ToolCard 照常展示），不做激进猜测。
    """
    if not command:
        return None
    lowered = str(command).lower()
    if (
        "claude" not in lowered
        and "codex" not in lowered
        and "dsh" not in lowered
        and "gemini" not in lowered
    ):
        return None
    return _classify_command(str(command), dict(args or {}))


# ── 输出归一化 ────────────────────────────────────────────────────────────

_EVENT_TEXT_CAP = 300


def _clip(text: Any, cap: int = _EVENT_TEXT_CAP) -> str:
    return _oneline(str(text or ""), cap)


def _load_json_line(line: str) -> Optional[dict]:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def parse_claude_stream_json_line(line: str) -> list[dict]:
    """把 Claude Code ``--output-format stream-json`` 的一行解析为 0..n 个子事件。

    形态: {"kind": init|text|tool_use|result, ...}；stream_event 增量与 user
    (tool_result 回执) 一律跳过——完整 assistant 消息对象会重复覆盖同样内容。
    """
    obj = _load_json_line(line)
    if obj is None:
        return []
    kind = obj.get("type")
    if kind == "system" and obj.get("subtype") == "init":
        event = {
            "kind": "init",
            "session_id": obj.get("session_id"),
            "model": obj.get("model"),
            "workdir": obj.get("cwd") or obj.get("workdir"),
        }
        return [{key: value for key, value in event.items() if value is not None}]
    if kind == "assistant":
        message = obj.get("message") or {}
        content = message.get("content") or []
        events: list[dict] = []
        texts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use":
                events.append({
                    "kind": "tool_use",
                    "tool_name": _clip(part.get("name"), 80),
                })
            elif part.get("type") == "text" and part.get("text"):
                texts.append(str(part["text"]))
        if texts:
            events.append({"kind": "text", "text": _clip("".join(texts))})
        return events
    if kind == "result":
        usage = obj.get("usage") or {}
        if not isinstance(usage, dict):
            usage = {}
        return [{
            "kind": "result",
            "session_id": obj.get("session_id"),
            "model": obj.get("model"),
            "workdir": obj.get("cwd") or obj.get("workdir"),
            "num_turns": obj.get("num_turns"),
            "total_cost_usd": obj.get("total_cost_usd"),
            "subtype": obj.get("subtype"),
            "is_error": obj.get("is_error"),
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
            "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
        }]
    return []


def parse_codex_jsonl_line(line: str) -> list[dict]:
    """把 Codex ``--json`` JSONL 行解析为 0..n 个子事件。

    Codex 的 JSON 事件形态随版本演进（旧 protocol 是 {"id","msg":{...}}，
    新 experimental JSON 是 {"type":"item.completed","item":{...}}），这里对
    两代形态都做防御式解析，字段全部可选，解析不出就丢弃。
    """
    obj = _load_json_line(line)
    if obj is None:
        return []

    msg = obj.get("msg")
    if isinstance(msg, dict):
        mtype = msg.get("type")
        if mtype == "session_configured":
            event = {
                "kind": "init",
                "session_id": msg.get("session_id"),
                "model": msg.get("model"),
                "workdir": msg.get("cwd") or msg.get("workdir"),
            }
            return [{key: value for key, value in event.items() if value is not None}]
        if mtype == "agent_message" and msg.get("message"):
            return [{"kind": "text", "text": _clip(msg.get("message"))}]
        if mtype == "exec_command_begin":
            cmd = msg.get("command")
            if isinstance(cmd, list):
                cmd = " ".join(str(part) for part in cmd)
            return [{"kind": "tool_use", "tool_name": "shell", "text": _clip(cmd)}]
        if mtype == "task_complete":
            return [{
                "kind": "result",
                "text": _clip(msg.get("last_agent_message")),
            }]
        return []

    otype = obj.get("type")
    if otype == "thread.started":
        event = {
            "kind": "init",
            "session_id": obj.get("thread_id"),
            "model": obj.get("model"),
            "workdir": obj.get("cwd") or obj.get("workdir"),
        }
        return [{key: value for key, value in event.items() if value is not None}]
    if otype == "item.completed":
        item = obj.get("item") or {}
        if not isinstance(item, dict):
            return []
        itype = item.get("type") or item.get("item_type")
        if itype == "agent_message" and item.get("text"):
            return [{"kind": "text", "text": _clip(item.get("text"))}]
        if itype == "command_execution":
            return [{
                "kind": "tool_use",
                "tool_name": "shell",
                "text": _clip(item.get("command")),
            }]
        return []
    if otype == "turn.completed":
        usage = obj.get("usage") or {}
        return [{
            "kind": "result",
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cached_input_tokens": usage.get("cached_input_tokens"),
        }]
    if otype == "turn.failed":
        return [{"kind": "result", "is_error": True}]
    if otype == "error" and obj.get("message"):
        return [{"kind": "text", "text": _clip(obj.get("message")), "is_error": True}]
    return []


def _first_int(*values: Any) -> Optional[int]:
    for val in values:
        if isinstance(val, bool):
            continue
        if isinstance(val, int):
            return val
    return None


def _extract_tool_detail(params: Any) -> str:
    if isinstance(params, dict):
        for key in ("command", "cmd", "path", "file_path", "file", "query", "pattern", "url"):
            val = params.get(key)
            if isinstance(val, str) and val.strip():
                return val
            if isinstance(val, list) and val:
                return " ".join(str(item) for item in val)
        return ""
    return str(params) if isinstance(params, str) else ""


def _extract_usage_tokens(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {}
    tokens: dict[str, Optional[int]] = {
        "input_tokens": _first_int(
            usage.get("input_tokens"), usage.get("inputTokens"),
            usage.get("prompt_tokens"), usage.get("promptTokens"),
            usage.get("input"), usage.get("prompt"),
        ),
        "output_tokens": _first_int(
            usage.get("output_tokens"), usage.get("outputTokens"),
            usage.get("completion_tokens"), usage.get("completionTokens"),
            usage.get("response_tokens"), usage.get("responseTokens"),
            usage.get("output"), usage.get("candidates"),
        ),
        "cached_input_tokens": _first_int(
            usage.get("cached_input_tokens"), usage.get("cachedInputTokens"),
            usage.get("cached_tokens"), usage.get("cached"),
        ),
        "cache_creation_input_tokens": _first_int(
            usage.get("cache_creation_input_tokens"), usage.get("cacheCreationInputTokens"),
        ),
        "cache_read_input_tokens": _first_int(
            usage.get("cache_read_input_tokens"), usage.get("cacheReadInputTokens"),
        ),
        "total_tokens": _first_int(
            usage.get("total_tokens"), usage.get("totalTokens"), usage.get("total"),
        ),
    }
    return {k: v for k, v in tokens.items() if v is not None}


def _extract_error_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("message", "error", "detail", "reason"):
            val = value.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def parse_dsh_jsonl_line(line: str) -> list[dict]:
    """把 DSH ``--json`` NDJSON 行解析为 0..n 个统一时间线子事件。"""
    obj = _load_json_line(line)
    if obj is None:
        return []
    otype = obj.get("type")
    if otype == "session":
        event = {
            "kind": "init",
            "session_id": obj.get("sessionId") or obj.get("session_id"),
            "model": obj.get("model"),
            "workdir": obj.get("cwd") or obj.get("workdir"),
        }
        return [{k: v for k, v in event.items() if v is not None}]
    if otype == "text" and obj.get("text"):
        return [{"kind": "text", "text": _clip(obj.get("text"))}]
    if otype == "tool_call":
        ev: dict[str, Any] = {
            "kind": "tool_use",
            "tool_name": _clip(obj.get("tool") or obj.get("name") or "tool", 80),
        }
        detail = _extract_tool_detail(obj.get("input"))
        if detail:
            ev["text"] = _clip(detail)
        return [ev]
    if otype == "tool_result":
        if obj.get("status") == "error" or obj.get("error"):
            err = _extract_error_text(obj.get("error")) or _extract_error_text(obj.get("result"))
            if err:
                return [{"kind": "text", "text": _clip(err), "is_error": True}]
        return []
    if otype == "status":
        # Intermediate status/step_end frames are aggregated on completion in extract_dsh_result,
        # not emitted as timeline result rows.
        return []
    if otype == "final":
        reason = obj.get("reason")
        reason_kind = (
            reason.get("kind") if isinstance(reason, dict)
            else (reason if isinstance(reason, str) and reason else None)
        )
        is_error = (obj.get("is_error") is True) or (
            reason_kind is not None and reason_kind not in ("completed", "success")
        )
        final_text = _clip(obj.get("text")) if obj.get("text") else None
        if not final_text:
            err_from_reason = _extract_error_text(reason)
            if err_from_reason:
                final_text = _clip(err_from_reason)
        ev = {
            "kind": "result",
            "session_id": obj.get("sessionId") or obj.get("session_id"),
            "model": obj.get("model"),
            "workdir": obj.get("cwd") or obj.get("workdir"),
            "subtype": reason_kind,
            "is_error": is_error,
            "text": final_text,
            **_extract_usage_tokens(obj.get("usage")),
        }
        return [{k: v for k, v in ev.items() if v is not None}]
    if otype == "error":
        msg = _extract_error_text(obj) or _extract_error_text(obj.get("error"))
        ev = {"kind": "result", "is_error": True}
        if msg:
            ev["text"] = _clip(msg)
        return [ev]
    return []


def _extract_gemini_stats(stats: Any) -> dict[str, Any]:
    """Extract normalized token counters (and optional model/session) from Gemini ``stats``."""
    if not isinstance(stats, dict):
        return {}
    out: dict[str, Any] = {}
    session = stats.get("session")
    if isinstance(session, dict) and session.get("id"):
        out["session_id"] = session["id"]
    if isinstance(stats.get("model"), str) and stats["model"]:
        out["model"] = stats["model"]
    tokens = _extract_usage_tokens(stats)
    if not tokens and isinstance(stats.get("tokens"), dict):
        tokens = _extract_usage_tokens(stats.get("tokens"))
    if not tokens and isinstance(stats.get("models"), dict):
        totals: dict[str, int] = {}
        models = stats["models"]
        for model_name, model_stats in models.items():
            if not out.get("model") and isinstance(model_name, str) and model_name:
                out["model"] = model_name
            if not isinstance(model_stats, dict):
                continue
            mt = _extract_usage_tokens(model_stats.get("tokens") or model_stats)
            for k, v in mt.items():
                totals[k] = totals.get(k, 0) + v
        tokens = totals
    out.update(tokens)
    return out


def _gemini_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [str(p.get("text")) for p in content if isinstance(p, dict) and p.get("text")]
        return "".join(parts)
    return ""


def parse_gemini_stream_json_line(line: str) -> list[dict]:
    """把 Gemini CLI ``-o stream-json`` NDJSON 行解析为 0..n 个统一时间线子事件。"""
    obj = _load_json_line(line)
    if obj is None:
        return []
    otype = obj.get("type")
    if otype == "init":
        event = {
            "kind": "init",
            "session_id": obj.get("session_id") or obj.get("sessionId"),
            "model": obj.get("model"),
            "workdir": obj.get("cwd") or obj.get("workdir"),
        }
        return [{k: v for k, v in event.items() if v is not None}]
    if otype == "message":
        if obj.get("role") == "user":
            return []
        text = _gemini_message_text(obj.get("content") or obj.get("text"))
        return [{"kind": "text", "text": _clip(text)}] if text else []
    if otype == "tool_use":
        ev: dict[str, Any] = {
            "kind": "tool_use",
            "tool_name": _clip(obj.get("tool_name") or obj.get("name") or "tool", 80),
        }
        detail = _extract_tool_detail(obj.get("parameters") or obj.get("input") or obj.get("args"))
        if detail:
            ev["text"] = _clip(detail)
        return [ev]
    if otype == "tool_result":
        if obj.get("status") in ("error", "failed") or obj.get("error"):
            err = _extract_error_text(obj.get("error")) or _extract_error_text(obj.get("output"))
            if err:
                return [{"kind": "text", "text": _clip(err), "is_error": True}]
        return []
    if otype == "error":
        msg = _extract_error_text(obj) or _extract_error_text(obj.get("error"))
        if msg:
            return [{"kind": "text", "text": _clip(msg), "is_error": True}]
        return [{"kind": "result", "is_error": True}]
    if otype == "result":
        status_val = obj.get("status") or obj.get("subtype")
        is_error = (obj.get("is_error") is True) or (status_val in ("error", "failed")) or bool(obj.get("error"))
        stats_meta = _extract_gemini_stats(obj.get("stats") or obj.get("usage"))
        err_text = _extract_error_text(obj.get("error"))
        resp_text = obj.get("response") or obj.get("text")
        text_val = _clip(err_text) if err_text else (_clip(resp_text) if resp_text else None)
        ev = {
            "kind": "result",
            **stats_meta,
            "session_id": obj.get("session_id") or obj.get("sessionId") or stats_meta.get("session_id"),
            "model": obj.get("model") or stats_meta.get("model"),
            "workdir": obj.get("cwd") or obj.get("workdir"),
            "subtype": str(status_val) if status_val else None,
            "is_error": is_error if (status_val is not None or obj.get("error") or obj.get("is_error") is not None) else None,
            "text": text_val,
        }
        return [{k: v for k, v in ev.items() if v is not None}]
    return []


_LINE_PARSERS: dict[str, Callable[[str], list[dict]]] = {
    CLAUDE_AGENT: parse_claude_stream_json_line,
    CODEX_AGENT: parse_codex_jsonl_line,
    DSH_AGENT: parse_dsh_jsonl_line,
    GEMINI_AGENT: parse_gemini_stream_json_line,
}


def normalize_output_line(agent: str, line: str) -> list[dict]:
    if "__HERMES_CWD_" in line:
        return []
    parser = _LINE_PARSERS.get(agent)
    if parser is None:
        return []
    events = parser(line)
    if events:
        return events
    # Human-readable foreground modes are still useful live. Unknown JSON
    # frames stay silent (they can be high-volume partial protocol events);
    # ordinary non-empty lines become a normalized raw progress row.
    if _load_json_line(line) is None and _clip(line):
        return [{"kind": "raw", "text": _clip(line)}]
    return []


def extract_claude_result(output: str) -> Optional[dict]:
    """从前台/累计输出中提取 Claude 的结果对象。

    兼容 ``--output-format json``（整段单对象）与 ``stream-json``（末尾
    ``{"type":"result"}`` 行）；纯文本输出返回 None。
    """
    if not output:
        return None
    text = output.strip()
    whole = _load_json_line(text) if text.startswith("{") and "\n" not in text else None
    if whole is None and text.startswith("{"):
        try:
            candidate = json.loads(text)
            whole = candidate if isinstance(candidate, dict) else None
        except Exception:
            whole = None
    result: dict[str, Any] = {}
    lines = output.splitlines()[-400:]
    if whole is not None and (whole.get("type") == "result" or "session_id" in whole):
        lines = [json.dumps(whole)]
    for line in lines:
        for event in parse_claude_stream_json_line(line):
            if event.get("kind") not in {"init", "result"}:
                continue
            for key, value in event.items():
                if key != "kind" and value is not None:
                    result[key] = value
    return result or None


def extract_codex_result(output: str) -> Optional[dict]:
    if not output:
        return None
    result: dict[str, Any] = {}
    for line in output.splitlines()[-400:]:
        for event in parse_codex_jsonl_line(line):
            if event.get("kind") not in {"init", "result"}:
                continue
            for key, value in event.items():
                if key != "kind" and value is not None:
                    result[key] = value

    # Codex without --json prints a stable diagnostic header and a final
    # "tokens used" count. Parse it defensively so old skills still surface
    # useful metadata; dollar cost is intentionally not inferred.
    patterns = {
        "workdir": r"(?mi)^workdir:\s*(.+?)\s*$",
        "model": r"(?mi)^model:\s*(.+?)\s*$",
        "session_id": r"(?mi)^session id:\s*(\S+)\s*$",
    }
    for key, pattern in patterns.items():
        match = re.search(pattern, output)
        if match:
            result[key] = match.group(1).strip()
    token_match = re.search(
        r"(?mi)^tokens used\s*\r?\n\s*([0-9][0-9,]*)\s*$", output
    )
    if token_match:
        try:
            result["total_tokens"] = int(token_match.group(1).replace(",", ""))
        except ValueError:
            pass
    return result or None


def extract_dsh_result(output: str) -> Optional[dict]:
    """从 DSH ``--json`` 输出中汇总 session/workdir/累计 tokens/final 状态。"""
    if not output:
        return None
    result: dict[str, Any] = {}
    step_totals: dict[str, int] = {}
    for line in output.splitlines()[-400:]:
        obj = _load_json_line(line)
        if obj is not None and obj.get("type") == "status":
            turn = _first_int(obj.get("step"), obj.get("turn"))
            if turn is not None and turn > result.get("num_turns", 0):
                result["num_turns"] = turn
            usage = _extract_usage_tokens(obj.get("usage"))
            if obj.get("phase") == "turn_end":
                result.update(usage)
            else:
                for key, val in usage.items():
                    step_totals[key] = step_totals.get(key, 0) + val
        for event in parse_dsh_jsonl_line(line):
            if event.get("kind") not in {"init", "result"}:
                continue
            for key, value in event.items():
                if key != "kind" and value is not None:
                    result[key] = value
    for key, val in step_totals.items():
        result.setdefault(key, val)
    return result or None


def extract_gemini_result(output: str) -> Optional[dict]:
    """从 Gemini CLI ``-o json``（单对象）或 ``-o stream-json``（NDJSON）提取结果摘要。"""
    if not output:
        return None
    text = output.strip()
    whole: Optional[dict] = None
    if text.startswith("{"):
        try:
            candidate = json.loads(text)
            whole = candidate if isinstance(candidate, dict) else None
        except (TypeError, ValueError):
            whole = None
    if (
        whole is not None
        and "type" not in whole
        and any(key in whole for key in ("response", "stats", "session_id", "sessionId", "error"))
    ):
        stats_meta = _extract_gemini_stats(whole.get("stats") or whole.get("usage"))
        merged: dict[str, Any] = {**stats_meta}
        err_text = _extract_error_text(whole.get("error"))
        for key, raw in (
            ("session_id", whole.get("session_id") or whole.get("sessionId")),
            ("model", whole.get("model")),
            ("workdir", whole.get("cwd") or whole.get("workdir")),
            ("text", _clip(err_text) if err_text else (_clip(whole.get("response")) if whole.get("response") else None)),
        ):
            if raw is not None:
                merged[key] = raw
        if whole.get("error"):
            merged["is_error"] = True
        return merged or None

    lines = [json.dumps(whole)] if whole is not None else output.splitlines()[-400:]
    result: dict[str, Any] = {}
    last_error = ""
    for line in lines:
        for event in parse_gemini_stream_json_line(line):
            kind = event.get("kind")
            if kind in {"init", "result"}:
                for key, value in event.items():
                    if key != "kind" and value is not None:
                        result[key] = value
            elif kind == "text" and event.get("is_error") and event.get("text"):
                last_error = str(event["text"])
    if not result and last_error:
        result = {"is_error": True, "text": last_error}
    return result or None


_RESULT_EXTRACTORS: dict[str, Callable[[str], Optional[dict]]] = {
    CLAUDE_AGENT: extract_claude_result,
    CODEX_AGENT: extract_codex_result,
    DSH_AGENT: extract_dsh_result,
    GEMINI_AGENT: extract_gemini_result,
}


def _extract_result(agent: str, output: str) -> Optional[dict]:
    extractor = _RESULT_EXTRACTORS.get(agent)
    return extractor(output) if extractor is not None else None


# ── 生命周期跟踪 ──────────────────────────────────────────────────────────

FLUSH_INTERVAL_S = 0.5
CHUNK_CAP = 4096
STREAM_TOTAL_CAP = 256 * 1024
EVENTS_PER_FLUSH_CAP = 20
OUTPUT_TAIL_CAP = 4000
PENDING_BUFFER_CAP = 64 * 1024
MAX_AGE_S = 6 * 3600

_TERMINAL_FAILURE_STATUSES = {"error", "blocked", "disabled", "pending_approval"}


@dataclass
class _Entry:
    delegation_id: str
    sid: str
    spec: DelegationSpec
    command: str
    entry_key: str = ""
    emit: Optional[Callable[[str, str, dict], None]] = None
    is_alive: Optional[Callable[[str], bool]] = None
    created_at: float = field(default_factory=time.time)
    process_session_id: Optional[str] = None
    # A registry id can be reused, and get() also accepts unique prefixes. Pin the exact
    # registration returned at binding, never adopt a later process with the same name.
    process_session: Any = field(default=None, repr=False, compare=False)
    process_handle: Any = field(default=None, repr=False, compare=False)
    process_owner: tuple = field(default=(), repr=False)
    renewed_at: Optional[float] = None
    process_offset: int = 0
    pending: str = ""
    remainder: str = ""
    skipping_line: bool = False
    streamed: int = 0
    stream_capped: bool = False

    def __post_init__(self) -> None:
        if not self.entry_key:
            self.entry_key = self.delegation_id

    def owns(self, proc) -> bool:
        return (proc is not None and self.process_session is proc and self.process_session_id == proc.id
                and self.process_handle is getattr(proc, "process", None)
                and self.process_owner == _process_owner(proc))

    def append_output(self, text: str) -> None:
        """Caller holds the tracker lock. Keep a bounded tail and remember a cut record."""
        self.pending += _strip_ansi(text)
        if len(self.pending) > PENDING_BUFFER_CAP:
            self.skipping_line = self.pending[-PENDING_BUFFER_CAP - 1] != "\n"
            self.pending = self.pending[-PENDING_BUFFER_CAP:]
            self.remainder = ""


def _process_owner(proc) -> tuple:
    # ProcessRegistry.transfer_ownership updates the registration in place.
    return (getattr(proc, "owner_task_id", None), getattr(proc, "session_key", None))


def _redact(text: str) -> str:
    from agent.redact import redact_sensitive_text

    return redact_sensitive_text(text, force=True)


def _strip_ansi(text: str) -> str:
    from utils.text import strip_ansi

    return strip_ansi(text)


class DelegationTracker:
    """CLI 委派生命周期跟踪器（gateway 进程内单例）。

    线程模型：``handle_tool_start``/``handle_tool_complete`` 来自 agent 线程；
    后台 ``on_chunk`` 来自 process_registry reader，前台 chunk 来自 terminal
    drain 线程；冲刷与终态检测在自有 watcher daemon 线程。所有共享状态由
    ``_lock`` 保护，事件发送不持锁。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._emit: Optional[Callable[[str, str, dict], None]] = None
        self._is_alive: Optional[Callable[[str], bool]] = None
        self._entries: dict[str, _Entry] = {}
        self._by_process: dict[str, str] = {}
        self._foreground_by_call_id: dict[str, list[str]] = {}
        self._watcher: Optional[threading.Thread] = None

    # -- 装配 --------------------------------------------------------------

    def configure(
        self,
        emit: Optional[Callable[[str, str, dict], None]],
        is_alive: Callable[[str], bool] | None = None,
    ) -> None:
        self._emit = emit
        self._is_alive = is_alive

    def reset(self) -> None:
        """仅测试用：清空全部状态。"""
        with self._lock:
            self._entries.clear()
            self._by_process.clear()
            self._foreground_by_call_id.clear()

    def _send(
        self,
        event: str,
        sid: str,
        payload: dict,
        *,
        emit: Optional[Callable[[str, str, dict], None]] = None,
    ) -> None:
        target = emit if emit is not None else self._emit
        if target is None:
            return
        try:
            target(event, sid, payload)
        except Exception:
            pass

    def _entry_is_alive(self, entry: _Entry) -> bool:
        check = entry.is_alive if entry.is_alive is not None else self._is_alive
        return True if check is None else _safe_alive(check, entry.sid)

    @staticmethod
    def _entry_key(tool_call_id: str, scope: Optional[str]) -> str:
        return f"{scope}:{tool_call_id}" if scope else tool_call_id

    # -- 工具调用钩子 --------------------------------------------------------

    def handle_tool_start(
        self,
        sid: str,
        tool_call_id: str,
        name: str,
        args: dict,
        *,
        scope: Optional[str] = None,
        emit: Optional[Callable[[str, str, dict], None]] = None,
        is_alive: Optional[Callable[[str], bool]] = None,
    ) -> None:
        if name != "terminal" or not tool_call_id:
            return
        command = str((args or {}).get("command") or "")
        spec = classify_cli_delegation(command, args)
        if spec is None:
            return
        entry_key = self._entry_key(tool_call_id, scope)
        entry = _Entry(
            delegation_id=tool_call_id,
            sid=sid,
            spec=spec,
            command=command,
            entry_key=entry_key,
            emit=emit,
            is_alive=is_alive,
        )
        with self._lock:
            existing = self._entries.get(entry_key)
            if existing is not None and existing.process_session_id:
                # An earlier background process from a prior turn reused the same
                # (scope, tool_call_id): preserve it under its unique process id.
                preserved_key = f"{entry_key}@{existing.process_session_id}"
                existing.entry_key = preserved_key
                self._entries[preserved_key] = existing
                self._by_process[existing.process_session_id] = preserved_key
            self._entries[entry_key] = entry
            if not spec.flags.get("background"):
                keys = self._foreground_by_call_id.setdefault(tool_call_id, [])
                if entry_key not in keys:
                    keys.append(entry_key)
        self._send("delegation.cli.started", sid, self._started_payload(entry), emit=entry.emit)

    def handle_tool_complete(
        self,
        sid: str,
        tool_call_id: str,
        name: str,
        result: Any,
        *,
        scope: Optional[str] = None,
    ) -> None:
        if name != "terminal":
            return
        entry_key = self._entry_key(tool_call_id, scope)
        with self._lock:
            entry = self._entries.get(entry_key)
        if entry is None:
            return

        parsed = result if isinstance(result, dict) else None
        if parsed is None and isinstance(result, str):
            try:
                candidate = json.loads(result)
                parsed = candidate if isinstance(candidate, dict) else None
            except Exception:
                parsed = None

        status = str((parsed or {}).get("status") or "")
        error = (parsed or {}).get("error")
        exit_code = (parsed or {}).get("exit_code")
        failed = (
            status in _TERMINAL_FAILURE_STATUSES
            or bool(error)
            or (isinstance(exit_code, int) and exit_code != 0)
        )

        if entry.spec.flags.get("background"):
            process_session_id = str((parsed or {}).get("session_id") or "")
            if process_session_id and not failed:
                # Bind under proc._lock -> self._lock so early output already buffered in
                # ProcessSession is seeded with an exact char watermark and never duplicated
                # or lost against concurrent reader on_chunk callbacks.
                proc = self._lookup_process(process_session_id)
                if getattr(proc, "id", None) != process_session_id:
                    proc = None
                proc_lock = getattr(proc, "_lock", None)
                with proc_lock if proc_lock is not None else contextlib.nullcontext():
                    early = str(getattr(proc, "output_buffer", "") or "") if proc is not None else ""
                    total_chars = (
                        max(int(getattr(proc, "total_output_chars", 0) or 0), len(early))
                        if proc is not None
                        else 0
                    )
                    with self._lock:
                        if early and entry.process_offset == 0 and not entry.pending:
                            entry.append_output(early)
                        entry.process_offset = total_chars
                        entry.process_session = proc
                        entry.process_handle = getattr(proc, "process", None)
                        entry.process_owner = _process_owner(proc)
                        entry.process_session_id = process_session_id
                        self._by_process[process_session_id] = entry.entry_key
                self._ensure_watcher()
                return
            # 后台启动失败：直接终态。
            self._complete(
                entry,
                status="failed",
                exit_code=exit_code if isinstance(exit_code, int) else None,
                output=str((parsed or {}).get("output") or ""),
                workdir=(parsed or {}).get("cwd") or (parsed or {}).get("workdir"),
            )
            return

        output = str((parsed or {}).get("output") or ("" if parsed is not None else result or ""))
        self._complete(
            entry,
            status="failed" if failed else "completed",
            exit_code=exit_code if isinstance(exit_code, int) else None,
            output=output,
            workdir=(parsed or {}).get("cwd") or (parsed or {}).get("workdir"),
        )

    # -- 前后台输出流 --------------------------------------------------------

    def on_chunk(self, process_session: Any, chunk: str) -> None:
        if not chunk:
            return
        psid = str(getattr(process_session, "id", "") or "")
        if not psid:
            return
        proc_lock = getattr(process_session, "_lock", None)
        has_watermark = hasattr(process_session, "total_output_chars")
        # Always preserve lock order: proc._lock -> self._lock.
        with proc_lock if proc_lock is not None else contextlib.nullcontext():
            buf = str(getattr(process_session, "output_buffer", "") or "") if has_watermark else ""
            total_chars = (
                max(int(getattr(process_session, "total_output_chars", 0) or 0), len(buf))
                if has_watermark
                else 0
            )
            with self._lock:
                entry_key = self._by_process.get(psid)
                if entry_key is None:
                    return
                entry = self._entries.get(entry_key)
                if entry is None or not entry.owns(process_session):
                    return
                if has_watermark:
                    delta = total_chars - entry.process_offset
                    if delta <= 0:
                        return
                    fresh = buf[-min(delta, len(buf)):] if buf else str(chunk)
                    entry.process_offset = total_chars
                else:
                    fresh = str(chunk)
                entry.append_output(fresh)

    def on_foreground_chunk(self, tool_call_id: str, chunk: str) -> None:
        """Accept live stdout/stderr from a foreground terminal invocation."""
        if not tool_call_id or not chunk:
            return
        with self._lock:
            keys = self._foreground_by_call_id.get(tool_call_id)
            # Fail closed if multiple sessions/profiles concurrently share the same foreground
            # tool_call_id; never allow a legacy background entry with the same id to shadow it.
            if not keys or len(keys) != 1:
                return
            entry = self._entries.get(keys[0])
            if entry is None or entry.spec.flags.get("background"):
                return
            entry.append_output(str(chunk))
        self._ensure_watcher()

    def _active_entries_locked(self) -> list[_Entry]:
        return [
            entry for entry in self._entries.values()
            if entry.process_session_id is not None
            or not entry.spec.flags.get("background")
        ]

    def _ensure_watcher(self) -> None:
        with self._lock:
            if self._watcher is not None and self._watcher.is_alive():
                return
            thread = threading.Thread(
                target=self._watch_loop, name="cli-delegation-watch", daemon=True
            )
            self._watcher = thread
            thread.start()

    def _watch_loop(self) -> None:
        current = threading.current_thread()
        while True:
            time.sleep(FLUSH_INTERVAL_S)
            with self._lock:
                active = self._active_entries_locked()
                if not active:
                    if self._watcher is current:
                        self._watcher = None
                    return
            for entry in active:
                try:
                    if not self._entry_is_alive(entry):
                        self._forget(entry)
                        continue
                    if entry.process_session_id is not None:
                        self._tick_entry(entry)
                    else:
                        self._flush_entry(entry)
                except Exception:
                    pass
            self._sweep()
            with self._lock:
                if not self._active_entries_locked():
                    if self._watcher is current:
                        self._watcher = None
                    return

    def _tick_entry(self, entry: _Entry, *, renew_at: Optional[float] = None) -> None:
        self._flush_entry(entry)
        process_session = self._lookup_process(entry.process_session_id)
        if not entry.owns(process_session):
            self._complete(entry, status="lost", exit_code=None, output="")
            return
        if renew_at is not None and self._can_renew(process_session):
            with self._lock:
                if self._by_process.get(process_session.id) == entry.entry_key:
                    entry.renewed_at = renew_at
                    return
        if getattr(process_session, "exited", False):
            reason = str(getattr(process_session, "completion_reason", "") or "")
            exit_code = getattr(process_session, "exit_code", None)
            if exit_code == 0:
                status = "completed"
            elif reason == "killed":
                status = "killed"
            elif reason in ("lost", "failed_start"):
                status = "lost"
            else:
                status = "failed"
            buffer = str(getattr(process_session, "output_buffer", "") or "")
            self._complete(
                entry,
                status=status,
                exit_code=exit_code if isinstance(exit_code, int) else None,
                output=buffer,
            )
        elif renew_at is not None:
            self._complete(entry, status="lost", exit_code=None, output="")

    @staticmethod
    def _can_renew(process_session: Any) -> bool:
        if getattr(process_session, "exited", None) is not False:
            return False
        # A sandbox/PTY registration can have no Popen. If it has one, a stopped
        # handle overrides an exited flag the reader has not caught up with yet.
        handle = getattr(process_session, "process", None)
        try:
            return handle is None or handle.poll() is None
        except Exception:
            logger.debug("CLI process liveness probe failed", exc_info=True)
            return False

    def _flush_entry(self, entry: _Entry) -> None:
        chunk_out, events = self._drain(entry, final=False)
        if chunk_out or events:
            self._send("delegation.cli.output", entry.sid, {
                "delegation_id": entry.delegation_id,
                "process_session_id": entry.process_session_id,
                "chunk": chunk_out,
                "truncated": entry.stream_capped,
                "events": events,
            }, emit=entry.emit)

    @staticmethod
    def _lookup_process(process_session_id: Optional[str]) -> Any:
        if not process_session_id:
            return None
        try:
            from terminal_backends.process_registry import process_registry

            return process_registry.get(process_session_id)
        except Exception:
            return None

    def _drain(self, entry: _Entry, final: bool) -> tuple[str, list[dict]]:
        with self._lock:
            pending = entry.pending
            entry.pending = ""
            data = entry.remainder + pending
            if entry.skipping_line:
                # Never parse the suffix of an oversized JSONL record as a new event.
                _, end, data = data.partition("\n")
                entry.skipping_line = not end
            if final:
                lines = data.splitlines()
                entry.remainder = ""
            else:
                parts = data.split("\n")
                entry.remainder = parts.pop()
                if len(entry.remainder) > PENDING_BUFFER_CAP:
                    entry.remainder = ""
                    entry.skipping_line = True
                lines = parts
            capped = entry.stream_capped
            remaining = STREAM_TOTAL_CAP - entry.streamed
            entry.streamed += min(len(pending), remaining)
            if len(pending) > remaining:
                entry.stream_capped = True
                pending = pending[:remaining]

        events: list[dict] = []
        for line in lines:
            if len(events) >= EVENTS_PER_FLUSH_CAP:
                break
            events.extend(normalize_output_line(entry.spec.agent, line))
        events = events[:EVENTS_PER_FLUSH_CAP]
        for event in events:
            if event.get("text"):
                event["text"] = _redact(str(event["text"]))
            if event.get("tool_name"):
                event["tool_name"] = _redact(str(event["tool_name"]))

        if capped or not pending:
            chunk_out = ""
        else:
            visible_pending = "\n".join(
                line for line in pending.split("\n") if "__HERMES_CWD_" not in line
            )
            chunk_out = _redact(visible_pending[-CHUNK_CAP:])
        return chunk_out, events

    def _sweep(self) -> None:
        now = time.time()
        with self._lock:
            entries = list(self._entries.values())
        for entry in entries:
            if not self._entry_is_alive(entry):
                self._forget(entry)
            elif now - (entry.renewed_at or entry.created_at) >= MAX_AGE_S:
                if entry.process_session_id is None:
                    self._forget(entry)
                else:
                    self._tick_entry(entry, renew_at=now)

    # -- 终态 ---------------------------------------------------------------

    def _complete(
        self,
        entry: _Entry,
        status: str,
        exit_code: Optional[int],
        output: str,
        workdir: Any = None,
    ) -> None:
        with self._lock:
            if self._entries.get(entry.entry_key) is not entry:
                return
        chunk_out, events = self._drain(entry, final=True)
        if chunk_out or events:
            self._send("delegation.cli.output", entry.sid, {
                "delegation_id": entry.delegation_id,
                "process_session_id": entry.process_session_id,
                "chunk": chunk_out,
                "truncated": entry.stream_capped,
                "events": events,
            }, emit=entry.emit)
        tail = _strip_ansi(str(output or ""))[-OUTPUT_TAIL_CAP:]
        result = _extract_result(entry.spec.agent, output) or {}
        if _static_workdir(workdir) and not result.get("workdir"):
            result["workdir"] = _static_workdir(workdir)
        if entry.spec.workdir and not result.get("workdir"):
            result["workdir"] = entry.spec.workdir
        if entry.spec.flags.get("model") and not result.get("model"):
            result["model"] = entry.spec.flags["model"]
        payload = {
            "delegation_id": entry.delegation_id,
            "agent": entry.spec.agent,
            "execution": "background" if entry.spec.flags.get("background") else "foreground",
            "status": status,
            "exit_code": exit_code,
            "duration_s": round(time.time() - entry.created_at, 3),
            "output_tail": _redact(tail),
            "result": result or None,
        }
        self._forget(entry)
        self._send("delegation.cli.completed", entry.sid, payload, emit=entry.emit)

    def _forget(self, entry: _Entry) -> None:
        with self._lock:
            if self._entries.get(entry.entry_key) is not entry:
                return
            self._entries.pop(entry.entry_key, None)
            if (
                entry.process_session_id is not None
                and self._by_process.get(entry.process_session_id) == entry.entry_key
            ):
                self._by_process.pop(entry.process_session_id, None)
            keys = self._foreground_by_call_id.get(entry.delegation_id)
            if keys is not None:
                if entry.entry_key in keys:
                    keys.remove(entry.entry_key)
                if not keys:
                    self._foreground_by_call_id.pop(entry.delegation_id, None)

    def _started_payload(self, entry: _Entry) -> dict:
        spec = entry.spec
        return {
            "delegation_id": entry.delegation_id,
            "tool_id": entry.delegation_id,
            "agent": spec.agent,
            "mode": spec.mode,
            "execution": "background" if spec.flags.get("background") else "foreground",
            "command_redacted": _redact(entry.command)[:COMMAND_CAP],
            "prompt_excerpt": spec.prompt_excerpt,
            "workdir": spec.workdir,
            "flags": spec.flags,
        }


def _safe_alive(is_alive: Callable[[str], bool], sid: str) -> bool:
    try:
        return bool(is_alive(sid))
    except Exception:
        return True


tracker = DelegationTracker()
