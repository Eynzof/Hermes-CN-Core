"""Contract tests for scripts/memory_probe.py.

The bundled python-memory-optimizer skill cannot run here (its scripts import ``resource``), so
the project owns a portable probe. Its contract is a verdict, not a printout: a driver that
retains memory per round must be reported as growth (exit 1) and one that stays flat as stable
(exit 0), with the slope measured over the post-warmup rounds; ``hunt`` must point at the frame
that retained the memory. A target that cannot be loaded is a harness error (exit 2), never a
silent "stable".

Each test drives the real CLI against a driver file written into tmp_path, so nothing here needs
the product or a provisioned HERMES_HOME.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "memory_probe.py"

_DRIVER_BODY = '''
KEPT = []


def stable(round_index):
    _scratch = [bytearray(1024) for _ in range(8)]
    return {"round": round_index}


def leaky(round_index):
    KEPT.append(bytearray(256 * 1024))
    return {"kept": len(KEPT)}


def boom(round_index):
    raise RuntimeError("driver exploded")


class Driver:
    def step(self, round_index):
        return {"step": round_index}
'''


@pytest.fixture
def driver(tmp_path: Path) -> Path:
    path = tmp_path / "drivers.py"
    path.write_text(_DRIVER_BODY, encoding="utf-8")
    return path


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def _report(proc: subprocess.CompletedProcess) -> dict:
    return json.loads(proc.stdout)


def test_stable_driver_is_stable(driver: Path) -> None:
    proc = _run("bench", f"{driver}:stable", "--iterations", "6", "--warmup", "2")

    assert proc.returncode == 0, proc.stderr
    report = _report(proc)
    assert report["verdict"] == "stable"
    assert abs(report["slope_kib_per_iter"]) < 64
    assert report["iterations"] == 6
    assert report["target"].endswith("drivers.py:stable")


def test_leaking_driver_is_growth_with_a_measured_slope(driver: Path) -> None:
    proc = _run("bench", f"{driver}:leaky", "--iterations", "8", "--warmup", "2")

    assert proc.returncode == 1, proc.stderr
    report = _report(proc)
    assert report["verdict"] == "growth"
    # 256 KiB retained per round; the slope must recover that, not just "something moved".
    assert 200 < report["slope_kib_per_iter"] < 320
    # The driver's own metrics reach the report (warmup rounds count: the driver really ran 10).
    assert report["kept"] == 8 + 2


def test_hunt_localises_the_retaining_frame(driver: Path) -> None:
    proc = _run("hunt", f"{driver}:leaky", "--iterations", "3", "--warmup", "1", "--top", "3")

    assert proc.returncode == 0, proc.stderr
    report = _report(proc)
    assert report["verdict"] == "localised"
    sites = [site for round_ in report["rounds"] for site in round_["top_sites"]]
    assert any("drivers.py" in site["where"] and "KEPT.append" in site["where"] for site in sites), sites


def test_class_method_target_resolves(driver: Path) -> None:
    proc = _run("bench", f"{driver}:Driver.step", "--iterations", "3", "--warmup", "1")

    assert proc.returncode == 0, proc.stderr
    assert _report(proc)["verdict"] == "stable"


def test_missing_target_is_a_harness_error(driver: Path) -> None:
    proc = _run("bench", f"{driver}:nope", "--iterations", "2")

    assert proc.returncode == 2
    assert "harness error" in proc.stderr


def test_target_without_colon_is_a_harness_error() -> None:
    proc = _run("bench", "not_a_target", "--iterations", "2")

    assert proc.returncode == 2
    assert "module:function" in proc.stderr


def test_driver_exception_is_a_harness_error(driver: Path) -> None:
    proc = _run("bench", f"{driver}:boom", "--iterations", "2")

    assert proc.returncode == 2
    assert "driver exploded" in proc.stderr


def test_json_flag_writes_the_same_report(driver: Path, tmp_path: Path) -> None:
    out = tmp_path / "probe.json"
    proc = _run("bench", f"{driver}:stable", "--iterations", "3", "--warmup", "1", "--json", str(out))

    assert proc.returncode == 0, proc.stderr
    assert json.loads(out.read_text(encoding="utf-8")) == _report(proc)


def test_zero_iterations_is_rejected(driver: Path) -> None:
    proc = _run("bench", f"{driver}:stable", "--iterations", "0")

    assert proc.returncode == 2