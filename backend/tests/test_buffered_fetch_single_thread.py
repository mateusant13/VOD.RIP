"""One thread per buffered upstream fetch — and the failures it must keep.

The buffered path (`_http_get_bytes` → `_BufferedFetch`) used to spend TWO OS
threads per fetch: `upstream-ttfb` to bound the wait for response headers and
`upstream-read` to bound the body drain. Both stages block on the socket, so
both need a thread that is not the caller's — but they never needed two.
Measured 2026-11-05 against the live Twitch CDN: 2 threads per master playlist,
per media playlist and per 1.6 MB segment, with the open thread alive for
84-263 ms and the drain thread for 0.2-204 ms each time. A preview fetches a
master, a media playlist and then a segment every few seconds, so the extra
thread was paid on the critical path of every one of them.

These tests pin the two properties that made the pair look necessary, on the
one-thread version:

1. headers arrive as soon as the upstream sends them (the caller is told by the
   fetch thread, not by a second spawn), a stalled header still raises
   UpstreamTtfbTimeout at the budget, and the late response is closed by the
   thread that opened it — no reaper thread;
2. a stalled body still raises RuntimeError at the body budget, a truncated body
   is returned as it arrived, and the response is always released.

Every test here asserts the thread census too, so it fails against the
two-thread implementation (RED): the removed thread names must not appear and
exactly one `upstream-fetch*` thread must exist per fetch.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
import services.preview.hls as hls_mod
from services.preview import session as session_mod

PLAYLIST_URL = "http://93.184.216.34/media.m3u8"
SEGMENT_URL = "http://93.184.216.34/seg-1.ts"
BODY = (
    b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n"
    b"#EXTINF:6.000,\nhttp://93.184.216.34/seg-1.ts\n"
)
# Thread names the two-thread implementation created. None of them may appear:
# `upstream-read` was the second thread, `upstream-ttfb*` the first, and the
# reaper existed only to close a response that landed after the caller gave up —
# the fetch thread now owns that response and closes it itself.
RETIRED_NAMES = ("upstream-read", "upstream-ttfb", "upstream-ttfb-hedge", "upstream-ttfb-reap")


class _Recorder:
    """Records the name of every thread started inside the block."""

    def __init__(self, monkeypatch):
        self.names: list[str] = []
        real_start = threading.Thread.start

        def _start(thread, _real=real_start):  # noqa: ANN001 - threading internals
            self.names.append(thread.name)
            _real(thread)

        monkeypatch.setattr(threading.Thread, "start", _start)

    def by_prefix(self, prefix: str) -> list[str]:
        return [n for n in self.names if n.startswith(prefix)]

    def assert_single_fetch_thread(self) -> None:
        retired = [n for n in self.names if n in RETIRED_NAMES]
        assert not retired, f"the per-fetch thread pair was not removed: {retired}"
        fetch = self.by_prefix("upstream-fetch")
        assert len(fetch) == 1, f"one thread per buffered fetch, got {fetch}"


class _FakeResp:
    def __init__(self, chunks, stall: bool = False, headers: dict | None = None):
        self.headers = headers or {"Content-Type": "application/vnd.apple.mpegurl"}
        self.status_code = 200
        self._chunks = list(chunks)
        self._stall = stall
        self._unblock = threading.Event()
        self.closed = False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=None):
        if self._stall:
            self._unblock.wait(30)
            return
        yield from self._chunks

    def close(self):
        self.closed = True
        self._unblock.set()


class _FakePool:
    def __init__(self, resp=None, open_gate: threading.Event | None = None, late=None):
        self.resp = resp
        self.late = late
        self.open_gate = open_gate
        self.calls = 0

    def get(self, url, **kw):
        self.calls += 1
        if self.open_gate is not None:
            self.open_gate.wait(30)
            if self.late is not None:
                return self.late
        return self.resp


def _mk_session(sid: str) -> session_mod.PreviewSession:
    return session_mod.PreviewSession(
        session_id=sid,
        vod_url=PLAYLIST_URL,
        master_url=PLAYLIST_URL,
        entry_url=PLAYLIST_URL,
        platform="Twitch",
        http_headers={},
        allowed_hosts={"93.184.216.34"},
        cache_dir=Path("/tmp/preview-thread-test-" + sid),
        kind="hls",
        crop_start=0.0,
        crop_end=3600.0,
    )


def _wait_closed(resp: _FakeResp, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not resp.closed and time.monotonic() < deadline:
        time.sleep(0.01)


def test_a_healthy_buffered_fetch_costs_one_thread(monkeypatch) -> None:
    """One thread; headers reported at once; a truncated body passes through."""
    pool = _FakePool(
        # Content-Length promises more than iter_content will deliver: a
        # truncated upstream body is returned as it arrived, never padded and
        # never raised (the proxy decides what a short body means).
        _FakeResp([BODY, b"tail"], headers={
            "Content-Type": "application/vnd.apple.mpegurl",
            "Content-Length": "4096",
        })
    )
    monkeypatch.setattr(hls_mod, "_get_upstream_session", lambda: pool)
    rec = _Recorder(monkeypatch)
    timing: dict = {}

    data, ctype, headers, status = hls_mod._http_get_bytes(
        _mk_session("one-thread"), PLAYLIST_URL, timing=timing
    )

    rec.assert_single_fetch_thread()
    assert data == BODY + b"tail", data
    assert status == 200
    assert ctype == "application/vnd.apple.mpegurl"
    assert headers["Content-Length"] == "4096", "the upstream header travels with the body"
    assert timing["ttfb_ms"] >= 0.0 and timing["body_ms"] >= 0.0
    assert pool.calls == 1
    assert pool.resp.closed, "a drained response is closed"


def test_a_stalled_body_costs_one_thread_and_aborts_at_budget(monkeypatch) -> None:
    """A 0 B/s body still raises at the deadline, with the abort thread only."""
    monkeypatch.setattr(hls_mod, "_UPSTREAM_PLAYLIST_DEADLINE_SEC", 0.6)
    resp = _FakeResp([], stall=True)
    monkeypatch.setattr(hls_mod, "_get_upstream_session", lambda: _FakePool(resp))
    rec = _Recorder(monkeypatch)

    start = time.monotonic()
    with pytest.raises(RuntimeError, match="stalled/timed out"):
        hls_mod._http_get_bytes(_mk_session("stalled-body"), PLAYLIST_URL)
    elapsed = time.monotonic() - start

    rec.assert_single_fetch_thread()
    assert elapsed < 5.0, f"stall aborted too slowly: {elapsed:.1f}s"
    _wait_closed(resp)
    assert resp.closed, "an aborted response must be closed by the cleanup thread"


def test_a_stalled_header_aborts_at_budget_and_the_late_response_is_closed(monkeypatch) -> None:
    """The header bound survives, and the late response is reaped by its owner."""
    monkeypatch.setattr(hls_mod, "_UPSTREAM_SEGMENT_TTFB_SEC", 0.2)
    gate = threading.Event()
    late = _FakeResp([BODY])
    pool = _FakePool(open_gate=gate, late=late)
    monkeypatch.setattr(hls_mod, "_get_upstream_session", lambda: pool)
    rec = _Recorder(monkeypatch)

    try:
        with pytest.raises(hls_mod.UpstreamTtfbTimeout) as excinfo:
            hls_mod._http_get_bytes(_mk_session("stalled-header"), SEGMENT_URL)
        assert "within 0.2s" in str(excinfo.value), str(excinfo.value)
        rec.assert_single_fetch_thread()
        assert pool.calls == 1
    finally:
        gate.set()
    _wait_closed(late)
    assert late.closed, "the fetch thread that opened late must close its own response"


class _HedgedWinnerResp:
    """Yields half its body, releases the stalled first attempt, then finishes.

    That ordering is the whole point: the LOSER of the hedge race lands while
    the winner is still draining. Before this change a loser kept its response
    in a list for a closing thread; the merged fetch has the loser close its own
    response, and the drain it must NOT end belongs to the winner.
    """

    def __init__(self, gate: threading.Event, loser_landed: threading.Event):
        self.headers = {"Content-Type": "application/vnd.apple.mpegurl"}
        self.status_code = 200
        self.closed = False
        self._gate = gate
        self._loser_landed = loser_landed

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=None):
        yield b"first-half\n"
        self._gate.set()
        self._loser_landed.wait(5)
        yield b"second-half\n"

    def close(self):
        self.closed = True


class _HedgedLoserResp:
    def __init__(self, landed: threading.Event):
        self.headers = {}
        self.status_code = 200
        self.closed = False
        self._landed = landed

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=None):
        raise AssertionError("the losing attempt must never be drained")
        yield b""  # pragma: no cover - generator contract

    def close(self):
        self.closed = True
        self._landed.set()


def test_a_hedge_loser_cannot_end_the_winners_drain(monkeypatch) -> None:
    """The winner's body is whole, and the loser lands mid-drain."""
    monkeypatch.setattr(hls_mod, "_PLAYLIST_HEDGE_SEC", 0.05)
    monkeypatch.setattr(hls_mod, "_UPSTREAM_PLAYLIST_TTFB_SEC", 5.0)
    monkeypatch.setattr(hls_mod, "_UPSTREAM_PLAYLIST_DEADLINE_SEC", 5.0)
    gate = threading.Event()
    loser_landed = threading.Event()
    winner = _HedgedWinnerResp(gate, loser_landed)
    loser = _HedgedLoserResp(loser_landed)

    class _HedgingPool:
        def __init__(self):
            self.calls = 0

        def get(self, url, **kw):
            self.calls += 1
            if self.calls == 1:
                gate.wait(30)          # the stalled connection
                return loser
            return winner              # the hedged attempt

    pool = _HedgingPool()
    monkeypatch.setattr(hls_mod, "_get_upstream_session", lambda: pool)
    rec = _Recorder(monkeypatch)

    data, _ctype, _headers, status = hls_mod._http_get_bytes(
        _mk_session("hedged"), PLAYLIST_URL
    )

    assert data == b"first-half\nsecond-half\n", data
    assert status == 200
    assert pool.calls == 2, "the hedge must be the second attempt"
    assert loser.closed, "the losing attempt's response is closed by its own thread"
    assert winner.closed, "the winner's response is closed after its drain"
    retired = [n for n in rec.names if n in RETIRED_NAMES]
    assert not retired, f"the per-fetch thread pair was not removed: {retired}"
    assert len(rec.by_prefix("upstream-fetch")) == 2, rec.names


class _RaisingBodyResp:
    """Headers fine, body dies mid-stream (a reset connection)."""

    def __init__(self):
        self.headers = {"Content-Type": "video/mp2t"}
        self.status_code = 200
        self.closed = False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=None):
        yield b"partial"
        raise ConnectionResetError("upstream reset mid-body")

    def close(self):
        self.closed = True


class _RaisingPool:
    def __init__(self, exc: BaseException):
        self.exc = exc
        self.calls = 0

    def get(self, url, **kw):
        self.calls += 1
        raise self.exc


def test_a_raising_upstream_reaches_the_caller_from_one_thread(monkeypatch) -> None:
    """An open that raises, and a body that raises, still surface on the caller.

    The two-thread version re-raised the drain thread's exception through the
    queue; the one-thread version returns it from the fetch thread and the
    caller raises the same object. Neither may swallow it or leave the response
    open: the proxy decides how to answer, so the type and message must survive.
    """
    # (a) the open itself raises
    pool = _RaisingPool(ConnectionRefusedError("upstream refused"))
    monkeypatch.setattr(hls_mod, "_get_upstream_session", lambda: pool)
    rec = _Recorder(monkeypatch)
    with pytest.raises(ConnectionRefusedError, match="upstream refused"):
        hls_mod._http_get_bytes(_mk_session("raising-open"), PLAYLIST_URL)
    rec.assert_single_fetch_thread()
    assert pool.calls == 1

    # (b) the body raises after a first chunk
    resp = _RaisingBodyResp()
    monkeypatch.setattr(hls_mod, "_get_upstream_session", lambda: _FakePool(resp))
    rec = _Recorder(monkeypatch)
    with pytest.raises(ConnectionResetError, match="reset mid-body"):
        hls_mod._http_get_bytes(_mk_session("raising-body"), SEGMENT_URL)
    rec.assert_single_fetch_thread()
    _wait_closed(resp)
    assert resp.closed, "a body that raised still releases its response"
