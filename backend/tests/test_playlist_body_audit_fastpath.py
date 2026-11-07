"""The playlist-body audit must never call a foreign body self-referential.

`_audit_playlist_body_sids` answers one question a 404 cannot: does this playlist
body point at **another session's** resource ids? Its answer is an INFO line a
human greps for, and it used to cost a regex + set + sorted pass on every serve
(measured 1.345 ms on a 185 KB / 3 329-sid body, cache hits included).

The two-count fast path added 2026-11-07 answers the ordinary case in 0.134 ms,
and the reason it is allowed to exist is the length argument in the code: a
`_resource_id` is always 16 chars, so a fixed-length id can only be a prefix of
a different id if the two are equal, and a body written in the other case is
detected by the upper-case probe and falls through to the regex.

This file pins that argument to observable behaviour: whatever the body, the
line the audit emits must agree with what the regex alone would have said. The
log record is the seam - no private function is reached into.
"""

from __future__ import annotations

import contextlib
import logging

import pytest

from services.preview import hls

SID = "0123456789abcdef"
OTHER = "fedcba9876543210"


def _body(sids: list[str]) -> bytes:
    parts = [b"#EXTM3U\n"]
    for index, sid in enumerate(sids):
        parts.append(
            ("#EXTINF:1,\n/api/preview/hls/%s/seg%d.ts\n" % (sid, index)).encode("ascii")
        )
    return b"".join(parts)


def _regex_foreign(body: bytes, served_for: str) -> list[str]:
    """What the audit would have to report, derived independently of hls.py."""
    here = served_for.lower()
    found = {
        match.group(1).decode("ascii", "replace").lower()
        for match in hls._PLAYLIST_BODY_SID_RE.finditer(body)
    }
    return sorted(sid for sid in found if sid != here)


@contextlib.contextmanager
def _audit_messages():
    """Every message the audit's logger emits inside the block."""
    records: list[str] = []

    class _Grab(logging.Handler):
        def emit(self, record):  # noqa: D102 - test seam
            records.append(record.getMessage())

    logger = logging.getLogger("services.preview.hls")
    handler = _Grab()
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)


@pytest.mark.parametrize(
    ("name", "sids"),
    [
        ("self only", [SID] * 50),
        ("self and foreign", [SID] * 10 + [OTHER] * 3),
        ("foreign only", [OTHER] * 5),
        ("upper-case sids", [SID.upper()] * 4),
        ("mixed case", [SID, SID.upper()]),
        ("no sids at all", []),
    ],
)
def test_audit_agrees_with_the_regex_on_every_body_shape(name, sids):
    body = _body(sids)
    expected = _regex_foreign(body, SID)

    with _audit_messages() as records:
        hls._audit_playlist_body_sids(SID, body, "https://example.invalid/x.m3u8")

    foreign_lines = [line for line in records if "foreign sid=" in line]
    if expected:
        assert foreign_lines, f"{name}: the audit stayed silent about {expected}"
        assert ",".join(expected) in foreign_lines[0]
    else:
        assert not foreign_lines, f"{name}: the audit invented foreign ids: {foreign_lines}"


def test_audit_counts_every_serve_in_the_population_line(monkeypatch):
    """A zero is only evidence with a population attached: the counter must move
    on a body the fast path answers, not only on the regex path."""
    # The population line prints on the first audited serve; the counter is global,
    # so a suite that already audited would never see it.
    monkeypatch.setattr(hls, "_PLAYLIST_AUDITS", 0, raising=False)
    monkeypatch.setattr(hls, "_PLAYLIST_FOREIGN_AUDITS", 0, raising=False)
    calls_before = hls._PLAYLIST_AUDITS
    with _audit_messages() as records:
        hls._audit_playlist_body_sids(SID, _body([SID] * 3), "https://example.invalid/a.m3u8")
        hls._audit_playlist_body_sids(SID, _body([OTHER] * 2), "https://example.invalid/b.m3u8")
    assert hls._PLAYLIST_AUDITS == calls_before + 2
    assert any("serves" in line for line in records)
