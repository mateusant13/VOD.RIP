"""Guards against yt-dlp getpot_wpc (headless Chrome); allows bgutil when POT server up."""

from services.ytdlp_guard import (
    assert_ytdlp_safe,
    guarded_youtube_dl,
    sanitize_ytdlp_opts,
)


def test_ytdlp_safe_at_import():
    assert_ytdlp_safe()


def test_sanitize_fetch_pot_auto_or_never():
    out = sanitize_ytdlp_opts({
        "extractor_args": {"youtube": {"fetch_pot": ["auto"], "player_client": ["ios"]}},
    })
    assert out["extractor_args"]["youtube"]["fetch_pot"] in (["auto"], ["never"])


def test_guarded_youtube_dl_channel_has_separate_lock():
    from services.ytdlp_guard import YTDLP_CHANNEL_LOCK, YTDLP_EXTRACT_LOCK
    import threading

    assert isinstance(YTDLP_CHANNEL_LOCK, type(threading.Lock()))
    assert YTDLP_CHANNEL_LOCK is not YTDLP_EXTRACT_LOCK


def test_sanitize_bounds_the_socket_so_a_stall_cannot_pin_the_gate():
    """Measured 2026-11-01: an interactive holder at held_ms=301844 with a
    second interactive caller 422031 ms behind it. yt-dlp's default socket
    timeout is NONE, and the interactive metadata resolve set none, so a
    stalled read held the single slot for minutes."""
    out = sanitize_ytdlp_opts({})
    assert out["socket_timeout"] == 30, (
        "every guarded yt-dlp call must carry a socket timeout"
    )
    explicit = sanitize_ytdlp_opts({"socket_timeout": 5})
    assert explicit["socket_timeout"] == 5, "a per-call value must win"
