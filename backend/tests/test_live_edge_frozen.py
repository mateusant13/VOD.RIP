"""A live playlist whose BODY stops moving must say so, once.

Measured 2026-11-05: the 20 s live hold arm froze in 4 of 6 gate runs. The server
was refreshing playlists on schedule, the page made 12 media requests in a whole
run, and every log line read as success - because freshness was the cache's WRITE
time, and a frozen upstream re-stamps the same bytes on every fetch. Nothing
compared bodies, so `path=cache_hit age_ms=0` was printed for a playlist that had
not moved in a minute.

These tests pin the observation that was missing (`note_live_edge_motion`):
  - a moving edge never flags and never writes an error;
  - an edge that stands still for the window is flagged ONCE, sets the
    `live_upstream_error` the player's `/status` already exposes, and does not
    re-log on every subsequent serve;
  - when the edge moves again the flag clears, so a recovered stream is not
    reported as broken;
  - a VOD/non-live session is never flagged even if its body is static.
"""

from __future__ import annotations

import pathlib
import sys
import time
from types import SimpleNamespace

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preview.session import (  # noqa: E402
    LIVE_EDGE_FROZEN_MIN_SEC,
    _live_edge_frozen_sec,
    note_live_edge_motion,
)


def _session(is_live: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        session_id="aabbccdd",
        platform="YouTube",
        is_live=is_live,
        live_edge_frozen=False,
        live_upstream_error=None,
    )


def _playlist(seq: int, segs: int = 3) -> bytes:
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:4",
             f"#EXT-X-MEDIA-SEQUENCE:{seq}"]
    for i in range(segs):
        lines += ["#EXTINF:4.000,", f"seg{seq + i}.ts"]
    return ("\n".join(lines) + "\n").encode()


def _rewind(session: SimpleNamespace, seconds: float) -> None:
    """Move the detector's clock back so a window can be crossed without sleeping."""
    motion, since = session._live_edge_state
    session._live_edge_state = (motion, since - seconds)


def test_a_moving_edge_is_never_flagged():
    s = _session()
    for seq in range(10):
        motion = note_live_edge_motion(s, _playlist(seq), 4.0)
        assert motion == f"seq={seq} segs=3"
        assert s.live_edge_frozen is False
        assert s.live_upstream_error is None


def test_a_frozen_edge_is_flagged_once_and_exposed_on_the_session():
    s = _session()
    body = _playlist(100)
    note_live_edge_motion(s, body, 4.0)
    assert s.live_edge_frozen is False
    # Below the window: still nothing.
    _rewind(s, LIVE_EDGE_FROZEN_MIN_SEC / 2)
    note_live_edge_motion(s, body, 4.0)
    assert s.live_edge_frozen is False
    # Past max(12 s, 4 x target) with the SAME seq/segs. The window is the MAX of
    # the two terms (4 x 4 s = 16 s here), which is why the rewind is computed
    # from the window and not from the floor.
    _rewind(s, max(LIVE_EDGE_FROZEN_MIN_SEC, 4 * 4.0))
    note_live_edge_motion(s, body, 4.0)
    assert s.live_edge_frozen is True
    assert "frozen" in (s.live_upstream_error or "")
    assert "seq=100" in s.live_upstream_error
    # A second serve of the same frozen body must not change the story.
    frozen_error = s.live_upstream_error
    _rewind(s, 30)
    note_live_edge_motion(s, body, 4.0)
    assert s.live_upstream_error == frozen_error


def test_a_recovered_edge_clears_the_flag():
    s = _session()
    body = _playlist(7)
    note_live_edge_motion(s, body, 4.0)
    _rewind(s, max(LIVE_EDGE_FROZEN_MIN_SEC, 4 * 4.0) + 1)
    note_live_edge_motion(s, body, 4.0)
    assert s.live_edge_frozen is True
    # The edge moves: seq advances.
    note_live_edge_motion(s, _playlist(8), 4.0)
    assert s.live_edge_frozen is False
    assert s.live_upstream_error is None
    assert _live_edge_frozen_sec(s, "seq=8 segs=3") == 0.0


def test_a_vod_session_is_never_flagged():
    s = _session(is_live=False)
    body = _playlist(3)
    note_live_edge_motion(s, body, 4.0)
    _rewind(s, max(LIVE_EDGE_FROZEN_MIN_SEC, 4 * 4.0) + 5)
    motion = note_live_edge_motion(s, body, 4.0)
    assert motion == "seq=3 segs=3"
    assert s.live_edge_frozen is False
    assert s.live_upstream_error is None


def test_motion_of_a_body_without_a_sequence_still_parses():
    s = _session()
    motion = note_live_edge_motion(s, b"#EXTM3U\n#EXTINF:4.0,\na.ts\n", 4.0)
    assert motion == "seq=- segs=1"


def test_a_slow_wall_clock_is_not_required():
    """The window must be crossed by TIME, not by number of serves."""
    s = _session()
    body = _playlist(1)
    for _ in range(20):
        note_live_edge_motion(s, body, 4.0)
    assert s.live_edge_frozen is False, "20 serves inside one instant are not a freeze"


if __name__ == "__main__":  # pragma: no cover - manual run
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
    print(time.strftime("%H:%M:%S"), "all passed")

def test_the_hls_serve_line_is_what_flags_a_frozen_live_playlist():
    """WIRING, not just the helper: `hls._note_live_playlist_serve` is the only
    caller on the request path, and the flag has to come out of IT."""
    from services.preview import hls as H

    seen: list[dict] = []

    class _Timing:
        @staticmethod
        def log_preview_timing(**kw):
            seen.append(kw)

    import services.preview_timing as timing_mod

    original = timing_mod.log_preview_timing
    timing_mod.log_preview_timing = _Timing.log_preview_timing
    try:
        s = _session()
        body = _playlist(100)
        started = time.monotonic()
        H._note_live_playlist_serve(s, "cache_hit", started, "/api/preview/hls/x/master?id=1", body)
        assert s.live_edge_frozen is False
        _rewind(s, max(LIVE_EDGE_FROZEN_MIN_SEC, 4 * 4.0) + 1)
        H._note_live_playlist_serve(s, "cache_hit", started, "/api/preview/hls/x/master?id=1", body)
    finally:
        timing_mod.log_preview_timing = original

    assert s.live_edge_frozen is True
    assert "seq=100" in (s.live_upstream_error or "")
    events = [row.get("event") for row in seen]
    assert "playlist_serve" in events, events
    assert "playlist_frozen" in events, events
    frozen_line = next(row for row in seen if row.get("event") == "playlist_frozen")
    assert "seq=100 segs=3" in frozen_line["detail"]

def test_a_master_playlist_is_never_judged():
    """Regression for a FALSE POSITIVE measured on a real Twitch session.

    `/master.m3u8` for a live Twitch session serves the rung list
    (`#EXT-X-STREAM-INF`), which has no MEDIA-SEQUENCE. The first version of this
    detector read that as `seq=- segs=0`, unchanged, and flagged a healthy stream
    after 13 s - writing `live playlist frozen` into the field the player polls.
    """
    s = _session()
    master = (
        b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=854x480\n"
        b"rung480.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n"
        b"rung720.m3u8\n"
    )
    note_live_edge_motion(s, master, 2.0)
    _rewind(s, max(LIVE_EDGE_FROZEN_MIN_SEC, 4 * 2.0) + 1) if hasattr(s, "_live_edge_state") and s._live_edge_state else None
    for _ in range(3):
        note_live_edge_motion(s, master, 2.0)
    assert s.live_edge_frozen is False
    assert s.live_upstream_error is None


def test_a_master_does_not_poison_a_media_playlist_that_follows():
    s = _session()
    master = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nrung.m3u8\n"
    note_live_edge_motion(s, master, 4.0)
    # The media playlist right after the master must start its own clock.
    note_live_edge_motion(s, _playlist(50), 4.0)
    _rewind(s, max(LIVE_EDGE_FROZEN_MIN_SEC, 4 * 4.0) + 1)
    note_live_edge_motion(s, _playlist(50), 4.0)
    assert s.live_edge_frozen is True

def test_a_real_upstream_error_survives_a_recovered_edge():
    """`live_upstream_error` is shared with the prewarm path's REAL failures.

    Measured 2026-11-05 on a live Twitch session: the field held
    `upstream HTTP 403 for usher.ttvnw.net` while the rung advanced every 3 s.
    Clearing it on edge movement would have reported a broken stream as healthy.
    """
    s = _session()
    session_error = "upstream HTTP 403 for https://usher.ttvnw.net/api/channel/hls/x.m3u8"
    body = _playlist(5)
    note_live_edge_motion(s, body, 4.0)
    _rewind(s, max(LIVE_EDGE_FROZEN_MIN_SEC, 4 * 4.0) + 1)
    note_live_edge_motion(s, body, 4.0)
    assert s.live_edge_frozen is True
    s.live_upstream_error = session_error          # the prewarm writes its own
    note_live_edge_motion(s, _playlist(6), 4.0)    # the edge moves
    assert s.live_edge_frozen is False
    assert s.live_upstream_error == session_error, "a real upstream error was erased"


def test_the_freeze_message_itself_is_cleared_on_recovery():
    s = _session()
    body = _playlist(9)
    note_live_edge_motion(s, body, 4.0)
    _rewind(s, max(LIVE_EDGE_FROZEN_MIN_SEC, 4 * 4.0) + 1)
    note_live_edge_motion(s, body, 4.0)
    assert (s.live_upstream_error or "").startswith("live playlist frozen")
    note_live_edge_motion(s, _playlist(10), 4.0)
    assert s.live_upstream_error is None

def test_the_window_comes_from_the_playlists_own_target_duration():
    """`session.target_duration_sec` is never assigned anywhere in this repo.

    The first version read it anyway, so the documented `4 x target` margin
    collapsed to the 12 s floor for every stream: a 6 s-segment YouTube live got
    12 s instead of 24 s and an ordinary publish hiccup was reported as frozen.
    The window must come from the body's own `#EXT-X-TARGETDURATION` (review,
    2026-11-05).
    """
    from services.preview import hls as H
    from services.preview.playlist import _playlist_target_duration

    body = (
        b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:6\n"
        b"#EXT-X-MEDIA-SEQUENCE:40\n#EXTINF:6.000,\na.ts\n#EXTINF:6.000,\nb.ts\n"
    )
    target = _playlist_target_duration(body.decode().splitlines())
    assert target == 6.0

    s = _session()
    H._served_playlist_motion(s, "/api/preview/hls/x/master?id=1", body)
    # 13 s of stillness: past the old 12 s floor, but NOT past 4 x 6 s.
    _rewind(s, 13)
    H._served_playlist_motion(s, "/api/preview/hls/x/master?id=1", body)
    assert s.live_edge_frozen is False, "a 6 s-segment stream was flagged at 13 s"
    # Past 24 s it must fire.
    _rewind(s, 12)
    H._served_playlist_motion(s, "/api/preview/hls/x/master?id=1", body)
    assert s.live_edge_frozen is True

