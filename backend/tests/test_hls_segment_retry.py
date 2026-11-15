"""Per-segment HLS retry: transient failures retried, user-cancel not.

Deterministic: patches requests.get, no network.
"""

import threading

import pytest

from services import ytdlp_hls
from services.ytdlp_ffmpeg import CancelledError, PausedError


class _FakeResp:
    def __init__(self, status=200, body=b"x" * 2048):
        self._status = status
        self._body = body
        self.closed = False

    @property
    def status_code(self):
        return self._status

    def raise_for_status(self):
        if self._status >= 400:
            raise ytdlp_hls.requests.HTTPError(f"HTTP {self._status}")

    def iter_content(self, chunk_size):
        yield self._body

    def close(self):
        self.closed = True


def _patch_requests(monkeypatch, outcomes):
    """outcomes: list of _FakeResp | Exception; last entry repeats."""
    calls = {"n": 0}

    def get(url, **kwargs):
        i = min(calls["n"], len(outcomes) - 1)
        calls["n"] += 1
        out = outcomes[i]
        if isinstance(out, Exception):
            raise out
        return out

    # THE REAL SEAM. `_download_one_segment` fetches through `_SEGMENT_HTTP`
    # (a requests.Session with its own pool), not through `requests.get`, so
    # patching the module-level `get` intercepted NOTHING: every case below
    # resolved `cdn.invalid` for real and paid `_SEGMENT_RETRIES` of TLS.
    # Measured 2026-11-01 at HEAD~1: 4 failed, all with
    # `NameResolutionError(host='cdn.invalid')` and 3 attempts - the red was
    # the test's own, not the retry policy's.
    monkeypatch.setattr(ytdlp_hls._SEGMENT_HTTP, "get", get)
    return calls


def _run_segment(tmp_path, monkeypatch, outcomes):
    calls = _patch_requests(monkeypatch, outcomes)
    path = ytdlp_hls._download_one_segment(
        7, {"url": "https://cdn.invalid/seg7.ts"}, {},
        str(tmp_path), None, None,
    )
    return calls, path


def test_segment_retries_transient_500_then_succeeds(tmp_path, monkeypatch):
    calls, path = _run_segment(
        tmp_path, monkeypatch,
        [_FakeResp(status=500), _FakeResp(status=200)],
    )
    assert calls["n"] == 2
    assert path.endswith("00007.ts")
    assert open(path, "rb").read() == b"x" * 2048


def test_segment_gives_up_after_max_attempts(tmp_path, monkeypatch):
    calls = _patch_requests(monkeypatch, [_FakeResp(status=503)])
    with pytest.raises(RuntimeError, match="after 3 attempts"):
        ytdlp_hls._download_one_segment(
            0, {"url": "https://cdn.invalid/s.ts"}, {}, str(tmp_path), None, None,
        )
    assert calls["n"] == ytdlp_hls._SEGMENT_RETRIES


def test_cancel_is_not_retried(tmp_path, monkeypatch):
    calls = _patch_requests(monkeypatch, [CancelledError("stop")])
    with pytest.raises(CancelledError):
        ytdlp_hls._download_one_segment(
            0, {"url": "https://cdn.invalid/s.ts"}, {}, str(tmp_path), None, None,
        )
    assert calls["n"] == 1


def test_pause_is_not_retried(tmp_path, monkeypatch):
    calls = _patch_requests(monkeypatch, [PausedError("pause")])
    with pytest.raises(PausedError):
        ytdlp_hls._download_one_segment(
            0, {"url": "https://cdn.invalid/s.ts"}, {}, str(tmp_path), None, None,
        )
    assert calls["n"] == 1


@pytest.mark.parametrize("status", sorted(ytdlp_hls._SEGMENT_TERMINAL_STATUSES))
def test_terminal_status_is_not_retried(tmp_path, monkeypatch, status):
    """A 404/410/… answers the same on attempt 2 and 3, so the backoff is pure wait.

    MEASURED 2026-11-15 against production.assets.clips.twitchcdn.net: the old
    policy made 3 requests and burned 6 766 ms (1 s + 2 s backoff) on a 404 the
    first response already carried. One attempt must be enough.
    """
    calls = _patch_requests(monkeypatch, [_FakeResp(status=status)])
    with pytest.raises(ytdlp_hls.SegmentTerminalError):
        ytdlp_hls._download_one_segment(
            0, {"url": "https://cdn.invalid/s.ts"}, {}, str(tmp_path), None, None,
        )
    assert calls["n"] == 1


def test_403_stays_retryable_because_segment_urls_expire(tmp_path, monkeypatch):
    """403 is NOT terminal: a long VOD's signed segment URL ages out mid-download.

    Treating it as terminal would turn a 6 s wait into a permanently failed job.
    """
    assert 403 not in ytdlp_hls._SEGMENT_TERMINAL_STATUSES
    calls = _patch_requests(monkeypatch, [_FakeResp(status=403)])
    with pytest.raises(RuntimeError, match="after 3 attempts"):
        ytdlp_hls._download_one_segment(
            0, {"url": "https://cdn.invalid/s.ts"}, {}, str(tmp_path), None, None,
        )
    assert calls["n"] == ytdlp_hls._SEGMENT_RETRIES


def test_segment_resume_does_not_refetch_bytes_on_disk(tmp_path, monkeypatch):
    """A half-written segment resumes at its byte offset, not from zero."""
    body = b"y" * 6000
    seg_dir = tmp_path
    # The resume source is the ``.part`` file, not the finished name.
    (seg_dir / "00123.ts.part").write_bytes(body[:4000])

    seen = {}

    class _RangeResp(_FakeResp):
        def __init__(self, status, payload):
            super().__init__(status=status, body=payload)
            self.headers = {
                "content-range": f"bytes 4000-{len(body) - 1}/{len(body)}",
            }

    def get(url, **kwargs):
        seen["range"] = kwargs.get("headers", {}).get("Range")
        return _RangeResp(206, body[4000:])

    monkeypatch.setattr(ytdlp_hls._SEGMENT_HTTP, "get", get)
    out = ytdlp_hls._download_one_segment(
        123, {"url": "https://cdn.invalid/s.ts"}, {}, str(seg_dir), None, None,
    )
    assert seen["range"] == "bytes=4000-", f"expected resume, got {seen['range']!r}"
    assert open(out, "rb").read() == body


def test_parallel_span_keeps_worker_bytes_after_a_failure(tmp_path, monkeypatch):
    """One flaky worker must not delete the other workers' finished bytes.

    The parallel googlevideo path used ``mkdtemp`` per call, so a 3-of-4
    failure threw away everything the other three had fetched and the retry
    paid for the whole span again. The workspace is deterministic and only
    reaped on success; each worker file resumes from its own ``.span`` marker.
    """
    total = 8 * 1024 * 1024
    body = bytes((i * 5 + 11) % 251 for i in range(total))
    src = tmp_path / "src.bin"
    src.write_bytes(body)
    failed = {"once": True}

    def fake_span(url, span, headers, dest, cancel, *, ceiling=None):
        lo, hi = span
        with open(dest, "wb") as fh:
            fh.write(body[lo:hi + 1])
        with open(dest + ".span", "w", encoding="utf-8") as fh:
            fh.write(f"{lo}-{hi}")
        if failed["once"] and lo >= total // 4 * 2:
            failed["once"] = False
            raise ytdlp_hls.requests.RequestException("cdn blip")

    monkeypatch.setattr(ytdlp_hls, "_fetch_googlevideo_span_resilient", fake_span)
    dest = str(tmp_path / "par.bin")
    par_dir = f"{dest}.par-0-{total - 1}"

    with pytest.raises(ytdlp_hls.requests.RequestException):
        ytdlp_hls._fetch_googlevideo_range(
            "https://gv.invalid/v", (0, total - 1), {}, dest, None, max_workers=4)
    import os as _os
    survivors = _os.listdir(par_dir) if _os.path.isdir(par_dir) else []
    kept = sum(_os.path.getsize(_os.path.join(par_dir, n)) for n in survivors)
    assert len(survivors) >= 2, f"finished workers lost their bytes: {survivors}"
    assert kept > 0

    ytdlp_hls._fetch_googlevideo_range(
        "https://gv.invalid/v", (0, total - 1), {}, dest, None, max_workers=4)
    assert open(dest, "rb").read() == body, "resumed span must be byte-identical"
    assert not _os.path.isdir(par_dir), "workspace must be reaped on success"
