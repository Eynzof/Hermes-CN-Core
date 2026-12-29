#!/usr/bin/env python3
"""Benchmark the memory allocation cost of a Python callable.

Measures net Python-heap growth (tracemalloc) and process RSS while calling a
target function repeatedly, then reports the per-iteration growth slope and the
top allocation sites. Use it to answer: "Does this function leak / how much
does it retain per call?"

Usage:
    python membench.py "my_module:my_function" [options]
    python membench.py "path/to/file.py:my_function" [options]
    python membench.py "my_module:MyClass.method" [options]

Options:
    --iterations N        Number of timed calls (default: 200)
    --warmup N            Calls discarded before the baseline snapshot (default: 20)
    --top N               Allocation sites to report (default: 15)
    --group KEY           tracemalloc group key: lineno | traceback | filename
                          (default: lineno; use traceback to separate callers)
    --nframe N            Stack frames tracemalloc records (default: 25)
    --interval N          Take a timeline snapshot every N iterations (default: 20)
    --leak-threshold B    Bytes/iter above which growth is flagged (default: 1024)

Exit code: 0 = stable, 1 = growth above threshold (suspected leak), 2 = error.

Notes:
    - tracemalloc only sees Python-object allocations, not C-extension memory.
      This script prints both traced bytes and RSS; if RSS grows far faster
      than traced bytes, the problem is native — run memray instead.
    - tracemalloc adds ~2-5x slowdown and ~1.5-2x memory overhead while active.
"""

import argparse
import gc
import importlib
import importlib.util
import os
import resource
import sys
import time


def load_callable(spec: str):
    """Resolve 'module:attr' or 'path/to/file.py:attr' to a callable."""
    if ":" not in spec:
        raise SystemExit(f"Target must look like 'module:function' or 'path.py:function', got: {spec!r}")
    mod_spec, attr_path = spec.rsplit(":", 1)

    if mod_spec.endswith(".py") or "/" in mod_spec or mod_spec.startswith("."):
        path = mod_spec if not mod_spec.startswith(".") else mod_spec[2:]
        if not path.endswith(".py"):
            path += ".py"
        spec_obj = importlib.util.spec_from_file_location("membench_target", path)
        if spec_obj is None or spec_obj.loader is None:
            raise SystemExit(f"Cannot load module from path: {path}")
        module = importlib.util.module_from_spec(spec_obj)
        spec_obj.loader.exec_module(module)
    else:
        # Make the caller's CWD importable so "module:function" works when run
        # from the project root (script dir, not CWD, is sys.path[0]).
        if os.getcwd() not in sys.path:
            sys.path.insert(0, os.getcwd())
        try:
            module = importlib.import_module(mod_spec)
        except ModuleNotFoundError as exc:
            raise SystemExit(
                f"Cannot import {mod_spec!r}: {exc}. Run from the project root, "
                f"or use a path target like 'path/to/{mod_spec.replace('.', '/')}.py:{attr_path}'."
            )

    obj = module
    for part in attr_path.split("."):
        obj = getattr(obj, part)
    if not callable(obj):
        raise SystemExit(f"Resolved object is not callable: {spec}")
    return obj


def rss_bytes() -> int:
    """Current max RSS (Linux ru_maxrss is KiB; macOS bytes)."""
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return usage * 1024 if sys.platform != "darwin" else usage


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", help="'module:function' or 'path.py:function'")
    ap.add_argument("--iterations", type=int, default=200)
    ap.add_argument("--warmup", type=int, default=20)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--group", choices=["lineno", "traceback", "filename"], default="lineno")
    ap.add_argument("--nframe", type=int, default=25)
    ap.add_argument("--interval", type=int, default=20)
    ap.add_argument("--leak-threshold", type=int, default=1024, help="bytes/iter flag threshold")
    args = ap.parse_args()

    func = load_callable(args.target)

    import tracemalloc

    gc.collect()
    tracemalloc.start(args.nframe)

    # Warm up: imports, caches, one-time config should land here, not in the diff.
    for _ in range(args.warmup):
        func()
    gc.collect()
    snap_before = tracemalloc.take_snapshot()

    timeline = []
    snapshots = {"before": snap_before}
    t0 = time.perf_counter()
    for i in range(1, args.iterations + 1):
        func()
        if i % args.interval == 0:
            gc.collect()
            current, peak = tracemalloc.get_traced_memory()
            timeline.append((i, current, peak, rss_bytes()))
    gc.collect()
    elapsed = time.perf_counter() - t0
    snap_after = tracemalloc.take_snapshot()
    tracemalloc.stop()

    diff = snap_after.compare_to(snap_before, args.group)
    total_growth = sum(stat.size_diff for stat in diff if stat.size_diff > 0)
    slope = total_growth / args.iterations

    print("=" * 72)
    print(f"membench: {args.target}")
    print(f"iterations={args.iterations} warmup={args.warmup} group={args.group} nframe={args.nframe}")
    print("-" * 72)
    print(f"elapsed:            {elapsed:.2f}s  ({elapsed / args.iterations * 1000:.2f} ms/iter under tracing)")
    print(f"net traced growth:  {total_growth / 1024:+.1f} KiB")
    print(f"growth slope:       {slope / 1024:+.3f} KiB/iter")
    print(f"final RSS (max):    {rss_bytes() / 1024 / 1024:.1f} MiB")

    print("\nTimeline (iter, current MiB, peak MiB, RSS MiB):")
    for i, cur, peak, rss in timeline:
        print(f"  {i:>6}  {cur / 1024 / 1024:8.2f}  {peak / 1024 / 1024:8.2f}  {rss / 1024 / 1024:8.2f}")

    print(f"\nTop {args.top} allocation sites by net growth ({args.group}):")
    for stat in diff[: args.top]:
        print(f"  {stat.size_diff / 1024:>+10.1f} KiB  {stat.count_diff:>+6} blocks  {stat}")

    # Diagnose native-vs-heap divergence: compare traced growth to RSS growth.
    if timeline:
        rss_growth = timeline[-1][3] - timeline[0][3]
        traced_growth = timeline[-1][1] - timeline[0][1]
        if rss_growth > 4 * max(traced_growth, 1) and rss_growth > 10 * 1024 * 1024:
            print("\n[!] RSS grew much faster than traced Python heap. Suspect C-extension")
            print("    or allocator retention (pymalloc arenas). Profile native memory with:")
            print("        memray run -o leak.bin your_app.py && memray flamegraph leak.bin")

    print("-" * 72)
    if slope > args.leak_threshold:
        print(f"VERDICT: GROWTH {slope / 1024:.3f} KiB/iter > threshold "
              f"{args.leak_threshold / 1024:.3f} KiB/iter -> suspected leak.")
        print("Next: python leak_hunt.py <same target> to localize the retaining references.")
        return 1
    print(f"VERDICT: STABLE (slope {slope / 1024:.3f} KiB/iter within threshold).")
    print("If RSS still climbs, the growth is native — use memray.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
