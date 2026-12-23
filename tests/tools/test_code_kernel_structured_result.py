"""code_kernel: the PTC v2 result envelope aliases and the stub-source pass-through."""

from __future__ import annotations

import time
from types import SimpleNamespace

from tools.code_kernel import _BoundedBuffer, _cell_result


def _kernel(tmpdir: str, tool_calls: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        tmpdir=tmpdir, raw=_BoundedBuffer(), stderr=_BoundedBuffer(),
        execution_count=1, tool_call_counter=[tool_calls], tool_call_log=[], cell_log_start=0,
    )


def test_code_kernel_cell_result_exposes_structured_aliases(tmp_path):
    payload = {"status": "ok", "stdout": "hello\n", "stderr": "warn\n", "execution_count": 2}
    result = _cell_result(
        _kernel(str(tmp_path), tool_calls=2), ("k",), "success", payload,
        timeout=30, sandbox_tools=frozenset(), reused=False, state_reset=False,
        exec_start=time.monotonic(),
    )
    # Existing keys stay for compatibility ...
    assert result["output"].startswith("hello")
    assert result["tool_calls_made"] == 2
    # ... and the structured aliases mirror them.
    assert result["stdout"].startswith("hello")
    assert result["tool_calls"] == 2
    assert "warn" in result["stderr"]
    assert isinstance(result["duration_ms"], int) and result["duration_ms"] >= 0


def test_code_kernel_cell_result_omits_empty_stderr(tmp_path):
    payload = {"status": "ok", "stdout": "out\n", "stderr": "", "execution_count": 2}
    result = _cell_result(
        _kernel(str(tmp_path)), ("k",), "success", payload,
        timeout=30, sandbox_tools=frozenset(), reused=False, state_reset=False,
        exec_start=time.monotonic(),
    )
    assert "stderr" not in result
    assert result["stdout"].startswith("out")
