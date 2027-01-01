"""Admission classifier for safe concurrent read-only terminal commands."""

import pytest

from agent.terminal_parallel_classifier import is_parallel_safe_terminal_command, terminal_parallel_read_only_enabled


@pytest.mark.parametrize("command", [
    "git status",
    "git status --short",
    "git diff --stat",
    "git log -3 --oneline",
    "git show HEAD",
    "git branch",
    "git branch --show-current",
    "git ls-files",
    "git rev-parse --show-toplevel",
    "ls -la",
    "stat pyproject.toml",
    "wc -l foo.py",
    "pwd",
    "which python",
    "where python",
    "python --version",
    "python3 -V",
    "node --version",
    "java -version",
    "pytest tests/test_a.py -q",
    "pytest -q",
    "python -m pytest tests/test_a.py -q",
    "python -m unittest tests.test_a",
    "node --test test/a.test.js",
    "PYTHONUTF8=1 pytest tests/test_a.py -q",
    "LC_ALL=C git status",
    "GIT_OPTIONAL_LOCKS=0 git diff --stat",
    "CI=1 NO_COLOR=1 python -m pytest tests/test_a.py -q",
])
def test_read_only_commands_admitted(command):
    assert is_parallel_safe_terminal_command({"command": command}) is True


@pytest.mark.parametrize("command", [
    "",
    "   ",
    "git status && pytest",
    "git status || echo failed",
    "git status; ls",
    "ls | grep foo",
    "ls | tee out.txt",
    "git diff > out.patch",
    "git diff >> out.patch",
    "pytest > log.txt",
    "pytest < input.txt",
    "`pwd`",
    "echo $(whoami)",
    "git status\nls",
    "cd sub",
    "pushd sub",
    "rm -rf x",
    "mv a b",
    "cp a b",
    "mkdir x",
    "touch x",
    "sed -i s/a/b/ f.py",
    "git checkout main",
    "git reset --hard",
    "git clean -fd",
    "git commit -m x",
    "git push",
    "git pull",
    "git merge topic",
    "git rebase main",
    "git stash",
    "git add .",
    "git branch newbranch",
    "git branch -d old",
    "git branch -D old",
    "git branch -m new",
    "git branch --set-upstream-to=origin/main",
    "git diff --output=patch.txt",
    "git diff --ext-diff",
    "git -C ../other status",
    "pip install requests",
    "npm install",
    "mvn test",
    "mvn.cmd test",
    "gradle test",
    "cargo test",
    "make test",
    "pytest --basetemp=./custom_tmp tests/test_a.py",
    "node --test --test-reporter-destination=out.tap test/a.js",
    "python -m pip install requests",
    "python -c 'print(1)'",
    "python --version extra_arg",
    "'unbalanced quote",
    "x" * 2001,
    "env",
    "printenv",
    "LD_PRELOAD=/tmp/evil.so ls",
    "DYLD_INSERT_LIBRARIES=/tmp/evil.dylib ls",
    "GIT_PAGER=sh git diff",
    "GIT_EXTERNAL_DIFF=/tmp/evil git diff",
    "PYTHONPATH=/tmp/evil python -m pytest",
    "PYTEST_ADDOPTS=--basetemp=/tmp/x pytest",
    "BASH_ENV=/tmp/evil.sh ls",
    "NODE_OPTIONS=--require=/tmp/evil.js node --test",
    "PATH=/tmp/evil:/usr/bin ls",
])
def test_non_read_only_or_ambiguous_commands_rejected(command):
    assert is_parallel_safe_terminal_command({"command": command}) is False


@pytest.mark.parametrize("extra", [
    {"background": True},
    {"interactive": True},
    {"pty": True},
    {"promote_on_timeout": True},
    {"process_id": "proc-1"},
    {"notify": True},
    {"wait_for_pattern": "ready"},
    {"mode": "interactive"},
    {"mode": "background"},
])
def test_terminal_mode_flags_rejected(extra):
    args = {"command": "git status", **extra}
    assert is_parallel_safe_terminal_command(args) is False


def test_non_string_command_rejected():
    assert is_parallel_safe_terminal_command({"command": None}) is False
    assert is_parallel_safe_terminal_command({}) is False


def test_config_kill_switch_reads_terminal_parallel_read_only(tmp_path, monkeypatch):
    home1 = tmp_path / "h_off"
    home1.mkdir()
    (home1 / "config.yaml").write_text("terminal:\n  parallel_read_only: false\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home1))
    assert terminal_parallel_read_only_enabled() is False

    home2 = tmp_path / "h_on"
    home2.mkdir()
    (home2 / "config.yaml").write_text("terminal:\n  parallel_read_only: true\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home2))
    assert terminal_parallel_read_only_enabled() is True
