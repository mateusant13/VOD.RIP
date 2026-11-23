"""A REFRESH THAT FAILS MUST NOT KILL A PREVIEW THAT ALREADY PLAYS.

Measured 2026-11-22 on this box, through the browser: `GET
/api/preview/hls/<sid>/stream.mp4` answered

    500 {"detail":"YouTube preview unavailable for this video: lanes=ytdlp:ERROR:
         [youtube] EapLPS7AHdk: Esse conteúdo não está disponível. Tente de novo
         mais tarde."}

on a session whose `/api/preview/session/<sid>` body read `kind=progressive`,
`mux_ready=true`, `playlist_ready=true`. The element sat at `readyState=0` for
60 s and the popup painted `start_timeout:playback` — a playable preview turned
into a dead one by a refresh.

The chain: the player aborts its first open-ended read (Chrome does this), the
second request finds `session.entry_url` in `_SPENT_ENTRY_URLS`, the spent-entry
branch refreshes the signed URLs, the refresh raises, and the `except` arm
re-opened upstream — raising the refresh's error and discarding the muxed file
that had been serving bytes a second earlier.

Both refresh arms are pinned here, against the REAL `open_progressive_proxy`
with only the leaves (session store, mux lookup, upstream open) faked:

* the re-open after a failed refresh serves the local file instead of raising;
* an upstream 403 that a refresh cannot fix does the same;
* when no local file exists the error is still raised — this is a fallback, not
  a swallow.

Run from backend/:  python -m pytest tests/test_progressive_refresh_fallback.py -q
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import pytest

from services.preview import proxy as proxy_mod
from services.preview.session import PreviewSession


def _session(**over) -> PreviewSession:
    s = PreviewSession(
        session_id="sessfallback",
        vod_url="https://www.youtube.com/watch?v=EapLPS7AHdk",
        master_url="",
        platform="YouTube",
        kind="progressive",
        entry_url="https://rr1---sn-test.googlevideo.com/videoplayback?expire=1",
    )
    for k, v in over.items():
        setattr(s, k, v)
    return s


def _deps(session: PreviewSession, *, mux_path: Optional[Path], refresh_raises: bool,
          mux_raises: bool = False):
    """ProxyDeps with real values only where this test is not about them."""
    state = {"opened": []}

    def _open_upstream(_session, url, _range, *_a, **_k):
        state["opened"].append(url)
        raise RuntimeError(
            "YouTube preview unavailable for this video: lanes=ytdlp:ERROR: "
            "[youtube] EapLPS7AHdk: Esse conteúdo não está disponível."
        )

    def _refresh(_session, prefer_height=720):
        if refresh_raises:
            raise RuntimeError(
                "YouTube preview unavailable for this video: lanes=ytdlp:ERROR: "
                "[youtube] EapLPS7AHdk: Esse conteúdo não está disponível."
            )

    def _mux_file_if_ready(_session):
        if mux_raises:
            raise RuntimeError("mux lookup exploded")
        return mux_path

    return proxy_mod.ProxyDeps(
        get_session=lambda _sid: session,
        ensure_live_archive=lambda _s: False,
        rebuild_synthetic_resource_map=lambda _s: None,
        current_variant=lambda _s, _u: None,
        is_synthetic_resource_id=lambda _r: False,
        host_allowed=lambda _h, _s: True,
        youtube_refresh_and_remap=lambda _s, _u: None,
        read_cache=lambda _s, _k: None,
        write_cache=lambda *_a, **_k: None,
        active_height=lambda _s: 360,
        entry_needs_mux=lambda _s: False,
        mux_file_if_ready=_mux_file_if_ready,
        ensure_preview_mux=lambda _s, fast=False: (_ for _ in ()).throw(
            AssertionError("must not mux here")
        ),
        best_muxed_variant_url=lambda _s: None,
        recover_progressive_session=lambda _s: False,
        refresh_youtube_preview_urls=_refresh,
        schedule_window_hls_mux=lambda _s: None,
        schedule_window_hls_hd_mux=lambda _s: None,
        open_upstream=_open_upstream,
        hosts_for_url=lambda _url: set(),
        prog_head_splice=lambda _s, _r: None,
    ), state


@pytest.fixture()
def mux_file(tmp_path: Path) -> Path:
    p = tmp_path / "muxed.mp4"
    # 4096 bytes of a real MP4 header is enough for the byte-range reply; the
    # assertion is which RESPONSE KIND comes back, not decodability.
    p.write_bytes(b"\x00\x00\x00\x20ftypmp42isom" + b"\x00" * 4072)
    return p


def _open(monkeypatch, session, deps, *, spent: bool):
    monkeypatch.setattr(proxy_mod, "_entry_is_spent", lambda _url: spent)
    return proxy_mod.open_progressive_proxy(
        session.session_id, "bytes=0-", deps=deps
    )


def test_failed_refresh_serves_the_local_file_without_muxing(monkeypatch, mux_file):
    """RED before the fix: this raised the refresh's error and answered 500.

    `spent=False` so the spent-entry local-first branch cannot answer first and
    the test really takes the failed-reopen arm.
    """
    session = _session()
    deps, state = _deps(session, mux_path=mux_file, refresh_raises=True)

    generate, ctype, headers, status, cleanup = _open(
        monkeypatch, session, deps, spent=False
    )

    assert status == 206, f"expected a ranged local reply, got {status}"
    assert headers.get("Content-Length") == str(mux_file.stat().st_size)
    body = b"".join(bytes(c) for c in generate())
    cleanup()
    assert body.startswith(b"\x00\x00\x00\x20ftypmp42isom"), (
        "the reply must be the muxed file, not an error body"
    )
    assert state["opened"], "the upstream open must be tried before falling back"


def test_spent_entry_serves_local_without_any_network(monkeypatch, mux_file):
    """The second Chrome request: entry already spent, so no open is needed."""
    session = _session()
    deps, state = _deps(session, mux_path=mux_file, refresh_raises=True)

    generate, _ctype, _headers, status, cleanup = _open(
        monkeypatch, session, deps, spent=True
    )

    assert status == 206
    cleanup()
    assert state["opened"] == [], "a spent entry with a local file must not hit upstream"


def test_refresh_error_when_there_is_no_local_file_still_raises(monkeypatch):
    """The fallback must not swallow the failure when nothing local exists."""
    session = _session()
    deps, _ = _deps(session, mux_path=None, refresh_raises=True)

    with pytest.raises(RuntimeError, match="preview unavailable for this video"):
        _open(monkeypatch, session, deps, spent=False)


def test_mux_lookup_failure_is_not_the_failure_that_surfaces(monkeypatch):
    """A throwing mux lookup must not replace the real upstream error."""
    session = _session()
    deps, _ = _deps(session, mux_path=None, refresh_raises=True, mux_raises=True)

    with pytest.raises(RuntimeError, match="preview unavailable for this video"):
        _open(monkeypatch, session, deps, spent=False)


def test_local_fallback_helper_is_honest_about_absence():
    session = _session()
    deps, _ = _deps(session, mux_path=None, refresh_raises=False)
    assert proxy_mod._open_local_mux_if_ready(deps, session, "bytes=0-") is None


# ---------------------------------------------------------------------------
# THE TWO INVARIANTS BEHIND THE 500 (`_mark_entry_spent` + the 403 reopen).
#
# Only the HTTP call is faked (`curl_cffi.requests.get`). The REAL
# `_open_upstream_stream` stays under test, so the spent-marking and the reopen
# decision run for real.
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, status: int):
        self.status_code = status
        self.headers = {"Content-Length": "16", "Content-Type": "video/mp4"}
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture()
def http(monkeypatch):
    """Answer `curl_cffi` GETs from a queue and record the URLs asked for."""
    calls: list[str] = []
    queue: list[int] = []

    def _get(url, **_kw):
        calls.append(url)
        return _FakeResp(queue.pop(0) if queue else 200)

    import curl_cffi.requests as _cffi

    monkeypatch.setattr(_cffi, "get", _get)
    monkeypatch.setattr(proxy_mod, "_validate_proxy_url", lambda _url: True)
    proxy_mod._SPENT_ENTRY_URLS.clear()
    return calls, queue


def _stream(session, deps):
    return proxy_mod._open_upstream_stream(
        session, session.entry_url, "bytes=0-", deps=deps
    )


def test_a_successful_open_does_not_mark_the_url_spent(http):
    """RED before the fix: every 206 poisoned the URL and forced a re-resolve.

    Measured 2026-11-22: the second `stream.mp4` request for the same session
    logged `preview entry URL was spent - refreshed before playback` and paid a
    `force_fresh=True` resolve (1.4-2.4 s) instead of serving bytes.
    """
    calls, queue = http
    session = _session()
    deps, _ = _deps(session, mux_path=None, refresh_raises=False)
    queue.extend([206, 206])

    _stream(session, deps).close()
    assert not proxy_mod._entry_is_spent(session.entry_url), (
        "a URL that ANSWERED bytes was marked spent - the next request pays a resolve"
    )
    _stream(session, deps).close()
    assert calls == [session.entry_url, session.entry_url]


def test_a_refused_open_marks_the_url_spent(http):
    """The control: a real 403 must still be remembered."""
    _calls, queue = http
    session = _session()
    deps, _ = _deps(session, mux_path=None, refresh_raises=False)
    queue.extend([403, 403, 403])

    with pytest.raises((proxy_mod.StalePreviewUrls, proxy_mod.UpstreamPreviewUnavailable)):
        _stream(session, deps)
    assert proxy_mod._entry_is_spent(session.entry_url)


def test_one_403_reopens_the_same_url_before_re_resolving(http, monkeypatch):
    """A single refusal is the CDN's first-attempt answer, not a dead URL.

    Measured 2026-11-22 on one freshly signed googlevideo URL: attempt 1 `403`,
    attempts 2-12 `206`. The re-resolve this used to trigger returned a
    DIFFERENT signature that refused the same way on its own first attempt.
    """
    calls, queue = http
    session = _session()
    deps, _ = _deps(session, mux_path=None, refresh_raises=False)
    refreshed: list[int] = []

    import dataclasses as _dc

    deps = _dc.replace(
        deps, youtube_refresh_and_remap=lambda _s, _u: refreshed.append(1)
    )
    queue.extend([403, 206])

    resp = _stream(session, deps)
    resp.close()
    assert resp.status_code == 206
    assert calls == [session.entry_url, session.entry_url], "the same URL must be reopened"
    assert refreshed == [], "a single 403 must not pay a re-resolve"
