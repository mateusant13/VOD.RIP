"""Search freshness + title-pass fold cache.

MEASURED 2026-11-09 on the live archive (20 201 videos, 5 829 625
transcripts): the title pass folded EVERY video title on EVERY search —
15 823 ms over 18 searches (880 ms each). The fold is now cached per (db
path, videos generation).

The cache is only safe if the generation moves on every videos write, so both
properties are pinned here: a bulk channel-list refresh (the writer that
bypasses the execute() funnel) must invalidate it, and a plain repeat search
must not re-fold anything.

RED arm used while fixing (`key` without the generation, i.e. a cache that
never invalidates): test_bulk_channel_upsert_is_searchable_immediately fails
with `assert hits` — the new title is unreachable.

Run from backend/: python -m pytest tests/test_archive_search_title_cache.py
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="vodrip-archive-title-cache-"))
_DB = _TMP / "archive.db"
sqlite3.connect(str(_DB)).close()

os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

from services import archive_db  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _scratch_db():
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    archive_db.get_conn()
    yield
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev


@pytest.fixture(autouse=True)
def _fresh_caches():
    """Result memo + title fold cache are process-global; isolate each test."""
    with archive_db._search_cache_lock:
        archive_db._search_cache.clear()
    with archive_db._titles_fold_lock:
        archive_db._titles_fold_cache.clear()
    yield


def _channel_row(video_id: str, title: str) -> dict:
    return {
        "platform": "youtube",
        "video_id": video_id,
        "channel": "cachechan",
        "title": title,
        "started_at": "2026-11-01T00:00:00+00:00",
        "kind": "vod",
    }


def test_bulk_channel_upsert_is_searchable_immediately():
    """A bulk channel-list refresh must invalidate the folded-title cache.

    The upsert UPDATES an existing row's title here (a new row would be
    covered by the per-row fallback in _titles_search, so it cannot prove
    invalidation): a stale fold map keeps serving the old tokens and the new
    title is unreachable."""
    archive_db.upsert_channel_videos_bulk([_channel_row("edit-1", "Pescaria no lago")])
    assert archive_db.search("zebracornio") == []  # memoises + warms the fold map
    archive_db.upsert_channel_videos_bulk([_channel_row("edit-1", "Zebracornio absoluto")])
    hits = archive_db.search("zebracornio")
    assert hits, "a bulk channel title update must be visible to the next search"
    assert hits[0]["video_id"] == "edit-1"


def test_title_fold_runs_once_per_videos_generation(monkeypatch):
    """RED (pre-fix): the second search re-folded every title (n2 > 0)."""
    archive_db.upsert_channel_videos_bulk(
        [_channel_row(f"fold-{i}", f"Titulo numero {i} alfabeto") for i in range(20)]
    )
    calls: list[str] = []
    real = archive_db._fold_tokens

    def counting(text):
        calls.append(text)
        return real(text)

    monkeypatch.setattr(archive_db, "_fold_tokens", counting)
    n_videos = archive_db.query("SELECT COUNT(*) AS n FROM videos")[0]["n"]
    archive_db.search("alfabeto")
    first = len(calls)
    # one fold per title + one for the query itself
    assert first == n_videos + 1, (
        f"first search must fold each title once, folded {first} for {n_videos} videos"
    )
    calls.clear()
    archive_db.search("numero")
    # the second search may fold only the QUERY — never a stored title
    assert len(calls) <= 1, f"cached fold map must not re-fold titles (folded {len(calls)})"

    # A videos write must invalidate the map (title edits are searchable).
    archive_db.upsert_channel_videos_bulk([_channel_row("fold-x", "Titulo x betassauro")])
    assert archive_db.search("betassauro"), "a new title must be found after the write"
