"""A background-armed YouTube freeze must not swallow a USER's resolve.

Owner requirement: a freeze armed by a background pass is a guess about the IP,
not a verdict on the click in front of a person. Measured 2026-11-09 on this box
(`tmp/yt_gate_user_probe.py`): with the freeze armed by a warm pass,
`_extract_youtube_preview_info('bXmj5_duK_s')` refused in 344 ms, while the same
call resolved the video in 3 531 ms with the gate open.

These tests are hermetic: the InnerTube probe and the yt-dlp chain are stubbed,
so what is exercised is the DECISION (whose freeze refuses what) and the state
transition (clear on success, re-arm on a real refusal).
"""
from __future__ import annotations

import pytest

from services import yt_gate
from services.preview import session as ps

_URL = "https://www.youtube.com/watch?v=bXmj5_duK_s"

# A playable HLS answer: `_youtube_info_is_dash_only_progressive` is False for
# it, so `_prefer_anon_hls_over_the_mux` returns it untouched (no network).
_CANNED = {
    "id": "bXmj5_duK_s",
    "formats": [
        {
            "format_id": "hls-360",
            "protocol": "m3u8_native",
            "height": 360,
            "url": "https://example.invalid/360.m3u8",
        }
    ],
    "http_headers": {},
}


@pytest.fixture(autouse=True)
def _clear_gate():
    yt_gate.clear_youtube_gate()
    yield
    yt_gate.clear_youtube_gate()


# --- the rule ---------------------------------------------------------------


def test_gate_user_bypass_truth_table():
    """Only a background arm may be bypassed; a user arm refuses."""
    assert ps.gate_user_bypass(False, "") is False
    assert ps.gate_user_bypass(True, "auto") is True
    # An arm with no recorded origin (older process, a path that never passed
    # one) is a guess, not a user verdict.
    assert ps.gate_user_bypass(True, "") is True
    assert ps.gate_user_bypass(True, "user") is False


def test_origin_is_sticky_in_the_strong_direction():
    yt_gate.note_youtube_gate("bot", freeze_sec=60, origin="auto")
    assert yt_gate.gate_armed_by() == "auto"
    assert yt_gate.user_attempt_allowed() is True

    # A user refusal outranks the background guess...
    yt_gate.note_youtube_gate("bot", freeze_sec=60, origin="user")
    assert yt_gate.gate_armed_by() == "user"
    assert yt_gate.user_attempt_allowed() is False

    # ...and a later background extension cannot downgrade it.
    yt_gate.note_youtube_gate("bot", freeze_sec=120, origin="auto")
    assert yt_gate.gate_armed_by() == "user"

    yt_gate.clear_youtube_gate()
    assert yt_gate.gate_armed_by() == ""


def test_expired_freeze_starts_a_fresh_origin():
    yt_gate.note_youtube_gate("bot", freeze_sec=0.01, origin="user")
    assert yt_gate.gate_armed_by() == "user"
    import time

    time.sleep(0.05)
    assert yt_gate.gate_armed_by() == ""
    yt_gate.note_youtube_gate("bot", freeze_sec=60, origin="auto")
    assert yt_gate.gate_armed_by() == "auto", "a new freeze must not inherit the old origin"


# --- the resolve path -------------------------------------------------------


@pytest.fixture
def stubbed_chain(monkeypatch):
    """Stub the two doors a preview resolve can open; record chain calls."""
    import services.youtube_innertube as yti
    import services.ytdlp_hls as yh

    calls = {"chain": 0, "anon": 0}

    def _anon(*_a, **_k):
        calls["anon"] += 1
        return None

    def _chain(*_a, **_k):
        calls["chain"] += 1
        return dict(_CANNED)

    monkeypatch.setattr(yti, "innertube_extract_anon_preview", _anon)
    monkeypatch.setattr(yh, "cached_extract_info", _chain)
    monkeypatch.setattr(yh, "youtube_preview_ytdl_opts", lambda *a, **k: {})
    # The anonymous probe's solo window is a wall-clock constant; the stub
    # answers immediately, so shrink it instead of paying 2 s per test.
    monkeypatch.setattr(ps, "_ANON_PROBE_HEAD_START_SEC", 0.02)
    return calls


def test_background_freeze_does_not_refuse_the_click(stubbed_chain):
    """THE regression: a warm pass' freeze used to answer 'unavailable'."""
    yt_gate.note_youtube_gate(
        "innertube LOGIN_REQUIRED bot gate", freeze_sec=600, origin="auto",
    )
    info = ps._extract_youtube_preview_info(_URL)
    assert info and info["id"] == "bXmj5_duK_s"
    assert stubbed_chain["chain"] == 1, "the click must get its own attempt"
    assert not yt_gate.youtube_gate_active(), (
        "an answer that plays disproves the freeze for interactive traffic"
    )
    assert yt_gate.gate_armed_by() == ""


def test_user_armed_freeze_still_refuses_fast(stubbed_chain):
    """A freeze YouTube itself gave the user keeps its fail-fast answer."""
    yt_gate.note_youtube_gate(
        "innertube LOGIN_REQUIRED bot gate", freeze_sec=600, origin="user",
    )
    with pytest.raises(RuntimeError, match="unavailable"):
        ps._extract_youtube_preview_info(_URL)
    assert stubbed_chain["chain"] == 0, "a user-owned freeze must not pay the chain"


def test_background_warm_stays_frozen(stubbed_chain):
    """The bypass is for a person waiting, never for the bulk warm."""
    yt_gate.note_youtube_gate(
        "innertube LOGIN_REQUIRED bot gate", freeze_sec=600, origin="auto",
    )
    with pytest.raises(RuntimeError, match="unavailable"):
        ps._extract_youtube_preview_info(_URL, warm_light=True, priority="background")
    assert stubbed_chain["chain"] == 0


# --- re-arm only on a real refusal -----------------------------------------


def test_real_bot_refusal_rearms_as_user(monkeypatch):
    import services.youtube_innertube as yti

    monkeypatch.setattr(
        yti,
        "innertube_playability_verdict",
        lambda vid, **kw: (
            "retry",
            "LOGIN_REQUIRED",
            "Sign in to confirm you're not a bot",
        ),
    )
    yt_gate.note_youtube_gate("bot", freeze_sec=600, origin="auto")
    ps._rearm_user_gate_if_refused(
        "bXmj5_duK_s", RuntimeError("YouTube preview unavailable for this video")
    )
    assert yt_gate.gate_armed_by() == "user"
    assert yt_gate.user_attempt_allowed() is False


def test_non_gate_failure_does_not_rearm(monkeypatch):
    import services.youtube_innertube as yti

    # No verdict at all, and the generic failure text (which the gate's marker
    # list DOES match) must not be mistaken for a bot refusal.
    monkeypatch.setattr(yti, "innertube_playability_verdict", lambda vid, **kw: None)
    yt_gate.note_youtube_gate("bot", freeze_sec=600, origin="auto")
    ps._rearm_user_gate_if_refused(
        "bXmj5_duK_s", RuntimeError("YouTube preview unavailable for this video")
    )
    assert yt_gate.gate_armed_by() == "auto", "only a real refusal may re-arm"
    assert yt_gate.user_attempt_allowed() is True
