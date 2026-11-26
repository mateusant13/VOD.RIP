"""`archive_kick.ingest_channel` must honour the caller's dedupe view.

MEASURED 2026-11-26: `backend/logs/api-seat.log` holds 457 lines
`scheduler kick ingest <slug> failed: ingest_channel() got an unexpected
keyword argument 'groups'` (newest 07:10:53), because
`archive_scheduler._ingest_kick` passes the ONE per-pass dedupe view into
this function, exactly as `archive_twitch.ingest_channel_vods` accepts it.
Every Kick channel the scheduler tried died on the TypeError.

The contract is shared, not re-invented: the parameter is
`archive_db.dedupe_view()` output, and the skip decision stays
`archive_kick.dedupe_decision` (canonical_key-based, youtube > twitch >
kick) — the same rule the Twitch lane applies via `_find_higher_priority`.
Both arms below run against the SAME seeded view in a scratch DB.

Run from backend/: node scripts/heavy-lock.mjs --timeout 900 -- py -3 -m pytest tests/test_kick_ingest_groups.py
"""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from services import archive_db, archive_kick, archive_twitch
from services.kick_models import KickVideo

_TITLE = "Watchparty do Mundial!"
_START = "2026-08-01T22:30:00Z"
_KEY = "watchparty-do-mundial|2026-08-01"


@pytest.fixture()
def scratch_archive(tmp_path: Path, monkeypatch):
    """Point the module at this test's own DB (never the live archive)."""
    db = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db))
    monkeypatch.setattr(archive_db, "_schema_ready", False)
    archive_db.close_connections()
    assert archive_db._db_path() == db, "scratch DB env did not take effect"
    archive_db.get_conn()  # apply the product's own DDL
    yield db
    archive_db.close_connections()
    monkeypatch.setattr(archive_db, "_schema_ready", False)


def _seed_youtube_owner() -> None:
    archive_db.upsert_video({
        "platform": "youtube",
        "video_id": "yt-1",
        "channel": "chan",
        "title": _TITLE,
        "started_at": _START,
        "archive_path": "/tmp/yt-1.mp4",
        "canonical_key": _KEY,
        "status": "ready",
    })


def test_groups_is_an_accepted_keyword() -> None:
    """RED arm: before the fix the scheduler's call raised TypeError."""
    params = inspect.signature(archive_kick.ingest_channel).parameters
    assert "groups" in params, f"archive_kick.ingest_channel{list(params)}"
    assert params["groups"].default is None


def test_kick_skips_a_row_youtube_already_holds(
    scratch_archive: Path, monkeypatch
) -> None:
    """Both lanes consume the same view and skip the same canonical key."""
    _seed_youtube_owner()
    groups = archive_db.dedupe_view()  # the scheduler's per-pass view
    assert any(g["canonical_key"] == _KEY for g in groups), groups

    kick_vids = [KickVideo(id="kick-1", title=_TITLE, duration=3600,
                           created_at=_START,
                           url="https://kick.com/chan/videos/kick-1")]
    monkeypatch.setattr(archive_kick.kick_api_service,
                        "list_channel_videos_api", lambda *a, **k: kick_vids)

    rows = archive_kick.ingest_channel(
        "chan", limit=1, download=False, groups=groups
    )
    assert len(rows) == 1, rows
    assert rows[0]["action"] == "skipped_dup", rows[0]
    assert rows[0]["blocker"] == "youtube", rows[0]
    assert rows[0]["status"] == "known", rows[0]

    stored = archive_db.query(
        "SELECT status, archive_path FROM videos WHERE platform='kick' AND video_id='kick-1'"
    )
    assert stored and stored[0]["status"] == "known", stored
    assert stored[0]["archive_path"] is None, "a duplicate must not be downloaded"

    # The Twitch lane, driven on the SAME view, agrees: skipped.
    tw_vods = [{"id": "tw-1", "title": _TITLE, "created_at": _START,
                "duration": 3600}]
    monkeypatch.setattr(archive_twitch, "list_recent_vods", lambda *a, **k: tw_vods)
    tw_rows = archive_twitch.ingest_channel_vods("chan", limit=1, groups=groups)
    assert len(tw_rows) == 1, tw_rows
    assert tw_rows[0]["skipped"] is True, tw_rows[0]
    assert tw_rows[0]["canonical_key"] == _KEY, tw_rows[0]


def test_scheduler_call_site_no_longer_raises(
    scratch_archive: Path, monkeypatch, caplog
) -> None:
    """The production caller (`_ingest_kick`) is driven end to end: before the
    fix its `groups=` keyword raised TypeError inside its own try/except, which
    is the 457-line log the ticket cites."""
    from services import archive_scheduler, kick_gate

    _seed_youtube_owner()
    kick_vids = [KickVideo(id="kick-3", title=_TITLE, duration=3600,
                           created_at=_START,
                           url="https://kick.com/chan/videos/kick-3")]
    monkeypatch.setattr(archive_kick.kick_api_service,
                        "list_channel_videos_api", lambda *a, **k: kick_vids)
    monkeypatch.setattr(archive_scheduler, "_platform_enabled", lambda *a, **k: True)
    monkeypatch.setattr(kick_gate, "kick_gate_active", lambda *a, **k: False)

    with caplog.at_level("INFO"):
        archive_scheduler._ingest_kick({"kickSlug": "chan"},
                                       archive_db.dedupe_view())

    assert "unexpected keyword argument" not in caplog.text, caplog.text
    assert "scheduler kick ingest chan: 1 VOD(s) upserted" in caplog.text, caplog.text


def test_kick_downloads_the_exclusive_row(scratch_archive: Path, monkeypatch) -> None:
    """No other platform holds the key: metadata is kept, no skip."""
    kick_vids = [KickVideo(id="kick-2", title="Kick Only Stream", duration=600,
                           created_at=_START,
                           url="https://kick.com/chan/videos/kick-2")]
    monkeypatch.setattr(archive_kick.kick_api_service,
                        "list_channel_videos_api", lambda *a, **k: kick_vids)

    rows = archive_kick.ingest_channel(
        "chan", limit=1, download=False, groups=archive_db.dedupe_view()
    )
    assert len(rows) == 1, rows
    assert rows[0]["action"] == "metadata_only", rows[0]
    assert rows[0]["canonical_key"] == "kick-only-stream|2026-08-01", rows[0]
