"""A rejected progressive HEAD signature is re-resolved ONCE, then given up.

MEASURED 2026-11-09 on the owner's `gaveta` channel: 3 of the newest 8 YouTube
rows had a session snapshot (the innertube race resolved them) and `ready=False`,
because the head warm fetched a progressive URL that came from a CACHED resolve
whose googlevideo signature had expired:

    INFO prog head warm: ovmyuJhjsRo upstream HTTP 403
    INFO prog head warm: KpkSfVkmZ7Y upstream HTTP 403
    INFO prog head warm: 4GqMGQx8_mk upstream HTTP 403

One attempt, no retry, no cache drop: the row stayed cold for the life of the
cache and the grid showed it as un-warmed. A dead signature is not "this video
has no progressive tier", so the warm now drops every resolve cache layer and
resolves again with ``force_fresh=True`` — exactly once, so a video that genuinely
refuses still fails fast.
"""
from __future__ import annotations

from types import SimpleNamespace

from services.preview import prog_head

_STALE_URL = "https://rr1.googlevideo.com/videoplayback?expire=1&sig=DEAD"
_FRESH_URL = "https://rr4.googlevideo.com/videoplayback?expire=2&sig=LIVE"
_FMT = {"height": 360, "url": _STALE_URL, "tbr": 500.0}


class _Resp:
    def __init__(self, status: int) -> None:
        self.status_code = status
        self.headers = {}

    def close(self) -> None:
        pass

    def iter_content(self, chunk_size: int):
        return iter(())


def _deps(resolve_calls: list, url: str) -> SimpleNamespace:
    def resolve_stream_info(_url, prefer_height=720, *, force_fresh=False, **_kw):
        resolve_calls.append(force_fresh)
        fmt = dict(_FMT, url=_FRESH_URL if force_fresh else _STALE_URL)
        info = {"formats": [fmt], "duration": 600.0}
        return "", {}, "YouTube", [], "progressive", info

    return SimpleNamespace(
        resolve_stream_info=resolve_stream_info,
        progressive_variants=lambda info: list(info.get("formats") or ()),
        pick_variant_by_height=lambda pairs, prefer: pairs[0][1] if pairs else None,
        merge_cookies=lambda headers, _url: {},
        total_from_content_range=lambda value: 0,
        open_upstream=lambda *a, **k: None,
        active_height=lambda session: 360,
    )


def test_a_403_drops_the_resolve_cache_and_retries_once_with_a_fresh_url(monkeypatch):
    resolve_calls: list[bool] = []
    fetched: list[str] = []
    invalidated: list[tuple] = []

    def fake_get(url, **_kw):
        fetched.append(url)
        return _Resp(403)

    monkeypatch.setattr("curl_cffi.requests.get", fake_get)
    monkeypatch.setattr(
        "services.preview.warm._invalidate_youtube_resolve_caches",
        lambda url, height=360: invalidated.append((url, height)),
    )
    monkeypatch.setattr(prog_head, "_prog_head_dir", lambda: __import__("pathlib").Path("."))
    monkeypatch.setattr(prog_head, "_entry_media_identity", lambda url: (0, ""))

    ok = prog_head._youtube_prog_head_warm(
        "https://www.youtube.com/watch?v=LSfGpKm0Fr4",
        "LSfGpKm0Fr4",
        prefer_height=360,
        deps=_deps(resolve_calls, _STALE_URL),
    )

    assert ok is False, "a second 403 must not be reported as a warm"
    assert resolve_calls == [False, True], (
        f"the retry must be ONE forced-fresh resolve, got {resolve_calls}"
    )
    assert fetched == [_STALE_URL, _FRESH_URL], (
        f"the second GET must use the freshly resolved URL, got {fetched}"
    )
    assert len(invalidated) == 1, invalidated


def test_a_404_is_not_a_dead_signature_and_is_not_retried(monkeypatch):
    """The negative arm: only 401/403/410 mean "signature died". A 404 is a fact
    about the resource, and re-resolving it would burn a second extract per pass."""
    resolve_calls: list[bool] = []
    fetched: list[str] = []
    invalidated: list[tuple] = []

    monkeypatch.setattr(
        "curl_cffi.requests.get", lambda url, **_kw: (fetched.append(url), _Resp(404))[1]
    )
    monkeypatch.setattr(
        "services.preview.warm._invalidate_youtube_resolve_caches",
        lambda url, height=360: invalidated.append((url, height)),
    )
    monkeypatch.setattr(prog_head, "_prog_head_dir", lambda: __import__("pathlib").Path("."))
    monkeypatch.setattr(prog_head, "_entry_media_identity", lambda url: (0, ""))

    ok = prog_head._youtube_prog_head_warm(
        "https://www.youtube.com/watch?v=LSfGpKm0Fr4",
        "LSfGpKm0Fr4",
        prefer_height=360,
        deps=_deps(resolve_calls, _STALE_URL),
    )

    assert ok is False
    assert resolve_calls == [False], resolve_calls
    assert fetched == [_STALE_URL], fetched
    assert invalidated == [], invalidated
