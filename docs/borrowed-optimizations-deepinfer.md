# What DeepInfer teaches this project (and what it does not)

**Provenance.** DeepInfer open-sourced by DeepSeek on **2026-10-20** (Apache-2.0). Sources read on
**2026-10-24**: [`README.md`](https://github.com/deepseek-ai/DeepInfer),
[`doc/inference_deployment_qa.md`](https://github.com/deepseek-ai/DeepInfer/blob/main/doc/inference_deployment_qa.md),
and the **code itself**, cloned at commit **`9bd9cf2` (2026-10-21T12:55+08:00)** into `tmp/DeepInfer`
(gitignored). Every DeepInfer figure below is quoted from that tree; every VOD.RIP figure is from a measurement
made on 2026-10-23/24 (`scripts/facts.mjs`, `tmp/probe-cold-click.mjs`, `tmp/probe-live-session.py`) — not from
memory.

---

## 0. What DeepInfer actually is, so we do not kid ourselves

One model (`DeepSeek-V4.1-Flash`, checkpoint `...-1017`), two accelerator families (NVIDIA SM100, Huawei Ascend
950), **offline release**. The README lists what the open code *lacks*: a KV cache system, VE/Prefill/Decode
disaggregation, DP load balancing. Even at DeepSeek the most interesting parts are described in prose.

Its optimisations are of two kinds: **kernels** (FlashMLA, DeepGEMM, DeepEP, TileKernels, DeepSelect, TileLang)
and **systems** (scheduling, disaggregation, cache lifetime, load balancing, speculation). This project runs no
LLM inference and has no GPU in the serving path, so **only the second kind transfers** — and that is where the
useful material turned out to be, once the code was read.

---

## 1. Principles visible in the code → our measured equivalent → candidate

| # | DeepInfer, in the code | the transferable principle | VOD.RIP, measured | candidate |
|---|---|---|---|---|
| 1 | **Async scheduling**: the README's framing is that decode step N runs `schedule → forward → sample → post-process` and "the GPU sits idle during `post-process(N)` and `schedule(N+1)`" | never let pure-CPU bookkeeping sit between the client and the resource it waits on | the click's first segment took **4,792 ms for 75 KB** in the browser while the backend served the same segment in **382 ms**; a 4.4 KB master took **8.7 s** during the boot storm | put the upstream fetch in flight *before* the playlist rewrite; never serialise "prepare" ahead of "fetch" |
| 2 | **Disaggregated VE/Prefill/Decode** ("decouples resource allocation per stage, so TTFT and TBT can be controlled independently") | the latency-critical stage needs its own resources, apart from the throughput stage | the click queues behind boot work on one executor: `/api/settings` **12.7 s** (twice), `/api/previews/status` 140 KB **8–13 s** (twice) | a reserved lane for `/api/preview/live` + `/api/preview/hls/*`, never queued behind settings/status serialisation |
| 3 | **Batch-invariant inference**, and a pytest that *proves* it: same prompt batched (64 seqs) vs single, compare token ids, logprobs, top-k (`tests/models/test_batch_invariant.py`) | a request's cost and result must not depend on what else is in flight — and the property is a **test**, not a claim | the *same* click: **7.5 s idle vs 17.7 s with the boot storm**, 2.4× for identical work | a test asserting storm/idle ratio ≤ 1.3 for the click path — the assertion that proves < 3 s survives load |
| 4 | **`DecodePerfCache`** (`worker/decode_perf_cache.py`, 6.9 KB): cost curve persisted as `<sha256>.<uuid>.<ts>` where the hash is *canonical JSON of the inputs that determine the measurement*; read-TTL 1 h; **delete threshold = TTL + 2 h** "so a file goes read-stale before it is removed, and a concurrent process cannot read halfway and have it deleted"; payload re-validated on read; `write tmp → fsync → os.replace` | a cache needs **content identity**, a read-TTL shorter than its delete-TTL, atomic writes, and a validated payload — or it lies | our own gate cache keys on the **doc SHA only**, so editing the code a claim describes (`backend/run.py`, subject of C6) keeps the green. That is the exact failure this design avoids | key cached verdicts/payloads on the inputs that determine them (doc content **+** tree state), and never delete a stale entry the moment it goes read-stale |
| 5 | **A profiled cost model drives scheduling**: `profile_decode_perf()` builds a batch-size → ms curve, cached 1 h (`DEEPINFER_DECODE_PERF_CACHE_TTL_SEC`), and the scheduler consumes it | derive timeouts and scheduling from a *measured* curve, not from an invented constant | we invent constants: the listener watchdog budget is **12 s** because one healthy `/api/health` measured **2,185 ms**; the segment deadline is 60 s | a local per-upstream cost model (master/variant/segment by size), TTL'd and **printed**, feeding the deadlines |
| 6 | **EPLB cadence**: load statistics over a **100-step window**, re-assignment every **1,000 steps**, first re-assignment delayed by **interval/4**, with an assertion `window ≤ interval` at construction (`eplb/__init__.py:102-123`) | adaptive rebalancing needs a measurement window, a rare cadence, a warm-up delay — and the invariant window ≤ cadence checked in code | the preview warm wave and the ASR worker pool have no such cadence: no window, no warm-up, no invariant | adopt the shape for the warm pool and the transcription lanes, with the window ≤ cadence assertion as a test |
| 7 | **EPLB objective = minimise the peak**: `_batch_greedy_indices` scores each placement by `sum_over_steps max_over_ranks(load)` and picks the argmin; redundant copies go to the hottest items first (`policy.py:12-70`) | in a shard-per-worker design, the cost you feel is the **slowest** worker, not the mean | archive/ASR jobs are distributed round-robin, i.e. a *mean* heuristic | assign by minimising the max load over the recent window; give hot channels a second cache copy |
| 8 | **SWA bounded replay**: recompute only the last 128 tokens "so the cost is constant, independent of context length" — and the constant must **cover the window plus maximum backtracking** (`KEEP_TOKENS=140`, cap `L − 134`) | cost bounded by what is *used*, and the bound must include the safety margin, not just the minimum | Twitch live DVR playlist: **797 KB, 2,759 `#EXTINF`**, re-fetched every ~5 s and rewritten line-by-line with one `urlparse` per line; only the last ~10 segments matter | window to ~6–10 segments (not 2: the window must cover key continuity, discontinuities and the segment before the target) |
| 9 | **Cache lifetime as a knob with a measured cost**: KV TTL 3 days (agent) / 7 days (chatbot), LRU GC under a watermark; "a TTL of ~3 days costs chatbot traffic 0.5–1% of hit rate" | caches are separate from config, their lifetime is tuned, and the cost of tuning it is measured | `/api/settings` = **3,254,269 B**, of which `saved_channels` is 3,252,184 B (**100 %**) — `clipVideos`/`vodVideos` is a *cache* shipped inside *config*, on the boot path, twice | split config from cache: per-channel videos get a TTL + size cap, fetched when a channel opens |
| 10 | **Redundant work with a bounded retry interval** (`DEEPINFER_PREFILL_ATTEMPT_INTERVAL=70`, `..._ANY_ATTEMPT_INTERVAL=100`) | retries are rate-limited per item, so a demand spike cannot become a thundering herd | each click fires **three identical `POST /api/preview/live`** (385–449 ms each idle, 2.6 s under storm) = 3× upstream resolution | one in-flight resolution per (channel, kind), with an attempt interval |
| 11 | **DSpark, confidence-scheduled verification**: dynamic draft length; **5.00 → 3.58** tokens verified, accepted length ~unchanged, **+5.4 % at 60 seqs/rank and −1.5 % at 16** | speculate only where predicted acceptance × saving beats the waste — and it *loses* at low concurrency | `/api/preview/warm/batch` is this project's speculation engine and keeps **no acceptance accounting**; a warm master answers in **3–119 ms vs 284–1,084 ms** cold | record hit/miss per warmed channel, warm on hover/first-visible, stop warming channels whose acceptance is 0 |
| 12 | **Prefix cache**: reuse a computed prefix instead of recomputing prefill | cache the *derived* artifact, not just the source | rewritten master: **3 ms cached vs 284 ms** for the same 4.4 KB; variant playlist 562 ms backend / 1,812 ms in the browser | cache the rewritten playlist per session with a short stale window (~2 s) |
| 13 | **3FS 10+2 erasure coding**: "a read issues requests to all 11 storage nodes simultaneously; any 10 responses are enough" | **hedged reads**: pay a little extra to remove the tail | observed tails: master **0 bytes after 10,004 ms**, segment 4,792 ms, one healthy `/api/health` at **2,185 ms** | a second upstream attempt after a p95 delay; take the first answer and cancel the loser |
| 14 | **Deterministic sampling** (`seq_seed`) + batch invariance, for reproducibility | a measurement that cannot be reproduced is not a measurement | closure gate + `scripts/facts.mjs` (instrument + date), governor quoted beside every latency | keep; extend so every cold-click number prints the governor rate that produced it |

---

## 2. What does NOT transfer (declared, not implied)

- **Kernels**: FlashMLA, DeepGEMM, DeepEP, TileKernels, DeepSelect, TileLang, Mega MoE, fused transforms.
- **Quantisation**: MXFP4 / FP4 / e4m3 / ue8m0, per-16 / per-32 scaling.
- **Parallelism**: Wide-EP, EP64–128, DP, CP, NVLink expert shuffling, all-reduce MIN, EP failover.
- **Storage fabric**: 3FS, ~100 PiB SSD, 400 Gbps VLAN, 20 × 30.73 TB servers. Only the *read pattern*
  (hedged, any-k-of-n) transfers.
- **Hardware**: SM100 / Ascend 950 pinning, `aclrtHostRegisterV2`, pinned-host memory for H2D copies.

Claiming any of these would be exactly the "opinion with a shelf life" that `docs/instrumentation-protocol.md`
exists to prevent.

---

## 3. Before ranking anything: what this repo has *already* proven

`src/lib/backgroundBudget.ts` and `src/App.tsx:426-456` carry a paired A/B that predates this document, and it
changes the question:

| measurement (in the code comments, `tmp/ab_frozen.txt`) | click → playable |
|---|---|
| uncapped (the old 39-request live-status wave) | median **17.7 s** |
| shared ceiling 3, dev page | median **3.4 s** |
| shared ceiling 2, dev page | median **2.2 s** |
| **frozen app, inflight ≤ 2 at click, 6 reps** | **795 / 807 / 942 ms — 3/3 under 3 s** |

So < 3 s is **not an open research problem in the shipped path** — it is already measured at 795–942 ms, and the
mechanism was understood: the browser allows ~6 connections per origin, a background wave held them all, and the
player waited for a socket. The fix was a global in-flight budget plus a 2.5 s priority window
(`beginPreviewPriorityWindow`), *not* postponing background work.

Which means the 7.5 s / 17.7 s measured on 2026-10-23 is a statement about **`npm run dev`**, not about the app:

1. **The dev proxy is the multiplier.** Same segment: **382 ms** backend-direct vs **4,792 ms** through Vite;
   same master: 284 ms vs 1,084 ms. The frozen app has no proxy — one origin, one hop.
2. **The budget is no longer where the flood is.** After the batch endpoint replaced the 39-fetch wave, the only
   remaining consumers of `createConcurrencyLane` are `PreviewChatPanel` and two timing beacons
   (`previewTiming.ts`). The requests actually in flight at click time — `/api/settings` (3,254,269 B, twice),
   `/api/previews/status` (140 KB, twice), `/api/channels/live-status`, `/api/live/captions/available` — are
   **outside the shared lane**. The proven mechanism still exists; the traffic it was built for moved.
3. **The boot payload is the remaining weight.** 3.25 MB fetched twice, 100 % of it per-channel video caches
   (#9), measured at 12.7 s under the clamp.

## 3.1 Ranked shortlist

Ordered by measured leverage ÷ risk. Items 1–3 are about making the *dev* path match the shipped one; 4–6 are the
DeepInfer transfers worth doing on their own merits.

1. **Measure on the user path first** — the frozen app, inflight ≤ 2 — and quote `npm run dev` separately. The
   < 3 s claim belongs to the shipped path, where it already measures 795–942 ms.
2. **Route the remaining boot waves through the shared budget** (#2's principle, already implemented) — settings,
   previews/status, live-status, captions. This is the smallest change that applies a *proven* mechanism to the
   traffic that now causes the queueing.
3. **Config/cache split for `/api/settings`** (#9) — 3,254,269 B → ~0.2 MB; removes the 12.7 s request and the
   3.25 MB localStorage write (`channelUtils.ts:972`).
4. **Dedupe the three `POST /api/preview/live`** (#10) — measured 2.6 s under storm → ~0.9 s idle; 3× less
   upstream work.
5. **Hedged upstream fetch** (#13) — cheapest attack on the actual worst outlier (a master that returned
   0 bytes after 10,004 ms). Removes the tail, not the median.
6. **Windowed DVR playlist** (#8) with a cached rewrite (#4/#12) — constant cost per 5 s reload, and no 1.8 s
   variant fetch on a re-click. Parameter: 6–10 segments, covering key/discontinuity continuity.
7. **Cost model for preview deadlines** (#5) — replaces invented constants (12 s watchdog, 60 s segment) with a
   TTL'd curve measured on this box and printed by `scripts/facts.mjs`.
8. **Batch-invariance test** (#3) — the assertion that *proves* the goal under load rather than at rest.
9. **Speculation accounting for `warm/batch`** (#11) — makes the existing warm wave honest, and makes
   warm-on-hover safe to add without guessing.

---

## 4. The one sentence worth keeping

DeepInfer's transferable idea is not a kernel. It is that **latency-critical work must have its own resources, a
cost bounded by what is used, and a cache whose identity and lifetime are measured** — and this project violates
all three on the click path: it shares one executor with the boot storm, it re-serves an unbounded 2,759-line DVR
playlist every 5 s, and its largest cache rides inside the settings payload the boot path waits on.

---

## 5. Not established here

- That any single item reaches < 3 s **on the dev server**. Baseline on `npm run dev`: **7.5 s idle / 17.7 s under
  storm**; on the frozen app the repo's own A/B already records **795–942 ms** at inflight ≤ 2. The items above
  are ranked by measured leverage; each must be implemented and re-measured through the browser.
- Whether the frozen-app A/B (2026-10-14, `tmp/ab_frozen.txt`) still holds on today's tree — it is quoted from the
  code comments, not re-run in this session, and the bundle has changed since.
- That a hedged read is safe per upstream (it doubles requests on the tail path; Twitch/YouTube gates may read it
  as abuse). It needs a per-upstream budget, not a global switch.
- That windowing the DVR playlist is behaviour-preserving on Twitch — it needs a real playback test, not a diff.
- The cause of the intermittent > 12 s `/api/health` stall remains unattributed
  (`runs/DIAG-20261023-api-deaf.md`).
- DeepInfer's own production numbers (155 T tokens/day, $38/GPU-hour) are DeepSeek's claims, not measurements
  this lane can reproduce.
