"""The panel's chat page must not pay a COUNT(*) it does not need (audit PS27).

Measured on the real archive (2026-11-07, read-only, densest video
`twitch/twitch-live-xqc-1789322445000` with 323 180 message rows):

  SELECT COUNT(*) ... WHERE platform=? AND video_id=?   22.6 ms  (covering index)
  chat_for(limit=2000)                                 313.2 ms

so the count is real but it is only worth paying when the LIMITed page is FULL:
a page shorter than the cap IS the whole timeline, and `total_rows` can be read
off the page itself.
"""
from __future__ import annotations

from routers import preview as pr
from services import archive_db


def _patch_panel(monkeypatch, *, chat, total):
    # The panel memoises a payload for _PANEL_MEMO_TTL_SEC (2 s) under a
    # (platform, video_id, limit, offset_sec) key. Two tests in this file use
    # the SAME key, so the first test's payload leaked into the second and the
    # COUNT(*) arm never ran (measured 2026-11-23: the file passed only when
    # the two tests were split across processes). Clear it per test.
    pr._PANEL_MEMO.clear()
    counted: list[tuple[str, str]] = []
    monkeypatch.setattr(archive_db, "chat_for", lambda platform, video_id, limit: chat)
    monkeypatch.setattr(
        archive_db,
        "count_messages",
        lambda platform, video_id: counted.append((platform, video_id)) or total,
    )
    monkeypatch.setattr(archive_db, "transcript_offsets", lambda *a, **k: [])
    monkeypatch.setattr(archive_db, "audio_events_for", lambda *a, **k: [])
    monkeypatch.setattr(archive_db, "transcript_available", lambda *a, **k: False)
    monkeypatch.setattr(archive_db, "has_chat", lambda *a, **k: True)
    return counted


def test_a_short_chat_page_does_not_pay_for_a_count(monkeypatch):
    counted = _patch_panel(monkeypatch, chat=[{"offset_sec": 0.0}], total=1)

    payload = pr._preview_panel_sync("kick", "v1", 2000, None)

    assert counted == [], "a page under the cap already IS the total"
    assert payload["total_rows"] == 1
    assert payload["chat_truncated"] is False


def test_a_full_chat_page_still_reports_the_real_total(monkeypatch):
    page = [{"offset_sec": float(i)} for i in range(2000)]
    counted = _patch_panel(monkeypatch, chat=page, total=323_180)

    payload = pr._preview_panel_sync("kick", "v1", 2000, None)

    assert counted == [("kick", "v1")]
    assert payload["total_rows"] == 323_180
    assert payload["chat_truncated"] is True
