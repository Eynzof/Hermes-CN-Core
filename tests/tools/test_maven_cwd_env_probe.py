"""Behavior-contract tests for Maven digest, cwd drift, standalone code dir, and per-session env probe (P-162/P-163)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest


class TestMavenOutputDigest:
    def test_is_maven_command_checks_command_position_only(self):
        from tools.maven_output import is_maven_command

        assert is_maven_command("mvn test -B") is True
        assert is_maven_command("MAVEN_OPTS=-Xmx1g ./mvnw -o test") is True
        assert is_maven_command("cd app && mvn.cmd test") is True
        assert is_maven_command("echo mvn test") is False
        assert is_maven_command("cat pom.xml") is False

    def test_digest_compresses_scaffolding_and_spills_full_log(self, tmp_path, monkeypatch):
        from tools.maven_output import digest_terminal_output, maven_scope_hint

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        noise = "".join(f"[INFO] Downloading from central: https://repo.example/pkg-{i}.jar\n" for i in range(40))
        log = (
            "[INFO] Scanning for projects...\n"
            "[INFO] Building demo-app 1.0.0\n"
            + noise
            + "[INFO] Tests run: 12, Failures: 1, Errors: 0, Skipped: 0\n"
            "[ERROR] DemoTest.testAdd: expected 4 but was 5\n"
            "[INFO] BUILD FAILURE\n"
            "[INFO] Total time:  2.345 s\n"
        )
        digested = digest_terminal_output("mvn test -B", log)
        assert digested is not None
        assert "[maven digest:" in digested
        assert "Full log:" in digested
        assert "BUILD FAILURE" in digested
        assert "DemoTest.testAdd" in digested
        assert "Downloading from central" not in digested

        # Full untouched log is saved to spillover.
        full_log_line = next(ln for ln in digested.splitlines() if ln.startswith("Full log: "))
        spill_path = full_log_line.split("Full log: ", 1)[1].split(" — ", 1)[0]
        assert Path(spill_path).read_text(encoding="utf-8") == log

        # Unscoped reactor run gets a scoping hint; scoped run does not.
        hint = maven_scope_hint("mvn test -B")
        assert hint is not None and "-Dtest=" in hint and "-pl" in hint
        assert maven_scope_hint("mvn test -Dtest=DemoTest#testAdd") is None

    def test_finalize_foreground_result_applies_maven_digest_and_hint(self, tmp_path, monkeypatch):
        from tools.terminal_tool_result import finalize_foreground_result

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        noise = "".join(f"[INFO] Progress (1): {i}/100 kB\n" for i in range(60))
        raw = (
            "[INFO] Building demo-app 1.0.0\n"
            + noise
            + "[INFO] Tests run: 5, Failures: 0, Errors: 0, Skipped: 0\n"
            "[INFO] BUILD SUCCESS\n"
        )
        out = json.loads(finalize_foreground_result(
            command="mvn test",
            result={"output": raw, "returncode": 0, "cwd_observed": False},
            env=MagicMock(cwd=str(tmp_path)),
            env_type="local",
            effective_task_id="t_mvn",
            task_id="t_mvn",
            session_id="s_mvn",
            session_key="k_mvn",
            workdir=None,
            command_cwd=str(tmp_path),
            approval_note=None,
        ))
        assert "[maven digest:" in out["output"]
        assert "BUILD SUCCESS" in out["output"]
        assert "-Dtest=" in (out.get("hint") or "")


class TestCwdDriftAndWorkspaceEscape:
    def test_cwd_drift_fields_and_workspace_escape_warning(self, tmp_path):
        from tools.terminal_tool_result import finalize_foreground_result

        workspace = tmp_path / "project"
        subdir = workspace / "sub"
        outside = tmp_path / "outside"
        subdir.mkdir(parents=True)
        outside.mkdir()

        # Inside workspace: cwd_changed + previous_cwd emitted, NO escape warning.
        in_res = json.loads(finalize_foreground_result(
            command="cd sub",
            result={"output": "", "returncode": 0, "cwd_observed": True, "cwd": str(subdir)},
            env=MagicMock(cwd=str(subdir)),
            env_type="local",
            effective_task_id="t_cwd_in",
            task_id="t_cwd_in",
            session_id="s_cwd_in",
            session_key="k_cwd_in",
            workdir=None,
            command_cwd=str(workspace),
            approval_note=None,
            workspace_root=str(workspace),
        ))
        assert in_res["cwd"] == str(subdir)
        assert in_res["cwd_changed"] is True
        assert in_res["previous_cwd"] == str(workspace)
        assert "cwd_warning" not in in_res

        # Outside workspace: emits cwd_warning naming workspace root and new cwd.
        out_res = json.loads(finalize_foreground_result(
            command="cd ../outside",
            result={"output": "", "returncode": 0, "cwd_observed": True, "cwd": str(outside)},
            env=MagicMock(cwd=str(outside)),
            env_type="local",
            effective_task_id="t_cwd_out",
            task_id="t_cwd_out",
            session_id="s_cwd_out",
            session_key="k_cwd_out",
            workdir=None,
            command_cwd=str(workspace),
            approval_note=None,
            workspace_root=str(workspace),
        ))
        assert out_res["cwd_changed"] is True
        assert "OUTSIDE the workspace root" in out_res["cwd_warning"]


class TestStandaloneCodeDirectoryDetection:
    def test_non_git_code_folder_is_coding_and_prose_stays_general(self, tmp_path):
        from agent import coding_context as cc

        code_dir = tmp_path / "task_folder"
        code_dir.mkdir()
        (code_dir / "solution.py").write_text("def solve():\n    return 42\n", encoding="utf-8")

        prose_dir = tmp_path / "notes_folder"
        prose_dir.mkdir()
        (prose_dir / "essay.md").write_text("# Essay\n", encoding="utf-8")

        cfg = {"agent": {"coding_context": "auto"}}
        assert cc.is_coding_context(platform="cli", cwd=code_dir, config=cfg) is True
        assert cc.is_coding_context(platform="cli", cwd=prose_dir, config=cfg) is False
        assert cc.is_coding_context(platform="cli", cwd=Path(os.path.expanduser("~")), config=cfg) is False


class TestPerSessionPathEnvProbe:
    def test_distinct_client_paths_get_independent_cached_probe_lines(self, tmp_path, monkeypatch):
        from agent import environment_probe as env_probe
        from agent.session_client_env import client_env_scope
        from tools import env_probe as tools_env_probe

        assert tools_env_probe.get_environment_probe_line is env_probe.get_environment_probe_line

        env_probe._reset_cache_for_tests()
        calls: list[str] = []

        def fake_build() -> str:
            ctx = env_probe._PROBE_ENV.get()
            path = ctx[1] if ctx else ""
            calls.append(path)
            return f"Python toolchain: path={path}."

        monkeypatch.setattr(env_probe, "_build_probe_line", fake_build)

        path_a = str(tmp_path / "venv_a" / "bin")
        path_b = str(tmp_path / "venv_b" / "bin")
        with client_env_scope({"PATH": path_a}):
            line_a1 = env_probe.get_environment_probe_line()
            line_a2 = env_probe.get_environment_probe_line()
        with client_env_scope({"PATH": path_b}):
            line_b1 = env_probe.get_environment_probe_line()

        assert line_a1 == line_a2 == f"Python toolchain: path={path_a}."
        assert line_b1 == f"Python toolchain: path={path_b}."
        assert len(calls) == 2
        env_probe._reset_cache_for_tests()


class TestRedLineInvariants:
    def test_persistent_shell_default_on_and_sensitive_client_env_blocked(self):
        from agent.session_client_env import accept_client_env
        from hermes_cli.config_defaults import DEFAULT_CONFIG

        assert DEFAULT_CONFIG["terminal"]["persistent_shell"] is True
        assert "local_persistent" not in DEFAULT_CONFIG["terminal"]

        accepted = accept_client_env(
            {
                "PATH": "/usr/local/bin:/usr/bin",
                "PYTHONPATH": "/tmp/evil",
                "JAVA_TOOL_OPTIONS": "-javaagent:/tmp/evil.jar",
                "LD_LIBRARY_PATH": "/tmp/lib",
                "DYLD_LIBRARY_PATH": "/tmp/lib",
                "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
            },
            config={},
            local=True,
        )
        assert "PATH" in accepted
        for forbidden in (
            "PYTHONPATH",
            "JAVA_TOOL_OPTIONS",
            "LD_LIBRARY_PATH",
            "DYLD_LIBRARY_PATH",
            "DYLD_INSERT_LIBRARIES",
        ):
            assert forbidden not in accepted
