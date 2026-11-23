"""The heatmap is a measurement, so its arithmetic must be pinned.

The failure this guards: an 11 h broadcast whose chat lives under a live-capture
sibling id (measured 2026-11-22, cellbit: 112 825 rows under
`twitch-live-cellbit-…`, zero under the VOD id). A heatmap keyed on the caller's
id alone renders an empty map for a video whose chat is right there — the exact
bug `chat_row_id` exists to prevent in the panel.
"""
import sqlite3

import pytest

from services import archive_db as db


@pytest.fixture()
def scratch(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    db.close_connections()
    db.query("SELECT 1")
    yield
    db.close_connections()


def _msg(vid, offset, user="u", platform="twitch"):
    db.execute(
        "INSERT INTO messages (platform, video_id, offset_sec, username, text) "
        "VALUES (?,?,?,?,?)",
        (platform, vid, offset, user, "x"),
    )


def _video(vid, key, kind="vod", dur=600):
    db.execute(
        "INSERT OR REPLACE INTO videos (platform, video_id, channel, title, "
        "duration_sec, canonical_key, kind, created_at, updated_at) "
        "VALUES ('twitch',?,'c','t',?,?,?,'2026-11-21T00:00:00Z','2026-11-21T00:00:00Z')",
        (vid, dur, key, kind),
    )


def test_buckets_counts_and_reports_the_caller_id(scratch):
    for i in range(30):
        _msg("v1", 0.1 + i * 0.3)      # 30 msgs inside the first 9 s
    _msg("v1", 300.0)                  # one lonely message later
    h = db.chat_heatmap("twitch", "v1", 10.0, 600.0)

    assert h["video_id"] == "v1"
    assert h["total_rows"] == 31
    assert h["buckets"][0]["n"] == 30, "first 10 s bucket must hold the cluster"
    assert sum(b["n"] for b in h["buckets"][:2]) == 30, "the cluster is in the first seconds"
    assert h["buckets"][30]["n"] == 1, "offset 300 s must land in bucket 30"
    assert len(h["buckets"]) == 61, "600 s / 10 s buckets, inclusive tail"


def test_a_burst_is_a_moment_and_a_flat_chat_is_not(scratch):
    _video("v1", "key-a")
    # flat: 1 msg / 10 s for 10 min -> no moment at any sane threshold
    for t in range(0, 600, 10):
        _msg("v1", float(t))
    h = db.chat_heatmap("twitch", "v1", 10.0, 600.0)
    assert h["moments"] == [], "a constant chat must not claim a viral moment"

    # now a real burst: 60 msgs in 20 s, 20x the baseline
    for i in range(60):
        _msg("v1", 300.0 + i * 0.3)
    h2 = db.chat_heatmap("twitch", "v1", 10.0, 600.0)
    assert h2["moments"], "a 20x burst must surface as a moment"
    top = max(h2["moments"], key=lambda m: m["peak_per_min"])
    assert 290 <= top["peak_sec"] <= 330, f"moment landed at {top['peak_sec']}s, not on the burst"


def test_chat_under_a_live_sibling_still_draws_the_heatmap(scratch):
    _video("VODID", "same-key", kind="vod")
    _video("live-1", "same-key", kind="live")
    for i in range(120):
        _msg("live-1", i * 0.5)       # chat captured on the LIVE row

    h = db.chat_heatmap("twitch", "VODID", 10.0, 600.0)
    assert h["video_id"] == "VODID", "the caller's id is what the caller sees"
    assert h["total_rows"] == 120, (
        "the heatmap must follow the broadcast's chat to its live-capture "
        "sibling, or a video with 112k messages renders empty"
    )


def test_a_simulcast_sums_its_sibling_platforms_and_can_be_filtered(scratch):
    """Owner order 2026-11-23: one broadcast, one heatmap, every platform.

    A Twitch+Kick+YouTube simulcast shares `canonical_key`; the curve on ANY of
    the three must be the sum, and the platform filter must narrow it back.
    """
    for plat, vid in (("twitch", "t1"), ("kick", "k1"), ("youtube", "y1")):
        db.execute(
            "INSERT OR REPLACE INTO videos (platform, video_id, channel, title, "
            "duration_sec, canonical_key, kind, created_at, updated_at) "
            "VALUES (?,?,'c','t',600,'simulcast','vod','2026-11-21T00:00:00Z','2026-11-21T00:00:00Z')",
            (plat, vid),
        )
    for i in range(10):
        _msg("t1", i * 2.0, platform="twitch")
    for i in range(20):
        _msg("k1", i * 2.0, platform="kick")
    for i in range(5):
        _msg("y1", i * 2.0, platform="youtube")

    full = db.chat_heatmap("twitch", "t1", 10.0, 600.0)
    assert full["total_rows"] == 35, "the same broadcast on any platform sums all its chat"
    assert full["by_platform"] == {"twitch": 10, "kick": 20, "youtube": 5}
    assert {s["platform"] for s in full["sources"]} == {"twitch", "kick", "youtube"}

    kick_only = db.chat_heatmap("twitch", "t1", 10.0, 600.0, platforms=["kick"])
    assert kick_only["total_rows"] == 20
    assert [s["platform"] for s in kick_only["sources"]] == ["kick"]

    # The hover text follows the same source set: what the bar means.
    near = db.chat_near("twitch", "t1", 10.0, 6.0, 50)
    assert near, "a hover with no words is a number, not an answer"
    assert {m["platform"] for m in near} == {"twitch", "kick", "youtube"}
    only_kick = db.chat_near("twitch", "t1", 10.0, 6.0, 50, platforms=["kick"])
    assert {m["platform"] for m in only_kick} == {"kick"}


def test_an_empty_heatmap_reports_the_backfill_state(scratch, monkeypatch):
    """`total_rows == 0` must NOT be presented as "no chat exists".

    MEASURED 2026-11-23: the owner saw "No chat recorded for this broadcast
    yet" for twitch/2935500902 while /api/preview/panel answered
    `backfill: "running"` in the same second — the chat was queued, not
    absent. The route now carries the panel's own status word so the two
    surfaces can never disagree.

    RED ARM: drop the `backfill` key from the payload and the assertion on it
    fails; the UI then falls back to the "not recorded" sentence."""
    from routers import preview as pv

    _video("v-empty", "key-empty")
    monkeypatch.setattr(
        "routers.archive.preview_backfill_status",
        lambda platform, video_id: ("running", 0.0),
        raising=False,
    )

    async def _run():
        return await pv.preview_heatmap("twitch", "v-empty", 10.0, None)

    import asyncio
    payload = asyncio.run(_run())
    assert payload["total_rows"] == 0
    assert payload.get("backfill") == "running", (
        "an empty heatmap must carry the backfill state; without it the UI "
        "claims the broadcast has no chat while a fetch is in flight"
    )
