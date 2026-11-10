# TC-20261110 — expired upstream VODs: the verdict is now persisted

**Defect.** `videos` held 20 613 rows and `status` was a CONSTANT: a grep of the
whole backend finds `status='known'` written on every insert and never updated
by any upstream verdict. Twitch VOD `2883275549` was still listed and still
clickable long after Twitch removed it; every click paid the resolve to learn
what the previous click had already learned.

## 1. The numbers this fixes (measured 2026-11-10, receipt context in
`runs/TC-20261027-preview-3s.md` §103)

| measurement | value |
|---|---|
| `videos` rows | 20 613 |
| Twitch rows with no `archive_path` | 5 795 |
| …of those, `started_at` older than Twitch's ~60-day retention (before 2026-09-11) | **4 243** |
| distinct `videos.status` values in the DB | `known` (one) |
| a click on `2883275549` | `get_vod_playback_sync` → `TwitchVodUnavailable` after **9.0 s** (24.8 s with the capped boot) |

So this is a class, not one row: the same resolve is bought again on every
click of 4 243 rows, and nothing in the DB records the answer.

## 2. The shape (why two columns and not `status`)

`videos.status` has `CHECK (status IN ('known','downloading','ready','failed'))`.
An expired VOD is none of those — `failed` would claim a download that never
ran, and it is the column the download pipeline drives. The verdict therefore
rides its own nullable pair on the same row, exactly the shape
`captions_unavailable_at` already uses:

```sql
ALTER TABLE videos ADD COLUMN vod_unavailable_at      TEXT;  -- ISO UTC
ALTER TABLE videos ADD COLUMN vod_unavailable_reason  TEXT;  -- the resolver's message
```

`backend/services/archive_db.py::_ensure_vod_unavailable_columns` (registered in
the migration chain) + `mark_vod_unavailable` / `clear_vod_unavailable` /
`vod_unavailable`.

## 3. Who writes it, who reads it

`backend/services/vod_availability.py` is the ONE place:

- `identity(url)` reuses `instant_preview._opened_ids` — the same URL→ids regexes
  the preview clip path uses, so a second parser cannot disagree with it.
- `remember_gone(url, reason)` — called ONLY on a **terminal** verdict, decided
  by `is_terminal_gone(exc, url)`:
  - `TwitchVodUnavailable` (Twitch itself reports no playable source),
  - `KickNotFound` / `KickVideoUnavailable`,
  - a YouTube message that `youtube_http_status` classifies as 404
    (removed / private / unavailable family — pure classification, no probe).
  A 503 (bot gate), a Kick gate/429, a timeout and a network blip are explicitly
  NOT remembered — that is the arm that stops a transient fault from hiding a
  playable video for the window.
- `fresh_verdict(url)` — one primary-key SELECT, answers the stored reason while
  the stamp is younger than `FRESH_S = 86 400 s`, else `None`.
- `forget(url)` — issued by the resolve pipeline on success. It runs a single
  `UPDATE … WHERE vod_unavailable_at IS NOT NULL`, so the ordinary click pays one
  statement and no WAL churn.

**Writer:** `services/preview/session.py::_resolve_pending_session` — the thread
where every resolve actually ends, inline or deferred (§3b). Terminal failure →
`remember_gone`, success → `forget`.

**Reader:** `backend/routers/preview.py::preview_create_session` refuses with the
stored reason (404 + the resolver's own message, which is what the client's
permanent-failure regex already expects) **before** the warm/pending machinery.
The guard sits deliberately OUTSIDE the route's `try`: an `HTTPException` raised
inside it would be re-wrapped as a 500.

Binding a window instead of a permanent marker is the trade: a wrong permanent
refusal hides a playable VOD forever, a 24 h window costs one re-resolve a day
on a genuinely dead row.

## 3b. The writer had to move: a deferred resolve never reaches the route

First cut put the mark in the route's three terminal handlers. Measured on the
LIVE API (pid 30336, `:7897`, new code, 2026-11-10 20:2xZ) with the real dead
VOD `2883275549`:

```
POST /api/preview/session  x3   -> http=200 in 0.106 / 0.091 / 0.099 s
marker on the row after 12 s    -> (None, None)   <- NOT WRITTEN
```

Cause, and it is structural: a cold resolve is DEFERRED — the POST registers the
session and answers `resolving: true` in ~100 ms, and the resolve fails on its
own thread afterwards (`_resolve_pending_session`), where the exception becomes
`shell.resolve_exc`. The route's handlers only ever see that exception when the
failure lands inside the 2.5 s inline window, so the mark would have covered a
minority of clicks and the receipt would have claimed a fix that did not apply
to the case it was written for.

The writer moved to `services/preview/session.py::_resolve_pending_session`:
terminal verdict → `remember_gone`, and a successful resolve → `forget`. One
writer for every resolve, inline or deferred; the route keeps only the READ
(the guard) and the warm-path `forget`. The terminal/transient classification
lives in `vod_availability.is_terminal_gone` and is the SAME one the route uses
for its status code, so the stored verdict can never disagree with the answer
the user was given.

Two test arms pin exactly this pair: a terminal `TwitchVodUnavailable` from the
resolve thread writes the marker; a `RuntimeError` (gate/network) writes nothing.

The classifier is deliberately PURE (`youtube_http_status(exc)`, no
`structured_playability` probe): it runs on a resolve thread that has already
failed, and the first cut — which called `youtube_error_response(...)`, i.e. a
network playability lookup — hung the test slice on this throttled box instead of
answering. Marking a row is not worth a second upstream call on a path that has
just proved upstream is unhappy.

## 4. Verification

`backend/tests/test_vod_availability.py`, run capped
(`python -m watcher run --cpu 20 --single -- py -3 -m pytest`):

```
cd backend
PYTHONPATH=I:/!watcher python -m watcher run --cpu 20 --single -- \
  py -3 -m pytest tests/test_vod_availability.py -q
-> 9 passed, 1 warning in 71.39s ; child exit code 0
   (the 71 s is this box at 99.9 % busy, measured in the same window; the
    box's `watcher run --cpu 20` cap is what keeps the slice from adding to it)
```

| arm | what it pins |
|---|---|
| migration idempotent | both columns exist after two calls |
| proved verdict reads back with its reason | the stamp is ON THE ROW, not in a process cache |
| a stale verdict is not trusted | inside the TTL → refused; past it → `None` (the resolve runs) |
| a successful resolve releases it | `forget` clears stamp + reason |
| an unparseable URL can never be marked | channel page and unknown VOD id are no-ops |
| the resolve thread marks a TERMINAL failure | `TwitchVodUnavailable` from the deferred resolve writes the stamp the POST never saw |
| a TRANSIENT failure is never marked | a gate/network `RuntimeError` writes nothing — the arm that stops a false verdict |
| the route refuses with the STORED reason | 404 + the exact stored text, resolver never reached |
| RED control: without the guard the same click reaches the resolver | the pair proves the 404 comes from the guard, not from anywhere else in the route |

## 5. Live proof on the serving API (pid 47172, `:7897`, real DB `H:\VOD.RIP-data\archive.db`)

| step | surface | result |
|---|---|---|
| click 1 on `2883275549` | `POST /api/preview/session` | `200` in **0.304 s** (deferred resolve), background failure |
| marker, 20 s later, read from the DB | `sqlite3 mode=ro` | `2026-11-10T20:30:55+00:00` / `TwitchVodUnavailable: Twitch VOD 2883275549 is unavailable …` |
| click 2 | same POST | **`404` in 0.021 s** with the stored reason, no resolve |
| click 3 | same POST | `404` in 0.226 s, same body |
| NEGATIVE CONTROL: a healthy YouTube row (`b4X7Szb8fH0`) | same POST | `200`, full session (`mux_ready=true`, `playlist_ready=true`, 6 heights) — the guard does not touch a playable row |

Before this change the same click answered `200`, failed the resolve ~9 s later,
and the row stayed clickable indefinitely (that 9.0 s is the card's measurement
of the resolve itself). After: 21 ms, with the reason the resolver had produced.

## 6. What this does NOT do (declared, not skipped silently)

- **The listing still offers the row.** `/api/channel/videos` and the grid do not
  read `vod_unavailable_at` yet, so a dead row stays visible until the UI
  contract for it is decided (hide? dim + "removed upstream"?). That decision is
  the owner's; the fix here makes the CLICK cheap (~ms instead of 9 s) either
  way.
- **Nothing backfills the 4 243 historical rows.** The marker is written by the
  next resolve that fails, which is now one click (or one warm pass) per row
  instead of a sweep. A backfill would need a resolve per row, i.e. 4 243 × 9 s
  of upstream traffic — deliberately not run.
