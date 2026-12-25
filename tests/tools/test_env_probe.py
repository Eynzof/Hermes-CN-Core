"""Tests for tools/env_probe.py — local Python toolchain probe."""

import sys

import pytest

from tools import env_probe


@pytest.fixture(autouse=True)
def reset_probe_cache():
    """Each test starts with a clean cache."""
    env_probe._reset_cache_for_tests()
    yield
    env_probe._reset_cache_for_tests()


class TestSilentWhenHealthy:
    """The probe must emit nothing when the environment is clean — otherwise
    every prompt for every user pays an unnecessary token tax."""

    def test_clean_env_returns_empty(self, monkeypatch):
        """python3 + pip module + no PEP 668 → silent."""
        monkeypatch.setattr(env_probe, "_python_version_of",
                            lambda b: "3.13.3" if b == "python3" else None)
        monkeypatch.setattr(env_probe, "_has_pip_module", lambda b: True)
        monkeypatch.setattr(env_probe, "_detect_pep668", lambda b: False)
        monkeypatch.setattr(env_probe, "_pip_python_version", lambda: "3.13")
        monkeypatch.setattr(env_probe.shutil, "which", lambda name: None)
        assert env_probe.get_environment_probe_line() == ""

    def test_pep668_with_uv_returns_empty(self, monkeypatch):
        """PEP 668 alone shouldn't trigger output if uv is installed —
        agent has a viable install path."""
        monkeypatch.setattr(env_probe, "_python_version_of",
                            lambda b: "3.12.4" if b == "python3" else None)
        monkeypatch.setattr(env_probe, "_has_pip_module", lambda b: True)
        monkeypatch.setattr(env_probe, "_detect_pep668", lambda b: True)
        monkeypatch.setattr(env_probe, "_pip_python_version", lambda: "3.12")
        monkeypatch.setattr(env_probe.shutil, "which",
                            lambda name: "/usr/local/bin/uv" if name == "uv" else None)
        assert env_probe.get_environment_probe_line() == ""


class TestEmitsOnRealProblems:
    """The probe must produce a usable line for the real failure modes
    that drove this feature."""

    def test_allen_scenario_python_version_mismatch(self, monkeypatch):
        """python3 is 3.11 (no pip module), pip on PATH is 3.12, PEP 668 on,
        no uv — the exact scenario from the Sarasota real-estate task."""
        monkeypatch.setattr(env_probe, "_python_version_of",
                            lambda b: {"python3": "3.11.15", "python": None}.get(b))
        monkeypatch.setattr(env_probe, "_has_pip_module", lambda b: False)
        monkeypatch.setattr(env_probe, "_detect_pep668", lambda b: True)
        monkeypatch.setattr(env_probe, "_pip_python_version", lambda: "3.12")
        monkeypatch.setattr(env_probe.shutil, "which",
                            lambda name: None if name == "uv" else "/usr/bin/" + name)

        line = env_probe.get_environment_probe_line()
        assert line  # not silent
        # Single line — must not blow up the system prompt.
        assert "\n" not in line
        # Names the real toolchain state
        assert "3.11.15" in line
        assert "no pip module" in line
        assert "mismatch" in line
        assert "PEP 668" in line
        # Points at the right escape hatch
        assert "venv" in line or "uv" in line




class TestSkipsRemoteBackends:
    """Remote backends have their own probe; this one must stay out."""

    def test_docker_returns_empty(self, monkeypatch):
        monkeypatch.setenv("TERMINAL_ENV", "docker")
        # Even with a broken local env, docker must emit nothing.
        monkeypatch.setattr(env_probe, "_python_version_of", lambda b: None)
        monkeypatch.setattr(env_probe, "_has_pip_module", lambda b: False)
        assert env_probe.get_environment_probe_line() == ""


    def test_ssh_returns_empty(self, monkeypatch):
        monkeypatch.setenv("TERMINAL_ENV", "ssh")
        assert env_probe.get_environment_probe_line() == ""




class TestRobustness:
    """The probe must NEVER crash the prompt build."""

    def test_subprocess_failure_returns_empty(self, monkeypatch):
        """If every subprocess fails, just stay silent."""
        def boom(*a, **kw):
            raise OSError("simulated")
        monkeypatch.setattr(env_probe.subprocess, "run", boom)
        monkeypatch.setattr(env_probe.subprocess, "Popen", boom)
        # Should not raise, should just return ""
        result = env_probe.get_environment_probe_line()
        # Whatever the result is, it must be a string
        assert isinstance(result, str)


class TestStuckProbeNeverBlocksCallers:
    """Regression for #67964: on Windows an orphaned pip descendant kept
    the probe's capture pipes open, wedging the warm thread inside
    subprocess._communicate while it held the module lock — every new
    session's prompt build then blocked forever.  Callers must fail open
    within a bounded time no matter what the probe subprocesses do."""

    def test_hung_probe_fails_open_for_concurrent_callers(self, monkeypatch):
        """Concurrent get_environment_probe_line() callers return "" within
        a bounded wall-clock time while the probe worker stays stuck."""
        import threading as _threading
        import time

        release = _threading.Event()

        def stuck_probe():
            # Simulate the wedged pipe read: blocks until released.
            release.wait(timeout=30)
            return "Python toolchain: late-result."

        monkeypatch.setattr(env_probe, "_build_probe_line", stuck_probe)
        # Keep the test fast — the bound just has to exist, not be 10s.
        monkeypatch.setattr(env_probe, "_PROBE_WAIT_TIMEOUT", 0.5)

        env_probe.warm_environment_probe_async()

        results: list[str] = []
        errors: list[BaseException] = []

        def caller():
            try:
                results.append(env_probe.get_environment_probe_line())
            except BaseException as exc:
                errors.append(exc)

        threads = [_threading.Thread(target=caller, daemon=True) for _ in range(4)]
        start = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        elapsed = time.monotonic() - start

        try:
            assert not errors
            assert all(not t.is_alive() for t in threads), "caller blocked on stuck probe"
            # All callers failed open with the empty line.
            assert results == ["", "", "", ""]
            # Bounded: nowhere near the 30s the probe is stuck for.
            assert elapsed < 8
        finally:
            release.set()

    def test_late_probe_result_published_after_recovery(self, monkeypatch):
        """If the stuck worker eventually finishes, later callers get the
        line — recovery without restart, matching the incident (killing
        the orphan un-wedged everything)."""
        import threading as _threading

        release = _threading.Event()

        def slow_probe():
            release.wait(timeout=30)
            return "Python toolchain: recovered."

        monkeypatch.setattr(env_probe, "_build_probe_line", slow_probe)
        monkeypatch.setattr(env_probe, "_PROBE_WAIT_TIMEOUT", 0.2)

        # First caller times out and fails open.
        assert env_probe.get_environment_probe_line() == ""

        # Worker un-wedges (the operator killed the orphan).
        release.set()
        assert env_probe._PROBE_DONE.wait(timeout=10)

        # Later callers see the published line.
        assert env_probe.get_environment_probe_line() == "Python toolchain: recovered."

    def test_repeat_callers_do_not_pay_full_wait_after_first_timeout(self, monkeypatch):
        """After one caller burns the full wait, subsequent callers only
        peek — a permanently stuck probe costs the timeout once, not
        per-session."""
        import threading as _threading
        import time

        release = _threading.Event()

        def stuck_probe():
            release.wait(timeout=30)
            return ""

        monkeypatch.setattr(env_probe, "_build_probe_line", stuck_probe)
        monkeypatch.setattr(env_probe, "_PROBE_WAIT_TIMEOUT", 0.5)

        try:
            assert env_probe.get_environment_probe_line() == ""  # pays 0.5s

            # Crank the timeout way up: if the peek short-circuit is broken,
            # the next call blocks ~30s; if it works, it returns in ~0.05s.
            monkeypatch.setattr(env_probe, "_PROBE_WAIT_TIMEOUT", 30.0)
            start = time.monotonic()
            assert env_probe.get_environment_probe_line() == ""
            assert time.monotonic() - start < 5  # peek, not a full wait
        finally:
            release.set()


class TestRunTimeoutIsBounded:
    """_run() itself must return within a bounded time even when the child
    spawns a descendant that inherits the capture pipes and outlives it —
    the exact Windows pip.exe launcher shape from #67964, reproduced
    cross-platform with a shell child."""

    def test_run_returns_promptly_despite_pipe_holding_descendant(self):
        import time

        # Child exits quickly; grandchild inherits stdout/stderr and sleeps
        # far beyond the timeout, keeping the pipe write-ends open.
        script = (
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])\n"
            "time.sleep(20)\n"
        )
        start = time.monotonic()
        rc, _out, err = env_probe._run([sys.executable, "-c", script], timeout=1.0)
        elapsed = time.monotonic() - start

        assert rc == -1
        assert err == "timeout"
        # stdlib subprocess.run on Windows would hang here for the full 20s
        # (unbounded post-kill communicate).  Our bound: timeout + reap slack.
        assert elapsed < 6


class TestRunBoundedByTimeout:
    """``_run`` must return as soon as the *direct* child exits, even when a
    descendant inherited the captured stdout/stderr handles and outlives it.

    This is the deadlock from #67964: on native Windows a ``pip.exe`` launcher
    can leave a grandchild holding the captured pipe open, and ``capture_output``
    reader threads then block far past the timeout while ``_CACHE_LOCK`` is held,
    wedging every new session. Capturing through temp files removes the reader
    threads, so a lingering grandchild can't block the parent's ``wait()``.

    Cross-platform repro: the direct child prints ``ok`` and exits immediately
    after spawning a long-sleeping grandchild that inherits its stdout. With the
    old pipe-based capture, ``_run`` blocks until the grandchild exits (or hits
    the 3s timeout and returns ``-1``); with temp-file capture it returns the
    child's real output within a few milliseconds.
    """

    def test_returns_before_inheriting_grandchild_exits(self):
        import time

        grandchild_sleep = 20  # far longer than _run's timeout
        # Direct child: emit "ok", spawn a detached grandchild that inherits
        # this process's stdout (no stdout= redirect), then exit right away.
        child_code = (
            "import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', "
            f"'import time; time.sleep({grandchild_sleep})']); "
            "sys.stdout.write('ok'); sys.stdout.flush()"
        )

        start = time.monotonic()
        rc, out, err = env_probe._run([sys.executable, "-c", child_code], timeout=3.0)
        elapsed = time.monotonic() - start

        # Must not wait on the grandchild, and must not have hit the timeout.
        assert elapsed < 3.0, f"_run blocked on grandchild for {elapsed:.1f}s"
        assert rc == 0, f"expected clean exit, got rc={rc} err={err!r}"
        assert out == "ok"


class TestClientEnvPathIsolation:
    """One gateway process serves sessions with different client_env PATHs/venvs: the
    probe must key its cache on the effective PATH, not a single process-wide line."""

    @staticmethod
    def _fake_env(monkeypatch):
        """Patch the probe's subprocess layer to answer by the effective env's PATH."""
        calls = []

        def fake_which(binary, path=None):
            probe_path = path if path is not None else env_probe._ambient_path()
            if binary == "uv":
                return None
            return f"{probe_path}/{binary}"

        def fake_run(cmd, timeout=3.0, *, env=None):
            probe_path = (env or {}).get("PATH", "")
            calls.append((tuple(cmd), probe_path))
            binary = cmd[0]
            if "--version" in cmd and binary == "pip":
                ver = "3.15" if "host" in probe_path else "3.9"
                return 0, f"pip 24.0 from /x (python {ver})", ""
            if "-m" in cmd and "pip" in cmd:
                if "host" in probe_path:
                    return 1, "", "No module named pip"
                return 0, "pip 24.0", ""
            # python -c <code>: version query vs PEP668 probe
            code = cmd[-1]
            if "sys.version_info" in code:
                return 0, ("3.15.2" if "host" in probe_path else "3.9.25"), ""
            return 0, ("yes" if "venv" in probe_path else "no"), ""

        monkeypatch.setattr(env_probe.shutil, "which", fake_which)
        monkeypatch.setattr(env_probe, "_run", fake_run)
        return calls

    def test_client_env_scope_switches_probed_path_and_caches_per_path(self, monkeypatch, tmp_path):
        from agent.session_client_env import client_env_scope

        monkeypatch.setenv("PATH", "/host/bin")
        calls = self._fake_env(monkeypatch)

        # Warm the ambient (host) PATH first → 3.15.2.
        host_line = env_probe.get_environment_probe_line()
        assert "3.15.2" in host_line
        host_calls = len(calls)
        assert host_calls > 0 and all("host" in p for _, p in calls)

        # Session bound to a task venv PATH → probes 3.9.25, NOT the cached 3.15.2.
        with client_env_scope({"PATH": "/venv/bin", "VIRTUAL_ENV": "/venv"}):
            venv_line = env_probe.get_environment_probe_line()
        assert "3.9.25" in venv_line
        assert "3.15.2" not in venv_line
        assert any(p == "/venv/bin" for _, p in calls)

        # Back in ambient scope: served from its own cached slot, no new subprocesses.
        before = len(calls)
        assert env_probe.get_environment_probe_line() == host_line
        assert len(calls) == before

    def test_cache_is_bounded_per_path(self, monkeypatch):
        from agent.session_client_env import client_env_scope

        self._fake_env(monkeypatch)
        for i in range(env_probe._MAX_PATH_CACHE + 6):
            with client_env_scope({"PATH": f"/many/bin{i}"}):
                env_probe.get_environment_probe_line()
        assert len(env_probe._probe_cache) <= env_probe._MAX_PATH_CACHE

    def test_concurrent_different_client_env_scopes_stay_isolated(self, monkeypatch):
        import threading as _threading
        from agent.session_client_env import client_env_scope

        monkeypatch.setenv("PATH", "/host/bin")
        self._fake_env(monkeypatch)
        barrier = _threading.Barrier(2)
        results: dict[str, str] = {}
        errors: list[BaseException] = []

        def run_scope(label: str, path: str, venv: str):
            try:
                barrier.wait(timeout=5)
                with client_env_scope({"PATH": path, "VIRTUAL_ENV": venv}):
                    results[label] = env_probe.get_environment_probe_line()
            except BaseException as exc:
                errors.append(exc)

        t1 = _threading.Thread(target=run_scope, args=("host", "/host/bin", ""))
        t2 = _threading.Thread(target=run_scope, args=("venv", "/venv/bin", "/venv"))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        assert not errors
        assert "3.15.2" in results["host"]
        assert "3.9.25" in results["venv"]
        assert "3.15.2" not in results["venv"]

    def test_reset_while_worker_running_unblocks_waiter_promptly(self, monkeypatch):
        import threading as _threading
        import time

        started = _threading.Event()
        release = _threading.Event()

        def slow_probe():
            started.set()
            release.wait(timeout=10)
            return "Python toolchain: stale."

        monkeypatch.setattr(env_probe, "_build_probe_line", slow_probe)
        monkeypatch.setattr(env_probe, "_PROBE_WAIT_TIMEOUT", 10.0)
        out: list[str] = []

        t = _threading.Thread(target=lambda: out.append(env_probe.get_environment_probe_line()))
        start = time.monotonic()
        t.start()
        assert started.wait(timeout=5)
        env_probe._reset_cache_for_tests()
        release.set()
        t.join(timeout=5)
        elapsed = time.monotonic() - start

        assert not t.is_alive(), "waiter hung after _reset_cache_for_tests"
        assert elapsed < 5.0
        assert out == [""]
