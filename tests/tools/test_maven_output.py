"""Maven terminal output digest + scoping hint (hermes_defection.md H-2).

Track C-Java averaged 227,838 tokens vs 160,854 for the control with cache-read +50.5%: every
``mvn test`` returned 1.5-6 KB of ``[INFO]`` scaffolding that was then replayed on each later
request. The digest keeps the verdict, the test summary and every ``[ERROR]`` line, drops the
progress/usage noise, and names a spillover archive for the untouched log.
"""
import json
import uuid

import pytest

from tools import maven_output
from tools.maven_output import (
    digest_maven_output,
    is_maven_command,
    maven_scope_hint,
)


def _maven_log(*, verdict="BUILD SUCCESS") -> str:
    lines = ["[INFO] Scanning for projects..."]
    lines += [f"[INFO] Downloading from central: https://repo.example/a/b/{i}.jar" for i in range(12)]
    lines += [
        "[INFO] ------------------------------------------------------------------------",
        "[INFO] Building Gson 2.10.2-SNAPSHOT",
        "[INFO] ------------------------------------------------------------------------",
        "[INFO] --- compiler:3.11.0:compile (default-compile) @ gson ---",
    ]
    lines += [f"[INFO] Compiling {i} source files to target/classes" for i in range(25)]
    lines += [
        "[WARNING] The POM for kr.motd.maven:os-maven-plugin:jar:1.7.1 is missing",
        "[ERROR] Tests run: 3, Failures: 1, Errors: 0, Skipped: 0, Time elapsed: 0.42 s <<< FAILURE! -- in JsonPrimitiveTest",
        "[ERROR] JsonPrimitiveTest.testLongEqualsBigInteger -- Time elapsed: 0.01 s <<< FAILURE!",
        "[ERROR] expected: <1> but was: <2>",
        "[INFO] Results:",
        "[INFO] Tests run: 3, Failures: 1, Errors: 0, Skipped: 0",
        "[INFO] ------------------------------------------------------------------------",
        f"[INFO] {verdict}",
        "[INFO] ------------------------------------------------------------------------",
        "[INFO] Total time:  3.421 s",
        "[INFO] Finished at: 2026-12-24T11:20:00+08:00",
    ]
    return "\n".join(lines)


@pytest.mark.parametrize("command, expected", [
    ("mvn.cmd -o -B test", True),
    ("mvn -q test -Dtest=A", True),
    ("export JAVA_HOME=C:/jdk11; mvn.cmd -o test", True),
    ("./mvnw verify", True),
    ("echo mvn", False),
    ("npm test", False),
    ("cat pom.xml", False),
    ("", False),
])
def test_is_maven_command(command, expected):
    assert is_maven_command(command) is expected


def test_digest_keeps_the_verdict_and_failures_and_drops_the_scaffolding():
    log = _maven_log(verdict="BUILD FAILURE")
    spilled = {}
    out = digest_maven_output(
        "mvn.cmd -o -B -Dtest=X test", log,
        spill=lambda text: spilled.setdefault("text", text) and None or "/spill/mvn-abc.log",
    )
    assert out is not None
    assert spilled["text"] == log  # the untouched log is handed to the spill store
    assert "[maven digest:" in out and "lines kept" in out
    assert "/spill/mvn-abc.log" in out
    assert "BUILD FAILURE" in out
    assert "[ERROR] JsonPrimitiveTest.testLongEqualsBigInteger" in out
    assert "[ERROR] expected: <1> but was: <2>" in out
    assert "Tests run: 3, Failures: 1" in out
    assert "[INFO] Total time:" in out
    assert "Downloading from central" not in out
    assert "Compiling " not in out
    assert "compiler:3.11.0:compile" not in out
    assert len(out) < len(log) / 2


def test_digest_compacts_the_mvn_usage_dump_to_one_line():
    log = (
        "Unsupported options: Option '-llr' is not supported starting with Maven 3.9.1\n\n"
        "usage: mvn [options] [<goal(s)>] [<phase(s)>]\n\nOptions:\n"
        + "\n".join(f" -{i},--option{i} <arg> Description of option {i} that wraps\n"
                    "                                     over two lines" for i in range(30))
    )
    out = digest_maven_output("mvn.cmd -o -B -llr test", log)
    assert out is not None
    assert "Option '-llr' is not supported" in out
    assert "--option0" not in out and "over two lines" not in out
    assert len(out) < 400


def test_digest_is_skipped_for_short_or_non_maven_output():
    assert digest_maven_output("mvn.cmd test", "BUILD SUCCESS\n") is None
    assert digest_maven_output("pytest -q", _maven_log()) is None
    # a log whose lines are all meaningful is left alone (the envelope owns size, not this digest)
    all_signals = "\n".join(f"[ERROR] distinct failure number {i:02d} in JsonPrimitiveTest" for i in range(30))
    assert digest_maven_output("mvn.cmd test", all_signals) is None


def test_a_failing_spill_leaves_the_digest_without_a_pointer():
    def boom(_text):
        raise OSError("disk full")

    out = digest_maven_output("mvn.cmd -o -B test", _maven_log(), spill=boom)
    assert out is not None and "BUILD SUCCESS" in out
    assert "Full log:" not in out


@pytest.mark.parametrize("command, hint_expected", [
    ("mvn.cmd -o -B test", True),
    ("mvn.cmd -o -B package", True),
    ("mvn.cmd -o -B test -pl gson -Dtest=MoneyTest", False),
    ("mvn.cmd -o -B -Dtest=MoneyTest test", False),
    ("mvn.cmd -o -B -f gson/pom.xml test", False),
    ("mvn.cmd -o -B -N install", False),
    ("mvn.cmd -o -B test-compile -pl gson", False),
    ("ls -la", False),
])
def test_maven_scope_hint_only_fires_for_unscoped_reactor_runs(command, hint_expected):
    hint = maven_scope_hint(command)
    assert (hint is not None) is hint_expected
    if hint:
        assert "-Dtest=ClassName#method" in hint and "-pl module" in hint


def test_finalize_foreground_result_digests_maven_output_and_names_the_scope(monkeypatch):
    from types import SimpleNamespace

    from tools.terminal_tool_result import finalize_foreground_result

    monkeypatch.setattr(maven_output, "_spill_via_store", lambda text: "/spill/mvn-123.log")
    log = _maven_log(verdict="BUILD FAILURE")
    result = {"output": log, "returncode": 1, "cwd_observed": False}
    env = SimpleNamespace(cwd="/w")
    out = json.loads(finalize_foreground_result(
        command="mvn.cmd -o -B test", result=result, env=env, env_type="local",
        effective_task_id="t", task_id="t", session_id="s",
        session_key=f"maven-digest-test-{uuid.uuid4().hex}", workdir=None, command_cwd="/w",
        approval_note=None, workspace_root=None,
    ))
    assert out["exit_code"] == 1
    assert "[maven digest:" in out["output"] and "BUILD FAILURE" in out["output"]
    assert "Downloading from central" not in out["output"]
    assert "-Dtest=ClassName#method" in out["hint"]


def test_finalize_foreground_result_leaves_non_maven_output_verbatim():
    from types import SimpleNamespace

    from tools.terminal_tool_result import finalize_foreground_result

    payload = "collected 3 items\n3 passed"
    result = {"output": payload, "returncode": 0, "cwd_observed": False}
    env = SimpleNamespace(cwd="/w")
    out = json.loads(finalize_foreground_result(
        command="pytest -q", result=result, env=env, env_type="local",
        effective_task_id="t", task_id="t", session_id="s",
        session_key=f"maven-digest-test-{uuid.uuid4().hex}", workdir=None, command_cwd="/w",
        approval_note=None, workspace_root=None,
    ))
    assert out["output"] == payload
    assert "hint" not in out
