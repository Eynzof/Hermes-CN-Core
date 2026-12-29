# Memory Tooling Reference

Detailed usage of each tool: when to reach for it, exact commands, and output
interpretation. Skill entry point: `SKILL.md`.

## Table of contents

- Decision table
- tracemalloc (stdlib)
- objgraph
- pympler
- memory_profiler
- memray
- scalene
- guppy3 / heapy
- RSS measurement (resource, psutil, /proc)
- gc module debugging
- pytest memory budgets
- Production monitoring snippet

## Decision table

| Symptom | First tool | Why |
|---|---|---|
| Suspected Python-object leak | `tracemalloc` snapshot diff | file:line attribution, zero deps |
| "Why is this object alive?" | `objgraph.show_backrefs` | renders the retaining reference chain |
| Object counts grow, want type view | `objgraph.show_growth` / `pympler.muppy` | per-type counts and sizes |
| True recursive size of an object | `pympler.asizeof` | `sys.getsizeof` is shallow and misleading for containers |
| Line-by-line usage inside one function | `memory_profiler @profile` | per-line increment, not attribution |
| RSS grows but tracemalloc stays flat | `memray` (native mode) | tracemalloc is blind to C-extension memory |
| Allocation-heavy hot loops (CPU+mem) | `scalene` | line-level CPU and memory in one run |
| Live production process, no restart | `py-spy dump`/`top`, attach `memray` | tracemalloc requires restart |
| Uncollectable cycles suspected | `gc.DEBUG_SAVEALL` + `objgraph` | surfaces what the cyclic GC cannot free |

## tracemalloc (stdlib — always available)

Core API: `tracemalloc.start(nframe)`, `take_snapshot()`,
`snapshot.compare_to(other, key)`, `get_traced_memory()`, `stop()`.

```python
import tracemalloc, gc

tracemalloc.start(25)                 # 25 frames of traceback per allocation
gc.collect()                          # clear cyclic noise before baseline
before = tracemalloc.take_snapshot()

for _ in range(1000):
    do_suspect_work()

gc.collect()                          # frees reachable-only cycles
after = tracemalloc.take_snapshot()
tracemalloc.stop()

for stat in after.compare_to(before, "lineno")[:10]:
    print(stat)                       # size_diff is the leak signal
```

Key facts:

- `tracemalloc` sees only Python-object allocations made **after** `start()`.
  Memory from C extensions, memory allocated before start, and interpreter
  overhead are invisible — RSS will always be larger than traced bytes.
- `compare_to` shows **net** memory: allocated-and-freed between snapshots
  does not appear. Steady positive `size_diff` at the same site across many
  iterations = retained memory = leak.
- Group keys: `"lineno"` merges all callers of a line; `"traceback"` keeps
  call paths separate (essential when one helper allocates for many callers);
  `"filename"` for the coarse view.
- Overhead: ~2x slowdown / ~1.5x memory at `nframe=1`; ~3-5x slowdown at
  nframe 25. Never leave it enabled in production hot paths; start it
  conditionally (env var, debug flag, SIGHUP handler).
- Filter noise with `snapshot.filter_traces(...)`, e.g. drop stdlib/test frames
  when the signal is drowning.

## objgraph

`pip install objgraph` (graphviz needed only for PNG output).

```python
import objgraph, gc

# Growth between two points (call after warmup):
objgraph.show_growth(limit=20)          # type, count delta, delta bytes

# Who keeps these objects alive?
objgraph.show_backrefs(objgraph.by_type("MyClass")[:5],
                       filename="backrefs.png", max_depth=3, too_many=10)

objgraph.show_most_common_types(limit=20)
objgraph.show_chain(objgraph.find_backref_chain(obj, objgraph.is_proper_module))
```

- `show_growth()` is comparative: it diffs against the previous call in the
  same process, so always call once after warmup to establish the baseline,
  then again after the suspect work.
- `show_backrefs` answers the question tracemalloc cannot: *why* is this
  object still reachable. Look for the chain ending at a module global,
  cache dict, event registry, or closure cell.
- For cycles the GC cannot collect, graph `gc.garbage` the same way.

## pympler

`pip install pympler`.

```python
from pympler import asizeof, muppy, summary

asizeof.asizeof(obj)              # true recursive size incl. everything referenced
summary.print_(summary.summarize(muppy.get_objects()))
```

- `sys.getsizeof()` is **shallow**: it measures the container header only, not
  the objects referenced. For a dict of 1M strings it reports ~50 bytes. Use
  `asizeof` for honest sizes.
- `muppy.get_objects()` + `summary` gives a heap-wide type breakdown; diff two
  summaries to see which categories grow.

## memory_profiler

`pip install memory_profiler`.

```python
from memory_profiler import profile

@profile
def heavy(rows):
    a = [str(i) for i in range(rows)]   # per-line increment column shows here
    b = load_big(rows)
    del b
    return a
```

Run: `python -m memory_profiler script.py` or `mprof run script.py &&
mprof plot` for a time series. Line numbers marked with high `Mem increment`
are the allocation hotspots inside that function. Good for one-function
deep dives; weaker than tracemalloc for cross-module leak attribution.

## memray

`pip install memray`. Tracks **native** allocations (C extensions, malloc) as
well as Python — the tool of choice when RSS grows but tracemalloc stays flat
(numpy, pandas, lxml, PyTorch, custom `.so`).

```bash
memray run -o leak.bin app.py            # profile a run
memray flamegraph leak.bin               # HTML flamegraph of allocations
memray run --live app.py                 # live TUI view
memray run --native -o leak.bin app.py   # include native stack tracking
memray stats leak.bin                    # aggregate stats
memray attach <pid>                      # attach to a live process
```

pytest integration:

```bash
pip install pytest-memray
pytest --memray tests/                   # per-test allocation reports
pytest --memray --memray-leak-detection tests/
```

In-code budget:

```python
@pytest.mark.limit_memory("100 MB")
def test_batch_processing():
    ...
```

## scalene

`pip install scalene`. Combined CPU + memory + copy-volume profiler,
line-level: `scalene script.py`. Particularly good for numeric code because it
attributes **memcpy** volume (pandas/numpy temporaries) that pure allocation
counters miss.

## guppy3 / heapy

`pip install guppy3`. Object-level heap inspection with a CLI:

```python
from guppy import hpy
h = hpy()
print(h.heap())          # partition by type, with sizes and representations
```

## RSS measurement

```python
import resource, os
resource.getrusage(resource.RUSAGE_SELF).ru_maxrss   # KiB on Linux, bytes on macOS
resource.getrusage(resource.RUSAGE_CHILDREN)         # reaped children (workers)

# Current (not peak) RSS, and per-thread detail if psutil is available:
import psutil
psutil.Process(os.getpid()).memory_info().rss        # bytes
psutil.Process(os.getpid()).memory_maps()            # per-mapping breakdown
```

Read `/proc/<pid>/status` (`VmRSS`, `VmHWM`) when psutil is unavailable. Use
`getrusage(RUSAGE_CHILDREN)` to catch memory released by forked workers after
they are reaped (batch jobs, test suites).

## gc module debugging

```python
import gc
gc.get_stats()                       # per-generation collection counters
gc.get_objects(generation=None)      # all tracked objects (expensive)
gc.freeze()                          # exclude long-lived startup objects from GC
gc.set_debug(gc.DEBUG_SAVEALL)       # move uncollectables into gc.garbage
gc.collect()                         # returns count of collected cyclic garbage
```

- Frequent gen-2 collections in `get_stats()` hint at churning reference
  cycles — the GC is working overtime to clean up objects that better code
  would never create.
- `gc.garbage` non-empty after `collect()` means cycles with finalizers or
  resurrected objects that Python refused to reap automatically.
- `gc.set_threshold(t0, t1, t2)` can be tuned for allocation-heavy services;
  do it deliberately and re-measure, never as a substitute for fixing leaks.

## pytest memory budgets

Regression-test memory without extra dependencies:

```python
import gc, tracemalloc, pytest

def test_function_memory_ceiling():
    gc.collect()
    tracemalloc.start(10)
    try:
        before = tracemalloc.take_snapshot()
        for _ in range(100):
            function_under_test()
        gc.collect()
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    growth = sum(s.size_diff for s in after.compare_to(before, "lineno")
                 if s.size_diff > 0)
    assert growth < 512 * 1024, f"grew {growth/1024:.0f} KiB"
```

Or with pytest-memray: `@pytest.mark.limit_memory("50 MB")` per test, or
`pytest --memray --memray-leak-detection` for the whole suite.

## Production monitoring snippet

```python
# Periodic background check; alerts when traced memory grows monotonically.
import tracemalloc, gc, logging, asyncio

async def memory_watchdog(threshold_mb=100, interval_s=300, keep=10):
    tracemalloc.start(10)
    snaps = []
    while True:
        gc.collect()
        snaps.append(tracemalloc.take_snapshot())
        del snaps[:-keep]
        if len(snaps) >= 3:
            diffs = [b.compare_to(a, "lineno") for a, b in zip(snaps, snaps[1:])]
            growth = [sum(s.size_diff for s in d if s.size_diff > 0) for d in diffs]
            if all(g > 0 for g in growth) and sum(growth) > threshold_mb * 1024**2:
                logging.warning("Monotonic heap growth: %s",
                                [f"{g/1024**2:.1f}MiB" for g in growth])
        await asyncio.sleep(interval_s)
```
