"""A terminal 'done' no-chat marker must beat a stale queued duplicate.

MEASURED 2026-11-23: one video carried `tw-backfill-<vid>` (status done, the
terminal no-chat marker) AND `chat-twitch-<vid>` (queued for two days).
`preview_backfill_status` looked only at `latest_job`, picked the queued row, and
answered ('running', 0.0) forever — the panel polled a video the API had already
proved has no chat.

RED ARM: remove the `done marker wins` branch and the assertion sees 'running'.
"""
from __future__ import annotations

import os
import pathlib
import tempfile
from datetime import datetime, timedelta, timezone

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bf-status-terminal-"))
os.environ.setdefault("VODRIP_ARCHIVE_DB", str(_TMP / "archive.db"))

import pytest  # noqa: E402

from services import archive_db  # noqa: E402
from routers import archive as ar  # noqa: E402


@pytest.fixture()
def scratch(monkeypatch, tmp_path):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db._conn = None
    archive_db._schema_ready = False
    archive_db.query("SELECT 1")
    yield
    archive_db._conn = None
    archive_db._schema_ready = False


def test_a_done_no_chat_marker_beats_a_stale_queued_duplicate(scratch):
    vid = "777"
    archive_db.enqueue_job("tw-backfill-777", "chat", "twitch", vid)
    archive_db.enqueue_job("chat-twitch-777", "chat", "twitch", vid)
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    new = datetime.now(timezone.utc).isoformat()
    archive_db.execute(
        "UPDATE archive_jobs SET status='done', updated_at=? WHERE id='tw-backfill-777'",
        (old,),
    )
    archive_db.execute(
        "UPDATE archive_jobs SET status='queued', updated_at=? WHERE id='chat-twitch-777'",
        (new,),
    )

    status, progress = ar.preview_backfill_status("twitch", vid)
    assert (status, progress) == ("idle", 0.0), (
        "a terminal done marker was masked by a stale queued duplicate"
    )
