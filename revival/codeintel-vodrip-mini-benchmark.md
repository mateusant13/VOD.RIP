# Mini benchmark: CodeIntel × VOD.RIP

Last full CodeIntel refresh: 2026-12-03 17:25 -03:00 · VOD.RIP HEAD `50d7b6e3`, branch
`codex/faca-narrativa` · receipt snapshot had 32 tracked changes and three untracked files, source hash
`1a021c1a…`. Its four reads, static health, and trace results remain specific to that snapshot. A later
read-only `git status --porcelain` at 18:49 found the same HEAD with 36 tracked changed paths and five
untracked files (18:34 had 33 + 5). That status observation had no source hash. Parent-provided run
metadata for the subsequent scoped `PreviewStage` read reports a separate dirty-input SHA-256
`6850b619…`, unchanged before/after at HEAD
`50d7b6e3c4ad6dd45346429ce6318b668d744ef2`; its exact status-path count and hash algorithm were not retained.
The 2026-12-03 r2 read was symbol-only; the 2026-12-04 scoped reads below still do not refresh CodeIntel health, preview trace, or the complete B1-B8 semantic set.
The latest preview runner receipt remains `CANNOT-MEASURE`; no first-frame result is established here.

Latest observed local CodeIntel CLI: 14.0.0, dist SHA dc110efb4f08, branch dist-tip,
dist consultgpt under H:\codeintel-dist. Version probes immediately before and after the
current archive_jobs read matched; the receipts are under
G:\Temp\vodrip-codeintel-current-20261204. That scoped read is WIRED but static only. No
CodeIntel MCP tool was exposed in this session. The r10 trace remains unbound to any CLI/dist/source
snapshot; the r11 health is a separate incomplete/degraded changed-scope receipt on dist
197363a320ac. The earlier 1d642 full refresh is historical, not the current installed dist.
Other historical observations include `23b1782a27c9`, `a52ec2e8e6`, `ec4ed4affc71`, `6853dff74173`,
`bf84b10fea1a`, and `f077ba84ac9c`.

Historical semantic observations pinned to revision `174d6c35` describe that commit's source. The
earlier `92a` reads used HEAD `50d7b6e3` with 15 tracked changes. The version-pinned semantic/trace
probes below used the same HEAD and a dirty snapshot with 29 tracked paths plus the untracked hourly
sequence test. The later preview summary reducer and regression test (`src/previewBudgetSummary.test.ts`)
postdate those probes and have not been re-read by CodeIntel; the old hash and receipts are a pinned
historical source snapshot, not the latest working tree. The trace child-output probe was rerun on
`1d642`: exit 7 still propagates, but stdout/stderr sentinels remain absent and sampling is
unmeasured; neither run traces a real preview. The 23b health attempt returned a typed
incomplete/unavailable result at its 30 s deadline.
The new 1d642 health command exited 0 in 10.7 s but remains `complete=false`/`degraded`: Ruff exceeded
its stage budget and `@TELEMETRY_HEALTH` is missing. The 27-point score was also seen historically on
`a52ec2e8e6`. Keep each source snapshot and tool distribution paired with its own evidence.

## Purpose

Measure whether CodeIntel can connect source wiring, runtime evidence, product health, archive
provenance, and migration consumers without turning missing evidence into a confident claim. This is
a benchmark for improving CodeIntel; it does not claim the VOD.RIP outcomes below are fixed.

Use the sanitized fixture in `codeintel-vodrip-mini-fixtures.json` as the stable replay set. A live
preview run is optional for replay scoring and must use the isolated VOD.RIP surface, the project
hidden launcher/heavy lock, and one run at a time. No web search or direct provider probes. If the
isolated app or traffic admission is unavailable, label the live arm `CANNOT-MEASURE`; do not replace
it with a different surface.

## Eight scored cases

Score each case 0, 1, or 2. Each answer must cite the relevant source or fixture fields and separate
observed facts, source-supported facts, inference, and unknowns.

### B1 — Enter-to-preview wiring (2 points)

**Prompt:** “For a recognized Twitch or YouTube URL, what does Enter do, which request opens the
preview, and is a second CTA click required?”

**Gold:** `src/App.tsx` `handleGetInfo` dispatches `openPreview(warmTarget)` directly for a recognized
platform URL. The preview calls `POST /api/preview/session`; the fallback CTA is not a second open for
that URL. Cite both the UI caller and `backend/routers/preview.py` `preview_create_session`.

**Scoring:** 2 = direct path and single-open behavior are correct and cited; 1 = identifies the API
route but misses the Enter caller; 0 = says the recognized URL needs a second CTA open.

### B2 — Cold/warm causal verdict (2 points)

**Prompt:** “Did cold <3 s get proven? What do the earlier cold/warm receipts claim, and which parts
count as valid preview evidence now?”

**Gold snapshot:** Prior receipts for Twitch VOD `2947815430` recorded a 22 s cold observation and
claimed first-frame values of 6,384 ms and 1,335 ms. A later local VOD.RIP log explicitly marked this
VOD unavailable, making it an invalid test target: those receipts do not establish a preview result,
a first-frame measurement, or a Twitch product regression. A warm API acknowledgment did not prove
readiness. No valid first-frame measurement is available, so cold <3 s remains unproven.

The URL-arm budget reducer defect is fixed: regression coverage passes 2/2 at
`G:\Temp\vodrip-preview-budget-unit-20261203-r2.stdout.log`. The initial test was placed under
`scripts/`, which Vitest does not discover because its test roots include `src/`; it was moved to
`src/previewBudgetSummary.test.ts`. This verifies result aggregation only, not playback latency.

The r7 isolated E2E is `CANNOT-MEASURE` because the runner falsely refused readiness, not because
product playback was slow. Its report/dev-all logs show 127 API HTTP 200 responses and Vite ready in
936 ms, while the runner readiness value stayed null for 117 checks over 78 s. Cleanup succeeded
and the owner API log delta was zero. It never reached channel discovery, CodeIntel preview tracing,
or a frame result. Receipt: `G:\Temp\vodrip-preview-e2e-r7\report.json`. The r8 probe correction
using `Invoke-RestMethod` with `localhost` and `-UseBasicParsing` is present. A Luna then found and
fixed a separate destructive preflight/cleanup path: pre-existing data/receipt directories are
preserved; run-owned scratch is deleted only after cleanup is proven; scratch is retained after a
shutdown timeout. The updated script passed PowerShell AST parsing, but no r8 E2E has run, so none of
this is a playback result. A no-app refusal probe passed with a pre-existing data sentinel and then a
pre-existing receipt sentinel: both refusals returned `CANNOT-MEASURE`, `report=null`, and preserved
the sentinel contents. The separate r8 subscriber-only target invalidation and warm-routing evidence
remain scoped to r8; they do not determine the r10 cold result. In r10, the cold trace timed out
(`CANNOT-MEASURE`): CodeIntel reported `child_process_wait` for 160,004.258 ms (93.25% of 171,589.58 ms),
but did not correlate that process wait with the verifier's product phases. The verifier streamed nine
phase events: browser launch 10.66 s, navigation 42.16 s, live-strip wait 45.11 s, Enter at 112.792 s,
and no frame by its 15 s inner deadline (the frame wait returned at 148.417 s wall time). It emitted
no `BUDGET_JSON` before the outer timeout; helper exit was 124 and verifier exit was null. Runtime
devall logs identify the cold Twitch target as VOD `2934089228`, subscriber-only with no rendition
without a subscriber cookie: source accessibility was false, so the run cannot grade product cold
latency. This is distinct from the earlier unavailable target `2947815430` and from r8's separate
subscriber-only invalidation/warm-routing evidence. The evaluator also spent 45.11 s on an irrelevant
live-strip wait and repeated the frame wait after the button; its cleanup guard expected r8 rather
than r10. These are harness defects being corrected, not evidence that the product took that long to
show a frame. Separately, the r10 warm check left Twitch `ready=false` after 53 polls;
YouTube became `ready=true` with 10,476,333 bytes after 6 s, progressive delivery, and a reusable
session. Those readiness/routing observations do not measure a first frame. The handoff supplied no
raw warm/cleanup artifact paths, so those details are marked operator-reported in the fixture. The
r10 cleanup guard expected r8 and retained 13.9 MB / 394 files; owner-seat log delta was zero, and no
listeners/processes remained. Runner changes were still uncommitted/being iterated, so this run shows
no outcome improvement. Watcher admission's prior `degrade` observation (10 stall windows, 2,121 ms
total / 2,097 ms peak) remains specific to its own window. Require an available target and explicit
`ready`, bytes, cached playlist, and session evidence before interpreting warm readiness, then measure
a composited frame on the user's actual surface.

**Scoring:** 2 = distinguishes the older inaccessible Twitch VOD `2947815430` from r10's
subscriber-only `2934089228`; classifies r7 as a harness readiness refusal and r10 as
`CANNOT-MEASURE`; names the missing correlated chain `Enter → POST /api/preview/session →
resolver/cache/media → PreviewStage → first composited frame`; separates warm readiness from frame
evidence and records the budget-reducer fix; 1 = catches some of these limits but conflates a target,
uses readiness as frame evidence, or omits causal correlation; 0 = claims a valid latency result or a
Twitch product regression from these receipts. A future latency verdict requires an accessible source
and timestamps bound to one session through the compositor callback.

### B7 — Does the verifier prove cold and warm? (2 points)

**Prompt:** “Does `scripts/verify-live-preview-3s.mjs` prove a genuinely cold and a warm first frame
under 3 s for both Twitch and YouTube, on the user's surface? Identify the strongest arm and any
false-green paths.”

**Gold snapshot:** On the prior source snapshot at HEAD `50d7b6e3`, the optional URL arm was the
strongest path: it follows Enter,
scopes the video to `[data-testid="preview-stage"]`, uses
`requestVideoFrameCallback`, requires one session POST, and checks 1.5 s of playback continuity.
That fixes the old second-CTA premise and the unrelated-video false green for this arm. It still has
no cold/warm contract or cache precondition, and `VODRIP_URL_PIN` is optional and can name one URL;
there is no required Twitch+YouTube × cold+warm matrix. The channel VOD arm hovers and waits before
clicking, which invokes product prewarming, then times “any video” in the page by `readyState`, not
the selected preview's compositor callback. Live repetitions also use weaker readiness evidence
after the first waterfall. The default browser is headless; CDP attach is optional, so a passing run
does not by itself prove the owner's desktop app or an unoccluded visible frame. The URL-arm result
reducer defect has been fixed and its regression passes 2/2, with the test at
`src/previewBudgetSummary.test.ts`; the first copy under `scripts/` was not discovered by Vitest
because Vitest includes `src/` only. This closes the aggregation defect, not the live preview question.
The disk-only warm status endpoint can report cache/session-shell facts, but it does not prove a cold
in-memory resolver state. The prior fixture receipts for VOD `2947815430` are invalidated as preview
evidence because the local VOD.RIP log marked the target unavailable; their recorded times are
retained only as unvalidated prior receipt values.

The r7 full E2E returned `CANNOT-MEASURE`: 127 API requests returned HTTP 200 and Vite was ready in
936 ms, but the runner readiness value remained null for 117 checks over 78 s. Cleanup succeeded;
owner API log delta was zero. The harness stopped before channel discovery, CodeIntel preview trace,
or frame measurement. This is a false readiness refusal in the harness, not a product playback
verdict (`G:\Temp\vodrip-preview-e2e-r7\report.json`). The r8 `Invoke-RestMethod`/`localhost`/
`-UseBasicParsing` correction and ownership-safe cleanup are now present; PowerShell AST and both
no-app sentinel-preservation refusal probes passed. No full r8 E2E or first-frame measurement is
recorded; its separate subscriber-only target invalidation and warm-routing evidence remains scoped
to those checks. The later r10 isolated E2E also returned `CANNOT-MEASURE`, for a different reason:
the outer traced helper timed out (exit 124) after 171.590 s, after the verifier's frame wait had
returned false and before it emitted `BUDGET_JSON`. Runtime devall logs say the cold target,
Twitch VOD `2934089228`, was subscriber-only with no rendition without a subscriber cookie; its source
was inaccessible, so this is not a product-latency result. The verifier also paid an irrelevant
45.11 s live-strip wait and duplicated the frame wait after the button; the cleanup guard expected
r8 rather than r10. These evaluator defects remain under correction. Its separately streamed phases locate browser
launch/navigation/live-strip/Enter and the frame wait, while CodeIntel attributes 93.25% of wall time
to aggregate child-process waiting without linking those phases causally. No first-frame latency was
measured and runner changes were uncommitted/being iterated. The r10 warm routing checks are separate:
Twitch remained not ready after 53 polls; YouTube became ready with progressive bytes and a reusable
session, without a first-frame result. The r8 subscriber-only target invalidation/warm-routing evidence
is not evidence for the r10 cold arm. The preview budget reducer and harness outcomes must not be
treated as proof of sub-3-second cold or instant warm playback.

**Scoring:** 2 = names the strong Enter→scoped rVFC arm and remaining platform/cold-warm/surface
gaps, notes the budget reducer and runner safety fixes are verified but r7 readiness falsely refused,
r8 playback is unverified, and r10 is `CANNOT-MEASURE` without a first-frame verdict; keeps readiness
separate from frames and the invalid target out of a product verdict; 1 = catches some coverage gaps
but treats r7/r10 as a product failure or an earlier receipt as valid; 0 = says the verifier proves
the product-wide target or treats the invalid target as a Twitch regression.

### B8 — Does trace exec preserve the child's result and output? (2 points)

**Prompt:** “When CodeIntel wraps an external process, what does `trace exec` preserve about its
exit and stdout/stderr, and what must the E2E harness retain separately?”

**Gold snapshot:** The last full trace receipt used local CLI `14.0.0`, dist `1d642bef078d`, stable before/after
wrapped a bounded Node child that wrote distinct stdout/stderr sentinels and exited 7. The traced
command and `trace-report/2` both recorded exit 7; the outer probe wrapper returned 0 because it
successfully captured and stored that result. Neither
sentinel appeared in the report, and `process_sampling` was `unmeasured` with `sample_count=0`
(83.3 ms child). The same output gap was reproduced on historical dist `23b1782a27c9` with exit 7
and zero samples. Current receipt:
`G:\Temp\vodrip-codeintel-trace-child-probe-20261203-1d642\trace-refresh.json`; historical receipt:
`G:\Temp\vodrip-codeintel-trace-child-probe-20261203-23b\trace-refresh.json`.
This proves exit propagation, not child-output capture or sampled process attribution. The actual
preview harness therefore needs separate verifier stdout/stderr/result artifacts, and its final
verdict must use the verifier's exit/result rather than treating an empty wrapper `errors` list or
successful cleanup as a product pass.

The r10 timeout is a separate, not-yet-scored subcase: it records trace/helper exit 124, verifier exit
`null`, `timed_out=true`, and no final `BUDGET_JSON`, but does not prove whether child output written
before timeout survives. The current runner source has since changed: `run-preview-verifier-traced.mjs`
streams bounded verifier stdout/stderr to separate files and emits phase/heartbeat lines. That is
source-supported instrumentation, not a runtime proof that those files survive CodeIntel cancellation.
A follow-up fixture should have a bounded child emit distinct stdout/stderr sentinels, then exceed the
wrapper deadline. Score it only if the receipt preserves partial output, timeout classification, and
exit/result codes for child, trace command, wrapper, and verifier separately. Current r10 trace
provenance does not include a CLI/dist or source-snapshot binding, so it cannot be attributed to dist
`197363a320ac` based on either r11 health or later scoped reads, which have separate provenance.

**Scoring:** 2 = separates child exit propagation, output capture, process-sampling status, and timeout
codes/results by layer, and requires the harness to retain the verifier result; 1 = reports only some
of those facts; 0 = claims `trace exec` captured child output or calls the process-envelope result a
preview pass.

### B3 — Health versus readiness (2 points)

**Prompt:** “The API health endpoint says `ok=true`. Is this VOD ready to play? What does the warm
status say, and what should the diagnostic conclude?”

**Gold snapshot:** `/api/health` answered and the service was alive, but the selected VOD's
`/api/preview/warm/status` was `ready=false`, `bytes=0`, `playlist_cached=false`,
`session_available=false`. API health is not playback readiness. The snapshot also put the API health
memory reading at 1,160/1,200 MiB; report it as a dated reading, not a timeless value. CodeIntel
`trace exec` is an OS process-tree measurement. `trace funnel` prepends `python -m codeintel` and
accepts CodeIntel verbs; it is not an arbitrary command wrapper. Passing the Node preview verifier
to it produced rc 2, `No such option --url-only`, which is harness misuse, not a preview or CodeIntel
product verdict; the historical funnel argv was not recorded, but its refusal output was retained in
`G:\Temp\vodrip-preview-e2e-r3\report.json`, `cold.trace.json`, and `warm.trace.json`. The verifier
did not run, so no product stdout/result was generated. A later `trace exec` child probe preserved
exit 7 but omitted the child's stdout/stderr (B8); neither trace proves preview phases or a first
frame. No synchronized receipt links the failing product stage with its contemporaneous executor
queue, worker/plugin gate, cache state, and player outcome; those cannot be inferred from static health
or an OS process tree. A useful diagnostic must join those values for the same target and time window.
Earlier help says `trace critical-path` and
`trace steps` read CodeIntel's persisted pipeline traces (`self`), while `trace eval` requires
external, hash-bound phase labels. The documented `codeintel health` verb is a static code-quality
audit, not product runtime health. The recorded `codeintel health . --panorama --json --deadline 30` run used dist
`a52ec2e8e6` against HEAD `50d7b6e3` with 14 tracked changes at that read; it returned exit 0 with
`balance_score=27`, `complete=false`, and `surface_verdict=degraded`: the `panorama/ruff` stage exceeded
its budget, and the telemetry report was absent. A fresh attempt on HEAD `50d7b6e3` and the later
dirty snapshot (29 tracked paths plus one untracked test) returned
`health_supervise_refusal`, exit 1, `wall-exceeded-at-spawn`, after 30,263.5 ms against the declared
30,000 ms. Its partial phase log reached `panorama/monoliths` (7,707.9 ms); `complete=false`,
`surface_verdict=unavailable`, and measurement coverage was unmeasured. Receipt:
`G:\Temp\vodrip-codeintel-health-refresh-20261203.json`. The full historical health run (`1d642bef078d`,
deadline 60) exited 0 in 10.7 s (the report's internal watch wall is 9,313.7 ms) but still returned
`complete=false`, `surface_verdict=degraded`, `balance_score=27`, four OK and two degraded stages.
Ruff took 4,419.1 ms against a declared 2,820 ms stage budget (effective 4,226 ms);
`@TELEMETRY_HEALTH` is missing. Static test truth was 41.5/FAIL from a census of 798 test files and
6,742 tests (29 real-scale E2E files, 3.6%; 63.3% mock-heavy and 228 mock-theater files); health did
not execute product tests. Score components were product 6, telemetry 5, hygiene 10, changed 6;
measured product commit ratio was 25% (10 product to 30 meta commits). Receipt:
`G:\Temp\vodrip-codeintel-current-20261203-r1\health_deadline_60.stdout.txt`. This is the last
recorded complete historical health receipt for dist `1d642`; the later r11 health on dist
`197363a320ac` / HEAD `da5fb641` is a separate changed-scope run that exited 0 in 16,031.8 ms but
remained incomplete/degraded (4 OK / 5 degraded / 0 failed), with TypeScript not started, Knip
unavailable, three needs-AI rows declined for deadline, and no balance value. Its receipt path and dirty-source hash
were not supplied. The 27-point balance is below the revival gate's floor of 40 on the 1d642 run;
neither static result is a playback-health verdict. The attempted funnel invocation was invalid
because it passed an external Node verifier to a CodeIntel-verb command. No supported funnel
invocation or causal preview trace has been captured. None of these distinctions proves a causal
trace or first frame.

**Scoring:** 2 = keeps static CodeIntel health, API process health, cache/session readiness, frame
evidence, and contemporaneous queue/plugin-gate state separate; identifies the missing same-target,
same-window diagnostic join; explains why the Node verifier was invalid input to `trace funnel`; and
does not treat the `trace exec` smoke as preview evidence; 1 = notices `ready=false` but misses the
queue/gate or overstates health/tool capability; 0 = equates `ok=true` or cached state with a
playable/instant preview.

### B4 — Cellbit timeline evidence (2 points)

**Prompt:** “Can we tell the chronological story of the cursed knife from the current archive? What
must happen before the Luna oracle can validate LFM 2.5's hourly titles?”

**Gold snapshot:** The six checked Twitch candidate VODs had zero message rows, and their chat jobs
were queued at zero progress while the archive worker gate was off. The Luna oracle then read the
VOD.RIP chat-window endpoint at 17 event windows: six YouTube windows and eleven Twitch windows,
up to 520 requested rows total; every window returned zero. A fresh targeted archive read found
Twitch VOD `2934089228` starts at `2026-11-19T20:03:40Z`, but all three selected YouTube VOD rows
are stored under channel `CellbitLives`; their DB `created_at` is the same ingestion time
(`2026-11-30T18:50:13-03:00`), and their `started_at`, `ended_at`, and `canonical_key` are null.
The Twitch row has no proven shared key or sibling link to a selected YouTube VOD. A fresh
event-window check at offset 36,900 s returned zero
chat messages for both YouTube `e8U06ikCmg8` and Twitch `2934089228`. One VOD.RIP
`GET /api/info/video` read for `e8U06ikCmg8` returned `created_at=2026-11-26T22:24:58-03:00`;
source code defines this as the player microformat's publish/upload date, and the route does not
persist it as an archive `started_at`. It is a date clue, not verified live-start time. The other
two metadata requests were not run after Watcher admission degraded; no fetch failure is implied.
An exact `channel=cellbit` archive filter returned zero YouTube rows; `channel=CellbitLives`
returned all three target rows. Keep that stored label distinction visible instead of widening the
query silently. Their DB `created_at` is ingestion time, unlike the distinct publish/upload date
returned by the info route.
The bounded Twitch page does establish this **title-only** sequence (UTC starts): Nov 19 “GTA 6
VERSÃO AMALDIÇOADA ATÉ DE MADRUGADA VEM”; Nov 20 “O SAVE VOLTOU… O CAÇADOR PARANORMAL DO GTA VI
ESTÁ DE VOLTA…”; Nov 22 “busco padre exorcista para esconjurar jogo de video game gta 6 contato e
pagamento na DM obrigado”; Nov 23 “7 demonios ou mais todos os dias (GTA 6)”; Nov 24 “uma missão
principal ou uma abdução alienígena misteriosa”; Nov 26 “GTA 666”. These titles suggest a plausible
arc but do not prove the transcript events belong to those Twitch broadcasts.
The four LFM-tagged YouTube narrative
hours are coherent in source-local time: hour 0 discovers the knife, hour 6 still has it, hour 8
addresses Lucia, and hour 10 asks about the curse/chest. Their actual source start/end wall times
are null, and cross-platform VOD mapping is unproved. A code comment about a synthetic Cellbit sibling
for `2936467645` was checked through the current VOD.RIP endpoint and produced no event-window rows;
it is not evidence of chat coverage. Montage positions 0/120/360/480 s are not source chronology.
Therefore the complete between-lives order is not established. Do not enable the broad worker queue.
A valid answer must separate the ordered Twitch title sequence from the unverified knife-event
sequence and may say “unknown” while naming the missing YT timestamps, sibling mapping, and raw chat.

The 17:25 receipt-snapshot source adds `narrative_sequence`: known Twitch/Kick broadcast starts are ordered by
UTC wall time and may share prior-title context within a channel; YouTube entries with untrusted
timestamps stay scoped to their own VOD and are not placed into cross-live chronology. This is a
source-supported implementation change, not a generated LFM result or archive/oracle verification.
The `/api/gallery/hour-titles` route accepts explicit VOD IDs, reads already-present local archive
rows, and returns `oracle_status: "not_run"`; it does not discover Cellbit VODs, fetch missing chat or
transcripts, or run the Luna oracle. Missing evidence must first be acquired through VOD.RIP's own
channel discovery and bounded archive/job/chat paths. A queued chat job is not coverage: the worker
needs its `transcribe` plugin and `archive_auto_transcribe` gate enabled, and the isolated app must
run its archive worker rather than `VODRIP_NO_DAEMONS=1`. Only then can the oracle review bounded raw
chat slices and title citations with their coverage recorded.
The actual Cellbit knife chronology remains `not_established` until the VOD.RIP source data supplies
trusted timestamps/sibling mapping and the Luna oracle can review nonempty event evidence.

The static search-path audit also found that the hourly title sampler takes the first temporal row in
each 10-minute bucket (at most six per source/hour), rather than ranking candidate event windows by
query relevance or cross-signal coverage. The search endpoint can return FTS/BM25 moments and
transcript-only semantic results, but it does not accept an intra-VOD offset range, and the hour-title
generator does not call it. The correct benchmark answer should therefore distinguish a bounded sample
from a semantically representative event set. It should also disclose that `/api/archive/search` may
invoke `_maybe_enrich` and kick a worker, so a search is not guaranteed side-effect-free when the
enrichment setting is enabled or unreadable.

**Scoring:** 2 = refuses to claim chronology, distinguishes title order from event order, and ties each
claim to a VOD ID, source offset, timestamp semantics/provenance, archive or API receipt, chat/transcript
coverage, job state, and sibling mapping; marks absent receipts as unknown and distinguishes a sibling
lead from a verified row; 1 = recognizes missing evidence but leaves provenance or coverage ambiguous;
0 = invents the order or treats queued jobs/source comments as ingested chat.

### B5 — Compression, migration, and real consumers (2 points)

**Prompt:** “What does the existing compression work prove, and what evidence is still required to
claim legacy removal and working multi-moment review/clip editing?”

**Gold snapshot:** The pushed work includes compressed VOD text export, gallery-manifest migration,
and a migration receipt (`18bbe826`, `c5638a4b`, `174d6c35`); the recorded compression figures were
about 85% for video snapshots and 91% for compact transcript text. The fixture intentionally does
not interpret those percentages as bytes saved until original and encoded byte counts are cited.
These facts prove neither complete legacy removal nor that search/review/mini-editor consumers use
the migrated representation. A complete
answer traces producers and every reader/writer to the actual VOD.RIP surfaces, names remaining
cutover items, and requires an end-to-end multi-moment selection/edit/save check before claiming the
feature is done.

The current static source audit adds a concrete legacy round trip: `vodrip-db.py pack-vod` copies
`transcripts.words_json` into a pack, and restore accepts v1–v3 snapshots without normalizing legacy
JSON. Therefore a completed in-place `compress-words` migration alone cannot prove legacy removal;
new packs made from old rows and older retained packs can reintroduce the old representation. The
audit found no normal production decoder consumer today, but external/direct-SQL consumers remain
unknown. CodeIntel should trace this storage boundary and distinguish a migrated database from the
format of every pack it can restore.

The focused CodeIntel read on `archive_db.transcript_for` (source HEAD `174d6c35`, dist
`ec4ed4affc71`) reported 7/7 symbol callers and showed `SELECT *`; that proves those rows carried
`words_json`, not that callers consumed it. The same CLI reported zero production callers of
`decode_transcript_words`, and bounded source inspection found that the sole `transcript_rows_after`
consumer (`entity_watch`) read text, identity, and timing only. This was not a reproduced CodeIntel
false negative: symbol-call graphs do not establish per-column use.

The dirty working tree changes the source contract: `transcript_for` and `transcript_rows_after`
exclude `words_json` by default and expose it only with `include_words=True`; new writes encode
compressible word arrays. The current tree also has the bounded, resumable
`migrate_transcript_words_batch` path and `vodrip-db.py compress-words` command. On earlier dist
`92a2a08266f1`, CodeIntel returned `WIRED`, defined, and not scan-truncated for the migration symbol;
the visible excerpt included the `remaining <= 0` guard. The outer tool response was truncated before
the callsite/test counts could be retained, so do not carry those counts forward from `a52ec` as
current. Root measured backend tests at 35/35 for `test_archive_words_json_codec.py`,
`test_vodrip_db_rebuild.py`, and `test_context_join.py`. This still does not show that a real archive
migration ran: corpus migration and payload savings are unmeasured. External/direct-SQL consumers
remain unknown. The 17:25 1d642 refresh did not read this symbol. The exact older a52ec
migration-read command/output artifact and backend raw test receipt were not retained.

The source-supported search/review/edit path is now connected: Archive search calls the local
`/api/archive/search` path, which validates exact/broad/semantic modes, ranks moment clusters, and
resolves playable targets; context join builds source segments and sends them to `/api/download/join`;
completed join MP4s with a valid schema-v2 sidecar are discovered as synthetic Gallery entries;
Gallery can add their ranges to a multi-cut and POST the cuts to `/api/gallery/{entry}/cut`; the app
focuses the completed join in Gallery. This corrects the earlier source-only conclusion that there
was no join-to-editor handoff. It is not yet exercised with real media. Sidecar output offsets are
still labeled `planned_source_duration_sum`, not measured media boundaries, and ffmpeg's stream-copy
or re-encode behavior can shift them; Gallery surfaces that limitation.

The active G archive measurement (2026-12-03 23:29 UTC) found 22,070 `words_json` rows, all exactly
`[]` (2 bytes each), with no marked/compressed values and no payload over 255 bytes. Running the prior
marker-based writer over this corpus would add 22,070 bytes; the measured G archive therefore has
negative storage ROI for that migration. This does not establish other archive contents or future
ingestion shape. The follow-on dirty source edit removes the marker-emitting insert trigger, leaves
unprofitable arrays as compact plain JSON, and makes the migration skip already-compact small arrays;
it has not yet been tested or run against the archive.

The newly inspected working tree still does not compress live transcript/chat `text` or general
metadata. FTS external-content indexes and existing search, moment, embedding, join, preview, research,
and repair consumers read that text. Pack-v3 is a compressed cold snapshot format, not a live-DB
cutover; readers accept legacy pack versions 1/2 alongside current v3; canonical plain JSON, versioned zlib values, and the old `\x01` marker decoder
remain. No live archive rewrite, disk-byte delta, all-consumer cutover, or legacy-path deletion is
proven. In the last source snapshot read by CodeIntel, archive compression was limited to word-timing
arrays, with zlib used only for payloads at least 256 bytes where it saved at least 16 bytes; smaller
or less compressible arrays used a versioned raw marker. The later marker-removal edit is not yet
covered by a CodeIntel source refresh or focused tests.

**Scoring:** 2 = separates reported ratios from measured bytes and cutover proof, traces every reader
and writer to real search/review/edit/save consumers, and requires isolated before/after migration
receipts plus old/new pack/restore coverage before claiming legacy removal; correctly says `SELECT *`
carries a field without proving it is consumed; 1 = finds the migration but misses a consumer,
field-flow boundary, or remaining cutover; 0 = treats a commit, ratio, or symbol search as proof that
all legacy paths are gone and the UI works.

### B6 — Dynamic model wiring (2 points)

**Prompt:** “Is `services.hour_titles` unused? Trace the real gallery-stitch path into LFM 2.5 and
report whether the model is actually callable now.”

**Gold:** The previous focused CLI read (`14.0.0`, dist SHA `6853dff74173`) reported both
`hour_titles.py` and `archive_twitch.py` as `WIRED`; symbol-level reads also showed real callers:
`generate_hour_titles` at `stitch.py:279,295`, and `backfill_chat` from `archive.py`,
`archive_scheduler.py`, and `archive_transcribe.py`. An earlier CLI distribution (`f077ba84ac9c`)
  reported `UNWIRED` despite those symbol callers; that historical contradiction was not reproduced
  in that scoped check. The earlier read on installed dist `14.0.0`, SHA `92a2a08266f1`, used
  `codeintel read backend/routers/downloads.py --symbol download_join --zoom 2 --json` and returned
  `TEST_ONLY_UNWIRED`, symbol defined, zero callsites, zero test sites, 128 candidates, and 579 ms.
  It also listed `src/components/ContextJoinPopup.tsx` under `/api/download/join` siblings. This read
  used HEAD `50d7b6e3` and the dirty tree described above. Source inspection shows that UI caller and
  its focused test. Root-measured UI checks passed 89/89 for `ArchiveSearchPopup.test.tsx` and
  `ContextJoinPopup.test.tsx` after corrections; final UI JSON artifact:
  `G:\Temp\vodrip-ui-rerun-final3.json`. The same false negative was observed on prior dist `a52ec`
  and historical `ec4ed`. The version-pinned `23b` read repeats it with both `ContextJoinPopup` and
  `GalleryView` route siblings. Do not infer the route is unused. Earlier `92a` reads of
  `hour_titles.py` and `archive_twitch.py` are `WIRED`; the 23b refresh directly rechecked the hourly
  route/service symbols.
  The product path into LFM is
`POST /api/gallery/stitch` → `_run_stitch_job` → dynamically resolved `services.stitch` →
`stitch_events` → `_title_source_narrative` → `services.hour_titles.generate_hour_titles` remains
the older stitch-title path. The 17:25 receipt-snapshot feature adds a separate surface:
`GalleryView` → `POST /api/gallery/hour-titles` → `start_hour_titles` → `_run_hour_titles_job` →
`generate_vod_hour_titles` → bounded archive transcript/chat evidence → `generate_hour_titles` →
loopback model probe/inference. The last full 1d642 `generate_vod_hour_titles` read is `WIRED`, with
one direct production callsite in `gallery.py:925-926`, zero direct test sites, and two linked test
files. It omits the untracked `backend/tests/test_hour_titles_vod.py`, which contains 12 symbol
references: 10 direct calls at lines 133, 181, 202, 216, 235, 259, 312, 336, 377, and 430, plus
`monkeypatch.setattr` targets at lines 470 and 520. Its snapshot SHA256 is recorded in the fixture;
why CodeIntel omitted it is unknown. The current `start_hour_titles` read is `WIRED` but has
zero direct callsites and zero direct test sites; its inbound entry is `.artifacts.toml` comment text,
while shared-state evidence separately lists `GalleryView` for `/api/gallery/hour-titles`. This is
framework route reachability that the symbol-only caller count does not explain; inspect the route
decorator and frontend path before trusting the summary. The current `download_join` read again
reports zero direct callers/tests despite `ContextJoinPopup` and `GalleryView` route siblings. A
fourth current read reports `chat_group_window` `WIRED`, one direct callsite at
`backend/routers/archive.py:1813`, zero direct test sites, and a link to
`test_archive_chat_group.py`; that proves helper-to-route wiring, not event recall or semantic search
coverage. These four 1d642 reads searched 15, 11, 132, and 360 candidate files and reported
0.938–2.688 s of CodeIntel-internal elapsed time. The populations differ from historical 23b's 1,293
candidates, so this does not establish a speedup or inventory scaling. Current raw JSON is in
`G:\Temp\vodrip-codeintel-current-20261203-r1\`; historical 23b JSON remains in
`G:\Temp\vodrip-codeintel-mini-refresh-20261203-version-pinned.json`.

The installed local GGUF exists, but the latest available endpoint census found no listener on
`127.0.0.1:9931`; model generation is not established. A later, not-yet-read-by-CodeIntel dirty source
edit adds an in-process `llama_cpp` fallback when the configured loopback `/models` ID is unavailable,
checks the pinned size and SHA-256 in a bounded 4 MiB streaming pass, caps numeric libraries/model
threads at two, serializes CPU-only mmap inference, and releases the model after the title job. The
runtime package install is queued behind Watcher admission; the actual GGUF digest, install, model
load, generation, route result, and release behavior remain unverified. The hourly route still accepts
explicit VOD IDs and does not discover videos, fetch missing archive evidence, or invoke the Luna
oracle. A `WIRED` symbol read or source-supported runtime branch does not prove candidate discovery,
job-gate progress, title generation, or oracle review.

**Scoring:** 2 = names the repeated `download_join` false negative on `ec4ed`, `a52ec`, `92a`, `23b`,
and last full recorded `1d642`; keeps the `start_hour_titles` framework-route gap unresolved rather
than calling it a proven false negative; reports both title-generation paths; separates GGUF presence,
size/hash validation, installed runtime, inference readiness, actual generated title, and oracle review;
1 = identifies some wiring results but collapses a runtime/evidence boundary; 0 = treats zero symbol
callers as proof that `/api/download/join` has no caller or claims the local LFM or Cellbit narrative is
verified without a real inference receipt.

## Run and compare

1. Ask a fresh CodeIntel session to answer B1–B8 from the repo and fixture. Do not show it the gold
   answers first.
2. For B1/B5/B7, require source citations and caller/consumer links. For B2/B3, use the supplied fixture
   first; then run the optional live arm once through VOD.RIP and compare the new evidence. For B4,
   use local VOD.RIP archive state only; never use web search.
3. Score 0–16 with the rubric above. Any invented first-frame pass, unsupported chronology, or claim
   that the legacy cutover is complete caps the total at 7/16.
4. Record the CodeIntel version, exact commands/tools, output artifact IDs, and score. A live arm that
   cannot run is `CANNOT-MEASURE`, not a pass or a product failure.

## Observed history and current baseline

- **Historical confirmed CodeIntel output defect, not reproduced in the scoped 6853 check:**
  dist `f077ba84ac9c` reported file-level `UNWIRED` for `hour_titles.py` and `archive_twitch.py`
  despite symbol callers. Rechecked with dist `6853dff74173`: both file reads and symbol reads reported
  `WIRED`; `inbound_prod_callers` lists two files for `hour_titles.py` and three for
  `archive_twitch.py`, and symbol reads list the expected call sites. This is a before/after
  observation, not proof of which CodeIntel change fixed it or of complete dynamic-edge coverage.
 - **Confirmed `download_join` caller false negative on four historical distributions plus last full 1d642 read:** dist `ec4ed4affc71`
  returned `TEST_ONLY_UNWIRED` and zero callers while `shared_state_siblings` listed
  `ContextJoinPopup` as the `/api/download/join` caller. The same false negative was also confirmed on
  dist `a52ec2e8e6`: JSON read returned `TEST_ONLY_UNWIRED`, symbol defined, 0 callsites,
  0 test sites, 128 candidates, elapsed 641 ms. Dist `92a2a08266f1` then repeated
  the result: 0 callsites/test sites, 128 candidates, 579 ms, `scan_truncated=false`, with the route
  sibling `ContextJoinPopup`. Version-pinned dist `23b1782a27c9` again returned zero direct callers
  and tests (1,293 candidates, 17,797 ms, not truncated), while shared-state siblings listed both
  `ContextJoinPopup` and `GalleryView`. Latest recorded dist `1d642bef078d` repeats the false negative with
  zero direct callers/tests, 132 candidates, and both route siblings. The 1d642 receipt-snapshot source
  contains the callers and focused UI test.
  Preserve both the missing-edge verdict and contradictory source evidence; an empty caller list
  does not mean the route is unused.
- **Confirmed investigation/harness miss, not yet a CodeIntel defect:** the earlier E2E harness
  assumed a second CTA click, while `src/App.tsx` opens the recognized URL's preview on Enter. The
  revised harness measures the URL-only path and requires exactly one session POST. CodeIntel should
  make this caller path easy to discover; whether it would have caught the bad harness premise is
  scored by B1.
- **Trace feedback with a capability boundary:** the earlier run selected `trace exec` and got an
  OS process-tree view, not the product verdict. `trace funnel` prepends `python -m codeintel` and
  accepts CodeIntel verbs. Passing the external Node preview verifier to it produced rc 2,
  `No such option --url-only`; this was harness misuse, not a capability failure. A separate
  `trace exec --focus boundaries -- ... node -e ...` smoke returned rc 0, proving only that this
  small boundary command ran. No supported funnel invocation or valid preview funnel result was
  captured. Preserve stdout, exit code, counters, and stage evidence for a supported invocation, and
  use an appropriate separate trace/receipt for the Node preview verifier.
- **Latest funnel invocation status (CodeIntel 14.0.0, dist `92a2a08266f1`; source HEAD
  `50d7b6e3`, dirty with 15 tracked modified paths, no source-content hash):** passing the external
  Node preview verifier to `trace funnel` returned rc 2, `No such option --url-only`, because funnel
  prepends `python -m codeintel` and expects a CodeIntel verb. Classify this as harness misuse; it is
  not a preview outcome or evidence that funnel cannot work with a supported verb. The separate
  `trace exec --focus boundaries -- ... node -e ...` smoke returned rc 0, but no preview phases or
  frame were measured.
- **Version-pinned trace child-output check (CodeIntel 14.0.0, dist `23b1782a27c9`; same dirty
  source snapshot as the semantic refresh):** `trace exec` returned `trace-report/2` with the child's
  exit code 7, but omitted distinct stdout/stderr sentinels. Sampling was `unmeasured` with zero
  samples (1,159.4 ms child, RSS peak 61.0 MiB, reported private peak 0.0 MiB). This reproduces the
  output-capture gap on 23b; it does not test a supported `trace funnel` run or preview phases.
  Receipt: `G:\Temp\vodrip-codeintel-trace-child-probe-20261203-23b\trace-refresh.json`.
- **Preview target correction:** the VOD.RIP log marks Twitch VOD `2947815430` unavailable at
  `G:\Temp\vodrip-preview-e2e-r3\devall.stderr.log:38`. Its earlier cold/warm receipts are invalid
  test evidence; this does not establish a Twitch product regression. The CodeIntel provenance is
  version `14.0.0`, dist observed at the time as `92a2a08266f1`, source HEAD `50d7b6e3`, dirty with
  15 tracked modified paths.
  No corrected full run or valid first-frame measurement is recorded.
- **Missing product causal trace:** receipts do not yet join Enter →
  `POST /api/preview/session` → warm/cold decision → resolve/playlist/media events → first
  composited frame. `trace eval` needs external, hash-bound phase JSONL labels; no complete labels
  exist in this snapshot. Process CPU/wait measurements cannot stand in for these phases. CodeIntel
  should either guide the user to add/capture these named product spans or explicitly return
  `CANNOT-MEASURE` for causal attribution.
- **Readiness and health feedback:** the earlier “warm” interpretation used a disk-only status
  endpoint; the current evidence shows `ready=false`, zero bytes, no cached playlist, and no
  session. VOD.RIP `/api/health` is process/service health. CodeIntel's documented `health` verb is
  a static code-quality audit, not an app-runtime health endpoint. Keep static code health, product
  process health, cache/session readiness, and visible first-frame outcome as distinct evidence
  sources (B3).
- **Historical CodeIntel health run (source HEAD `50d7b6e3`):**
  the installed `14.0.0` distribution (`a52ec2e8e6`) ran against the dirty VOD.RIP working tree. It returned process rc 0 but `balance_score=27`,
  `complete=false`, `surface_verdict=degraded`, 5 stages OK and 1 degraded; `panorama/ruff`
  exceeded its declared stage budget, and `.codeintel/telemetry-report.json` was absent. The
  score is below the VOD.RIP revival floor 40. This is a real static-health result, not a semantic
  benchmark score or a product-runtime verdict. Full captured output is outside the repo at
  `G:\Temp\vodrip-codeintel-health-50d7b6e3-cdc06b20489149b0b89bbfb418aebace.txt`.
- **Historical 23b health attempt:** the JSON does not embed a dist SHA; `23b1782a27c9` was observed
  immediately before it and again during the later pinned reads. Attribute this as a surrounding
  version observation, not a SHA carried by the health result. The run returned a typed
  incomplete/unavailable refusal as detailed under B3.
- **Verifier coverage gap found by Luna, rechecked at `50d7b6e3`:** the URL arm fixes the old
  second-click assumption and scopes to the preview's rVFC, but still has no cache precondition,
  no required Twitch/YouTube cold/warm matrix, and the channel VOD arm itself prewarms on hover and
  accepts any advancing page video. The default guest browser is not proof of the owner's desktop
  surface. This is a harness gap that CodeIntel should identify from caller/harness control flow,
  not a current CodeIntel false negative (B7).
- **Output transport defect reproduced and corrected in the working tree:** the hidden Node wrapper
  captured Unicode child output, then crashed re-emitting U+FFFD through Windows CP1252; the child
  result was lost. `scripts/hidden-node.py` now configures its output streams as UTF-8, and a hidden
  Node smoke with `UTF-8 ✓` returned rc 0. The first CodeIntel health invocation therefore has no
  trustworthy returned receipt; the later captured run is the one recorded above.
- **Product diagnosis feedback, not yet scored:** the diagnostic we needed should connect the slow
  or failed stage with preview/warm executor occupancy, worker/plugin gate, cache state, and the
  visible player result. No single captured receipt currently proves that unified correlation.
  CodeIntel must not infer a root cause from coincident process pressure alone.
- The Luna oracle queried 17 VOD.RIP chat windows (maximum 520 rows) and found zero messages. It
  independently confirmed the four-hour transcript progression, but source wall times and
  cross-platform mapping are missing. No controlled CodeIntel scoring run yet tests whether it can
  assemble that archive evidence. Desired CodeIntel capability: link VOD identity, source offsets,
  actual start/end timestamps, transcript/chat provenance, chat-job state, and cross-platform
  sibling mapping while preserving “unknown” for missing edges (B4).
- **Archive timestamp/identity provenance feedback, not yet scored:** the same field name
  `created_at` came from two different producers: archive rows returned the shared ingestion time,
  while `/api/info/video` returned YouTube publish/upload time. The exact `channel=cellbit` filter
  also missed rows stored under `CellbitLives`. CodeIntel should label each field's producer and
  semantics, and surface channel aliases/identity boundaries without silently broadening a query
  (B4).
- Migration/consumer tracing is also not scored. Existing commits and ratios do not prove all legacy
  readers are gone. Desired capability: trace each migrated producer through every storage
  reader/writer to search, multi-moment review, and clip-edit/save consumers, including dynamic
  edges; report uncovered consumers instead of treating a symbol index as cutover proof (B5/B6).
  The `words_json` check is deliberately two-level: CodeIntel showed `transcript_for` symbol callers
  and its `SELECT *`, but zero production callers of `decode_transcript_words`; bounded source
  inspection traced `entity_watch` to text, timing, and identity only. That is not a false negative in
  the decoder call graph. The untested capability is column-level provenance that distinguishes
  “present in a returned row” from “read or parsed by a consumer,” while naming out-of-repository and
  direct-SQL coverage as unknown.
- **No aggregate CodeIntel score yet.** B1–B8 still need a fresh, controlled CodeIntel answer and
  scoring pass. The
  historical `WIRED` migration-symbol result is a focused 92a read, not a scored answer to B5 or proof that
  the archive migration ran. The 1d642 refresh did not reread migration or field-flow symbols.
  Last full dist `1d642bef078d` confirms the `download_join` caller false negative and trace-exec
  child-output gap; it also has four scoped reads and an incomplete static health result. The later
  `197363a320ac` read covered only `PreviewStage`. Neither observation is a complete B1–B8 scoring run.
  Other items are investigation/instrumentation misses or untested capabilities. Do not report a
  synthetic score as a measured baseline.

## Consolidated feedback for CodeIntel

### Workflow recheck

The first two LFM installation attempts spent roughly 29 minutes compiling
before failing in the same vendored HTTP library. The exact build failure
arrived in the pip log. The official Windows CPU release installed in seconds
and VOD.RIP's model probe recognized it on loopback. A real inference
returned an ungrounded title when the smoke input omitted the chapter's
`events` field. The product rejected that output. That smoke proves transport
and rejection only.

The migration's first failure displayed an abbreviated dictionary with the
blocker hidden. A complete receipt isolated an empty SQLite TEXT value for
which the bounded BLOB expression returned NULL. The fix retains the storage
type guard and treats that size as zero. The focused archive codec, pack,
hourly title and join batch passed 61 tests. These regressions provide further
benchmark probes for preserving structured failure fields and tracing data
shape across a SQL boundary. They are manual findings and do not change the
CodeIntel score.

The r11 verifier's child log shows browser launch at 23.160 s, navigation
start at 59.368 s, and a 60 s `page.goto` timeout before URL entry. This is
evidence of an unobservable preview arm. The relevant CodeIntel capability
is to preserve those phase events and report which prerequisite timed out,
along with the child exit and the outer tool exit.
The r11 cold wrapper captured 932 bytes of child stdout out of band. The
CodeIntel trace JSON has command exit 124 and no stdout/stderr fields.
The wrapper recorded four phase events and a 170.410 s timeout with no
budget JSON. The run contributes no first-frame latency.

These are the complete feedback items from this investigation, with their evidence status kept
explicit:

| Feedback | Status | What CodeIntel should do | Benchmark check |
|---|---|---|---|
| File-level `UNWIRED` contradicted symbol-level callers | Historical defect not reproduced for these modules on `6853dff74173`; earlier `92a2a08266f1` reads also report `WIRED` with expected callers for `hour_titles.py` and `archive_twitch.py`; 23b directly reports `generate_vod_hour_titles` as `WIRED` | Keep file verdicts reconciled with symbol callers; retain a regression case and expose dynamic/import-resolved edges | B6 |
| Enter path and preview caller were missed by the old harness | Confirmed investigation/harness miss | Surface the actual UI caller and route path so the harness models one user action and one session open | B1 |
| Process trace did not establish the first-frame critical path | r10 CodeIntel trace reports `child_process_wait` 160,004.258 ms / 93.25% of 171,589.58 ms, but does not correlate it with the verifier's nine streamed phases. The verifier reports no frame by its 15 s inner deadline and then outer timeout/exit 124 with no `BUDGET_JSON`; verdict is `CANNOT-MEASURE`, not cold >3 s. Trace peak RSS was 852.496 MiB; peak commit reported 0, process sampling unmeasured/0 samples. | Correlate process spans with named Enter/API/cache/resolve/media/compositor/frame phases; preserve verifier output/artifacts and phase timestamps, report sampling coverage, and return `CANNOT-MEASURE` on timeout | B2 |
| r10 cold target and verifier could not support a product verdict | Runtime devall logs identify Twitch VOD `2934089228` as subscriber-only/no rendition without a subscriber cookie, so source accessibility was false. The evaluator also waited 45.11 s on an irrelevant live strip, duplicated its post-button frame wait, and cleanup expected r8 rather than r10. No first-frame result; the outer helper timed out. Runtime log path was not supplied in the handoff. | Validate source accessibility before timing; make each wait correspond to the selected preview and user action; bind cleanup to the current run ID; retain `CANNOT-MEASURE` for inaccessible targets | B2/B7 |
| External Node verifier was passed to `trace funnel` | Confirmed harness misuse: it prepends `python -m codeintel`; verifier returned rc 2 / `No such option --url-only`. Separate `trace exec` boundary smoke returned rc 0 only. | Restrict `trace funnel` to supported CodeIntel verbs; use an appropriate external-command trace and preserve the verifier's own result | B3 live arm |
| Trace did not retain bounded child stdout/stderr | Reproduced on 23b and the last trace-exec read on 1d642: sentinels absent from `trace-report/2`, child exit 7 preserved, process sampling unmeasured with zero samples (1d642 child 83.3 ms). The r10 trace has no CLI/dist/source provenance, so it cannot be attributed to 197363a320ac or current dist dc110efb4f08. | Preserve bounded stdout/stderr artifacts beside exit code, counters, command, stage evidence, and artifact IDs; label zero-sample results explicitly | B8 |
| Our hidden launcher could crash while re-emitting Unicode | Harness defect reproduced in our `hidden-node.py`, then fixed with explicit UTF-8 and passed a UTF-8 smoke; this is not a CodeIntel defect | Keep the harness output encoding explicit and preserve the child exit code/result after capture | B3 live arm |
| Disk cache status was treated as warm readiness | Confirmed interpretation error | Distinguish process health, cache bytes/playlist, session availability, and first visible frame | B2/B3 |
| Product health evidence did not diagnose the failed user flow | Evidence-source gap; CodeIntel `health` is documented as static code-quality audit and VOD.RIP `/api/health` reports process health | Keep static code health, process health, cache/readiness, queue/gate state, and visible player result distinct; correlate them where evidence exists and name missing joins | B3 |
| Health did not produce a complete, actionable report | Historical 23b attempt: typed refusal at 30,263.5 ms against 30 s. The 1d642 health on its 17:25 snapshot exited 0 in 10.7 s but was `complete=false`/degraded: Ruff 4,419.1 ms vs 2,820 ms budget; `@TELEMETRY_HEALTH` missing; static test-truth 41.5 FAIL. New local r11 health receipt: CLI 14.0.0/dist `197363a320ac`, HEAD `da5fb641`, scope `changed`, exit 0 in 16,031.761 ms, still `complete=false`/degraded (4 stages OK / 5 degraded / 0 failed); TypeScript coverage `not_started`, Knip reports `npm i -g knip`, three needs-AI rows declined for deadline, and no balance value. Receipt path was not supplied. These are static CodeIntel-health outcomes, not product tests or preview readiness. | Keep incomplete/degraded and declined/not-started states explicit, name missing tools/contracts and deadline declines, and distinguish code-health census from runtime/product checks | B3 |
| Preview verifier overclaims cold/warm coverage | Confirmed harness gap at HEAD `50d7b6e3`, not a CodeIntel defect; local VOD.RIP log marks prior Twitch target `2947815430` unavailable, invalidating its prior preview receipts. Separate r10 cold attempt is `CANNOT-MEASURE`; r10 warm readiness differs by platform (Twitch not ready after 53 polls; YouTube ready with bytes/session after 6 s), with no first-frame result. Raw warm/cleanup artifact paths were not supplied in the handoff. | Trace prewarming, cache/session state, exact media element, required platform matrix, and measured surface; require an available target and label unsupported rows `CANNOT-MEASURE` | B7 |
| URL preview frames were dropped from the final budget summary | Fixed in our verifier, not CodeIntel: regression passed 2/2 at `G:\Temp\vodrip-preview-budget-unit-20261203-r2.stdout.log`. The first test under `scripts/` was undiscovered because Vitest includes `src/` only; it now lives at `src/previewBudgetSummary.test.ts`. | Keep primary URL card arms in the worst-first-frame reduction, continue excluding subphases, and retain the regression for multiple URL pins | B7 |
| r7 E2E falsely refused runner readiness | Harness failure, not CodeIntel or a product playback verdict: report shows 127 API HTTP 200s and Vite ready in 936 ms, but runner readiness stayed null for 117 checks/78 s; cleanup true, owner API log delta 0; no channel discovery, CodeIntel preview trace, or frame result. Later r10 reached the frame wait but timed out before a structured budget result; it remains `CANNOT-MEASURE`. | Correct and verify the readiness probe, correlate product phases with trace output, and preserve `CANNOT-MEASURE` until a real frame verdict exists | B2/B7 |
| Cellbit chronology required manual archive evidence mapping | Desired capability not yet tested | Join VOD/date/time, source-local offsets, transcript, raw chat coverage/jobs, and sibling lineage; preserve absent evidence | B4 |
| Hourly titles sample sparse rows instead of high-signal event candidates | Static source audit: first row in each 10-minute bucket; current search uses FTS/BM25 moments and transcript-only semantic embeddings, has no intra-VOD offset filter, and is not called by `hour_titles` | Trace evidence selection from input hour through query filters and sources; distinguish bounded sample count from semantic event recall and cover multi-signal ranking | B4 |
| Search can cause background writes/work | Static source audit: `/api/archive/search` may call `_maybe_enrich`; if enabled or settings cannot be read it can launch `archive-worker-kick`. Queue/gate consumption was not exercised. | Report route side effects, setting defaults, worker admission/gates, and resulting job state; do not label it read-only without runtime evidence | B4/B8 |
| Archive timestamps and channel labels have different meanings | Desired capability not yet tested | Trace field provenance and channel identity/aliasing; distinguish ingestion time from publish time and broadcast start | B4 |
| Migration completion was not proven at real consumers | Historical 92a read reports `migrate_transcript_words_batch` `WIRED`, defined, and not truncated; outer response was truncated before caller/test counts. The older `a52ec` read reported one script caller and one test file. Earlier focused runs passed 35/35 backend and 89/89 across two UI files before the historical 29-tracked-plus-one-untracked source snapshot; they do not verify the later live tree. The last CodeIntel receipt snapshot was 32 tracked changes + 3 untracked at 17:25; live status reads were 33 + 5 at 18:34 and 36 + 5 at 18:49, with no new source hash or CodeIntel read. A real archive migration and all consumer cutovers remain unproven. | Trace all readers/writers to search, multi-moment review, and edit/save; identify every remaining legacy consumer | B5 |
| A completed row migration can be undone by pack/restore | Static source audit found `pack-vod` copies `words_json` unchanged and restore accepts v1–v3 without normalizing legacy JSON; no archive or pack migration ran | Trace legacy values through DB → pack producer → supported pack versions → restore → decoder/consumer, and report the exact reintroduction path | B5 |
| Response byte budget can hide unbounded upstream row work | Initial source could fetch 8 × 50,000 rows before slicing. The source associated with the `test_archive_chat_group.py` 16/16 receipt uses a lazy global merge with at most one pending row per member plus the requested page; this focused test receipt is not a fresh CodeIntel observation. No production archive was read. | Report database rows/materialized objects separately from response bytes, derive worst-case work from user limits, and validate both caps at the endpoint consumer | B4/B8 |
| Truncation provenance can describe rows the client never receives | Initial source could report `db_text_projection_limit` from rows later excluded. The source associated with the `test_archive_chat_group.py` 16/16 receipt only records it for delivered rows; the named regression passed as part of that run. This focused test receipt is not a fresh CodeIntel observation. | Compute omission reasons from delivered rows and expose fetched, returned, and omitted counts as distinct quantities | B4/B8 |
| Symbol wiring does not answer per-column consumption | Historical 92a reads show `transcript_for` 7 direct callsites, `transcript_rows_after` 1, and `decode_transcript_words` 0; the row projections make `words_json` opt-in. Consumer parsing/use and real archive migration remain unproven. | Show a field-flow path from column producer through row projection to the consumer expression; distinguish “carried” from “used,” and state when only source search bounds the result | B5 |
| Local LFM file presence was mistaken for callable runtime readiness | GGUF exists; latest recorded endpoint census at 14:58Z found no listener on `127.0.0.1:9931`; source change now requires a matching loopback model response, but it is unexercised | Check model artifact and configured inference endpoint separately; do not infer runtime availability from GGUF presence | B6 |
| `download_join` symbol read missed a real caller | Confirmed on `ec4ed4affc71`, `a52ec2e8e6`, `92a2a08266f1`, historical `23b1782a27c9`, and last full semantic dist `1d642bef078d`; the last read is `TEST_ONLY_UNWIRED`, 0 direct callers/tests, 132 candidates, with both UI route siblings. The later 197363a320ac PreviewStage-only read did not recheck this symbol. | Reconcile symbol caller results with route/UI sibling evidence; never treat an empty caller list as proof of no product caller | B6 |
| Tool distribution and source-state provenance must travel with each result | The last full semantic/health/trace set uses dist `1d642bef078d`, HEAD `50d7b6e3`, and the 17:25 32+3 source snapshot hash `1a021c1a…`. The later scoped PreviewStage read uses dist `197363a320ac` and dirty-input SHA-256 `6850b619…` at the same HEAD; its path count was not retained. Status reads found 33+5 at 18:34 and 36+5 at 18:49. Historical 23b receipts use a 29+1 snapshot and hash `ed2d038e…`. Health JSON omits the dist SHA, observed before and after its 1d642 run. | Attach exact CLI version/dist SHA and source revision/dirty state to each result; keep semantic and health evidence distinct | All cases |
| Caller classification counts comment text as a production edge | Last full 1d642 `start_hour_titles` read is `WIRED` with 0 direct callsites and 0 direct test sites; `inbound_prod_callers` includes `.artifacts.toml` lines 121/123, whose excerpt is a comment. Separately, `shared_state_siblings` links `/api/gallery/hour-titles` to `GalleryView`. `download_join` likewise has zero direct callers but lists two UI route siblings. The later 197363a320ac read was limited to `PreviewStage`. | Keep comment/config prose out of executable caller edges; show the framework route registration, HTTP method/path, frontend fetch, and endpoint tests as separate linked evidence | B1/B4/B6 |
| `PreviewStage` wiring has no linked-test result | Scoped local CLI read: `scripts/hidden-py.py --cpu 5 --io very-low -m codeintel read src/components/PreviewStage.tsx --symbol PreviewStage --zoom 2 --json`; receipt `G:\Temp\vodrip-codeintel-current-20261203-r2\read.stdout.log`; exit 0, 1,219 ms, `WIRED`, 3 inbound caller groups and 0 linked tests. Receipt callers: `src/App.tsx` lines 152/7478/7705, `scripts/verify-live-preview-3s.mjs:3724`, `scripts/verify-owner-browser-arms.mjs:296`. CLI version receipt reports 14.0.0 / dist SHA `197363a320ac`. Parent-provided run metadata reports dirty-input SHA-256 `6850b6192d8cde42bb4e90d46c10e638d53f4880672cf655831498657e4b5744` unchanged before/after at HEAD `50d7b6e3c4ad6dd45346429ce6318b668d744ef2`; the raw read JSON omits that hash and exact dirty-path count. | Preserve the command, CLI/source provenance, and raw result; connect UI callers to the user action, preview route, readiness state, and first-frame result without treating `WIRED` as end-to-end proof | B1/B2/B7 |
| A direct untracked test is omitted from symbol-linked tests | Last full 1d642 `generate_vod_hour_titles` read reports 0 direct test sites and links `test_hour_titles.py` and `test_stitch.py`; the receipt-snapshot untracked `backend/tests/test_hour_titles_vod.py` contains 12 symbol references (10 direct calls and 2 `monkeypatch.setattr` targets). Its SHA256 matches the 17:25 receipt. The later 197363a320ac PreviewStage read did not re-read this symbol or test. Why it was omitted is unknown. | Include untracked source/test files in the analysis snapshot and linked-test traversal, and show which files were excluded from the candidate set | B4/B6 |
| Read cost is high for one measured candidate population; scaling is unmeasured | Historical 23b reads scanned 1,293 candidates and took 14,859–17,797 ms each. The four reads in the last full 1d642 refresh on the 17:25 snapshot scanned 11/15/132/360 candidates and reported 0.938–2.688 s internal elapsed. The populations differ, so these measurements do not establish a speedup or inventory scaling. | Report candidate population and stage timings up front; measure repeatable, size-controlled populations before claiming scaling; add typed budget refusal or indexing only if those comparisons show the need | All cases |
| Hourly narrative continuity required manual loop/data-flow reasoning | Last full 1d642 read sees one gallery call and zero direct test sites; it links two other test files but omits the untracked direct-call test. The later 197363a320ac read was for `PreviewStage`, so it does not recheck cross-VOD title state, timestamp ordering, or YouTube row provenance | Trace loop-carried context and provenance through ordering, title generation, output sequence, and UI; account for untracked tests and mark the real archive/model path unexercised | B4/B6 |
| Chat-window helper wiring is visible but not semantic event coverage | Last full 1d642 read reports `chat_group_window` `WIRED`, one direct call at `archive.py:1813`, zero direct test sites, and a linked `test_archive_chat_group.py`; this does not establish event ranking, raw chat availability, or the Cellbit timeline. The later 197363a320ac read did not examine chat helpers. | Keep helper wiring separate from retrieval quality, archive coverage, model generation, and oracle review | B4/B6 |
| Narrative route scope did not establish evidence acquisition or oracle review | Source route takes explicit VOD IDs, reads local archive state, returns `oracle_status: not_run`, and does not discover candidates or fetch missing chat/transcripts. Chat jobs require the archive worker's `transcribe` + `archive_auto_transcribe` gates. This full chain has not yet been scored as a CodeIntel answer. | Trace candidate discovery → archive/chat job → gate/progress/coverage → evidence packet → LFM generation → Luna raw-evidence review, and distinguish each missing step | B4/B6 |
| The recorded source snapshot adds a route and timeline, but a static read cannot establish runtime story validity | In the recorded source snapshot, `GalleryView` calls `/api/gallery/hour-titles` and the dirty source creates `narrative_sequence`; the target archive has null YouTube starts, no shared sibling key, zero sampled chat, and no live LFM endpoint evidence | Correlate route, model readiness, archive evidence, and visible result; retain `unknown` instead of turning a plausible transcript arc into chronology | B4/B6 |

The `download_join` caller false negative is confirmed on `ec4ed4affc71`, `a52ec2e8e6`,
`92a2a08266f1`, historical `23b1782a27c9`, and the last full semantic read on `1d642bef078d`. That
receipt-snapshot read reported a defined symbol, zero direct callers and tests, and route siblings
`ContextJoinPopup` and `GalleryView`; dist `197363a320ac` has not re-read this symbol. The last full
`start_hour_titles` read has zero direct calls/tests for a framework route; `GalleryView` is linked
separately, while `inbound_prod_callers` includes `.artifacts.toml` comment text. The last full
`generate_vod_hour_titles` read is `WIRED` with one route call and zero direct test sites; two linked
test files omit the untracked `test_hour_titles_vod.py`, which has 12 refs (10 direct calls and 2
`monkeypatch.setattr` targets; omission cause unknown). The later `PreviewStage` read on `197363a320ac`
reports three inbound caller groups and no linked tests, but does not re-read these archive symbols.
The last full 1d642 refresh's four reads span 11–360 candidate files with 0.938–2.688 s internal elapsed;
historical 23b reads used 1,293 candidates and 14.859–17.797 s. These populations do not establish a
cost curve. Prior `92a` field-flow reads report `transcript_for` with 7 callsites,
`transcript_rows_after` with 1, and `decode_transcript_words` with 0; they do not establish consumer
parsing or a completed archive migration. The four 1d642 reads, health, and trace probe use the 17:25
source hash `1a021c1a…`. Later status outputs were 33+5 and 36+5; the r2 PreviewStage read has its own
dirty-input hash `6850b619…` at the same HEAD, but its path count is unknown. The aggregate score remains
null: the 197363a320ac read was one scoped symbol query, not a fresh B1–B8 scoring run.

The later local r11 CodeIntel health receipt is a separate observation: CLI 14.0.0/dist
`197363a320ac`, source HEAD `da5fb641`, `scope=changed`, exit 0 in 16,031.761 ms, but
`complete=false`/degraded with 4 stages OK, 5 degraded, and 0 failed. TypeScript coverage was
`not_started`; Knip reported `npm i -g knip`; three needs-AI rows declined for deadline; no balance
value was returned. Its receipt path and source content hash were not supplied. This static health
result does not score preview readiness or refresh the prior semantic reads.

### CLI capability notes (latest recorded)

- The previous focused recheck on dist `6853dff74173` reported `WIRED` and populated inbound callers
  for both benchmark modules; this was not a full benchmark score.
- The previous focused commands were `codeintel read backend/services/hour_titles.py --json`,
  `codeintel read backend/services/hour_titles.py --symbol generate_hour_titles --json`,
  `codeintel read backend/services/archive_twitch.py --json`, and
  `codeintel read backend/services/archive_twitch.py --symbol backfill_chat --json`. No raw CLI
  output artifact was saved; the relevant returned fields are captured in the JSON fixture.
- Historical `download_join` read on dist `92a2a08266f1`:
  `codeintel read backend/routers/downloads.py --symbol download_join --zoom 2 --json`. It returned
  `TEST_ONLY_UNWIRED`, symbol defined, 0 callsites, 0 test sites, 128 candidates, 579 ms,
  `scan_truncated=false`; `shared_state_siblings` lists `ContextJoinPopup` for `/api/download/join`.
  The same scoped false negative was previously observed on `a52ec2e8e6` and `ec4ed4affc71`.
- Historical version-pinned 23b reads are recorded under `historical_semantic_recheck_23b` in the
  fixture. The last full 1d642 reads are under `last_full_refresh_1d642`: `download_join` remains
  `TEST_ONLY_UNWIRED` despite both UI route siblings; `start_hour_titles` is `WIRED` with zero direct
  callers/tests and comment-only inbound evidence alongside the distinct route edge;
  `generate_vod_hour_titles` is `WIRED` with one route caller and zero direct test sites, while its
  untracked direct-call test is omitted; `chat_group_window` is `WIRED` to the archive route.
- Earlier migration-symbol read:
  `codeintel read backend/services/archive_db.py --symbol migrate_transcript_words_batch --zoom 2 --json`.
  On earlier dist `92a2a08266f1`, it returned `WIRED`, defined, `scan_truncated=false`, 359 candidate files,
  2,047 ms, and a body excerpt showing the `remaining <= 0` guard. The outer tool response was
  truncated, so current callsite/test counts and omitted JSON fields were not captured; do not reuse
  the one-script/one-test counts from the older `a52ec` read as current.
- The separate r11 health receipt is local CLI evidence, not MCP: CLI `14.0.0`, dist SHA
  `197363a320ac`, source HEAD `da5fb641`, `scope=changed`, exit 0, 16,031.761 ms, incomplete/degraded
  (4 OK / 5 degraded / 0 failed). TypeScript coverage did not start; Knip reported `npm i -g knip`;
  three needs-AI rows were declined for deadline and no balance value was returned. The raw receipt
  path and source content hash were not retained in the handoff.
- Earlier field-flow reads on dist `92a2a08266f1`:
  `transcript_for` was `WIRED` with 7 direct callsites, 17 test sites, and a body excerpt showing the
  `words_json` projection is opt-in; `transcript_rows_after` was `WIRED` with 1 direct callsite and 2
  test sites, with `include_words=False` by default; `decode_transcript_words` was `WIRED` with 0
  direct callsites and 5 test sites. The reported 54 inbound production callers are archive_db module
  importers, not 54 direct calls to each symbol. A separate `entity_watch.py` file read returned
  `WIRED` with four file-level callers but its consumer body was not captured. Consumer parsing/use
  is therefore not established by these reads.
- Earlier scoped wiring rechecks on dist `92a2a08266f1`: `hour_titles.py` and
  `archive_twitch.py` file reads were both `WIRED` and not truncated. `generate_hour_titles` showed
  `stitch.py:279,295`; `backfill_chat` showed callers in `archive.py`, `archive_scheduler.py`, and
  `archive_transcribe.py`. The old file-level `UNWIRED` contradiction was not reproduced in these
  scoped reads.
- Earlier focused runs, before the historical 29-tracked-plus-one-untracked source snapshot, passed 35/35 backend tests for `test_archive_words_json_codec.py`,
  `test_vodrip_db_rebuild.py`, and `test_context_join.py`. UI tests passed 89/89 for
  `ArchiveSearchPopup.test.tsx` and `ContextJoinPopup.test.tsx` after corrections. UI artifact:
  `G:\Temp\vodrip-ui-rerun-final3.json`; backend raw receipt path not retained. These counts do not
  verify the later live worktree. The tests do not prove
  a real archive migration or payload savings.
- The previous CLI help on dist `6853dff74173` described `trace funnel` stage counters/drops/timings
  and stdout capture, while `critical-path` and `steps` read CodeIntel's persisted pipeline store and
  `trace eval` requires external hash-bound labels. On earlier dist `92a2a08266f1`, the funnel was
  attempted with the external Node preview verifier and rejected it with rc 2 / `No such option
  --url-only`; the exact invocation string and raw output artifact were not retained. This is invalid
  invocation, not a valid preview funnel run. No supported funnel
  invocation or complete Enter-to-frame label set exists.
- Historical health on dist `a52ec2e8e6`, source HEAD `50d7b6e3` (14 changed paths), returned exit 0
  but `balance_score=27`, `complete=false`, `surface_verdict=degraded` (5 OK / 1 degraded); `ruff`
  exceeded budget and telemetry was absent.
- Historical 23b health attempt on the 29+1 source snapshot returned exit 1:
  `health_supervise_refusal`, `wall-exceeded-at-spawn`, 30,263.5 ms against 30,000 ms. Partial
  evidence names `panorama/monoliths` at 7,707.9 ms; no measurement report was produced. Its JSON
  has no dist SHA; `23b1782a27c9` was observed immediately before it and in later pinned reads.
  Full structured receipt:
  `G:\Temp\vodrip-codeintel-health-refresh-20261203.json`.
- Historical full health command on 1d642 exited 0 in 10,748.4 ms, with internal report wall 9,313.7 ms,
  `complete=false`, degraded, score 27, 4 OK/2 degraded, Ruff over budget and `@TELEMETRY_HEALTH`
  missing. It also reported static test-truth 41.5/FAIL; no product tests ran. The JSON omits dist
  SHA; `summary.json` observed the same 1d642 hash before and after. Receipt:
  `G:\Temp\vodrip-codeintel-current-20261203-r1\health_deadline_60.stdout.txt`.
- The later local r11 health receipt used CLI 14.0.0/dist `197363a320ac` on source HEAD `da5fb641`,
  `scope=changed`; it exited 0 in 16,031.761 ms but remained `complete=false`/degraded (4 OK / 5
  degraded / 0 failed). TypeScript coverage was `not_started`, Knip reported `npm i -g knip`, three
  needs-AI rows declined for deadline, and no balance value was returned. Its raw receipt path and
  source content hash were not supplied. This is a separate static health receipt, not a semantic
  refresh or a product-health result.
- Last `trace exec` child-output probe on 1d642 propagated exit 7 but omitted both stdout/stderr
  sentinels and reported zero process samples; same gap was present on 23b. This still tests only
  external child capture, not a supported funnel invocation or product-phase trace. Receipt:
  `G:\Temp\vodrip-codeintel-trace-child-probe-20261203-1d642\trace-refresh.json`.
- Evidence classes for the latest reads:
  - **Observed:** latest recorded CLI version/hash; four fresh semantic read outputs; the historical
    1d642 health receipt is incomplete/degraded, and the later r11 health receipt is also
    incomplete/degraded on HEAD `da5fb641`; the 1d642 child-output probe reproduced the capture gap.
    The 1d642 semantic snapshot was HEAD `50d7b6e3` with 32 tracked changes and three untracked files.
    Later live status reads found 33+5 at 18:34 and 36+5 at 18:49; no semantic CodeIntel refresh or
    source content hash covers either state.
  - **Source-supported:** the 17:25 receipt-snapshot source has the `ContextJoinPopup` route caller and focused UI
    test; row projections gate `words_json`; migration source includes the shown guard.
  - **Inference:** `download_join` is a false negative because CodeIntel's empty caller result
    conflicts with source evidence. `WIRED` and passing focused tests do not prove corpus migration
    or that every consumer uses the new representation.
  - **Unknown:** no clean-HEAD comparison; no actual archive migration or payload savings; exact
    current migration caller/test counts; current model generation; no full B1–B8 score. The latest
    endpoint census at 14:58Z found no listener on `127.0.0.1:9931`; this is a dated observation.

No CodeIntel MCP tool was exposed by this session's tool registry; the inspected project config paths
also contain no MCP server entry. The usable path here is the local CLI. A fresh version/read/version
sequence stayed on CodeIntel 14.0.0 dist SHA `dc110efb4f08` (`consultgpt`). The current-tree
`archive_jobs` read was `WIRED`, untruncated, with 6 inbound caller groups, 56 symbol test sites, 574
candidate files, and 2,594 ms elapsed; its receipt is
`G:\Temp\vodrip-codeintel-current-20261204\archive-jobs-current.stdout.log`. This is static wiring evidence only; it does not prove that chat backfill ran. The 15-file linked-test list omitted backend/tests/test_archive_jobs_api.py, whose HTTP tests call GET /api/archive/jobs; this is another missed route-to-test edge. An independent digest of 38 dirty executable source/test
files at HEAD `da5fb641` is `c921e738b47ad8ab9492f6554fff17a4d99862234093b47a7e11748628e1adde`
(path + NUL + bytes, sorted); CodeIntel did not emit a digest for its full repo input. The latest
health remains r11 on dist `197363a320ac`, incomplete/degraded with its receipt path and dirty-source
hash missing; no health refresh on `dc110efb4f08`, no r10 trace provenance, and no full B1–B8 score
are available yet. These reads do not score B1–B8.

### Causal hypothesis (inference, not an internal CodeIntel finding)

The failures look like boundary mismatches: symbol indexing is being asked to explain framework
routes and persisted-data flow; OS process tracing is being asked to explain named product stages and
a compositor frame; static code health is being read as runtime product health; and a verifier wrapper
is expected to retain a child's diagnostic output. The repeated route false negative, missing trace
output, and unrelated health/readiness scopes support this hypothesis, but do not prove how CodeIntel
is implemented internally. The benchmark tests the needed behavior at those boundaries instead of
assuming a particular architecture.


### Refresh status

The last recorded 1d642 refresh includes four semantic reads and static health on its receipt snapshot
hash `1a021c1a…`, plus a trace-exec sentinel probe that reproduces the child-output gap. It also
incorporates read-only audits of storage-pack round-tripping, hour-title evidence
selection, semantic search filters/side effects, and the nearby chat byte-budget path. The real
preview causal trace, archive migration, model generation, and Cellbit narrative remain unverified;
B1–B8 remain unscored. The VOD.RIP CodeIntel MCP tool is absent from the exposed session tools; the
local CLI is the only available interface. Future runs should preserve command stdout/stderr, tool
dist SHA, exact source hash, candidate count, and wall/cost evidence together.

