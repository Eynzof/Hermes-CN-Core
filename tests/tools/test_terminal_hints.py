"""Tests for tools/terminal_hints.py — output-pattern failure hints."""

import json
import shlex
import subprocess
from unittest.mock import patch as mock_patch

import pytest

from terminal_backends.environment_session_env import _wrap_command_script
from tools.terminal_hints import (
    _maven_classworlds_hint,
    annotate_failure,
    annotate_masked_success,
    precheck_command,
)


class TestAnnotateFailureBasics:
    def test_success_never_annotated(self):
        assert annotate_failure("python x.py", 0, "python: command not found") is None

    def test_empty_output_falls_to_exit_code_tier(self):
        assert "126" in annotate_failure("./run.sh", 126, "")
        assert "timeout" in annotate_failure("sleep 999", 124, "")

    def test_unknown_failure_returns_none(self):
        assert annotate_failure("./x", 1, "some unrecognized error") is None

    def test_only_first_matching_hint(self):
        out = 'CONFLICT (content): Merge conflict in a.py\npython: command not found'
        hint = annotate_failure("git merge x && python t.py", 1, out)
        assert "conflict" in hint.lower()
        assert "python3" not in hint


class TestGhUnknownJsonField:
    def test_field_name_extracted(self):
        out = 'Unknown JSON field: "authorAssociation"\nAvailable fields:\n  additions\n  author'
        hint = annotate_failure("gh pr view 1 --json authorAssociation", 1, out)
        assert "authorAssociation" in hint


class TestCommandNotFound:
    def test_bare_python_gets_python3_hint(self):
        out = "/usr/bin/bash: line 1: python: command not found"
        hint = annotate_failure("python x.py", 127, out)
        assert "python3" in hint

    def test_bare_pip_gets_pip3_hint(self):
        out = "bash: pip: command not found"
        hint = annotate_failure("pip install x", 127, out)
        assert "pip3" in hint or "-m pip" in hint

    def test_generic_command(self):
        out = "bash: line 3: shellcheck: command not found"
        hint = annotate_failure("shellcheck s.sh", 127, out)
        assert "shellcheck" in hint


class TestModuleNotFound:
    def test_module_named(self):
        out = ("Traceback (most recent call last):\n  File \"x.py\", line 1\n"
               "ModuleNotFoundError: No module named 'requests'")
        hint = annotate_failure("python3 x.py", 1, out)
        assert "requests" in hint

    def test_dotted_module(self):
        out = "ImportError: No module named 'hermes_cli.main'"
        hint = annotate_failure("python3 -m hermes_cli.main", 1, out)
        assert "hermes_cli" in hint


class TestGitShapes:

    def test_branch_already_exists(self):
        out = "fatal: a branch named 'fix/x' already exists"
        hint = annotate_failure("git checkout -b fix/x", 128, out)
        assert "fix/x" in hint

    def test_rate_limit(self):
        out = "GraphQL: API rate limit already exceeded for user ID 1."
        hint = annotate_failure("gh pr list", 1, out)
        assert "rate limit" in hint.lower()


class TestPermissionDenied:
    def test_permission_denied(self):
        hint = annotate_failure("touch /etc/x", 1, "touch: cannot touch '/etc/x': Permission denied")
        assert "Permission denied" in hint


class TestBoundedScan:
    def test_pattern_beyond_scan_window_ignored(self):
        out = "x" * 5000 + "\npython: command not found"
        assert annotate_failure("noop", 1, out) is None

    def test_hint_functions_cannot_crash_annotate(self):
        # A hint raising must not propagate.
        with mock_patch("tools.terminal_hints._OUTPUT_HINTS", [lambda c, o: 1 / 0]):
            assert annotate_failure("x", 1, "boom") is None


class TestWrapperCdFailure:
    """A 126 from the session wrapper's own ``cd`` is a missing working directory, not chmod."""

    @pytest.mark.platforms("posix")
    def test_missing_working_directory_is_named_not_chmod(self, tmp_path):
        gone = tmp_path / "gone dir"  # never created: a deleted session cwd looks the same
        # The real per-command wrapper every backend runs, pointed at the missing directory.
        script = _wrap_command_script(
            "pwd", quoted_cwd=shlex.quote(str(gone)), quoted_snap=shlex.quote(str(tmp_path / "no-snap")),
            snap_tmp_template=shlex.quote(str(tmp_path / "snap.XXXXXX")), passthrough_names=(),
            snapshot_ready=False, cwd_marker="__HERMES_CWD_test__")
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 126
        hint = annotate_failure("pwd", 126, proc.stdout + proc.stderr) or ""
        assert str(gone) in hint and "workdir" in hint and "chmod" not in hint
        # bash localizes "line N: " and Git Bash prefixes a drive-letter path.
        de = annotate_failure("pwd", 126, "bash: Zeile 4: cd: /srv/app: No such file or directory") or ""
        assert "/srv/app" in de and "chmod" not in de

    @pytest.mark.parametrize("out", [
        "",
        "bash: line 1: cd: OLDPWD not set",
        "bash: cd: build: No such file or directory\nbash: ./run.sh: Permission denied",
    ])
    def test_other_126s_keep_the_not_executable_hints(self, out):
        hint = annotate_failure("./run.sh", 126, out) or ""
        assert "chmod" in hint or "Permission denied" in hint



class TestMaskedSuccess:
    """annotate_masked_success: exit-0 pipelines that hide real failures."""

    def _fail_out(self):
        return (
            "error[E0308]: mismatched types\n"
            "error: could not compile `llama_manager` due to 11 previous errors\n"
        )

    def test_cargo_pipe_tail_flagged(self):
        hint = annotate_masked_success(
            "cargo build --release 2>&1 | tail -20", self._fail_out()
        )
        assert hint is not None


    def test_or_echo_fallback_flagged(self):
        hint = annotate_masked_success(
            'cargo build || echo "BUILD FAILED"',
            "error: could not compile `x`\nBUILD FAILED\n",
        )
        assert hint and "||" in hint

    def test_or_true_flagged(self):
        hint = annotate_masked_success(
            "pytest tests/ || true",
            "FAILED tests/test_x.py::test_y - AssertionError\n= 3 failed in 1.2s\n",
        )
        assert hint is not None

    def test_bare_command_not_flagged(self):
        # No pipe, no ||: exit 0 with error-looking output is not our call.
        assert annotate_masked_success("cargo build", self._fail_out()) is None

    def test_clean_output_pipe_not_flagged(self):
        assert (
            annotate_masked_success(
                "cargo build 2>&1 | tail -20",
                "   Compiling llama_manager v0.1.0\n    Finished release\n",
            )
            is None
        )

    def test_grep_pipeline_excluded(self):
        # Search output legitimately CONTAINS failure text; grep|head exit 0
        # is a real success (matches found).
        assert (
            annotate_masked_success(
                "grep -rn 'error\\[E' build.log | head -20",
                "build.log:12:error[E0308]: mismatched types\n",
            )
            is None
        )

    def test_rg_pipeline_excluded(self):
        assert (
            annotate_masked_success(
                "rg 'could not compile' logs/ | tail -5",
                "logs/b.txt:error: could not compile `x`\n",
            )
            is None
        )

    def test_pipe_into_grep_not_flagged(self):
        # grep as CONSUMER filters and its exit status is meaningful
        # (0 = matched) — not a passthrough truncation consumer.
        assert (
            annotate_masked_success(
                "cargo build 2>&1 | grep -c error",
                "error[E0308]: mismatched types\n",
            )
            is None
        )

    def test_or_operator_alone_not_confused_with_pipe(self):
        # `a || b` must not match the single-pipe regex.
        assert (
            annotate_masked_success(
                "test -f x || stat y",
                "error[E0308]\n",  # would need a masking shape too
            )
            is None
        )

    def test_generic_error_word_not_enough(self):
        # Weak signal ("error" substring) must not fire the note.
        assert (
            annotate_masked_success(
                "make install 2>&1 | tail -30",
                "checking error handling support... yes\nInstall complete.\n",
            )
            is None
        )

    def test_pytest_summary_via_tee(self):
        hint = annotate_masked_success(
            "pytest tests/ | tee /tmp/out.log",
            "FAILED tests/a.py::test_b\n=========== 2 failed, 10 passed ===========\n",
        )
        assert hint is not None

    def test_empty_inputs(self):
        assert annotate_masked_success("", "") is None
        assert annotate_masked_success("cargo build | tail", "") is None
        assert annotate_masked_success("", "error[E0308]") is None

    def test_echo_printf_heads_excluded(self):
        assert (
            annotate_masked_success(
                "printf 'a.rs:1:error[E0308]: x\\n' | cat | tail -3",
                "a.rs:1:error[E0308]: x\n",
            )
            is None
        )
        assert (
            annotate_masked_success(
                'echo "error: could not compile x" | tee log.txt',
                "error: could not compile x\n",
            )
            is None
        )


class TestExtendedBuildAndRuntimeHints:
    """P-157: build/test failure hints (Maven, pytest, jest, Node, exit 137)."""

    @pytest.mark.parametrize("failure_line", [
        "Error: Could not find or load main class org.codehaus.plexus.classworlds.launcher.Launcher",
        "错误: 找不到或无法加载主类 org.codehaus.plexus.classworlds.launcher.Launcher",
        "java.lang.ClassNotFoundException: org.codehaus.plexus.classworlds.launcher.Launcher",
        "\ufffd\ufffd: org.codehaus.plexus.classworlds.launcher.Launcher",
    ])
    def test_maven_classworlds_hint_handles_windows_and_posix_explicitly(self, failure_line):
        win_hint = _maven_classworlds_hint("mvn test", failure_line, is_windows=True)
        posix_hint = _maven_classworlds_hint("mvn test", failure_line, is_windows=False)
        assert win_hint and "mvn.cmd" in win_hint and "java -cp" in win_hint
        assert posix_hint and "which mvn" in posix_hint and "mvn.cmd" not in posix_hint

    def test_maven_multimodule_and_llr_hints(self):
        mm = annotate_failure(
            "java -cp x Launcher", 1,
            "Error: -Dmaven.multiModuleProjectDirectory system property is not set.",
        )
        assert mm and "mvn.cmd" in mm
        llr = annotate_failure(
            "mvn -llr test", 1,
            "Option '-llr' is not supported starting with Maven 3.9.1",
        )
        assert llr and "-Dmaven.repo.local" in llr

    def test_pytest_not_importable_hint_is_accurate_and_does_not_steal_other_modules(self):
        hint = annotate_failure("python -m pytest", 1, "No module named 'pytest'")
        assert hint and "venv" in hint and "PYTHONPATH=src" in hint
        assert "Only `pip install pytest` if it is genuinely absent" in hint

        other = annotate_failure(
            "python -m pytest", 1,
            "ModuleNotFoundError: No module named 'pytest_cov'",
        )
        assert other and "pytest_cov" in other and "PYTHONPATH=src" not in other

    def test_jest_node_and_exit_137_hints(self):
        jest_hint = annotate_failure("npx jest a.test.js", 1, "No tests found, exiting with code 1")
        assert jest_hint and "--testRegex" in jest_hint

        node_hint = annotate_failure(
            "node index.js", 1, "Error: Cannot find module './missing-helper'",
        )
        assert node_hint and "./missing-helper" in node_hint

        oom_hint = annotate_failure("python train.py", 137, "")
        assert oom_hint and "137" in oom_hint and "SIGKILL" in oom_hint


class TestPrecheckCommand:
    """P-157: deterministic command precheck refuses broken syntax without rewriting."""

    @pytest.mark.parametrize("command", [
        "PYTHONPATH=src;lib/extra python -m pytest",
        "cd app && CLASSPATH=a.jar;lib/b.jar java Main",
        "NODE_PATH=a;b/c node app.js",
    ])
    def test_rejects_unquoted_semicolon_path_list(self, command):
        problem = precheck_command(command)
        assert problem is not None
        assert "Quote" in problem or "export" in problem

    @pytest.mark.parametrize("command", [
        "",
        "   ",
        "PYTHONPATH='src;lib/extra' python -m pytest",
        'PYTHONPATH="src;lib/extra" python -m pytest',
        "PYTHONPATH=src python -m pytest",
        "PYTHONPATH=src;./run.sh",
        "PYTHONPATH=src;/usr/bin/python3 test.py",
        "PYTHONPATH=src;python3 -m pytest",
        "FOO=a;b/c echo ok",
    ])
    def test_allows_valid_assignments_and_commands(self, command):
        assert precheck_command(command) is None

    @pytest.mark.parametrize(("command", "expected_snippet"), [
        ("mvn -llr test", "-Dmaven.repo.local"),
        ("cd repo && mvn.cmd --legacy-local-repository package", "-Dmaven.repo.local"),
        ("mvn test -Dmaven.repo.local /work/m2", "-Dmaven.repo.local=/work/m2"),
        ("mvnw test -Dtest FooTest", "-Dtest=FooTest"),
    ])
    def test_rejects_removed_maven_flags_and_split_define(self, command, expected_snippet):
        problem = precheck_command(command)
        assert problem is not None and expected_snippet in problem

    @pytest.mark.parametrize("command", [
        "mvn test -DskipTests",
        "mvn -DskipTests test",
        "mvn -DskipTests surefire:test",
        "mvn test -Dmaven.repo.local=/work/m2 -o",
        "mvn test -DskipTests && echo done",
        "mvn package -DskipTests | tail -20",
        "mvn test -DskipTests > build.log 2>&1",
        "mvn test -DskipTests 2>&1",
        "mvn test && gcc -DDEBUG main.c",
        "echo mvn -llr",
        "git branch -D old-branch",
    ])
    def test_allows_valid_maven_compound_commands_and_redirections(self, command):
        assert precheck_command(command) is None

    def test_terminal_tool_pre_exec_block_wires_precheck(self, tmp_path):
        from tools.terminal_tool import _Rejected, _pre_exec_block
        from tools.terminal_tool_guards import command_precheck_block

        raw = command_precheck_block("mvn -llr test")
        assert raw is not None
        parsed = json.loads(raw)
        assert parsed["status"] == "error"
        assert parsed["exit_code"] == -1
        assert "-Dmaven.repo.local" in parsed["error"]

        with pytest.raises(_Rejected) as exc_info:
            _pre_exec_block(
                "mvn -llr test",
                env=object(),
                env_type="docker",
                cwd=str(tmp_path),
                workdir=None,
                session_key="sess-precheck",
            )
        rejected = json.loads(exc_info.value.result_json)
        assert rejected["status"] == "error"
        assert "-Dmaven.repo.local" in rejected["error"]

        # Valid command passes through _pre_exec_block untouched.
        _pre_exec_block(
            "mvn test -DskipTests && echo ok",
            env=object(),
            env_type="docker",
            cwd=str(tmp_path),
            workdir=None,
            session_key="sess-precheck",
        )
