# Python Memory Leak Pattern Catalog

Each pattern: symptom → detection → fix → verification. Pair with
`references/toolkit.md` for tool syntax and `scripts/membench.py` /
`scripts/leak_hunt.py` for reproduction.

## Table of contents

- P1. Unbounded caches and module-level registries
- P2. Unbounded functools.lru_cache
- P3. Event listeners / observers never unregistered
- P4. Closures and callbacks capturing large objects
- P5. Reference cycles (and the __del__ trap)
- P6. Async tasks and futures never awaited/cancelled
- P7. Thread-locals and thread pools
- P8. Pandas / numpy retention patterns
- P9. C-extension / native memory growth
- P10. ORM and web-framework retention (Django/Flask/FastAPI)
- P11. Logging and exception traceback retention
- P12. Retained bytecode/debug state

## P1. Unbounded caches and module-level registries

Symptom: `dict`/`list` dominates tracemalloc growth; a site in application
code appears every round.

```python
# Leaky
_results = {}
def compute(key):
    if key not in _results:
        _results[key] = expensive(key)
    return _results[key]
```

Fix — bound the cache, or make it weak so entries die with their owners:

```python
from functools import lru_cache
from weakref import WeakValueDictionary

@lru_cache(maxsize=10_000)          # hard bound + LRU eviction
def compute(key): ...

_seen: "WeakValueDictionary" = WeakValueDictionary()   # values not retained
```

Verify: `membench.py` slope drops to ~0; cache hit ratio stays acceptable.

## P2. Unbounded functools.lru_cache

`@lru_cache()` without `maxsize` on a function of many distinct arguments
(e.g. keyed by IDs, timestamps, per-request objects) is a slow leak.

Fix: set `maxsize`, or key on normalized/cheap arguments. For per-instance
methods, cache on the instance so the entry dies with the object, or use
`weakref` finalizers to evict.

## P3. Event listeners / observers never unregistered

Symptom: object counts of your listener classes grow monotonically; backref
graph shows chains into a subscriber list or a signals registry.

```python
# Leaky: publisher keeps strong refs to bound methods of dead subscribers
publisher.subscribe(obj.on_event)
```

Fix: unsubscribe deterministically (`try/finally`, context manager), or hold
subscribers weakly:

```python
import weakref
publisher.subscribe(weakref.WeakMethod(obj.on_event), weak=...)
# or a custom WeakSet-based dispatcher
```

Verify: `leak_hunt.py` per-round growth stops after the fix; `objgraph`
counts of the listener type stay flat.

## P4. Closures and callbacks capturing large objects

A closure captures everything in its defining scope by reference. Storing the
closure (scheduler, job queue, GUI callback) pins the whole frame:

```python
# Leaky: big_data stays alive as long as the callback is queued
def enqueue_processor(queue, big_data):
    queue.put(lambda: process(big_data))   # captures big_data
```

Fix: capture only what is needed, or wrap in a weak structure:

```python
queue.put(lambda d=big_data[:100]: process(d))   # explicit minimal capture
# or process eagerly and enqueue a small result handle
```

Detection: tracemalloc site is a `lambda`/comprehension line; objgraph
backrefs pass through a `cell` (closure cell) object.

## P5. Reference cycles (and the __del__ trap)

Two objects referencing each other are collected eventually by the cyclic GC —
but collection is delayed, gen-2 churn increases, and cycles containing
`__del__` finalizers historically became uncollectable (fixed by PEP 442 for
most cases; finalizer exceptions and resurrection can still defeat it).

```python
# Unnecessary cycle: child back-pointer
class Node:
    def __init__(self, parent=None):
        self.parent = parent
        self.children = []
```

Fix options, in order of preference:

1. Remove the back-reference; pass context as a method argument.
2. Use `weakref.ref` for the back-pointer: `self.parent = weakref.ref(parent)`.
3. Provide an explicit `close()`/`.dispose()` that breaks links, called from
   `try/finally`.
4. Avoid `__del__` for resource cleanup; use context managers and
   `weakref.finalize` (which is cycle-safe).

Verify: `gc.get_stats()` gen-2 collection counts stop climbing;
`gc.collect()` before/after the workload returns ~0.

## P6. Async tasks and futures never awaited/cancelled

Symptom: `Task`/`Future` counts grow in an asyncio service; tasks pinned by
pending callbacks or by being stored in a set "to check later".

```python
# Leaky fire-and-forget with strong refs held
self._background.add(asyncio.create_task(coro()))
# never awaited, never removed
```

Fix: keep the task but ensure completion removes it:

```python
task = asyncio.create_task(coro())
self._background.add(task)
task.add_done_callback(self._background.discard)
```

Also audit: exceptions stored on never-retrieved futures (retained tracebacks
pin every frame's locals — see P11), semaphore/queue backlogs, and `asyncio`
event loops recreated per request.

## P7. Thread-locals and thread pools

`threading.local()` values survive across pooled-thread reuse: a worker that
runs `task()` then another tenant's `task()` keeps the first tenant's data.
Symptom: RSS grows with worker count × tenant data; tracemalloc points at
`threading.local` assignment lines.

Fix: clear locals at task end (`try/finally`), or scope data with
`contextvars` and explicit reset. Prefer `concurrent.futures` pools with
worker recycling (`max_tasks_per_child` semantics where available).

## P8. Pandas / numpy retention patterns

- Chained assignment `df[cond]["col"] = v` creates intermediate copies; use
  `.loc[cond, "col"]`.
- `pd.concat` in a loop is quadratic and retains intermediates; accumulate in a
  list and concat once, or preallocate.
- DataFrame fragmentation from repeated column insertion inflates memory far
  beyond `.memory_usage()` — call `df.copy()` after heavy mutation, or build
  the frame once.
- Groupby objects, `.iterrows()`, and `df.apply` boxing create per-row Python
  objects at scale.
- numpy: temporaries in expressions (`a + b + c` allocates twice); use
  in-place ops (`+=`, `np.multiply(..., out=)`) or `numexpr`.
- tracemalloc under-reports all of these (native buffers); judge by RSS and
  memray, not traced bytes.

## P9. C-extension / native memory growth

Symptom (the classic): tracemalloc/object counts flat, RSS climbs for hours
until OOM. Cause: native libraries (custom `.so`, lxml, Pillow, PyTorch CPU
tensors, database drivers) allocating with malloc, or pymalloc arenas/mmap
never returned to the OS.

Diagnosis:

1. Confirm divergence: `membench.py` prints the RSS-vs-traced warning, or
   compare `psutil` RSS against `tracemalloc.get_traced_memory()`.
2. `memray run --native app.py` + `memray flamegraph` → find the allocating
   native frame.
3. Check for arena retention: even pure-Python programs can hold RSS due to
   pymalloc arenas. Compare glibc malloc tunables (`MALLOC_TRIM_THRESHOLD_`,
   `MALLOC_MMAP_THRESHOLD_`) in containerized deployments; test with
   `PYTHONMALLOC=malloc` + `jemalloc`/`mimalloc` via `LD_PRELOAD` to see if
   RSS behavior changes.

Fix: patch the offending library call (close handles, free buffers,
`.detach()`/`.release()` where APIs provide them), or move the hot native
allocation into a long-lived bounded buffer pool.

## P10. ORM and web-framework retention

- Django: `QuerySet` cached on class attributes or module globals; per-request
  caches on `self` of a singleton-ish class; signals connected with strong refs
  (same as P3); `request` objects pinned by middleware that stores them for
  "async logging".
- Flask/FastAPI: `g`/app context objects stored on app extensions;
  background tasks created in request handlers without done-callbacks (P6);
  `lru_cache` keyed by request objects (P2).
- Template engines: per-request render contexts accumulated in module-level
  registries.

Detection in tests: run the same endpoint/view twice and diff `asizeof` of the
app state, or snapshot tracemalloc in a middleware bracket.

## P11. Logging and exception traceback retention

Tracebacks hold references to every frame's local variables — including the
large objects involved when the exception fired. Retaining exceptions (custom
error queues, retry buffers, `logger` extra payloads, test failure captures)
pins all of it.

Fix: log derived data (`str(exc)`, `exc_info` rendered once) instead of the
exception object; clear retry queues; in tests, cap `sys.last_value` retention.

## P12. Retained bytecode/debug state

Long-running processes accumulate: imported modules (by design), but also
`@profile` leftovers, `sys.settrace` hooks, doctest state, IPython history
references in embedded shells, and `linecache` caches. Small individually,
they show up as persistent `code`/`dict` growth in objgraph. Audit with
`objgraph.show_growth()` and remove debug instrumentation from production.
