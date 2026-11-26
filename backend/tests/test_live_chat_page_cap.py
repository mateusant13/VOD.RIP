"""The YouTube live-chat replay ingest is bounded, and it evicts at cap+1.

MEASURED 2026-11-26: `_fetch_live_chat` did `chat_file.read_text()` and handed
the whole string to `_parse_live_chat`, which returned ONE list of every row.
A multi-hour replay is tens of MB of NDJSON whose decoded rows are several
times larger — all of it private commit in a process that declares a ceiling.
The ingest now streams lines and flushes in `_LIVE_CHAT_PAGE` pages.

Arms:
  1  one page holds `_LIVE_CHAT_PAGE` rows and the next row opens a new page
     (the cap+1 eviction: a page of exactly the cap must be flushed, and the
     row after it must not join it);
  2  `_iter_live_chat` is a lazy generator - consuming one row must not parse
     the rest of the input (the whole point of replacing read_text());
  3  the row cap stops the ingest instead of reading a pathological file.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import pytest  # noqa: E402

from services import archive_ytdlp  # noqa: E402


def _line(i: int) -> str:
    return json.dumps({
        "replayChatItemAction": {
            "videoOffsetTimeMsec": str(i * 1000),
            "actions": [{"addChatItemAction": {"item": {
                "liveChatTextMessageRenderer": {
                    "message": {"runs": [{"text": f"m{i}"}]},
                    "authorName": {"simpleText": f"u{i}"},
                    "authorChannelId": {"value": f"c{i}"},
                    "timestampUsec": "0",
                }
            }}}],
        }
    })


def _instrument(monkeypatch) -> list[int]:
    """Patch the DB write to record each page size; return the record list."""
    pages: list[int] = []

    def fake_write(_fn, *args, **kwargs):
        rows = args[2] if len(args) > 2 else kwargs.get("rows")
        pages.append(len(rows or ()))
        return len(rows or ())

    monkeypatch.setattr(archive_ytdlp, "_db_write", fake_write)
    return pages


class _Ydl:
    """Minimal yt-dlp stand-in: writes the NDJSON file, reports it."""

    def __init__(self, path: Path):
        self._path = path

    def prepare_filename(self, _info, _kind):  # noqa: D401 - yt-dlp API shape
        return str(self._path)

    def _write_subtitles(self, _info, _base):
        return [(str(self._path), None)]


def test_page_holds_exactly_the_cap_and_the_next_row_opens_a_new_page(
    monkeypatch, tmp_path,
):
    """cap+1 rows -> a full page of exactly the cap, then a page of 1."""
    cap = archive_ytdlp._LIVE_CHAT_PAGE
    f = tmp_path / "chat.live_chat.json"
    f.write_text("\n".join(_line(i) for i in range(cap + 1)), encoding="utf-8")
    pages = _instrument(monkeypatch)

    count, status, err = archive_ytdlp._fetch_live_chat(_Ydl(f), {}, "vid")

    assert (count, status, err) == (cap + 1, "replay", None), (count, status, err)
    assert pages == [cap, 1], (
        f"a page must evict AT the cap, not above it: got {pages}"
    )
    assert max(pages) <= cap, f"no page may exceed the declared cap {cap}: {pages}"


def test_exactly_the_cap_is_one_page_and_no_empty_tail(monkeypatch, tmp_path):
    """cap rows -> one page of the cap; the trailing flush must not add an empty one."""
    cap = archive_ytdlp._LIVE_CHAT_PAGE
    f = tmp_path / "chat.live_chat.json"
    f.write_text("\n".join(_line(i) for i in range(cap)), encoding="utf-8")
    pages = _instrument(monkeypatch)

    count, status, _ = archive_ytdlp._fetch_live_chat(_Ydl(f), {}, "vid")

    assert (count, status) == (cap, "replay")
    assert pages == [cap], f"an exact-cap file is one page, no empty tail: {pages}"


def test_iter_parse_is_lazy_so_one_row_does_not_parse_the_file():
    """Consuming one row must not consume the rest of the lines."""
    consumed: list[int] = []

    def lines():
        for i in range(50):
            consumed.append(i)
            yield _line(i)

    gen = archive_ytdlp._iter_live_chat(lines())
    first = next(gen)

    assert first["text"] == "m0"
    assert len(consumed) == 1, (
        f"the iterator must pull one line per row, pulled {len(consumed)}"
    )


def test_row_cap_stops_the_ingest(monkeypatch, tmp_path):
    """A file past the declared total bound is truncated, not swallowed whole."""
    monkeypatch.setattr(archive_ytdlp, "_LIVE_CHAT_MAX_ROWS", 3)
    monkeypatch.setattr(archive_ytdlp, "_LIVE_CHAT_PAGE", 2)
    f = tmp_path / "chat.live_chat.json"
    f.write_text("\n".join(_line(i) for i in range(100)), encoding="utf-8")
    pages = _instrument(monkeypatch)

    count, status, _ = archive_ytdlp._fetch_live_chat(_Ydl(f), {}, "vid")

    assert status == "replay"
    assert count >= 3, f"the cap must be reached before stopping: {count}"
    assert sum(pages) <= 4, (
        f"at most one page may pass the cap before the loop stops: {pages}"
    )
