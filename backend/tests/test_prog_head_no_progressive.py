"""A video with no muxed progressive tier is a CLASS on disk, not a warm miss.

MEASURED 2026-11-09 on the owner's `gaveta` channel: `KpkSfVkmZ7Y` resolved 8
formats, none of them muxed, so the head warm logged

    prog head warm: KpkSfVkmZ7Y no muxed tier (info=yes merged=8)

and wrote NOTHING. The next pass resolved the row again, `/api/preview/warm/status`
kept answering `ready=False`, and the gate read a row that can never be head-warmed
as a cold click. The verdict now lands on disk with a 6 h TTL, and the status route
reports it as `head_mode`.

Both arms below matter: without the negative one, "always reports no_progressive"
would pass the first.
"""
from __future__ import annotations

from services.preview import prog_head


def test_the_verdict_is_recorded_and_reported_as_a_class(tmp_path, monkeypatch):
    monkeypatch.setattr(prog_head, "preview_root", lambda: tmp_path)

    assert prog_head.no_progressive_tier("LSfGpKm0Fr4", 360) is False, (
        "nothing has been resolved yet, so there is no verdict to read"
    )
    assert prog_head.head_mode("https://www.youtube.com/watch?v=LSfGpKm0Fr4", 360) == "unknown"

    prog_head.note_no_progressive_tier("LSfGpKm0Fr4", 360)

    assert prog_head.no_progressive_tier("LSfGpKm0Fr4", 360) is True
    assert prog_head.head_mode(
        "https://www.youtube.com/watch?v=LSfGpKm0Fr4", 360
    ) == "no_progressive"


def test_the_route_default_height_zero_reads_the_360_verdict(tmp_path, monkeypatch):
    """The status route forwards `prefer_height`, whose default is 0.

    MEASURED 2026-11-10 before this arm: `no_progressive_tier(vid, 0)` looked for
    `<vid>_0.noprog.json`, found nothing and answered `unknown` for a row whose
    `_360` verdict was on disk, so the class was invisible on exactly the path the
    gate uses. A falsey height must mean the default, and both spellings are pinned
    here so the fix cannot be undone by one call site.
    """
    monkeypatch.setattr(prog_head, "preview_root", lambda: tmp_path)
    prog_head.note_no_progressive_tier("VfJedNCmmIU", 360)

    url = "https://www.youtube.com/watch?v=VfJedNCmmIU"
    assert prog_head.head_mode(url) == "no_progressive", "no height at all"
    assert prog_head.head_mode(url, 0) == "no_progressive", "the route's own default"
    assert prog_head.head_mode(url, 720) == "unknown", (
        "a height with no verdict must stay unknown, or every row would read no_progressive"
    )


def test_the_verdict_expires_so_a_reupload_is_not_ignored(tmp_path, monkeypatch):
    """The TTL is the whole point of writing a timestamp: a re-encode that brings a
    progressive tier back must be picked up the same day, not never."""
    monkeypatch.setattr(prog_head, "preview_root", lambda: tmp_path)
    prog_head.note_no_progressive_tier("4GqMGQx8_mk", 360)
    assert prog_head.no_progressive_tier("4GqMGQx8_mk", 360) is True

    # Age the record past the TTL instead of sleeping.
    path = prog_head._no_prog_path("4GqMGQx8_mk", 360)
    body = path.read_text(encoding="utf-8").replace(
        '"ts": ', f'"ts": {0.0}, "was": '
    )
    path.write_text(body, encoding="utf-8")

    assert prog_head.no_progressive_tier("4GqMGQx8_mk", 360) is False
    assert not path.is_file(), "an expired verdict must be dropped, not read forever"
