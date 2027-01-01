"""LocalEnvironment cwd extraction never mixes concurrent commands' markers."""

import os

from tools.environments.base import BaseEnvironment
from tools.environments.local import LocalEnvironment


def test_extract_cwd_from_output_uses_per_result_marker_under_reentrant_interleave(tmp_path, monkeypatch):
    env = object.__new__(LocalEnvironment)
    env.cwd = str(tmp_path)
    env._shell_type = "bash"
    env._shell_path = "/bin/bash"
    env._pipe_marker = ""
    marker = "__HERMES_CWD_TEST__"
    env._cwd_marker = marker

    dir_a = tmp_path / "work_a"
    dir_b = tmp_path / "work_b"
    dir_a.mkdir()
    dir_b.mkdir()

    result_a = {"output": f"line from A\n{marker}{dir_a}{marker}\n"}
    result_b = {"output": f"line from B\n{marker}{dir_b}{marker}\n"}

    # Interleave B's entire extraction immediately after A's super() parse (before
    # A normalizes/assigns result["cwd"]) — host-independent deterministic race injection.
    orig_base_extract = BaseEnvironment._extract_cwd_from_output
    state = {"reentered": False}

    def wrapped_base(self, result):
        orig_base_extract(self, result)
        if result is result_a and not state["reentered"]:
            state["reentered"] = True
            self._extract_cwd_from_output(result_b)

    monkeypatch.setattr(BaseEnvironment, "_extract_cwd_from_output", wrapped_base)
    env._extract_cwd_from_output(result_a)

    assert state["reentered"] is True
    assert os.path.normcase(os.path.realpath(result_a.get("cwd", ""))) == os.path.normcase(os.path.realpath(str(dir_a)))
    assert os.path.normcase(os.path.realpath(result_b.get("cwd", ""))) == os.path.normcase(os.path.realpath(str(dir_b)))


def test_extract_cwd_from_output_multithreaded_valid_and_stale_markers(tmp_path):
    import threading

    env = object.__new__(LocalEnvironment)
    env.cwd = str(tmp_path)
    env._shell_type = "bash"
    env._shell_path = "/bin/bash"
    env._pipe_marker = ""
    marker = "__HERMES_CWD_MT__"
    env._cwd_marker = marker

    valid_dir = tmp_path / "valid_work"
    valid_dir.mkdir()
    missing_dir = tmp_path / "does_not_exist"
    barrier = threading.Barrier(2, timeout=10)
    errors: list[BaseException] = []
    results = [
        {"output": f"ok\n{marker}{valid_dir}{marker}\n"},
        {"output": f"stale\n{marker}{missing_dir}{marker}\n"},
    ]

    def worker(res):
        try:
            barrier.wait()
            for _ in range(25):
                sample = dict(res)
                env._extract_cwd_from_output(sample)
                if res is results[0]:
                    assert os.path.normcase(os.path.realpath(sample.get("cwd", ""))) == os.path.normcase(os.path.realpath(str(valid_dir)))
                else:
                    assert "cwd" not in sample and "cwd_observed" not in sample
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(r,)) for r in results]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not errors
    assert os.path.isdir(env.cwd)
