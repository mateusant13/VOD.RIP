"""Disk tier of the warm session-snapshot cache.

The point of these tests is the contract the click path depends on: a shell
stored by one process is usable by the next, types survive JSON, and a stale
or corrupt entry MISSES instead of serving an expired googlevideo URL.
"""
from __future__ import annotations

import json
import os
import time

import pytest
from services.preview import snapshot_store


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_store, "_dir", lambda: tmp_path)
    return tmp_path


def _snapshot(**over):
    snap = {
        "session_id": "abc123",
        "cache_dir": "C:/tmp/sess",
        "master_url": "/api/preview/hls/abc123/master.m3u8",
        "entry_url": "https://cdn.example/v.m3u8",
        "platform": "YouTube",
        "http_headers": {"User-Agent": "x"},
        "allowed_hosts": {"cdn.example", "rr1.example"},
        "kind": "hls",
        "preview_audio_url": None,
        "variant_muxed": {"480": True},
        "variant_entries": [(480, "https://cdn.example/480.m3u8"), (1080, "https://cdn.example/1080.m3u8")],
        "custom_master": "#EXTM3U",
        "dash_window_hls": True,
        "vod_duration": 3600.0,
        "cached_progressive_path": None,
        "explore_yt_info": {"big": "blob"},
    }
    snap.update(over)
    return snap


def test_roundtrip_restores_set_and_tuple_types(store):
    snapshot_store.save("vid1", 480, _snapshot())

    loaded = snapshot_store.load("vid1", 480, ttl_sec=3600)

    assert loaded is not None
    assert loaded["allowed_hosts"] == {"cdn.example", "rr1.example"}
    assert loaded["variant_entries"] == [(480, "https://cdn.example/480.m3u8"),
                                         (1080, "https://cdn.example/1080.m3u8")]
    assert loaded["master_url"] == "/api/preview/hls/abc123/master.m3u8"
    assert loaded["mux_status"] == "pending"


def test_explore_yt_info_is_not_persisted(store):
    """The dict itself is not persisted — it is the field most likely to be
    unserialisable. The ONE fact the reuse path reads from it (`live_status`,
    session.py `_reuse_youtube_snapshot`) is persisted beside it instead."""
    snapshot_store.save("vid1", 480, _snapshot(explore_yt_info={"live_status": "is_live"}))

    raw = json.loads((store / "vid1_480.json").read_text(encoding="utf-8"))

    assert "explore_yt_info" not in raw["snapshot"]
    assert raw["snapshot"]["live_status"] == "is_live"


def test_live_status_survives_a_roundtrip_and_a_re_encode(store):
    """A broadcast must stay a broadcast across the disk tier.

    Measured 2026-11-09 on `4t4AQ15yj1M` (@lofigirl live): the cold resolve
    answered `is_live=true` in 1 531 ms, the same video answered `is_live=false`
    from the disk tier in 32 ms — a VOD session (30 s playlist TTL, no live-edge
    prewarm) for a broadcast. The second half of the test is the trap that came
    after the first fix: `_get_session_snapshot` promotes a disk-loaded shell into
    RAM via `_put_session_snapshot`, which SAVES it again, and that re-encode has
    no `explore_yt_info` to read — it wrote `live_status=''` over a good
    `is_live` (`4t4AQ15yj1M_720.json`, same day).
    """
    snapshot_store.save("live1", 720, _snapshot(explore_yt_info={"live_status": "is_live"}))

    promoted = snapshot_store.load("live1", 720, ttl_sec=3600)
    assert promoted is not None
    assert "explore_yt_info" not in promoted, "the disk tier drops the dict"
    assert promoted["live_status"] == "is_live"

    snapshot_store.save("live1", 720, promoted)  # the promotion re-save
    again = snapshot_store.load("live1", 720, ttl_sec=3600)

    assert again is not None
    assert again["live_status"] == "is_live", (
        "a re-encode of a disk shell must not clobber the persisted live flag"
    )
    # ...and a VOD shell must never invent one.
    snapshot_store.save("vod1", 480, _snapshot(explore_yt_info={"live_status": "was_live"}))
    assert snapshot_store.load("vod1", 480, ttl_sec=3600)["live_status"] == "was_live"


def test_expired_entry_misses_and_is_deleted(store):
    snapshot_store.save("vid1", 480, _snapshot())
    path = store / "vid1_480.json"
    body = json.loads(path.read_text(encoding="utf-8"))
    body["saved_at"] = 0  # ancient
    path.write_text(json.dumps(body), encoding="utf-8")

    assert snapshot_store.load("vid1", 480, ttl_sec=3600) is None
    assert not path.exists()


def test_closest_prefers_nearest_then_lower(store):
    snapshot_store.save("vid1", 360, _snapshot())
    snapshot_store.save("vid1", 1080, _snapshot())

    # wanting 720: both are 360 away -> the LOWER height wins (never upscale)
    assert snapshot_store.load_closest("vid1", 720, 3600)[0] == 360
    # wanting 1080 exact
    assert snapshot_store.load_closest("vid1", 1080, 3600)[0] == 1080
    # wanting 240 -> 360
    assert snapshot_store.load_closest("vid1", 240, 3600)[0] == 360


def test_corrupt_file_is_a_miss_not_a_crash(store):
    (store / "vid1_480.json").write_text("{not json", encoding="utf-8")

    assert snapshot_store.load("vid1", 480, 3600) is None
    assert snapshot_store.load_closest("vid1", 480, 3600) is None


def test_unsafe_video_id_cannot_escape_the_directory(store):
    snapshot_store.save("../../evil", 480, _snapshot())

    names = [p.name for p in store.iterdir()]
    safe = [n for n in names if n.endswith("_480.json")]
    assert safe and all("/" not in n and "\\" not in n and n.startswith("_") for n in safe)
    assert not (store.parent / "evil_480.json").exists()


def test_save_is_best_effort_when_the_directory_is_unwritable(store, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(snapshot_store.os, "replace", boom)
    snapshot_store.save("vid1", 480, _snapshot())  # must not raise
    assert snapshot_store.load("vid1", 480, 3600) is None


def test_delete_drops_one_height_or_all(store):
    snapshot_store.save("vid1", 480, _snapshot())
    snapshot_store.save("vid1", 1080, _snapshot())
    snapshot_store.save("vid2", 480, _snapshot())

    snapshot_store.delete("vid1", 480)
    assert snapshot_store.load("vid1", 480, 3600) is None
    assert snapshot_store.load("vid1", 1080, 3600) is not None

    snapshot_store.delete("vid1")
    assert snapshot_store.load("vid1", 1080, 3600) is None
    assert snapshot_store.load("vid2", 480, 3600) is not None


def test_prune_keeps_only_the_requested_videos(store):
    for vid in ("keep1", "keep2", "drop1", "drop2"):
        snapshot_store.save(vid, 480, _snapshot())

    removed = snapshot_store.prune({"keep1", "keep2"}, ttl_sec=3600)

    assert removed == 2
    assert snapshot_store.load("keep1", 480, 3600) is not None
    assert snapshot_store.load("drop1", 480, 3600) is None


def test_prune_drops_expired_files(store):
    snapshot_store.save("old", 480, _snapshot())
    path = store / "old_480.json"
    old = 0
    os.utime(path, (old, old))

    assert snapshot_store.prune(set(), ttl_sec=60) == 1


def test_load_closest_serves_the_live_rung_when_the_closer_one_died(store):
    """A dead closer height must not hide a live one rung away.

    The click path asks for the CLOSEST height and the whole point of the tier
    is to make that click instant (11 ms reuse vs 6 342 ms cold on a height
    mismatch, measured 2026-10-11). `load_closest` returns a single winner, so
    filtering the winner afterwards answered None for the WHOLE lookup as soon
    as the closest shell's googlevideo signature had expired - and a warm that
    wrote 720 and 360 next to each other loses its 720 signature first while the
    360 shell is still perfectly alive.
    """
    import time

    dead = _snapshot(
        master_url="/api/preview/hls/abc123/master.m3u8",
        entry_url=f"https://rr1.example/videoplayback?expire={int(time.time()) - 60}",
    )
    alive = _snapshot(
        master_url="/api/preview/hls/abc123/master.m3u8",
        entry_url=f"https://rr1.example/videoplayback?expire={int(time.time()) + 3600}",
    )
    snapshot_store.save("vidDead", 720, dead)
    snapshot_store.save("vidDead", 360, alive)

    got = snapshot_store.load_closest("vidDead", 720, ttl_sec=600)

    assert got is not None, "the live 360 shell must still serve the 720 click"
    stored_height, snap = got
    assert stored_height == 360, f"the dead 720 rung must be skipped, got {stored_height}"
    assert snap["entry_url"] == alive["entry_url"]


# --- the cap was a claim with no instrument (measured 2026-11-04) ----------

def test_prune_reaps_an_abandoned_tmp_file(store):
    """`os.replace` is atomic, so a surviving `.json.tmp` is a crashed write.

    `prune` globbed `*.json`, which never matches `<name>.json.tmp`, so those
    leftovers were immortal — on the click path, where the disk is hottest.
    """
    snapshot_store.save("keep1", 480, _snapshot())
    abandoned = store / "gone_480.json.tmp"
    abandoned.write_text('{"half": ', encoding="utf-8")
    old = 0
    os.utime(abandoned, (old, old))

    removed = snapshot_store.prune({"keep1"}, ttl_sec=3600)

    assert not abandoned.exists(), "an abandoned tmp must be reaped"
    assert removed == 1
    assert snapshot_store.load("keep1", 480, 3600) is not None, "the live shell stays"


def test_a_fresh_tmp_is_left_alone(store):
    """A tmp written right now may be the write in flight; prune must not race it."""
    in_flight = store / "now_480.json.tmp"
    in_flight.write_text("{}", encoding="utf-8")

    snapshot_store.prune(set(), ttl_sec=3600)

    assert in_flight.exists()


def test_save_enforces_the_file_cap_that_nothing_used_to_enforce(store, monkeypatch):
    """`_MAX_FILES` was the policy and `prune` had no production caller.

    The tier therefore grew with every distinct video ever previewed, and only
    shrank when an entry was read again after its TTL — i.e. never, for the
    long-tail a warm never touches again.
    """
    monkeypatch.setattr(snapshot_store, "_MAX_FILES", 3)
    monkeypatch.setattr(snapshot_store, "_PRUNE_EVERY_SAVES", 1)
    monkeypatch.setattr(snapshot_store, "_saves_since_prune", 0)

    # Recent mtimes (inside the TTL) so only the CAP decides what goes: the
    # order is what matters, not the clock.
    now = time.time()
    for i in range(6):
        snapshot_store.save(f"vid{i}", 480, _snapshot())
        stamp = now - (6 - i)
        os.utime(store / f"vid{i}_480.json", (stamp, stamp))

    remaining = sorted(p.name for p in store.glob("*.json"))
    assert len(remaining) == 3, f"cap not enforced: {remaining}"
    assert remaining == ["vid3_480.json", "vid4_480.json", "vid5_480.json"], (
        "the cap must keep the newest shells, not the oldest"
    )
