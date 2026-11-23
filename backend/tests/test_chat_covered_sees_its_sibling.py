"""A broadcast's chat may be stored under its LIVE-CAPTURE sibling.

The watchdog records a stream under our own synthetic id
(`twitch-live-cellbit-1795289737000`); Twitch later publishes the finished
broadcast as a real VOD id (`2936467645`), and both rows carry ONE
`canonical_key` (that is what `resolve_moment_targets` uses to remap a moment
onto a playable row).

MEASURED 2026-11-22 on cellbit: the VOD id had 0 message rows while its
sibling held 112 825 rows covering 55 s -> 40 431 s of a 40 260 s broadcast.
`chat_covered` only looked at the id it was handed, so it answered False, so
`preview_backfill_status` answered `running` FOREVER — and the preview panel
polls every 2.5 s WHILE that status is `running`, re-running
`chat_slice_for` + `transcript_offsets` + `audio_events_for` + two EXISTS
probes on every poll. Measured on the live server: 25 identical panel GETs in
59 s for one video at 6 362 IO ops/s, billed as a stutter by the watcher
(`dm-08c633c466a880371f22`).

A sibling answer must ALSO be able to say False: a partially captured
neighbour is not coverage.
"""
import pytest

from services import archive_db


@pytest.fixture()
def scratch_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db.close_connections()
    archive_db.query("SELECT 1")
    yield
    archive_db.close_connections()


def _video(video_id, key, duration, kind="vod"):
    archive_db.execute(
        """INSERT OR REPLACE INTO videos
           (platform, video_id, channel, title, duration_sec, canonical_key, kind,
            created_at, updated_at)
           VALUES ('twitch', ?, 'cellbit', 't', ?, ?, ?, '2026-11-22T00:00:00Z',
                   '2026-11-22T00:00:00Z')""",
        (video_id, duration, key, kind),
    )


def _msgs(video_id, upto, n=50):
    for i in range(n):
        archive_db.execute(
            """INSERT INTO messages (platform, video_id, offset_sec, text, username)
               VALUES ('twitch', ?, ?, 'x', 'u')""",
            (video_id, upto * i / max(1, n - 1)),
        )


def test_a_vod_covered_by_its_live_sibling_reports_covered(scratch_archive):
    key = "same-broadcast|2026-11-21"
    _video("2936467645", key, 40260.0, kind="vod")
    _video("twitch-live-cellbit-1795289737000", key, 40432.0, kind="live")
    _msgs("twitch-live-cellbit-1795289737000", 40431.0)

    assert archive_db.chat_covered("twitch", "twitch-live-cellbit-1795289737000")
    assert archive_db.chat_covered("twitch", "2936467645"), (
        "the VOD id's broadcast is fully captured under its live sibling; "
        "reporting False makes the panel poll for the rest of the app's life"
    )


def test_a_partial_sibling_is_not_coverage(scratch_archive):
    key = "partial|2026-11-21"
    _video("111", key, 40260.0)
    _video("twitch-live-cellbit-1", key, 40432.0, kind="live")
    _msgs("twitch-live-cellbit-1", 900.0)  # 15 min of a 11 h stream

    assert not archive_db.chat_covered("twitch", "111"), (
        "a 15-minute capture of an 11-hour stream must still ask for the tail"
    )


def test_a_lone_video_with_no_sibling_keeps_its_own_answer(scratch_archive):
    _video("222", "alone|2026-11-21", 3600.0)
    _msgs("222", 3599.0)
    assert archive_db.chat_covered("twitch", "222")
    _video("333", "alone2|2026-11-21", 3600.0)
    assert not archive_db.chat_covered("twitch", "333")


def test_the_panel_reads_the_sibling_rows_under_the_caller_id(scratch_archive):
    """A VOD id with no rows of its own must still render its broadcast's chat.

    Measured 2026-11-22: `GET /api/preview/panel/twitch/2936467645` answered
    `has_chat: False, total_rows: 0` while its live sibling held 112 825 rows.
    """
    key = "same-broadcast-2|2026-11-21"
    _video("444", key, 40260.0)
    _video("twitch-live-cellbit-2", key, 40432.0, kind="live")
    _msgs("twitch-live-cellbit-2", 40000.0, n=200)

    assert archive_db.has_chat("twitch", "444"), "the broadcast has chat"
    rows = archive_db.chat_for("twitch", "444", limit=50)
    assert len(rows) > 0, "chat_for must follow the sibling"
    assert {r["video_id"] for r in rows} == {"444"}, (
        "rows are reported under the id the CALLER asked for"
    )
    sliced, total = archive_db.chat_slice_for("twitch", "444", 1000.0)
    assert total > 0 and len(sliced) > 0
    assert {r["video_id"] for r in sliced} == {"444"}
    assert archive_db.count_messages("twitch", "444") > 0


def test_a_row_with_its_own_chat_never_redirects(scratch_archive):
    key = "own|2026-11-21"
    _video("555", key, 3600.0)
    _video("twitch-live-x-55", key, 3600.0, kind="live")
    _msgs("555", 3000.0, n=10)
    _msgs("twitch-live-x-55", 3000.0, n=10)
    assert archive_db.chat_row_id("twitch", "555") == "555"
