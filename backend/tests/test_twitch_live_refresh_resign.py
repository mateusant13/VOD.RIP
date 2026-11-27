"""A LIVE Twitch preview 403 must re-sign against the LIVE usher, same kind out.

MEASURED defect this file pins (`tmp/vodrip-devall-api.log` 2026-11-19T03:29:21Z,
a cellbit LIVE session)::

    services.preview.hls: Twitch preview URL refresh failed:
    Not a Twitch VOD URL or id: https://usher.ttvnw.net/api/channel/hls/cellbit.m3u8?...

The 403 recovery handed the LIVE usher master to `get_vod_playback_sync`, which
refuses anything that is not a VOD, so the refresh answered None and the caller
raised `StalePreviewUrls` — the player sat on an expired signature instead of
being re-signed.

Every arm below drives the REAL `_twitch_refresh_and_remap`. Only leaves are
patched: the live usher builder (`_twitch_master_for_player_type`), the VOD
playback resolve (`get_vod_playback_sync`) and the HTTP fetch that returns the
fresh master body. The live login parse, the variant parse, the transplant and
the resource-id remap all run for real.
"""

from __future__ import annotations

from urllib.parse import urlparse

import pytest

from services.preview import hls
from services.preview.playlist import _resource_id
from services.preview.session import PreviewSession, _apply_live_preview_master

SID = "a1b2c3d4e5f60718"

OLD_USHER = "https://usher.ttvnw.net/api/channel/hls/cellbit.m3u8?sig=OLD&token=OLD"
FRESH_USHER = "https://usher.ttvnw.net/api/channel/hls/cellbit.m3u8?sig=NEW&token=NEW"

OLD_HOST = "video-weaver.ams02.hls.ttvnw.net"
NEW_HOST = "video-weaver.fra05.hls.ttvnw.net"
OLD_720 = f"https://{OLD_HOST}/v1/playlist/OLD720.m3u8?token=old"
OLD_360 = f"https://{OLD_HOST}/v1/playlist/OLD360.m3u8?token=old"
FRESH_SOURCE = f"https://{NEW_HOST}/v1/playlist/NEWSOURCE.m3u8?token=new"
FRESH_720 = f"https://{NEW_HOST}/v1/playlist/NEW720.m3u8?token=new"
FRESH_360 = f"https://{NEW_HOST}/v1/playlist/NEW360.m3u8?token=new"
OLD_SEGMENT = f"https://{OLD_HOST}/v1/segment/OLDseg.ts?token=old"

FRESH_MASTER_TEXT = (
    "#EXTM3U\n"
    "#EXT-X-TWITCH-ELAPSED-SECS:12.0\n"
    '#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=6000000,RESOLUTION=1920x1080,'
    'CODECS="avc1.4D402A,mp4a.40.2"\n'
    f"{FRESH_SOURCE}\n"
    '#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=3000000,RESOLUTION=1280x720,'
    'CODECS="avc1.4D401F,mp4a.40.2"\n'
    f"{FRESH_720}\n"
    '#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=1000000,RESOLUTION=640x360,'
    'CODECS="avc1.4D401E,mp4a.40.2"\n'
    f"{FRESH_360}\n"
)


def _live_session(**over) -> PreviewSession:
    """A live Twitch session shaped like `create_live_session` leaves it.

    The synthetic master is built by the SAME builder the live create uses, so
    the resource ids the player holds are really minted here.
    """
    kwargs = dict(
        session_id=SID,
        vod_url=OLD_USHER,
        master_url=OLD_USHER,
        entry_url=OLD_720,
        platform="Twitch",
        http_headers={"Referer": "https://www.twitch.tv/"},
        allowed_hosts={"usher.ttvnw.net", OLD_HOST},
        is_live=True,
        prefer_height=720,
    )
    kwargs.update(over)
    session = PreviewSession(**kwargs)
    if kwargs.get("custom_master", True):
        _apply_live_preview_master(
            session,
            OLD_720,
            None,
            720,
            [
                {"height": 720, "url": OLD_720, "muxed": True},
                {"height": 360, "url": OLD_360, "muxed": True},
            ],
        )
    return session


@pytest.fixture()
def leaves(monkeypatch):
    """Patch only the leaves; record every call."""
    import services.live_capture as live_capture
    import services.twitch_gql_service as gql

    calls = {"live": [], "vod": [], "fetch": []}

    def fake_master(login, player_type):
        calls["live"].append((login, player_type))
        return {"url": FRESH_USHER, "player_type": player_type}

    def fake_vod(vod_url, **kwargs):
        calls["vod"].append((vod_url, kwargs))
        raise AssertionError("a LIVE session must never resolve a VOD playback")

    def fake_get(session, url, *args, **kwargs):
        calls["fetch"].append((url, kwargs))
        return FRESH_MASTER_TEXT.encode(), "application/vnd.apple.mpegurl", {}, 200

    monkeypatch.setattr(live_capture, "_twitch_master_for_player_type", fake_master)
    monkeypatch.setattr(gql, "get_vod_playback_sync", fake_vod)
    monkeypatch.setattr(hls, "_http_get_bytes", fake_get)
    return calls


# --- (a) a live session is re-signed against the live usher -------------------
def test_a_live_master_403_resigns_against_the_live_usher(leaves):
    session = _live_session()
    hls._playlist_cache(session)["stale"] = (b"old", 0.0)
    # Ids are a pure function of the URL, so they can be read before the swap.
    old_rid = _resource_id(session, OLD_720)
    fresh_rid = _resource_id(session, FRESH_720)

    out = hls._twitch_refresh_and_remap(session, OLD_USHER)

    assert out == FRESH_USHER
    # The login came out of the usher master itself, and the VOD resolver was
    # never asked to make sense of a live URL.
    assert leaves["live"] == [("cellbit", "embed")], leaves
    assert leaves["vod"] == [], leaves
    assert [url for url, _kw in leaves["fetch"]] == [FRESH_USHER]
    # `_retried=True` on the re-sign fetch: a second 403 must not re-enter.
    assert leaves["fetch"][0][1].get("_retried") is True

    assert session.master_url == FRESH_USHER
    assert session.master_text == FRESH_MASTER_TEXT
    assert session.entry_url == FRESH_720  # the rung the player was on
    assert [h for h, _u in session.variant_entries] == [1080, 720, 360]
    assert {u for _h, u in session.variant_entries} == {
        FRESH_SOURCE,
        FRESH_720,
        FRESH_360,
    }
    assert session.http_headers.get("Referer") == "https://www.twitch.tv/"  # fail-fast-ok: session.get() is an in-process mapping/queue access, not an HTTP request
    # UNION, not replace: a re-sign can land on another CDN cluster and the
    # player still holds segment URLs on the old one.
    assert NEW_HOST in session.allowed_hosts
    assert OLD_HOST in session.allowed_hosts
    # The synthetic master is rebuilt onto the fresh rungs (the ids the master
    # carries are the fresh ones, never the expired ones).
    assert f"id={fresh_rid}" in session.custom_master
    assert f"id={old_rid}" not in session.custom_master
    assert session.rewritten_playlists == {}


def test_the_live_resign_points_the_players_existing_resource_id_at_the_fresh_url(
    leaves,
):
    """The level hls.js is already streaming must not 403 on its next reload.

    Without this the rung reload pays the whole re-sign (fresh usher master
    fetch included) every target duration.
    """
    session = _live_session()
    old_rid = _resource_id(session, OLD_720)
    assert session.resource_map[old_rid] == OLD_720

    hls._twitch_refresh_and_remap(session, OLD_720)

    assert session.resource_map[old_rid] == FRESH_720


# --- (b) same kind out: never a master for a playlist/segment request ---------
def test_a_live_media_playlist_403_answers_with_a_playlist_never_the_master(
    leaves,
):
    session = _live_session()

    out = hls._twitch_refresh_and_remap(session, OLD_720)

    assert out == FRESH_720
    # Same KIND: a media playlist of the rung the caller asked for — never the
    # usher master (which would hand hls.js a variant list where it asked for
    # segments of one rung).
    assert hls._is_playlist_url(out)
    assert urlparse(out).hostname != "usher.ttvnw.net"
    assert out != FRESH_USHER
    assert out in {u for _h, u in session.variant_entries}


def test_a_live_segment_403_returns_none_and_spends_no_token_round_trip(leaves):
    session = _live_session()

    assert hls._twitch_refresh_and_remap(session, OLD_SEGMENT) is None

    # A segment cannot be re-signed, and that is decided BEFORE any upstream
    # work: no GQL token, no usher master fetch, no session mutation.
    assert leaves["live"] == [] and leaves["vod"] == [] and leaves["fetch"] == []
    assert session.master_url == OLD_USHER
    assert [u for _h, u in session.variant_entries] == [OLD_720, OLD_360]


def test_a_master_that_is_not_an_usher_url_returns_none(leaves):
    """No login to re-sign means no guess: the caller keeps StalePreviewUrls."""
    other = "https://cdn.example/other-master.m3u8"
    session = _live_session(master_url=other, vod_url=other)

    assert hls._twitch_refresh_and_remap(session, other) is None
    assert leaves["live"] == [] and leaves["fetch"] == []


def test_a_fresh_master_that_403s_again_is_terminal(leaves, monkeypatch):
    from services.preview.proxy import StalePreviewUrls

    def boom(*_a, **_kw):
        raise StalePreviewUrls("upstream HTTP 403 for fresh master")

    monkeypatch.setattr(hls, "_http_get_bytes", boom)
    session = _live_session()

    assert hls._twitch_refresh_and_remap(session, OLD_USHER) is None
    assert leaves["live"] == [("cellbit", "embed")]  # exactly one attempt
    assert session.master_url == OLD_USHER


# --- (c) the VOD arm is unchanged --------------------------------------------
def test_the_vod_arm_still_resolves_a_vod_playback(monkeypatch):
    import services.live_capture as live_capture
    import services.twitch_gql_service as gql

    session = _live_session(
        is_live=False,
        vod_url="https://www.twitch.tv/videos/1234567",
        master_url="https://cdn.example/master.m3u8",
        entry_url="https://cdn.example/old.m3u8",
        allowed_hosts={"cdn.example"},
        custom_master=None,
    )
    fresh = "https://cdn.example/720.m3u8"
    seen = []

    def fake_vod(vod_url, **kwargs):
        seen.append((vod_url, kwargs))
        return (
            "https://cdn.example/master.m3u8",
            {"Authorization": "fresh"},
            [{"height": 720, "url": fresh}],
        )

    def no_live(*_a, **_kw):
        raise AssertionError("a VOD session must never touch the live usher")

    monkeypatch.setattr(gql, "get_vod_playback_sync", fake_vod)
    monkeypatch.setattr(live_capture, "_twitch_master_for_player_type", no_live)

    assert hls._twitch_refresh_and_remap(session, "https://cdn.example/old.m3u8") == fresh
    assert seen and seen[0][0] == "https://www.twitch.tv/videos/1234567"
    assert seen[0][1].get("force_refresh") is True
    assert session.master_url == "https://cdn.example/master.m3u8"
    assert session.http_headers == {"Authorization": "fresh"}
