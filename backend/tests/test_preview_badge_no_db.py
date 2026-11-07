"""The preview response body must never read the archive DB.

Measured 2026-11-07: the `vod` arm read 3 288 ms to playing and, on the next run,
NO MEDIA for 12 s with the session created and its playlist prewarmed. The four
archive reads in `_preview_session_response` (transcript_available = 2 queries,
has_chat, video_channel_language) sit between the click and `master_url`, and on
a box where an ingest burst holds the DB write lock they can park for the whole
`busy_timeout` (10 s). They are badge data; the badges now come from a 30 s TTL
map filled off the response path.

These tests pin the halves that can silently break:
  1. the builder does not call the archive at all (a re-introduced read goes red);
  2. the map answers, expires, survives a failing warm, and stays bounded.
"""

import time

import pytest

from routers import preview as P
from services.preview import session as S


def _session() -> S.PreviewSession:
    return S.PreviewSession(
        session_id="sid-badge-test",
        vod_url="https://www.twitch.tv/videos/1008539693",
        master_url="https://cdn.example/master.m3u8",
        entry_url="https://cdn.example/master.m3u8",
        platform="twitch",
        kind="hls",
    )


@pytest.fixture(autouse=True)
def _clean_map():
    P._preview_caps.clear()
    yield
    P._preview_caps.clear()


def test_the_response_builder_never_touches_the_archive(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("_preview_session_response read the archive DB")

    monkeypatch.setattr(P, "_preview_archive_capabilities", boom, raising=False)
    monkeypatch.setattr(P, "_preview_channel_language", boom, raising=False)

    resp = P._preview_session_response(_session(), resolve_ms=1.0)

    assert resp.master_url.endswith("/master.m3u8")
    assert (resp.has_transcript, resp.has_chat, resp.channel_language) == (False, False, "")


def test_the_map_answers_what_the_warm_stored(monkeypatch):
    calls = []

    def caps(_s):
        calls.append("caps")
        return True, True

    monkeypatch.setattr(P, "_preview_archive_capabilities", caps, raising=False)
    monkeypatch.setattr(P, "_preview_channel_language", lambda _s: "pt", raising=False)

    sess = _session()
    assert P._preview_badge_fields(sess) == (False, False, "")  # nothing warmed yet
    P._preview_caps_warm(sess)
    assert calls == ["caps"]
    assert P._preview_badge_fields(sess) == (True, True, "pt")


def test_the_map_expires_at_the_ttl():
    sess = _session()
    key = P._preview_caps_key(sess)
    P._preview_caps[key] = (time.monotonic(), True, False, "pt")
    assert P._preview_badge_fields(sess) == (True, False, "pt")

    P._preview_caps[key] = (time.monotonic() - (P._PREVIEW_CAPS_TTL_SEC + 1.0), True, False, "pt")
    assert P._preview_badge_fields(sess) == (False, False, "")


def test_a_warm_failure_is_swallowed_and_leaves_no_entry(monkeypatch):
    def boom(_s):
        raise RuntimeError("archive is locked")

    monkeypatch.setattr(P, "_preview_archive_capabilities", boom, raising=False)

    sess = _session()
    P._preview_caps_warm(sess)  # must not raise
    assert P._preview_caps.get(P._preview_caps_key(sess)) is None


def test_the_map_is_bounded(monkeypatch):
    monkeypatch.setattr(P, "_preview_archive_capabilities", lambda _s: (False, False), raising=False)
    monkeypatch.setattr(P, "_preview_channel_language", lambda _s: "", raising=False)

    for i in range(P._PREVIEW_CAPS_MAX + 5):
        P._preview_caps[("twitch", f"v{i}")] = (time.monotonic(), False, False, "")
    P._preview_caps_warm(_session())  # one insert past the ceiling
    assert len(P._preview_caps) <= P._PREVIEW_CAPS_MAX
