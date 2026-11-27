"""A Twitch live master fetch that 403s (expired usher token) is re-probed once
with a fresh GQL token and the session's upstream URL swapped, instead of
failing straight into the hls.js fatal-error UI. Media-playlist 403s
(per-resource issue) are NOT retried.

MEASURED 2026-11-27: this module defined zero `test_*` functions. Its checks
ran at import, so `pytest --collect-only` reported "no tests collected" and the
guard never ran in any suite. Now real arms, each driving the production
`_open_upstream_stream` through the real retry path with the network stubbed at
the leaf (the HTTP get and the GQL probe only).
"""
import importlib
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from pathlib import Path

import services.live_capture as _lc
import services.preview.session as _session_mod
from services.preview.proxy import StalePreviewUrls
from services.preview.session import PreviewSession

_MASTER = "https://usher.ttvnw.net/api/channel/hls/gaules.m3u8?token=EXPIRED"
_NEW_MASTER = "https://usher.ttvnw.net/api/channel/hls/gaules.m3u8?token=FRESH"


class _FakeResp:
    def __init__(self, status_code):
        self.status_code = status_code
        self.headers = {}
        self.content = b""
        self.closed = False

    def close(self):
        self.closed = True

    def iter_content(self, *a, **k):
        return iter([])

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _make_session(master_url=_MASTER):
    return PreviewSession(
        session_id="twitch-403-retry",
        vod_url=master_url,
        master_url=master_url,
        entry_url=master_url,
        platform="Twitch",
        http_headers={},
        allowed_hosts={"usher.ttvnw.net"},
        cache_dir=Path("."),
        kind="hls",
        crop_start=0.0,
        crop_end=0.0,
        prefer_height=720,
    )


_MISS = object()  # probe returns nothing (token refresh unavailable)


def _run(calls, probe_result=_MISS):
    """Serve `calls` (one status code per upstream GET) and `probe_result` from
    the GQL probe. Returns (status, session, probe_hits, close_hit)."""
    patchers = []

    try:
        cffi = importlib.import_module("curl_cffi.requests")
        _get_orig = cffi.get
        patchers.append(lambda: setattr(cffi, "get", _get_orig))
        get_target = cffi
    except ImportError:
        cffi = None
        import requests as _req

        _get_orig = _req.get
        patchers.append(lambda: setattr(_req, "get", _get_orig))
        get_target = _req

    probe_orig = _lc.probe_twitch_live_master
    patchers.append(lambda: setattr(_lc, "probe_twitch_live_master", probe_orig))

    # _validate_proxy_url does a live DNS lookup -- skip it so the arm never
    # depends on the network.
    _validate_orig = _session_mod._validate_proxy_url
    patchers.append(
        lambda: setattr(_session_mod, "_validate_proxy_url", _validate_orig)
    )
    _session_mod._validate_proxy_url = lambda url: True

    def _fake_get(url, **kwargs):
        return _FakeResp(calls.pop(0))

    probe_hits = []

    def _fake_probe(login, player_types=None, skip_cache=False):
        probe_hits.append((login, skip_cache))
        if probe_result is _MISS:
            return {
                "url": _NEW_MASTER,
                "headers": {},
                "player_type": "vaft",
                "ad_free": True,
            }
        return probe_result

    get_target.get = _fake_get
    _lc.probe_twitch_live_master = _fake_probe
    try:
        session = _make_session()
        resp = _session_mod._open_upstream_stream(session, session.master_url)
        return resp.status_code, session, probe_hits, getattr(resp, "closed", False)
    finally:
        for undo in reversed(patchers):
            undo()


def test_master_403_reprobes_and_swaps_url():
    status, session, hits, _ = _run([403, 200])
    assert status == 200, f"expected 200 after retry, got {status}"
    assert hits == [("gaules", True)], (
        f"expected exactly one skip_cache probe, got {hits}"
    )
    assert session.master_url == _NEW_MASTER, (
        f"session master not swapped: {session.master_url}"
    )


def test_master_403_without_fresh_token_raises_stale():
    with pytest.raises(StalePreviewUrls):
        _run([403], probe_result=None)


def test_non_403_does_not_probe():
    """The adverse arm: a healthy master must never spend a GQL probe."""
    status, session, hits, _ = _run([200])
    assert status == 200
    assert hits == [], f"a healthy master must not probe, got {hits}"
    assert session.master_url == _MASTER
