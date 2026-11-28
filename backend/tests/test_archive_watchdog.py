"""Watchdog integration test — fake live signals drive real sinks into a temp DB.

The env var MUST be set before the first services.archive_db import anywhere
in the pytest session; this module is the only importer, so it is set at
module top (before `from services import archive_db`), binding the global
connection to the temp DB.

Run from backend/: python -m pytest tests/test_archive_watchdog.py
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path

os.environ["VODRIP_ARCHIVE_DB"] = str(
    Path(tempfile.mkdtemp(prefix="watchdog-test-")) / "archive.db")

import pytest  # noqa: E402

from services import archive_db  # noqa: E402  (env must be set first)
from services import archive_watchdog as wd  # noqa: E402
from services.chat_sinks.base import ChatSink  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _watchdog_scratch_db():
    """Rebind the shared archive conn to THIS module's scratch DB at module
    start (collection-order independent: later modules clobber the env var at
    import time), and drop it after so the next module rebinds fresh."""
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(
        Path(tempfile.mkdtemp(prefix="watchdog-test-")) / "archive.db")
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev
    archive_db._conn = None
    archive_db._schema_ready = False
    # A LIFECYCLE MODULE MUST LEAVE THE MODULE USABLE. The arms below call
    # stop_archive_watchdog(), which sets the shared `_stop` and never clears
    # it; every later module in the same process then read a stopped watchdog
    # (measured: test_watchdog_batched_lookup.py reported `lookups == 0` when
    # this file ran first). Reset it to the state a fresh process has.
    wd._thread = None
    wd._stop = threading.Event()

CHANNEL = {"id": "ch_test", "twitchSlug": "testuser"}
STARTED_AT = "2026-08-02T10:00:00Z"


class StubSink(ChatSink):
    """Emits rows through the real flush path; optionally dies after N seconds."""

    platform = "twitch"

    def __init__(self, *, emit_interval: float = 0.02, die_after: float | None = None, **kwargs):
        super().__init__(**kwargs)
        self._emit_interval = emit_interval
        self._die_after = die_after
        self._t0: float | None = None
        self._n = 0

    def run(self) -> None:
        self._t0 = time.monotonic()
        while not self.stop_requested():
            if self._die_after is not None and time.monotonic() - self._t0 > self._die_after:
                self.disconnect_reason = "test death"
                return
            self._n += 1
            self.handle_row({
                "offset_sec": self._n / 10.0,
                "user_id": 1,
                "username": "stubuser",
                "text": f"stub row {self._n}",
                "badges": [],
                "emotes": [],
                "ts": None,
            })
            time.sleep(self._emit_interval)


def _wait_until(cond, timeout: float = 5.0, step: float = 0.05) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        time.sleep(step)
    return False


def _make_sinks():
    created = []

    def factory(platform, channel, entry, video_id, start_ms):
        sink = StubSink(video_id=video_id, channel=channel.get("twitchSlug"),
                        title=entry.get("title", ""), stream_start_ts=start_ms,
                        flush_interval=0.1)
        created.append(sink)
        return sink

    return created, factory


def test_capture_starts_rows_land_and_stream_end_closes_video():
    wd.stop_archive_watchdog()  # clean slate from any earlier test
    created, factory = _make_sinks()
    live = [True]

    def poll(channel):
        return ([{"platform": "twitch", "title": "Test Stream",
                  "url": "https://www.twitch.tv/testuser", "started_at": STARTED_AT}]
                if live[0] else [])

    try:
        wd.start_archive_watchdog(
            poll=poll, sink_factory=factory, channels_provider=lambda: [CHANNEL],
            poll_interval=0.05, restart_cooldown=0.05)
        assert _wait_until(lambda: len(wd.active_captures()) == 1), "capture never started"
        assert _wait_until(lambda: bool(archive_db.query(
            "SELECT * FROM messages WHERE platform='twitch'"))), "no rows landed"
        rows = archive_db.query("SELECT * FROM messages WHERE platform='twitch' ORDER BY offset_sec")
        assert len(rows) >= 2
        assert rows[0]["username"] == "stubuser"
        offsets = [r["offset_sec"] for r in rows]
        assert all(a <= b for a, b in zip(offsets, offsets[1:]))

        # videos row: status 'known' + canonical_key + live kind
        vids = archive_db.query("SELECT * FROM videos WHERE platform='twitch'")
        assert len(vids) == 1
        assert vids[0]["status"] == "known"
        assert vids[0]["canonical_key"] == "test-stream|2026-08-02"
        assert vids[0]["ended_at"] is None
        # a capture is a live broadcast, never a default 'vod' row (the
        # stale-kind bug that misclassified recorded broadcasts as uploads)
        assert vids[0]["kind"] == "live"

        # stream ends -> capture stops, ended_at/duration_sec written
        live[0] = False
        assert _wait_until(lambda: bool(archive_db.query(
            "SELECT * FROM videos WHERE platform='twitch' AND ended_at IS NOT NULL")),
            timeout=8.0), "stream end never closed the video row"
        vids = archive_db.query("SELECT * FROM videos WHERE platform='twitch'")
        assert vids[0]["ended_at"] is not None
        assert vids[0]["duration_sec"] is not None and vids[0]["duration_sec"] > 0
        # the stop upsert must not reset the kind back to 'vod'
        assert vids[0]["kind"] == "live"
    finally:
        wd.stop_archive_watchdog()


def test_youtube_real_video_id_used_when_provided():
    """A YouTube live entry carrying a real videoId stores it as video_id
    (archive rows must link to the actual video, not a synthetic id)."""
    wd.stop_archive_watchdog()
    created, factory = _make_sinks()

    def poll(channel):
        return [{"platform": "youtube", "title": "YT Live",
                 "url": "https://www.youtube.com/watch?v=AbCdEfGhIjK",
                 "videoId": "AbCdEfGhIjK", "started_at": STARTED_AT}]

    try:
        wd.start_archive_watchdog(
            poll=poll, sink_factory=factory, channels_provider=lambda: [CHANNEL],
            poll_interval=0.05, restart_cooldown=0.05)
        assert _wait_until(lambda: len(wd.active_captures()) == 1), "capture never started"
        cap = wd.active_captures()[0]
        assert cap.video_id == "AbCdEfGhIjK"

        def _rows():
            return archive_db.query("SELECT * FROM videos WHERE platform='youtube'")

        t0 = time.monotonic()
        assert _wait_until(lambda: len(_rows()) == 1, timeout=5.0), (
            "video row never landed: elapsed_ms=%d captures=%r rows=%r" % (
                int((time.monotonic() - t0) * 1000),
                [c.video_id for c in wd.active_captures()], _rows(),
            )
        )
        vids = _rows()
        assert len(vids) == 1
        assert vids[0]["video_id"] == "AbCdEfGhIjK"
    finally:
        wd.stop_archive_watchdog()


def test_youtube_synthetic_id_fallback_when_no_video_id():
    """Without an extracted videoId the watchdog keeps the synthetic
    <platform>-live-<slug>-<ms> id — that shape is what the frontend guard
    (isSyntheticArchiveId) recognises to disable preview affordances."""
    wd.stop_archive_watchdog()
    created, factory = _make_sinks()

    def poll(channel):
        return [{"platform": "youtube", "title": "YT Live",
                 "url": "https://www.youtube.com/watch?v=AbCdEfGhIjK",
                 "started_at": STARTED_AT}]

    try:
        wd.start_archive_watchdog(
            poll=poll, sink_factory=factory, channels_provider=lambda: [CHANNEL],
            poll_interval=0.05, restart_cooldown=0.05)
        assert _wait_until(lambda: len(wd.active_captures()) == 1), "capture never started"
        cap = wd.active_captures()[0]
        assert __import__("re").match(r"^youtube-live-[a-z0-9_]+-\d+$", cap.video_id), \
            f"expected synthetic id, got {cap.video_id!r}"
    finally:
        wd.stop_archive_watchdog()


def test_start_budget_bounds_concurrent_starts(monkeypatch):
    """A single reconcile pass may start at most MAX_STARTS_PER_PASS captures.

    Measured 2026-10-26: six YouTube captures started inside ~20 s, each running
    its own yt-dlp extract, and the API stopped answering /api/health for 60 s
    (the supervisor restarted it 35x/hour). The rest of the channels must start
    on the following passes rather than being dropped, so this pins BOTH halves:
    the bound and the deferral.
    """
    wd.stop_archive_watchdog()
    created, factory = _make_sinks()
    entries = [
        {"platform": p, "title": f"{p} live", "started_at": STARTED_AT}
        for p in ("twitch", "kick", "youtube")
    ]
    ch = {"id": "ch_budget", "twitchSlug": "t", "kickSlug": "k", "youtubeSlug": "@y"}
    old_db_env = os.environ.get("VODRIP_ARCHIVE_DB")
    try:
        monkeypatch.delenv("VODRIP_CHAT_STARTS_PER_PASS", raising=False)
        assert wd.max_starts_per_pass() == wd.MAX_STARTS_PER_PASS == 2

        budget = wd._reconcile(ch, lambda _c: entries, factory, 0.0,
                               wd.max_starts_per_pass())
        assert len(created) == 2, f"pass 1 started {len(created)}, expected 2"
        assert budget == 0

        budget = wd._reconcile(ch, lambda _c: entries, factory, 0.0,
                               wd.max_starts_per_pass())
        assert len(created) == 3, "the deferred channel must start on the next pass"
        assert budget == 1
    finally:
        wd.stop_archive_watchdog()
        if old_db_env is None:
            os.environ.pop("VODRIP_ARCHIVE_DB", None)
        else:
            os.environ["VODRIP_ARCHIVE_DB"] = old_db_env

    # Red arm: with the bound raised to 5 the same three-channel pass starts all
    # three at once - so the assertion above is measuring the bound, not a
    # three-platform coincidence.
    wd.stop_archive_watchdog()
    created2, factory2 = _make_sinks()
    try:
        monkeypatch.setenv("VODRIP_CHAT_STARTS_PER_PASS", "5")
        assert wd.max_starts_per_pass() == 5
        wd._reconcile(ch, lambda _c: entries, factory2, 0.0, wd.max_starts_per_pass())
        assert len(created2) == 3, "control: an unbounded pass starts all three"
    finally:
        wd.stop_archive_watchdog()
        monkeypatch.delenv("VODRIP_CHAT_STARTS_PER_PASS", raising=False)


def test_poll_live_passthrough_video_id(monkeypatch):
    """_poll_live must forward the videoId key from the live payload — the
    watchdog stores it as video_id, so dropping it here would silently
    regress every capture back to the synthetic id."""
    from routers import live as live_router

    monkeypatch.setattr(
        live_router, "_fetch_channel_live_payload",
        lambda ch: {"live": [{"platform": "YouTube", "title": "T", "url": "u",
                              "videoId": "AbCdEfGhIjK", "started_at": STARTED_AT}]})
    entries = wd._poll_live({"id": "ch_test", "youtubeSlug": "@x"})
    assert entries == [{"platform": "youtube", "title": "T", "url": "u",
                        "started_at": STARTED_AT, "videoId": "AbCdEfGhIjK"}]


def test_the_poll_period_never_out_paces_the_cache_it_reads():
    """ONE poll driver: the watchdog must not ask for fresher data than the
    router's live-status TTL, or it doubles the platform round trips for the
    same channels. 2026-11-01, live pid: 30 s loop against a 60 s cache meant
    every saved channel was fetched twice per minute (135 fetches per warm
    pass, `[youtube:tab] ... not currently live` 558x in 10.2 h)."""
    from routers import live as live_router

    assert wd.POLL_INTERVAL_SEC == live_router._LIVE_STATUS_TTL_SEC


def test_poll_live_reads_the_cache_instead_of_tripping_it(monkeypatch):
    """Two passes inside one freshness window => ONE platform fetch.

    The watchdog and the frontend strip share the live-status cache; a second
    pass must be a cache read, not a second warm of the same channel.
    """
    from routers import live as live_router

    live_router._LIVE_STATUS_CACHE.clear()
    fetches: list[str] = []

    def _fetch(channel):
        fetches.append(channel["id"])
        return {"live": [{"platform": "YouTube", "title": "T", "url": "u",
                          "videoId": "AbCdEfGhIjK", "started_at": STARTED_AT}]}

    monkeypatch.setattr(live_router, "_fetch_channel_live_payload", _fetch)
    channel = {"id": "ch_cache_probe", "youtubeSlug": "@cacheprobe"}

    first = wd._poll_live(channel)
    second = wd._poll_live(channel)

    assert first == second and first, "the cached pass lost the payload"
    assert fetches == ["ch_cache_probe"], (
        f"the watchdog tripped the cache it reads: {fetches!r}"
    )
    live_router._LIVE_STATUS_CACHE.clear()


def test_dead_sink_is_restarted_while_still_live():
    wd.stop_archive_watchdog()
    created, factory = _make_sinks()
    live = [True]

    def poll(channel):
        return ([{"platform": "twitch", "title": "Test Stream",
                  "url": "https://www.twitch.tv/testuser", "started_at": STARTED_AT}]
                if live[0] else [])

    try:
        wd.start_archive_watchdog(
            poll=poll, sink_factory=factory, channels_provider=lambda: [CHANNEL],
            poll_interval=0.05, restart_cooldown=0.2)
        assert _wait_until(lambda: len(created) == 1), "first sink never started"
        # let the first sink die; watchdog must spawn a replacement
        created[0]._die_after = 0.1
        assert _wait_until(lambda: len(created) >= 2, timeout=8.0), \
            "dead sink was not restarted"
        assert _wait_until(lambda: any(s.is_alive() for s in created))
        assert all("test death" == getattr(s, "disconnect_reason", None) or s.is_alive()
                   for s in created)
        live[0] = False
        assert _wait_until(lambda: len(wd.active_captures()) == 0, timeout=8.0), \
            "capture not stopped after stream end"
    finally:
        wd.stop_archive_watchdog()


def test_restart_stops_orphaned_sinks_instead_of_leaking_them():
    """A second `start_archive_watchdog` must STOP the captures it forgets.

    MEASURED 2026-11-14 on the live API (pid 41276, 178 threads): 13 sinks
    named `irc-twitch-twitch-live-` were still blocked in
    `twitch_irc.py:_connect_once` while `_captures` was EMPTY - each carrying a
    `-flush` thread, so 26 orphans. `start_archive_watchdog` cleared the
    registry and dropped the sinks without setting their stop event, so the
    worker loop never saw a stop and its socket stayed open for the life of the
    process. A dev reload (or a second `app.py` import) reaches that line with
    live captures, which is how they accumulated.

    The negative arm is the point: without the fix the orphan's thread is still
    alive after the restart, and this test asserts it is not.
    """
    import threading

    def _poll(channel):
        return [{"platform": "twitch", "title": "Test Stream",
                 "url": "https://www.twitch.tv/testuser", "started_at": STARTED_AT}]

    created, factory = _make_sinks()

    watchdog = wd.start_archive_watchdog(
        poll=_poll, sink_factory=factory, channels_provider=lambda: [CHANNEL],
        poll_interval=0.05,
    )
    try:
        assert _wait_until(lambda: len(created) == 1, timeout=5.0), "capture never started"
        orphan = created[0]
        # The stub is a daemon that only ends on stop_requested(); give it a
        # moment to enter its loop so is_alive() is not racing thread startup.
        assert _wait_until(lambda: orphan.is_alive(), timeout=5.0), (
            "fixture must have a live sink to orphan"
        )

        # Simulate the restart: stop the loop, then start it again. The old
        # sink is no longer in `_captures` after the second call.
        wd.stop_archive_watchdog(timeout=5.0)
        assert wd._captures == {}

        # Force an orphan: put the (now stopped) capture back and restart.
        # This mirrors the real state - a registry that lost its sinks while
        # the sinks themselves never heard a stop.
        orphan_revived = StubSink(
            video_id="twitch-live--0", channel="", title="", stream_start_ts=None,
            flush_interval=0.1,
        )
        orphan_revived.start()
        assert _wait_until(lambda: orphan_revived.is_alive(), timeout=6.0)
        with wd._lock:
            wd._captures["chan1:twitch"] = wd.Capture(
                "chan1", "twitch", "twitch-live--0", "", "", 0.0, "", orphan_revived,
            )

        # The second start must stop the orphan it is about to forget.
        wd.start_archive_watchdog(
            poll=_poll, sink_factory=factory, channels_provider=lambda: [CHANNEL],
            poll_interval=0.05, restart_cooldown=0.05,
        )
        assert _wait_until(lambda: not orphan_revived.is_alive(), timeout=6.0), (
            "the forgotten sink kept running: _captures.clear() dropped it "
            "without setting its stop event"
        )
        assert wd._captures == {} or all(
            c is not orphan_revived for c in wd._captures.values()
        )
    finally:
        wd.stop_archive_watchdog(timeout=5.0)


def test_twitch_sink_with_empty_login_never_opens_a_socket():
    """An empty login used to join `#`, then block in recv forever.

    The 13 orphaned threads measured on 2026-11-14 were all named
    `irc-twitch-twitch-live-` and all sat in `_connect_once`: an anonymous
    Twitch connection with no channel stays open, so the reconnect loop never
    turned and the sink looked healthy. A sink with no channel must refuse to
    connect and exit instead.
    """
    from services.chat_sinks.twitch_irc import TwitchIRCSink

    sink = TwitchIRCSink(video_id="twitch-live--0", channel="", login="")
    sink.start()
    assert _wait_until(lambda: not sink.is_alive(), timeout=5.0), (
        "an empty-login sink must exit instead of holding an open IRC connection"
    )
    assert sink.disconnect_reason == "empty login"
