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
