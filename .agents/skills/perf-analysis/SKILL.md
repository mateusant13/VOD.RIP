---
name: perf-analysis
description: Performance-defect lane for VOD.RIP. Use when something is slow, hot, CPU-bound, or "feels laggy" and no profile exists yet — the click path, the API, HLS downloads, ffmpeg/ONNX workers, the frontend. Owns the instruments (tools/perf_probe.py, py-spy, CDP, importtime), the root-cause ladder, and the A/B discipline that keeps a plausible fix from being reported as a measured one. The 3000 ms budget itself belongs to scripts/verify-live-preview-3s.mjs, never to this skill.
license: Proprietary
version: 1.0.0
---

# PERF-ANALYSIS (VOD.RIP)

A performance claim is **profile + command + payload + before/after on the same
payload**. Everything else is a hypothesis. `UNVERIFIED` is publishable; "should
be faster now" is not.

## The one rule

**Profile before you edit.** Every optimization in this repo that was made by
reading code and guessing cost more than it saved. The two that were measured
(`§113` row-write locking, `§115` TLS-context cache) and the two found today
(pooled segment connections, guard slot released at the first byte) all came
out of a profile or a paired A/B, not out of inspection.

## Instruments in this repo

| instrument | command | what it answers |
|---|---|---|
| `tools/perf_probe.py spy` | `py -3 tools/perf_probe.py spy --seconds 20` | **who burns CPU**, SELF and INCLUSIVE, aggregated over every thread profile |
| `tools/perf_probe.py ab` | `py -3 tools/perf_probe.py ab --cmd A --cmd B` | paired A,B,B,A comparison: CPU (`process_time`) and wall |
| `tools/perf_probe.py snap` / `report` | `… snap --label L`, `… report --last 20` | box + process curve in `runs/perf-ledger.jsonl` (observer pattern: a regression is a *change over time*) |
| `scripts/verify-live-preview-3s.mjs` | `node scripts/verify-live-preview-3s.mjs` | the **budget falsifier**: real Chromium, arms `startup`/`live`/`vod`/`live:<pin>`/`url:card`, exit 0 only if every arm < 3000 ms |
| `I:/!manager/tools/performance-gate.py` | `status`/`acquire`/`release` | admission: never start a heavy measurement against a RED box |
| `py -3 -X importtime -c "import backend.app"` | — | module import cost (self vs cumulative columns) |
| `py -3 -m cProfile` / `pyinstrument` | — | line-level Python when py-spy is too coarse |
| Chrome DevTools (CDP) | via the verify script's browser | frontend: long tasks, layout, network waterfall |

py-spy, pyinstrument, psutil and py-spy are all already installed on this box;
a new profiling dependency needs a reason the four above cannot answer.

## The governor is part of the ruler (`I:\!watcher`)

Every number this skill publishes is taken on a box that is **already governed**: Steady Watcher
(`I:\!watcher`, 24/7) applies CPU rate caps, EcoQoS, I/O priority, E-core affinity and a suspend
duty-cycle per project, and its mood ladder (`steady|cruise|gaming|pause`) moves with your presence.
VOD.RIP has its own profile (media: EcoQoS + duty-cycle, 5.0 GB commit cap while gaming). A latency
number measured inside a governor stall, or on a duty-cycled pid, is a number about the governor.

Ask it, in this order, before and after a measurement:

| question | command |
|---|---|
| may I measure now, and will the number mean anything? | `GET http://127.0.0.1:47891/admission?project=vod-rip&kind=heavy` → `allow/degrade/refuse/unknown` + `reasons[]` + `stalls[]` + `measurement_valid` |
| which class is MY pid in? | `GET http://127.0.0.1:47891/why?pid=<pid>[,<pid2>]` → `flags`, `target`, `protect`, `status` (live policy row), `measurement_class: {valid, reasons}` |
| what is the machine doing right now? | `GET http://127.0.0.1:47891/status` → `mood`, `presence`, `gaming`, `paused`, `advice`, `projects[]`, `perf.verdicts[]` (the governor's own measured defects: stall windows, peak gaps, DPC time) |
| which process owns which slice? | `GET http://127.0.0.1:47891/resource?top=all` → per-pid `class`, `project`, `flags`, `target`, `protected`, cpu-of-machine, commit, io |
| my long probe needs to block without going cold | `GET http://127.0.0.1:47891/wait?max_ms=250000` (pulses at least every 4 min 10 s) |

Fallbacks, when the 24/7 daemon predates a route (`/why` and `/admission` answer 404 until it is
restarted): `python -m watcher why <pid> --json` prints the identical payload from the same
generator, and `GET /status` + `GET /resource` answer admission's two inputs (mood, gaming, paused,
`perf.verdicts`).

**The rule this adds:** every row in a report carries `governor:` — the mood, the presence, and any
`perf.verdicts` row whose window overlaps the measurement. A `stall` row with `severity: crit`
inside the window makes a latency claim **class-invalid**: publish `CANNOT-MEASURE (governed window)`
plus the numbers, never the average of a machine that stopped.

Measured on this box, 2026-11-01: the same commit's gate arm read `startup 6436 ms` at `cpu 94 %`
and `1707 ms` at `83 %`; `/status` carried `stall.window crit, measured 54, threshold 1,
total 46 985.7 ms, peak_gap_ms 6 269`. The gate measured the stall, not the product.

## Protocol

1. **Name the surface and the population.** "The click path", "one preview
   create", "one 30 s clip download", "the channels grid at first paint". A
   number without a population is unusable later.
2. **Take the baseline before touching code.** For CPU: `perf_probe spy`. For a
   user-visible path: the falsifier arm that covers it. Save the output.
3. **Read the profile in both directions.** SELF is where the CPU is; INCLUSIVE
   is where the work came from. A hot leaf with a cold parent is a loop; a cold
   leaf with a hot ancestor is waiting.
4. **Classify**: CPU-bound (user+sys time), syscall/wire-bound (wall ≫ CPU,
   `_poll`/`select` hot), memory-bound (RSS growth, GC, page faults), or
   serialism (one thread holds everything, Amdahl).
5. **Fix at the root.** Walk this ladder and stop at the first rung that the
   profile supports — never skip to the cheapest-looking one:
   allocation/copy → syscall or N+1 → dependence chain → serialism → native
   (ffmpeg/ONNX) → protocol (HTTP/TLS/JSON) → algorithm.
6. **Prove it with a pair, on the same payload.** `perf_probe ab` runs A,B,B,A
   so a warm cache cannot masquerade as a win; report bytes transferred in both
   arms (a "faster" arm that fetched less is not a win).
7. **Re-measure the surface, not just the micro-benchmark.** The falsifier, or
   the real endpoint, or the real click. Then re-profile: the old hot leaf must
   be gone, and the *new* hot leaf must be named.

## Traps this repo has already paid for

- **Only the active thread profile.** `py-spy record --format speedscope` writes
  ONE profile per thread; `activeProfileIndex` points at one of them. Reading
  only that profile printed **6 samples out of 2 750**. Always aggregate every
  entry of `profiles[]`. `perf_probe spy` does.
- **Wall time on a bandwidth-dominated payload.** Same 8 segments, two
  orderings: bare `requests.get` 25 087 ms → pooled Session 15 760 ms (win),
  then bare 25 153 ms → pooled 26 600 ms (reversal, CDN throttling). The CPU
  column told the truth (7 172/7 266 ms → 4 688/4 906 ms, −34%), and the
  mechanism was confirmed by the leaf (`ssl_wrap_socket`, 49.85% SELF). Use
  `process_time` for CPU claims and say which column you are quoting.
- **`requests.get` at module scope builds a new pool per call.** Every call
  pays TCP + TLS. One pooled `Session` per module fixed 50% of the click path's
  CPU. Check for this before blaming the CDN.
- **A noisy box.** These measurements ran at 70–100% system CPU. State the
  system load beside the number, and prefer medians of ≥2 pairs over one run.
- **Optimizing the wrong tier.** `§115` proved the TLS *context* was rebuilt per
  request (981 → 295 ms) — a different defect from the *connection* being
  rebuilt per request, found later by the same profile. Fix the tier the
  profile names, not the tier the last receipt named.
- **A latency budget is never a law.** `bend_core/LAWS.bend` proves the pure
  decision core; the budget is measured by the falsifier. Do not turn a
  millisecond into a proof.

## Reporting

```
SURFACE:      <path:line> — <what the user does>, population <n>
BASELINE:     <instrument> -> <numbers>  (system load <x>%)
PROFILE:      SELF <leaf> <pct>; INCLUSIVE <ancestor> <pct>  (profiles=<k>, weight=<s>)
CAUSE:        <mechanism> | UNKNOWN + the instrument that would settle it
CHANGE:       <file:line> <one sentence>
AFTER:        <instrument> -> <numbers>, same payload, bytes <b> vs <b>
NEXT LEAF:    <the new hot leaf, or "none above noise">
BUDGET:       falsifier <arm> <ms> (exit <n>)
```

Land it as a `runs/TC-*.md` receipt beside the commit; `runs/` is gitignored and
is the record the next agent reads. Long numbers without the command that
produced them are not evidence.

## Hand off

- Cause unknown and the symptom is a failure, not a hot spot → `bug-hunt`.
- The system shape is what makes the slowness possible (no ownership, a
  resource with no lifecycle, a manual step everyone re-does) → the
  `system-designer` lane, not another micro-optimization.
- A regression that shipped → `postmortem` after containment.
