"""`_ingest_kick` obeys the channel-snapshot freshness gate.

MEASURED 2026-11-28: `_ingest_kick` had NO freshness gate. `_ingest_twitch`
skips a channel whose `channel_snapshots` row is younger than
`TWITCH_CHANNEL_FRESH_SEC` (600 s), but the Kick leg walked the Kick API for
every saved Kick channel on EVERY 180 s pass — 24 Kick slugs in this archive,
three API round-trips per slug per pass, for VOD metadata that changes slowly.

`channel_snapshots` already carried `kick` rows (routers/channels.py writes
them for `KICK_CHANNEL_FRESH_SEC`), so the table and the window existed; only
the scheduler read was missing. This file pins the read.

THE DISCOVERY INVARIANT, which is the point of the gate: a kick channel that
is NOT fresh must be walked, and a channel that just returned VODs must be
skipped until its window expires. The stamp is written ONLY after a
successful NON-EMPTY fetch — an empty or dead channel must be retried on the
next pass instead of being parked for 10 minutes by an empty stamp (that is
the bug `_ingest_twitch` documents, and the same shape would silence a brand
new Kick channel here).

RED PROOF: delete the `channel_snapshot_age_sec("kick", slug)` guard from
`_ingest_kick` and `test_fresh_channel_is_skipped` fails (the API is walked
again); delete the `if rows:` around `touch_channel_snapshot` and
`test_empty_fetch_is_not_stamped` fails.
"""

from __future__ import annotations

import os
import pathlib
import tempfile

import pytest

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="sched-kick-gate-"))
os.environ.setdefault("VODRIP_ARCHIVE_DB", str(_TMP / "archive.db"))

from services import archive_db  # noqa: E402
from services import archive_scheduler  # noqa: E402


@pytest.fixture()
def scratch(monkeypatch, tmp_path):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db._conn = None
    archive_db._schema_ready = False
    archive_db.query("SELECT 1")
    yield
    archive_db.invalidate_snapshot()
    archive_db._conn = None
    archive_db._schema_ready = False
    archive_db.close_connections()


class _Calls:
    """Counts Kick API walks and lets each arm pick the returned rows."""

    def __init__(self, rows):
        self.rows = rows
        self.count = 0

    def __call__(self, slug, **kwargs):
        self.count += 1
        return list(self.rows)

    def channels(self):
        return [{"kickSlug": "thechannel", "channel_kick_enabled": True}]


def _install(monkeypatch, calls):
    import services.archive_kick as ak

    monkeypatch.setattr(ak, "ingest_channel", calls)
    monkeypatch.setattr(
        archive_scheduler, "_platform_enabled", lambda ch, platform: True
    )


def test_fresh_channel_is_skipped(scratch, monkeypatch):
    """A channel stamped within the window is not walked again."""
    calls = _Calls(rows=[{"video_id": "v1"}])
    _install(monkeypatch, calls)
    archive_db.touch_channel_snapshot("kick", "thechannel")
    archive_scheduler._ingest_kick(calls.channels()[0])
    assert calls.count == 0, "a fresh Kick channel was walked anyway"


def test_stale_channel_is_walked(scratch, monkeypatch):
    """A stamp older than the window must still be walked — discovery stays."""
    calls = _Calls(rows=[{"video_id": "v1"}])
    _install(monkeypatch, calls)
    archive_db.touch_channel_snapshot("kick", "thechannel")
    archive_db.execute(
        "UPDATE channel_snapshots SET fetched_at = ? WHERE platform='kick'",
        ("2020-01-01T00:00:00+00:00",),
    )
    archive_db.invalidate_snapshot()
    archive_scheduler._ingest_kick(calls.channels()[0])
    assert calls.count == 1, "a stale Kick channel was skipped — no discovery"


def test_never_fetched_channel_is_walked(scratch, monkeypatch):
    """No snapshot row means never fetched: it must be walked."""
    calls = _Calls(rows=[])
    _install(monkeypatch, calls)
    archive_scheduler._ingest_kick(calls.channels()[0])
    assert calls.count == 1


def test_successful_fetch_stamps_the_channel(scratch, monkeypatch):
    """A non-empty fetch stamps the row, so the NEXT pass skips it."""
    calls = _Calls(rows=[{"video_id": "v1"}])
    _install(monkeypatch, calls)
    archive_scheduler._ingest_kick(calls.channels()[0])
    assert calls.count == 1
    assert archive_db.channel_snapshot_age_sec("kick", "thechannel") is not None
    archive_scheduler._ingest_kick(calls.channels()[0])
    assert calls.count == 1, "the stamp did not gate the following pass"


def test_empty_fetch_is_not_stamped(scratch, monkeypatch):
    """An empty walk is retried next pass, never parked by a stamp.

    RED: drop the `if rows:` guard and this fails — a brand new Kick channel
    with no VODs yet would be silenced for the whole window."""
    calls = _Calls(rows=[])
    _install(monkeypatch, calls)
    archive_scheduler._ingest_kick(calls.channels()[0])
    assert calls.count == 1
    assert archive_db.channel_snapshot_age_sec("kick", "thechannel") is None, (
        "an empty fetch stamped the channel"
    )
    archive_db.invalidate_snapshot()
    archive_scheduler._ingest_kick(calls.channels()[0])
    assert calls.count == 2, "the empty fetch parked the channel"


def test_failed_fetch_is_not_stamped(scratch, monkeypatch):
    """An exception leaves no stamp: the next pass retries."""
    def boom(slug, **kwargs):
        raise RuntimeError("kick api 429")

    import services.archive_kick as ak

    monkeypatch.setattr(ak, "ingest_channel", boom)
    monkeypatch.setattr(
        archive_scheduler, "_platform_enabled", lambda ch, platform: True
    )
    archive_scheduler._ingest_kick({"kickSlug": "thechannel"})
    archive_db.invalidate_snapshot()
    assert archive_db.channel_snapshot_age_sec("kick", "thechannel") is None
