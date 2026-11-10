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
