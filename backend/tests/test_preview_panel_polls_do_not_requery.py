"""An identical panel poll must not re-run the four archive queries.

MEASURED 2026-11-22 15:10:47-15:11:46 while a five-channel preview sweep was
open: `GET /api/preview/panel/twitch/2936467645?limit=2000&offset_sec=0`
arrived **25 times in 59 s**, at a 2.5 s cadence (that is the client's own
`PANEL_POLL_MS`, so the request is by design). Each arrival ran four SQLite
reads in `_preview_panel_sync`: `chat_for`/`chat_slice_for`,
`transcript_offsets`, `audio_events_for`, `transcript_available`/`has_chat`.
The API server was measured at 6 362 IO ops/s at that moment; the bytes are
small, the OPS are what the H: volume sees - which is the stutter the watcher
attributed to it (`dm-08c633c466a880371f22`).

The panel is a PUSH-shaped payload polled on a timer. A short memo keyed on
every query-changing input answers the repeats from memory. The TTL is shorter
than the client cadence's useful life but longer than one poll pair, and a
DIFFERENT key must never be served a stale answer (that arm is below too).
"""
import pytest

from routers import preview as preview_router


@pytest.fixture(autouse=True)
def _clean():
    preview_router._PANEL_MEMO.clear()
    yield
    preview_router._PANEL_MEMO.clear()


def _count(monkeypatch) -> dict:
    """Make every archive read countable and deterministic."""
    import services.archive_db as adb

    calls = {"n": 0}

    def reader(*a, **k):
        calls["n"] += 1
        return []

    monkeypatch.setattr(adb, "chat_for", reader)
    # The RUNNING-backfill poll keeps only its chat half live (the static half:
    # transcript/events/has_transcript is memoized even then), so the chat read
    # is the one that must be counted for the arm below to mean anything.
    def slice_reader(*a, **k):
        calls["n"] += 1
        return [], 0

    monkeypatch.setattr(adb, "chat_slice_for", slice_reader)
    monkeypatch.setattr(adb, "transcript_offsets", reader)
    monkeypatch.setattr(adb, "audio_events_for", reader)
    monkeypatch.setattr(adb, "transcript_available", lambda *a, **k: False)
    monkeypatch.setattr(adb, "has_chat", lambda *a, **k: False)
    monkeypatch.setattr(adb, "count_messages", lambda *a, **k: 0)
    return calls


def test_a_second_identical_poll_does_not_requery(monkeypatch):
    calls = _count(monkeypatch)
    preview_router._preview_panel_sync("twitch", "vid1", 2000, 0.0)
    first = calls["n"]
    assert first > 0, "the first poll must actually read the archive"
    preview_router._preview_panel_sync("twitch", "vid1", 2000, 0.0)
    assert calls["n"] == first, (
        "an identical poll re-ran the archive queries; the client polls this "
        "every 2.5 s while a preview is open"
    )


def test_a_different_key_is_never_served_a_stale_answer(monkeypatch):
    calls = _count(monkeypatch)
    preview_router._preview_panel_sync("twitch", "vid1", 2000, 0.0)
    n = calls["n"]
    preview_router._preview_panel_sync("twitch", "vid1", 2000, 30.0)  # seeked
    assert calls["n"] > n, "a new offset must be a new payload, not a memo hit"
    n2 = calls["n"]
    preview_router._preview_panel_sync("twitch", "vid2", 2000, 30.0)  # other video
    assert calls["n"] > n2, "a new video id must be a new payload"


def test_a_running_backfill_is_never_memoized(monkeypatch):
    """The client polls precisely to watch `backfill_progress` advance."""
    calls = _count(monkeypatch)
    import routers.archive as archive_router

    monkeypatch.setattr(
        archive_router, "preview_backfill_status", lambda p, v: ("running", 0.5)
    )
    preview_router._preview_panel_sync("twitch", "vid1", 2000, 0.0)
    n = calls["n"]
    preview_router._preview_panel_sync("twitch", "vid1", 2000, 0.0)
    assert calls["n"] > n, (
        "a running backfill must re-read: its progress is the thing the poll "
        "exists to display"
    )
