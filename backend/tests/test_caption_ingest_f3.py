"""F3 caption ingest — channel-add/scheduler pump + scope tests.

The channel caption-ingest pump (_run_channel_caption_ingest) walks the
FULL enumerated uploads+shorts+streams scope from a persistent deep_jobs
cursor, and shorts are NOT skipped a priori. The settings channel-add path
fires it non-blocking on its own daemon thread. These tests pin:

  * the pump's scope = the enumerated uploads+shorts+streams list, and a
    short is actually captioned (not skipped a priori);
  * per-pass budget + persistent cursor: resume continues exactly at the
    cursor, re-fetching nothing already processed;
  * the channel-add path fires the pump ONLY for NEW channels with a
    youtubeSlug (and the sweep runs on its own thread — the save is not
    blocked by it).

Enumerate/fetch seams are monkeypatched — no network.
Run from backend/: python -m pytest tests/test_caption_ingest_f3.py
"""
from __future__ import annotations

import pytest

from routers import archive
from routers import settings as settings_router


def _video(vid: str, created: str, title: str = "t", content_kind: str = "short") -> dict:
    return {
        "id": vid,
        "title": title,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "created_at": created,
        "channel": "deepchan",
        "content_kind": content_kind,
        "duration": 60,
        "duration_string": "1:00",
        "views": 10,
        "thumbnail_url": None,
    }


def _payload(vid: str, lines: list[tuple[float, str]]) -> dict:
    return {
        "url": f"https://www.youtube.com/watch?v={vid}",
        "lang": "pt",
        "source": "auto",
        "has_subtitles": True,
        "rows": [{"offset_sec": s, "text": t} for s, t in lines],
    }


@pytest.fixture()
def fast_pace(monkeypatch):
    monkeypatch.setattr(archive, "_DEEP_MIN_GAP_S", 0.0)


@pytest.fixture(autouse=True)
def _reset_caches():
    from services import archive_db

    archive._deep_enumerate_cache.clear()
    # The persistent per-channel cursor is shared state across tests — reset
    # it so one test's sweep can't resume another's cursor.
    try:
        archive_db.execute("DELETE FROM deep_jobs")
    except Exception:
        pass
    # The archive DB is the shared session store (see conftest) — transcripts
    # and no-captions markers written by an earlier module in the merged run
    # would make _deep_covered_ids pre-skip these tests' ids and break their
    # exact remote-fetch-count assertions. Wipe YouTube coverage state so each
    # caption test sees a cold store regardless of module/test order.
    try:
        archive_db.execute("DELETE FROM transcripts WHERE platform='youtube'")
        archive_db.execute(
            "UPDATE videos SET captions_unavailable_at=NULL WHERE platform='youtube'"
        )
    except Exception:
        pass
    yield
    archive._deep_enumerate_cache.clear()


def test_caption_pump_fetches_shorts_and_full_scope(monkeypatch, fast_pace):
    """The pump's scope is the enumerated uploads+shorts+streams list, and a
    short is NOT skipped a priori — it is captioned like any other."""
    videos = [
        _video("vid-upload", "2024-01-05T00:00:00+00:00", "u", content_kind="video"),
        _video("vid-short", "2024-01-04T00:00:00+00:00", "s", content_kind="short"),
        _video("vid-stream", "2024-01-03T00:00:00+00:00", "st", content_kind="stream"),
    ]
    calls: list[str] = []

    def fetcher(vid: str) -> dict:
        calls.append(vid)
        return _payload(vid, [(0.0, "césar aqui")])

    monkeypatch.setattr(archive, "_deep_enumerate", lambda handle: (videos, False, len(videos)))
    monkeypatch.setattr(archive, "_deep_fetch_transcript", fetcher)

    stats = archive._run_channel_caption_ingest("deepchan", budget=10)
    assert "vid-short" in calls, "a short in the scope must be captioned, not skipped"
    # OLDEST-FIRST walk (FIX-2): the pump's persistent cursor is a monotonic
    # resume index, so it requires APPEND-ONLY ordering — new uploads (greater
    # created_at) must land at the TAIL or a stale cursor would skip them
    # forever. 2024-01-03 stream is oldest -> processed first.
    assert calls == ["vid-stream", "vid-short", "vid-upload"]
    assert stats["processed"] == 3

    # Cursor persisted -> a second pump resumes at the cursor (no re-fetch).
    calls.clear()
    stats2 = archive._run_channel_caption_ingest("deepchan", budget=10)
    assert calls == [], "resume at cursor must not re-fetch processed videos"
    assert stats2["processed"] == 0


def test_caption_pump_stops_while_the_owner_is_using_the_app(monkeypatch, fast_pace):
    """OWNER-FIRST (measured 2026-10-30, §80.1).

    py-spy caught this pump inside the API process holding CPU while the owner
    was clicking:

        Thread (active+gil): "channel_1"
          traverse_obj (yt_dlp/utils/traversal.py:239)
          probe (backend/services/youtube_service.py:433)
          _union_rss_shorts (backend/services/youtube_service.py:496)

    The scheduler only yields BETWEEN channels, and one channel's pump is
    minutes. The break must park like the bot-gate break: no fetch, no budget
    burnt, and the cursor must NOT move past the video it did not process.
    """
    videos = [_video(f"o{i}", f"2024-01-{i+1:02d}T00:00:00+00:00", content_kind="video")
              for i in range(4)]
    calls: list[str] = []

    def fetcher(vid: str) -> dict:
        calls.append(vid)
        return _payload(vid, [(0.0, "nada relacionado")])

    monkeypatch.setattr(archive, "_deep_enumerate", lambda handle: (videos, False, len(videos)))
    monkeypatch.setattr(archive, "_deep_fetch_transcript", fetcher)

    archive._deep_jobs_put({
        "id": "caption-deepchan", "kind": "caption", "handle": "deepchan",
        "handle_norm": archive._deep_handle_norm("deepchan"), "query": "",
        "status": "running", "scanned": 1, "total": len(videos), "cursor": 1,
        "truncated": 0, "no_transcript": 0, "error": None,
    })
    monkeypatch.setattr(archive, "_owner_is_active", lambda: True)

    stats = archive._run_channel_caption_ingest("deepchan", budget=10)
    assert calls == [], "the pump fetched captions while the owner was using the app"
    assert stats["processed"] == 0
    assert stats["cursor"] == 1, "the cursor must not advance past the unprocessed video"

    # AND THE ENUMERATE IS GATED TOO. py-spy's GIL holder was `_deep_enumerate`
    # (yt-dlp's `_union_rss_shorts`), which runs BEFORE the per-video loop — a
    # loop-only gate would still pay a three-tab yt-dlp walk on every pass.
    enumerated: list[str] = []
    archive._deep_enumerate_cache.clear()
    monkeypatch.setattr(
        archive,
        "_deep_enumerate",
        lambda handle: (enumerated.append(handle) or ([], False, 0)),
    )
    archive._run_channel_caption_ingest("deepchan", budget=10)
    assert enumerated == [], "the enumerate ran while the owner was using the app"
    # Put the real seam back before the drain half below.
    monkeypatch.setattr(
        archive, "_deep_enumerate", lambda handle: (videos, False, len(videos))
    )

    # The owner goes quiet: the very same pump drains from where it parked.
    monkeypatch.setattr(archive, "_owner_is_active", lambda: False)
    stats2 = archive._run_channel_caption_ingest("deepchan", budget=10)
    assert len(calls) == 3
    assert stats2["cursor"] == len(videos)


def test_caption_pump_respects_budget_and_advances_cursor(monkeypatch, fast_pace):
    """A per-pass budget caps remote fetches; the cursor advances and the
    next pass resumes exactly there — nothing covered is re-fetched."""
    videos = [_video(f"b{i}", f"2024-01-{i+1:02d}T00:00:00+00:00", content_kind="video")
              for i in range(6)]
    calls: list[str] = []

    def fetcher(vid: str) -> dict:
        calls.append(vid)
        return _payload(vid, [(0.0, "nada relacionado")])

    monkeypatch.setattr(archive, "_deep_enumerate", lambda handle: (videos, False, len(videos)))
    monkeypatch.setattr(archive, "_deep_fetch_transcript", fetcher)

    stats1 = archive._run_channel_caption_ingest("deepchan", budget=2)
    assert len(calls) == 2, "budget=2 -> only 2 remote fetches in this pass"
    assert stats1["cursor"] >= 2

    calls.clear()
    stats2 = archive._run_channel_caption_ingest("deepchan", budget=10)
    assert len(calls) == 4, "resume fetches only the uncovered tail (6 total, 2 done)"
    assert stats2["cursor"] == len(videos)


def test_channel_add_spawns_caption_ingest_only_for_new_slugged(monkeypatch):
    """Channel-save path: adding a NEW youtube channel fires the caption
    pump; an existing channel, or one without a youtubeSlug, does not."""
    spawned: list[str] = []
    monkeypatch.setattr(archive, "_start_caption_ingest_channel",
                        lambda handle: spawned.append(handle))

    # Patch the OTHER saved-channel side-effects off so only our caption
    # kick runs (each is a lazy `from X import Y` inside the block, so
    # monkeypatching the module attribute before the call works).
    import services.archive_scheduler as sched
    import services.instant_preview as ip
    from services import preview
    from routers import live as live_router

    monkeypatch.setattr(sched, "kick_scheduler_pass", lambda: None)
    monkeypatch.setattr(ip, "remove_channel_previews", lambda cid: None)
    monkeypatch.setattr(live_router, "trigger_live_detection", lambda cid: None)
    monkeypatch.setattr(preview.warm, "warm_youtube_recent_channels",
                        lambda channels, per_channel=5: None)
    monkeypatch.setattr(settings_router, "_prioritize_new_channels",
                        lambda old, new: None)

    old = [{"id": "c1", "youtubeSlug": "oldchan"}]
    # settings_mgr must hold the OLD list so the block computes old_ids new.
    from deps import settings_mgr
    settings_mgr._settings.saved_channels = old
    update = settings_router.SettingsUpdate()

    class _Fake:
        saved_channels = [
            {"id": "c1", "youtubeSlug": "oldchan"},   # existing -> no pump
            {"id": "c2", "youtubeSlug": "newchan"},   # new + slug -> pump
            {"id": "c3", "youtubeSlug": ""},          # new, no slug -> skip
            {"id": "c4"},                             # new, no youtube -> skip
        ]

    update.saved_channels = _Fake.saved_channels
    settings_router._apply_settings_update(update)
    assert spawned == ["newchan"], f"expected only the new slugged channel, got {spawned}"


def test_caption_pump_new_video_at_tail_is_reached(fast_pace, monkeypatch):
    """FIX-2 regression: the pump walks OLDEST-FIRST, so a NEW upload (greater
    created_at) always lands at the TAIL of the sorted list. A resume at a
    mid-list cursor therefore still reaches it (cursor < len) instead of
    parking permanently the way a newest-first prepend would."""
    # Initial pass: c=2024-01-01 (oldest, index 0), b=2024-01-02, a=2024-01-03.
    initial = [
        _video("c", "2024-01-01T00:00:00+00:00", content_kind="video"),
        _video("b", "2024-01-02T00:00:00+00:00", content_kind="video"),
        _video("a", "2024-01-03T00:00:00+00:00", content_kind="video"),
    ]
    calls: list[str] = []

    def fetcher(vid: str) -> dict:
        calls.append(vid)
        return _payload(vid, [(0.0, "césar aqui")])

    monkeypatch.setattr(archive, "_deep_fetch_transcript", fetcher)
    # Pass 1: budget=1 -> only the OLDEST (c) is fetched; cursor advances to 1.
    monkeypatch.setattr(archive, "_deep_enumerate",
                        lambda handle: (initial, False, len(initial)))
    stats1 = archive._run_channel_caption_ingest("deepchan", budget=1)
    assert calls == ["c"], "pass 1 fetches only the oldest video (index 0)"
    assert stats1["processed"] == 1

    # A NEW upload (x, newer than everything) appears in the enumerate list.
    # OLDEST-FIRST sort appends it at the TAIL: [c, b, a, x].
    grown = initial + [_video("x", "2024-01-04T00:00:00+00:00", content_kind="video")]
    # Force the enumerate cache to refresh so the pump sees the GROWN list.
    archive._deep_enumerate_cache.clear()
    monkeypatch.setattr(archive, "_deep_enumerate",
                        lambda handle: (grown, False, len(grown)))
    calls.clear()
    stats2 = archive._run_channel_caption_ingest("deepchan", budget=10)
    # cursor (1) < new len (4) -> the uncovered videos AND the new tail one
    # are all reached. The new upload x is NOT parked forever.
    assert "x" in calls, "a newer upload must be reached on resume (tail, not prepended)"
    # b, a, and x are all still uncovered -> fetches exactly those three.
    assert calls == ["b", "a", "x"]
    assert stats2["processed"] == 3

# --- restart-safe caption-cursor reaper (finding T-A) -----------------------
#
# MEASURED 2026-11-09 on the live archive: 15 of 16 caption-ingest cursors were
# 'running' with an `updated_at` older than the process. Six sat at
# scanned == total (finished, never closed) and ten froze inside the same 33
# minutes (one process death, not ten failures). `_deep_mark_orphaned` refuses
# this family on purpose — a LIVE cursor is owned by a pump thread — so the
# predicate has to be the process's own start, not "status == running".

def _put_caption_cursor(cid: str, *, scanned: int, total: int, cursor: int) -> None:
    archive._deep_jobs_put({
        "id": cid, "kind": "caption", "handle": cid, "handle_norm": cid,
        "query": "", "status": "running", "scanned": scanned, "total": total,
        "cursor": cursor, "truncated": 0, "no_transcript": 0, "error": None,
    })


def _age_cursor(cid: str, seconds_ago: float) -> str:
    from datetime import datetime, timedelta, timezone

    from services import archive_db

    stamp = (
        datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    ).isoformat(timespec="seconds")
    archive_db.execute("UPDATE deep_jobs SET updated_at=? WHERE id=?", (stamp, cid))
    return stamp


def test_a_caption_cursor_older_than_the_process_is_reaped_keeping_its_cursor():
    """A stale 'running' cursor has no thread: flip it, keep scanned/cursor."""
    from services import archive_db

    _put_caption_cursor("caption-stale", scanned=42, total=100, cursor=42)
    _age_cursor("caption-stale", 3 * 24 * 3600)

    reaped = archive._deep_reap_stale_caption_cursors()

    row = archive_db.query(
        "SELECT status, scanned, cursor FROM deep_jobs WHERE id='caption-stale'"
    )[0]
    assert reaped >= 1, "the stale cursor was not reaped"
    assert row["status"] == "interrupted", dict(row)
    assert int(row["scanned"]) == 42, dict(row)
    assert int(row["cursor"]) == 42, dict(row)


def test_a_finished_caption_cursor_older_than_the_process_is_closed_done():
    """Six live cursors sat at scanned == total, finished and never closed."""
    from services import archive_db

    _put_caption_cursor("caption-finished", scanned=100, total=100, cursor=100)
    _age_cursor("caption-finished", 3 * 24 * 3600)

    archive._deep_reap_stale_caption_cursors()

    row = archive_db.query(
        "SELECT status, scanned, total, cursor FROM deep_jobs WHERE id='caption-finished'"
    )[0]
    assert row["status"] == "done", dict(row)
    assert int(row["scanned"]) == 100 and int(row["total"]) == 100, dict(row)


def test_a_live_caption_cursor_is_left_alone():
    """A cursor updated INSIDE this process's lifetime may have a pump thread.

    This is the guard the old refusal protected: the reaper must not touch it,
    and it must not touch a `kind='deep'` row either (that family has its own
    `_deep_mark_orphaned`). Both negatives are paired with a POSITIVE in the
    same call — a stale sibling that MUST flip and a `deep` row whose stamp is
    old enough that only the `kind` filter keeps it alive — because a negative
    alone passes vacuously when the reaper does nothing at all.
    """
    from datetime import datetime, timezone

    from services import archive_db

    _put_caption_cursor("caption-live", scanned=7, total=50, cursor=7)
    # Inside this process's lifetime, which is what a live pump writes.
    live = datetime.now(timezone.utc).isoformat(timespec="seconds")
    archive_db.execute(
        "UPDATE deep_jobs SET updated_at=? WHERE id='caption-live'", (live,)
    )
    _put_caption_cursor("caption-stale-sibling", scanned=11, total=99, cursor=11)
    _age_cursor("caption-stale-sibling", 3 * 24 * 3600)
    # Old enough that a reaper missing the `kind` filter would take it.
    archive_db.execute(
        "INSERT INTO deep_jobs (id, kind, handle, handle_norm, query, status,"
        " scanned, total, cursor, truncated, no_transcript, started_at, updated_at)"
        " VALUES ('deep-stale','deep','h','h','q','running',1,2,1,0,0,?,?)",
        ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
    )

    archive._deep_reap_stale_caption_cursors()

    row = archive_db.query(
        "SELECT status, scanned, cursor FROM deep_jobs WHERE id='caption-live'"
    )[0]
    assert row["status"] == "running", (
        f"the reaper flipped a LIVE caption cursor: {dict(row)}"
    )
    assert int(row["scanned"]) == 7 and int(row["cursor"]) == 7, dict(row)
    stale = archive_db.query(
        "SELECT status FROM deep_jobs WHERE id='caption-stale-sibling'"
    )[0]
    assert stale["status"] == "interrupted", (
        "the positive control did not flip, so the negative arm is vacuous: "
        f"{dict(stale)}"
    )
    deep = archive_db.query("SELECT status FROM deep_jobs WHERE id='deep-stale'")[0]
    assert deep["status"] == "running", (
        "the caption reaper must not touch the kind='deep' family"
    )


def test_a_broken_reap_never_escapes_into_the_router(monkeypatch):
    """The reaper runs from `_ensure_deep_jobs_table`, i.e. on the first
    deep_jobs touch of every process — including the API's startup path. A DB
    failure there is bookkeeping, not a request error: it must be logged and
    dropped, never raised into `_deep_jobs_put`/`_run_channel_caption_ingest`.

    HEAD before this change caught only `sqlite3.Error`, so any other failure
    (a closed connection, a locked attach, a driver `RuntimeError`) escaped.
    The positive control keeps the arm non-vacuous: the same call must flip a
    stale cursor when the DB works.
    """
    from services import archive_db

    _put_caption_cursor("caption-guard-ok", scanned=5, total=9, cursor=5)
    _age_cursor("caption-guard-ok", 3 * 24 * 3600)
    assert archive._deep_reap_stale_caption_cursors() >= 1, (
        "positive control: the reaper did not flip a stale cursor"
    )

    _put_caption_cursor("caption-guard-broken", scanned=1, total=9, cursor=1)
    _age_cursor("caption-guard-broken", 3 * 24 * 3600)
    real_execute = archive_db.execute

    def _boom(sql, *args, **kwargs):
        if "UPDATE deep_jobs SET status" in sql:
            raise RuntimeError("connection gone mid-reap")
        return real_execute(sql, *args, **kwargs)

    monkeypatch.setattr(archive_db, "execute", _boom)
    assert archive._deep_reap_stale_caption_cursors() == 0, (
        "a failing reap must report 0, not raise"
    )
    row = archive_db.query(
        "SELECT status FROM deep_jobs WHERE id='caption-guard-broken'"
    )[0]
    assert row["status"] == "running", dict(row)
