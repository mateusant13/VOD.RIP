# DM dm-938fd552aa4cc5b2bb93 — fair share between the owner's downloads and the archive drain

Source: lane `w1A:p1`, 2026-11-10. The DM reported: 30 audio-only pulls in six minutes gave
**13 completions and 14 failures**, every failure `downloaded stalled (0 B/s) — cancelling to free
the yt-dlp lock`, at **33-74 % progress**, while the SAME VODs completed when they won the race.
Two mechanisms were missing, and the DM named both.

## §1 Half one — the stall watchdog could not tell starvation from a dead source

`STALL_WATCHDOG_SEC = 90.0` (`backend/services/download_manager.py`) assumed "no bytes for 90 s
means the source is dead". With `max_workers=4` and two archive pulls sharing one egress, a dry
spell is what a **shared pipe** looks like, not a dead source.

Landed: `stall_budget_sec(active_pulls)` — the budget grows to
`90 s × clamp(active_pulls, 1, 4)` (max `STALL_BUDGET_MAX_SEC = 360 s`), so a genuine stall still
frees the process-wide yt-dlp lock inside the bounded window while a starved-but-alive pull is not
killed at 33 %.

## §2 Half two — nothing in the archive drain knew the owner had downloads running

The drain runs in a DIFFERENT process (`python -m services.archive_transcribe`), so the only signal
the two can share is a file. Landed:

- `backend/services/download_manager.py`
  - `USER_ACTIVITY_FILENAME = "user-downloads-active.json"` under `app_data_dir()`
    (`%APPDATA%\VOD.RIP`), `USER_ACTIVITY_TTL_SEC = 120`.
  - `note_user_activity(n)` — atomic write (`os.replace`) of `{"active": n, "ts": <epoch>}`.
  - `user_downloads_active(now=None)` — reads it; any doubt (**missing, unparsable, stale**) answers
    `0`. The failure mode is "the queue runs as before", never "the queue is throttled by a ghost".
  - `DownloadManager._activity_heartbeat` — one daemon per manager, ticks at 15 s, writes only when
    the count changes; `start_download` additionally publishes **at submit time**, because the
    owner's click is the moment the drain must make room.
- `backend/services/archive_transcribe.py`
  - `_pull_lane_cap()` — `1` while `user_downloads_active() > 0`, else `_PULL_LANES` (2).
    **Never zero**: the queue keeps moving (owner's rule — optimize, never stop).
  - `_prefetch_lanes_free()`, both `_prefetch_start` gates and the drain's log line now read the cap
    instead of the constant.

## §3 Proof

`backend/tests/test_user_download_admission.py` — 7 tests, all green:

| test | what it pins |
|---|---|
| published count reads back | the file round-trips |
| stale snapshot → 0 | TTL guard |
| missing/garbage → 0 | a dead manager cannot throttle the queue |
| the drain holds one lane back | `_pull_lane_cap()` 2 → 1, and `>= 1` |
| a quiet manager restores full width | 1 → `_PULL_LANES` |
| the real gate refuses a pull | one lane busy + owner downloading → `_prefetch_lanes_free() == 0` and `_prefetch_start(...) is None` |
| the same gate admits it when idle | `_prefetch_lanes_free() == 1` |

**RED on the pre-fix code** (`git stash` of `archive_transcribe.py`, same test file):

```
FAILED test_the_drain_holds_one_lane_back_for_the_owner
    AttributeError: module 'services.archive_transcribe' has no attribute '_pull_lane_cap'
FAILED test_the_lane_gate_refuses_a_pull_while_the_owner_downloads
    assert 1 == 0   # _prefetch_lanes_free() handed a free lane to the drain while the owner downloaded
2 failed, 1 passed, 4 deselected
```

Restored and re-run together with the neighbour file:
`py -3 -m pytest backend/tests/test_user_download_admission.py backend/tests/test_download_cancel_deadlock.py -q`
→ **11 passed in 10.42 s**.

## §4 What is NOT proved, and why

- The card asks for **30 real audio pulls with zero false stalls**. That arm needs the new code
  SERVING (`download_manager` lives in the API process, `archive_transcribe` in the transcribe
  child), and both running processes still carry the pre-fix code. Same restart-ownership
  constraint as the other cards of today: a forced `/api/exit` buys the 1.65 GB model re-read, so it
  is the owner's call, not a lane kill. `[INFERENCE]` until then: the 14 failures of the DM are
  attributed to the stall-watchdog premise (directly measured by that lane) and the missing
  admission signal (measured here as absent from the code path).
- A live check of the published file on the owner's own profile needs one real download through the
  restarted API; the file will appear at `%APPDATA%\VOD.RIP\user-downloads-active.json`.
