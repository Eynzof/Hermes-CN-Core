#!/usr/bin/env python3
"""Cold-start import benchmark: wall time, module count, RSS delta and import-time subtrees.

Hermes' user-visible start is dominated by import cost before any command runs, and the only way
to keep a PEP 810 (``lazy import``) change honest is to measure the same entry points the same way
before and after. This script is that ruler.

For every entry point it spawns ``python -c "import <module>"`` in a fresh interpreter with a
clean environment (``HERMES_HOME`` pointed at a throwaway directory, ``PYTHONPATH`` and every
``PYTHON*`` knob dropped, ``-X importtime`` off), records wall milliseconds and the resulting
``sys.modules`` count, and reports the **median** and min of ``--reps`` runs. A second pass runs
the same import under ``-X importtime`` and reports the top cumulative subtrees, so a regression
can be attributed to a module instead of "it got slower".

``--rss`` adds the RSS delta of the import (psutil when importable, else the platform APIs), which
is the footprint number behind the memory budget in ``tests/fixtures/startup_budget.json``.

``--cli`` measures the real CLI commands (``hermes --version``, ``--help``, ``status``) instead of
bare imports. They need a provisioned environment, so they are opt-in.

Output is stable-sorted JSON, written to ``.benchmarks/startup.json`` (gitignored) so a diff of two
runs is reviewable. Exit codes: 0 = measured, 1 = ``--baseline`` comparison failed, 2 = harness
error (unknown entry, interpreter that cannot import the module).

Usage:
    python scripts/bench_startup.py --reps 3
    python scripts/bench_startup.py --entry tui_gateway.server --rss
    python scripts/bench_startup.py --baseline tests/fixtures/startup_budget.json
    python scripts/bench_startup.py --cli
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Entry points the CLI, agent, gateway, TUI gateway and scheduler pay at start. Keep this list
#: stable: the committed budget in tests/fixtures/startup_budget.json is keyed by these names.
ENTRY_POINTS: dict[str, str] = {
    "hermes_cli.main": "hermes_cli.main",
    "run_agent": "run_agent",
    "model_tools": "model_tools",
    "gateway.run": "gateway.run",
    "tui_gateway.server": "tui_gateway.server",
    "acp_adapter.entry": "acp_adapter.entry",
    "cron.scheduler": "cron.scheduler",
}

#: CLI commands measured by ``--cli``: (label, argv). These pay the full startup wall.
CLI_COMMANDS: dict[str, list[str]] = {
    "cli:--version": ["--version"],
    "cli:--help": ["--help"],
    "cli:status": ["status"],
}

_IMPORT_PROBE = (
    "import sys, time\n"
    "t0 = time.perf_counter()\n"
    "import {module}\n"
    "dt = (time.perf_counter() - t0) * 1000.0\n"
    "print('PROBE %d %.3f' % (len(sys.modules), dt))\n"
)

_RSS_PROBE = (
    "import sys, time\n"
    "def _rss():\n"
    "    try:\n"
    "        import psutil\n"
    "        return psutil.Process().memory_info().rss\n"
    "    except ImportError:\n"
    "        pass\n"
    "    if sys.platform == 'win32':\n"
    "        import ctypes, ctypes.wintypes\n"
    "        class _PMC(ctypes.Structure):\n"
    "            _fields_ = [('cb', ctypes.wintypes.DWORD), ('PageFaultCount', ctypes.wintypes.DWORD),\n"
    "                        ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),\n"
    "                        ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),\n"
    "                        ('QuotaPagedPoolUsage', ctypes.c_size_t),\n"
    "                        ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),\n"
    "                        ('QuotaNonPagedPoolUsage', ctypes.c_size_t),\n"
    "                        ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t)]\n"
    "        counters = _PMC(); counters.cb = ctypes.sizeof(_PMC)\n"
    "        ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.windll.kernel32.GetCurrentProcess(),\n"
    "                                                 ctypes.byref(counters), counters.cb)\n"
    "        return counters.WorkingSetSize\n"
    "    with open('/proc/self/statm', encoding='ascii') as fh:\n"
    "        return int(fh.read().split()[1]) * 4096\n"
    "before = _rss()\n"
    "import {module}\n"
    "after = _rss()\n"
    "print('RSS %d' % (after - before))\n"
)


def _clean_env(home: Path) -> dict[str, str]:
    """Environment for a measurement child: no PYTHON* knobs, no inherited PYTHONPATH, own home."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["HERMES_HOME"] = str(home)
    env["PYTHONHASHSEED"] = "0"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.setdefault("TZ", "UTC")
    return env


def _probe_line(proc: subprocess.CompletedProcess, prefix: str) -> str | None:
    """The probe's own line, from stdout or stderr.

    ``tui_gateway.server`` (and the gateway) re-point ``sys.stdout`` at stderr because stdout is
    the JSON-RPC pipe, so a probe line can legitimately come out on either stream.
    """
    for stream in (proc.stdout, proc.stderr):
        for line in (stream or "").splitlines():
            if line.startswith(prefix):
                return line
    return None


def _run(cmd: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=900, check=False,
    )


def _measure_import(module: str, reps: int, home: Path, exe: str) -> dict:
    """Median/min wall ms and module count for ``import <module>`` in fresh interpreters."""
    env = _clean_env(home)
    times: list[float] = []
    counts: list[int] = []
    for _ in range(reps):
        proc = _run([exe, "-c", _IMPORT_PROBE.format(module=module)], env, REPO_ROOT)
        line = _probe_line(proc, "PROBE ")
        if proc.returncode != 0 or line is None:
            raise HarnessError(
                f"{module}: `import {module}` failed (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip().splitlines()[-1:] or 'no output'}"
            )
        _, modules, wall = line.split()
        times.append(float(wall))
        counts.append(int(modules))
    return {
        "median_ms": round(statistics.median(times), 1),
        "min_ms": round(min(times), 1),
        "modules": max(counts),
        "samples_ms": [round(t, 1) for t in times],
    }


def _measure_rss(module: str, home: Path, exe: str) -> dict:
    """RSS delta in MiB for one import (fresh interpreter, one sample; noise is ±1 MiB)."""
    proc = _run([exe, "-c", _RSS_PROBE.format(module=module)], _clean_env(home), REPO_ROOT)
    line = _probe_line(proc, "RSS ")
    if proc.returncode != 0 or line is None:
        return {"rss_delta_mib": None, "error": (proc.stderr or proc.stdout).strip().splitlines()[-1:] or ""}
    return {"rss_delta_mib": round(int(line.split()[1]) / (1024 * 1024), 1)}


def _importtime_subtrees(module: str, home: Path, exe: str, top: int = 10) -> list[dict]:
    """Top cumulative import-time subtrees, from ``python -X importtime``'s own table."""
    proc = _run([exe, "-X", "importtime", "-c", f"import {module}"], _clean_env(home), REPO_ROOT)
    rows: list[tuple[int, int, str]] = []
    for line in (proc.stderr or "").splitlines():
        if not line.startswith("import time:"):
            continue
        # Format (3.15): "import time:      <self us> | <cumulative us> | <module>"
        try:
            self_field, cumulative_field, name = line.split("|", 2)
            rows.append((int(cumulative_field), int(self_field.split()[-1]), name.strip()))
        except (ValueError, IndexError):
            continue
    # The child's own interpreter/plugin cost is noise for a repo-level comparison: keep the
    # heaviest cumulative rows, which is where a deferred import shows up.
    rows.sort(reverse=True)
    return [{"module": name, "cumulative_us": cum, "self_us": slf} for cum, slf, name in rows[:top]]


def _measure_cli(argv: list[str], reps: int, home: Path, exe: str) -> dict:
    """Wall ms for ``python -m hermes_cli.main <argv>`` (the provisioned-env CLI path)."""
    times: list[float] = []
    env = _clean_env(home)
    cmd = [exe, "-m", "hermes_cli.main", *argv]
    for _ in range(reps):
        started = time.perf_counter()
        proc = _run(cmd, env, REPO_ROOT)
        times.append((time.perf_counter() - started) * 1000.0)
        if proc.returncode != 0:
            return {"error": f"exit {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:400]}"}
    return {"median_ms": round(statistics.median(times), 1), "min_ms": round(min(times), 1),
            "samples_ms": [round(t, 1) for t in times]}


class HarnessError(RuntimeError):
    pass


def _git_sha() -> str:
    proc = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True, timeout=30, check=False)
    return proc.stdout.strip() or "unknown"


def _fingerprint() -> dict:
    return {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "platform": sys.platform,
        "cpu_count": os.cpu_count(),
    }


def compare_to_baseline(report: dict, baseline: dict, tolerance: float) -> list[str]:
    """Problems (empty when within budget) comparing this run with a committed baseline."""
    problems: list[str] = []
    base_entries = baseline.get("entries") or {}
    for name, entry in report["entries"].items():
        base = base_entries.get(name)
        if not base:
            continue
        base_modules = base.get("modules")
        if base_modules and entry.get("modules") and entry["modules"] > base_modules + 5:
            problems.append(f"{name}: {entry['modules']} modules vs {base_modules} in baseline (+5 allowed)")
        base_ms = base.get("median_ms")
        if base_ms and entry.get("median_ms"):
            limit = base_ms * (1.0 + tolerance)
            if entry["median_ms"] > limit:
                problems.append(
                    f"{name}: {entry['median_ms']} ms vs {base_ms} ms in baseline (+{tolerance:.0%} allowed)"
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--entry", action="append", choices=sorted(ENTRY_POINTS), help="entry point (repeatable)")
    parser.add_argument("--reps", type=int, default=3, help="interpreter spawns per entry (median reported)")
    parser.add_argument("--importtime", action="store_true", help="also record the top import-time subtrees")
    parser.add_argument("--rss", action="store_true", help="also record the RSS delta per entry")
    parser.add_argument("--cli", action="store_true", help="measure the CLI commands instead of imports")
    parser.add_argument("--json", default=str(REPO_ROOT / ".benchmarks" / "startup.json"), help="output path")
    parser.add_argument("--baseline", help="committed baseline to compare against (fails on regression)")
    parser.add_argument("--tolerance", type=float, default=0.03, help="wall-time tolerance vs baseline")
    args = parser.parse_args(argv)

    if args.reps < 1:
        print("--reps must be >= 1", file=sys.stderr)
        return 2
    report: dict = {"git_sha": _git_sha(), "fingerprint": _fingerprint(), "entries": {}, "commands": {}}
    entry_names = args.entry or sorted(ENTRY_POINTS)

    with tempfile.TemporaryDirectory(prefix="hermes-bench-home-") as home_dir:
        home = Path(home_dir)
        for name in entry_names:
            module = ENTRY_POINTS[name]
            try:
                measured = _measure_import(module, args.reps, home, sys.executable)
            except HarnessError as exc:
                print(f"harness error: {exc}", file=sys.stderr)
                return 2
            if args.importtime:
                measured["top_imports"] = _importtime_subtrees(module, home, sys.executable)
            if args.rss:
                measured.update(_measure_rss(module, home, sys.executable))
            report["entries"][name] = measured
            print(f"{name:<22} {measured['median_ms']:>8.1f} ms (min {measured['min_ms']:>7.1f}) "
                  f"{measured['modules']:>5} modules"
                  + (f"  +{measured['rss_delta_mib']} MiB" if measured.get("rss_delta_mib") else ""))

        if args.cli:
            exe = shutil.which("hermes") or sys.executable
            for label, cli_argv in CLI_COMMANDS.items():
                measured = _measure_cli(cli_argv, args.reps, home, exe)
                report["commands"][label] = measured
                if "error" in measured:
                    print(f"{label:<22} {measured['error']}", file=sys.stderr)
                else:
                    print(f"{label:<22} {measured['median_ms']:>8.1f} ms (min {measured['min_ms']:>7.1f})")

    out = Path(args.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {out}")

    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8-sig"))
        problems = compare_to_baseline(report, baseline, args.tolerance)
        if problems:
            print("\nregressions vs baseline:", file=sys.stderr)
            for problem in problems:
                print(f"  {problem}", file=sys.stderr)
            return 1
        print(f"within {args.tolerance:.0%} of {args.baseline}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())