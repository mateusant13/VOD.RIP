# Transcription + transcript search — the design, and what the measurements say

Written 2026-10-24 from the live archive (`H:\VOD.RIP-data\archive.db`, 10 425 MB) and the running dev API
(`127.0.0.1:7897`). Every number below names its instrument; probes are in `tmp/` and re-runnable.

The owner's ask: *"testa o caminho de pesquisar transcriptions ou legendas e como a transcricao funciona. faz
funcionar como deveria. e é pra tu idealizar como deveria nao so arrumar uma coisa ou outra."*

So this document is the target contract first, the measured gap second, and the changes third.

---

## 1. What the archive looks like today (probe: `tmp/probe-transcript-search.py`)

| fact | value |
|---|---|
| videos | 18 978 |
| transcript segments | 5 042 243 |
| videos **with** a transcript | **5 714 (30.1 %)** |
| youtube | 5 579 / 12 806 (43.6 %) |
| twitch | **121 / 5 157 (2.3 %)** |
| kick | **13 / 1 015 (1.3 %)** |
| languages | en 2 560 430 · pt 2 481 709 · es 102 · none 2 |
| `transcripts_fts` | in sync with `transcripts` (5 042 243 = 5 042 243), answers MATCH |

A search box over this archive is, in practice, **a YouTube search box**. Twitch and Kick — the platforms whose
VODs are the reason the archive exists — are absent from the index, so no amount of search tuning can find them.

## 2. The transcription pipeline: measured state

### 2.1 The queue (probe: `tmp/probe-transcribe-queue.py`, `tmp/probe-queue-move.py`)

| status | twitch | kick | youtube |
|---|---|---|---|
| queued | 478 | 137 | 28 |
| running | 1 | 0 | 1 |
| done | 173 | 107 | 1 |
| failed | 87 | 13 | 25 |

- **632 of 643 queued jobs have `attempts = 0`** — never attempted, oldest from **2026-10-04**.
- `next_retry_at` on a queued Twitch job was **2026-10-15** (9 days in the past).
- Last completed transcribe: **2026-10-22T06:47Z**.
- `worker.log`: at 17:42 the one-pass child exited rc=0 and the supervisor logged *"queue drained — not
  restarting"* **with 643 rows queued**; from 18:11 onward every new supervisor logged *"another worker
  supervisor already owns the mutex — exiting"*, dozens of times, for 8 hours.
- While that was true, `/api/health` answered `queue_pending: true, worker_alive: false`.

### 2.2 The deadlock, named

`archive_transcribe._claim_next_job` (5125-5153) holds the whole transcribe queue shut while the transcribe cap
(`transcribe_job_cap=1`) is occupied by a `running` row whose heartbeat is inside the 45-minute window. The
one-pass child then finds **nothing claimable**, exits **rc=0**, and `worker_server` read rc=0 as *"the queue is
empty"* and returned. But reclaiming a stale `running` row — the only way the cap is ever released — happens
**inside the child's claim pass**. So: no child → the stale row never reclaimed → the stale row keeps the queue
shut → no child. A closed loop with no owner.

The measured instance: `transcribe-twitch-2906121675`, work mark frozen at **2026-10-20T18:57Z**, still `running`
three days later.

### 2.3 Secondary defects seen in the same pass

1. **Live placeholders are enqueued as VOD transcribes.** `ValueError: Not a Twitch VOD URL or id:
   twitch-live-xqc-1785720177829` — live rows (`twitch-live-*`, `kick-live-*`) can never be transcribed by the
   VOD path and should be rejected at enqueue.
2. **A stale `running` row is only reclaimed when no queued row wins the ordering** (`_claim_next_job` returns on
   the first successful claim, and the query orders by priority/duration/created_at). With 644 queued rows there
   is always a winner, so stale rows accumulate as immortal `running`.
3. **Two liveness signals, neither authoritative.** The API runs an in-process ASR worker (`asr_worker.py:172`)
   *and* spawns a detached supervisor (`worker_server.py`), which self-guards on a mutex plus
   `archive_db.worker_live(age_s=45)`. A heartbeat written by a wedged loop is enough to tell a healthy supervisor
   "already running — nothing to do".

### 2.4 What I changed (shipped this pass)

`backend/worker_server.py`: a clean child exit no longer ends the supervisor while the queue holds rows.
`_queue_has_open_rows()` (superset of the claim predicate, fails closed on a read error) and
`_should_stop_after_clean_exit()`; rc=0 with open rows now logs *"nothing was claimable this pass (cap/gate/stale);
polling again in 30s"* and sleeps instead of returning. Tests: `backend/tests/test_worker_sup_clean_exit.py`
(4/4), including the negative arm that pins `running` as open work — a predicate that counted only `queued` would
recreate the deadlock exactly.

Verified on the box afterwards: the wedged supervisor and its child (pids 57788 / 62504, 14.5 s CPU over 5 h)
were killed, a consumer claimed `transcribe-twitch-2908954168` at 02:11Z, and `/api/health` moved from
`worker_alive: false` to **`worker_alive: true`**. The queue itself still did not advance in 60 s
(`queued` 644 → 644, `done` 281 → 281), so liveness is restored and **throughput is not**.

## 3. The contract this pipeline should honour

**C-T1 — no silent gap.** Every archived video ends in exactly one of: has a transcript; carries a machine-readable
reason it cannot (`live_placeholder`, `captions_unavailable`, `download_disabled`, `too_long`, `asr_unsupported`);
or is queued with an attempt budget. "Video exists, no transcript, no reason" is a defect, not a backlog. The
`videos` table already has `captions_unavailable_at` / `transcript_kind` — the reason vocabulary belongs there.

**C-T2 — liveness is per consumer, not per row.** A clean exit means "this pass claimed nothing". The supervisor
continues while open rows exist (shipped). A heartbeat alone is never proof of work: the stall detector keeps
using work marks, and a child that holds no row and burns no CPU must be killed and replaced like any other wedge.

**C-T3 — the stale row is reclaimed before new work.** A `running` row whose work marks have not moved inside the
stale window is released first (charge one attempt), then queued work is claimed. Otherwise the cap is held by a
ghost and the queue stops one job later.

**C-T4 — enqueue validates what the pipeline can do.** A live placeholder, a deleted VOD, or a platform with no ASR
path is rejected at enqueue with a reason, never retried as a download error.

**C-T5 — throughput is stated and measured.** With one VOD at a time, 644 queued jobs is not a queue, it is a
statement that the archive will never be transcribed. The cap must be a function of the governor's budget
(lanes × measured minutes-per-hour-of-video), and coverage must be a reported number (a `/api/archive/coverage`
or a health field), not something inferred from a COUNT query by hand.

**C-T6 — priority follows value.** Newest first is not the same as most valuable: a 4-hour Twitch VOD costs hours of
ASR for one transcript, while a 10-minute clip costs minutes. The claim already orders by `duration_sec ASC`
(unknown last) — that is the right shape; it needs a stated policy (recency window × duration cost × search
demand), not an accident of the ORDER BY.

## 4. The search contract, and where it stands

Measured today (`tmp/probe-search-layers.py`, `tmp/probe-transcript-search.py`, API + raw FTS5, same moment):

| query | raw FTS5 | API cold | API again |
|---|---|---|---|
| `clip` | 23 ms | 264 ms | **15 ms** |
| `obrigado` | 92 ms | 296 ms | **9 ms** |
| `chat` | 255 ms | 983 ms | 898 ms |
| `jogo` | 392 ms | 2 104 ms | 697 ms |
| `straw hat coming` | 3 ms | 345 ms | 331 ms |
| `the` | **1 680 ms** | **5 098 ms** | **6 159 ms** |

Earlier the same day, under the boot storm, the same class of query measured a **3.6 s median and a 17.5 s worst
case**. The hit shape is usable (`score`, `offset_sec`, `text`, `lang`, platform, channel) but carries no
highlighted snippet.

**C-S1 — a keystroke budget.** p50 ≤ 300 ms, p99 ≤ 1 s, and a hard 2 s after which the response is *partial plus
"still searching"*, never a spinner that outlives the user's patience. The router's 30 s `wait_for` is a leak
detector, not a budget.

**C-S2 — the cache must actually hit.** `_SEARCH_CACHE_TTL_S` is retired by a **global** generation counter on
every content write, and this archive is written continuously (chat ingest, transcribe). Measured: the identical
call returned 9 ms once and 6 159 ms minutes later. The key needs a version that changes only when *the searched
tables* change, plus stale-while-revalidate: serve the previous list immediately and refresh behind it.

**C-S3 — a high-DF token may not drive ranking.** `the` appears in 659 165 transcript rows; bm25 over that set is
1 680 ms before any of the engine's passes. Tokens above a document-frequency ceiling must be treated as
non-ranking: they narrow (AND) when a rare token is present, and when the query is *only* common tokens the answer
is the newest N matches, not a full-corpus bm25 sort.

**C-S4 — modes must be honest.** `mode=exact` returns only contiguous phrase matches; that is correct, and my
first probe wrongly called it a bug (the phrase I built was not contiguous in the source text: `Straw coming
with` vs `Straw Hat coming`). The UI must say "exact phrase" when it means it, and fall back visibly to broad.

**C-S5 — coverage is part of the search contract.** A search over 30 % of the archive answers with 100 %
confidence about 30 % of the content. The coverage number belongs in the search response (`covered_videos`,
`total_videos`) so the UI can say what it did not look at.

## 5. Order of work

1. **Shipped:** supervisor no longer stops on a clean exit while rows are open; tests pin the predicate.
2. **Shipped:** stale `running` rows are reclaimed before queued work (C-T3) — the claim now orders
   `(status = 'running') DESC` first, so the ghost that holds the cap is released before new work starts.
3. **Shipped:** live placeholders are rejected at enqueue with a reason (C-T4) — `enqueue_job` raises for
   `{twitch,kick,youtube}-live-*` on the transcribe kind only, and `maybe_enqueue_transcribe` turns that into
   `False` instead of a failed job.
4. **Shipped:** the search cache is keyed per table (C-S2). A chat write now retires chat-dependent entries
   only; a transcript write retires transcript entries; a writer that does not name its table retires
   everything (fail-safe). This is the fix for the measured 9 ms / 6 159 ms pair.
5. **Shipped:** `transcript_coverage()` and an opt-in `coverage=true` on `/api/archive/search` (C-S5), so the
   caller can say what the archive did not look at.
6. **Next:** throughput (C-T5/T6) — measure minutes-of-ASR per hour-of-video under the governor and set the lane
   cap from that number, then publish coverage.
7. **Next:** search latency (C-S1/S3) — the DF ceiling for ranking (`the` = 659 165 rows, 1 680 ms of bm25 before
   any engine pass) and the per-keystroke budget. Not shipped blind: the search suite cannot run in this
   environment right now (see §6), and a ranking change I cannot test is worse than a measured slow one.
8. **Next:** coverage SLO (C-T1) — reason codes on every untranscribed video.

## 5b. The lane's real blocker, measured 2026-10-24 00:30Z (this is the top remaining item)

After the four fixes above, a real pass finally claimed and started work. The log is unambiguous:

```
00:30:36  plan=[cuda/int8, cpu/int8] workers=2 transcribe_job_cap=1
00:30:36  Usher fetch failed for 2908954168 - trying cloudfront bypass
00:31:02  VAD: 65.0s total, 61.3s speech (94%), 3.7s dead air skipped
00:31:08  Parakeet recognizer loaded in 5.8s (provider=cuda threads=4)
00:31:17  Parakeet recognizer loaded in 8.3s (provider=cuda threads=4)
00:31:53  system pressure: stutter_ms=161 (>= 120) - stopping transcription
00:31:56  pressure: child pid 59004 ignored the stop - killing the tree
```

And the database afterwards: the video is **65 seconds long**, and
`segments=0, progress=0.0, attempts=1`. Two facts follow, and they explain a queue that sat 45 hours
without a single `done`:

1. **The pressure policy stops nearly every attempt.** The owner's rule (2026-10-22) is "stutter >= 120 ms
   stops transcription". A VOD pass loads the recogniser twice (5.8 s + 8.3 s), downloads, runs VAD and only
   then decodes; a 161 ms stutter arrives before the first segment is written. This is a POLICY tradeoff, not a
   bug: either transcription runs while the machine stutters, or it stops. Overturning the owner's setting is
   the owner's call.
2. **A kill loses all the work.** Segments are written at the end of the pass, so a pressure stop at 3 minutes
   discards everything and the next attempt restarts from zero — forever. This is the single change that makes
   the queue drainable under any pressure policy: persist decoded segments per chunk and make the claim resume
   from `MAX(seg_idx)`. That is C-T6, and it is not shipped.

Also measured, and fixed in the same pass: `worker_live(45)` is not proof of a consumer. The API published a
fresh `transcribe` heartbeat while claiming nothing, `/api/health` read the same table and reported
`worker_alive: False`, and a `--once` pass that ENDED left a 45-second "a consumer is alive" signal that made
every following child exit with "archive worker already running". `VODRIP_WORKER_TAKE_OVER=1` now lets an
operator take the queue over explicitly (default unchanged, logged at WARNING), and the `transcribe` heartbeat
was cleared so the next pass is not refused by a pass that already finished.


### Verification of items 1-5

`tmp/verify-pipeline-final.py` — 10/10 assertions pass (C-T4 ×3, C-T3 ×1, C-S2 ×5, C-S5 ×1), each printed with
its name. The committed tests are `backend/tests/test_worker_sup_clean_exit.py` (4/4, run when pytest still
started) and `backend/tests/test_transcript_pipeline_final.py` (not yet run: see §6).


## 6. Not established

- **The pytest runner cannot start on this box right now.** Measured: `tests/test_worker_sup_clean_exit.py`
  passed in 0.74 s at 02:5x and then hung past 120 s at 03:0x with no collection output; the pre-existing
  `tests/test_stale_transcribe_reclaim_cap_gate.py` hangs the same way, while a bare
  `py -3.11 -c "import services.archive_transcribe"` completes in under a second. The difference is conftest, not
  the modules, and it appeared after the in-process ASR worker started consuming its cap under the governor's
  16.52 % clamp. The four behaviours are therefore verified by `tmp/verify-pipeline-final.py` (direct import,
  scratch DB) and the pytest files must be re-run when the worker is idle.
- That the queue advances end-to-end after the liveness fix: a consumer claimed a job at 02:11Z and `done` had not
  moved by 02:16Z. Not enough time, and the governor clamp makes one Twitch VOD a multi-hour proposition.
- Why `transcribe-twitch-2906121675` sat `running` for three days beyond the cap/deadlock mechanism above — its
  own child may have wedged before writing a mark; that needs the per-child wedge guard (C-T2), not yet written.
- Whether the in-process `asr_worker` and the detached supervisor are both supposed to consume (they can both
  hold a claim); the design above assumes exactly one owner and the other as a fallback.
- The running API process still holds the pre-change code: it was **not** restarted, because restarting it kills
  the in-process ASR worker that is currently the only consumer. The changes take effect on the next app start.
