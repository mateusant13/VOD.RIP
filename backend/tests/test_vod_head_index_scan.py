"""The warm refresher must not walk the head directory once per ROW.

MEASURED 2026-11-12 on the live dev API (pid 39588, `py-spy dump`):

    Thread 39660 (active): "vod-warm-refresher"
        _select_from (pathlib.py:356)
        glob (pathlib.py:953)
        playlist_age_sec (backend\\services\\preview\\vod_head.py:273)
        head_is_fresh (backend\\services\\preview\\warm_refresher.py:1363)
        run_pass (backend\\services\\preview\\warm_refresher.py:2262)

and the same process, over one 30 s window: **738.9 MB read, 21.3 MB written,
17.58 s of CPU** while the API served no request — the refresher was the
busiest reader on the box, and the watcher's COMMIT DM named it (`private=0.80
GB rss=1.46 GB`).

`playlist_age_sec` called `Path.glob` on the head directory, which held **1 922
entries / 538 playlists**, for EVERY row on EVERY pass (~300 rows). The sibling
`_vod_head_matching` already served the same question from a 2 s name index
(`_vod_head_names`) - this one call bypassed it.

Same work, both paths, 200 calls each on the live directory (tmp/pl2.py):

    glob      14.282 ms/call  -> 300 rows = 4.28 s
    indexed    0.763 ms/call  -> 300 rows = 0.23 s      (18.7x)

This file pins BOTH halves: the answer is the same, and the scan is not
repeated per call.
"""
from __future__ import annotations

import pytest

from services.preview import vod_head as V


@pytest.fixture()
def head_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(V, "_vod_head_dir", lambda: tmp_path)
    monkeypatch.setattr(V, "_index_cache", {"names": (), "at": 0.0, "dir": None})
    return tmp_path


def test_playlist_age_is_answered_from_the_name_index_not_a_per_call_glob(
    head_dir, monkeypatch
):
    """A pass over N rows must scan the directory ONCE, not N times."""
    for i in range(3):
        (head_dir / f"twitch_{i}_pl_160.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    # A stranger's playlist must never be picked up by the prefix filter.
    (head_dir / "kick_other_pl_160.m3u8").write_text("#EXTM3U\n", encoding="utf-8")

    calls = {"n": 0}
    real_scandir = V.os.scandir

    def counting_scandir(path):
        calls["n"] += 1
        return real_scandir(path)

    monkeypatch.setattr(V.os, "scandir", counting_scandir)

    first = V.playlist_age_sec("twitch", "0")
    assert first is not None, "an existing playlist must have an age"
    after_first = calls["n"]

    # 20 more rows inside the index TTL: no further directory walks.
    for _ in range(20):
        assert V.playlist_age_sec("twitch", "0") is not None
    assert calls["n"] == after_first, (
        f"the directory was re-scanned {calls['n'] - after_first} extra time(s) for "
        "20 calls - playlist_age_sec must use the name index, not Path.glob"
    )


def test_a_playlist_that_is_not_there_reads_as_none_not_as_stale(head_dir):
    """The indexed path must keep the old contract: absent playlist -> None.

    The refresher's whole freshness decision rests on this: a None makes
    `head_is_fresh` answer False, which is what keeps a row WITHOUT a stored
    playlist from being counted as warm.
    """
    (head_dir / "twitch_9_pl_160.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    assert V.playlist_age_sec("twitch", "404") is None
    assert V.playlist_age_sec("twitch", "9") is not None


def test_the_indexed_path_answers_the_same_age_as_the_glob(head_dir):
    """Same input, same answer: the fix is a scan change, not a semantics change."""
    p = head_dir / "twitch_77_pl_720.m3u8"
    p.write_text("#EXTM3U\n", encoding="utf-8")

    globbed = min(
        __import__("time").time() - q.stat().st_mtime
        for q in head_dir.glob("twitch_77_pl_*.m3u8")
    )
    indexed = V.playlist_age_sec("twitch", "77")
    assert indexed is not None
    assert abs(indexed - globbed) < 5.0, (
        f"the indexed reading ({indexed}) disagrees with the glob ({globbed})"
    )
