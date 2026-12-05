"""Ingest-time Twitch chat backfill tests — _kick_ingest_chat_backfills.

No network: the filtering tests stub routers.archive._kick_backfill to record
calls; the worker-thread regression runs the real kick chain with only the
network/heavy-DB leaves patched. The archive DB is a fresh temp file per test
(VODRIP_ARCHIVE_DB env isolation). Covers:
  - only chat-less numeric Twitch items get kicked; with-chat rows, Kick
    rows and synthetic watchdog ids never do
  - the newest-4 burst cap is respected with 6 candidates
  - an exception inside the kick path is swallowed (returns 0)
  - a worker-thread ingest kick submits the coroutine to the owning event loop
"""

import asyncio
import os
import pathlib
import tempfile
import threading

import pytest

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="ingest-chat-backfill-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")

from services import archive_db  # noqa: E402  (env must be set first)
from services import archive_twitch  # noqa: E402
from services import channel_cache  # noqa: E402
from routers import archive as archive_router  # noqa: E402
from routers import channels as channels_router  # noqa: E402
from routers.channels import _kick_ingest_chat_backfills  # noqa: E402


@pytest.fixture
def scratch_db(monkeypatch, tmp_path):
    """Fresh archive DB per test; module connection rebound to tmp path."""
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    archive_db._conn = None
    archive_db._schema_ready = False


def _item(vid: str, created_at: str, platform: str = "Twitch") -> dict:
    return {"id": vid, "platform": platform, "title": f"vod {vid}", "created_at": created_at}


def _seed_video(vid: str, started_at: str) -> None:
    archive_db.upsert_video({
        "platform": "twitch",
        "video_id": vid,
        "channel": "cellbit",
        "title": f"vod {vid}",
        "started_at": started_at,
        "kind": "vod",
    })


def _seed_chat(vid: str) -> None:
    archive_db.insert_messages("twitch", vid, [
        {"offset_sec": 1.0, "username": "u", "text": "hi",
         "badges": [], "emotes": []},
    ])


def _kick_stub(calls: list):
    def _stub(video_id: str, channel: str, **kwargs) -> str:
        calls.append((video_id, channel))
        return "queued"
    return _stub


def test_only_chatless_numeric_twitch_items_kicked(scratch_db, monkeypatch):
    """With-chat rows, synthetic watchdog ids and other platforms never kick."""
    _seed_video("1001", "2026-08-01T00:00:00Z")          # chat-less -> kick
    _seed_video("1002", "2026-08-01T01:00:00Z")
    _seed_chat("1002")                                   # already has chat
    _seed_video("twitch-live-cellbit-123", "2026-08-01T02:00:00Z")  # watchdog
    calls: list = []
    monkeypatch.setattr(archive_router, "_kick_backfill", _kick_stub(calls))

    items = [
        _item("1001", "2026-08-01T00:00:00Z"),
        _item("1002", "2026-08-01T01:00:00Z"),
        _item("twitch-live-cellbit-123", "2026-08-01T02:00:00Z"),
        _item("k1", "2026-08-01T03:00:00Z", platform="Kick"),
    ]
    queued = _kick_ingest_chat_backfills(items, "cellbit")

    assert queued == 1
    assert calls == [("1001", "cellbit")]


def test_burst_cap_respected_with_six_candidates(scratch_db, monkeypatch):
    """Six chat-less numeric candidates -> only the newest 4 are kicked."""
    for i in range(6):
        _seed_video(f"200{i}", f"2026-08-01T0{i}:00:00Z")
    calls: list = []
    monkeypatch.setattr(archive_router, "_kick_backfill", _kick_stub(calls))

    items = [_item(f"200{i}", f"2026-08-01T0{i}:00:00Z") for i in range(6)]
    queued = _kick_ingest_chat_backfills(items, "cellbit")

    assert queued == 4
    assert [vid for vid, _ in calls] == ["2005", "2004", "2003", "2002"]


def test_kick_exception_is_swallowed(scratch_db, monkeypatch):
    """A failing kick path returns 0 and never propagates."""
    _seed_video("3001", "2026-08-01T00:00:00Z")

    def _boom(video_id: str, channel: str, **kwargs) -> str:
        raise RuntimeError("kick failed")

    monkeypatch.setattr(archive_router, "_kick_backfill", _boom)
    queued = _kick_ingest_chat_backfills(
        [_item("3001", "2026-08-01T00:00:00Z")], "cellbit"
    )

    assert queued == 0


async def test_channel_ingest_worker_thread_submits_backfill_to_owner_loop(
    scratch_db, monkeypatch
):
    """Production shape: channel ingest persists on _INDEX_WRITE_POOL, while
    only the backfill coroutine submission may cross back to the request loop.

    The network/heavy-DB leaves are patched, not the kick path itself: the real
    channel_videos -> _kick_ingest_chat_backfills -> _kick_backfill ->
    _run_backfill chain must run.
    """
    channel = "ingestloop4001"
    video_id = "4001"
    calls: list = []
    backfill_done = threading.Event()
    merge_done = threading.Event()

    def fake_twitch_videos(login, limit, return_has_more=False, **kwargs):
        assert login == channel
        rows = [{
            "id": video_id,
            "title": "ingest loop regression",
            "duration": 200,
            "duration_string": "0:03:20",
            "created_at": "2026-08-01T00:00:00Z",
            "views": 10,
            "thumbnail_url": "https://twitch-thumb/t",
            "broadcast_type": "ARCHIVE",
        }]
        return (rows, False) if return_has_more else rows

    def fake_backfill(channel_arg: str, video_id_arg: str, **kwargs) -> dict:
        calls.append((channel_arg, video_id_arg, kwargs.get("max_messages")))
        backfill_done.set()
        return {"stopped": "end_of_chat", "inserted": 0}

    def fake_optimize(*args, **kwargs) -> None:
        merge_done.set()

    monkeypatch.setattr(
        channels_router, "twitch_list_channel_videos_sync", fake_twitch_videos
    )
    # Unrelated fire-and-forget bookkeeping is a DB leaf here; patching it keeps
    # the arm focused on the ingest/backfill chain and leaves no write in flight.
    monkeypatch.setattr(
        channels_router, "mark_channel_priority", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(archive_twitch, "backfill_chat", fake_backfill)
    monkeypatch.setattr(archive_db, "optimize_fts", fake_optimize)

    channel_cache.clear()
    with archive_router._backfill_lock:
        archive_router._backfill_inflight.clear()
        archive_router._backfill_attempted_at.clear()
        archive_router._backfill_failed_resumes.clear()
    try:
        payload = await channels_router.channel_videos(
            url=channel,
            limit=10,
            days=0,
            platforms="Twitch",
            content="vods",
            twitch_login=channel,
        )
        assert [v["id"] for v in payload["videos"]] == [video_id]
        assert not payload["per_platform_errors"]

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2.0
        while loop.time() < deadline and not (
            backfill_done.is_set() and merge_done.is_set()
        ):
            await asyncio.sleep(0.01)
        assert backfill_done.is_set(), "the submitted backfill coroutine never ran"
        assert merge_done.is_set(), "the submitted backfill coroutine never completed"
        assert calls == [(channel, video_id, archive_router._BACKFILL_MAX_MESSAGES)]
        with archive_router._backfill_lock:
            assert video_id not in archive_router._backfill_inflight
    finally:
        channel_cache.clear()
        with archive_router._backfill_lock:
            archive_router._backfill_inflight.discard(video_id)
            archive_router._backfill_attempted_at.pop(video_id, None)
            archive_router._backfill_failed_resumes.pop(video_id, None)
