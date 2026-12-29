#!/usr/bin/env python3
"""Portable memory probe: steady-state slope, peak, and object growth for a driver function.

The bundled ``python-memory-optimizer/`` skill scripts import ``resource`` at module scope, which
is POSIX-only, so they cannot measure anything on Windows. This is the project-owned port: same two
verbs (``bench``, ``hunt``), same JSON shape, no ``resource``.

``bench`` answers "does this scenario leak?": it runs the target N times, samples RSS and the
traced heap per round, fits a line over the post-warmup rounds (a slope, not first-vs-last, so one
noisy round cannot fake a leak) and prints a verdict.

``hunt`` answers "what is retained?": per-round tracemalloc snapshot diff, object-count growth by
type, ``gc.garbage`` audit and the top allocating sites.

A *target* is ``module:function``, ``path/to/file.py:function`` or ``module:Class.method``. The
function receives the 0-based round index (so a driver can name its own sessions) and may return a
dict of scenario metrics, which is copied into the report.

RSS is measured with psutil when importable, else ``GetProcessMemoryInfo`` on Windows and
``/proc/self/statm`` on Linux. A target that spawns children should be measured with
``--include-children`` (the sum over the process tree); ``RUSAGE_CHILDREN`` has no Windows analogue.

Verdict: stable when ``|slope| < --leak-kib`` per round AND the RSS delta is under ``--rss-pct``
percent; growth otherwise. Exit codes: 0 = stable, 1 = growth, 2 = harness error.

Usage:
    python scripts/memory_probe.py bench tests.performance.memory_drivers.agent_turn:run --iterations 20
    python scripts/memory_probe.py hunt  tests.performance.memory_drivers.tui_sessions:run --iterations 50
    python scripts/memory_probe.py bench mymod:leak --warmup 2 --leak-kib 64 --json out.json
"""

from __future__ import annotations

import argparse
import collections
import gc
import json
import os
import platform
import statistics
import subprocess
import sys
import tracemalloc
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]


class HarnessError(RuntimeError):
    """The target could not be loaded or run; exit 2, never a verdict."""


def rss_bytes() -> int:
    """Resident set size of this process, without importing ``resource``."""
    try:
        import psutil  # optional dependency

        return psutil.Process().memory_info().rss
    except ImportError:
        pass
    if sys.platform == "win32":
        import ctypes
        import ctypes.wintypes

        class _ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.wintypes.DWORD),
                ("PageFaultCount", ctypes.wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
        ctypes.windll.psapi.GetProcessMemoryInfo(
            ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
        )
        return int(counters.WorkingSetSize)
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, AttributeError) as exc:  # pragma: no cover - exotic hosts
        raise HarnessError(f"cannot read RSS on {sys.platform}: {exc}") from exc


def process_tree_rss_bytes() -> int:
    """Sum of RSS over this process and its children (Windows included), via psutil if present."""
    try:
        import psutil
    except ImportError as exc:
        raise HarnessError("--include-children needs psutil") from exc
    proc = psutil.Process()
    total = proc.memory_info().rss
    for child in proc.children(recursive=True):
        try:
            total += child.memory_info().rss
        except psutil.Error:
            continue
    return total


def _load_target(spec: str) -> Callable[..., Any]:
    """Resolve ``module:function`` / ``path.py:function`` / ``module:Class.method``."""
    if ":" not in spec:
        raise HarnessError(f"target must look like module:function, got {spec!r}")
    # Split on the LAST colon: a Windows driver path is "C:\...\drivers.py:run".
    where, _, attr_path = spec.rpartition(":")
    if where.endswith(".py"):
        import importlib.util

        path = (REPO_ROOT / where).resolve() if not os.path.isabs(where) else Path(where)
        if not path.is_file():
            raise HarnessError(f"no such driver file: {path}")
        module_name = f"_memory_driver_{path.stem}"
        spec_obj = importlib.util.spec_from_file_location(module_name, path)
        if spec_obj is None or spec_obj.loader is None:
            raise HarnessError(f"cannot load {path}")
        module = importlib.util.module_from_spec(spec_obj)
        sys.modules[module_name] = module
        spec_obj.loader.exec_module(module)
    else:
        import importlib

        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        module = importlib.import_module(where)
    target: Any = module
    for index, part in enumerate(attr_path.split(".")):
        if index and isinstance(target, type):
            # module:Class.method — the grammar names an instance method, so bind it to one.
            target = target()
        try:
            target = getattr(target, part)
        except AttributeError as exc:
            raise HarnessError(f"{spec}: no attribute {part!r}") from exc
    if not callable(target):
        raise HarnessError(f"{spec} is not callable")
    return target


def _fit_slope(ys: list[float]) -> float:
    """Least-squares slope of *ys* against 0..n-1 (per round), not first-vs-last."""
    n = len(ys)
    if n < 2:
        return 0.0
    xs = list(range(n))
    mean_x, mean_y = statistics.fmean(xs), statistics.fmean(ys)
    denom = sum((x - mean_x) ** 2 for x in xs)
    return 0.0 if denom == 0 else sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom


def _snapshot_diff(top: int) -> list[dict]:
    """Current tracemalloc snapshot vs the previous one (who allocated since last round)."""
    global _LAST_SNAPSHOT
    snap = tracemalloc.take_snapshot()
    prev = globals().get("_LAST_SNAPSHOT")
    _LAST_SNAPSHOT = snap
    if prev is None:
        return []
    stats = snap.compare_to(prev, "traceback")
    out = []
    for stat in stats[:top]:
        # traceback.format() yields one rendered line per frame: "  File "x.py", line N"
        frames = " <- ".join(line.strip() for line in stat.traceback.format()[-4:])
        out.append({"size_kib": round(stat.size_diff / 1024, 1), "count": stat.count_diff, "where": frames})
    return out


def object_growth(baseline: collections.Counter, top: int) -> list[dict]:
    """Count delta per type between two ``gc.get_objects()`` censuses."""
    current = collections.Counter(type(obj).__qualname__ for obj in gc.get_objects())
    delta = {name: current[name] - baseline.get(name, 0) for name in current}
    grew = sorted(((n, c) for n, c in delta.items() if c > 0), key=lambda kv: kv[1], reverse=True)
    return [{"type": name, "count_delta": count} for name, count in grew[:top]]


def _git_sha() -> str:
    proc = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True, timeout=30, check=False)
    return proc.stdout.strip() or "unknown"


def _report(verdict: dict, args: argparse.Namespace, extra: dict) -> dict:
    return {
        "git_sha": _git_sha(),
        "python": platform.python_version(),
        "platform": sys.platform,
        "target": args.target,
        "iterations": args.iterations,
        "warmup": args.warmup,
        **verdict,
        **extra,
    }


def run_bench(args: argparse.Namespace) -> dict:
    target = _load_target(args.target)
    measure = process_tree_rss_bytes if args.include_children else rss_bytes
    gc.collect()
    tracemalloc.start(args.nframe)
    rss_samples: list[int] = []
    traced_samples: list[int] = []
    peaks: list[int] = []
    scenario: dict = {}
    for i in range(args.warmup + args.iterations):
        try:
            result = target(i)
        except Exception as exc:  # a driver bug is a harness error, not a leak verdict
            raise HarnessError(f"{args.target} raised on round {i}: {type(exc).__name__}: {exc}") from exc
        if isinstance(result, dict):
            scenario.update(result)
        gc.collect()  # skill guardrail: collect before every sample
        rss_samples.append(measure())
        current, peak = tracemalloc.get_traced_memory()
        traced_samples.append(current)
        peaks.append(peak)
        if args.verbose:
            print(f"  round {i:>3}: rss={rss_samples[-1] / 2**20:8.1f} MiB traced={current / 2**20:7.2f} MiB")
    tracemalloc.stop()
    post_rss = rss_samples[args.warmup:]
    post_traced = traced_samples[args.warmup:]
    slope_bytes = _fit_slope([float(v) for v in post_rss])
    traced_slope = _fit_slope([float(v) for v in post_traced])
    rss_delta = post_rss[-1] - post_rss[0] if len(post_rss) > 1 else 0
    start_rss = post_rss[0] if post_rss else 0
    rss_pct = (100.0 * rss_delta / start_rss) if start_rss else 0.0
    stable = abs(slope_bytes) < args.leak_kib * 1024 and abs(rss_pct) < args.rss_pct
    return _report(
        {
            "verdict": "stable" if stable else "growth",
            "slope_kib_per_iter": round(slope_bytes / 1024, 2),
            "traced_slope_kib_per_iter": round(traced_slope / 1024, 2),
            "peak_traced_mib": round(max(peaks, default=0) / 2**20, 2),
            "final_rss_mib": round(post_rss[-1] / 2**20, 2) if post_rss else 0.0,
            "rss_delta_mib": round(rss_delta / 2**20, 2),
            "rss_delta_pct": round(rss_pct, 2),
            "gc_stats": [dict(gen=i, collected=stats["collected"], uncollectable=stats["uncollectable"])
                         for i, stats in enumerate(gc.get_stats())],
        },
        args,
        scenario,
    )


def run_hunt(args: argparse.Namespace) -> dict:
    target = _load_target(args.target)
    measure = process_tree_rss_bytes if args.include_children else rss_bytes
    gc.collect()
    baseline_objects = collections.Counter(type(obj).__qualname__ for obj in gc.get_objects())
    tracemalloc.start(args.nframe)
    rss_samples: list[int] = []
    rounds: list[dict] = []
    scenario: dict = {}
    for i in range(args.warmup + args.iterations):
        try:
            result = target(i)
        except Exception as exc:
            raise HarnessError(f"{args.target} raised on round {i}: {type(exc).__name__}: {exc}") from exc
        if isinstance(result, dict):
            scenario.update(result)
        gc.collect()
        rss_samples.append(measure())
        if i >= args.warmup:
            rounds.append({"round": i, "top_sites": _snapshot_diff(args.top)})
    growth = object_growth(baseline_objects, args.top)
    garbage = [type(obj).__qualname__ for obj in gc.garbage]
    post_rss = rss_samples[args.warmup:]
    slope_bytes = _fit_slope([float(v) for v in post_rss])
    rss_delta = post_rss[-1] - post_rss[0] if len(post_rss) > 1 else 0
    return _report(
        {
            # hunt localises; it does not verdict. Snapshot diffs retain their own data, so the
            # slopes printed here are inflated by the probe itself — `bench` is the verdict tool.
            "verdict": "localised",
            "slope_kib_per_iter": round(slope_bytes / 1024, 2),
            "slope_note": "includes tracemalloc snapshot overhead; use bench for the verdict",
            "rss_delta_mib": round(rss_delta / 2**20, 2),
            "final_rss_mib": round(post_rss[-1] / 2**20, 2) if post_rss else 0.0,
            "object_growth": growth,
            "gc_garbage_types": garbage[: args.top],
            "rounds": rounds[-args.rounds :] if args.rounds else [],
        },
        args,
        scenario,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("verb", choices=("bench", "hunt"))
    parser.add_argument("target", help="module:function, path.py:function or module:Class.method")
    parser.add_argument("--iterations", type=int, default=20, help="measured rounds (after warmup)")
    parser.add_argument("--warmup", type=int, default=2, help="rounds excluded from the slope")
    parser.add_argument("--leak-kib", type=float, default=256.0, help="|slope| KiB/round that counts as stable")
    parser.add_argument("--rss-pct", type=float, default=5.0, help="RSS delta percent that counts as stable")
    parser.add_argument("--nframe", type=int, default=2, help="tracemalloc frames kept per allocation")
    parser.add_argument("--top", type=int, default=10, help="sites/types listed")
    parser.add_argument("--rounds", type=int, default=3, help="hunt: how many round diffs to keep")
    parser.add_argument("--include-children", action="store_true", help="sum RSS over the process tree (needs psutil)")
    parser.add_argument("--json", help="write the report here (default: stdout only)")
    parser.add_argument("--verbose", action="store_true", help="print every round")
    args = parser.parse_args(argv)

    if args.iterations < 1:
        print("--iterations must be >= 1", file=sys.stderr)
        return 2
    try:
        report = run_bench(args) if args.verb == "bench" else run_hunt(args)
    except HarnessError as exc:
        print(f"harness error: {exc}", file=sys.stderr)
        return 2

    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        print(f"wrote {out}", file=sys.stderr)
    return 1 if report["verdict"] == "growth" else 0


if __name__ == "__main__":
    raise SystemExit(main())