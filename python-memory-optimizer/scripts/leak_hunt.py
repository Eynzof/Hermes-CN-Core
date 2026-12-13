#!/usr/bin/env python3
"""Localize the references that keep leaked objects alive.

Runs a target callable in repeated rounds, compares tracemalloc snapshots
between rounds to find which lines grow, tracks object-count growth by type
with objgraph (if installed), audits the cyclic garbage collector, and renders
a back-reference graph for the fastest-growing object type.

Usage:
    python leak_hunt.py "my_module:my_function" [options]
    python leak_hunt.py "path/to/file.py:my_function" [options]

Options:
    --rounds N        Measurement rounds (default: 5)
    --round-size N    Calls per round (default: 50)
    --warmup N        Discarded calls before round 0 (default: 20)
    --top N           Sites/types to report (default: 15)
    --nframe N        tracemalloc frames (default: 25)
    --backrefs-png F  Write backref graph for the top-growing type (default: backrefs.png)
    --gc-save         Keep all unreachable objects in gc.garbage (default: off;
                    then gc.garbage holds only genuinely uncollectable objects)

Exit code: 0 always (diagnostic tool); read the report.
"""

import argparse
import collections
import gc
import importlib
import importlib.util
import os
import resource
import sys

try:
    import objgraph
except ImportError:
    objgraph = None


def load_callable(spec: str):
    if ":" not in spec:
        raise SystemExit(f"Target must look like 'module:function' or 'path.py:function', got: {spec!r}")
    mod_spec, attr_path = spec.rsplit(":", 1)
    if mod_spec.endswith(".py") or "/" in mod_spec or mod_spec.startswith("."):
        path = mod_spec[2:] if mod_spec.startswith(".") else mod_spec
        if not path.endswith(".py"):
            path += ".py"
        spec_obj = importlib.util.spec_from_file_location("leak_target", path)
        if spec_obj is None or spec_obj.loader is None:
            raise SystemExit(f"Cannot load module from path: {path}")
        module = importlib.util.module_from_spec(spec_obj)
        spec_obj.loader.exec_module(module)
    else:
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
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return usage * 1024 if sys.platform != "darwin" else usage


def summarize_objects(limit: int = 15) -> collections.Counter:
    """Object counts by type across all gc-tracked objects."""
    counts: collections.Counter = collections.Counter()
    for obj in gc.get_objects():
        counts[type(obj).__name__] += 1
    return counts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target")
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--round-size", type=int, default=50)
    ap.add_argument("--warmup", type=int, default=20)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--nframe", type=int, default=25)
    ap.add_argument("--backrefs-png", default="backrefs.png")
    ap.add_argument("--gc-save", action="store_true",
                    help="Keep ALL unreachable objects in gc.garbage (gc.DEBUG_SAVEALL) for deep inspection")
    args = ap.parse_args()

    func = load_callable(args.target)

    import tracemalloc

    if args.gc_save:
        gc.set_debug(gc.DEBUG_SAVEALL)  # keep every unreachable object inspectable in gc.garbage

    gc.collect()
    tracemalloc.start(args.nframe)

    for _ in range(args.warmup):
        func()
    gc.collect()

    snapshots = []
    counts_start = summarize_objects()
    baseline_ids = None
    if objgraph is not None:
        objgraph.growth(limit=0)  # silent baseline: startup growth is not signal
        objs = gc.get_objects()   # same traversal we already pay for in summarize_objects
        if len(objs) <= 2_000_000:  # cap: ~100 MB of ids; larger heaps skip precise tracking
            baseline_ids = {id(o) for o in objs}

    for round_i in range(args.rounds):
        for _ in range(args.round_size):
            func()
        gc.collect()  # drop noise: cyclic garbage should not count as a leak
        snapshots.append(tracemalloc.take_snapshot())

    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    print("=" * 72)
    print(f"leak_hunt: {args.target}  ({args.rounds} rounds x {args.round_size} calls)")
    print("=" * 72)

    # --- 1. Steady-state growth: diff each round against the previous one ---
    print("\n[1] Per-round tracemalloc growth (lineno, vs previous round):")
    for i in range(1, len(snapshots)):
        diff = snapshots[i].compare_to(snapshots[i - 1], "lineno")
        pos = [s for s in diff if s.size_diff > 0]
        grown = sum(s.size_diff for s in pos)
        print(f"  round {i}: net +{grown / 1024:.1f} KiB in {len(pos)} sites")
        for stat in pos[:5]:
            print(f"      {stat.size_diff / 1024:>+9.1f} KiB  {stat.count_diff:>+5} blk  {stat}")

    print("\n[2] Full-run growth (first round -> last round):")
    diff = snapshots[-1].compare_to(snapshots[0], "lineno")
    for stat in diff[: args.top]:
        print(f"  {stat.size_diff / 1024:>+10.1f} KiB  {stat.count_diff:>+6} blk  {stat}")

    # --- 2. Object-count growth by type ---
    print("\n[3] Object count growth by type (all gc-tracked objects):")
    counts_end = summarize_objects()
    growth = (counts_end - counts_start) + collections.Counter()
    grown_types = {t: c for t, c in growth.items() if c > 0}
    for typename, delta in sorted(grown_types.items(), key=lambda kv: -kv[1])[: args.top]:
        print(f"  {typename:<28} +{delta}")
    if objgraph is not None:
        print("\n    objgraph.growth() over the measured window (count, delta bytes):")
        try:
            for row in objgraph.growth(limit=args.top):
                print(f"      {row[0]:<28} {row[1]:>8} {row[2]:>+12}")
        except Exception as exc:
            print(f"    (skipped: {exc})")

    # --- 3. Cyclic-GC audit ---
    print("\n[4] Cyclic GC audit:")
    uncollected = gc.collect()
    print(f"  gc.collect() -> {uncollected} objects were in unreachable cycles")
    if len(gc.garbage):
        types = collections.Counter(type(o).__name__ for o in gc.garbage)
        what = "unreachable objects (incl. ordinary cycles, due to --gc-save)" if args.gc_save \
            else "uncollectable objects (survived finalizers/resurrection)"
        print(f"  gc.garbage holds {len(gc.garbage)} {what}: {dict(types.most_common(5))}")
        print("  Inspect with: objgraph.show_backrefs(gc.garbage[:5], filename='garbage.png')")
    else:
        print("  gc.garbage is empty: no uncollectable cycles.")
    for gen, st in enumerate(gc.get_stats()):
        print(f"  gen{gen}: collections={st['collections']} collected={st['collected']} "
              f"uncollectable={st['uncollectable']}")

    # --- 4. Backref graph for the fastest-growing persistent type ---
    # Prefer instance types over raw containers: backrefs of thousands of
    # tuples/lists are noise; backrefs of a leaking class show the owner.
    if objgraph is not None and grown_types:
        calls = args.rounds * args.round_size
        persistent = {t: c for t, c in grown_types.items() if c >= max(2, calls // 2)}
        pool = persistent or grown_types
        containers = {"tuple", "list", "dict", "set", "frozenset"}
        instances_pool = {t: c for t, c in pool.items() if t not in containers} or pool
        target_type = max(instances_pool, key=instances_pool.get)
        instances = objgraph.by_type(target_type)
        # Graph only objects created after warmup, so the picture shows THIS
        # leak rather than whatever by_type() returns first (usually stdlib).
        if baseline_ids is not None:
            instances = [o for o in instances if id(o) not in baseline_ids]
        if instances:
            print(f"\n[5] Backref graph for '{target_type}' objects created after warmup "
                  f"({len(instances)} of {len(objgraph.by_type(target_type))} live) "
                  f"-> {args.backrefs_png}")
            try:
                objgraph.show_backrefs(instances[:20], filename=args.backrefs_png,
                                       max_depth=4, too_many=10)
            except Exception as exc:
                print(f"  (graph failed: {exc})")
            print("    For another type: objgraph.by_type('<name>') + show_backrefs, "
                  "or re-run with different --top.")
        else:
            print(f"\n[5] Type '{target_type}' not found via objgraph.")
    elif objgraph is None:
        print("\n[5] objgraph not installed; pip install objgraph to get backref graphs.")

    # --- 5. Native memory hint ---
    print("\n[6] Heap vs RSS:")
    print(f"  traced current: {current / 1024 / 1024:.1f} MiB (peak {peak / 1024 / 1024:.1f} MiB)")
    print(f"  process RSS:    {rss_bytes() / 1024 / 1024:.1f} MiB")
    if rss_bytes() > 4 * max(current, 1) and rss_bytes() - current > 100 * 1024 * 1024:
        print("  RSS far exceeds traced heap -> native/C-extension growth; use memray.")

    print("\nInterpreting the report:")
    print("  - Same site grows every round  -> that line retains memory; open its traceback.")
    print("  - Container types (dict/list) dominate -> find the owner via backrefs.png.")
    print("  - gc.garbage non-empty         -> cycle with finalizer; see leak-patterns.md.")
    print("  - RSS >> traced heap           -> native leak; tracemalloc cannot see it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
