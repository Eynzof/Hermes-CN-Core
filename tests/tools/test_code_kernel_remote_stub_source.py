"""code_kernel_remote: the dynamic hermes_tools.py stub source is threaded into kernel spawn."""

from __future__ import annotations

from tools import code_kernel_remote as ckr


def test_code_kernel_remote_threads_stub_source_into_kernel_acquire(monkeypatch):
    seen = {}

    def fake_acquire(env, env_type, owner, task_env_id, sandbox_tools, *, reset, idle_exit, stub_source=None):
        seen["stub_source"] = stub_source
        return None, False, False, False  # no kernel → fail open to per-call

    monkeypatch.setattr(ckr, "_acquire_remote_kernel", fake_acquire)
    out = ckr.execute_in_remote_kernel(
        "print(1)", env=object(), env_type="ssh", task_env_id="t1", sandbox_tools=frozenset(),
        timeout=5, max_tool_calls=1, reset=False, stub_source="def read_file(path: str): ...\n",
    )
    assert out is None
    assert seen["stub_source"] == "def read_file(path: str): ...\n"
