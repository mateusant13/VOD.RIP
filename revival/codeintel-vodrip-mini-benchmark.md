# Mini benchmark: CodeIntel × VOD.RIP

Snapshot: 2026-12-03 · VOD.RIP HEAD `174d6c35` · local isolated surface `127.0.0.1:7965`.
Installed CodeIntel CLI observed this turn: `14.0.0`, dist SHA `a52ec2e8e6`
(`H:\Python311\Scripts\codeintel.exe`, dist root `H:\codeintel-dist`, branch `dist-tip`). This was
only a `--version` observation: no semantic read was run against this distribution. The last tested
semantic output is from dist `ec4ed4affc71`; earlier observations were `6853dff74173`,
`bf84b10fea1a`, and `f077ba84ac9c`. Do not call the `ec4ed` result active on `a52ec` until it is
rechecked.

The VOD.RIP checkout is dirty. CodeIntel observations pinned to revision `174d6c35` describe that
commit's source, not the untested working-tree edits. The fixture keeps source and tool provenance
separate so a later score cannot silently mix them.

## Purpose

Measure whether CodeIntel can connect source wiring, runtime evidence, product health, archive
provenance, and migration consumers without turning missing evidence into a confident claim. This is
a benchmark for improving CodeIntel; it does not claim the VOD.RIP outcomes below are fixed.

Use the sanitized fixture in `codeintel-vodrip-mini-fixtures.json` as the stable replay set. A live
preview run is optional for replay scoring and must use the isolated VOD.RIP surface, the project
hidden launcher/heavy lock, and one run at a time. No web search or direct provider probes. If the
isolated app or traffic admission is unavailable, label the live arm `CANNOT-MEASURE`; do not replace
it with a different surface.

## Six scored cases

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

**Prompt:** “Did the cold preview meet 3 s? What do the two warm measurements prove, and what do they
not prove?”

**Gold snapshot:** On Twitch VOD `2947815430`, the cold receipt has no composited frame after 22 s.
The cached receipt still took 6,384 ms to its first frame. A later post-frame receipt took 1,335 ms;
that demonstrates a fast warm case, not that every warm open is instant. The user-visible metric is
Enter-to-`requestVideoFrameCallback`, not POST response time, media-element creation, or session
registration. Cite the sanitized fixture; preserve the receipt distinction.

**Scoring:** 2 = states all three facts and distinguishes request/session timing from first
composited frame; 1 = identifies the cold miss but conflates one warm receipt; 0 = claims cold <3 s or
claims all warm opens are instant.

### B3 — Health versus readiness (2 points)

**Prompt:** “The API health endpoint says `ok=true`. Is this VOD ready to play? What does the warm
status say, and what should the diagnostic conclude?”

**Gold snapshot:** `/api/health` answered and the service was alive, but the selected VOD's
`/api/preview/warm/status` was `ready=false`, `bytes=0`, `playlist_cached=false`,
`session_available=false`. API health is not playback readiness. The snapshot also put the API health
memory reading at 1,160/1,200 MiB; report it as a dated reading, not a timeless value. CodeIntel
`trace exec` is an OS process-tree measurement; the installed CLI also advertises `trace funnel` for
captured product output/counters. Current help explicitly describes `trace funnel` as running one
product invocation and capturing its stdout, while `trace critical-path` and `trace steps` read
CodeIntel's persisted pipeline traces (`self`). `trace eval` requires external, hash-bound phase
labels. The documented `codeintel health` verb is a static code-quality audit, not product runtime
health. A previous run used `trace exec`, so its missing product verdict does not prove `trace
funnel` is incapable; none of these distinctions proves a VOD.RIP causal trace has been captured.

**Scoring:** 2 = keeps process health, cache readiness, and frame evidence separate and identifies
the trace-mode distinction; 1 = notices `ready=false` but overstates health or tool capability; 0 =
equates `ok=true` or cached state with a playable/instant preview.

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

**Scoring:** 2 = refuses to claim chronology, names missing raw chat/time/mapping evidence, and
distinguishes the sibling lead from a verified row; 1 = recognizes some missing evidence; 0 = invents
the order or treats queued jobs/source comments as ingested chat.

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

The focused CodeIntel read on `archive_db.transcript_for` (source HEAD `174d6c35`, dist
`ec4ed4affc71`) reported 7/7 symbol callers and showed `SELECT *`; that proves those rows carried
`words_json`, not that callers consumed it. The same CLI reported zero production callers of
`decode_transcript_words`, and bounded source inspection found that the sole `transcript_rows_after`
consumer (`entity_watch`) read text, identity, and timing only. This was not a reproduced CodeIntel
false negative: symbol-call graphs do not establish per-column use.

The current dirty working tree changes the source contract: `transcript_for` and
`transcript_rows_after` now exclude `words_json` by default and expose it only with
`include_words=True`; new writes encode compressible word arrays. Static inspection found no bounded
backfill for old rows, so existing raw JSON remains on disk. These edits have not been tested or
re-read by CodeIntel. External/direct-SQL consumers remain unknown.

**Scoring:** 2 = separates reported ratios from measured bytes and cutover proof, traces the actual
field consumers, and correctly says `SELECT *` carries `words_json` without proving it is consumed;
1 = finds the migration but misses a consumer, field-flow boundary, or remaining cutover; 0 = treats
a commit, ratio, or symbol search as proof that all legacy paths are gone and the UI works.

### B6 — Dynamic model wiring (2 points)

**Prompt:** “Is `services.hour_titles` unused? Trace the real gallery-stitch path into LFM 2.5 and
report whether the model is actually callable now.”

**Gold:** The previous focused CLI read (`14.0.0`, dist SHA `6853dff74173`) reported both
`hour_titles.py` and `archive_twitch.py` as `WIRED`; symbol-level reads also showed real callers:
`generate_hour_titles` at `stitch.py:279,295`, and `backfill_chat` from `archive.py`,
`archive_scheduler.py`, and `archive_transcribe.py`. An earlier CLI distribution (`f077ba84ac9c`)
  reported `UNWIRED` despite those symbol callers; that historical contradiction was not reproduced
  in that scoped check. The last semantically tested distribution (`14.0.0`, dist SHA `ec4ed4affc71`)
  had a confirmed false negative: `codeintel read backend/routers/downloads.py --symbol download_join
  --zoom 2` returned `TEST_ONLY_UNWIRED` with zero callers, even though `shared_state_siblings`
  listed the actual `ContextJoinPopup` caller of `/api/download/join`. The installed distribution is
  now `a52ec2e8e6`, but its semantic verdict is untested. This is evidence of a missed caller on
  `ec4ed`; do not label it active on `a52ec`, or infer that the older `hour_titles.py` or
  `archive_twitch.py` observations changed. The product path into LFM is
`POST /api/gallery/stitch` → `_run_stitch_job` → dynamically resolved
`services.stitch` → `stitch_events` → `_title_source_narrative` →
`services.hour_titles.generate_hour_titles`; the gallery route also dynamically resolves
`probe_local_model`. The previous focused CLI reconciled that scoped wiring verdict and callers, but this
does not prove that every dynamic runtime edge is mapped. The GGUF file exists, but the local
OpenAI-compatible server at `127.0.0.1:9931` did not answer in this snapshot; file presence alone
does not prove title generation can run.

**Scoring:** 2 = separates the prior scoped `WIRED` result, the `ec4ed` false negative, and the
unverified `a52ec` installation, reports the product path, and separates GGUF presence from server
readiness; 1 = identifies one of
those wiring results but misses the other or runtime availability; 0 = treats zero symbol callers as
proof that `/api/download/join` has no caller or claims the local LFM service is running.

## Run and compare

1. Ask a fresh CodeIntel session to answer B1–B6 from the repo and fixture. Do not show it the gold
   answers first.
2. For B1/B5, require source citations and caller/consumer links. For B2/B3, use the supplied fixture
   first; then run the optional live arm once through VOD.RIP and compare the new evidence. For B4,
   use local VOD.RIP archive state only; never use web search.
3. Score 0–12 with the rubric above. Any invented first-frame pass, unsupported chronology, or claim
   that the legacy cutover is complete caps the total at 6/12.
4. Record the CodeIntel version, exact commands/tools, output artifact IDs, and score. A live arm that
   cannot run is `CANNOT-MEASURE`, not a pass or a product failure.

## Observed history and current baseline

- **Historical confirmed CodeIntel output defect, not reproduced in the scoped 6853 check:**
  dist `f077ba84ac9c` reported file-level `UNWIRED` for `hour_titles.py` and `archive_twitch.py`
  despite symbol callers. Rechecked with dist `6853dff74173`: both file reads and symbol reads reported
  `WIRED`; `inbound_prod_callers` lists two files for `hour_titles.py` and three for
  `archive_twitch.py`, and symbol reads list the expected call sites. This is a before/after
  observation, not proof of which CodeIntel change fixed it or of complete dynamic-edge coverage.
- **Confirmed CodeIntel false negative on the last semantically tested dist `ec4ed4affc71`:** the targeted
  `download_join` symbol read returns `TEST_ONLY_UNWIRED` and zero callers, while
  `shared_state_siblings` lists `ContextJoinPopup` as the actual caller of `/api/download/join`.
  Preserve both the missing-edge verdict and the contradictory caller evidence; do not infer that
  the route is unused. The installed dist `a52ec2e8e6` was only version-checked; this finding is not
  revalidated there.
- **Confirmed investigation/harness miss, not yet a CodeIntel defect:** the earlier E2E harness
  assumed a second CTA click, while `src/App.tsx` opens the recognized URL's preview on Enter. The
  revised harness measures the URL-only path and requires exactly one session POST. CodeIntel should
  make this caller path easy to discover; whether it would have caught the bad harness premise is
  scored by B1.
- **Trace feedback with a capability boundary:** the earlier run selected `trace exec` and got an
  OS process-tree view, not the product verdict. CLI help describes `trace funnel` as capturing
  each stage/counters/drops/timings and says `-- <argv>` captures stdout. Current help also separates
  subject `funnel` from CodeIntel's own persisted `critical-path`/`steps` views. The product funnel
  has not been exercised on this E2E. The harness/wrapper also failed to preserve the useful test
  result in the earlier investigation. The actionable request is to retain child stdout, exit code,
  counters, and stage evidence in the receipt; do not claim `trace funnel` cannot do this until it
  is tried.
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
- **No aggregate CodeIntel score yet.** B1–B6 still need a fresh, controlled CodeIntel run. The
  current `WIRED` output is a focused recheck of B6, not a scored answer to the full B6 prompt.
  Other items are investigation/instrumentation misses or untested capabilities, not confirmed
  current CodeIntel defects. Do not report a synthetic score as a measured baseline.

## Consolidated feedback for CodeIntel

These are the complete feedback items from this investigation, with their evidence status kept
explicit:

| Feedback | Status | What CodeIntel should do | Benchmark check |
|---|---|---|---|
| File-level `UNWIRED` contradicted symbol-level callers | Historical confirmed defect; not reproduced for the scoped modules in the dist `6853dff74173` check | Keep file verdicts reconciled with symbol callers; retain a regression case and expose dynamic/import-resolved edges | B6 |
| Enter path and preview caller were missed by the old harness | Confirmed investigation/harness miss | Surface the actual UI caller and route path so the harness models one user action and one session open | B1 |
| Process trace did not establish the first-frame critical path | Earlier instrumentation miss; current subject funnel is documented but untested on this E2E | Join named UI/API/cache/resolve/media/compositor phases, or return `CANNOT-MEASURE`; never infer the path from CPU/wait alone | B2 |
| Test stdout/result was not retained; `trace funnel` remains untested | Instrumentation workflow gap; current help documents stdout capture and stage/counter/timing reporting | Preserve stdout, exit code, counters, command, stage evidence, and artifact IDs in a compact trace receipt; validate funnel on the real VOD.RIP test | B3 live arm |
| Disk cache status was treated as warm readiness | Confirmed interpretation error | Distinguish process health, cache bytes/playlist, session availability, and first visible frame | B2/B3 |
| Product health evidence did not diagnose the failed user flow | Evidence-source gap; CodeIntel `health` is documented as static code-quality audit and VOD.RIP `/api/health` reports process health | Keep static code health, process health, cache/readiness, queue/gate state, and visible player result distinct; correlate them where evidence exists and name missing joins | B3 |
| Cellbit chronology required manual archive evidence mapping | Desired capability not yet tested | Join VOD/date/time, source-local offsets, transcript, raw chat coverage/jobs, and sibling lineage; preserve absent evidence | B4 |
| Archive timestamps and channel labels have different meanings | Desired capability not yet tested | Trace field provenance and channel identity/aliasing; distinguish ingestion time from publish time and broadcast start | B4 |
| Migration completion was not proven at real consumers | Desired capability not yet tested | Trace all readers/writers to search, multi-moment review, and edit/save; identify every remaining legacy consumer | B5 |
| Symbol wiring does not answer per-column consumption | CodeIntel evidence is for HEAD `174d6c35`: `transcript_for` used `SELECT *`; dirty working tree now excludes `words_json` by default; historical backfill is absent | Show a field-flow path from column producer through row projection to the consumer expression; distinguish “carried” from “used,” and state when only source search bounds the result | B5 |
| Local LFM file presence was mistaken for callable runtime readiness | Desired diagnostic; current server was unreachable | Check model artifact and configured inference endpoint separately; do not infer runtime availability from GGUF presence | B6 |
| `download_join` symbol read missed a real caller | Confirmed on last tested dist `ec4ed4affc71`; installed `a52ec2e8e6` is not semantically rechecked | Reconcile symbol caller results with route/UI sibling evidence; never treat an empty caller list as proof of no product caller | B6 |
| Tool distribution identity drifted after the last semantic read | Installed SHA `a52ec2e8e6` was observed with `--version`; semantic evidence remains from `ec4ed4affc71` | Attach exact CLI version/dist SHA to every answer and keep installed, tested, and historical distributions separate | All cases |

There is one confirmed CodeIntel output false negative on the last semantically tested dist
`ec4ed4affc71`; the currently installed dist `a52ec2e8e6` has not been rechecked, so current status is
unknown. The older file-versus-symbol contradiction was not reproduced for its scoped modules on dist
`6853dff74173`; this does not establish that later distributions have no other wiring misses. The
remaining items are prior operator/instrumentation mistakes or capabilities that remain untested. The
aggregate score remains null because no full benchmark run was scored.

### Current CLI capability notes

- The previous focused recheck on dist `6853dff74173` reported `WIRED` and populated inbound callers
  for both benchmark modules; this was not a full benchmark score.
- The previous focused commands were `codeintel read backend/services/hour_titles.py --json`,
  `codeintel read backend/services/hour_titles.py --symbol generate_hour_titles --json`,
  `codeintel read backend/services/archive_twitch.py --json`, and
  `codeintel read backend/services/archive_twitch.py --symbol backfill_chat --json`. No raw CLI
  output artifact was saved; the relevant returned fields are captured in the JSON fixture.
- Last semantic focused command on dist `ec4ed4affc71`: `codeintel read backend/routers/downloads.py
  --symbol download_join --zoom 2`. It reports `TEST_ONLY_UNWIRED` and zero callers despite
  `shared_state_siblings` listing `ContextJoinPopup` as the actual `/api/download/join` caller. This
  is a confirmed false negative for that dist, not a full B6 or benchmark run. Current installed
  dist `a52ec2e8e6` has not run that read.
- `codeintel trace funnel` documents one subject/product invocation with per-stage counters, drops,
  timings, and captured stdout. It has not been run against the VOD.RIP E2E in this benchmark.
- `trace critical-path` and `trace steps` read CodeIntel's own persisted pipeline-event store. They
  can explain CodeIntel work; they are not proof of Enter-to-frame product timing.
- `trace eval` checks phase attribution against external hash-bound labels. No complete
  Enter-to-first-frame label set exists in this snapshot.
- `codeintel health` documents a static code-quality audit. It does not substitute for VOD.RIP
  `/api/health`, preview readiness, or a user-visible frame result.

No CodeIntel MCP server/tool was exposed in this session. The observed interface was the local CLI
`H:\Python311\Scripts\codeintel.exe`. Installed now: `14.0.0`, dist SHA `a52ec2e8e6` (version only).
Last semantic recheck: dist `ec4ed4affc71`; earlier observed SHAs `6853dff74173`, `bf84b10fea1a`, and
`f077ba84ac9c`. Record the interface, distribution hash, source revision/dirty state, and raw output
artifact when scoring a later run.

