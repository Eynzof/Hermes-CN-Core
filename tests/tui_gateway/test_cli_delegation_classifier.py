"""P-047: CLI 委派分类器与输出归一化的表驱动单测。

FIXTURES 与桌面端前端分类器共用同一份字面用例
（Hermes-CN-Desktop: web/src/lib/cli-delegation.test.ts），
改动任意一侧必须同步另一侧——两边的分类语义必须一致，
否则旧内核回退模式下桌面端会与新内核事件判定不一致。
"""
from __future__ import annotations


from tui_gateway.cli_delegation import (
    classify_cli_delegation,
    extract_claude_result,
    extract_codex_result,
    extract_dsh_result,
    extract_gemini_result,
    normalize_output_line,
    parse_claude_stream_json_line,
    parse_codex_jsonl_line,
    parse_dsh_jsonl_line,
    parse_gemini_stream_json_line,
)

# ── 共享 fixture 表（与 Desktop cli-delegation.test.ts 保持字面一致） ──────

FIXTURES = [
    {
        "name": "claude-print-basic",
        "command": "claude -p 'Add error handling to all API calls in src/' --allowedTools 'Read,Edit' --max-turns 10",
        "args": {"workdir": "/proj"},
        "expect": {
            "agent": "claude-code",
            "mode": "print",
            "prompt": "Add error handling to all API calls in src/",
            "workdir": "/proj",
            "flags": {"print": True, "max_turns": 10},
        },
    },
    {
        "name": "claude-output-json",
        "command": "claude -p 'Analyze auth.py for security issues' --output-format json --max-turns 5",
        "args": {},
        "expect": {
            "agent": "claude-code",
            "mode": "print",
            "prompt": "Analyze auth.py for security issues",
            "flags": {"output_format": "json", "max_turns": 5},
        },
    },
    {
        "name": "claude-stream-json",
        "command": "claude -p 'Write a summary' --output-format stream-json --verbose --include-partial-messages",
        "args": {"background": True},
        "expect": {
            "agent": "claude-code",
            "mode": "print",
            "prompt": "Write a summary",
            "flags": {
                "output_format": "stream-json",
                "verbose": True,
                "include_partial_messages": True,
                "background": True,
            },
        },
    },
    {
        "name": "claude-pipe-tail",
        "command": 'cat notes.md | claude -p "Summarize this document"',
        "args": {},
        "expect": {
            "agent": "claude-code",
            "mode": "print",
            "prompt": "Summarize this document",
        },
    },
    {
        "name": "claude-pipe-head",
        "command": "claude -p 'Explain X' --output-format stream-json --verbose | jq -rj '.text'",
        "args": {},
        "expect": {
            "agent": "claude-code",
            "mode": "print",
            "prompt": "Explain X",
            "flags": {"output_format": "stream-json"},
        },
    },
    {
        "name": "claude-cd-workdir",
        "command": "cd /repo && claude -p 'fix tests'",
        "args": {},
        "expect": {
            "agent": "claude-code",
            "mode": "print",
            "prompt": "fix tests",
            "workdir": "/repo",
        },
    },
    {
        "name": "claude-env-prefix",
        "command": "ANTHROPIC_MODEL=opus claude -p hi",
        "args": {},
        "expect": {"agent": "claude-code", "mode": "print", "prompt": "hi"},
    },
    {
        "name": "claude-timeout-wrapper",
        "command": "timeout 300 claude -p 'long task'",
        "args": {},
        "expect": {"agent": "claude-code", "mode": "print", "prompt": "long task"},
    },
    {
        "name": "claude-bash-lc",
        "command": "bash -lc \"claude -p 'quoted task' --output-format json\"",
        "args": {},
        "expect": {
            "agent": "claude-code",
            "mode": "print",
            "prompt": "quoted task",
            "flags": {"output_format": "json"},
        },
    },
    {
        "name": "claude-resume",
        "command": "claude -p 'Continue the refactor' --resume abc-123 --max-turns 5",
        "args": {},
        "expect": {
            "agent": "claude-code",
            "mode": "resume",
            "prompt": "Continue the refactor",
            "flags": {"resume_session": "abc-123"},
        },
    },
    {
        "name": "claude-continue",
        "command": "claude --continue -p 'keep going'",
        "args": {},
        "expect": {
            "agent": "claude-code",
            "mode": "resume",
            "prompt": "keep going",
            "flags": {"continue": True},
        },
    },
    {
        "name": "claude-interactive-bare",
        "command": "claude",
        "args": {"pty": True},
        "expect": {
            "agent": "claude-code",
            "mode": "interactive",
            "prompt": "",
            "flags": {"pty": True},
        },
    },
    {
        "name": "claude-redirect",
        "command": "claude -p 'Start refactor' --output-format json > /tmp/session.json",
        "args": {},
        "expect": {
            "agent": "claude-code",
            "mode": "print",
            "prompt": "Start refactor",
            "flags": {"output_format": "json"},
        },
    },
    {
        "name": "chained-after-build",
        "command": "echo done && claude -p 'after build'",
        "args": {},
        "expect": {"agent": "claude-code", "mode": "print", "prompt": "after build"},
    },
    {
        "name": "codex-exec",
        "command": "codex exec 'Add dark mode toggle to settings'",
        "args": {"pty": True},
        "expect": {
            "agent": "codex",
            "mode": "exec",
            "prompt": "Add dark mode toggle to settings",
            "flags": {"pty": True},
        },
    },
    {
        "name": "codex-exec-background",
        "command": "codex exec --full-auto 'Refactor the auth module'",
        "args": {"background": True, "pty": True},
        "expect": {
            "agent": "codex",
            "mode": "exec",
            "prompt": "Refactor the auth module",
            "flags": {"full_auto": True, "background": True, "pty": True},
        },
    },
    {
        "name": "codex-exec-json",
        "command": "codex exec --json --full-auto 'task'",
        "args": {},
        "expect": {
            "agent": "codex",
            "mode": "exec",
            "prompt": "task",
            "flags": {"json": True, "full_auto": True},
        },
    },
    {
        "name": "codex-dynamic-cd-not-reported-as-dollar",
        "command": "cd $(mktemp -d) && git init -q && codex exec 'task'",
        "args": {},
        "expect": {
            "agent": "codex",
            "mode": "exec",
            "prompt": "task",
            "workdir": None,
        },
    },
    {
        "name": "codex-review",
        "command": "codex review --base origin/main",
        "args": {},
        "expect": {"agent": "codex", "mode": "review", "prompt": ""},
    },
    {
        "name": "codex-cd-flag-before-subcommand",
        "command": "codex -C /work exec 'task'",
        "args": {},
        "expect": {
            "agent": "codex",
            "mode": "exec",
            "prompt": "task",
            "workdir": "/work",
        },
    },
    {
        "name": "codex-resume",
        "command": "codex resume 019a-xyz 'continue the task'",
        "args": {},
        "expect": {
            "agent": "codex",
            "mode": "resume",
            "prompt": "continue the task",
            "flags": {"resume_session": "019a-xyz"},
        },
    },
    {
        "name": "codex-login-utility",
        "command": "codex login",
        "args": {},
        "expect": None,
    },
    {
        "name": "claude-version-utility",
        "command": "claude --version",
        "args": {},
        "expect": None,
    },
    {
        "name": "claude-mcp-utility",
        "command": "claude mcp list",
        "args": {},
        "expect": None,
    },
    {
        "name": "tmux-wrapped-excluded",
        "command": "tmux send-keys -t claude-work 'cd /p && claude' Enter",
        "args": {},
        "expect": None,
    },
    {
        "name": "ssh-remote-excluded",
        "command": "ssh host claude -p x",
        "args": {},
        "expect": None,
    },
    {
        "name": "which-claude-not-delegation",
        "command": "which claude",
        "args": {},
        "expect": None,
    },
    {
        "name": "npm-install-not-delegation",
        "command": "npm install -g @anthropic-ai/claude-code",
        "args": {},
        "expect": None,
    },
    {
        "name": "unrelated-command",
        "command": "ls -la /tmp",
        "args": {},
        "expect": None,
    },
    # ── P-212: 取值型 flag 白名单回归 ─────────────────────────────────────
    {
        "name": "codex-exec-effort-and-output-last-message",
        "command": (
            'codex exec -m gpt-6.3-astra --effort high --sandbox workspace-write '
            '--json -o codex_last_msg.txt "你现在是执行开发者，负责修复回归"'
        ),
        "args": {"background": True, "pty": True},
        "expect": {
            "agent": "codex",
            "mode": "exec",
            "prompt": "你现在是执行开发者，负责修复回归",
            "flags": {
                "model": "gpt-6.3-astra",
                "effort": "high",
                "sandbox": "workspace-write",
                "json": True,
                "background": True,
                "pty": True,
            },
        },
    },
    {
        "name": "codex-exec-config-and-extended-value-flags",
        "command": (
            "codex exec -c model_reasoning_effort=high --add-dir /extra "
            "-a never --color never --enable web --disable foo "
            "--web-search live --reasoning-summary concise --verbosity high "
            "--service-tier fast --approvals-reviewer auto-review 'Audit auth flow'"
        ),
        "args": {},
        "expect": {
            "agent": "codex",
            "mode": "exec",
            "prompt": "Audit auth flow",
        },
    },
    {
        "name": "codex-global-config-before-exec-subcommand",
        "command": "codex -c model_reasoning_effort=high --effort=max exec 'Fix race condition'",
        "args": {},
        "expect": {
            "agent": "codex",
            "mode": "exec",
            "prompt": "Fix race condition",
            "flags": {"effort": "max"},
        },
    },
    {
        "name": "codex-double-dash-terminator",
        "command": "codex exec --effort high -- --fix-leading-dash-prompt",
        "args": {},
        "expect": {
            "agent": "codex",
            "mode": "exec",
            "prompt": "--fix-leading-dash-prompt",
            "flags": {"effort": "high"},
        },
    },
    {
        "name": "claude-print-effort-and-extended-value-flags",
        "command": (
            "claude -p --effort high --agent reviewer -n sprint-audit "
            "--max-budget-usd 2.5 --tools Read,Edit --plugin-dir /opt/p "
            "'Review gateway callbacks'"
        ),
        "args": {},
        "expect": {
            "agent": "claude-code",
            "mode": "print",
            "prompt": "Review gateway callbacks",
            "flags": {"print": True, "effort": "high"},
        },
    },
    {
        "name": "claude-double-dash-terminator-allows-help-in-prompt",
        "command": "claude -p --effort=high -- --help",
        "args": {},
        "expect": {
            "agent": "claude-code",
            "mode": "print",
            "prompt": "--help",
            "flags": {"print": True, "effort": "high"},
        },
    },
    {
        "name": "claude-effort-before-utility-subcommand-excluded",
        "command": "claude --effort high mcp list",
        "args": {},
        "expect": None,
    },
    # ── P-212: dsh (DeepSeek Harness) ─────────────────────────────────────
    {
        "name": "dsh-headless-json",
        "command": "dsh headless --json --approval-policy never 'Add unit tests for parser'",
        "args": {"workdir": "/proj", "background": True},
        "expect": {
            "agent": "dsh",
            "mode": "headless",
            "prompt": "Add unit tests for parser",
            "workdir": "/proj",
            "flags": {"json": True, "approval_policy": "never", "background": True},
        },
    },
    {
        "name": "dsh-profile-before-headless",
        "command": (
            "dsh --profile dev --patch ./model.yml -C /repo headless --json "
            "--permission-mode workspace-write --add-dir /repo/.git 'Fix parser bug'"
        ),
        "args": {},
        "expect": {
            "agent": "dsh",
            "mode": "headless",
            "prompt": "Fix parser bug",
            "workdir": "/repo",
            "flags": {
                "profile": "dev",
                "json": True,
                "permission_mode": "workspace-write",
            },
        },
    },
    {
        "name": "dsh-profile-headless-shorthand",
        "command": "dsh --profile headless --from-default-profile headless --json 'Summarize boundaries'",
        "args": {},
        "expect": {
            "agent": "dsh",
            "mode": "headless",
            "prompt": "Summarize boundaries",
            "flags": {"profile": "headless", "json": True},
        },
    },
    {
        "name": "dsh-headless-resume",
        "command": "dsh headless --json --session-id session-xyz --approval-policy never 'Continue fix'",
        "args": {},
        "expect": {
            "agent": "dsh",
            "mode": "resume",
            "prompt": "Continue fix",
            "flags": {"json": True, "resume_session": "session-xyz"},
        },
    },
    {
        "name": "dsh-headless-stdin-dash",
        "command": "git diff | dsh headless --json --approval-policy never -",
        "args": {},
        "expect": {
            "agent": "dsh",
            "mode": "headless",
            "prompt": "",
            "flags": {"json": True, "approval_policy": "never"},
        },
    },
    {
        "name": "dsh-help-excluded",
        "command": "dsh headless --help",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-version-excluded",
        "command": "dsh --version",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-dump-config-excluded",
        "command": "dsh headless --dump-config",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-dump-default-config-excluded",
        "command": "dsh --profile headless --dump-default-config",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-plugin-excluded",
        "command": "dsh plugin --profile headless add @scope/pkg",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-auth-excluded",
        "command": "dsh auth status",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-login-excluded",
        "command": "dsh login",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-config-excluded",
        "command": "dsh config show",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-short-profile-cd-effort-max-turns",
        "command": "dsh -p headless --cd /work --effort high --max-turns 5 -o json 'Refactor parser'",
        "args": {},
        "expect": {
            "agent": "dsh",
            "mode": "headless",
            "prompt": "Refactor parser",
            "workdir": "/work",
            "flags": {"profile": "headless"},
        },
    },
    {
        "name": "dsh-non-headless-profile-from-default-headless-excluded",
        "command": "dsh --profile web --from-default-profile headless",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-upgrade-excluded",
        "command": "dsh upgrade",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-mcp-excluded",
        "command": "dsh mcp list",
        "args": {},
        "expect": None,
    },
    {
        "name": "dsh-web-excluded",
        "command": "dsh web",
        "args": {},
        "expect": None,
    },
    # ── P-212: gemini (Gemini CLI) ────────────────────────────────────────
    {
        "name": "gemini-prompt-stream-json",
        "command": (
            "gemini -p 'Add retry logic to HTTP client' -m pro "
            "--approval-mode auto_edit --include-directories ../shared -o stream-json"
        ),
        "args": {"background": True, "workdir": "/backend"},
        "expect": {
            "agent": "gemini",
            "mode": "print",
            "prompt": "Add retry logic to HTTP client",
            "workdir": "/backend",
            "flags": {
                "print": True,
                "model": "pro",
                "approval_mode": "auto_edit",
                "output_format": "stream-json",
                "background": True,
            },
        },
    },
    {
        "name": "gemini-session-id-cwd-sandbox-auto",
        "command": "gemini --session-id gem-9 -C /repo --sandbox auto 'Audit auth'",
        "args": {},
        "expect": {
            "agent": "gemini",
            "mode": "print",
            "prompt": "Audit auth",
            "workdir": "/repo",
            "flags": {"sandbox": "auto"},
        },
    },
    {
        "name": "gemini-cwd-and-numeric-sandbox",
        "command": "gemini --cwd /repo --sandbox 1 -p 'Check config'",
        "args": {},
        "expect": {
            "agent": "gemini",
            "mode": "print",
            "prompt": "Check config",
            "workdir": "/repo",
            "flags": {"print": True, "sandbox": "1"},
        },
    },
    {
        "name": "gemini-double-dash-allows-utility-word-as-prompt",
        "command": "gemini -- mcp",
        "args": {},
        "expect": {
            "agent": "gemini",
            "mode": "print",
            "prompt": "mcp",
        },
    },
    {
        "name": "stdin-dash-stripped-claude",
        "command": "cat diff.patch | claude -p -",
        "args": {},
        "expect": {"agent": "claude-code", "mode": "print", "prompt": ""},
    },
    {
        "name": "stdin-dash-stripped-codex-exec",
        "command": "cat prompt.txt | codex exec --json -",
        "args": {},
        "expect": {"agent": "codex", "mode": "exec", "prompt": "", "flags": {"json": True}},
    },
    {
        "name": "stdin-dash-stripped-codex-resume",
        "command": "cat prompt.txt | codex resume 019a-xyz -",
        "args": {},
        "expect": {
            "agent": "codex",
            "mode": "resume",
            "prompt": "",
            "flags": {"resume_session": "019a-xyz"},
        },
    },
    {
        "name": "stdin-dash-stripped-gemini",
        "command": "cat diff.patch | gemini -p -",
        "args": {},
        "expect": {"agent": "gemini", "mode": "print", "prompt": "", "flags": {"print": True}},
    },
    {
        "name": "gemini-long-prompt-flag-json",
        "command": "gemini --model=gemini-2.5-pro --output-format=json --prompt 'Explain server lifecycle'",
        "args": {},
        "expect": {
            "agent": "gemini",
            "mode": "print",
            "prompt": "Explain server lifecycle",
            "flags": {
                "print": True,
                "model": "gemini-2.5-pro",
                "output_format": "json",
            },
        },
    },
    {
        "name": "gemini-resume-with-prompt",
        "command": "gemini --resume latest -p 'Now add unit tests' --approval-mode auto_edit -o json",
        "args": {},
        "expect": {
            "agent": "gemini",
            "mode": "resume",
            "prompt": "Now add unit tests",
            "flags": {
                "resume_session": "latest",
                "print": True,
                "approval_mode": "auto_edit",
                "output_format": "json",
            },
        },
    },
    {
        "name": "gemini-positional-prompt-with-sandbox-value",
        "command": "gemini --sandbox docker -m gemini-2.5-flash 'Audit auth module'",
        "args": {},
        "expect": {
            "agent": "gemini",
            "mode": "print",
            "prompt": "Audit auth module",
            "flags": {"sandbox": "docker", "model": "gemini-2.5-flash"},
        },
    },
    {
        "name": "gemini-positional-prompt-with-boolean-sandbox",
        "command": "gemini --sandbox 'Audit auth module'",
        "args": {},
        "expect": {
            "agent": "gemini",
            "mode": "print",
            "prompt": "Audit auth module",
            "flags": {"sandbox": True},
        },
    },
    {
        "name": "gemini-list-sessions-excluded",
        "command": "gemini --list-sessions",
        "args": {},
        "expect": None,
    },
    {
        "name": "gemini-version-excluded",
        "command": "gemini --version",
        "args": {},
        "expect": None,
    },
    {
        "name": "gemini-help-excluded",
        "command": "gemini --help",
        "args": {},
        "expect": None,
    },
    {
        "name": "gemini-mcp-utility-excluded",
        "command": "gemini mcp list",
        "args": {},
        "expect": None,
    },
]


def test_classifier_fixtures():
    for case in FIXTURES:
        spec = classify_cli_delegation(case["command"], case["args"])
        expect = case["expect"]
        if expect is None:
            assert spec is None, f"{case['name']}: 应判定为非委派，实际 {spec}"
            continue
        assert spec is not None, f"{case['name']}: 应判定为委派，实际 None"
        assert spec.agent == expect["agent"], f"{case['name']}: agent"
        assert spec.mode == expect["mode"], f"{case['name']}: mode"
        assert spec.prompt_excerpt == expect["prompt"], f"{case['name']}: prompt"
        if "workdir" in expect:
            assert spec.workdir == expect["workdir"], f"{case['name']}: workdir"
        for key, value in expect.get("flags", {}).items():
            assert spec.flags.get(key) == value, (
                f"{case['name']}: flags[{key}] 期望 {value!r} 实际 {spec.flags.get(key)!r}"
            )


def test_prompt_excerpt_is_single_line_and_capped():
    prompt = "line one\nline two   with   spaces" + "x" * 400
    spec = classify_cli_delegation(f"claude -p '{prompt}'", {})
    assert spec is not None
    assert "\n" not in spec.prompt_excerpt
    assert len(spec.prompt_excerpt) <= 200


def test_unbalanced_quotes_fall_back_to_whitespace_split():
    spec = classify_cli_delegation("claude -p 'unterminated task", {})
    assert spec is not None
    assert spec.agent == "claude-code"
    assert spec.mode == "print"


# ── 归一化解析 ────────────────────────────────────────────────────────────


def test_parse_claude_stream_json_lines():
    init = parse_claude_stream_json_line(
        '{"type":"system","subtype":"init","session_id":"s-1","model":"opus"}'
    )
    assert init == [{"kind": "init", "session_id": "s-1", "model": "opus"}]

    text = parse_claude_stream_json_line(
        '{"type":"assistant","message":{"content":[{"type":"text","text":"hello"}]}}'
    )
    assert text == [{"kind": "text", "text": "hello"}]

    tool = parse_claude_stream_json_line(
        '{"type":"assistant","message":{"content":['
        '{"type":"tool_use","name":"Bash","input":{}},'
        '{"type":"text","text":"running"}]}}'
    )
    assert {"kind": "tool_use", "tool_name": "Bash"} in tool
    assert {"kind": "text", "text": "running"} in tool

    result = parse_claude_stream_json_line(
        '{"type":"result","subtype":"success","session_id":"s-1",'
        '"num_turns":3,"total_cost_usd":0.01,"is_error":false}'
    )
    assert result[0]["kind"] == "result"
    assert result[0]["session_id"] == "s-1"
    assert result[0]["num_turns"] == 3

    # stream_event 增量与 user 回执要静音（完整 assistant 消息会重复内容）。
    assert parse_claude_stream_json_line(
        '{"type":"stream_event","event":{"delta":{"type":"text_delta","text":"h"}}}'
    ) == []
    assert parse_claude_stream_json_line('{"type":"user","message":{}}') == []
    assert parse_claude_stream_json_line("plain text, not json") == []


def test_parse_codex_jsonl_both_generations():
    # 旧 protocol 形态 {"id","msg":{...}}
    assert parse_codex_jsonl_line(
        '{"id":"1","msg":{"type":"agent_message","message":"done"}}'
    ) == [{"kind": "text", "text": "done"}]
    begin = parse_codex_jsonl_line(
        '{"id":"2","msg":{"type":"exec_command_begin","command":["git","status"]}}'
    )
    assert begin[0]["kind"] == "tool_use"
    assert begin[0]["text"] == "git status"
    done = parse_codex_jsonl_line(
        '{"id":"3","msg":{"type":"task_complete","last_agent_message":"all set"}}'
    )
    assert done[0]["kind"] == "result"

    # 新 experimental JSON 形态 {"type":"item.completed",...}
    assert parse_codex_jsonl_line('{"type":"thread.started","thread_id":"t-1"}') == [
        {"kind": "init", "session_id": "t-1"}
    ]
    item = parse_codex_jsonl_line(
        '{"type":"item.completed","item":{"type":"agent_message","text":"hi"}}'
    )
    assert item == [{"kind": "text", "text": "hi"}]
    turn = parse_codex_jsonl_line(
        '{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}'
    )
    assert turn[0]["kind"] == "result"
    assert parse_codex_jsonl_line('{"type":"turn.failed"}')[0]["is_error"] is True
    assert parse_codex_jsonl_line("garbage {not json") == []


def test_extract_claude_result_whole_json_and_stream_tail():
    whole = extract_claude_result(
        '{"type":"result","subtype":"success","session_id":"s-9",'
        '"num_turns":2,"total_cost_usd":0.02,"is_error":false}'
    )
    assert whole is not None and whole["session_id"] == "s-9"

    stream = "\n".join([
        '{"type":"system","subtype":"init","session_id":"s-9","model":"opus"}',
        '{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}]}}',
        '{"type":"result","subtype":"success","session_id":"s-9","num_turns":1,'
        '"total_cost_usd":0.005,"is_error":false}',
    ])
    tail = extract_claude_result(stream)
    assert tail is not None and tail["num_turns"] == 1

    assert extract_claude_result("plain text output") is None
    assert extract_claude_result("") is None


def test_extract_codex_result_from_jsonl_tail():
    output = "\n".join([
        '{"type":"thread.started","thread_id":"t-2"}',
        '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}',
        '{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":4}}',
    ])
    result = extract_codex_result(output)
    assert result is not None and result["output_tokens"] == 4
    assert extract_codex_result("no json here") is None


def test_parse_dsh_jsonl_lines_and_result():
    assert parse_dsh_jsonl_line(
        '{"type":"session","sessionId":"session-abc","cwd":"/repo"}'
    ) == [{"kind": "init", "session_id": "session-abc", "workdir": "/repo"}]

    # Intermediate status/step_end frames must NOT emit kind="result" timeline rows.
    assert parse_dsh_jsonl_line(
        '{"type":"status","phase":"step_end","turn":1,"step":2,'
        '"usage":{"input_tokens":120,"output_tokens":45,"cached_input_tokens":30}}'
    ) == []
    assert parse_dsh_jsonl_line('{"type":"status","phase":"turn_start","turn":1}') == []

    tool = parse_dsh_jsonl_line(
        '{"type":"tool_call","callId":"c1","tool":"shell","input":{"command":"pytest -q"}}'
    )
    assert tool == [{"kind": "tool_use", "tool_name": "shell", "text": "pytest -q"}]

    assert parse_dsh_jsonl_line(
        '{"type":"tool_result","callId":"c1","status":"completed","result":"ok"}'
    ) == []
    assert parse_dsh_jsonl_line(
        '{"type":"tool_result","callId":"c2","status":"error","error":"permission denied"}'
    ) == [{"kind": "text", "text": "permission denied", "is_error": True}]

    assert parse_dsh_jsonl_line('{"type":"text","text":"Working on tests"}') == [
        {"kind": "text", "text": "Working on tests"}
    ]

    final_completed = parse_dsh_jsonl_line(
        '{"type":"final","sessionId":"session-abc","model":"deepseek-v4","cwd":"/repo",'
        '"reason":{"kind":"completed"},"text":"All tests pass"}'
    )
    assert final_completed == [{
        "kind": "result",
        "session_id": "session-abc",
        "model": "deepseek-v4",
        "workdir": "/repo",
        "subtype": "completed",
        "is_error": False,
        "text": "All tests pass",
    }]

    # Both reason="success" and reason.kind="success" are non-error; explicit is_error=True wins.
    final_success = parse_dsh_jsonl_line(
        '{"type":"final","sessionId":"session-abc","reason":{"kind":"success"},"text":"OK"}'
    )
    assert final_success[0]["is_error"] is False
    assert final_success[0]["subtype"] == "success"

    final_explicit_err = parse_dsh_jsonl_line(
        '{"type":"final","sessionId":"session-abc","reason":{"kind":"completed"},'
        '"is_error":true,"text":"partial"}'
    )
    assert final_explicit_err[0]["is_error"] is True

    final_reason_err = parse_dsh_jsonl_line(
        '{"type":"final","sessionId":"session-abc","reason":{"kind":"error","message":"tool failed"}}'
    )
    assert final_reason_err[0]["is_error"] is True
    assert final_reason_err[0]["text"] == "tool failed"

    err = parse_dsh_jsonl_line('{"type":"error","message":"DEEPSEEK_API_KEY missing"}')
    assert err == [{"kind": "result", "is_error": True, "text": "DEEPSEEK_API_KEY missing"}]

    # Plain-text fallback
    assert normalize_output_line("dsh", "dsh: loading profile headless") == [
        {"kind": "raw", "text": "dsh: loading profile headless"}
    ]

    # Multi-step step_end usage accumulates rather than overwriting.
    stream = "\n".join([
        '{"type":"session","sessionId":"session-abc","cwd":"/repo"}',
        '{"type":"status","phase":"step_end","turn":1,"step":1,'
        '"usage":{"inputTokens":100,"outputTokens":40,"cacheReadInputTokens":10}}',
        '{"type":"status","phase":"step_end","turn":1,"step":2,'
        '"usage":{"inputTokens":150,"outputTokens":60,"cacheReadInputTokens":25}}',
        '{"type":"final","sessionId":"session-abc","reason":{"kind":"success"},"text":"Done"}',
    ])
    extracted = extract_dsh_result(stream)
    assert extracted == {
        "session_id": "session-abc",
        "workdir": "/repo",
        "num_turns": 2,
        "input_tokens": 250,
        "output_tokens": 100,
        "cache_read_input_tokens": 35,
        "subtype": "success",
        "is_error": False,
        "text": "Done",
    }

    # turn_end carries authoritative cumulative usage when present.
    stream_turn_end = "\n".join([
        '{"type":"status","phase":"step_end","turn":1,"step":1,"usage":{"input_tokens":100,"output_tokens":40}}',
        '{"type":"status","phase":"turn_end","turn":1,"usage":{"input_tokens":260,"output_tokens":95}}',
        '{"type":"final","sessionId":"session-abc","reason":{"kind":"completed"},"text":"Done"}',
    ])
    extracted_turn = extract_dsh_result(stream_turn_end)
    assert extracted_turn is not None
    assert extracted_turn["input_tokens"] == 260
    assert extracted_turn["output_tokens"] == 95

    err_extracted = extract_dsh_result('{"type":"error","message":"driver crashed"}')
    assert err_extracted == {"is_error": True, "text": "driver crashed"}
    assert extract_dsh_result("plain output") is None


def test_parse_gemini_stream_json_and_whole_json_result():
    assert parse_gemini_stream_json_line(
        '{"type":"init","session_id":"gem-1","model":"gemini-2.5-pro","cwd":"/backend"}'
    ) == [{"kind": "init", "session_id": "gem-1", "model": "gemini-2.5-pro", "workdir": "/backend"}]

    assert parse_gemini_stream_json_line(
        '{"type":"message","role":"user","content":"ignored prompt echo"}'
    ) == []
    assert parse_gemini_stream_json_line(
        '{"type":"message","role":"assistant","content":"Checking server.ts","delta":true}'
    ) == [{"kind": "text", "text": "Checking server.ts"}]

    assert parse_gemini_stream_json_line(
        '{"type":"tool_use","tool_name":"run_shell_command","tool_id":"t1","parameters":{"command":"npm test"}}'
    ) == [{"kind": "tool_use", "tool_name": "run_shell_command", "text": "npm test"}]

    assert parse_gemini_stream_json_line(
        '{"type":"tool_result","tool_id":"t1","status":"success","output":"14 passed"}'
    ) == []
    assert parse_gemini_stream_json_line(
        '{"type":"tool_result","tool_id":"t2","status":"error","error":{"message":"sandbox denied"}}'
    ) == [{"kind": "text", "text": "sandbox denied", "is_error": True}]

    assert parse_gemini_stream_json_line(
        '{"type":"error","message":"rate limited"}'
    ) == [{"kind": "text", "text": "rate limited", "is_error": True}]

    res = parse_gemini_stream_json_line(
        '{"type":"result","status":"success","stats":{"input_tokens":120,"output_tokens":45,"cached":20,"total_tokens":165}}'
    )
    assert res == [{
        "kind": "result",
        "subtype": "success",
        "is_error": False,
        "input_tokens": 120,
        "output_tokens": 45,
        "cached_input_tokens": 20,
        "total_tokens": 165,
    }]

    # Result error without `response` falls back to `error` message.
    res_err = parse_gemini_stream_json_line(
        '{"type":"result","status":"error","error":{"message":"quota exceeded"}}'
    )
    assert res_err == [{
        "kind": "result",
        "subtype": "error",
        "is_error": True,
        "text": "quota exceeded",
    }]

    # Single-line stream-json result with `type` must NOT be swallowed by `-o json` branch.
    assert extract_gemini_result('{"type":"result","status":"error","error":"quota exceeded"}') == {
        "subtype": "error",
        "is_error": True,
        "text": "quota exceeded",
    }

    assert normalize_output_line("gemini", "Loaded cached credentials") == [
        {"kind": "raw", "text": "Loaded cached credentials"}
    ]

    # Whole -o json single object (including stats.models nested shape)
    whole_json = """{
      "session_id": "gem-json-1",
      "response": "Server handles requests in 3 phases.",
      "stats": {
        "models": {
          "gemini-2.5-pro": {
            "tokens": {"prompt": 354, "candidates": 128, "cached": 100, "total": 482}
          }
        }
      }
    }"""
    extracted_whole = extract_gemini_result(whole_json)
    assert extracted_whole == {
        "session_id": "gem-json-1",
        "model": "gemini-2.5-pro",
        "text": "Server handles requests in 3 phases.",
        "input_tokens": 354,
        "output_tokens": 128,
        "cached_input_tokens": 100,
        "total_tokens": 482,
    }

    # Stream -o stream-json extraction
    stream_out = "\n".join([
        '{"type":"init","session_id":"gem-s-2","model":"gemini-2.5-flash"}',
        '{"type":"message","role":"assistant","content":"All clear"}',
        '{"type":"result","status":"success","stats":{"prompt_tokens":50,"response_tokens":10,"total_tokens":60}}',
    ])
    assert extract_gemini_result(stream_out) == {
        "session_id": "gem-s-2",
        "model": "gemini-2.5-flash",
        "subtype": "success",
        "is_error": False,
        "input_tokens": 50,
        "output_tokens": 10,
        "total_tokens": 60,
    }
    assert extract_gemini_result("plain output") is None


def test_windows_cmd_exe_suffixes_and_mixed_case_match_unsuffixed_counterparts():
    """[CN-fork] P-213 (A10): Windows .cmd/.exe suffixes and mixed case classify identically to bare names."""
    pairs = [
        ("claude -p 'fix bug' --output-format json", [
            "claude.exe -p 'fix bug' --output-format json",
            "CLAUDE.EXE -p 'fix bug' --output-format json",
            "Claude.Cmd -p 'fix bug' --output-format json",
            "C:/Users/dev/AppData/Roaming/npm/claude.cmd -p 'fix bug' --output-format json",
            r"'C:\Program Files\Claude\CLAUDE.EXE' -p 'fix bug' --output-format json",
        ]),
        ("codex exec --json 'run tests'", [
            "codex.cmd exec --json 'run tests'",
            "CODEX.CMD exec --json 'run tests'",
            "Codex.Exe exec --json 'run tests'",
            "C:/Users/dev/AppData/Roaming/npm/codex.cmd exec --json 'run tests'",
            "bash.exe -lc \"codex.cmd exec --json 'run tests'\"",
        ]),
        ("dsh headless --json 'inspect repo'", [
            "dsh.exe headless --json 'inspect repo'",
            "DSH.EXE headless --json 'inspect repo'",
            "Dsh.Cmd headless --json 'inspect repo'",
            "C:/tools/dsh.exe headless --json 'inspect repo'",
        ]),
        ("gemini -p 'review diff' -o stream-json", [
            "gemini.cmd -p 'review diff' -o stream-json",
            "GEMINI.CMD -p 'review diff' -o stream-json",
            "Gemini.Exe -p 'review diff' -o stream-json",
            "C:/Users/dev/AppData/Roaming/npm/gemini.cmd -p 'review diff' -o stream-json",
        ]),
    ]
    for baseline_cmd, variants in pairs:
        baseline = classify_cli_delegation(baseline_cmd, {"workdir": "/proj"})
        assert baseline is not None, baseline_cmd
        for variant in variants:
            actual = classify_cli_delegation(variant, {"workdir": "/proj"})
            assert actual == baseline, f"{variant!r} != {baseline_cmd!r} ({actual!r} vs {baseline!r})"


def test_windows_cmd_exe_still_excludes_utility_subcommands_and_remote_leaders():
    """[CN-fork] P-213 (A10): maintenance subcommands, excluded leaders, and unrelated suffixes stay excluded."""
    excluded = [
        "codex.cmd login",
        "CODEX.EXE auth",
        "codex.cmd --version",
        "CLAUDE.EXE doctor",
        "claude.cmd mcp list",
        "claude.exe --help",
        "dsh.exe plugin list",
        "DSH.CMD auth login",
        "dsh.exe --version",
        "gemini.cmd mcp list",
        "GEMINI.EXE --help",
        "gemini.cmd --list-sessions",
        "ssh.exe host \"codex.cmd exec 'test'\"",
        "SSH.EXE host \"CLAUDE.EXE -p 'test'\"",
        "tmux.exe send-keys -t work \"claude.exe -p 'test'\" Enter",
        "codex.cmd.bak exec 'test'",
        "codex.exe.cmd exec 'test'",
        "my-codex.cmd exec 'test'",
        "claude.sh -p 'test'",
    ]
    for cmd in excluded:
        assert classify_cli_delegation(cmd) is None, f"expected None for {cmd!r}"


def test_unquoted_windows_drive_and_unc_paths_classify_and_preserve_posix_escaping():
    """[CN-fork] P-213 R2 (P1-4): unquoted Windows X:\\ and \\\\server\\share paths survive POSIX tokenization."""
    cases = [
        (r'C:\Users\foo\codex.cmd exec test', "codex", "exec", "test", None),
        (r'C:\[tools]\codex.cmd exec test', "codex", "exec", "test", None),
        (r'C:\~tools\codex.cmd exec test', "codex", "exec", "test", None),
        (r'\\server\share\[tools]\dsh.exe headless --json test', "dsh", "headless", "test", None),
        (r'C:\Users\foo\AppData\Roaming\npm\claude.exe -p "fix \"quotes\""', "claude-code", "print", 'fix "quotes"', None),
        (r'C:\Tools\dsh.exe headless --json "inspect repo"', "dsh", "headless", "inspect repo", None),
        (r"C:\Users\foo\gemini.cmd -p 'review diff' -o stream-json", "gemini", "print", "review diff", None),
        (r'\\server\share\bin\codex.cmd exec --json test', "codex", "exec", "test", None),
        (r'\\server\share\bin\CLAUDE.EXE -p test', "claude-code", "print", "test", None),
        (r'cd C:\Users\foo\repo && C:\Users\foo\codex.cmd exec test', "codex", "exec", "test", r"C:\Users\foo\repo"),
        (r'echo foo\ bar && claude -p "hello \"world\""', "claude-code", "print", 'hello "world"', None),
    ]
    for cmd, agent, mode, prompt, workdir in cases:
        spec = classify_cli_delegation(cmd)
        assert spec is not None, f"expected delegation for {cmd!r}"
        assert spec.agent == agent, cmd
        assert spec.mode == mode, cmd
        assert spec.prompt_excerpt == prompt, cmd
        assert spec.workdir == workdir, cmd

    excluded_win_paths = [
        r"C:\Users\foo\codex.cmd login",
        r"C:\Users\foo\CLAUDE.EXE doctor",
        r"C:\Tools\dsh.exe plugin list",
        r"C:\Users\foo\gemini.cmd mcp list",
        r"C:\Windows\System32\OpenSSH\ssh.exe host C:\Users\foo\codex.cmd exec test",
        # [CN-fork] P-213 R3 (P2-2): POSIX backslash-escaped metacharacters must stay escaped and never split segments.
        r"echo .\*\; codex exec test",
        r"echo .\foo\; codex exec test",
        r"echo ..\*\; claude -p test",
        r"echo \\*\; dsh headless --json test",
        r"echo C:\foo\; gemini -p test",
        r"echo .\foo\| codex exec test",
    ]
    for cmd in excluded_win_paths:
        assert classify_cli_delegation(cmd) is None, f"expected None for {cmd!r}"
