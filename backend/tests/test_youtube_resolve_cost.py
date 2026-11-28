"""The live resolve must confirm identity from the answers it already paid for.

MEASURED 2026-11-27, three real `routers.live._live_resolve("youtube", "LofiGirl")`
calls: 16 738 / 13 586 / 17 923 ms per resolve, while the page fetch plus the
InnerTube head cost 2 524+1 117 / 813+155 / 824+165 ms. The gap was a yt-dlp
fallback: InnerTube answered live with `channel="Lofi Girl"`, but the ownership
check wanted the handle `@LofiGirl`, refused it, and paid 13-29 s for yt-dlp to
answer the same video. The page and the player response both carry the uploader
UC id; comparing those is a zero-extra-request identity check.

These arms drive the real `_youtube_live_info_uncached`; only the page fetch and
the InnerTube probe are faked, and both are bounded (no network, no subprocess).
"""
from __future__ import annotations

import pathlib
import sys
import time
from types import SimpleNamespace

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services import live_capture as lc  # noqa: E402
from services import ytdlp_guard  # noqa: E402
from services import youtube_session  # noqa: E402
from services import youtube_innertube  # noqa: E402

VID = "abcdefghijk"
OWNER = "UCSJ4gkVC6NrvII8umztf0Ow"
FOREIGN = "UCfbFx_dj1RXW0lBATXsI43A"
PAGE = (
    b'{"videoId":"' + VID.encode() + b'","browseId":"' + OWNER.encode() + b'"}'
)
INFO = {
    "id": VID,
    "title": "christmas lofi radio",
    "channel": "Lofi Girl",  # display name, not the handle
    "channel_id": OWNER,
    "is_live": True,
    "live_status": "is_live",
    "http_headers": {},
    "formats": [{"protocol": "m3u8", "height": 360, "url": "https://cdn/x.m3u8"}],
}


@pytest.fixture(autouse=True)
def _clean_memo():
    lc.clear_youtube_live_memo()
    yield
    lc.clear_youtube_live_memo()


def _wire_fakes(monkeypatch):
    """Real resolve path; the two network leaves sleep 0.01 s and return data."""
    calls = {"page": 0, "probe": 0}

    def page(url, **_kwargs):
        calls["page"] += 1
        time.sleep(0.01)
        return SimpleNamespace(content=PAGE, text=PAGE.decode())

    def probe(vid):
        calls["probe"] += 1
        time.sleep(0.01)
        return dict(INFO)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("the yt-dlp fallback must not run for a confirmed live head")

    monkeypatch.setattr(lc._LIVE_HTTP, "get", page)
    monkeypatch.setattr(lc, "_yt_live_probe", probe)
    # If the ownership check regresses, the fallback is entered and these fire.
    monkeypatch.setattr(youtube_session, "youtube_session_from_settings", forbidden)
    monkeypatch.setattr(ytdlp_guard, "guarded_youtube_dl", forbidden)
    return calls


def test_display_name_mismatch_does_not_pay_yt_dlp(monkeypatch):
    calls = _wire_fakes(monkeypatch)
    payload = lc.youtube_live_info("LofiGirl")
    assert payload and payload["url"] == "https://cdn/x.m3u8"
    assert payload["videoId"] == VID
    assert calls == {"page": 1, "probe": 1}


def test_warm_leg_reuses_its_probe_when_the_scraped_id_matches(monkeypatch):
    calls = _wire_fakes(monkeypatch)
    first = lc.youtube_live_info("LofiGirl")
    with lc._yt_live_memo_lock:
        lc._yt_live_memo.clear()  # only the answer expires; the remembered id stays
    second = lc.youtube_live_info("LofiGirl")
    assert first == second
    assert calls["probe"] == 2, "one probe per resolve, not one per leg"


def test_player_channel_id_is_kept_from_the_response():
    data = {
        "videoDetails": {"title": "live", "author": "Lofi Girl", "channelId": OWNER},
        "streamingData": {"hlsManifestUrl": "https://cdn/master.m3u8"},
    }
    info = youtube_innertube._info_from_player_data(data, VID, None, "https://cdn/master.m3u8")
    assert info and info["channel_id"] == OWNER
def test_a_foreign_player_id_is_still_refused():
    # Display name differs from the handle AND the player names another channel:
    # the UC-id shortcut must not turn that into an ownership proof.
    foreign = dict(INFO, channel="Lofi Girl", channel_id=FOREIGN)
    assert lc.youtube_payload_owned_by(foreign, "LofiGirl", page_channel_id=OWNER) is False
    # A player response that names nobody stays acceptable, as before.
    anonymous = {k: v for k, v in INFO.items() if k not in ("channel", "channel_id")}
    assert lc.youtube_payload_owned_by(anonymous, "LofiGirl", page_channel_id=OWNER) is True
