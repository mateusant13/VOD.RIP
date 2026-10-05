# Handoff — in-preview mini editor (lane `agent/clip-editor`)

Status: **complete, committed, verified.** Resume after the mcode runtime restart
(~08:06) was needed only because the handoff report was lost — no work was redone.

- Branch: `agent/clip-editor` · worktree `I:\TEMP\wt-clip-editor`
- Commits: `ec7f84e` (feature, mine) + `5ddc73c` (backend test, other lane — additive, no conflict)
- Files present in HEAD and on disk: all 4 new + 1 modified.

## 1. What already existed vs what I actually added

**The capability was ~95% built before I started. The delta is the in-preview entry point only.**

Already working end-to-end (verified by reading, not assumed):

| Piece | Where |
|---|---|
| Range maths | `src/trimUtils.ts:12` `clampTrimEndpoints`, `:151` `adjustTrimEndpointByDelta`, `:53` `trimButtonDeltaForEndpoint` |
| Twitch clip bounds/validation | `src/twitchClip.ts:15-17` `TWITCH_CLIP_MIN/MAX_SEC`, `:170` `twitchClipDurationError` |
| Twitch clip hand-off | `src/twitchClip.ts:221` `ensureTwitchClipExtension`, `:334` `openTwitchClipEditorInBrowser`, `:33` `reportClipEvent` |
| The clip UI | `src/components/TwitchClipPopup.tsx` (56 KB), `createInBrowser` at `:767` |
| Main-window trim rail | `src/App.tsx:6439-6472` |
| Main-window download w/ trim | `src/App.tsx:4483` sends `crop_start`/`crop_end` |
| SRT rebase by `crop_start` | `backend/services/download_sidecars.py:337` |
| Endpoint accepts the pair | `backend/models/schemas.py:29-30`; `backend/routers/downloads.py:260` |

**The actual gap:** in `ChannelExplorePopup` the Download button's own title is
`"Open in main preview to download"` (`ChannelExplorePopup.tsx:2268`) — it only
*hands off*. The clip button opened the separate `TwitchClipPopup` modal. So
range-select and cut-and-download did not exist inside a preview window at all.

**Checked the other three named popups and deliberately did not touch them:**
- `ArchiveSearchPopup.tsx` — chat-search modal, **no video element, no trim, no clip** (only `String.trim()` matches).
- `LocalFilePopup.tsx` — local-file *list*; no `<video>`, no clip/download.
- `LivePlayerPopup.tsx` — live edge; `:2646` literally says *"No trim here"*. A range isn't a range until archived.

## 2. File-by-file

| File | Lines | What |
|---|---|---|
| `src/previewMiniEditor.ts` | new, 237 | Pure helpers. **No new range maths** — every clamp/nudge delegates to `trimUtils`. Owns only the default selection, keyboard-step contract, and the download body. |
| `src/components/PreviewMiniEditor.tsx` | new, 479 | The editor UI. `cutAndDownload` `:228`, `apiPost` `:245`, `clipToTwitch` `:262`, needles `role="slider"` `:308`. |
| `src/components/PreviewMiniEditor.test.tsx` | new, 238 | 15 component tests. |
| `src/previewMiniEditor.test.ts` | new, 241 | 27 helper tests. |
| `src/ChannelExplorePopup.tsx:160` | +5 | `shouldIgnorePlayerKeyEvent` ignores events inside `[data-preview-mini-editor]` — a focused needle no longer *also* skips the video. |
| `src/ChannelExplorePopup.tsx:1329` | +7 | `editorOpen` added to the chrome-measure effect deps so the frame snap re-centres when the editor expands. |
| `src/ChannelExplorePopup.tsx:1673` | moved | `showClipNotice` moved up **verbatim** so the editor reuses the existing notice row instead of adding a second one. |
| `src/ChannelExplorePopup.tsx:1706` | +19 | Editor rendered inside `timelineUi` → shows in normal **and** fullscreen preview. |

## 3. Real test output (verbatim)

`npx tsc --noEmit` → `TSC_EXIT=0`

Contract suites (trimUtils, twitchClip, FrameOverlay, PreviewChatPanel, ChannelExplorePopup):
```
 Test Files  5 passed (5)
      Tests  141 passed (141)
   Duration  12.94s
EXIT=0
```

Full suite:
```
 Test Files  53 passed (53)
      Tests  928 passed (928)
   Duration  50.43s (transform 38.50s, setup 36.58s, import 75.15s, tests 123.25s, environment 299.37s)
VITEST_EXIT=0
```

Backend (`test_download_sidecars` + `test_twitch_clips` + `test_dash_clip_range`):
```
...........................................................              [100%]
59 passed in 31.47s
PYTEST_EXIT=0
```

No e2e added → no Playwright / port 7897-5173 reuse relied on.

## 4. How `crop_start` reaches the sidecar

```
cutAndDownload (PreviewMiniEditor.tsx:228)
  → miniEditorDownloadBody (previewMiniEditor.ts) — emits crop_start AND crop_end together
  → apiPost('/api/download/clip', body)            PreviewMiniEditor.tsx:245
  → routers/downloads.py:260  start_download(crop_start=, crop_end=, **_sidecar_kwargs)
  → download_sidecars.py:337  format_transcript_txt(kept, rebase_sec=crop_start or 0.0)
```

Tests pin this: `crop_start: 120, crop_end: 150, include_transcript: true` on the
actual POST body, plus one asserting the pair is never half-emitted.

## 5. One real bug I introduced and fixed

`miniEditorRangeFromRail` initially passed `sec` as `rawStart` for both needles —
but `clampTrimEndpoints`' `move:'out'` branch reads `rawEnd`, so **dragging the
out-needle was silently ignored**. Caught by test, fixed in `previewMiniEditor.ts`.
Two other failures were wrong *test expectations* (a needle can't shrink by growing;
clicking a needle doesn't set "active" — focus/pointerdown do); I corrected the
tests, not the code.

## 6. Deliberately skipped

- The 3 non-VOD popups — reasons in §1; an editor there would be a fabricated requirement.
- **No test assertions deleted** anywhere. No `dangerouslySetInnerHTML`. No API response
  shape changed (additive only). Concurrency cap / transcribe budget untouched.
- No e2e spec.

**Assumptions:** `include_transcript: true` by default for a cut (matches the backend's
own default, so the SRT is never silently skipped); the editor starts collapsed (~20 px)
so default preview chrome is unchanged.

**Risks:** none blocking. Untracked `tmp_tsc.txt` / `tmp_vt.txt` / `tmp_vt2.txt` in the
worktree are scratch from another lane — not mine, left alone.

## Checklist

- [x] Established + reported what already exists; feature composes it, no parallel universe
- [x] Select a range from inside a preview window
- [x] Create a Twitch clip from that selection
- [x] Cut and download that selection locally
- [x] Trimmed download gets a transcript sidecar rebased by `crop_start`
- [x] Keyboard accessible, correct ARIA, frame-mode drag/snap not regressed
- [x] `npx tsc --noEmit` clean (exit 0)
- [x] New tests (44) added; all pre-existing trim/clip/frame/panel tests pass (928 total)
- [x] Backend suites pass (60)
- [x] **Re-verified on the rebased branch** — see §7

## 7. Post-restart re-verification (DONE)

The branch was rebased onto a newer `main` (base moved `9c7da25` → `c7738de`) after
my first green run, and the feature commit was replayed as `ec7f84e`. Re-run on the
current HEAD:

```
npx tsc --noEmit   → TSC_EXIT=0
npx vitest run
 Test Files  53 passed (53)
      Tests  928 passed (928)
   Duration  63.26s
VITEST_EXIT=0
```

Backend:
```
............................................................             [100%]
60 passed in 9.32s
PYTEST_EXIT=0
```
(60, not 59 — the other lane's `5ddc73c` added one sidecar test.)

The rebase preserved the feature diff byte-for-byte (same 5 files, 1235 insertions /
7 deletions) and the `data-preview-mini-editor` guard, `editorOpen` re-measure dep and
`<PreviewMiniEditor>` wiring are all still in `ec7f84e`.

`5ddc73c` (other lane) touches only `backend/tests/test_download_sidecars.py` — purely
additive, no conflict with this feature.

