# Bend 2 in VOD.RIP — reference bundle

Ported 2026-10-29 from `consultgpt` (owner order, same day). Byte-identical copies.

| file | sha256 |
|---|---|
| `BEND_PROOFS_REFERENCE.md` | `f27cfadfa77edd63fe3e97f12396cf49faa30f5d967c2ef7460f26632f480949` |
| `BEND_LAW_GUIDE.md` | `7f50a5fc627c5db1dfaf982addd02d980e8043cc685f4f342654533027ae212d` |
| `BEND2_SOURCE_AUDIT_2026-10-28.md` | `c893dbf37023ccb5f18d5381ea0e940fd2a31d65901abcf4a33ee48f0b4a018a` |
| `BEND_VERIFICATION.md` | `73fa58dd13129752b308219e0a7a021797ef09fb25636e806169a52aa8037898` |
| `EVOLUTION_TOOLCHAIN.md` | `3f5ed4d0e35d46a8295995bdfca61182344aef20c0c6c1e5df3dd06ca7714be3` |

Read `BEND_PROOFS_REFERENCE.md` first (contract, syntax, six-check gate, F-6/F-6b traps),
then `BEND_LAW_GUIDE.md` (five law-writing rules, E11.5 worked example).

## The contract, once

Human writes `LAWS.bend` (claims only, one `law` each). Agent writes `PROOF.bend`
(`import LAWS.bend as Laws`, one `def Laws.<law>` per claim, plus refutation helpers). **The gate
is `bend PROOF.bend --verdict`** in WSL `ubuntu-bend`; `--check-only` proves nothing and is never
a gate. Every law ships a **negative control that must fail** and names the law it falsifies. A
law proves the *pure model*; a `tests/` mirror binds it to the **real production function**, and
must go RED when the fix is neutralised. Name the production input that reaches the law (F-6).

## VOD.RIP's goal, as the owner stated it (2026-10-27/29)

*"any preview for livestreams or vods and videos in general should be all cold or warm less than
3 seconds; and livestreams should be shown at start, before the user even clicks the channels
tab."*

`< 3000 ms` is a **budget**, and a budget is never a law (`BEND_LAW_GUIDE.md` §"What a proof
CANNOT show", item e). The existing falsifier is the right instrument and stays the instrument:
`node scripts/verify-live-preview-3s.mjs` — real Chromium, arms `startup` / `live` / `vod`, exit
0 only when every *measured* arm is under 3000 ms. Its own header records why curl is not
enough: the Vite proxy, the browser connection pool, module transforms and the app's **boot
wave** dominate (measured: `/api/health` 10 317 ms during the wave vs 13 ms after).

Bend's job here is the **pure decision core underneath that budget**: which source is chosen,
in which order, what counts as "ready", what a retry may and may not do. Prove those; measure
the milliseconds.

## Where the laws attach (paths verified on disk 2026-10-29)

Frontend (TypeScript, each with a sibling test file):

- `src/instantPreview.ts` — `videoIdFromOpenedUrl`, `findInstantPreview`,
  `INSTANT_PREVIEWS_TTL_MS = 30_000`. The 0-click path: a URL maps to a preview entry or null.
- `src/previewRetry.ts` — `previewRetryMode`, `previewRetryAfterError`,
  `PREVIEW_FIRST_OUTPUT_CEILING_MS`, `PREVIEW_STAGE_TOTAL_CEILING_MS`,
  `classifyPreviewDeadline`, `previewDeadlineFire`, `previewDeadlineRetry`,
  `previewDeadlineVerdict`. The densest pure surface in the tree: a whole state machine.
- `src/previewStartTimeout.ts` — `PreviewStartTimeout`, `PREVIEW_START_TIMEOUT_MS = 60_000`.
- `src/previewPlaybackBus.ts` — `UNPAUSE_GUARD_MS = 2000`, `noteUserUnpause`.
- `src/previewPlayerUtils.ts`, `src/previewTiming.ts`, `src/liveEntryFallback.ts`,
  `src/livePlayerLevels.ts`, `src/LiveNowStrip.tsx`.

Backend: `backend/services/` (preview/warm services), `backend/routers/`.

## Seed laws — claims to write first (one file each)

1. **`a_ready_preview_is_never_reported_unready`** (and its converse, as a separate claim):
   the readiness classifier is a function of the measured level, not of time elapsed —
   `ready(level_i) == ready(level_j)` whenever `level_i == level_j`. Kills a flapping preview.
2. **`a_deadline_fires_exactly_once`.** `previewDeadlineFire` returns `first-output` at most once
   per stage, and `total` only after it. Paired with a **REJECTS** clause — a no-op that never
   fires must FAIL (`cancel_idempotent` + `cancels_queued` upstream pattern).
3. **`retry_never_escalates_below_the_stage_ceiling`.** `previewDeadlineRetry(...) =
   escalate-full → every earlier fire was `retry-stage``. Ordering law over the retry machine.
4. **`an_entry_that_is_not_a_preview_is_not_offered`.** `findInstantPreview(u) = e → e.url` maps
   to a video id derived by `videoIdFromOpenedUrl`, i.e. no preview is ever offered for a URL the
   extractor could not identify.
5. **`a_warm_entry_is_never_replaced_by_a_colder_one`.** Given the warm/cold lattice, a selection
   step is monotone: it never downgrades the source already chosen for the same key.

Each of 1–5 has a mirror in the sibling `*.test.ts` shape already used in `src/` — build the
mirror from the production module, neutralise the fix, and assert the SAME grid now violates.

## Falsifier to keep (already exists, must stay load-bearing)

`node scripts/verify-live-preview-3s.mjs` — do not replace it with a unit test. It is the only
artifact that measures the owner's number. The gate for this goal is its exit code, plus the
per-arm `ms` it prints.

## Toolchain

`wsl -d ubuntu-bend -e bash -lc 'bend version'` → 2.0.39 (latest release). `--verdict` needs
Lean ≥ 4.34.0 (`~/.elan/bin/lean`). Explicit PATH on every call (F-4). Alpine cannot run Lean.
