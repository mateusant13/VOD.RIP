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


def test_authenticated_youtube_clients_can_use_cookies():
    opts = {"extractor_args": {"youtube": {"player_client": ["ios", "web_safari", "android"]}}}
    authenticated = sanitize_ytdlp_opts({**opts, "cookiefile": "cookies.txt"})
    assert authenticated["extractor_args"]["youtube"]["player_client"] == ["web_safari"]
    assert sanitize_ytdlp_opts(opts)["extractor_args"]["youtube"]["player_client"] == [
        "ios", "web_safari", "android",
    ]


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


def test_one_pot_ping_per_sanitize_and_it_is_memoised(monkeypatch):
    """The ping is a 1.5 s network round trip; it used to run TWICE per call.

    Measured by the runtime audit lane (runs/optimization-runtime.md R01):
    `sanitize_ytdlp_opts` cost 3004.6 ms against a closed POT port - two
    `pot_service_ping` timeouts of 1500 ms - on the boot path, where the POT
    server has not started yet. Called once per yt-dlp invocation, that is
    seconds of wall time per boot and per extract while the port is closed.

    RED before the fix: `calls == 2` for one sanitize, and 2 more for the next.
    """
    from services import youtube_pot_service as pot
    from services import ytdlp_guard as guard

    calls = []

    def down(*_a, **_k):
        calls.append(1)
        return False

    monkeypatch.setattr(pot, "pot_service_ping", down)
    guard.reset_pot_auto_cache()

    out = guard.sanitize_ytdlp_opts({})
    assert out["extractor_args"]["youtube"]["fetch_pot"] == ["never"]
    assert len(calls) == 1, f"one ping per call, got {len(calls)}"

    guard.sanitize_ytdlp_opts({})
    assert len(calls) == 1, "a second call inside the negative TTL must not ping again"

    # A recovered server must be seen without a restart.
    monkeypatch.setattr(guard, "_POT_PING_TTL_DOWN_S", 0.0)
    calls.clear()
    guard.sanitize_ytdlp_opts({})
    assert len(calls) == 1, "the memo must expire"


def test_a_recovered_pot_server_is_picked_up(monkeypatch):
    from services import youtube_pot_service as pot
    from services import ytdlp_guard as guard

    state = {"up": False}
    monkeypatch.setattr(pot, "pot_service_ping", lambda *_a, **_k: state["up"])
    monkeypatch.setattr(guard, "_POT_PING_TTL_DOWN_S", 0.0)
    guard.reset_pot_auto_cache()

    assert guard.sanitize_ytdlp_opts({})["extractor_args"]["youtube"]["fetch_pot"] == ["never"]
    state["up"] = True
    out = guard.sanitize_ytdlp_opts({})
    assert out["extractor_args"]["youtube"]["fetch_pot"] == ["auto"]
    assert "youtubepot-bgutilhttp" in out["extractor_args"], (
        "a live server must also set the bgutil base_url the plugin reads"
    )
