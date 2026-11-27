"""A cached progressive head must never be spliced into a DIFFERENT incarnation.

Measured 2026-11-08 in this tree (`PQAsERaqRs4`, 4 399 s, kind=progressive):

* the head cache held `ftyp`+`moov`+6 s of media from a file whose `mdat`
  declared 264 201 190 B (so the indexed file was 265 591 187 B in total);
* the session's live upstream URL answered `Content-Range: …/292 959 226`
  — YouTube had re-encoded the VOD, so its `clen`/`lmt` changed;
* the browser computed every seek's byte offset from the cached `moov` and the
  proxy served those offsets out of the NEW file. Every seek raised
  `MEDIA_ERR_DECODE` (code 3), `readyState` sat at 1, and the ledger recorded
  `seek_start` with no `seek_playable` (34 s later: `seek_playable_timeout`).

The splice is the only place that mixes two sources, so the guard lives there:
an identity mismatch (`clen`/`lmt`) must read as a cache MISS, and the stale
head must be dropped so the next warm rebuilds it (the warm early-returns on any
cached head, so an undropped stale one would be trusted forever).
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ["VODRIP_ARCHIVE_DB"] = str(
    Path(tempfile.mkdtemp(prefix="vodrip-pgh-")) / "archive.db")
os.environ["VODRIP_APP_DATA"] = str(tempfile.mkdtemp(prefix="vodrip-pgh-app-"))
os.environ["VODRIP_DATA_DIR"] = str(tempfile.mkdtemp(prefix="vodrip-pgh-data-"))
os.environ["VODRIP_CACHE_DIR"] = str(tempfile.mkdtemp(prefix="vodrip-pgh-cache-"))

import pytest  # noqa: E402

from services.preview import prog_head  # noqa: E402

_VID = "PQAsERaqRs4"
_HEIGHT = 360
_OLD_TOTAL = 265_591_187
_NEW_TOTAL = 292_959_226
_OLD_LMT = "1794131492000000"
_NEW_LMT = "1794133792717738"


class _NoUpstream:
    """The match case must be answered from disk; any upstream open is a bug."""

    def __call__(self, *_args, **_kwargs):  # pragma: no cover - asserted away
        raise AssertionError("head-spliced range must not open the upstream")


def _deps() -> SimpleNamespace:
    return SimpleNamespace(
        active_height=lambda _session: _HEIGHT,
        open_upstream=_NoUpstream(),
    )


def _session(entry_url: str) -> SimpleNamespace:
    return SimpleNamespace(
        vod_url=f"https://www.youtube.com/watch?v={_VID}",
        entry_url=entry_url,
        prefer_height=_HEIGHT,
    )


def _entry(clen: int, lmt: str) -> str:
    return (
        "https://rr3---sn-abc.googlevideo.com/videoplayback"
        f"?itag=18&id={_VID}&mime=video%2Fmp4&clen={clen}&lmt={lmt}&expire=1794173394"
    )


@pytest.fixture()
def heads(tmp_path, monkeypatch):
    directory = tmp_path / "prog_head"
    directory.mkdir()
    (directory / f"{_VID}_{_HEIGHT}.bin").write_bytes(b"x" * (512 * 1024))
    monkeypatch.setattr(prog_head, "_prog_head_dir", lambda: directory)
    return directory


def _write_meta(directory: Path, total: int, lmt: str) -> None:
    (directory / f"{_VID}_{_HEIGHT}.json").write_text(
        f'{{"total": {total}, "ts": 1, "bytes": 524288, "head_seconds": 6.0,'
        f' "index_end": 1390021, "lmt": "{lmt}"}}',
        encoding="utf-8",
    )


def test_reencoded_upstream_reads_as_a_miss_and_drops_the_stale_head(heads, caplog):
    _write_meta(heads, _OLD_TOTAL, _OLD_LMT)

    spliced = prog_head._try_prog_head_proxy(
        _session(_entry(_NEW_TOTAL, _NEW_LMT)), "bytes=0-1023", _deps()
    )

    assert spliced is None, "a head from another incarnation must not be served"
    assert "stale" in caplog.text, caplog.text
    assert not (heads / f"{_VID}_{_HEIGHT}.bin").exists(), (
        "the stale head must be dropped so the next warm rebuilds it"
    )
    assert not (heads / f"{_VID}_{_HEIGHT}.json").exists()


def test_same_incarnation_is_served_from_disk(heads):
    _write_meta(heads, _NEW_TOTAL, _NEW_LMT)

    spliced = prog_head._try_prog_head_proxy(
        _session(_entry(_NEW_TOTAL, _NEW_LMT)), "bytes=0-1023", _deps()
    )

    assert spliced is not None, "a matching head must still answer from disk"
    generate, ctype, hdrs, status, cleanup = spliced
    body = b"".join(generate())
    assert len(body) == 1024 and body == b"x" * 1024
    assert ctype == "video/mp4" and status == 206
    assert hdrs["Content-Range"] == f"bytes 0-1023/{_NEW_TOTAL}"


def test_matching_size_but_different_revision_is_a_miss(heads):
    """A re-encode that keeps the size is caught by `lmt`, not by `total`."""
    _write_meta(heads, _NEW_TOTAL, _OLD_LMT)

    assert prog_head._try_prog_head_proxy(
        _session(_entry(_NEW_TOTAL, _NEW_LMT)), "bytes=0-1023", _deps()
    ) is None


def test_entry_without_clen_keeps_the_old_trust(heads):
    """No identity in the URL = nothing to contradict; the head is used."""
    _write_meta(heads, _OLD_TOTAL, _OLD_LMT)

    assert prog_head._try_prog_head_proxy(
        _session("https://rr3---sn-abc.googlevideo.com/videoplayback?itag=18"),
        "bytes=0-1023",
        _deps(),
    ) is not None
