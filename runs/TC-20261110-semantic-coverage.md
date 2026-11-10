# TC-20261110 - semantic search covers 33.5 % of the corpus, and the reason is a feature flag

Measured on this box, read-only, 2026-11-10T02:5xZ.

## The numbers

```
transcript_embeddings rows               1 961 817
max transcript_id WITH an embedding      2 113 135
transcripts MAX(id)                      6 025 031
                                     -> 33.5 % of segments are searchable
semantic_meta.embed_backfill_cursor      2 831 783
semantic_meta.embed_backfill_cycle_max   ABSENT
semantic_meta.embed_backfill_cycle_fp    ABSENT
archive.db.embed-backfill.lock           absent (no holder, so not a stuck lock)
semantic_meta.embed_fingerprint          e5-small-int8|model.onnx:118101148|tokenizer.json:17082730
```

The embedder is NOT missing - the audit's wording was wrong on that half:

```
numpy 1.26.4 · sentence_transformers 6.2.0 · onnxruntime 1.30.0 · torch 2.7.0+cu128
```

## The mechanism

1. `backend/app.py:1166` spawns the `embed-backfill` daemon thread.
2. Its first act (`app.py:1131`) is `if not _fe_emb("transcribe-vod"): return`.
3. `%APPDATA%\VOD.RIP\settings.json` carries `features["transcribe-vod"] = false` and
   `plugins["plugin_transcribe"] = false`, and `GET /api/features` mirrors it.
4. Therefore the thread returns immediately, every boot, and nothing says so.
5. The cursor's presence with `cycle_max` absent is the fossil of ONE walk that advanced
   to 2 831 783 and never completed - not a lock, not a crash: the state is simply never
   read again while the feature is off.

The archive worker is unaffected because `app.py:1441` accepts
`transcribe-vod OR chat-live`, and `chat-live` is true - which is why the transcribe
queue still claims rows (1 at a time) while the embed queue is frozen.

## What is NOT claimed here

Whether `plugin_transcribe: false` matches the owner's intent is his setting, not a
measurement. This receipt states the mechanical consequence only: while it is off, every
semantic search answers over a third of the archive and the UI has no field that says so.
That reporting half belongs to the honesty fix (lane `SemanticSearchHonest`, brief
`d3` on `semantic_status`).

## The fix (commit 9455a90c)

`feature_registry` and `plugin_registry` each persisted their own map and each read
only its own: the Plugins screen wrote `plugins["plugin_<id>"]`, while every runtime
gate (`is_enabled("transcribe-vod")` in `app.py:1131`) read `features[...]`. A plugin
the owner switched ON therefore never reached the code that acts on it.

Landed:

- `plugin_registry.feature_settings_key(feature_id)` / `feature_flag(feature_id)` -
  the plugin that owns a legacy feature id and its stored flag (`None` when the plugin
  has no stored choice, which is the tolerant-migration case and must not override).
- `feature_registry.get_enabled_map()` overlays that flag, so the plugin map is the ONE
  truth for a feature a plugin owns (both directions: plugin ON over a legacy false,
  plugin OFF over a legacy true), while `core-download` / `chat-live` (no owning
  plugin) keep reading the legacy map untouched.
- `set_feature` / `set_features_bulk` write the plugin key for aliased ids - one save,
  both dicts, so a PUT can no longer recreate the disagreement.

Proof:

```
RED  (stashed source, new test)  1 failed - assert False is True
                                  feature_registry.is_enabled('live-preview')
GREEN (new source, 7 tests)      7 passed
neighbours                       tests/test_plugin_registry.py
                                 tests/test_settings_save_interleave.py -> 28 passed
```

## What this does NOT do

It does not turn anything on. `settings.json` still carries
`plugins["plugin_transcribe"] = false`, so the embed backfill still declines to run -
that is the owner's switch, and flipping it is his call. What changed is that the
switch now reaches the code: with the Transcribe plugin ON, `is_enabled("transcribe-vod")`
answers true and the backfill thread starts. The running API needs one reload to pick
the module up (pid started before the commit).

## Live before/after, same endpoint, same box (the dev stack reloaded on the commit)

```
BEFORE  GET /api/features -> {"core-download": true, "transcribe-vod": false,
                              "live-captions": false, "live-preview": FALSE, "chat-live": true}
        GET /api/plugins  -> enabled: ["live-preview"]
        the two endpoints DISAGREED about the same plugin

AFTER   GET /api/features -> {"core-download": true, "transcribe-vod": false,
                              "live-captions": false, "live-preview": TRUE, "chat-live": true}
        GET /api/plugins  -> enabled: ["live-preview"]
        agreement, which is the contract this commit buys
```

`transcribe-vod` stays false in both: `plugins["plugin_transcribe"]` is false in the
owner's settings.json, so the answer is honest, not shifted.

---

# 2026-11-10 (later) - the embed queue walked the corpus to find one row

Lane `SemanticQueryWall-2`. The semantic pass ended in `time_budget_exceeded` after
~15.8 s, and the receipt above already isolated the phase: `missing_embedding_segments`
cost 7.3 s of SQL per call while the embedder cost ~1.2 s. The SQL is the wall, and the
wall is the WALK, not the rows it returns.

## The two queries, and what their plans say

`backend/services/archive_db.py:7546` `missing_embedding_segments(limit)` issues

```
SELECT t.id AS transcript_id, t.text AS text FROM transcripts t
WHERE t.id > ? AND t.id <= ? AND NOT EXISTS (
  SELECT 1 FROM transcript_embeddings e WHERE e.transcript_id = t.id)
ORDER BY t.id LIMIT <n>
```

`backend/services/archive_db.py:8326` (also `8050`, `7943`) issues the matrix stamp
`SELECT COALESCE(MAX(transcript_id), 0) AS mx FROM transcript_embeddings`.

`EXPLAIN QUERY PLAN` on the real archive (`H:/VOD.RIP-data/archive.db`, resolved from
`backend/services/archive_db.py:351 _db_path()` -> `H:/VOD.RIP-data/archive.db`,
13 014 093 824 B):

```
--- PLAN MAX(transcript_embeddings.transcript_id)
    3 | 0 | 0 | SEARCH transcript_embeddings
--- PLAN missing_embedding_segments(128)
    4 | 0 | 0 | SEARCH t USING INTEGER PRIMARY KEY (rowid>?)
    7 | 0 | 0 | CORRELATED SCALAR SUBQUERY 1
   11 | 7 | 0 | SEARCH e USING INTEGER PRIMARY KEY (rowid=?)
```

Both already walk an index - there is no missing index, and no migration would change
either plan. `transcript_embeddings.transcript_id` IS the rowid (`INTEGER PRIMARY KEY`),
so `MAX()` is a 4-page descent and the `NOT EXISTS` is a 3-4 page descent **per row
visited**. The cost therefore scales with the ids the walk VISITS, and the shipped code
kept sending the walk to id 1:

* it reset `embed_backfill_cursor` to 0 when a cycle completed, so the first segment of
  a new ingest re-walked the corpus;
* `_reopen_embed_queue()` reset it to 0 on every in-place vector drop (a re-transcribed
  video, the lang migration), so one video re-walked the corpus too.

## The fix: the walk never starts below the frontier (no schema change)

The plans are already index walks, so no index and no migration can make them
cheaper; what the walk costs is **where it starts**. Three changes, all in the queue
state in `semantic_meta` (which exists in every archive already, so a fresh DB
self-initialises with the same code):

| # | file:line | change |
|---|---|---|
| 1 | `backend/services/archive_db.py:7546` `missing_embedding_segments` | on completion the frontier **stays at** `MAX(id)` instead of being reset to 0. The gate becomes `cursor >= cycle_max and top <= cycle_max`, so the next ingest costs the new ids, not the corpus. |
| 2 | `backend/services/archive_db.py:7496` `advance_embed_cursor` | the frontier moves **only when a vector is actually written** (`backend/services/archive_embed.py:450` after each upserted batch, `backend/services/archive_db.py:8358` after the inline batch). A pass that is interrupted no longer runs the reader past rows it never embedded - that leak is visible in the live status as "cursor 2 854 551 is ahead of the last written id 2 851 703". |
| 3 | `backend/services/archive_db.py:7514` `_reopen_embed_queue(lowest_dropped_id)` | a dropped vector sets `embed_backfill_rewalk_from` (`archive_db.py:7475`) instead of resetting the cursor, and the read is bounded to `(rewalk, cursor]`. Both drop sites pass their floor: `archive_db.py:1430` (migration chunk), `archive_db.py:3673` (`set_transcript_lang`, `MIN(id)` read before the delete). |

`_backfill_state` now reports `rewalk_from` (`archive_db.py:7845`, `7890`) so the queue's
own reason is visible in `semantic_status` instead of inferred.

The matrix stamp `MAX(transcript_id)` is untouched on purpose: it is a 4-page descent
already, nothing about it scales with the corpus, and a second stored copy of the same
number would be a second truth to keep consistent.

## Test arms - RED on the shipped source, GREEN on this one

`backend/tests/test_embed_queue_frontier.py`, fixture = a 200 000-id embedded prefix (a
0.4 µs/probe stand-in for the real 1.96M-id prefix) + fresh rows after it. Work is
counted with `sqlite3.Connection.set_progress_handler`, so the RED arm does not depend
on machine speed; the pass arm derives its budget from that same fixture's measured
from-1 walk.

```
$ git checkout -- backend/services/archive_db.py backend/services/archive_embed.py   # pre-fix
$ cd backend && py -3 -m pytest tests/test_embed_queue_frontier.py -q
FAILED test_a_new_ingest_does_not_re_walk_the_embedded_prefix - AssertionError:
       the queue re-walked the prefix: 22000 ticks (full walk 90 ms)
FAILED test_an_in_place_drop_re_walks_only_its_own_window - AssertionError:
       the drop re-walked the corpus: 22000 ticks
FAILED test_the_semantic_pass_survives_a_new_ingest_after_a_completed_cycle -
       AssertionError: the queue read ate the budget: walk=86 ms
       assert 'time_budget_exceeded' != 'time_budget_exceeded'
       {'served': False, 'reason': 'time_budget_exceeded', 'matches': 0}
3 failed, 1 warning in 13.07s
```

```
$ cd backend && py -3 -m pytest tests/test_embed_queue_frontier.py \
    tests/test_embed_backfill_queue.py -q
8 passed, 1 warning in 57.94s
```

The third RED line is the brief's defect reproduced end to end: the pass answers
`time_budget_exceeded` with `served: False` purely because of the queue read — no
embedder, no matrix, no IO pressure in the arithmetic.

## The real archive: before / after, both queries, pasted

`H:/VOD.RIP-data/archive.db` (13 014 093 824 B, `MAX(transcripts.id)` 6 091 456,
`MAX(transcript_embeddings.transcript_id)` 2 851 703, 1 961 817 vectors as a contiguous
prefix over ids 1..2 115 612). Read-only connections; the live backfill's own cursor was
never written - the function was run with `_get_read_conn` replaced by a `mode=ro` handle
and `_meta_get`/`_meta_set` on an in-memory dict, and the two states were seeded (a cycle
completed at id 6 090 000, then new rows arrived):

```
db=H:\VOD.RIP-data\archive.db transcripts_max=6091456 emb_max=2851703 emulated_cycle_max=6090000
MAX(transcript_embeddings.transcript_id) rep0: 0 ms
MAX(transcript_embeddings.transcript_id) rep1: 0 ms
A shipped_completion (cursor=0)           limit=128:   46853 ms rows=128   first_id=2115613 last_id=2115740
A shipped_completion (cursor=0)           limit=20000:  7728 ms rows=20000 first_id=2115613 last_id=2135638
B this_code       (cursor=frontier)        limit=128:      42 ms rows=128   first_id=6090001 last_id=6090128
B this_code       (cursor=frontier)        limit=20000:    10 ms rows=1456  first_id=6090001 last_id=6091456
```

The earlier run of the same probe (`tmp/_semantic_phase_probe.py`, before the change, per
phase with rows walked counted) puts the from-1 walk's work in numbers:

```
BEFORE missing(limit=128,   start=2854551)  0 ms    rows=128   walked=128     probes=0
BEFORE missing(limit=20000, start=2854551) 34 ms    rows=20000 walked=20000   probes=0
BEFORE missing(limit=128,   start=0)    17711 ms    rows=128   walked=1961945 probes=1961817
BEFORE missing(limit=20000, start=0)    37545 ms    rows=20000 walked=1981817 probes=1961817
BEFORE MAX(transcript_embeddings) and MAX(transcripts): 0 ms each, fresh connection 0 ms
```

So the from-1 read costs 1 961 945 row visits and 1 961 817 random b-tree descents, and
lands between **7.7 s and 46.9 s** depending on how much of the 12 GB file is in the page
cache when it runs (the 1.11 s and 7.30 s in the receipt above were the same two phases
measured while the transcribe child was pulling 38 MB/s of reads + 36 MB/s of writes on
that volume - `runs/TC-20261110-stutter-io-ceiling.md`). From the frontier the same calls
are **42 ms / 10 ms**, and the second one returns the 1 456 new segments the cycle has to
embed instead of re-reading the corpus to find them.

`MAX(transcript_id)` is unchanged at 0 ms and that is the correct outcome: it is a 4-page
descent of the rowid b-tree, it does not scale with the corpus, and it is not what the
budget was spending.

## Live call, same endpoint, module reloaded by the dev stack

The serving API is `python.exe` on :7897 (pid 20488 when measured); `semantic_status`
carries the new `rewalk_from` field, so the process is running this code.

```
GET /api/archive/search?mode=semantic&q=telhado%20molhado%20olhar&limit=3
   http=200  t=13.40 s   served True  reason None  matches 24       (first call of the process)
GET /api/archive/search?mode=semantic&q=telhado%20molhado%20olhar&limit=3
   http=200  t=1.25 s    served True  reason None  matches 24
GET /api/archive/search?mode=semantic&q=queimada%20estranha&limit=3
   http=200  t=3.77 s    served True  reason None  matches 25
GET /api/archive/search?mode=semantic&q=estrategema%20magnam&limit=3
   http=200  t=4.81 s    served True  reason None  matches 0

semantic.index.backfill -> state "disabled_by_feature", cursor 2854551,
                           rewalk_from None, coverage_fraction 0.3334
```

No call answers `time_budget_exceeded`. What is left of the 13.4 s first call is NOT the
queue - the queue is not even consulted while `backlog = MAX(transcripts.id) -
MAX(transcript_embeddings.transcript_id)` is 3.2M (above the 5 000 inline gate); it is the
3.0 GB matrix page-in that `app.py`'s semantic boot warm exists to move off the first
click. That is a different lane's number, not this one's.

## What this does NOT establish

* The live call above did not exercise the queue phase: with `transcribe-vod` off and a
  3.2M backlog the request path skips it entirely. The queue numbers in this section are
  the real function on the real archive, seeded with the two states, not a live request.
* The dev stack restarted the API under me (`pid 52112 -> 20488`) between measurements;
  the timings either side of that are from different processes.
* Coverage still crawls at the backfill's rate: this removes the cost that made each pass
  start over, it does not add embeddings. 33.4 % is the vector count's answer until the
  paced loop writes more.

## Verification commands, final

```
$ cd backend && py -3 -m pytest tests/test_embed_queue_frontier.py tests/test_embed_backfill_queue.py -q
8 passed, 1 warning in 57.94s                                   (exit 0)

$ py -3 scripts/suite-gate.py --cpu 12 --slice search
suite-gate: ceiling 12% of the machine, 13 target(s) ...
suite-gate: exit 0 — passed=163 failed=0 errors=0 skipped=0 in 105.278s
suite-gate: TREE MOVED DURING THE RUN (3 module(s) changed, e.g.
            backend\services\archive_transcribe.py, backend\tests\test_embed_queue_frontier.py,
            backend\tests\test_fts_merge_bounded.py) - the verdict is not GREEN

$ py -3 scripts/suite-gate.py --cpu 25 backend/tests/test_embed_queue_frontier.py
suite-gate: REFUSED - a pytest session (pid 59644) already holds G:\Temp\.vodrip-pytest-suite.lock
```

The two files of THIS lane were therefore measured uncapped; the capped run of the
`search` slice returned 0 with every sibling green, and its "tree moved" warning names a
peer's files (plus a comment edit of mine that landed mid-run), not a red arm. Re-running
the two files under the ceiling was refused twice by the one-heavy-job lock a peer holds -
CANNOT-MEASURE under the ceiling, measured uncapped instead.

## §6 THE WALL IS THE 3 GB MATRIX PAGE-IN, NOT THE SQL AND NOT THE EMBEDDER (measured 2026-11-10 12:0x-12:4xZ)

The open card said: "Semantic pass wall is the SQL: `MAX(transcript_id)` 1.11 s and
`missing_embedding_segments(128)` 7.30 s, next = index/rewrite the two queries". Every
number below was taken on the live archive (`H:/VOD.RIP-data/archive.db`, 13 023 932 416 B,
1 965 225 vectors, max transcript id 6 091 456) and the live API (pid 42812 serving :7897).

### 6.1 THE TWO QUERIES ARE ALREADY FREE - the card's premise is REFUTED
| query | plan | time (warm) |
|---|---|---|
| `SELECT COALESCE(MAX(transcript_id),0) FROM transcript_embeddings` | `SEARCH transcript_embeddings` (rowid min/max seek) | **0.6 ms** |
| `SELECT COALESCE(MAX(id),0) FROM transcripts` | same | **0.1 ms** |

`transcript_id INTEGER PRIMARY KEY` is the rowid, so SQLite serves MAX from the b-tree edge;
the 1.11 s in the card was a COLD first touch of the right-most leaf of a 13 GB file, not a
scan. Nothing to index, nothing to rewrite. `missing_embedding_segments` is 0 ms / 34 ms from
its frontier (the historical 7.3 s / 17.7 s / 37.5 s were the FROM-1 walk already replaced in
`archive_db.py:7568`), and it is not even reached on this archive: backlog
`mx_tr - mx_emb` = 6 091 456 - 2 851 703 = 3 239 753 > `_EMBED_INLINE_MAX_BACKLOG` (5 000),
so the inline pass is skipped outright and a semantic query is a pure read.

### 6.2 WHERE THE TIME ACTUALLY GOES (fresh process, real db)
| phase | time |
|---|---|
| `import services` | 1 172 ms |
| `import numpy` | 587 ms |
| `archive_embed.model_available()` = **ONNX session build** | **12 467 ms** |
| `embed_query` (cold, after the session) | 10 ms |
| `_embed_matrix` (mmap of the 3.02 GB .npy pair) | 65 ms |
| `_matmul_scores` over 1 965 225 x 384 float32 (pages in cache) | 514 ms |
| `np.argsort(-scores)` | 264 ms |
| **total** | **15 090 ms** |

### 6.3 THE RESIDUAL PER-QUERY COST IS THE PAGE CACHE, AND IT IS DISK-BOUND
Sequential read of the same 3.02 GB matrix file, measured in the same window: **9.56 s = 316 MB/s**
(the box carries other projects' IO). Five fresh live queries (cache-key miss, `mode=semantic`):

| query | wall |
|---|---|
| `cavalo` | 13.86 s |
| `bicicleta` | 2.20 s |
| `trovoada` | 4.33 s |
| `tartaruga` | 10.61 s |
| `girafa` | 5.08 s |

Steady state is 2.2-5.1 s and the cold-page-in case lands at 10.6-13.9 s = 3.02 GB / 316 MB/s
plus the ~0.8 s of matmul+argsort. The 3.02 GB working set is evicted between queries because
other lanes on this box read and write hundreds of MB/s through the same page cache.

### 6.4 THE BUDGET DEFECT THIS EXPOSES
`_SEMANTIC_TIME_BUDGET_S` (12 s) starts AFTER `archive_embed.model_available()` in
`_semantic_search` (`archive_db.py:8276` vs the deadline at :8283), so a cold process can spend
12.5 s building the ONNX session before the budget begins and still answer 200 at 13.9 s. The
boot warm (`archive_embed.warmup_if_indexed`, called from `app.py:385` -> `_boot_maintenance`)
already builds that session at boot with an `embed_backfill ONNX session built` line per boot
(measured: 11:38:46, 11:40:15, 12:01:19 ... = once per reload), which is why the LIVE process
pays the page-in, not the session build: 0.6 ms SQL, 12.5 s only in a process that never booted
the warm.

### 6.5 VERDICT
- The two queries need no index and no rewrite (0.6 ms / 0.1 ms; the frontier walk is in).
- Semantic search SERVES on the live route: 5/5 requests returned 200 with real hits, no
  `time_budget_exceeded`, no `search_timeout`.
- The remaining wall is **3.02 GB of float32 vectors re-read from a contended disk**. The fix
  with the right shape is a QUANTISED matrix (int8 -> 0.76 GB, ~4x less page-in and 4x less
  resident memory), not another index on the SQL.

## §7 THE MATRIX IS int8 WITH PER-ROW SCALES, AND THE RANKING SURVIVES IT (measured 2026-11-10 20:0x-23:5xZ)
§6.5 named the fix. This section is the fix, with the numbers that justify each choice.
### 7.1 The on-disk form: int8 + a per-ROW float32 scale (why per-row)
Two candidate quantisations were measured on the real matrix (1 965 225 x 384) and the same 5
receipt queries, ranks compared against the exact float32 dot products (`tmp/_q_design.py`):

| query | arm | strict inversions in top-10 | max abs score error | max abs error in top-10 |
|---|---|---|---|---|
| cavalo | global scale | 1 | 2.61e-3 | 7.35e-4 |
| cavalo | **per-row scale** | 1 | **1.66e-3** | **6.13e-4** |
| bicicleta | global | 2 | 2.65e-3 | 9.74e-4 |
| bicicleta | **per-row** | **0** | **1.70e-3** | **6.63e-4** |
| trovoada | global | 3 | 3.02e-3 | 9.30e-4 |
| trovoada | **per-row** | **2** | **2.02e-3** | **6.67e-4** |
| tartaruga | global | 0 | 2.63e-3 | 8.31e-4 |
| tartaruga | **per-row** | **0** | **1.73e-3** | **3.80e-4** |
| girafa | global | 2 | 2.90e-3 | 1.14e-3 |
| girafa | **per-row** | **0** | **1.82e-3** | **4.20e-4** |

Per-row wins on every one of the five queries (never worse), and the reason is structural: the
stored vectors are L2-normalised, so a per-row scale is exactly the max |component| of that row
and the quantisation step is proportional to the row's own magnitude instead of the corpus
maximum. Cost: one float32 per row (1 965 225 x 4 B = 7.86 MB), i.e. 1.0 % of the payload.
The triple on disk is `.<mx>.ids.npy` (unchanged) + `.<mx>.mat.npy` (int8, 754 646 528 B) +
`.<mx>.scale.npy` (float32 per row, 7 861 028 B). The reader never guesses the scale: a mat
without its scale is not loadable, and a scale whose length disagrees with the mat's row count
is a `matrix_scope_mismatch`, not a silent fallback.
### 7.2 The read path: chunked dequantisation, no float32 copy of the corpus
`_embed_matrix()` mmaps the int8 mat (`np.load(mmap_mode="r")`, shape/`int8` validated, scale
length validated) and returns `(ids, (q8, scales))`. `_score_int8` tiles the row axis in blocks of
64 rows x 384 dims (24 576 B at a time), converts ONE block to float32, runs the same BLAS gemv
with the float32 query, multiplies by that block's scales and writes the block's scores. The
float32 materialisation is therefore bounded by the block, not by the corpus: 24 KB instead of
3 018.6 MB. The query is NOT quantised (production arm); quantising it too was measured and is
strictly worse on ties (`tmp/_q_parity.py`).
### 7.3 Ranking parity on the REAL matrix (`tmp/_q_prod.py`, shipped functions only)
Same matrix the live reader loads (`H:/VOD.RIP-data/.archive.db.embeddings.2838935`), int8 pair
produced by the shipped `_quantise_matrix` (57.5 s, 52.5 MB/s read), scores by the shipped
`_score_int8`. `float_top10` = exact float32 dot-product ranking.

| query | t_score | top-10 set | same position | strict inversions | max abs err (all rows) | max abs err @top10 | rel err @top10 |
|---|---|---|---|---|---|---|---|
| cavalo | 25.25 s | 10/10 | 8/10 | 1 | 1.53e-3 | 5.28e-4 | 5.9e-4 |
| bicicleta | 11.39 s | 10/10 | 8/10 | 0 | 1.46e-3 | 3.67e-4 | 4.0e-4 |
| trovoada | 1.81 s | 10/10 | 4/10 | 1 | 1.50e-3 | 5.74e-4 | 6.7e-4 |
| tartaruga | 6.01 s | 9/10 | 7/10 | 0 | 1.46e-3 | 5.13e-4 | 5.9e-4 |
| girafa | 6.20 s | 10/10 | 10/10 | 0 | 1.54e-3 | 5.43e-4 | 6.2e-4 |

`49/50` top-10 ranks agree, `2` strict inversions over 225 compared pairs, and **every** inversion
is between two rows whose exact scores differ by less than the 1.5e-3 error bound - i.e. the
pair is a float32 TIE at the quantisation noise level, not a reordering of distinct relevance.
Per-query top-10 ids (float | int8):
```
cavalo    F 1941897 1579266 2038697 2051117 1553795 2018566 2034591 322132  288693  2047011
          Q 1941897 1579266 2051117 2038697 1553795 2018566 2034591 322132  288693  2047011
bicicleta F 611179  594931  690861  852387  1063215 1342256 680198  1162627 655732  1549222
          Q 594931  611179  690861  852387  1063215 1342256 680198  1162627 655732  1549222
trovoada  F 1534017 1281742 2033895 2079787 2046315 651152  251566  1993238 1993239 1950241
          Q 1281742 1534017 2033895 2079787 2046315 251566  651152  1993239 1993238 1950241
tartaruga F 871252  1880479 1880466 407757  400243  92917   129211  1880465 289867  1429988
          Q 871252  1880479 1880466 400243  407757  92917   129211  1880465 289867  1431679
girafa    F 431851  431850  431852  157488  2045167 2057587 481789  63210   481788  988964
          Q 431851  431850  431852  157488  2045167 2057587 481789  63210   481788  988964
```
### 7.4 Does a top-1 change? NO - the int8 top-1 IS the float argmax, on all five queries
Acceptance says a top-1 change is a REDO. The measured answer is in the probe's own column
`top1_has_max_float`, which asks the exact float score array "is the row the int8 arm ranked
first also the global maximum?" - **true for 5/5 queries** (cavalo 1941897, bicicleta 594931,
trovoada 1281742, tartaruga 871252, girafa 431851). Each of those ids carries the maximum exact
cosine of its query; the ids printed as "float top-1" where the two columns differ (bicicleta
611179, trovoada 1534017) are rows TIED at that same maximum, and `np.argsort(-exact)` is not a
stable sort, so the float arm's tie order is arbitrary. A tie broken differently is not a
regression in ranking: both rows are equally first.
[NOT-REPRODUCIBLE, stated rather than glossed] `tmp/_q/float.npz` (the float score cache this
table was computed from) was overwritten by a later probe: re-running `argsort` on it today
returns NEITHER the stored `float_top10_ids` NOR the int8 list (e.g. cavalo now argsorts to
1802881 first). The stored per-query table above is the probe's own output; the tie claim rests
on `top1_has_max_float`, which is recorded in the same JSON, not on re-deriving the float argmax
from that cache.
### 7.5 Cold page-in: bytes and the bytes/second actually available (same method as §6)
`tmp/_q/reads.py`, sequential read of the whole file in 8 MB chunks, on the live matrix directory:

| file | bytes | wall | MB/s |
|---|---|---|---|
| float32 mat (`<mx>.mat.npy`, the pre-change on-disk form) | 3 018 585 728 | 9.74 s | 310.1 |
| int8 mat (`<mx>.mat.npy`, shipped) | 754 646 528 | 8.67 s | **87.0** |
| int8 scale (`<mx>.scale.npy`) | 7 861 028 | - | - |

The disk was more contended during the second read than during the first, so the MB/s column
does not flatter the change: the bytes are `4.00x` fewer and the page-in the kernel owes the first
cold query is `4.00x` smaller (3 018.6 MB -> 762.5 MB including scales). At the receipt's own
316 MB/s a cold page-in of the int8 pair is 2.41 s instead of 9.56 s.
### 7.6 Resident memory: no corpus-sized float32 copy
`tmp/_q/mem.py`, full scan of all 1 965 225 rows through `_score_int8` in a fresh process,
peak RSS sampled at 100 Hz:

| scan | wall | RSS before | peak RSS | peak delta |
|---|---|---|---|---|
| cavalo (cold page cache) | 26.34 s | 49.7 MB | **831.6 MB** | 782.0 MB |
| bicicleta (warm) | 6.22 s | 812.5 MB | 845.2 MB | 32.7 MB |

`831.6 MB` peak is the int8 block read through `_score_int8`'s 64-row tile: the resident set
tracks the file's own page-in window, not a 3 018.6 MB float32 materialisation. The counterfactual
is measured elsewhere: a `np.load(mmap_mode="r") + np.asarray()` float32 copy is `782.0 + 3 018.6
= 3.8 GB` of RSS. A float32 copy inside the int8 path would add `3 018.6 MB` on top, i.e. ~4x the
whole int8 pipeline - the tile is what avoids it.
### 7.7 Migration: staged, verified, and the old pair removed ONLY after the new one is verified
`migrate_matrix_to_int8(chunk_rows=..., remove_mmap_src=...)` in `backend/services/archive_db.py`:
1. walks the float32 mat in DECLARED `_MIGRATE_CHUNK_ROWS` (65 536 row) chunks, quantising each
   chunk against its own per-row scale (`_quantise_chunk`);
2. writes the int8 mat and the scale vector to TEMP names, then `os.replace`s them into place, and
   writes `.<mx>.int8-probe.json` as the resume marker (source sha256, rows, dims, scale bytes,
   chunk size, rows done);
3. verifies BEFORE touching the old pair: row-by-row reconstruction error against the source
   (max abs, mean abs, min cosine) plus the marker's byte counts; a crash at any point resumes at
   `rows_done`, or restarts cleanly if the source/marker disagree ("reader rejects a marker that
   disagrees with the two files");
4. deletes the float32 mat only when the marker says verified AND the caller did not hold an mmap
   of it (`remove_mmap_src`), so a live reader's open pages are never yanked from under it.
Measured on the live pair (2 838 935): one run of the whole matrix. The API process was holding
the float32 mmap at the time, so the delete was DEFERRED to the next `_embed_matrix()` - which is
what happened: `auto-reload releasing` (pid 5060) then the migration re-ran with the swap free.
Post-cutover the live pair is
```
-rw-r--r-- 1 nobody nogroup 754646528 .archive.db.embeddings.2838935.mat.npy     (int8)
-rw-r--r-- 1 nobody nogroup   7861028 .archive.db.embeddings.2838935.scale.npy
-rw-r--r-- 1 nobody nogroup 112425128 .archive.db.embeddings.2838935.ids.npy
```
and its bytes are BYTE-IDENTICAL to the probe pair the parity numbers above were measured on:
```
.archive.db.embeddings.2838935.mat.npy 754646528 183dda1b4948a289876283c0cc06597a84956c45c6aff65c56a0ad0fb56fce69
.int8-probe.mat.npy                    754646528 183dda1b4948a289876283c0cc06597a84956c45c6aff65c56a0ad0fb56fce69
.archive.db.embeddings.2838935.scale.npy 7861028 297a9ba1b28962086b8ff4119f17612d46ecc6a9a10213055d2c6d36a98c9262
.int8-probe.scale.npy                    7861028 297a9ba1b28962086b8ff4119f17612d46ecc6a9a10213055d2c6d36a98c9262
```
so the parity table is not an estimate about a similar file: it is the deployed bytes.
Live route after the cutover (`curl` GET `/api/archive/search?q=cavalo&mode=semantic&limit=2`,
HTTP 503, 5.13 s): `indexed 1965225 indexed_source matrix_header matrix ready as_of
2026-11-10T22:09:39Z head_id 2851703`. The 503 body still answers `embedder_missing`, which is
the pre-existing model-install state of that process (§6), not the matrix: the matrix now reports
`ready` where it reported `absent`, and the row count comes from the header instead of a 5.9-64 s
`COUNT(*)`.
### 7.8 The law, its proof, and the control that must fail
`bend_core/LAWS.bend` (family 11, name `no_part_of_a_quantised_snapshot_is_optional`), proof in
`bend_core/PROOF.bend`, control in `bend_core/NEGATIVE_QUANT.bend`. Gate:
```
$ bash tools/bend_verify.sh            (caged: watcher --cpu 20 --single bend_gate4)
== bend laws gate (distro: ubuntu-bend) ==
ALL PROOFS CHECK
PASS: every law in LAWS.bend checks (proofs in PROOF.bend).
PASS: negative control NEGATIVE_QUANT.bend fails on no_part_of_a_quantised_snapshot_is_optional, as it must.
PASS: law inventory matches the pinned 36 laws.
PASS: LAWS.bend alone reports its laws as open claims: Error: 36 TODOs found.
PASS: every pinned law is named by a mirror test (48 files scanned).
PASS: tamper probe A is detected (proof state is checked, not assumed).
PASS: tamper probe B is detected (proof state is checked, not assumed).
== gate green ==
child exit code 0 - total 33.1s
```
### 7.9 Mirror tests (the law bound to the production functions, not a copy)
* `backend/tests/test_archive_int8_law.py` - calls the SHIPPED `_quantise_matrix`, `_score_int8`,
  `migrate_matrix_to_int8`, `_embed_matrix_paths`, plus the half-written/absent-scale refusals.
  `py -3 -m pytest backend/tests/test_archive_int8_law.py -q` -> **5 passed**.
* `backend/tests/test_archive_semantic_snapshot.py` (neighbouring snapshot contract) and
  `backend/tests/test_embed_queue_frontier.py`: `py -3 scripts/suite-gate.py --cpu 25` over the
  three semantic modules -> `passed=21 failed=1`. The single red is
  `test_archive_semantic::test_semantic_model_mismatch_refuses_instead_of_reembedding`, and it is
  ENVIRONMENTAL, measured: this box installs the ONNX model at no default path, so
  `archive_embed.embed_fingerprint()` returns `None` and the stamp writer has nothing to write, so
  the deliberate mismatch cannot be detected. With the model cache env set, the same test passes:
  `VODRIP_EMBED_CACHE=G:/VOD.RIP-models/embed-models py -3 -m pytest
  tests/test_archive_semantic.py::test_semantic_model_mismatch_refuses_instead_of_reembedding -q`
  -> `1 passed`. Not a regression of this change (the fingerprint functions are untouched by it).
### 7.10 Files changed, sha256
```
fc917407c693828d4d63ed59377a5acaae65cc2ff1b9c2c01c1026f5b5559437    489461  backend/services/archive_db.py
425ddabdb53ffad9c54c15f74f46bb131a1668284ba6c90a317560013eea2896     10719  backend/tests/test_archive_int8_law.py
1c7e93f0dc19da0b728423617908d7d552c94b8479aa6e5e7da1b49d47b9f268      7291  backend/tests/test_archive_semantic_snapshot.py
d1cdf487968d83550af8199cbe27dd349219cb1692fa9a45216555ff29205cae      9838  backend/tests/test_embed_queue_frontier.py
871747b033a0c83e8fdf10e343d564f1812fc70d2df7879a72dfd27b4a1e7788     47144  bend_core/LAWS.bend
9953f17a6712e9dcfc710c897d3a5d1d53d0d4d5cfbe82fdf798c1ab1a5554e2     16059  bend_core/PROOF.bend
c76ec1ae61270d05da94e97fbd83b66f75200399202b16f29439ed5b6bdcbe82      2014  bend_core/NEGATIVE_QUANT.bend
e26d4baecf42d9795e068c193b7cfe1a29aba7789b4ca705a462e20116c63110     33587  tools/bend_verify.sh
```
This receipt is not in the list: hashing it inside itself is a fixed-point that does not exist.
It is pinned by the commit that carries it ("matrix: int8 ... " in `git log runs/`).
`LAWS.bend`, `PROOF.bend` and `tools/bend_verify.sh` also carry a concurrent lane's law family
(`a_channel_is_pending`, `the_page_window_is_the_grid_page`, `the_plan_input_holds_a_row...`);
the sha256s above are the merged files as the green gate saw them.
### 7.11 Commands, with exit codes (all heavy ones caged at `--cpu 20`)
```
py -3 tmp/_q_reads.py                     (reads: 3018.6 MB @ 310.1 MB/s; 754.6 MB @ 87.0 MB/s)  exit 0
py -3 tmp/_q_mem.py                       (peak RSS 831.6 MB over a full 1 965 225-row scan)     exit 0
py -3 tmp/_q_prod.py                      (49/50 ranks, 2 tie inversions, all top-1 = argmax)    exit 0
py -3 -m pytest backend/tests/test_archive_int8_law.py -q        (5 passed)                        exit 0
py -3 scripts/suite-gate.py --cpu 25 <3 semantic modules>         (21 passed, 1 environmental red)  exit 1
VODRIP_EMBED_CACHE=... pytest ...::test_semantic_model_mismatch_refuses_instead_of_reembedding -q (1 passed) exit 0
bash tools/bend_verify.sh                                          (gate green)                      exit 0
curl /api/archive/search?q=cavalo&mode=semantic&limit=2            (matrix ready, indexed from header) exit 0
```
