"""An OPENED row ("recente") is warm first and is never ranked or pruned away.

Owner order 2026-11-26: "eu testei nos recentes, entao era pra começo deles
serem warm entao era pra ser instantaneo" and "videos ou vods tambem tao
levando mais que 3 segundos".

MEASURED on the live server the same day:
* a COLD open of Kick VOD `6060da49` cost 3 000 ms (resolve 109 ms, master
  687 ms, media 625 ms, first segment 1 578 ms) while the SAME row with its
  head on disk answered create=30-110 ms / total 171-250 ms;
* the plan put ALL 432 clip rows before the first long-form row, and a pass
  captures ~19 rows, so a long-form "recente" was never reached;
* the click path called `kickoff_vod_head_warm` ZERO times, so opening a row
  wrote nothing that the next open could read;
* 680 of the 831 heads a pass had captured were gone from the tier hours
  later, i.e. the newest-8 prune took back exactly what a click needed.

These arms drive the REAL planner and the REAL prune against REAL files; only
the two head directories are re-pointed at tmp dirs and the network warm is
replaced by a recorder (the wiring is the claim, not the fetch).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from services.preview import vod_head
from services.preview import warm_refresher as WR

AGED = 900.0
YOUNG = 10.0


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """Both tiers and the pass state point at tmp: nothing touches H:."""
    heads = tmp_path / "vod"
    heads.mkdir()
    prog = tmp_path / "prog"
    prog.mkdir()
    monkeypatch.setattr(vod_head, "_vod_head_dir", lambda: heads)
    from services.preview import prog_head

    monkeypatch.setattr(prog_head, "_prog_head_dir", lambda: prog)
    monkeypatch.setenv("VODRIP_VOD_WARM_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    return {"vod": heads, "prog": prog, "state": tmp_path / "state.json"}


def _touch(path: Path, age_s: float, body: bytes) -> None:
    path.write_bytes(body)
    stamp = time.time() - age_s
    os.utime(path, (stamp, stamp))


def _twitch_channel(name: str, vids) -> dict:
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


def _clip_channel(name: str, slugs) -> dict:
    return {
        "id": name,
        "displayName": name,
        "clipVideos": [
            {
                "platform": "Twitch",
                "url": f"https://clips.twitch.tv/{slug}",
                "created_at": f"2026-11-22T13:{i:02d}:00Z",
                "title": f"clip {i}",
                "duration": 30,
                "content_kind": "clip",
            }
            for i, slug in enumerate(slugs)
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


# --- the note ---------------------------------------------------------------

def test_opening_a_row_records_it_and_warms_its_head(monkeypatch):
    """`note_preview_resolve` is the click's ONE writer: state AND a head warm."""
    calls: list = []
    monkeypatch.setattr(
        vod_head, "kickoff_vod_head_warm",
        lambda url, height=720, platform="", resolved=None: calls.append(
            (url, height, platform)
        ),
    )
    url = "https://www.twitch.tv/chan/videos/7770000001"

    key = WR.note_preview_resolve(url, "Twitch")

    assert key == "twitch_7770000001", key
    assert calls == [(url, 720, "Twitch")], calls
    state = json.loads(Path(os.environ["VODRIP_VOD_WARM_STATE"]).read_text("utf-8"))
    assert "twitch_7770000001" in state["opened"], state
    # NEGATIVE ARM: a URL with no warmable identity writes nothing at all, so
    # this test cannot pass on a note that records every click blindly.
    assert WR.note_preview_resolve("https://www.youtube.com/watch?v=abc", "YouTube") is None
    state = json.loads(Path(os.environ["VODRIP_VOD_WARM_STATE"]).read_text("utf-8"))
    assert "youtube_abc" not in state["opened"], state


def test_the_opened_map_is_bounded_on_both_axes(monkeypatch):
    """A cache with a declared byte cap, not a ledger: 24 h and `OPENED_MAX`."""
    now = time.time()
    stale = {"twitch_1": now - WR.OPENED_TTL_SEC - 1}
    assert WR._prune_opened(stale, now) == {}, "an old open is forgotten"

    many = {f"twitch_{i}": now - i for i in range(WR.OPENED_MAX + 20)}
    kept = WR._prune_opened(many, now)
    assert len(kept) == WR.OPENED_MAX, len(kept)
    assert "twitch_0" in kept, "the newest opens survive the cap"


# --- the plan ---------------------------------------------------------------

def test_an_opened_row_beats_the_clip_queue(monkeypatch):
    """The plan emits the opened row FIRST, whatever its rank or kind.

    MEASURED 2026-11-26: the plan ordered all 432 clip rows before the first
    long-form row and a pass captures ~19, so the owner's clicked VOD was never
    reached. Without `opened`, this plan answers the clip first.
    """
    clips = _clip_channel("clips", [f"clipslug{i:03d}" for i in range(8)])
    vods = _twitch_channel("chan", [f"88800000{i:02d}" for i in range(8)])
    channels = [clips, vods]

    plain = WR.build_plan(channels, opened={})
    assert plain["rows"][0]["key"].startswith("twitch_clip"), plain["rows"][0]["key"]

    opened = {"twitch_8880000005": time.time()}
    plan = WR.build_plan(channels, opened=opened)

    assert plan["rows"][0]["key"] == "twitch_8880000005", [
        r["key"] for r in plan["rows"][:4]
    ]
    assert plan["stats"]["opened"] == 1, plan["stats"]
    # NOTHING IS LOST: reordering is not dropping.
    assert {r["key"] for r in plan["rows"]} == {r["key"] for r in plain["rows"]}


def test_an_opened_row_past_the_rank_ceiling_is_still_planned():
    """Rank 9 of a platform is beyond `PLAN_PER_PLATFORM` — until it is opened."""
    vids = [f"99900000{i:02d}" for i in range(10)]
    channels = [_twitch_channel("chan", vids)]
    # `_twitch_channel` stamps index 0 oldest, so index 0 is rank 9 of ten.
    opened_key = "twitch_9990000000"

    assert opened_key not in {
        r["key"] for r in WR.build_plan(channels, opened={})["rows"]
    }, "rank 9 is beyond the per-platform budget; the fixture would prove nothing"

    plan = WR.build_plan(channels, opened={opened_key: time.time()})

    assert plan["rows"][0]["key"] == opened_key, [r["key"] for r in plan["rows"][:3]]
    assert plan["stats"]["beyond_rank"] == 1, plan["stats"]


# --- the prune --------------------------------------------------------------

def test_the_prune_keeps_an_opened_head_outside_the_plan(_isolated_state):
    """An opened row's head is NOT evicted for being absent from the plan.

    The keep set was the plan alone, so a row the owner clicked and the plan
    had rotated out lost its bytes on the next pass — measured 2026-11-26: 680
    of 831 captured heads were gone from the tier hours later.
    """
    heads = _isolated_state["vod"]

    victim = _vod_group(heads, "twitch_5550000097")
    victim_bytes = sum(p.stat().st_size for p in victim)

    # CONTROL: the plan alone deletes it (so the fix is what keeps it).
    heads_removed, freed = WR._prune_pass_heads(
        ["twitch_5550000001"], [], extra_keys=()
    )
    assert (heads_removed, freed) == (1, victim_bytes), (heads_removed, freed)
    assert all(not p.exists() for p in victim)

    kept = _vod_group(heads, "twitch_5550000098")
    heads_removed, freed = WR._prune_pass_heads(
        ["twitch_5550000001"], [], extra_keys={"twitch_5550000098"}
    )
    assert (heads_removed, freed) == (0, 0), (heads_removed, freed)
    assert all(p.exists() for p in kept), "an opened head is exempt from the rank rule"


# --- the pass (wiring) ------------------------------------------------------

def test_run_pass_plans_the_opened_row_first_and_keeps_its_head(_isolated_state):
    """The WIRING: `run_pass` reads the opened map and hands it to BOTH halves."""
    heads = _isolated_state["vod"]

    clips = _clip_channel("clips", [f"clipslug{i:03d}" for i in range(8)])
    vods = _twitch_channel("chan", [f"77700000{i:02d}" for i in range(3)])
    opened_key = "twitch_7770000002"
    # A FRESH head on the opened row: the pass must answer `fresh_skipped` for
    # it (a zero-network pass), and the prune must not take the files away.
    bin_path, meta_path = vod_head._vod_head_paths("Twitch", "7770000002", 0)
    _touch(bin_path, YOUNG, b"HEAD" * (64 * 1024))
    _touch(meta_path, YOUNG, json.dumps({
        "bytes": 64 * 1024, "head_seconds": 6.0, "source": "https://x/index.mp4",
    }).encode())
    opened = _vod_group(heads, "twitch_7770000099")
    victim = _vod_group(heads, "twitch_7770000098")
    WR._save_state({"opened": {
        opened_key: time.time(),
        # Not in any saved list, so not planned — still the owner's open.
        "twitch_7770000099": time.time(),
    }})

    stats = WR.run_pass(
        saved_channels=[clips, vods],
        resolve_phase=False,
        budget_s=5,
        refresh_lists=False,
    )

    assert "error" not in stats, (stats, WR._last_error[-800:])
    assert stats["plan_opened"] == 1, stats
    assert all(p.exists() for p in opened), "the opened row's head survived"
    assert all(not p.exists() for p in victim), "an unplanned, unopened head did not"
    assert bin_path.exists() and meta_path.exists(), "the fresh head is still there"
