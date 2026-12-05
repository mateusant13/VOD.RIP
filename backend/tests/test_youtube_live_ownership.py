"""A live resolve for channel X must never answer with channel Y's broadcast.

Owner report 2026-11-20: "o youtube ta mostrando video vazado de outros
lugares... 'raul sena investidor' num podcast, no canal do titiltei".
Four foreign broadcasts were stored with `kind='live', channel='titiltei'` on
2026-11-11 because `_yt_live_payload` stamped the requested handle on whatever
the /live page scrape or the remembered-vid leg returned. `_YT_LIVE_PAGE_RE`
matches a videoId ANYWHERE in the page - the defect already recorded for
@gaules on 2026-10-30.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import live_capture as lc  # noqa: E402
from services.live_capture import youtube_payload_owned_by  # noqa: E402

TITILTEI_LIVE = {
    "videoId": "sJw3QIPan2A",
    "title": "TOP 1 SHACO MUNDIAL IS BACK  !PIX",
    "uploader": "TiTiltei",
    "uploader_id": "@TiTiltei",
    "channel": "TiTiltei",
    "channel_id": "UCfbFx_dj1RXW0lBATXsI43A",
    "formats": [{"protocol": "m3u8_native", "height": 720, "url": "x"}],
}

FOREIGN_LIVE = {
    "videoId": "JM1gEnmaUao",
    "title": "RAUL SENA [INVESTIDOR SARDINHA] - Flow #673",
    "uploader": "Flow Podcast",
    "uploader_id": "@FlowPodcast",
    "channel": "Flow Podcast",
    "channel_id": "UC4n1u7XmZz2pRJ0WqAgZ2gA",
    "formats": [{"protocol": "m3u8_native", "height": 720, "url": "x"}],
}

CELLBIT_OWNER_UC = "UC2Dkdvw6-ladrHmWZNx2gRA"
CELLBIT_FOREIGN_UC = "UCfbFx_dj1RXW0lBATXsI43A"


def test_the_measured_foreign_broadcast_is_refused():
    assert youtube_payload_owned_by(TITILTEI_LIVE, "titiltei") is True
    assert youtube_payload_owned_by(FOREIGN_LIVE, "titiltei") is False


def test_handle_shapes_compare_equal():
    for asked in ("titiltei", "@TiTiltei", "https://www.youtube.com/@TiTiltei"):
        assert youtube_payload_owned_by(TITILTEI_LIVE, asked) is True, asked


def test_uc_id_ask_is_answered_by_channel_id():
    uc = "UCfbFx_dj1RXW0lBATXsI43A"
    assert youtube_payload_owned_by(TITILTEI_LIVE, uc) is True
    assert youtube_payload_owned_by(FOREIGN_LIVE, uc) is False


def test_an_extract_that_names_nobody_is_accepted():
    anonymous = {"videoId": "abcdefghijk", "title": "no identity", "formats": []}
    assert youtube_payload_owned_by(anonymous, "titiltei") is True


def test_payload_builder_returns_none_for_a_foreign_extract():
    """The guard must be wired into the payload, not just available."""
    from services.live_capture import _yt_live_payload

    assert _yt_live_payload(dict(TITILTEI_LIVE), "sJw3QIPan2A", "titiltei") is not None
    assert _yt_live_payload(dict(FOREIGN_LIVE), "JM1gEnmaUao", "titiltei") is None


def test_live_page_channel_id_matches_youtubes_hex_escaped_json():
    """The live page embeds browseId as \\x22-escaped JSON, not raw JSON."""
    owner = CELLBIT_OWNER_UC.encode()
    page = (
        br'prefix\x22browseEndpoint\x22:\x7b\x22browseId\x22:\x22'
        + owner
        + br'\x22,\x22canonicalBaseUrl\x22:\x22\/@CellbitLives\x22\x7d'
    )
    match = lc._YT_LIVE_CHANNEL_ID_RE.search(page)
    assert match and match.group(1) == owner


def test_canonical_ids_accept_same_owner_when_display_name_has_whitespace():
    same_owner = {
        "channel": "Cellbit Lives",
        "uploader": "Cellbit Lives",
        "channel_id": CELLBIT_OWNER_UC,
    }
    assert youtube_payload_owned_by(
        same_owner, "CellbitLives", page_channel_id=CELLBIT_OWNER_UC
    ) is True


def test_conflicting_canonical_ids_refuse_even_when_handle_fields_match():
    """A UC-id conflict is stronger evidence than any handle-shaped field."""
    foreign = {
        "uploader_id": "@CellbitLives",
        "channel_url": "https://www.youtube.com/@CellbitLives",
        "channel": "Cellbit Lives",
        "channel_id": CELLBIT_FOREIGN_UC,
    }
    assert youtube_payload_owned_by(
        foreign, "CellbitLives", page_channel_id=CELLBIT_OWNER_UC
    ) is False


def test_whitespace_display_name_alone_is_not_identity_proof():
    """No canonical page id means the conservative name check still refuses."""
    display_only = {
        "channel": "Cellbit Lives",
        "uploader": "Cellbit Lives",
        "channel_id": CELLBIT_OWNER_UC,
    }
    assert youtube_payload_owned_by(display_only, "CellbitLives") is False
