---
name: python-memory-optimizer
description: Benchmark Python memory allocation cost and eliminate memory leaks. Use when the user asks to profile, benchmark, reduce, or optimize memory usage / memory footprint / allocation cost of Python programs; find, diagnose, or fix memory leaks; investigate growing RSS or OOM kills in long-running processes (web services, workers, daemons, data pipelines, ML training); choose or compare memory profiling tools (tracemalloc, memray, objgraph, pympler, memory_profiler, scalene, guppy3); or add memory regression tests / CI memory budgets to a Python project.
---

# Python Memory Optimizer

Diagnose and fix Python memory problems with a measure → classify → localize →
fix → verify loop. Two distinct intents, often mixed: **leak elimination**
(retained memory that grows without bound) and **allocation-cost optimization**
(high memory footprint or peak of otherwise correct code).

## Core mental model

- CPython frees objects by reference counting; cyclic GC only mops up
  reference cycles, later. Memory still reachable from a live reference is
  never freed — most "Python leaks" are retained references, not lost pointers.
- **tracemalloc sees only Python-object allocations.** C extensions (numpy,
  pandas, lxml, PyTorch, custom `.so`) and allocator retention are invisible
  to it. RSS ≫ traced heap means the problem is native — reach for memray.
- A leak is diagnosed by **monotonic growth**: same allocation site growing
  across repeated rounds after warmup. One-time growth is warmup, not a leak.
- `sys.getsizeof` is shallow (container header only). Use
  `pympler.asizeof` for true recursive size; use RSS for ground truth.

## Bundled tools

- `scripts/membench.py` — benchmark harness: calls a target `module:function`
  N times under tracemalloc, reports growth slope (KiB/iter), timeline, top
  allocation sites, RSS-vs-heap divergence, and a stable/growth verdict with
  exit code. Start here for any "how much memory does X use / does X leak".
- `scripts/leak_hunt.py` — localization: per-round snapshot diffs, object-count
  growth by type, cyclic-GC audit (`gc.garbage`, per-gen stats), and a
  back-reference graph for the fastest-growing type.
- `references/toolkit.md` — per-tool deep dives (tracemalloc, objgraph,
  pympler, memory_profiler, memray, scalene, guppy3), RSS measurement,
  gc debugging, pytest memory budgets, production watchdog snippet.
- `references/leak-patterns.md` — 12 leak patterns with symptom → detection →
  fix → verify for each.
- `references/optimization-playbook.md` — allocation-cost reduction
  techniques (slots, dtypes, streaming, copy avoidance, GC/fork/container
  tuning) with measurement guidance.

## Workflow

### Phase 1 — Reproduce and baseline

Run the suspect workload repeatedly; a leak must be reproducible as growth.

```bash
python scripts/membench.py "my_module:do_work" --iterations 300 --warmup 20
```

Pick the target at the smallest callable that reproduces the growth (a
function, method, or `path/to/file.py:function`). Record: slope (KiB/iter),
peak traced MiB, final RSS. If the target is a whole application, add a small
driver or use the production watchdog snippet in `references/toolkit.md`.

### Phase 2 — Classify: Python-heap vs native growth

Compare traced growth against RSS (both are printed by `membench.py`):

- Traced heap grows → Python-object retention → Phase 3.
- RSS grows but traced heap is flat → native/C-extension/arena retention →
  skip to `references/leak-patterns.md` P9 (memray, allocator tuning).
- Neither grows but the process is killed → check external limits, memory
  spike duration shorter than the sampling interval, or child processes
  (`RUSAGE_CHILDREN`).

### Phase 3 — Localize the leak

```bash
python scripts/leak_hunt.py "my_module:do_work" --rounds 5 --round-size 50
```

Read the report top-down:

1. Same line grows every round → open its traceback; that line retains.
2. Container types dominate → open `backrefs.png`; the chain ends at the
   owner (module global, cache dict, listener registry, closure cell).
3. `gc.garbage` non-empty → uncollectable cycle with finalizers → P5.
4. RSS ≫ traced heap → P9 (native).

If tooling is unavailable, install the minimum: `pip install objgraph pympler`
(plus graphviz for PNGs). For native: `pip install memray`.

### Phase 4 — Fix

Match the retained object to a pattern in `references/leak-patterns.md`
(unbounded cache, listener, closure capture, cycle, async task, thread-local,
pandas/numpy retention, ORM, traceback pinning, native handle) and apply the
prescribed fix: bound or weaken the cache, unregister the listener, capture
less in closures, replace back-pointers with `weakref`, add done-callbacks to
tasks, close native handles.

For footprint/peak optimization (not leaks), work from
`references/optimization-playbook.md` — apply one technique at a time.

### Phase 5 — Verify and lock in

- Re-run the Phase 1 command: slope must be ~0 and RSS flat over a soak run
  (long enough to catch slow leaks; for services, minutes-to-hours).
- Add a memory regression test (snippet in `references/toolkit.md`): either a
  tracemalloc ceiling test or `@pytest.mark.limit_memory` with pytest-memray.
- Document the memory budget (steady-state RSS, peak RSS, per-call slope) next
  to the code so future changes get flagged.

## Guardrails

- Do not propose fixes before a measurement shows growth; correlate every
  claimed fix with a before/after run.
- Always `gc.collect()` before baseline snapshots — otherwise reachable-only
  cyclic garbage pollutes the diff.
- Keep tracemalloc out of production hot paths (~3-5x slowdown at nframe 25);
  enable it behind a flag or in staging.
- Treat repeated growth at the same site after warmup as the signal; ignore
  one-time warmup allocations.
- When RSS and tracemalloc disagree, trust RSS and investigate native memory.
