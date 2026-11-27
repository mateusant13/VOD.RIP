"""§56.1's settling instrument: a served playlist says which sessions it points at.

The symptom it was written for: a page receives a playlist body whose resource URLs
carry ANOTHER session's id, and the resulting request is a 404 in some sessions and
a 200 in others. `_resource_id` is sha256(upstream)[:16], so a foreign id is a
constant for a given upstream URL and cannot be told apart from a stale page by
looking at the id alone. The audit line makes it a grep.
"""

import logging

import pytest

from services.preview import hls


def _capture(caplog):
    caplog.set_level(logging.DEBUG, logger=hls.logger.name)
    return caplog


def test_a_self_referential_body_is_quiet(caplog):
    _capture(caplog)
    body = (
        b"#EXTM3U\n"
        b'#EXT-X-MEDIA:URI="/api/preview/hls/aaaa1111/audio.m3u8"\n'
        b'#EXT-X-STREAM-INF:BANDWIDTH=1\n/api/preview/hls/aaaa1111/media.m3u8\n'
    )
    hls._audit_playlist_body_sids("aaaa1111", body, "https://cdn/x.m3u8?token=1")
    info = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    # INFO is reserved for two things: the FIRST/200th population line, and a foreign
    # id. A self-referential body must produce no foreign line.
    assert not [m for m in info if "body foreign sid=" in m], info
    assert any("sid=aaaa1111 body_sids=aaaa1111 foreign=-" in r.getMessage() for r in caplog.records)


def test_a_foreign_sid_is_reported_at_info_with_both_ids(caplog):
    _capture(caplog)
    body = (
        b"#EXTM3U\n"
        b"/api/preview/hls/bbbb2222/seg1.ts\n"
        b"/api/preview/hls/aaaa1111/seg2.ts\n"
    )
    hls._audit_playlist_body_sids("aaaa1111", body, "https://cdn/x.m3u8")
    info = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert len(info) == 1, info
    assert "foreign sid=aaaa1111" in info[0]
    assert "aaaa1111" in info[0] and "bbbb2222" in info[0]


def test_sid_case_does_not_make_a_body_foreign(caplog):
    """Both directions: an upper-case id in the body AND an upper-case served id."""
    _capture(caplog)
    body = b"#EXTM3U\n/api/preview/hls/AAAA1111/seg.ts\n"
    hls._audit_playlist_body_sids("aaaa1111", body, "https://cdn/x.m3u8")
    hls._audit_playlist_body_sids("AAAA1111", body, "https://cdn/x.m3u8")
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


def test_bodies_without_preview_urls_are_ignored(caplog):
    _capture(caplog)
    hls._audit_playlist_body_sids("aaaa1111", b"#EXTM3U\n#EXT-X-ENDLIST\n", "https://cdn/x")
    hls._audit_playlist_body_sids("aaaa1111", b"", "https://cdn/x")
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


def test_the_audit_never_raises_on_junk():
    """A playlist is bytes off the network: the audit must not become a new failure path.

    "Did not raise" is also true of an audit that silently stopped counting, and
    a stopped counter is exactly the false zero §56.1 exists to prevent. So the
    claim is the documented clean outcome: junk that is not a preview body is
    ignored ENTIRELY (no line, no population increment), and a body with no
    session id to compare against is reported as all-foreign rather than skipped
    or crashed on.
    """
    before = (hls._PLAYLIST_AUDITS, hls._PLAYLIST_FOREIGN_AUDITS)

    # No served id and no body-with-ids: no line, nothing counted.
    assert hls._audit_playlist_body_sids(None, b"/api/preview/hls/zzz/seg.ts", "") is None
    assert hls._audit_playlist_body_sids("aaaa1111", None, "x") is None  # type: ignore[arg-type]
    assert (hls._PLAYLIST_AUDITS, hls._PLAYLIST_FOREIGN_AUDITS) == before, (
        "junk bodies were counted as serves, so a zero population would lie"
    )

    # A real body served for NO session: every id in it is foreign, and the
    # documented outcome is one INFO line naming them, not a swallowed call.
    hls._audit_playlist_body_sids(None, b"#EXTM3U\n/api/preview/hls/cccc3333/seg.ts\n", "")
    assert (hls._PLAYLIST_AUDITS, hls._PLAYLIST_FOREIGN_AUDITS) == (before[0] + 1, before[1] + 1)


def test_proxy_playlist_runs_the_audit_on_the_served_bytes(monkeypatch, caplog):
    """The wrapper, not a helper: the audit must see the body that is actually served."""
    _capture(caplog)

    class _S:
        session_id = "aaaa1111"
        is_live = False
        kind = "hls"
        custom_master = "#EXTM3U\n"
        master_url = "https://cdn/x.m3u8"
        entry_url = "https://cdn/x.m3u8"
        variant_entries = []

    monkeypatch.setattr(hls, "get_session", lambda sid: _S())
    monkeypatch.setattr(
        hls,
        "_proxy_playlist_inner",
        lambda sid, url: (b"#EXTM3U\n/api/preview/hls/bbbb2222/seg.ts\n", "application/vnd.apple.mpegurl", {}, 200),
    )
    body, _ctype, _headers, _status = hls.proxy_playlist("aaaa1111", "https://cdn/x.m3u8")
    assert b"bbbb2222" in body
    assert any("foreign sid=aaaa1111" in r.getMessage() for r in caplog.records if r.levelno >= logging.INFO)


def test_the_wrapper_returns_the_inner_answer_untouched(monkeypatch):
    monkeypatch.setattr(hls, "get_session", lambda sid: None)
    sentinel = (b"#EXTM3U", "application/vnd.apple.mpegurl", {"Cache-Control": "no-cache"}, 200)
    monkeypatch.setattr(hls, "_proxy_playlist_inner", lambda sid, url: sentinel)
    assert hls.proxy_playlist("sid", "https://cdn/x") is sentinel


def test_the_audit_reports_its_population_every_200_serves(caplog):
    """A zero needs a denominator: "0 foreign" without "out of N" is not evidence."""
    _capture(caplog)
    hls._PLAYLIST_AUDITS = 0
    hls._PLAYLIST_FOREIGN_AUDITS = 0
    body = b"#EXTM3U\n/api/preview/hls/aaaa1111/seg.ts\n"
    # The FIRST serve reports too, so a batch that audits anything at all shows a
    # population line - otherwise "0 foreign" and "the audit never ran" look alike.
    hls._audit_playlist_body_sids("aaaa1111", body, "https://cdn/x")
    first = [r.getMessage() for r in caplog.records if "serves," in r.getMessage()]
    assert first == ["preview playlist body audit: 1 serves, 0 with a foreign sid"], first
    for _ in range(199):
        hls._audit_playlist_body_sids("aaaa1111", body, "https://cdn/x")
    summary = [r.getMessage() for r in caplog.records if "serves," in r.getMessage()]
    assert summary[-1] == "preview playlist body audit: 200 serves, 0 with a foreign sid", summary
    # 2 through 199 are silent: the population line is a denominator, not a log flood.
    assert len(summary) == 2, summary


def test_the_population_counts_a_foreign_serve(caplog):
    _capture(caplog)
    hls._PLAYLIST_AUDITS = 0
    hls._PLAYLIST_FOREIGN_AUDITS = 0
    foreign = b"#EXTM3U\n/api/preview/hls/bbbb2222/seg.ts\n"
    hls._audit_playlist_body_sids("aaaa1111", foreign, "https://cdn/x")
    assert (hls._PLAYLIST_AUDITS, hls._PLAYLIST_FOREIGN_AUDITS) == (1, 1)



def test_the_synthetic_master_is_audited(monkeypatch, caplog):
    """The live arm plays THIS body: a synthetic master that is really a media
    playlist. Auditing only `proxy_playlist` missed it entirely."""
    _capture(caplog)
    hls._PLAYLIST_AUDITS = 0
    hls._PLAYLIST_FOREIGN_AUDITS = 0

    class _S:
        session_id = "aaaa1111"
        kind = "hls"
        is_live = True
        custom_master = "#EXTM3U\n/api/preview/hls/bbbb2222/seg1.ts\n"
        entry_url = "https://cdn/x.m3u8"
        dash_window_hls = False
        variant_entries = []

    monkeypatch.setattr(hls, "get_session", lambda sid: _S())
    monkeypatch.setattr(hls, "_start_live_keepwarm", lambda: None)
    body, _c, _h, status = hls.proxy_master("aaaa1111")
    assert status == 200 and b"bbbb2222" in body
    assert (hls._PLAYLIST_AUDITS, hls._PLAYLIST_FOREIGN_AUDITS) == (1, 1)
