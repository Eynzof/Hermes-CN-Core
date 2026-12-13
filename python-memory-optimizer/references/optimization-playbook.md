# Memory Allocation Cost Optimization Playbook

Techniques to lower the allocation cost and peak memory of Python programs —
distinct from leak elimination (see `leak-patterns.md`). Measure each change
with `scripts/membench.py` (slope, KiB/iter) and RSS; keep only wins.

## Table of contents

- Rule 0: measure first
- R1. Choose the right data layout (slots, arrays, structs)
- R2. Right-size numeric data (numpy dtypes, array module)
- R3. Streams over materialization (generators, iterators)
- R4. Avoid copies
- R5. Strings and text
- R6. Caches: size, share, or drop
- R7. Reduce per-object overhead in hot classes
- R8. Allocation churn and the free lists
- R9. GC pressure management
- R10. Process-level memory (fork, workers, containers)

## Rule 0: measure first

Never optimize blind. Capture before/after with:

```
python scripts/membench.py "pkg.mod:hot_function" --iterations 300
```

Watch three numbers: growth slope (retention), peak traced memory (high-water
mark), and RSS. An optimization that lowers slope but spikes peak may still
OOM.

## R1. Choose the right data layout

**__slots__** removes the per-instance `__dict__`. On CPython 3.11+ a plain
instance carries ~152-232 bytes of overhead; with `__slots__` a small record
class drops to ~48-64 bytes total. On 1M instances that is tens of MB.

```python
class Point:
    __slots__ = ("x", "y")        # also blocks accidental attribute sprawl
    def __init__(self, x, y):
        self.x, self.y = x, y
```

- Measure: `tracemalloc` shows the `__init__` line shrinking by ~150-200
  bytes per instance.
- Note: classes with `__slots__` cannot gain new attributes later; pick a
  stable schema. Slot access is marginally faster too.
- `@dataclass(slots=True)` gets the same benefit with less boilerplate.

**Flat arrays for homogeneous numeric data**: a `list[float]` costs ~32-40
bytes/element (pointer + float object); `array.array("d", ...)` or
`numpy` stores 8 bytes/element with no per-element object.

**records → tuples / namedtuple / dataclass(slots=True)** depending on need.

**Sparse/large mappings**: dicts that are mostly empty still pay for the hash
table. For sparse integer-keyed data, `dict` → two parallel lists or a
`defaultdict` only where density justifies it.

## R2. Right-size numeric data

- numpy: prefer in-place ops and smaller dtypes (`float32`, `int32`,
  `uint8`, `category` in pandas). `df["x"].astype("float32")` halves columns.
- Watch implicit upcasting: `int` lists → numpy default `int64` on Linux;
  specify `dtype=np.int32` when values allow.
- `array.array` typecodes: `"b"` int8, `"i"` int32, `"q"` int64, `"f"` float32,
  `"d"` float64 — pick the smallest that fits the value range.
- For billions of small fixed records, consider `struct` packing into
  `bytes`/`bytearray`, or serialization formats (`parquet`, `feather`) for
  columnar workloads.

## R3. Streams over materialization

- Replace list-building loops with generator expressions / `yield` pipelines so
  only the working window is resident: `sum(f(x) for x in rows)` not
  `sum([f(x) for x in rows])`.
- Chunked I/O: iterate files and result sets in blocks (pandas `chunksize=`,
  DB cursors with `fetchmany`), process, write, discard.
- Batch with explicit window size `W`: memory ≈ W × per-item cost, decoupled
  from input size. Choose W from the measured per-item cost and your budget.

Caveat: generators trade memory for laziness — a generator retained in a
list/queue (P6 in leak-patterns) converts the win into a leak.

## R4. Avoid copies

- `memoryview` to slice buffers without copying: `mv = memoryview(buf)[10:20]`.
- pandas: set slices with `.loc`, avoid `df.copy()` in loops, prefer
  `Series.to_numpy(copy=False)` views where mutation is not needed.
- Pass iterators/views into constructors instead of lists:
  `set(gen)`, `"".join(chunks)`.
- `del` large intermediates promptly so pymalloc can reuse arenas; in tight
  loops, reuse one preallocated output buffer.
- Beware `*` unpacking of large iterables into call arguments — it
  materializes the whole sequence.

## R5. Strings and text

- CPython interns small identifiers; force-intern repeated heavy keys:
  `sys.intern(s)` for dict keys in hot paths (dedupes the underlying storage).
- Join with `"".join(parts)` (one allocation) instead of `+=` in loops
  (CPython sometimes optimizes `+=`, but `join` is guaranteed linear).
- Choose `bytes`/`bytearray` over hex strings for binary payloads; prefer
  `orjson`/`msgspec` over `json` for (de)serialization at scale — fewer
  intermediate objects.
- Use `array("u")`/`str` appropriately; text in memory is UTF-32-ish per char
  in some builds — measure if you carry huge text corpora.

## R6. Caches: size, share, or drop

Every cache is a potential unbounded leak (see P1/P2). Rules:

- Every cache gets a bound (`maxsize`) or a TTL. No exceptions without a
  written justification.
- Cache expensive-to-compute, cheap-to-store values, not the other way round.
- Share one process-wide cache instead of per-instance duplicates:
  `functools.lru_cache` on module functions, not per-object dicts.
- Use `weakref`-keyed/value caches for owner-scoped data so entries die with
  their owners.

## R7. Reduce per-object overhead in hot classes

Beyond `__slots__`:

- Flyweight/dedup repeated immutable value objects (interning, factories with
  a canonical-instance map).
- Replace class-per-entity with a single class + data rows when instances
  outlive their usefulness (ECS-style).
- If you hold millions of tiny objects and CPython overhead dominates, the
  honest fix is a C-level structure: numpy structured arrays, `polars`,
  `pyarrow` tables, or Cython/compiled record types.

## R8. Allocation churn and the free lists

CPython keeps free lists for ints, floats, tuples, lists — short-lived
allocations of the *same* shape are cheap. Churn becomes expensive when shapes
vary ( arenas fragment ):

- Stabilize allocation shapes in hot loops: same-size tuples, same-dtype
  numpy arrays, reused scratch buffers.
- `gc.disable()` + explicit periodic `gc.collect()` is an option for
  allocation-heavy batch jobs with few cycles — measure first; re-enable for
  correctness-sensitive code.
- In containers, set `PYTHONMALLOC=malloc` + `LD_PRELOAD=libjemalloc.so` (or
  mimalloc) and compare RSS; glibc malloc holds arenas aggressively at small
  allocation rates.

## R9. GC pressure management

- Fewer reference cycles → less cyclic-GC work. Prefer weakrefs for
  back-pointers (P5) and acyclic ownership trees.
- `gc.freeze()` after startup in forking servers (gunicorn/uwsgi/Celery):
  startup objects move out of GC tracking, shrinking gen-0/1/2 scans and
  improving copy-on-write sharing. Call before the first fork.
- Tune thresholds only with data: `gc.set_threshold(50000, 10, 10)` style
  changes trade CPU for latency; re-run the benchmark after any change.

## R10. Process-level memory (fork, workers, containers)

- Preload app + big read-only data before forking workers so pages are shared
  copy-on-write; avoid writing to module globals after fork (each write
  privatizes the page).
- Bound worker lifetime: recycle gunicorn/uvicorn/Celery workers after N
  requests to cap fragmentation creep; pair with graceful drain.
- Containers: set requests/limits from measured steady-state RSS + headroom,
  not from tracemalloc. `MALLOC_ARENA_MAX=2` (glibc) often stabilizes RSS in
  small containers. Remember `ru_maxrss` peaks: size to peak, not average.
- Check children: `resource.getrusage(RUSAGE_CHILDREN)` after workers are
  reaped to attribute memory of subprocess pipelines.
