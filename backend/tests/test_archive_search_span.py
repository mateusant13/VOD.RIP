"""Cross-segment span pass: identity of the pair, and its cost gate.

MEASURED 2026-11-09 on a scratch DB: segments from TWO different videos that
happen to share a video_id (Twitch and Kick numeric ids are independent
namespaces, so '123' exists on both) were joined into one "adjacent pair"
because _phrase_span_rows grouped by video_id ALONE. The result was a
fabricated transcript hit carrying video A's platform and video B's text.

RED arm used while fixing (group key `r["video_id"]`): the first test returns
'aquela coisa vale da estranheza total hoje' marked as a twitch hit.

Run from backend/: python -m pytest tests/test_archive_search_span.py
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import time
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="vodrip-archive-span-"))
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


def _video(platform: str, video_id: str) -> None:
    archive_db.upsert_video({
        "platform": platform, "video_id": video_id, "channel": f"chan-{platform}",
        "title": "t", "kind": "vod", "canonical_key": f"{platform}-{video_id}",
    })


def _seg(platform: str, video_id: str, seg_idx: int, start: float, text: str) -> None:
    archive_db.insert_transcript(
        platform, video_id,
        [{"seg_idx": seg_idx, "start_sec": start, "end_sec": start + 2.0,
          "text": text, "words": []}],
        lang="pt",
    )


def test_span_pass_never_bridges_two_platforms():
    """Same video_id on twitch and kick must not form an adjacent pair."""
    _video("twitch", "123")
    _video("kick", "123")
    _seg("twitch", "123", 0, 0.0, "aquela coisa vale da")
    _seg("kick", "123", 1, 2.0, "estranheza total hoje")
    # The span pass is gated on a loaded vocab; build it synchronously so the
    # first search is not the degraded no-vocab path.
    archive_db._load_vocab_uncached("transcripts", time.monotonic())
    hits = archive_db.search("vale da estranheza", limit=20, source="transcript")
    bridged = [h for h in hits if "estranheza" in (h["text"] or "") and "vale da" in (h["text"] or "")]
    assert bridged == [], f"span pass bridged two platforms: {bridged}"


def test_span_pass_still_bridges_two_adjacent_segments():
    """The real recall the pass exists for: one video, seg N -> seg N+1."""
    _video("twitch", "spanvid")
    _seg("twitch", "spanvid", 0, 10.0, "no fim da")
    _seg("twitch", "spanvid", 1, 12.0, "noite tudo mudou")
    archive_db._load_vocab_uncached("transcripts", time.monotonic())
    hits = archive_db.search("fim da noite tudo", limit=20, source="transcript")
    assert any((h["video_id"] == "spanvid") for h in hits), (
        "split phrase across adjacent segments must still be found: "
        f"{[(h['video_id'], h['text']) for h in hits]}"
    )


def test_span_scan_skipped_when_the_page_is_already_full(monkeypatch):
    """The scan is a full-index pass for a niche recall case; a filled page
    means the user's phrase was found inside single segments already.

    MEASURED on the live archive: 6 of 6 queries with a full page changed
    none of their top-20 videos when the scan was skipped, and the scan cost
    2.4-26.3 s each.
    """
    for i in range(40):
        _video("twitch", f"fill-{i}")
        # NO contiguous "palavra comum do arquivo" phrase: the within-row OR
        # passes fill the page while the exact-phrase pass finds nothing.
        _seg("twitch", f"fill-{i}", 0, 0.0, "palavra comum arquivo cheio")
    archive_db._load_vocab_uncached("transcripts", time.monotonic())
    calls: list[int] = []
    real = archive_db._phrase_span_rows

    def counting(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(archive_db, "_phrase_span_rows", counting)
    archive_db.search("cheio palavra comum arquivo", limit=20, source="transcript")
    assert calls == [], f"span scan ran on a full page ({len(calls)} call(s))"
