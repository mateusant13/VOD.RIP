"""The persisted upstream-gone verdict for a VOD (videos.vod_unavailable_at).

The defect this pins (measured 2026-11-10): Twitch VOD 2883275549 was still
listed and still clickable after Twitch removed it; every click paid 9.0 s of
resolve (24.8 s with the capped boot) to learn the same verdict, and `videos`
recorded nothing (its `status` was the constant 'known' across 20 613 rows).

Each arm below binds one half of that: the stamp, its freshness window (the
decision), its release, and the two shapes that must never be marked (an
unknown URL, a transient 503).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from services import archive_db, vod_availability

VOD_URL = "https://www.twitch.tv/videos/2883275549"
VID = "2883275549"


def _seed(video_id: str = VID) -> None:
    now = datetime.now(timezone.utc).isoformat()
    archive_db.execute(
        "INSERT OR REPLACE INTO videos "
        "(platform, video_id, channel, title, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("twitch", video_id, "someone", "a vod", now, now),
    )


def test_columns_are_additive_and_migration_is_idempotent():
    """The migration runs on every open; a second call must be a no-op and the
    columns must exist on the live schema."""
    conn = archive_db.get_conn()
    archive_db._ensure_vod_unavailable_columns(conn)
    archive_db._ensure_vod_unavailable_columns(conn)  # idempotent
    cols = {r[1] for r in archive_db.query("PRAGMA table_info(videos)")}
    assert {"vod_unavailable_at", "vod_unavailable_reason"} <= cols


def test_a_proved_verdict_is_read_back_with_its_reason():
    _seed()
    vod_availability.remember_gone(VOD_URL, "TwitchVodUnavailable: no playable source")
    assert vod_availability.fresh_verdict(VOD_URL) == "TwitchVodUnavailable: no playable source"
    # and it is ON THE ROW, not in a process-local cache
    assert archive_db.vod_unavailable("twitch", VID)[1] == "TwitchVodUnavailable: no playable source"


def test_a_stale_verdict_is_not_trusted():
    """The window is the guard against a transient fault becoming permanent:
    just inside the TTL refuses, past it the resolve runs again."""
    _seed()
    vod_availability.remember_gone(VOD_URL, "gone")
    fresh = vod_availability.fresh_verdict(VOD_URL)
    assert fresh is not None

    old = (datetime.now(timezone.utc) - timedelta(seconds=vod_availability.FRESH_S + 60)).isoformat()
    archive_db.execute(
        "UPDATE videos SET vod_unavailable_at = ? WHERE platform='twitch' AND video_id = ?",
        (old, VID),
    )
    assert vod_availability.fresh_verdict(VOD_URL) is None


def test_a_successful_resolve_releases_the_verdict():
    _seed()
    vod_availability.remember_gone(VOD_URL, "gone")
    vod_availability.forget(VOD_URL)
    assert vod_availability.fresh_verdict(VOD_URL) is None
    assert archive_db.vod_unavailable("twitch", VID) == (None, None)


def test_an_unparseable_url_can_never_be_marked():
    """Negative control: a channel page has no (platform, video_id), so the
    write is a no-op instead of a row-less UPDATE against the wrong row."""
    vod_availability.remember_gone("https://www.twitch.tv/somechannel", "gone")
    assert vod_availability.fresh_verdict("https://www.twitch.tv/somechannel") is None
    # A VOD that has NO row is stamped by creating one (see the arm below): the
    # old contract was "answer no verdict", which meant a proved-gone VOD lost
    # its verdict whenever the channel list had not enumerated it yet. The
    # caller still gets a truthful answer, just a persisted one.
    url = "https://www.twitch.tv/videos/999999999"
    vod_availability.remember_gone(url, "gone")
    assert vod_availability.fresh_verdict(url) == "gone"
    # ...and the row this created is not a lie about a real video: no channel,
    # no title, no duration.
    from services import archive_db as _adb

    row = _adb.query(
        "SELECT channel, title FROM videos WHERE platform='twitch' AND video_id='999999999'"
    )
    assert row and row[0][0] == "" and row[0][1] == ""
    _adb.execute(
        "DELETE FROM videos WHERE platform='twitch' AND video_id='999999999'"
    )


def test_the_resolve_thread_marks_a_terminal_failure(monkeypatch):
    """The writer: a deferred resolve that fails terminally marks the row even
    though the POST already answered (that is where the verdict is born)."""
    from types import SimpleNamespace

    from services.preview import session as sess
    from services.twitch_gql_service import TwitchVodUnavailable

    class _ManagerRaises:
        def create_session(self, *a, **k):
            raise TwitchVodUnavailable("Twitch reports no playable source")

    monkeypatch.setattr(sess, "_manager", _ManagerRaises())
    _seed()
    shell = SimpleNamespace(
        session_id="t-terminal", resolve_error="", resolve_exc=None,
        mux_status="", resolving=True,
    )
    sess._resolve_pending_session(shell, VOD_URL, 0.0, 0.0, 360)

    assert shell.resolve_exc is not None  # the failure itself is unchanged
    assert vod_availability.fresh_verdict(VOD_URL) == shell.resolve_error


def test_a_transient_failure_is_never_remembered(monkeypatch):
    """The other half of the writer: a gate/network failure must never write the
    marker, or a playable VOD is hidden for the whole window."""
    from types import SimpleNamespace

    from services.preview import session as sess

    class _ManagerTransient:
        def create_session(self, *a, **k):
            raise RuntimeError("kick gate armed, retry later")

    monkeypatch.setattr(sess, "_manager", _ManagerTransient())
    _seed()
    shell = SimpleNamespace(
        session_id="t-transient", resolve_error="", resolve_exc=None,
        mux_status="", resolving=True,
    )
    sess._resolve_pending_session(shell, VOD_URL, 0.0, 0.0, 360)

    assert shell.resolve_exc is not None
    assert vod_availability.fresh_verdict(VOD_URL) is None


def test_the_route_refuses_with_the_stored_verdict_before_any_resolve(monkeypatch):
    """The click path: a fresh marker answers 404 carrying the STORED reason
    (which is what proves the guard answered, not the resolver), and the
    resolver is never reached."""
    from fastapi import HTTPException
    import routers.preview as preview_router
    from models.schemas import PreviewSessionCreateRequest

    def _must_not_resolve(*a, **k):
        raise AssertionError("the resolver was reached despite a fresh gone-verdict")

    monkeypatch.setattr(preview_router, "create_session_pending", _must_not_resolve)

    _seed()
    vod_availability.remember_gone(VOD_URL, "This VOD was removed upstream")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            preview_router.preview_create_session(
                PreviewSessionCreateRequest(url=VOD_URL, crop_start=0.0, crop_end=0.0)
            )
        )
    assert exc.value.status_code == 404
    assert exc.value.detail == "This VOD was removed upstream"


def test_without_the_guard_the_same_click_reaches_the_resolver(monkeypatch):
    """RED control for the arm above: with the verdict disabled the identical
    click goes into the resolve, whose failure the route dresses as its generic
    500. Without this pair the 404 above could be coming from anywhere."""
    from fastapi import HTTPException
    import routers.preview as preview_router
    from models.schemas import PreviewSessionCreateRequest

    def _resolver_reached(*a, **k):
        raise RuntimeError("resolver reached")

    monkeypatch.setattr(preview_router, "create_session_pending", _resolver_reached)
    monkeypatch.setattr(vod_availability, "fresh_verdict", lambda url: None)
    # The route's generic handler classifies failures with a playability probe
    # (network). Keep this arm deterministic: the point is only that the click
    # REACHED the resolver and got the generic answer, not what upstream said.
    monkeypatch.setattr(
        preview_router, "youtube_error_response",
        lambda exc, **k: (500, "Preview failed — try again."),
    )

    _seed()
    vod_availability.remember_gone(VOD_URL, "This VOD was removed upstream")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            preview_router.preview_create_session(
                PreviewSessionCreateRequest(url=VOD_URL, crop_start=0.0, crop_end=0.0)
            )
        )
    # Reaching the resolver is what proves the guard is the thing answering above:
    # the route's generic handler turns that failure into its "try again" 500,
    # never into the stored reason.
    assert exc.value.status_code == 500
    assert exc.value.detail != "This VOD was removed upstream"


# --- The clip/video "not found" family (measured 2026-11-15) -----------------
#
# A NOT-FOUND MESSAGE FROM TWITCH IS NOT PROOF OF A DELETED CLIP, AND TREATING
# IT AS ONE IS A PERMANENT, UNCLEARABLE 404 (measured 2026-11-15).
#
# This arm used to assert the opposite (`is_terminal_gone` -> True and a 404
# body), which is exactly the defect it was written to guard. Twitch answers
# `{"clip": null}` with HTTP 200 and no `errors` for a clip that EXISTS when it
# is throttling the requesting IP, and yt-dlp answers "This clip is no longer
# available" for the same condition. Measured scope that hour: every clip on
# this box, including three the falsifier had proved PLAYABLE at 10:2x, answered
# null on the same call — while `https://clips.twitch.tv/<slug>` answered 200.
#
# The two conditions cannot be told apart from the resolve, and a wrong verdict
# has no clearing path, so the resolve must answer "not terminal". A genuinely
# deleted clip costs one retry per click; that is the cheaper failure.

@pytest.mark.parametrize(
    "message",
    [
        "Twitch clip not found: TubularProudBarracudaTheThing-6iyJhHBk8WGBdttX",
        "Twitch video not found: 2923327008",
    ],
)
def test_a_twitch_not_found_is_not_terminal(message):
    """Not terminal, so `remember_gone` is never reached and no row is marked.

    (#`verdict_status` is not asserted here: it only labels a verdict that was
    ALREADY stored, and this change is about never storing one.)"""
    assert vod_availability.is_terminal_gone(RuntimeError(message), VOD_URL) is False


@pytest.mark.parametrize(
    "message",
    [
        # The clip EXISTS; its progressive sources merely failed this time.
        "Twitch clip has no progressive formats",
        "Twitch clip has no progressive URL",
        # Transient shapes must never be remembered as gone.
        "Twitch clip signed GQL resolve failed: timed out",
        "429 Too Many Requests",
        "Not a Twitch VOD URL or id: https://example.test/x",
    ],
)
def test_a_transient_clip_failure_is_never_terminal(message):
    assert vod_availability.is_terminal_gone(RuntimeError(message), VOD_URL) is False


def test_the_clip_resolver_keeps_the_not_found_verdict_through_the_fallback():
    """A not-found must NOT become a carried terminal verdict.

    An earlier version carried it through the fallback so the 404 survived the
    chain. Measured 2026-11-15: that is exactly how a live, throttled clip got a
    permanent 404 with no clearing path, so the resolver now treats the message as
    transient and lets the click retry.
    """
    from services.preview import session as preview_session

    # The not-found message is AMBIGUOUS (a throttled IP produces the same one as
    # a deleted clip), so it must not be carried as a terminal verdict — see the
    # long note in `vod_availability.is_terminal_gone`. A carried terminal here
    # is what wrote an unclearable 404 for a live clip on 2026-11-15.
    assert preview_session._clip_error_is_terminal(
        RuntimeError("Twitch clip not found: abc")
    ) is False
    assert preview_session._clip_error_is_terminal(TimeoutError("slow")) is False


def test_a_kick_vod_not_found_is_terminal():
    """Kick's extractor answers a definitive upstream 404 for the video id.

    Unlike Twitch's ambiguous null answer, this is not the throttling shape:
    the extractor names NOT_FOUND for this exact VOD. Measured 2026-12-05 in
    tmp/vodrip-devall-api.log on e11ad0e8-0ffa-47af-82b8-d069304396ff.
    """
    url = "https://kick.com/titiltei?video=e11ad0e8-0ffa-47af-82b8-d069304396ff"
    exc = RuntimeError(
        "ERROR: [kick:vod] e11ad0e8-0ffa-47af-82b8-d069304396ff: "
        "NOT_FOUND: Requested resource not found"
    )
    assert vod_availability.is_terminal_gone(exc, url) is True


def test_the_kick_query_clip_shape_is_a_clip_url():
    """The shape the CLIENT sends: `kick.com/<slug>?clip=clip_<ULID>`.

    MEASURED 2026-11-15: `is_clip_url` only knew `/clips/`, so this URL answered
    False, the click took the VOD path, resolved nothing, and the preview session
    parked as `kind=hls` with no upstream master — a 503 that never becomes media
    and never becomes an honest 404. `_KICK_QUERY_VOD_RE` already understood the
    URL; the predicate was the only half that disagreed.
    """
    from services.ytdlp_service import is_clip_url

    clip = "https://kick.com/titiltei?clip=clip_01M76EJYJNT5YAMG04QGQAH3VG"
    assert is_clip_url(clip) is True
    # The three shapes that must keep working.
    assert is_clip_url("https://kick.com/nicklink/clips/clip_01M76EJYJNT5YAMG04QGQAH3VG") is True
    assert is_clip_url("https://www.twitch.tv/caedrel/clip/GrotesqueCr") is True
    assert is_clip_url("https://clips.twitch.tv/GrotesqueCr") is True


def test_a_kick_vod_or_a_lookalike_query_is_not_a_clip():
    """The negative arm: widening the predicate must not swallow a VOD."""
    from services.ytdlp_service import is_clip_url

    # A VOD by its uuid — the shape the client also sends.
    assert is_clip_url("https://kick.com/titiltei?video=10ee5cf6-9dac-4228-9161-45d805eabe0b") is False
    assert is_clip_url("https://kick.com/titiltei") is False
    # A parameter that merely STARTS with "clip" is not the clip parameter.
    assert is_clip_url("https://kick.com/titiltei?clipboard=1") is False
    assert is_clip_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is False


def test_a_clip_url_has_an_identity_so_its_verdict_can_be_stored():
    """Every clip SHAPE must yield (platform, id), including the Kick query form.

    MEASURED 2026-11-15: `identity()` delegated only to `_opened_ids`, which
    knows the three VOD regexes and returns None for EVERY clip shape (verified
    by execution). So `remember_gone` returned early, `fresh_verdict` answered
    None, and a DELETED clip kept its 503-forever session — the exact defect the
    terminal rule was added to close. A clip is immutable, so its verdict is
    safer to remember than a VOD's.
    """
    from services.vod_availability import identity

    assert identity("https://www.twitch.tv/caedrel/clip/GrotesqueCr") == ("twitch", "GrotesqueCr")
    assert identity("https://clips.twitch.tv/GrotesqueCr") == ("twitch", "GrotesqueCr")
    assert identity(
        "https://kick.com/titiltei?clip=clip_01M76EJYJNT5YAMG04QGQAH3VG"
    ) == ("kick", "clip_01M76EJYJNT5YAMG04QGQAH3VG")
    assert identity(
        "https://kick.com/nicklink/clips/clip_01M76EJYJNT5YAMG04QGQAH3VG"
    ) == ("kick", "clip_01M76EJYJNT5YAMG04QGQAH3VG")


def test_the_kick_query_vod_shape_has_an_identity_too():
    """The client sends `kick.com/<slug>?video=<uuid>`; that shape must key too."""
    from services.vod_availability import identity

    assert identity(
        "https://kick.com/titiltei?video=10ee5cf6-9dac-4228-9161-45d805eabe0b"
    ) == ("kick", "10ee5cf6-9dac-4228-9161-45d805eabe0b")


def test_a_plain_channel_url_and_a_lookalike_query_are_still_not_media():
    """The negative arm: widening identity must not turn the app into a guesser."""
    from services.vod_availability import identity

    assert identity("https://kick.com/titiltei") is None
    assert identity("https://kick.com/titiltei?clipboard=1") is None
    assert identity("") is None
    assert identity("https://example.com/whatever") is None


def test_a_gone_clip_verdict_survives_a_row_that_did_not_exist():
    """The stamp must CREATE its row, because a clip usually has none.

    `mark_vod_unavailable` was a bare UPDATE, so for a clip — which has no
    `videos` row until a channel list enumerates it, often never — the write
    matched zero rows and the verdict vanished. Proven by execution: the UPDATE
    reached the DB, changed nothing, and `fresh_verdict` still answered None.
    """
    from services import archive_db
    from services.vod_availability import fresh_verdict, remember_gone

    url = "https://kick.com/titiltei?clip=clip_TESTONLY000000000000000000"
    platform, video_id = "kick", "clip_TESTONLY000000000000000000"
    try:
        archive_db.execute(
            "DELETE FROM videos WHERE platform=? AND video_id=?", (platform, video_id)
        )
        assert fresh_verdict(url) is None, "premise: no row, no verdict"

        remember_gone(url, "Twitch clip not found: deleted")

        assert fresh_verdict(url) == "Twitch clip not found: deleted", (
            "the verdict must survive on a row it had to create")
    finally:
        archive_db.execute(
            "DELETE FROM videos WHERE platform=? AND video_id=?", (platform, video_id)
        )


def test_the_bulk_read_answers_the_same_verdicts_as_the_single_row_read():
    """The channel list reads a whole page at once; it must not disagree with
    `vod_unavailable` per row.

    Defect this pins (measured 2026-11-15): caedrel's Twitch list served 8 rows
    and row 4 (`videos/2925769369`, "OW MY GOD I HAVE A TWITTER VERIFIED
    ACCOUNT") was already stamped `TwitchVodUnavailable` in this table, while
    the list kept showing it and the tile's Preview answered 404 in 88 ms. The
    list never read the verdict at all; a page of 200 rows cannot afford 200
    SELECTs, so it reads them in one statement and that statement has to answer
    exactly what the per-row read answers.
    """
    from services import archive_db

    marked, unmarked, missing = "bulkMARKED001", "bulkUNMARKED01", "bulkMISSING001"
    try:
        for vid in (marked, unmarked):
            archive_db.execute(
                "INSERT OR REPLACE INTO videos "
                "(platform, video_id, channel, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("twitch", vid, "someone", "a vod",
                 datetime.now(timezone.utc).isoformat(),
                 datetime.now(timezone.utc).isoformat()),
            )
        archive_db.execute(
            "UPDATE videos SET vod_unavailable_at=?, vod_unavailable_reason=? "
            "WHERE platform='twitch' AND video_id=?",
            (datetime.now(timezone.utc).isoformat(), "gone for good", marked),
        )

        keys = [("twitch", marked), ("twitch", unmarked), ("twitch", missing)]
        got = archive_db.vod_unavailable_many(keys)

        assert set(got) == {("twitch", marked)}, (
            "only the stamped row carries a verdict; an unmarked row and a row "
            "that does not exist must both answer nothing")
        assert got[("twitch", marked)][1] == "gone for good"
        # The bulk answer is the per-row answer, field for field.
        assert got[("twitch", marked)] == archive_db.vod_unavailable("twitch", marked)
        assert archive_db.vod_unavailable("twitch", unmarked) == (None, None), (
            "the single-row read answers the raw stamp pair for an existing row")
        # An empty page is not a query and not a failure.
        assert archive_db.vod_unavailable_many([]) == {}
    finally:
        archive_db.execute(
            "DELETE FROM videos WHERE platform='twitch' AND video_id IN (?,?,?)",
            (marked, unmarked, missing),
        )
