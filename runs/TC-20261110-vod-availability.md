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
- `remember_gone(url, reason)` — called ONLY on a **terminal** verdict:
  - `TwitchVodUnavailable` (Twitch itself reports no playable source),
  - `KickNotFound` / `KickVideoUnavailable`,
  - YouTube `status == 404` from the structured playability lookup.
  A 503 (bot gate) and a Kick gate/429 are explicitly NOT remembered — that is
  the arm that stops a transient fault from hiding a playable video.
- `fresh_verdict(url)` — one primary-key SELECT, answers the stored reason while
  the stamp is younger than `FRESH_S = 86 400 s`, else `None`.
- `forget(url)` — issued on both successful serve paths (warm reuse and a
  resolved session). It runs a single `UPDATE … WHERE vod_unavailable_at IS NOT
  NULL`, so the ordinary click pays one statement and no WAL churn.

`backend/routers/preview.py::preview_create_session` refuses with the stored
reason (404 + the resolver's own message, which is what the client's permanent-
failure regex already expects) **before** the warm/pending machinery, and marks
on the three terminal handlers. The guard sits deliberately OUTSIDE the route's
`try`: an `HTTPException` raised inside it would be re-wrapped as a 500.

Binding a window instead of a permanent marker is the trade: a wrong permanent
refusal hides a playable VOD forever, a 24 h window costs one re-resolve a day
on a genuinely dead row.

## 4. Verification

`backend/tests/test_vod_availability.py`, run capped
(`python -m watcher run --cpu 20 --single -- py -3 -m pytest`):

```
cd backend
PYTHONPATH=I:/!watcher python -m watcher run --cpu 20 --single -- \
  py -3 -m pytest tests/test_vod_availability.py -q
-> 7 passed, 1 warning in 12.24s ; child exit code 0
```

| arm | what it pins |
|---|---|
| migration idempotent | both columns exist after two calls |
| proved verdict reads back with its reason | the stamp is ON THE ROW, not in a process cache |
| a stale verdict is not trusted | inside the TTL → refused; past it → `None` (the resolve runs) |
| a successful resolve releases it | `forget` clears stamp + reason |
| an unparseable URL can never be marked | channel page and unknown VOD id are no-ops |
| the route refuses with the STORED reason | 404 + the exact stored text, resolver never reached |
| RED control: without the guard the same click reaches the resolver | the pair proves the 404 comes from the guard, not from anywhere else in the route |

## 5. What this does NOT do (declared, not skipped silently)

- **The listing still offers the row.** `/api/channel/videos` and the grid do not
  read `vod_unavailable_at` yet, so a dead row stays visible until the UI
  contract for it is decided (hide? dim + "removed upstream"?). That decision is
  the owner's; the fix here makes the CLICK cheap (~ms instead of 9 s) either
  way.
- **Nothing backfills the 4 243 historical rows.** The marker is written by the
  next resolve that fails, which is now one click (or one warm pass) per row
  instead of a sweep. A backfill would need a resolve per row, i.e. 4 243 × 9 s
  of upstream traffic — deliberately not run.
