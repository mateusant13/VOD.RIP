"""The first byte of a live segment gets a short budget, later chunks the long one.

Measured 2026-11-05 on this box: a Twitch CDN segment
(``889f5150103c.j.cloudfront.hls.ttvnw.net/v1/segment/...``) delivered 0 B for the
entire 12 s idle budget, so the gate's ``live#1`` arm recorded **10 433 ms** - the
bound, not the product. A player retries a missing fragment; it cannot recover from
one it is still waiting for at the ceiling.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preview.hls import (  # noqa: E402
    _UPSTREAM_FIRST_SEGMENT_BYTE_SEC,
    _UPSTREAM_SEGMENT_DEADLINE_SEC,
    _iter_upstream_bounded,
)


class _StallingResponse:
    """iter_content that stalls before the first chunk, then yields."""

    def __init__(self, stall_sec: float, chunks: tuple[bytes, ...] = ()) -> None:
        self._stall = stall_sec
        self._chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size: int = 0):  # noqa: ARG002 - protocol shape
        time.sleep(self._stall)
        for chunk in self._chunks:
            yield chunk

    def close(self) -> None:
        self.closed = True


class _LateFirstChunk(_StallingResponse):
    """One chunk arrives fast, then the transfer stalls on the next one."""

    def iter_content(self, chunk_size: int = 0):  # noqa: ARG002 - protocol shape
        yield b"first"
        time.sleep(self._stall)
        yield b"late"


def test_first_byte_of_a_live_segment_aborts_on_the_short_budget() -> None:
    resp = _StallingResponse(stall_sec=5.0, chunks=(b"never",))
    started = time.monotonic()
    with pytest.raises(RuntimeError) as excinfo:
        list(
            _iter_upstream_bounded(
                resp,
                _UPSTREAM_SEGMENT_DEADLINE_SEC,
                "https://cdn/segment",
                _UPSTREAM_FIRST_SEGMENT_BYTE_SEC,
            )
        )
    elapsed = time.monotonic() - started

    assert elapsed < 3.5, f"first byte waited {elapsed:.2f}s - the 12 s ceiling was used"
    assert "2.5s" in str(excinfo.value), str(excinfo.value)


def test_a_chunk_after_the_first_gets_the_full_budget() -> None:
    """The short budget is for the first chunk only, or a mid-body stall would
    abort a transfer that is working."""
    resp = _LateFirstChunk(stall_sec=1.5)
    got = list(
        _iter_upstream_bounded(resp, 3.0, "https://cdn/segment", 0.5)
    )
    assert got == [b"first", b"late"]


def test_a_full_stall_with_no_first_budget_still_uses_the_ceiling() -> None:
    """Control: without the short budget the old 12 s semantics are unchanged."""
    resp = _StallingResponse(stall_sec=5.0, chunks=(b"never",))
    started = time.monotonic()
    with pytest.raises(RuntimeError):
        list(_iter_upstream_bounded(resp, 1.0, "https://cdn/segment"))
    assert 0.9 <= time.monotonic() - started < 2.5


def test_without_the_short_budget_the_same_stall_waits_the_ceiling() -> None:
    """The 'before' arm: this is what the production call did, and it is why
    `live#1` recorded 10 433 ms. Same stall, same ceiling, no first-byte budget
    -> the stream simply arrives late instead of aborting."""
    resp = _StallingResponse(stall_sec=5.0, chunks=(b"never",))
    started = time.monotonic()
    got = list(_iter_upstream_bounded(resp, 12.0, "https://cdn/segment"))
    elapsed = time.monotonic() - started
    assert got == [b"never"]
    assert elapsed >= 5.0


def test_the_short_budget_is_inside_the_product_objective() -> None:
    assert 0.5 < _UPSTREAM_FIRST_SEGMENT_BYTE_SEC < 3.0
    assert _UPSTREAM_FIRST_SEGMENT_BYTE_SEC < _UPSTREAM_SEGMENT_DEADLINE_SEC


def test_the_budget_is_measurable_from_the_environment(monkeypatch) -> None:
    """A measurement must be able to run the old semantics against the new one
    in the same tree, or a cold live click that never plays cannot be attributed
    to this budget rather than to the CDN."""
    from services.preview.hls import live_first_byte_budget

    monkeypatch.delenv("VODRIP_PREVIEW_FIRST_BYTE_SEC", raising=False)
    assert live_first_byte_budget() == _UPSTREAM_FIRST_SEGMENT_BYTE_SEC
    monkeypatch.setenv("VODRIP_PREVIEW_FIRST_BYTE_SEC", "0")
    assert live_first_byte_budget() is None
    monkeypatch.setenv("VODRIP_PREVIEW_FIRST_BYTE_SEC", "12")
    assert live_first_byte_budget() == 12.0
    monkeypatch.setenv("VODRIP_PREVIEW_FIRST_BYTE_SEC", "nonsense")
    assert live_first_byte_budget() == _UPSTREAM_FIRST_SEGMENT_BYTE_SEC


def test_a_live_playlist_does_not_spend_the_four_second_ttfb_budget() -> None:
    """The first fetch of a live playlist has no cached/stale rung to fall back
    on, so the 4 s header budget can only turn slowness into a late failure -
    measured 2026-11-05: `GET master.m3u8` at +93 ms, headers never came for
    3.997 s, error, hls.js retried, media at +4090 ms."""
    from services.preview.hls import (
        _UPSTREAM_LIVE_PLAYLIST_TTFB_SEC,
        _UPSTREAM_PLAYLIST_TTFB_SEC,
    )

    assert _UPSTREAM_LIVE_PLAYLIST_TTFB_SEC < _UPSTREAM_PLAYLIST_TTFB_SEC
    assert 0.9 <= _UPSTREAM_LIVE_PLAYLIST_TTFB_SEC <= 2.0
