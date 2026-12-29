"""Terminal command precheck: refuse deterministically-broken commands before they run (H-6).

Measured failures (hermes_defection.md H-6: 42 failures, 10.6% of calls) included a Windows path
list pasted into a POSIX shell (`PYTHONPATH=src;.bench-tmp python ...` → `.bench-tmp: command not
found`), Maven's removed `-llr` flag, a `-Dkey value` pair Maven rejects, and a missing workdir.
"""
import os
import sys
import uuid

import pytest

from tools.terminal_precheck import precheck_command


def test_glued_windows_path_list_is_refused_with_the_quoted_fix():
    problem = precheck_command(
        "PYTHONPATH=src;.bench-tmp /c/be/venv_pytest/Scripts/python.exe -m pytest -q .bench-tmp/test_x.py")
    assert problem is not None
    assert "PYTHONPATH" in problem and ".bench-tmp" in problem
    assert f"src{os.pathsep}.bench-tmp" in problem
    assert "quoted" in problem or "Quote" in problem


@pytest.mark.parametrize("command", [
    "PYTHONPATH='src;.bench-tmp' python -m pytest",          # quoted: the shell keeps it whole
    "export PYTHONPATH=src;.bench-tmp python -m pytest",     # export form is a plain command word
    "PYTHONPATH=src:.bench-tmp python -m pytest",            # POSIX list separator
    "PYTHONPATH=src; python -m pytest",                      # spaced `;`: plain statement separator
    "MAVEN_OPTS=-Xmx1g;mvn test",                            # not a path list
    "ls;echo done",
    "git status",
    # a real command path after `;` is valid shell, not a glued Windows list
    "PYTHONPATH=src;./run_tests.sh",
    "export PATH=$PATH;/usr/bin/env python -m pytest",
])
def test_well_formed_commands_pass(command):
    assert precheck_command(command) is None


def test_maven_removed_llr_flag_is_refused_before_the_build_starts():
    problem = precheck_command("mvn.cmd -o -B -llr -Dmaven.repo.local=C:/be/m2 test -pl gson")
    assert problem is not None
    assert "-llr" in problem and "3.9.1" in problem and "-Dmaven.repo.local" in problem
    assert precheck_command("mvn.cmd --legacy-local-repository test") is not None


def test_maven_define_needs_one_token_and_names_the_corrected_flag():
    problem = precheck_command("mvn.cmd -o -B test -Dtest JsonPrimitiveTest")
    assert problem is not None and "-Dtest=JsonPrimitiveTest" in problem
    # one-token defines and value-less `-D` pass
    assert precheck_command("mvn.cmd -o -B test -Dtest=JsonPrimitiveTest") is None
    assert precheck_command("mvn.cmd -o -B -DskipTests test") is None
    assert precheck_command("mvn.cmd -o -B test -D skipTests=true") is None


def test_maven_rules_ignore_non_maven_commands():
    assert precheck_command("echo -llr") is None
    assert precheck_command("grep -rn 'Dtest Json' pom.xml") is None


def test_missing_local_workdir_is_refused_with_the_nearest_parent(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    missing = workspace / "does_not_exist"
    problem = precheck_command("ls", workdir=str(missing), cwd=str(workspace), env_type="local")
    assert problem is not None and "does not exist" in problem
    assert str(workspace) in problem  # names the nearest existing parent
    assert precheck_command("ls", workdir=str(workspace), cwd=str(workspace), env_type="local") is None
    # relative workdir resolves against cwd
    assert precheck_command("ls", workdir="sub/missing", cwd=str(workspace), env_type="local") is not None
    # a remote backend resolves its own paths — never stat the host
    assert precheck_command("ls", workdir="/remote/missing", env_type="docker") is None
    # `$VAR` / `%VAR%` / `~` / MSYS-style refs are left to the shell
    assert precheck_command("ls", workdir="$HOME/nope", cwd=str(workspace)) is None
    assert precheck_command("ls", workdir="%TEMP%/nope", cwd=str(workspace)) is None
    if sys.platform == "win32":  # a Git Bash / MSYS path only exists on a Windows host
        assert precheck_command("ls", workdir="/c/be/missing", cwd=str(workspace)) is None
    # a relative workdir with no session cwd is the shell's business, not ours
    assert precheck_command("ls", workdir="definitely/missing/relative") is None
    # an existing non-directory is named as such, not as "does not exist"
    file_path = workspace / "a_file.txt"
    file_path.write_text("x", encoding="utf-8")
    not_dir = precheck_command("ls", workdir=str(file_path), cwd=str(workspace), env_type="local")
    assert not_dir is not None and "not a directory" in not_dir


def test_pre_exec_block_rejects_with_the_precheck_message(monkeypatch):
    from tools import terminal_tool
    from tools.terminal_tool import _Rejected

    monkeypatch.setattr(terminal_tool, "gateway_lifecycle_block", lambda **_k: None)
    result = {}
    monkeypatch.setattr(terminal_tool, "self_repo_block", lambda **_k: None)
    monkeypatch.setattr(terminal_tool, "locked_skill_block", lambda **_k: None)
    with pytest.raises(_Rejected) as excinfo:
        terminal_tool._pre_exec_block(
            "PYTHONPATH=src;.bench-tmp python -m pytest", env=None, env_type="local",
            cwd="/w", workdir=None, session_key=f"precheck-{uuid.uuid4().hex}",
        )
    import json

    payload = json.loads(str(excinfo.value))
    assert payload["status"] == "error" and payload["exit_code"] == -1
    assert "PYTHONPATH" in payload["error"] and "command separator" in payload["error"]
    result["seen"] = True
    assert result["seen"]
