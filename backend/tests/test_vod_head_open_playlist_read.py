"""The READ side of the VOD head playlist: one gate, both directions.

`_store_playlist(..., allow_open=True)` deliberately keeps a Twitch media
playlist that has NO `#EXT-X-ENDLIST` (Twitch serves a COMPLETED VOD in DVR
shape). `lookup_playlist` used to refuse exactly those bodies with its own
ENDLIST test, so every Twitch open missed the head and paid the CDN round trip
again: MEASURED 2026-11-26 on `twitch_2941449673`, stored body 2 498 B / no
ENDLIST, upstream fetch p50 390 ms / max 562 ms, `_rewrite_playlist` on the
stored text 0.40 ms p50.

Both sides now ask `vod_head._playlist_servable`, so the bound is ONE number:

  a_reader_serves_the_open_body_its_writer_stored
      -> a fresh open body is rewritten and returned (was: None).
  an_open_body_past_the_serve_window_is_not_served
      -> the same body re-stamped past `_VOD_HEAD_OPEN_PLAYLIST_MAX_AGE_SEC`
         still inside the 24 h byte TTL answers None, so the refusal is the open
         gate and not the TTL. This is the stale-frozen-window hazard the old
         wholesale ENDLIST test covered.
  a_complete_body_keeps_the_full_head_ttl
      -> ENDLIST bodies are untouched by the new bound.
"""

from __future__ import annotations

import os
import time

import pytest

from services.preview import vod_head as V
from services.preview import warm_refresher as R
from services.preview.state_model import PreviewSession

_PLATFORM = "Twitch"
_VID = "2941449673"
_MEDIA_URL = (
    "https://d1m7jfoe9zdc1j.cloudfront.net/dccf9e9054b5f3c21078_lubu_319591114998"
    "_1795712244/160p30/index-dvr.m3u8"
)

# What Twitch really serves for a COMPLETED VOD: DVR shape, no ENDLIST.
_OPEN_BODY = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n"
    "#EXT-X-PLAYLIST-TYPE:EVENT\n#EXT-X-MEDIA-SEQUENCE:0\n"
    '#EXT-X-MAP:URI="init-0.mp4"\n'
    "#EXTINF:10.000,\n0.mp4\n"
    "#EXTINF:10.000,\n1.mp4\n"
)
_COMPLETE_BODY = _OPEN_BODY + "#EXT-X-ENDLIST\n"


@pytest.fixture()
def head_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(V, "_vod_head_dir", lambda: tmp_path)
    return tmp_path


def _session() -> PreviewSession:
    return PreviewSession(
        session_id="open-playlist-test",
        vod_url=f"https://www.twitch.tv/videos/{_VID}",
        master_url="",
        entry_url=f"https://www.twitch.tv/videos/{_VID}",
        platform=_PLATFORM,
    )


def _stamp(path, age_sec: float) -> None:
    ts = time.time() - age_sec
    os.utime(path, (ts, ts))


def _stored_path(head_dir):
    files = [p for p in head_dir.iterdir() if "_pl_" in p.name and p.suffix == ".m3u8"]
    assert len(files) == 1, f"expected one stored playlist, got {files}"
    return files[0]


def test_the_open_playlist_bound_is_the_refresher_recapture_window():
    """A bound nobody else re-captures by would be a frozen window forever."""
    assert V._VOD_HEAD_OPEN_PLAYLIST_MAX_AGE_SEC == R.HEAD_REFRESH_AFTER_SEC


def test_a_reader_serves_the_open_body_its_writer_stored(head_dir):
    session = _session()
    assert V._store_playlist(_PLATFORM, _VID, _MEDIA_URL, _OPEN_BODY, allow_open=True)
    assert V.lookup_playlist(session, _MEDIA_URL) is not None, (
        "the writer stored this body as a completed VOD's playlist; refusing it "
        "on read is what cost every warm Twitch open a CDN round trip"
    )


def test_the_served_body_is_the_session_rewrite_not_the_raw_text(head_dir):
    session = _session()
    assert V._store_playlist(_PLATFORM, _VID, _MEDIA_URL, _OPEN_BODY, allow_open=True)
    body = V.lookup_playlist(session, _MEDIA_URL)
    assert body is not None
    text = body.decode("utf-8")
    assert text.lstrip().startswith("#EXTM3U")
    assert "0.mp4" not in text, "segment URIs must be rewritten to local resource ids"
    assert f"/api/preview/hls/{session.session_id}/resource?id=" in text
    assert session.resource_map, "the rewrite must mint resource ids for this session"


def test_an_open_body_past_the_serve_window_is_not_served(head_dir):
    session = _session()
    assert V._store_playlist(_PLATFORM, _VID, _MEDIA_URL, _OPEN_BODY, allow_open=True)
    path = _stored_path(head_dir)
    # Inside the 24 h byte TTL, past the open window: only the open gate can
    # refuse here, so the arm is attributable.
    age = V._VOD_HEAD_OPEN_PLAYLIST_MAX_AGE_SEC + 60.0
    assert age < V._VOD_HEAD_PLAYLIST_TTL_SEC
    _stamp(path, age)
    assert V.lookup_playlist(session, _MEDIA_URL) is None, (
        "a frozen DVR window older than the refresher's re-capture window may "
        "hide seconds added since capture; go upstream instead"
    )


def test_a_complete_body_keeps_the_full_head_ttl(head_dir):
    session = _session()
    assert V._store_playlist(_PLATFORM, _VID, _MEDIA_URL, _COMPLETE_BODY)
    path = _stored_path(head_dir)
    _stamp(path, V._VOD_HEAD_OPEN_PLAYLIST_MAX_AGE_SEC + 60.0)
    assert V.lookup_playlist(session, _MEDIA_URL) is not None, (
        "an ENDLIST body cannot go stale; the open bound must not touch it"
    )
    _stamp(path, V._VOD_HEAD_PLAYLIST_TTL_SEC + 60.0)
    assert V.lookup_playlist(session, _MEDIA_URL) is None


def test_the_open_gate_is_one_function_for_both_sides():
    """Writer refusal and reader refusal are the same predicate, not two tests."""
    assert V._playlist_servable(_OPEN_BODY, 0.0, open_certified=False) is False
    assert V._playlist_servable(_OPEN_BODY, 0.0, open_certified=True) is True
    assert V._playlist_servable(
        _OPEN_BODY, V._VOD_HEAD_OPEN_PLAYLIST_MAX_AGE_SEC + 1.0, open_certified=True
    ) is False
    assert V._playlist_servable(_COMPLETE_BODY, 0.0, open_certified=False) is True


def test_a_warm_page_entry_does_not_infer_growing_from_an_open_head_body(monkeypatch):
    """The sibling: the head body is the WRITER's verdict, not a new one.

    `session._apply_growing_vod_duration` used to derive `growing_vod` from the
    served text's ENDLIST tag. Now that a completed Twitch VOD's DVR-shaped body
    is actually served, that derivation would flip every finished Twitch VOD into
    live knobs (`playlist_ttl_sec = 2.0`, `liveSyncDuration: 3`). Only the RAW
    upstream branch may answer "still recording".
    """
    from types import SimpleNamespace

    from services.preview import session as S

    monkeypatch.setattr(
        V, "warmed_media_playlist", lambda url, platform="": (_MEDIA_URL, 0)
    )
    monkeypatch.setattr(V, "lookup_playlist", lambda session, url: _OPEN_BODY.encode())

    session = SimpleNamespace(
        kind="hls",
        platform=_PLATFORM,
        dash_window_hls=False,
        entry_url=f"https://www.twitch.tv/videos/{_VID}",
        vod_url=f"https://www.twitch.tv/videos/{_VID}",
        growing_vod=False,
        playlist_ttl_sec=0.0,
        vod_duration=0.0,
        crop_start=0.0,
        crop_end=3600.0,
        resource_map={},
    )
    S._apply_growing_vod_duration(session)

    assert session.growing_vod is False, (
        "the writer certified this body as a completed VOD; the reader must not "
        "re-derive a broadcast from its DVR shape"
    )
    assert session.playlist_ttl_sec == 30.0
    assert session.vod_duration == 20.0
