"""The dedupe view is loaded ONCE per channel batch, not once per stream.

MEASURED 2026-11-16 (watcher dm-4c5e7492e481a6fac8f8): one `dedupe_view()` call was
4 898 ms at 23 097 videos, and `_ingest_one` asked for a fresh one for every
stream, so a 20-stream channel spent ~98 s scanning the same rows on the
scheduler thread at 48 MB/s. The Twitch leg had always loaded it once per channel.
"""
from types import SimpleNamespace
from unittest.mock import patch

from services import archive_kick


def _video(i: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"vid{i:03d}",
        title=f"Stream {i}",
        created_at="2026-11-01T00:00:00Z",
        duration=3600,
        url=f"https://kick.com/chan/videos/vid{i:03d}",
    )


def test_one_dedupe_view_per_channel_batch():
    calls = {"n": 0}
    real_view = archive_kick.archive_db.dedupe_view

    def counting_view():
        calls["n"] += 1
        return real_view()

    vids = [_video(i) for i in range(20)]
    with patch.object(archive_kick.kick_api_service, "list_channel_videos_api", lambda *a, **k: vids), \
         patch.object(archive_kick, "_ensure_job", lambda *a, **k: None), \
         patch.object(archive_kick.archive_db, "dedupe_view", counting_view):
        archive_kick.ingest_channel("chan", limit=20, download=False)

    assert calls["n"] == 1, f"dedupe_view called {calls['n']} times for 20 streams"


def test_the_decision_still_consults_the_view():
    """A row whose canonical key is owned by YouTube is still skipped."""
    view = [{"canonical_key": "stream-0|2026-11-01",
             "videos": [{"platform": "youtube", "video_id": "yt"}]}]
    action, blocker = archive_kick.dedupe_decision("stream-0|2026-11-01", view)
    assert (action, blocker) == ("skip", "youtube")


def test_dedupe_view_is_covered_by_its_index():
    """The query must not fall back to scanning the `videos` table."""
    plan = archive_kick.archive_db.query(
        """EXPLAIN QUERY PLAN
           SELECT v.platform, v.video_id, v.channel, v.title,
                  COALESCE(a.canonical_key, v.canonical_key) AS key
           FROM videos v
           LEFT JOIN video_aliases a USING (platform, video_id)
           WHERE COALESCE(a.canonical_key, v.canonical_key) IS NOT NULL
           ORDER BY key, v.platform"""
    )
    detail = " | ".join(str(r["detail"]) for r in plan)
    assert "COVERING INDEX idx_videos_dedupe" in detail, detail
