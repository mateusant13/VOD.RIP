"""A channel tab must not attribute another channel's videos to the channel.

Owner report 2026-11-20: "o youtube ta mostrando video vazado de outros
lugares... 'raul sena investidor' num podcast, no canal do titiltei".
Measured in `H:\\VOD.RIP-data\\archive.db`: video JM1gEnmaUao
("RAUL SENA [INVESTIDOR SARDINHA] - Flow #673") stored with
`channel='titiltei', kind='live'`, created 2026-11-11T19:44:52Z, plus
Iw278oFiOio / cmNTQ1bYNvA / s4ES-q-sOs8 - four foreign rows served for nine
days because the index is upsert-only.

Field shapes below are copied from a real flat `/streams` extract (2026-11-20):
the tab carries `uploader_id='@TiTiltei'`; entries carry NO channel, uploader
or channel_id - only `channel_url`.
"""
from services.youtube_service import (
    drop_foreign_entries,
    entry_channel_handle,
    tab_channel_handle,
)

TAB = {
    "id": "UCfbFx_dj1RXW0lBATXsI43A",
    "channel": "TiTiltei",
    "channel_id": "UCfbFx_dj1RXW0lBATXsI43A",
    "uploader": "TiTiltei",
    "uploader_id": "@TiTiltei",
}

OWN_ENTRY = {
    "id": "sJw3QIPan2A",
    "title": "TOP 1 SHACO MUNDIAL IS BACK  !PIX",
    "url": "https://www.youtube.com/watch?v=sJw3QIPan2A",
    "channel_url": "https://www.youtube.com/@TiTiltei",
    "availability": None,
}

FOREIGN_ENTRY = {
    "id": "JM1gEnmaUao",
    "title": "RAUL SENA [INVESTIDOR SARDINHA] - Flow #673",
    "url": "https://www.youtube.com/watch?v=JM1gEnmaUao",
    "channel_url": "https://www.youtube.com/@FlowPodcast",
    "availability": None,
}

ANONYMOUS_ENTRY = {
    "id": "e3Zc8d5Q2sA",
    "title": "no identity reported",
    "url": "https://www.youtube.com/watch?v=e3Zc8d5Q2sA",
}


def test_tab_handle_normalises_the_three_shapes_ytdlp_uses():
    assert tab_channel_handle(TAB) == "titiltei"
    assert entry_channel_handle({"channel_url": "https://www.youtube.com/@TiTiltei"}) == "titiltei"
    assert entry_channel_handle({"uploader_id": "@TiTiltei"}) == "titiltei"


def test_the_measured_foreign_row_is_dropped_and_the_real_one_kept():
    kept, dropped = drop_foreign_entries([OWN_ENTRY, FOREIGN_ENTRY], tab_channel_handle(TAB))
    assert dropped == 1
    assert [e["id"] for e in kept] == ["sJw3QIPan2A"], "the Flow podcast row must not survive"


def test_an_entry_that_names_nobody_is_kept():
    """Absence of identity is not evidence of foreignness: an extractor that
    stops reporting channel_url must not empty every listing."""
    kept, dropped = drop_foreign_entries([ANONYMOUS_ENTRY], "titiltei")
    assert dropped == 0
    assert kept == [ANONYMOUS_ENTRY]


def test_unknown_tab_handle_disables_the_filter_instead_of_dropping_everything():
    kept, dropped = drop_foreign_entries([OWN_ENTRY, FOREIGN_ENTRY], "")
    assert dropped == 0 and len(kept) == 2


def test_all_four_measured_rows_are_foreign():
    """The four ids that reached the owner's panel, by their real uploader."""
    measured = {
        "JM1gEnmaUao": "https://www.youtube.com/@FlowPodcast",
        "Iw278oFiOio": "https://www.youtube.com/@flowgames",
        "cmNTQ1bYNvA": "https://www.youtube.com/@TicaracaticaCast",
        "s4ES-q-sOs8": "https://www.youtube.com/@matematicaemfoco",
    }
    entries = [
        {"id": vid, "channel_url": url, "title": "foreign"} for vid, url in measured.items()
    ]
    kept, dropped = drop_foreign_entries(entries, "titiltei")
    assert dropped == 4 and kept == []
