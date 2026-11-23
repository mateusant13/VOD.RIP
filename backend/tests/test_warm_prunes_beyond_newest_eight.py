"""The disk half of the warm must obey the newest-8 rule, not just the snapshot.

Owner order 2026-11-23: "make sure the warm never just grows forever of the
previews. the last 8 of each platform is warm. if a new video is detected, the
8th is removed from the disk to create a new warm." `_CHANNEL_WARM_SLOTS_MAX`
capped in-memory snapshots only, so a rotated top-8 left every older head on
disk forever. These arms drive the REAL planner and the REAL prune functions
against REAL files; only the two head directories are re-pointed at tmp dirs.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from services.preview import prog_head, vod_head
from services.preview import warm_refresher as WR

# Older than the 180 s in-flight guard, younger than any tier's refresh TTL.
AGED = 900.0
YOUNG = 10.0


def _touch(path: Path, age_s: float, body: bytes) -> None:
    path.write_bytes(body)
    stamp = time.time() - age_s
    os.utime(path, (stamp, stamp))


def _twitch_channel(vids, name: str = "chan") -> dict:
    return {
        "id": name,
        "displayName": name,
        "vodVideos": [
            {
                "platform": "Twitch",
                "url": f"https://www.twitch.tv/{name}/videos/{vid}",
                "created_at": f"2026-11-22T12:{i:02d}:00Z",
                "title": f"vod {i}",
                "duration": 3600,
                "content_kind": "vod",
            }
            for i, vid in enumerate(vids)
        ],
    }


def _youtube_channel(vids, name: str = "ytchan") -> dict:
    return {
        "id": name,
        "displayName": name,
        "vodVideos": [
            {
                "platform": "YouTube",
                "url": f"https://www.youtube.com/watch?v={vid}",
                "created_at": f"2026-11-22T12:{i:02d}:00Z",
                "title": f"youtube {i}",
                "duration": 3600,
                "content_kind": "vod",
            }
            for i, vid in enumerate(vids)
        ],
    }


def _vod_group(directory: Path, key: str, age_s: float = AGED) -> list[Path]:
    vid = key.split("_", 1)[1]
    meta = json.dumps(
        {"bytes": 256, "head_seconds": 6.0, "source": f"https://x/{vid}/master.m3u8"}
    ).encode()
    paths = [
        directory / f"{key}_0.bin",
        directory / f"{key}_0.json",
        directory / f"{key}_pl_deadbeef.m3u8",
        directory / f"{key}.hls_master.json",
    ]
    for path in paths:
        _touch(path, age_s, meta if path.suffix == ".json" else b"HEAD" * 64)
    return paths


def _prog_group(directory: Path, vid: str, age_s: float = AGED) -> list[Path]:
    meta = json.dumps({"bytes": 262144, "head_seconds": 6.0}).encode()
    paths = [
        directory / f"{vid}_360.bin",
        directory / f"{vid}_360.json",
        directory / f"{vid}_360.noprog.json",
        directory / f"{vid}_360.hls.json",
    ]
    for path in paths:
        _touch(path, age_s, meta if path.suffix == ".json" else b"HEAD" * 64)
    return paths


def test_ten_aged_heads_leave_the_newest_eight(tmp_path, monkeypatch):
    """RED arm: 10 real head groups on disk, the plan's 8 survive the prune."""
    monkeypatch.setattr(vod_head, "_vod_head_dir", lambda: tmp_path)
    vids = [f"90000000{i:02d}" for i in range(10)]
    plan = WR.build_plan([_twitch_channel(vids)])
    keep = {row["key"] for row in plan["rows"]}
    assert len(plan["rows"]) == 8
    assert keep == {f"twitch_{v}" for v in vids[2:]}

    groups = {f"twitch_{v}": _vod_group(tmp_path, f"twitch_{v}") for v in vids}
    expected_bytes = sum(
        p.stat().st_size
        for key, paths in groups.items()
        if key not in keep
        for p in paths
    )

    heads, freed = vod_head.prune_vod_heads(keep)

    assert heads == 2, "the two rows past rank 8 must leave the disk"
    assert freed == expected_bytes, "pruned_bytes must count the bytes actually removed"
    assert {p.name for p in tmp_path.iterdir() if p.is_file()} == {
        p.name for key in keep for p in groups[key]
    }, "exactly the plan's 8 groups remain, with every file type of each"


def test_young_planned_and_other_channel_heads_survive(tmp_path, monkeypatch):
    """Negative control: 180 s is a shield for in-flight writes, not for rank."""
    monkeypatch.setattr(vod_head, "_vod_head_dir", lambda: tmp_path)
    kick = {
        "id": "beta",
        "displayName": "beta",
        "vodVideos": [{
            "platform": "Kick",
            "url": "https://kick.com/beta?video=aaaaaaaa-0000-4000-8000-000000000001",
            "created_at": "2026-11-22T12:30:00Z",
            "title": "kick",
            "duration": 3600,
            "content_kind": "vod",
        }],
    }
    plan = WR.build_plan([_twitch_channel(["9100000000", "9100000001"]), kick])
    keep = {row["key"] for row in plan["rows"]}
    assert keep == {
        "twitch_9100000000", "twitch_9100000001",
        "kick_aaaaaaaa-0000-4000-8000-000000000001",
    }

    planned = {key: _vod_group(tmp_path, key) for key in keep}
    before = {p.name: p.read_bytes() for key in keep for p in planned[key]}
    aged_out = _vod_group(tmp_path, "twitch_9999999999")
    expected_bytes = sum(p.stat().st_size for p in aged_out)
    young_out = _vod_group(tmp_path, "twitch_9999999998", age_s=YOUNG)
    young_other = _vod_group(
        tmp_path, "kick_ffffffff-ffff-4fff-8fff-ffffffffffff", age_s=YOUNG
    )

    heads, freed = vod_head.prune_vod_heads(keep)

    assert heads == 1 and freed == expected_bytes
    assert all(not p.exists() for p in aged_out), "aged and unplanned is the only victim"
    assert all(p.exists() for p in young_out + young_other), "a write younger than 180 s survives"
    assert all(p.exists() for key in keep for p in planned[key]), "planned heads survive"
    assert {p.name: p.read_bytes() for key in keep for p in planned[key]} == before, (
        "another channel's planned head is untouched, byte for byte"
    )


def test_youtube_rendered_ids_keep_eight_prog_heads(tmp_path, monkeypatch):
    """YouTube arm: the ids of the panel's rendered rows are the keep set."""
    prog_dir = tmp_path / "prog"
    prog_dir.mkdir()
    monkeypatch.setattr(prog_head, "_prog_head_dir", lambda: prog_dir)
    vids = [f"yt0000000{i:02d}" for i in range(10)]
    rendered = WR.youtube_rendered_rows([_youtube_channel(vids)], archive_rows=[])
    keep = {row["vid"] for row in rendered["rows"]}
    assert len(keep) == 8

    groups = {vid: _prog_group(prog_dir, vid) for vid in vids}
    expected_bytes = sum(
        p.stat().st_size for vid, paths in groups.items() if vid not in keep for p in paths
    )

    heads, freed = prog_head.prune_prog_heads(keep)

    assert heads == 2 and freed == expected_bytes
    assert {p.name for p in prog_dir.iterdir()} == {
        p.name for vid in keep for p in groups[vid]
    }, "bin, json, noprog and hls class files all go with an unplanned id"


def test_run_pass_records_the_prune_before_captures(tmp_path, monkeypatch):
    """The WIRING: run_pass prunes to the plan and reports both counters."""
    heads_dir = tmp_path / "vod"
    heads_dir.mkdir()
    monkeypatch.setattr(vod_head, "_vod_head_dir", lambda: heads_dir)
    prog_dir = tmp_path / "prog"
    prog_dir.mkdir()
    monkeypatch.setattr(prog_head, "_prog_head_dir", lambda: prog_dir)
    channel = _twitch_channel(["9200000000"])
    vid = "9200000000"
    # A fresh, progressive head makes the planned row a zero-network skip: the
    # pass's real capture loop runs, but nothing on the wire is needed.
    bin_path, meta_path = vod_head._vod_head_paths("Twitch", vid, 0)
    _touch(bin_path, YOUNG, b"HEAD" * (64 * 1024))
    _touch(meta_path, YOUNG, json.dumps({
        "bytes": 64 * 1024, "head_seconds": 6.0,
        "source": "https://x/index.mp4",
    }).encode())
    victim = _vod_group(heads_dir, "twitch_9999999997")
    victim_bytes = sum(p.stat().st_size for p in victim)

    stats = WR.run_pass(
        saved_channels=[channel], resolve_phase=False, budget_s=5, refresh_lists=False
    )

    assert "error" not in stats, (stats, WR._last_error[-1200:])
    assert stats["fresh_skipped"] == 1, stats
    assert all(not p.exists() for p in victim)
    assert bin_path.exists() and meta_path.exists(), "the planned head was kept"
