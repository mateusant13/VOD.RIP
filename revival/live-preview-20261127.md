# Live preview, 2026-11-27 — what was broken, what was landed, what it measures

Every number below is from a command run on this box against the BUILT app at
`http://127.0.0.1:7897` (`node scripts/serve-built.mjs --port 7897`), with the
served bundle named in each section. Nothing is quoted from a peer. Where a
number could not be produced, the line says CANNOT-MEASURE and why.

Owner's own words for the defect this file closes:
"EU ACABEI DE ATUALIZAR O LOCALHOST (F5), FUI NUM CANAL, CLIQUEI NO PREVIEW, E
ESSA PORRA TA CARREGANDO POR MUITOS SEGUNDOS" (2026-11-08) and, today, the
freeze at 20 s with 34 s buffered and zero requests after +1994 ms.

## The before/after that matters

| arm | before | after | run |
|---|---|---|---|
| `live#1` click→composited frame | 16 629 ms | 627 ms | `verify-live-preview-3s.mjs`, class valid |
| `live#1:hold` (20 s window) | frozen, 0 requests after +1994 ms | PLAYED THROUGH, overlay 0 ms of 20 000 | same |
| `live#1:waterfall` | 13 416 ms (master 3 562) | 616 ms (master +239, frame +616) | same |
| `live#2` | NO MEDIA + "Falha na reprodução ao vivo" | 622 ms, frame painted | same |
| `live#1:buffer` (30 s) | 2 rebuffers, longest 1 544 ms, byte-gap | rebuffers 0 / longest 0 ms; then 1 / 91 ms | two consecutive runs after `4d7d6bd1` |
| `vod` | 3 330–4 774 ms | 35 ms for the same route + same warm head via the control probe | `probe-vod-warm-miss.mjs` |

Class validity: `supervisor_restarts=0`, `valid=true` in every run quoted above.

## The five causes, each with the arm that goes red on the pre-fix bytes

1. **Buffered data was treated as health** — `406727fe`. `livePlaybackHealthy()`
   returned on `ahead > 1`, the freeze watchdog on `ahead > 0.25`, and
   `onFreezeProgress` cleared the strike on buffered data, so a frozen clock with
   34 s buffered returned from all three and asked for nothing. Arms:
   `src/liveStallRecovery.test.ts`, `src/components/LivePlayerPopup.test.tsx`
   (FakeHls models `media`).
2. **The watchdog disarmed itself** — `418ac0d5`. The freeze callback cleared its
   timer at entry, then returned when the 5 s restart gap had not elapsed;
   `waiting` fires once per freeze, so nothing re-armed it. Arm: "re-arms the next
   check when the restart gap says wait" — red proof
   `AssertionError: expected 2 to be greater than or equal to 3`.
3. **The arcs had no surface** — `14bec71b` (arms only; the surface landed earlier
   in `6ffd20ff`/`4f44b679`). Bands render (11 for this broadcast) and a chip cuts
   every span its arc covers: `click1 kept=65/65 chip=true; click2 kept=59/65
   chip=false`.
4. **The pin rung was never warmed** — `4d7d6bd1`. `applyQualityPolicy` pins
   `hls.nextLevel` to the highest rung once the buffer passes 8 s; the warm
   snapshot prefetched only the lowest. The handover therefore paid a cold 765 ms
   playlist for 1080p and then a 3.2 MB segment. Arm:
   `backend/tests/test_live_click_path_no_upstream_wait.py` — red proof
   `pin rung was never prefetched: calls=['https://cdn.example/live/low/index.m3u8']`.
5. **A reload under an in-flight fragment kills it** — `4d7d6bd1`. `loadSource`
   aborts every in-flight fragment in hls.js, so the starved recovery threw away a
   3.2 MB segment that the server had already answered `200`. Fingerprint: a
   client `FAILED` row beside a server `200` with the whole body. Arm:
   `LivePlayerPopup.test.tsx` — red proof `expected "vi.fn()" to not be called at
   all, but actually been called 1 times`.

## What is not the product

`vod` reads 3 330–4 774 ms on the arm and **35 ms** on the same route for the same
warm head: `POST /api/preview/warm/vod` 64 ms, `warm/status` `ready=true
session_available=true` 53 ms, `POST /api/preview/session` 35 ms with
`server_resolve_ms=16`, control 40 ms. The server logged `EVENT LOOP LAG 1 140 ms`
at `cpu=89 % of 20` inside the arm's own window — the verifier runs six browser
scenarios against the same server and measures its own load. A cold sibling row
with no warm head answered 136 ms, so a slow POST is not intrinsic either.

`scripts/probe-vod-warm-miss.mjs` is the control, and the red `vod` arm now prints
its invocation.

Measured and NOT this event: the hover/channel warm picker warms the channel's
first VODs while the verifier clicks row 9. Real mismatch, different finding.

## Fine-tuning needs a population

`scripts/moment-tune.py` over the six cellbit broadcasts:
`z_high_pct 6/6`, `z_low_pct 6/6`, `min_span_sec 3/6` — all `confident: true`,
deltas −0.2, −0.2, −0.105; `local_window_sec 1/6` — not confident. The single
broadcast run had reported `support 1/1`, which is a denominator of one, not a
consensus.

Asymmetry, measured: every proposal lowers a knob. Across the sampled broadcast
all 65 kept spans carry ≥ 2 reasons (0 carry exactly one), so a
minimum-reason tightening rule has no support in this payload — the missing
measurement is a labelled set of "kept but worthless" spans. No rule was invented.

## Gates

- `python scripts/angles_gate.py` → `PASS rows=336 pass=336 hole=0 malformed=0`.
- `test_quality_audit.py scan --repo . --gate` → `score=70/100 verdict=PASS`,
  `zero_assert=0 vacuous=0 skips=0`.
- `python scripts/sim_rung_fence_check.py --root .` → `ok (84 rows, 36 at a gate
  rung, every one names its fence)`; `--selftest` → 10 arms.
- vitest `src/liveStallRecovery.test.ts src/components/LivePlayerPopup.test.tsx`
  → 137 passed; tsc → exactly the 4 pre-existing errors.

## CANNOT-MEASURE, named

- The exact 3 422 ms spent inside `session_created` under load: isolated timings
  (`warm_session_available` 20.6 ms, `vod_availability.forget` 102.7 ms) do not
  reproduce it, and the 765 ms cold playlist was not re-timed on demand after
  cause 4 was fixed (playlists read 134–458 ms warm).
- Live transcription on the owner's archive: no producer writes live audio to
  disk, and `plugin_transcribe: False` in the owner's settings. Both are owner
  decisions, not code defects.

## Appended 2026-11-27, later in the same session (HEAD 93d6919e)

Everything below is a reading of a command run after the table above was written.

### The live path, before and after

| row | before | after | where |
|---|---:|---:|---|
| `live#1` click to first frame | 16 629 ms | 627 ms / 1274 ms | `verify-live-preview-3s.mjs`, 2 runs |
| 20 s hold | overlay painted | PLAYED THROUGH, 0 ms overlay | same |
| live#2 | NO MEDIA | 622 ms, painted frame | same |
| handover buffer | 2 rebuffers, longest 1544 ms | longest 0 ms / 91 ms | same, `live#1:buffer` |

Five causes, each with its red arm, are in the sections above: the clock is the only
honest health signal, a one-shot handler that disarms its own timer must re-arm, a
high-water mark is not health, a reload under an in-flight fragment kills it, and the
pin rung was never warmed.

### Landed after the table

| sha | what | proof |
|---|---|---|
| `5c79bea2` | `covered_sec` is the union of kept bins; `_YOUTUBE_WARM_CACHE_MAX = 128` | `covered 30319.0 exceeds seen_by_a_rule_sec 22176.0`; `assert 168 == 128` |
| `16257a8a` | un-chew merge (`MOMENT_CONTINUITY_GAP_SEC = 60.0`) | `continuity disabled ... merged_from=23 merged_into=23` |
| `8b2a8f03` | watchdog pass: bounded reconcile pool, atomic start budget, pass-scoped `max_age_sec` | `8 x 1s lookups took 8016ms - the pass is serial` |
| `5dd78c32`, `93d6919e` | five + two capabilities added to the angles census | `PASS rows=350 pass=350 hole=0 capabilities=21` |
| `2d758bfa` | mock-theater census: 201 in-scope files, all LEGITIMATE | `revival/mock-theater-census-20261127.md` |

### Owner-visible numbers, on the served surface after a declared restart

- `GET /api/preview/moments/twitch/twitch-live-cellbit-1794996197000` -> `spans 17`
  with `continuity {gap_sec: 60.0, merged_from: 23, merged_into: 17}`; the control
  broadcast `1795289737000` stays at `65 -> 65` (no sub-60 s gaps there).
- `verify-control-panel.mjs` -> `PASS (9/9)`, `arc-bands-render bands=11 chips=11`,
  `arc-chip-cuts-its-spans click1 kept=65/65 chip=true; click2 kept=59/65 chip=false`.
- `test_quality_audit --gate` -> score 80 / PASS (was 70; the `prop_tests == 0` deduction
  is gone with two `@given` arms, and `mock_theater` stays saturated by a rule that
  counts mocks rather than theater).

### Still CANNOT-MEASURE, or blocked by an owner decision

- Live transcription on the owner's archive: no producer writes live audio to disk and
  `plugin_transcribe: False` in the owner's settings.
- A tightening rule for the moment detector: 0 of 244 kept spans carry fewer than two
  reasons, so the only evidence class that exists argues for loosening. A per-span
  human verdict is being built to create the missing population.
- The remaining 60.9-127.7 s inside the Twitch batch (`routers/live` per-channel payload
  fetches): measured, named, not yet cut.

## Appended 2026-11-27 (late), HEAD 4826b1b6: the watchdog pass finally fits its own interval

`archive_watchdog pass: channels=65 lookups=65` read from `backend/logs/api-seat.log`,
every sample on the running app after a declared restart to APPLY.

| when | ms | what had changed |
|---|---:|---|
| before | 176 719 / 286 640 (worst of 3) | serial reconcile |
| after `8b2a8f03` | 65 500 / 99 750 / 93 484 | bounded pool, atomic start budget |
| after `ff57bae5` (batch fix) | 118 875 | occupancy 1.09 -> 1.98 of 2, one sample, no improvement claimed |
| after `9ba868c9` (resolve fix) | 74 750 / 44 218 / 14 703 / 18 155 | InnerTube payload accepted on a UC-id match |

The pass interval is 60 s. Before the resolve fix it never fitted; now three of four
samples do. The 8.6 s-per-channel YouTube cost was an ownership check rejecting
InnerTube's display-name-only identity and falling back to yt-dlp - measured per channel
13.4-17.9 s -> 0.9-2.5 s on four independent channels, with the yt-dlp stage gone from
the trace entirely.

Also landed: the human verdict store (`89ffdcc0`) and its panel control (`5b7a0a9f`),
which gives the detector the labelled population it has never had; and `4826b1b6`, which
caught on the served surface what 27 unit arms could not - three controls sharing
`data-action` made `verify-control-panel.mjs` fail with `resolved to 3 elements`.

### What the numbers still do not cover

- One pass sample at 44 s is still two thirds of the 60 s interval; the ceiling is the
  product's own two-wide bound, not a bug.
- The `moment_verdicts` table has zero rows on the owner's archive: the tightening side
  of the tuner stays empty until the buttons are used.
