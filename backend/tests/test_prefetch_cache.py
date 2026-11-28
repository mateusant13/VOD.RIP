"""Instant-preview prefetch — selection math, cache-key/path logic, and the
proxy serve path (prefetched prefix served; beyond-prefix falls through).

Env vars mirror test_instant_preview.py — everything lands in scratch dirs.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

os.environ["VODRIP_ARCHIVE_DB"] = str(
    Path(tempfile.mkdtemp(prefix="prefetch-")) / "archive.db")
os.environ["VODRIP_APP_DATA"] = str(Path(tempfile.mkdtemp(prefix="prefetch-app-")))
os.environ["VODRIP_DATA_DIR"] = str(Path(tempfile.mkdtemp(prefix="prefetch-data-")))
os.environ["VODRIP_CACHE_DIR"] = str(Path(tempfile.mkdtemp(prefix="prefetch-cache-")))

import pytest  # noqa: E402

from services import prefetch_cache as pc  # noqa: E402
from services import preview_service  # noqa: E402
from services.preview import hls as hls_mod  # noqa: E402
from services.preview.session import PreviewSession  # noqa: E402

_TW = "https://www.twitch.tv/videos/1234567890"
_PL_URL = "https://cdn.example.com/vod/720p30/index-dvr.m3u8"


@pytest.fixture(autouse=True)
def _reset_platform_backoff():
    """The platform fail-streak/trip state is MODULE-GLOBAL, not per-pass.

    MEASURED 2026-11-13 (gate run on the transcribe slice, 582 passed / 1
    failed): `test_the_pass_log_reports_how_many_videos_the_cache_served`
    passed alone and in a 3-test subset but failed as the LAST test of the
    file with `caplog.text` empty — the pass produced no summary line at all.

    The cause is `test_pass_attempt_budget_includes_failures`: it fails 4
    prefetches for 4 channels, which pushes `_platform_fail_streak` to
    `PREFETCH_PLATFORM_FAIL_LIMIT` and trips `_platform_tripped_until` for
    that platform. Nothing resets it, so every later test's pass skips the
    channel at `if _platform_tripped(platform)` (prefetch_cache.py:926),
    `stats["attempted"]` stays 0, and the summary — which only logs when
    something was attempted, evicted or refused — never fires.

    A bisect over cumulative prefixes named the first bad length as 8, the
    step that added that test. Resetting the two dicts around every test makes
    each one start from the state production starts from.
    """
    pc._platform_fail_streak.clear()
    pc._platform_tripped_until.clear()
    yield
    pc._platform_fail_streak.clear()
    pc._platform_tripped_until.clear()


def _session(sid="pfx-test", vod_url=_TW, platform="Twitch", cache_dir="."):
    s = PreviewSession(
        session_id=sid,
        vod_url=vod_url,
        master_url="https://cdn.example.com/master.m3u8",
        entry_url=_PL_URL,
        platform=platform,
        http_headers={},
        allowed_hosts={"cdn.example.com"},
        cache_dir=Path(cache_dir),
        kind="hls",
        crop_start=0.0,
        crop_end=8.0,
        prefer_height=720,
    )
    preview_service._manager._sessions[sid] = s
    return s


@pytest.fixture(autouse=True)
def _cleanup_sessions():
    yield
    for sid in [k for k in preview_service._manager._sessions]:
        preview_service._manager._sessions.pop(sid, None)


def _register(session):
    preview_service._manager._sessions[session.session_id] = session
    return session


# ---------------------------------------------------------------------------
# Cache-key / path logic
# ---------------------------------------------------------------------------

def test_platform_video_id_shapes():
    s = _session(vod_url="https://www.twitch.tv/videos/2845537985")
    assert pc._platform_video_id(s) == ("twitch", "2845537985")
    s = _session(vod_url="https://www.twitch.tv/xqc/videos/2845537985")
    assert pc._platform_video_id(s) == ("twitch", "2845537985")
    s = _session(
        vod_url="https://kick.com/xqc/videos/dedcf0c6-1c74-4767-8049-9319f77fab6c",
        platform="Kick",
    )
    assert pc._platform_video_id(s) == ("kick", "dedcf0c6-1c74-4767-8049-9319f77fab6c")
    s = _session(
        vod_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", platform="YouTube"
    )
    assert pc._platform_video_id(s) == ("youtube", "dQw4w9WgXcQ")
    s = _session(vod_url="https://www.twitch.tv/clip/Slug")
    assert pc._platform_video_id(s) is None  # clip — not a VOD
    s = _session(vod_url="")
    assert pc._platform_video_id(s) is None  # live session — no vod_url
    s = _session(vod_url=_TW, platform="Kick")
    assert pc._platform_video_id(s) is None  # platform/URL mismatch


def test_segment_path_is_per_video_and_per_url(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    p1 = pc._segment_path("twitch", "111", "https://cdn/x/0.ts")
    p2 = pc._segment_path("twitch", "111", "https://cdn/x/1.ts")
    p3 = pc._segment_path("twitch", "222", "https://cdn/x/0.ts")
    assert p1 != p2 and p1 != p3
    assert p1.parent == pc._video_dir("twitch", "111")
    assert p1.name.startswith("seg_") and p1.suffix == ".bin"
    # same inputs → same path (stable key)
    assert p1 == pc._segment_path("twitch", "111", "https://cdn/x/0.ts")


def test_lookup_returns_bytes_on_hit_none_on_miss(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    seg_url = "https://cdn.example.com/vod/720p30/0.ts"
    payload = b"\x00SEGDATA\xff" * 100
    pc._video_dir("twitch", "1234567890").mkdir(parents=True)
    pc._segment_path("twitch", "1234567890", seg_url).write_bytes(payload)

    s = _session()
    assert pc.lookup_prefetched_segment(s, seg_url) == payload
    # unknown segment URL → miss (falls through upstream)
    assert pc.lookup_prefetched_segment(s, "https://cdn.example.com/vod/720p30/9.ts") is None
    # playlists never served as segments
    assert pc.lookup_prefetched_segment(s, _PL_URL) is None
    # different video id → miss
    s2 = _session(vod_url="https://www.twitch.tv/videos/999999")
    assert pc.lookup_prefetched_segment(s2, seg_url) is None


# ---------------------------------------------------------------------------
# Selection math + eviction
# ---------------------------------------------------------------------------

def _channels(*twitch_slugs):
    return [
        {"id": f"c{i}", "twitchSlug": slug}
        for i, slug in enumerate(twitch_slugs)
    ]


def test_pass_selects_top8_and_evicts_stale(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    # 11 archived VODs for the channel; only the 8 newest may be prefetched.
    # (Was 5 - the owner asked for the last 8 per channel, so the fixtures and
    # the expectations moved with PREFETCH_PER_PLATFORM; the selection/eviction
    # contract itself is unchanged.)
    rows = [{"video_id": f"10000{i}"} for i in range(1, 12)]  # 100001..100011
    calls: list[str] = []

    def _fake_query(sql, params=()):
        # emulate the real SQL's `ORDER BY started_at DESC ... LIMIT ?` (rows are
        # inserted oldest-first) — the pass must only ever see the top-8, newest
        # first; anything older is the evictor's job
        limit = params[-1] if params else None
        newest = list(reversed(rows))
        return newest[:limit] if limit else newest

    def _fake_prefetch(platform, video_id, channel):
        calls.append(video_id)
        pc._touch_manifest(platform, video_id, channel, fetched=True)  # like the real leg
        return True

    monkeypatch.setattr(pc.archive_db, "query", _fake_query)
    monkeypatch.setattr(pc, "_prefetch_video", _fake_prefetch)
    monkeypatch.setattr(pc, "PREFETCH_PER_PASS", 20)

    # Pre-existing stale dir for an OLD video that fell off the top-8, plus the
    # 8th-newest dir that must survive while it is still in the top-8.
    pc._video_dir("twitch", "100001").mkdir(parents=True)  # oldest
    pc._video_dir("twitch", "100004").mkdir(parents=True)  # 8th-newest

    stats = pc.run_prefetch_pass(_channels("xqc"))
    assert stats["fetched"] == 8
    assert stats["evicted"] >= 1
    assert calls == [f"10000{i}" for i in range(11, 3, -1)]  # top-8, newest-first
    # oldest (100001) evicted, 8th (100004) kept
    assert not (tmp_path / "prefetch/twitch/100001").exists()
    assert (tmp_path / "prefetch/twitch/100004").exists()

    # A NEWER VOD appears → the old 8th-place dir is dropped, new one fetched.
    rows.append({"video_id": "100012"})  # rows ascend oldest→newest
    calls.clear()
    stats = pc.run_prefetch_pass(_channels("xqc"))
    assert "100012" in calls
    assert stats["evicted"] >= 1
    # The old 8th-place (100004) fell off the top-8 and its prefetch is dropped;
    # 100005 is still top-8 and must survive.
    assert not (tmp_path / "prefetch/twitch/100004").exists(), (
        "out-of-top-8 prefetch must be dropped when a newer VOD appears"
    )
    assert (tmp_path / "prefetch/twitch/100005").exists()


def test_recent_video_rows_excludes_every_synthetic_live_id(monkeypatch):
    """Live-watchdog ids must never reach the selection.

    They are the NEWEST rows for a channel that is live, so they took the top-8
    slots and every attempt built `https://www.twitch.tv/videos/twitch-live-...`,
    which yt-dlp rejects (`videos does not exist`). Measured 2026-10-22: Twitch
    prefetch was 0 bytes with 33 Twitch channels saved. `channels.py:114` already
    filters all three prefixes; this module filtered only the YouTube one.
    """
    seen = {}

    def _fake_query(sql, params=()):
        seen["sql"] = sql
        return []

    monkeypatch.setattr(pc.archive_db, "query", _fake_query)
    pc._recent_video_rows("twitch", {"twitchSlug": "surtepi"})

    sql = " ".join(seen["sql"].split())
    for prefix in ("twitch-live-%", "kick-live-%", "youtube-live-%"):
        assert prefix in sql, f"{prefix} must be excluded from the prefetch selection"


def test_disabled_platform_does_not_wipe_its_healthy_cache(tmp_path, monkeypatch):
    """A platform switched OFF must not lose its cache.

    Measured 2026-10-22: with `channel_twitch_enabled=false` the pass's keep-set
    for Twitch was empty, `_evict_platform` deleted every directory, and disk
    went from 400+ MB (2026-10-14) to 0.0 MB. Turning the platform back on then
    re-warmed from nothing — the exact opposite of "instant play".
    """
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(pc.archive_db, "query", lambda sql, params=(): [{"video_id": "100009"}])
    monkeypatch.setattr(pc, "_prefetch_video", lambda platform, video_id, channel: True)
    monkeypatch.setattr(pc, "_platform_enabled", lambda channel, platform: platform != "twitch")

    kept = pc._video_dir("twitch", "kept-while-disabled")
    kept.mkdir(parents=True)
    (kept / "manifest.json").write_text('{"channel": "xqc", "fetched_at": 1.0}', encoding="utf-8")

    stats = pc.run_prefetch_pass(_channels("xqc"))

    assert kept.exists(), "a disabled platform's cache must survive the pass"
    assert stats["evicted"] == 0


def test_pass_keeps_top5_of_every_saved_channel(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    channel_rows = {
        "xqc": [{"video_id": f"a{i}"} for i in range(1, 6)],
        "loltyler1": [{"video_id": f"b{i}"} for i in range(1, 6)],
    }
    fetched: list[str] = []

    def _fake_query(sql, params=()):
        limit = params[-1] if params else None
        rows = list(channel_rows.get(params[1], []))
        return rows[:limit] if limit else rows  # impl-gate: allow-SILENT-TRUNCATION — test fake emulates SELECT LIMIT; rows outside the requested limit are not this query's population

    def _fake_prefetch(platform, video_id, channel):
        fetched.append(video_id)
        return True

    monkeypatch.setattr(pc.archive_db, "query", _fake_query)
    monkeypatch.setattr(pc, "_prefetch_video", _fake_prefetch)
    monkeypatch.setattr(pc, "PREFETCH_PER_PASS", 10)
    # Stale dir belonging to neither channel's top-5 — must be evicted.
    pc._video_dir("twitch", "orphan").mkdir(parents=True)

    stats = pc.run_prefetch_pass(_channels("xqc", "loltyler1"))
    assert stats["fetched"] == 10
    assert sorted(fetched) == sorted([f"a{i}" for i in range(1, 6)] + [f"b{i}" for i in range(1, 6)])
    assert not (tmp_path / "prefetch/twitch/orphan").exists()


def test_pass_attempt_budget_includes_failures(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    channel_rows = {
        f"channel-{i}": [{"video_id": f"video-{i}"}]
        for i in range(8)
    }
    calls: list[str] = []

    def _fake_query(sql, params=()):
        return channel_rows.get(params[1], [])

    def _failed_prefetch(platform, video_id, channel):
        calls.append(video_id)
        return False

    monkeypatch.setattr(pc.archive_db, "query", _fake_query)
    monkeypatch.setattr(pc, "_prefetch_video", _failed_prefetch)
    monkeypatch.setattr(pc, "PREFETCH_PER_PASS", 4)

    stats = pc.run_prefetch_pass(_channels(*(f"channel-{i}" for i in range(8))))

    assert calls == [f"video-{i}" for i in range(4)]
    assert stats["attempted"] == 4
    assert stats["failed"] == 4
    assert stats["fetched"] == 0


def test_hit_throttle_map_is_bounded_and_manifest_preserves_throttle(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(pc, "_hit_persist_ts", {})
    monkeypatch.setattr(pc, "PREFETCH_HIT_MAP_MAX", 4)

    for i in range(20):
        pc._note_demand("twitch", f"video-{i}")

    assert len(pc._hit_persist_ts) <= 4
    # The first key has been evicted from the optimization map. Its durable
    # manifest still prevents an immediate redundant write on a warm hit.
    pc._note_demand("twitch", "video-19")
    pc._note_demand("twitch", "video-0")
    assert pc._load_manifest("twitch", "video-19")["hits"] == 1
    assert pc._load_manifest("twitch", "video-0")["hits"] == 1


def test_hit_throttle_map_remains_bounded_under_concurrent_hits(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(pc, "_hit_persist_ts", {})
    monkeypatch.setattr(pc, "PREFETCH_HIT_MAP_MAX", 4)
    monkeypatch.setattr(pc, "_persist_hit", lambda *args: None)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: pc._note_demand("twitch", f"v{i % 32}"), range(512)))

    assert len(pc._hit_persist_ts) <= 4


def test_failed_evictions_do_not_claim_disk_was_freed(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(pc.shutil, "rmtree", lambda path, **kwargs: None)

    stale_dir = pc._video_dir("twitch", "stale")
    stale_dir.mkdir(parents=True)
    assert pc._evict_platform("twitch", set()) == 0
    assert stale_dir.exists()

    cached_dir = pc._video_dir("twitch", "over-budget")
    cached_dir.mkdir(parents=True)
    (cached_dir / "segment.bin").write_bytes(b"x" * 100_000)
    monkeypatch.setattr(pc, "PREFETCH_MAX_BYTES", 1)

    totals, _ = pc._enforce_budget()

    assert cached_dir.exists()
    assert totals["twitch"] == 0.1  # 100,000 bytes remain; no false subtraction
    assert "remains over disk budget" in caplog.text


def test_dir_size_sums_legal_tree_exactly(tmp_path):
    root = tmp_path / "twitch" / "legal"
    (root / "nested").mkdir(parents=True)
    (root / "seg_a.bin").write_bytes(b"a" * 500)
    (root / "nested" / "seg_b.bin").write_bytes(b"b" * 250)

    assert pc._dir_size(root) == 750


def test_dir_size_counts_full_legal_multi_rung_dir_exactly(tmp_path):
    """Every rung a player can ask for fits under the cap; no false eviction."""
    root = tmp_path / "twitch" / "four-rungs"
    expected = 0
    root.mkdir(parents=True)
    for rung in range(pc.PREFETCH_MAX_RUNGS):
        for j in range(pc.PREFETCH_MAX_SEGMENTS + 1):  # init + segments
            p = root / f"rung-{rung}-seg-{j}.bin"
            data = b"s" * (j + 1)
            p.write_bytes(data)
            expected += len(data)
        pl = root / f"rung-{rung}.m3u8"
        pl.write_bytes(b"#EXTM3U\n")
        expected += 8
    (root / "manifest.json").write_bytes(b"{}")
    expected += 2

    assert len(list(root.iterdir())) <= pc.PREFETCH_DIR_ENTRY_CAP
    assert pc._dir_size(root) == expected



def test_dir_size_walk_bounded_by_file_ceiling(tmp_path, monkeypatch):
    """A foreign/poisoned tree must not let the scheduler walk forever.

    RED: the original rglob visited every entry and returned its tiny true sum.
    """
    root = tmp_path / "twitch" / "poisoned"
    for i in range(pc.PREFETCH_DIR_ENTRY_CAP * 4):
        d = root / f"nested-{i // 8}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"f{i}.bin").write_bytes(b"x" * 16)

    visited = []
    real_is_file = Path.is_file

    def counting_is_file(path):
        visited.append(path)
        return real_is_file(path)

    monkeypatch.setattr(Path, "is_file", counting_is_file)

    size = pc._dir_size(root)

    # A tree four times the product's own entry ceiling is already foreign;
    # the walk must stop there, not stat hundreds of entries.
    assert len(visited) <= pc.PREFETCH_DIR_ENTRY_CAP, (
        f"walked {len(visited)} entries; cap is {pc.PREFETCH_DIR_ENTRY_CAP}"
    )
    # Truncation is explicit: a dir with more entries than the product's own
    # file ceiling is reported AT the per-VOD byte ceiling, never as a small
    # dir the budget caller would leave in place.
    assert size == pc.PREFETCH_MAX_VIDEO_BYTES, (
        f"truncated size must saturate to the per-VOD ceiling, got {size}"
    )


def test_video_due_freshness_and_failure_backoff(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    d = pc._video_dir("twitch", "v1")
    d.mkdir(parents=True)
    (d / "manifest.json").write_text('{"fetched_at": %r}' % __import__("time").time())
    assert pc._video_due("twitch", "v1") is False  # fresh — skip

    (d / "manifest.json").write_text('{"fetched_at": %r}' % (__import__("time").time() - 7200))
    assert pc._video_due("twitch", "v1") is True  # stale — refetch

    (d / "manifest.json").write_text('{"failed_at": %r}' % __import__("time").time())
    assert pc._video_due("twitch", "v1") is False  # failed recently — backoff

    (d / "manifest.json").write_text('{"failed_at": %r}' % (__import__("time").time() - 7200))
    assert pc._video_due("twitch", "v1") is True

    assert pc._video_due("twitch", "nope") is True  # never tried


# ---------------------------------------------------------------------------
# Fetch leg — prefix selection + storage
# ---------------------------------------------------------------------------

_PLAYLIST = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    '#EXT-X-MAP:URI="init.mp4"\n'
    + "".join(f"#EXTINF:2.0,\n{i}.ts\n" for i in range(8))
    + "#EXT-X-ENDLIST\n"
)


def test_prefetch_hls_leg_stores_prefix_and_playlist(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    seg_bytes = {f"https://cdn.example.com/vod/720p30/{n}.ts": f"SEG{n}".encode() * 50 for n in range(8)}
    seg_bytes["https://cdn.example.com/vod/720p30/init.mp4"] = b"INITBYTES"
    fetched: list[str] = []

    def _fake_get(session, url, range_header=None, **_kw):
        fetched.append(url)
        if url == _PL_URL:
            return _PLAYLIST.encode(), "application/vnd.apple.mpegurl", {}, 200
        body = seg_bytes.get(url)
        if body is None:
            raise RuntimeError(f"unexpected fetch {url}")
        return body, "video/mp2t", {}, 200

    monkeypatch.setattr(pc, "_http_get_bytes", _fake_get)
    s = _session(cache_dir=str(tmp_path / "sess"))
    ok = pc._prefetch_hls_leg(s, "twitch", "1234567890", {"id": "c1"})
    assert ok is True

    # 8s prefix at 2s segments = segments 0..3 (4 cover exactly 8s) + the init.
    assert fetched[0] == _PL_URL
    assert "https://cdn.example.com/vod/720p30/0.ts" in fetched
    assert "https://cdn.example.com/vod/720p30/3.ts" in fetched
    assert "https://cdn.example.com/vod/720p30/4.ts" not in fetched, (
        "beyond-prefix segments must not be fetched"
    )
    # Raw bytes stored + playable through the serve path.
    assert pc.lookup_prefetched_segment(s, "https://cdn.example.com/vod/720p30/0.ts") == seg_bytes["https://cdn.example.com/vod/720p30/0.ts"]
    assert pc.lookup_prefetched_segment(s, "https://cdn.example.com/vod/720p30/4.ts") is None
    assert pc.lookup_prefetched_segment(s, "https://cdn.example.com/vod/720p30/init.mp4") == b"INITBYTES"
    # Complete playlist stored.
    assert pc._playlist_path("twitch", "1234567890", _PL_URL).is_file()


def test_prefetch_hls_leg_growing_vod_skips_playlist(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    growing = _PLAYLIST.replace("#EXT-X-ENDLIST\n", "")  # in-progress broadcast

    def _fake_get(session, url, range_header=None, **_kw):
        if url == _PL_URL:
            return growing.encode(), "application/vnd.apple.mpegurl", {}, 200
        return b"SEG", "video/mp2t", {}, 200

    monkeypatch.setattr(pc, "_http_get_bytes", _fake_get)
    s = _session(cache_dir=str(tmp_path / "sess"))
    assert pc._prefetch_hls_leg(s, "twitch", "1234567890", {"id": "c1"}) is True
    # Segments cached, but the playlist is NOT (it keeps changing) → the
    # playlist serve path must miss and fall through upstream.
    assert pc.lookup_prefetched_segment(s, "https://cdn.example.com/vod/720p30/0.ts") == b"SEG"
    assert not pc._playlist_path("twitch", "1234567890", _PL_URL).exists()


# ---------------------------------------------------------------------------
# Proxy serve path — prefetched prefix served, beyond-prefix falls through
# ---------------------------------------------------------------------------

def _make_fetch_counter():
    state = {"calls": 0}

    def _fake_get(session, url, range_header=None, **_kw):
        state["calls"] += 1
        return b"UPSTREAM-BYTES", "video/mp2t", {"Content-Length": "13"}, 200

    return state, _fake_get


def test_proxy_segment_serves_prefetched_segment_without_upstream(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    seg_url = "https://cdn.example.com/vod/720p30/0.ts"
    pc._video_dir("twitch", "1234567890").mkdir(parents=True)
    payload = b"PREFETCHED-SEGMENT-BYTES"
    pc._segment_path("twitch", "1234567890", seg_url).write_bytes(payload)

    state, fake = _make_fetch_counter()
    monkeypatch.setattr(hls_mod, "_http_get_bytes", fake)
    _register(_session(cache_dir=str(tmp_path / "sess")))
    body, ctype, headers, status = hls_mod.proxy_segment("pfx-test", seg_url)
    assert body == payload
    assert state["calls"] == 0, "prefetched segment must not hit upstream"
    # Range request on the cached segment → 206 slice.
    body2, _ct, hdrs2, status2 = hls_mod.proxy_segment("pfx-test", seg_url, "bytes=0-3")
    assert status2 == 206 and body2 == payload[:4]
    assert hdrs2.get("Content-Range") == f"bytes 0-3/{len(payload)}"


def _write_vod_head(tmp_path, platform, vid, seg_url, payload, height=160):
    """A real head on disk: the same contract `_warm_hls` writes."""
    from services.preview import vod_head as vh

    vh._vod_head_dir().mkdir(parents=True, exist_ok=True)
    bin_path, meta_path = vh._vod_head_paths(platform, vid, height)
    bin_path.write_bytes(payload)
    meta_path.write_text(
        json.dumps(
            {
                "platform": platform,
                "vid": vid,
                "height": height,
                "total": len(payload),
                "bytes": len(payload),
                "head_seconds": 10.0,
                "segments": [
                    {"url": seg_url, "offset": 0, "length": len(payload), "seconds": 10.0}
                ],
                "media_playlist": "https://cdn.example.com/vod/160p30/pl.m3u8",
            }
        ),
        encoding="utf-8",
    )
    # A warm drops the cached index entry (`_warm_hls`); the fixture must too,
    # or a lookup made earlier in the same process keeps answering "empty".
    with vh._SEGMENT_INDEX_LOCK:
        vh._SEGMENT_INDEX.pop(f"{platform.lower()}_{vid}", None)
    return bin_path


def test_proxy_segment_serves_warmed_vod_head_without_upstream(tmp_path, monkeypatch):
    """The PLAYER's route (`proxy_segment`) must consult the warm head.

    Measured 2026-11-08: 50 requests whose URL was byte-identical to a warmed
    segment read `path=upstream` here, because only `proxy.open_segment_proxy`
    looked the head up. Twitch segments live on cloudfront.net, so this function
    IS their route.
    """
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    seg_url = "https://d1m7jfoe9zdc1j.cloudfront.net/abc_chan_1_2/160p30/0.ts"
    payload = b"WARMED-HEAD-BYTES" * 4096
    _write_vod_head(tmp_path, "Twitch", "1234567890", seg_url, payload)

    state, fake = _make_fetch_counter()
    monkeypatch.setattr(hls_mod, "_http_get_bytes", fake)
    _register(_session(cache_dir=str(tmp_path / "sess")))
    body, ctype, _hdrs, status = hls_mod.proxy_segment("pfx-test", seg_url)
    assert body == payload
    assert status == 200
    assert state["calls"] == 0, "a warmed head must not hit upstream"
    # Range inside the cached block → 206 slice of the head bytes.
    body2, _ct2, hdrs2, status2 = hls_mod.proxy_segment("pfx-test", seg_url, "bytes=0-3")
    assert status2 == 206 and body2 == payload[:4]
    assert hdrs2.get("Content-Range") == f"bytes 0-3/{len(payload)}"


def test_proxy_segment_falls_through_beyond_prefix(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    # Only segment 0 is prefetched; segment 5 (past the 8s prefix) must go
    # upstream — and unknown videos must never touch the prefetch cache.
    pc._video_dir("twitch", "1234567890").mkdir(parents=True)
    pc._segment_path("twitch", "1234567890", "https://cdn.example.com/vod/720p30/0.ts").write_bytes(b"X" * 64)

    state, fake = _make_fetch_counter()
    monkeypatch.setattr(hls_mod, "_http_get_bytes", fake)
    _register(_session(cache_dir=str(tmp_path / "sess")))
    body, _ct, _h, status = hls_mod.proxy_segment("pfx-test", "https://cdn.example.com/vod/720p30/5.ts")
    assert body == b"UPSTREAM-BYTES"
    assert status == 200
    assert state["calls"] == 1, "beyond-prefix segment must fall through to upstream"

    # Non-VOD session (live) — no prefetch lookup, straight upstream.
    state2, fake2 = _make_fetch_counter()
    monkeypatch.setattr(hls_mod, "_http_get_bytes", fake2)
    _register(_session(sid="live-test", vod_url="", platform="Twitch", cache_dir=str(tmp_path / "sess2")))
    body2, _ct, _h2, _st = hls_mod.proxy_segment("live-test", "https://cdn.example.com/vod/720p30/0.ts")
    assert body2 == b"UPSTREAM-BYTES"
    assert state2["calls"] == 1


def test_proxy_playlist_serves_prefetched_playlist(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    pc._write_playlist("twitch", "1234567890", _PL_URL, _PLAYLIST)

    state, fake = _make_fetch_counter()
    monkeypatch.setattr(hls_mod, "_http_get_bytes", fake)
    _register(_session(cache_dir=str(tmp_path / "sess")))
    body, ctype, _h, status = hls_mod.proxy_playlist("pfx-test", _PL_URL)
    assert status == 200
    assert ctype == "application/vnd.apple.mpegurl"
    assert body.lstrip().startswith(b"#EXTM3U")
    # Rewritten to this session's proxy resource URLs.
    assert b"/api/preview/hls/pfx-test/resource?id=" in body
    assert state["calls"] == 0, "prefetched playlist must not hit upstream"
    # Second request serves from the session playlist cache (same bytes).
    body2, _ct, _h2, _st2 = hls_mod.proxy_playlist("pfx-test", _PL_URL)
    assert body2 == body


def test_proxy_playlist_falls_through_for_unknown_url(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    # _fetch_and_rewrite_playlist_streaming (session.py) reads the upstream via
    # _open_upstream_stream + iter_content, NOT hls._http_get_bytes — patch the
    # module where the call actually resolves.
    import services.preview.session as _session_mod

    class _FakeResp:
        status_code = 200

        def __init__(self, body):
            self._body = body
            self.headers = {
                "Content-Length": str(len(body)),
                "Content-Type": "application/vnd.apple.mpegurl",
            }

        def iter_content(self, chunk_size=65536):
            for i in range(0, len(self._body), chunk_size):
                yield self._body[i : i + chunk_size]

        def close(self):
            pass

    calls = {"n": 0}
    original = _session_mod._open_upstream_stream

    def _fake_open(session, url, range_header=None, **_kw):
        calls["n"] += 1
        return _FakeResp(b"#EXTM3U\n#EXT-X-ENDLIST\n")

    _session_mod._open_upstream_stream = _fake_open
    try:
        _register(_session(cache_dir=str(tmp_path / "sess")))
        body, _ct, _h, status = hls_mod.proxy_playlist("pfx-test", _PL_URL)
        assert body == b"#EXTM3U\n#EXT-X-ENDLIST\n"
        assert status == 200
        assert calls["n"] == 1, "unknown playlist must fall through to upstream"
    finally:
        _session_mod._open_upstream_stream = original


# ---------------------------------------------------------------------------
# Why a click was NOT served from prefetch (the other half of the hit line)
# ---------------------------------------------------------------------------

def _miss_lines(caplog):
    return [r.getMessage() for r in caplog.records if "prefetch not used" in r.getMessage()]


def test_segment_miss_is_explained_once_naming_the_reason(tmp_path, monkeypatch, caplog):
    """A 0-hit session must say WHY, once per (session, kind).

    Measured 2026-10-22: a real click on a prefetched Twitch VOD produced zero
    hit lines, and the log could not distinguish "this session has no video id"
    from "never prefetched" from "the requested URL is not one of the stored
    ones". Those need different fixes, so the miss half has to be visible.
    """
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    caplog.set_level("INFO", logger=pc.logger.name)
    s = _session(sid="pfx-miss-nocov", vod_url="https://www.twitch.tv/videos/777")

    # nothing was ever prefetched for this video
    assert pc.lookup_prefetched_segment(s, "https://cdn.example.com/vod/720p30/0.ts") is None
    assert pc.lookup_prefetched_segment(s, "https://cdn.example.com/vod/720p30/1.ts") is None
    lines = _miss_lines(caplog)
    assert len(lines) == 1, f"expected one explanation, got {lines!r}"
    assert "reason=video-not-prefetched" in lines[0]
    assert "session=pfx-miss-nocov" in lines[0]
    # the log never carries a query string (signed URLs)
    assert "?" not in lines[0].split("vod=")[1].split(" ")[0]


def test_segment_miss_reports_url_not_stored_with_coverage_count(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    caplog.set_level("INFO", logger=pc.logger.name)
    seg_url = "https://cdn.example.com/vod/720p30/0.ts"
    pc._video_dir("twitch", "1234567890").mkdir(parents=True)
    pc._segment_path("twitch", "1234567890", seg_url).write_bytes(b"SEG")

    s = _session(sid="pfx-miss-url", vod_url="https://www.twitch.tv/videos/1234567890")
    # A segment the prefix does hold is a hit, not a miss.
    assert pc.lookup_prefetched_segment(s, seg_url) == b"SEG"
    assert _miss_lines(caplog) == []
    # A later segment of the same VOD is a legitimate miss PAST the prefix.
    assert pc.lookup_prefetched_segment(s, "https://cdn.example.com/vod/720p30/57.ts") is None
    lines = _miss_lines(caplog)
    assert len(lines) == 1
    assert "reason=url-not-stored" in lines[0]
    assert "stored_segments=1" in lines[0]


def test_miss_without_a_video_id_is_reported_for_vod_sessions_only(tmp_path, monkeypatch, caplog):
    """Live/clip sessions have no video id by design - only a VOD session that
    cannot be keyed is worth a line."""
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    caplog.set_level("INFO", logger=pc.logger.name)

    live = _session(sid="pfx-miss-live", vod_url="", platform="Twitch")
    assert pc.lookup_prefetched_segment(live, "https://cdn.example.com/live/0.ts") is None
    assert _miss_lines(caplog) == []

    clip = _session(sid="pfx-miss-clip", vod_url="https://www.twitch.tv/cellbit/clip/Abc", platform="Twitch")
    assert pc.lookup_prefetched_segment(clip, "https://cdn.example.com/clip/0.ts") is None
    lines = _miss_lines(caplog)
    assert len(lines) == 1
    assert "reason=no-video-id" in lines[0]
    assert "session=pfx-miss-clip" in lines[0]


def test_playlist_miss_reports_the_completion_gate(tmp_path, monkeypatch, caplog):
    """A growing VOD's playlist is stored-but-never-served; say so instead of
    silently missing."""
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    caplog.set_level("INFO", logger=pc.logger.name)
    growing = "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:EVENT\n#EXTINF:10.0,\n0.ts\n"
    pc._write_playlist("twitch", "1234567890", _PL_URL, growing)

    s = _session(sid="pfx-miss-growing", vod_url="https://www.twitch.tv/videos/1234567890")
    assert pc.lookup_prefetched_playlist(s, _PL_URL) is None
    lines = _miss_lines(caplog)
    assert len(lines) == 1
    assert "kind=playlist" in lines[0]
    assert "reason=not-complete" in lines[0]


def test_prefetch_stores_the_ladder_the_preview_pins_not_a_repick(tmp_path, monkeypatch):
    """The fetch leg must store the variant the CLICK will request.

    Measured 2026-10-22 on a real Twitch VOD: the prefetch held
    `.../<hash>/chunked/0.ts` while every preview session asked for
    `.../<hash>/720p60/0.ts`, so the cache never served a click and logged
    `prefetch not used: reason=url-not-stored` with `stored_segments=1`.

    Root cause: the throwaway fetch session was built with NO variant_entries, so
    `_resolve_preview_entry` re-parsed the master and picked a different rung than
    the resolver's ladder the preview session receives. This test pins the ladder
    through: with variant_entries supplied, the fetch must go straight to the
    pinned media playlist and store ITS segments.
    """
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    base = "https://cdn.example.com/vod/ABCDEF_cellbit_1_2"
    master = f"{base}/chunked/index-dvr.m3u8"
    pinned = f"{base}/720p60/index-dvr.m3u8"
    # The master lists BOTH ladders - the re-pick lands on `chunked`, the ladder
    # the resolver hands the preview session is `720p60`.
    master_text = (
        "#EXTM3U\n"
        f'#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1280x720\n{base}/chunked/index-dvr.m3u8\n'
        f'#EXT-X-STREAM-INF:BANDWIDTH=2,RESOLUTION=1280x720\n{base}/720p60/index-dvr.m3u8\n'
    )
    pinned_text = (
        "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-TARGETDURATION:10\n"
        "#EXTINF:10.000,\n0.ts\n#EXTINF:10.000,\n1.ts\n#EXT-X-ENDLIST\n"
    )
    fetched: list[str] = []

    def _fake_get(session, url, range_header=None, **_kw):
        fetched.append(url)
        if url == master:
            return master_text.encode(), "application/vnd.apple.mpegurl", {}, 200
        if url == pinned:
            return pinned_text.encode(), "application/vnd.apple.mpegurl", {}, 200
        if url.endswith(".ts"):
            return b"PINNED-SEG", "video/mp2t", {}, 200
        raise RuntimeError(f"unexpected fetch {url}")

    monkeypatch.setattr(pc, "_http_get_bytes", _fake_get)
    monkeypatch.setattr(
        pc,
        "resolve_stream_info",
        lambda url, prefer_height=720: (
            master,
            {},
            "twitch",
            [{"height": 720, "url": pinned}, {"height": 1080, "url": f"{base}/1080p60/index-dvr.m3u8"}],
            "hls",
            None,
        ),
    )

    ok = pc._prefetch_video("twitch", "2890115366", {"id": "c1"})
    assert ok is True
    assert fetched[0] == pinned, f"fetch leg must start at the pinned ladder, not {fetched[0]}"
    assert master not in fetched
    # The bytes the browser will ask for are now on disk.
    assert pc._segment_path("twitch", "2890115366", f"{base}/720p60/0.ts").is_file()
    assert pc._playlist_path("twitch", "2890115366", pinned).is_file()
    # And nothing was stored under the ladder the preview never requests.
    assert not pc._segment_path("twitch", "2890115366", f"{base}/chunked/0.ts").is_file()


# ---------------------------------------------------------------------------
# PS30: the cache must be able to say it SERVED, not just that it filled
# ---------------------------------------------------------------------------


def test_the_pass_log_reports_how_many_videos_the_cache_served(
    tmp_path, monkeypatch, caplog
):
    """The manifest ``hits`` counter was written by the serve path and read by
    nobody: the only evidence that the prefix cache answered a click was one log
    line per preview session, so "cache running" and "cache serving" looked the
    same from outside. The pass summary now carries served/total."""
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    served = pc._video_dir("twitch", "100001")
    served.mkdir(parents=True)
    (served / "seg_a.bin").write_bytes(b"a")
    (served / "manifest.json").write_text(json.dumps({"fetched_at": 1.0, "hits": 3}))
    never = pc._video_dir("twitch", "100002")
    never.mkdir(parents=True)
    (never / "seg_b.bin").write_bytes(b"b")
    (never / "manifest.json").write_text(json.dumps({"fetched_at": 2.0}))

    # Both planted dirs must stay inside the channel's current top-8, or the
    # pass's own stale sweep deletes them before the budget walk reads them.
    monkeypatch.setattr(
        pc.archive_db, "query",
        lambda sql, params=(): [{"video_id": "100001"}, {"video_id": "100002"}],
    )
    monkeypatch.setattr(pc, "_prefetch_video", lambda platform, video_id, channel: False)
    caplog.set_level(logging.INFO, logger=pc.__name__)

    pc.run_prefetch_pass(_channels("xqc"))

    summary = [r.getMessage() for r in caplog.records if "prefetch pass:" in r.getMessage()]
    assert summary, caplog.text
    assert "served=1/2 videos receipts=3" in summary[-1], summary[-1]

