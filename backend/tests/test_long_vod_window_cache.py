"""The long-VOD window is memoised on CONTENT, and the memo has a negative arm.

`window_playlist` splits the whole body and walks it on every serve. A long VOD's
media playlist is served repeatedly with the same bytes (hls.js reloads it, the
player re-asks after a pause, the proxy cache hands the same body back), so the
answer was being recomputed ~10-200 ms of CPU per serve for nothing.

What must stay true — these are the negative arms, and they are the whole point:
* a body whose CONTENT changed (a rotated signed token) never serves the stored
  window;
* a different seek position never serves the stored window.
"""
from __future__ import annotations

import time

import pytest

from services.preview import long_vod_window as lw


def _long_body(segments: int = 2_100, suffix: str = "") -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:10"]
    for i in range(segments):
        lines.append("#EXTINF:5.000,")
        lines.append(f"seg_{i:05d}{suffix}.ts")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


@pytest.fixture(autouse=True)
def _clear_cache():
    lw._WINDOW_CACHE.clear()
    yield
    lw._WINDOW_CACHE.clear()


def test_repeat_serve_of_the_same_body_is_a_cache_hit_and_identical():
    body = _long_body()
    first = lw.window_playlist(body, 600.0)
    assert first is not None
    second = lw.window_playlist(body, 600.0)
    assert second == first


def test_the_hit_path_does_no_parsing(monkeypatch):
    """A hit must not call `_split` at all — that IS the saving."""
    body = _long_body()
    lw.window_playlist(body, 600.0)  # warm

    calls = []
    real = lw._split

    def counting(text):
        calls.append(text)
        return real(text)

    monkeypatch.setattr(lw, "_split", counting)
    lw.window_playlist(body, 600.0)
    assert calls == [], "a content-identical body must not be re-split"


def test_changed_body_content_never_serves_the_stored_window():
    """NEGATIVE ARM 1: a rotated signature rewrites the body -> fresh answer."""
    body = _long_body()
    original = lw.window_playlist(body, 600.0)
    assert original is not None

    # Same segment count, different bytes (the token rotated).
    rotated = _long_body(suffix="?token=abc123")
    fresh = lw.window_playlist(rotated, 600.0)
    assert fresh is not None
    assert fresh != original, "different body bytes must NOT reuse the cached window"
    assert "token=abc123" in fresh[0]
    assert "token=abc123" not in original[0]


def test_different_position_never_serves_the_stored_window():
    """NEGATIVE ARM 2: a seek must land on a different window."""
    body = _long_body()
    at_600 = lw.window_playlist(body, 600.0)
    at_6000 = lw.window_playlist(body, 6000.0)
    assert at_600 is not None and at_6000 is not None
    assert at_600[1] != at_6000[1], "different positions must give different starts"
    assert at_600[0] != at_6000[0]


def test_window_sec_and_max_segments_are_part_of_the_key():
    """The shape knobs can change the answer, so they are in the key."""
    body = _long_body()
    default = lw.window_playlist(body, 600.0)
    wide = lw.window_playlist(body, 600.0, window_sec=600.0, max_segments=100)
    assert default is not None and wide is not None
    assert wide[0] != default[0]
    assert wide[0].count("#EXTINF:") > default[0].count("#EXTINF:")


def test_a_long_playlist_window_is_much_faster_on_a_repeat_serve():
    """The measured saving, as a regression guard (not a micro-benchmark)."""
    body = _long_body(segments=20_000)
    lw._WINDOW_CACHE.clear()

    start = time.perf_counter()
    lw.window_playlist(body, 600.0)
    miss_ms = (time.perf_counter() - start) * 1000.0

    start = time.perf_counter()
    for _ in range(20):
        lw.window_playlist(body, 600.0)
    hit_ms = (time.perf_counter() - start) * 1000.0 / 20

    assert miss_ms > 20.0, f"expected a real parse cost, got {miss_ms:.2f} ms"
    assert hit_ms < miss_ms / 10, (
        f"repeat serve should be >10x cheaper: miss={miss_ms:.2f} ms hit={hit_ms:.2f} ms"
    )


def test_window_body_memo_has_a_negative_arm_on_body_and_position():
    """The proxy's byte-level memo (`window_body`) must miss on either axis."""
    body = _long_body(segments=2_200).encode("utf-8")
    first = lw.window_body(body, 600.0)
    assert first is not None and first[0].startswith(b"#EXTM3U")

    assert lw.window_body(body, 600.0) == first

    # Different POSITION -> different window bytes.
    moved = lw.window_body(body, 6000.0)
    assert moved is not None and moved[0] != first[0]

    # Different BYTES -> must never serve the stored window.
    rotated = _long_body(segments=2_200, suffix="?token=zzz").encode("utf-8")
    fresh = lw.window_body(rotated, 600.0)
    assert fresh is not None
    assert fresh[0] != first[0]
    assert b"token=zzz" in fresh[0] and b"token=zzz" not in first[0]


def test_window_body_memo_caches_the_not_windowed_answer():
    """A short playlist answers None every serve — it must not re-scan to do it."""
    body = _long_body(segments=10).encode("utf-8")
    assert lw.window_body(body, 0.0) is None

    calls = []
    real = lw.window_playlist
    lw.window_playlist = lambda *a, **k: calls.append(a) or real(*a, **k)
    try:
        assert lw.window_body(body, 0.0) is None
    finally:
        lw.window_playlist = real
    assert calls == [], "a negative answer must also be memoised"
