# Performance notes

## 2026-12-16 — lazy model runtime and idle release of the CLIP session

### Changes (visual.py)

1. **`onnxruntime` is no longer imported at startup.** `visual.py` only checks that the package is
   installed (`importlib.util.find_spec`) and imports it the first time an image actually needs a
   vector (`_session()`). Ranking with vectors that are already in the database only needs numpy, so
   a typical start (no new pins waiting for a vector) never loads the runtime at all.
   If the import fails later (for example the old `msvcp140.dll` problem described in `setup.py`),
   `visual.ENABLED` turns `False` and `visual.ERROR` gets the message: the same tag-only fallback
   as a failed import at startup used to give. Until that first attempt, the startup line and
   `/api/profile` report visual learning as on. Ranking with the stored vectors keeps working.
2. **The CLIP session is released after 10 minutes without embedding** (`IDLE_RELEASE = 600`).
   The next batch recreates it (about 1 s here). The vectors are the same after recreation (max
   abs diff 0.0 in the check below). A `run()` already in progress keeps its own reference, so the
   release is safe while it runs.

### Results

Windows 11, Python 3.12.10, onnxruntime 1.32.0, numpy 2.5.5, Pillow 13.0.0. Other heavy jobs were
running on the machine at the same time, so the timings are noisy. A and B runs were interleaved,
9 runs each, and the table gives the median. Memory figures are very stable (±0.5 MB).

| Metric | Before | After |
|---|---|---|
| `import server` wall time (median of 9) | 959 ms | 592 ms |
| `import server` working set | 57.6 MB | 35.0 MB |
| `import visual` wall time (median of 9) | 492 ms | 362 ms |
| `import visual` working set | 54.5 MB | 31.9 MB |
| Working set while the CLIP session is loaded (after embedding 8 images) | 210 MB | 210 MB |
| Working set after 10 idle minutes (test used 2 s) | 210 MB (kept forever) | 99 MB |
| Private bytes after 10 idle minutes (test used 2 s) | 556 MB | 430 MB |

### Method

The scripts lived in the session scratchpad. They are described here so the runs can be repeated:

- Import cost: a fresh `python` process per run that measures `time.perf_counter()` around
  `import server` (with `PINLOCAL_DATA` pointing at a copy of `data/`) or `import visual`. It then
  reads the process working set and private bytes with `GetProcessMemoryInfo` (ctypes, psapi).
  "Before" used `git show HEAD:visual.py`, and "after" used the working-tree file. Both used the
  same `server.py`, `net.py`, `pinterest.py` and `reddit.py`.
- Idle release: `visual.embed()` on 8 real images from `data/colecoes`, then memory, then a
  wait longer than `IDLE_RELEASE` (patched to 2 s), `gc.collect()`, memory again, and a second
  `embed()` whose vectors are compared with the first ones. Repeated 5 times with identical results.
- `python test_algorithm.py`: all tests pass, plus two new ones. The first checks that
  `onnxruntime` is not imported by `import server`. The second checks that a failing runtime
  import falls back to tag-only mode.
- Smoke test: `server.py --no-browser` on a copy of the data. `/api/profile` reports visual
  learning enabled with 18055 stored vectors.

### Profiled but not changed

- **The real hot path is in `server.py`, which had uncommitted user changes, so it was left alone.**
  cProfile of `build_feed(30)` on a copy of the real database (19.5k pins, 18k vectors, 1.2k
  positive and 1.25k negative vectors) with network calls stubbed out took 7–14 s wall time:
  - `Dedup.is_dup`: 24k calls, ~1.9M Python-level `bit_count` hamming comparisons, ~2.2–6.6 s.
    A numpy XOR/popcount over a `uint64` array of the hashes would make this vectorised.
  - `sqlite3` `execute`: ~4.7 s across 155 calls, partly `UPDATE pins SET shown=1` one row at a time.
  - `taste_rows` (~3 s) and `ai_check`/`ai_model` (~3.3–3.7 s).
  - `_taste_key` recomputation (~3.8 s cumulative).
  The ranking math in `visual.py` (`cluster_interests`, `multi_visual_scores`) took only about
  0.06 s each. `from_blob` took 0.24 s over 33k calls. They were not worth touching.
- `net.py` is slow on purpose: per-host pacing, quotas and a circuit breaker keep Pinterest and
  Reddit from blocking the IP. Its connection pool and response cache are already bounded. Its
  concurrency was not raised.
- Turning off the ONNX CPU memory arena (`enable_cpu_mem_arena=False`) saved about 20 MB of
  working set. Its effect on inference time could not be told apart from the noise on this busy
  machine, so it was not changed.
- Static assets total 56 KB (`app.js` 38 KB, `style.css` 14 KB) and are served locally. Minifying
  them would save almost nothing.
- About 375 MB of private bytes is committed as soon as numpy is imported (thread buffers). It is
  not part of the working set, so it was left alone.
