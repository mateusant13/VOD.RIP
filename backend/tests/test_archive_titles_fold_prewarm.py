"""Boot prewarm populates the folded-title map WITHOUT issuing a search.

RED arm (no helper): ``archive_db.warm_titles_fold_map`` is absent, so the
call raises and the fold cache stays empty — the first real search would pay
the full 41k-row fold inside the request.
GREEN arm (this tree): the helper calls ``_titles_fold_map`` and the
generation-stamped map is already in the cache when it returns.

Run from backend/: python -m pytest tests/test_archive_titles_fold_prewarm.py
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="vodrip-fold-prewarm-"))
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
    with archive_db._search_cache_lock:
        archive_db._search_cache.clear()
    with archive_db._titles_fold_lock:
        archive_db._titles_fold_cache.clear()
    yield


def test_prewarm_populates_fold_map_without_search():
    rows = [
        {
            "platform": "youtube",
            "video_id": f"prewarm-{i}",
            "channel": "prewarmchan",
            "title": f"Titulo numero {i} alfabeto",
            "started_at": "2026-11-25T00:00:00+00:00",
            "kind": "vod",
        }
        for i in range(2)
    ]
    assert archive_db.upsert_channel_videos_bulk(rows) == 2

    # Cold: nothing cached, and no search result memo.
    assert archive_db._TITLES_FOLD_KEY not in archive_db._titles_fold_cache

    n = archive_db.warm_titles_fold_map()

    assert n == 2, f"helper must report the rows it folded, got {n}"
    with archive_db._titles_fold_lock:
        hit = archive_db._titles_fold_cache.get(archive_db._TITLES_FOLD_KEY)
    assert hit is not None, "warm_titles_fold_map must populate the fold cache"
    gen, folded, by_len = hit
    assert gen == (str(archive_db._db_path()), archive_db._search_gen_now(("videos",))[0])
    assert set(folded) == {("youtube", "prewarm-0"), ("youtube", "prewarm-1")}
    assert {t for bucket in by_len.values() for t in bucket} >= {"titulo", "numero", "alfabeto"}

    # No search was issued: the result memo is untouched and query() only
    # read `videos` (no generation bump from the helper itself).
    with archive_db._search_cache_lock:
        assert archive_db._search_cache == {}
