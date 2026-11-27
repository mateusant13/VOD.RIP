"""Real, scratch-scoped probes for the `vod-preview` rows of harness/angulos.tsv.

Every subcommand measures one property of the VOD preview path with the product's
own code. `--wrong` drives the SAME surface from the failing side. All disk writes
are routed to a fresh temp dir via VODRIP_DATA_DIR / VODRIP_ARCHIVE_DB, so no row
can touch the app's ledger or archive DB.

    py -3 scripts/vod_preview_probe.py cache-decay
    py -3 scripts/vod_preview_probe.py cache-decay --wrong
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "backend"))

# Per-process scratch: an explicit env for every arm, never the app's DB.
_SCRATCH = tempfile.mkdtemp(prefix="vod-preview-angles-")
os.environ["VODRIP_DATA_DIR"] = _SCRATCH
os.environ["VODRIP_ARCHIVE_DB"] = str(Path(_SCRATCH) / "archive.db")

TWITCH_URL = "https://www.twitch.tv/somechannel/videos/7654321"
KICK_URL = "https://kick.com/somechannel/videos/8f14e45f-ceea-467f-a5b5-0a1b2c3d4e5f"


def evidence(angle: str, detail: str) -> int:
    print(f"EVIDENCE {angle} {detail}")
    return 0


def negative(angle: str, detail: str) -> int:
    print(f"NEG {angle} {detail}")
    return 0


def a3(wrong: bool) -> int:
    """Repeated warm reads reuse the resolve; a cold read does not."""
    from services import twitch_gql_service as gql

    gql._VOD_PLAYBACK_CACHE.clear()
    calls: list[str] = []
    original = gql._resolve_vod_playback_uncached

    def fake(vid, url, origin):
        calls.append(vid)
        return ("https://cdn.example/cold.m3u8", {}, [])

    gql._resolve_vod_playback_uncached = fake
    try:
        if wrong:
            for _ in range(5):
                gql.get_vod_playback_sync(TWITCH_URL, origin="user")
            assert len(calls) == 5, calls
            return negative("A3", f"cold_resolver_calls={len(calls)}")
        gql._vod_cache_put("7654321", ("https://cdn.example/warm.m3u8", {}, []))
        bodies = [gql.get_vod_playback_sync(TWITCH_URL, origin="user")[0] for _ in range(5)]
        assert not calls, calls
        assert all(b == "https://cdn.example/warm.m3u8" for b in bodies), bodies
        return evidence("A3", f"warm_resolver_calls={len(calls)} reads={len(bodies)}")
    finally:
        gql._resolve_vod_playback_uncached = original
        gql._VOD_PLAYBACK_CACHE.clear()


def a4(wrong: bool) -> int:
    """A body that keeps yielding re-stamps activity; one that stops does not."""
    import routers.preview as rp
    import services.user_activity as ua

    stamps: list[int] = []
    original = ua.mark_user_activity
    window = rp._WATCH_STAMP_SEC
    ua.mark_user_activity = lambda: stamps.append(1)
    rp._WATCH_STAMP_SEC = 999.0 if wrong else 0.0
    try:
        body = rp._watching_stream(iter([b"seg0", b"seg1"]))
        chunks = list(body)
        assert len(chunks) == 2, chunks
        if wrong:
            assert not stamps, stamps
            return negative("A4", f"paused_stamps={len(stamps)} chunks={len(chunks)}")
        assert len(stamps) == 2, stamps
        return evidence("A4", f"resumed_stamps={len(stamps)} chunks={len(chunks)}")
    finally:
        ua.mark_user_activity = original
        rp._WATCH_STAMP_SEC = window


def a5(wrong: bool) -> int:
    """A tripped Kick gate refuses auto egress; clearing it lets it through."""
    from services import kick_gate as kg

    kg.clear_kick_gate()
    try:
        for _ in range(kg._GATE_TRIP_COUNT):
            kg.note_kick_gate_event("rate limit", origin="auto")
        assert kg.kick_gate_active("auto")
        if wrong:
            assert kg.admit_request("auto") is False
            return negative("A5", "frozen_auto_admit=denied")
        assert kg.admit_request("auto") is False
        kg.clear_kick_gate()
        assert not kg.kick_gate_active("auto")
        assert kg.admit_request("auto") is True
        return evidence("A5", "freeze_denied_thaw_admitted")
    finally:
        kg.clear_kick_gate()


def a6(wrong: bool) -> int:
    """Repeated warms of one URL coalesce; distinct cache-bust keys do not."""
    import routers.preview as rp

    rp._warm_recent.clear()
    try:
        urls = [
            "https://www.twitch.tv/c/videos/42?t=1",
            "https://www.twitch.tv/c/videos/42?t=2",
            "https://www.twitch.tv/c/videos/42?t=3",
        ]
        if wrong:
            kept, dropped = rp._warm_coalesce(urls)
            assert len(kept) == 3 and dropped == 0, (kept, dropped)
            return negative("A6", f"distinct_keys kept={len(kept)} dropped={dropped}")
        kept, dropped = rp._warm_coalesce([urls[0], urls[0], urls[0]])
        assert len(kept) == 1 and dropped == 2, (kept, dropped)
        return evidence("A6", f"same_key kept={len(kept)} dropped={dropped}")
    finally:
        rp._warm_recent.clear()


def a8(wrong: bool) -> int:
    """A VOD row's source switch changes the platform identity; a non-VOD has none."""
    from services.preview.vod_head import vod_identity

    twitch = vod_identity(TWITCH_URL)
    kick = vod_identity(KICK_URL)
    assert twitch == ("Twitch", "7654321"), twitch
    assert kick == ("Kick", "8f14e45f-ceea-467f-a5b5-0a1b2c3d4e5f"), kick
    if wrong:
        other = vod_identity("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert other is None, other
        return negative("A8", "non_vod_identity=none")
    return evidence("A8", f"twitch={twitch[0]} kick={kick[0]}")


def a9(wrong: bool) -> int:
    """An open VOD playlist over its age bound is never served as truth."""
    from services.preview import vod_head as vh

    open_body = "#EXTM3U\n#EXTINF:6,\nseg0.ts\n"
    complete = open_body + "#EXT-X-ENDLIST\n"
    if wrong:
        served = vh._playlist_servable(open_body, 1.0, open_certified=False)
        assert served is False, served
        return negative("A9", "uncertified_open=rejected")
    stale = vh._playlist_servable(open_body, 1e9, open_certified=True)
    fresh = vh._playlist_servable(open_body, 1.0, open_certified=True)
    done = vh._playlist_servable(complete, 1.0, open_certified=False)
    assert stale is False and fresh is True and done is True, (stale, fresh, done)
    return evidence("A9", "stale_open=rejected fresh_open=served complete=served")


def a11(wrong: bool) -> int:
    """An absent head is reported as `ready:false`, not as a missing dependency."""
    import json
    from services.preview import vod_head as vh

    if wrong:
        base, meta = vh._vod_head_paths("Twitch", "7654321", 480)
        base.parent.mkdir(parents=True, exist_ok=True)
        base.write_bytes(b"x" * 65536)
        meta.write_text(json.dumps({"bytes": 65536, "head_seconds": 6.0, "height": 480}), encoding="utf-8")
        vh.invalidate_head_index()
        out = vh.vod_head_status(TWITCH_URL, "twitch")
        assert out["ready"] is True, out
        return negative("A11", f"seeded_head_ready={out['ready']}")
    out = vh.vod_head_status("https://example.com/not-a-vod", "")
    assert out["ready"] is False, out
    return evidence("A11", f"absent_head_ready={out['ready']}")


def a12(wrong: bool) -> int:
    """Four concurrent callers of one VOD join a single resolve."""
    import threading

    from services import twitch_gql_service as gql

    gql._VOD_PLAYBACK_CACHE.clear()
    gql._VOD_INFLIGHT.clear()
    calls: list[str] = []
    original = gql._resolve_vod_playback_uncached

    def fake(vid, url, origin):
        calls.append(vid)
        time.sleep(0.05)
        value = ("https://cdn.example/m.m3u8", {}, [])
        gql._vod_cache_put(vid, value)
        return value

    gql._resolve_vod_playback_uncached = fake
    try:
        barrier = threading.Barrier(4)
        results: list[str] = []

        def caller(force: bool):
            barrier.wait()
            results.append(gql.get_vod_playback_sync(TWITCH_URL, origin="user",
                                                     force_refresh=force)[0])

        threads = [threading.Thread(target=caller, args=(wrong,)) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert len(results) == 4, results
        if wrong:
            assert len(calls) == 4, calls
            return negative("A12", f"forced_clients=4 resolvers={len(calls)}")
        assert len(calls) == 1, calls
        assert not gql._VOD_INFLIGHT, gql._VOD_INFLIGHT
        return evidence("A12", f"clients=4 resolvers={len(calls)}")
    finally:
        gql._resolve_vod_playback_uncached = original
        gql._VOD_PLAYBACK_CACHE.clear()
        gql._VOD_INFLIGHT.clear()


def a13(wrong: bool) -> int:
    """A saved session shell round-trips through the disk tier; a missing one does not."""
    from services.preview import snapshot_store as ss

    if wrong:
        assert ss.load("never-saved-vod", 360, 3600) is None
        return negative("A13", "missing_shell=None")
    shell = {"master_url": "https://cdn.example/master.m3u8",
             "entry_url": "https://cdn.example/entry.m3u8",
             "variant_entries": [[360, "https://cdn.example/360.m3u8"]]}
    ss.save("7654321", 360, shell)
    loaded = ss.load("7654321", 360, 3600)
    assert loaded and loaded["master_url"] == shell["master_url"], loaded
    return evidence("A13", "disk_roundtrip=ok")


def a14(wrong: bool) -> int:
    """Changing the data-dir setting changes the root preview files live under."""
    from services.disk_hygiene import data_dir
    from services.preview._state import preview_root

    original = os.environ.get("VODRIP_DATA_DIR")
    try:
        if wrong:
            os.environ["VODRIP_DATA_DIR"] = str(Path(_SCRATCH) / "config-arm")
            assert preview_root() == Path(_SCRATCH) / "config-arm" / "kd_preview"
            return negative("A14", "changed_root=kd_preview under config-arm")
        os.environ["VODRIP_DATA_DIR"] = str(Path(_SCRATCH) / "baseline")
        before = preview_root()
        os.environ["VODRIP_DATA_DIR"] = str(Path(_SCRATCH) / "changed")
        after = preview_root()
        assert before != after and after == Path(_SCRATCH) / "changed" / "kd_preview"
        assert data_dir() == Path(_SCRATCH) / "changed"
        return evidence("A14", f"root_before={before.parent.name} root_after={after.parent.name}")
    finally:
        if original is None:
            os.environ.pop("VODRIP_DATA_DIR", None)
        else:
            os.environ["VODRIP_DATA_DIR"] = original


def a15(wrong: bool) -> int:
    """Preview error copy stays English under a non-English LANG (single-locale contract)."""
    import routers.preview as rp

    original = os.environ.get("LANG")
    os.environ["LANG"] = "pt_BR.UTF-8"
    try:
        msg = rp._preview_user_message(Exception("Preview resolve failed"))
        if wrong:
            assert "Falha" not in msg, msg
            return negative("A15", "no_translated_copy=English")
        assert "Preview resolve failed" in msg, msg
        return evidence("A15", "locale=pt_BR copy=English")
    finally:
        if original is None:
            os.environ.pop("LANG", None)
        else:
            os.environ["LANG"] = original


def a16(wrong: bool) -> int:
    """The VOD playback cache enforces its entry ceiling and evicts the oldest."""
    from services import twitch_gql_service as gql

    gql._VOD_PLAYBACK_CACHE.clear()
    try:
        for i in range(gql._VOD_PLAYBACK_CACHE_MAX + 20):
            gql._vod_cache_put(f"vod{i}", (f"https://cdn.example/{i}", {}, []))
        stats = gql.vod_playback_cache_stats()
        assert stats["vod_playback_cache_entries"] <= stats["vod_playback_cache_max"], stats
        if wrong:
            assert gql.vod_playback_is_cached("vod0") is False
            return negative("A16", "oldest_entry=evicted")
        assert stats["vod_playback_cache_entries"] == stats["vod_playback_cache_max"], stats
        return evidence("A16", f"entries={stats['vod_playback_cache_entries']} "
                               f"ceiling={stats['vod_playback_cache_max']}")
    finally:
        gql._VOD_PLAYBACK_CACHE.clear()


def a17(wrong: bool) -> int:
    """A bad input reports a typed error while a failed cache probe stays quiet."""
    from services import twitch_gql_service as gql

    if wrong:
        try:
            gql.get_vod_playback_sync("not-a-vod", origin="user")
        except ValueError as exc:
            assert "Not a Twitch VOD URL" in str(exc), str(exc)
            return negative("A17", "invalid_url=ValueError")
        raise AssertionError("invalid URL was accepted")
    assert gql.vod_playback_is_cached("not-a-vod") is False
    return evidence("A17", "bad_url=no_raise false")


def a18(wrong: bool) -> int:
    """A real cache hit needs no resolver; a forced refresh does (mock resolver)."""
    from services import twitch_gql_service as gql

    gql._VOD_PLAYBACK_CACHE.clear()
    calls: list[str] = []
    original = gql._resolve_vod_playback_uncached

    def fake(vid, url, origin):
        calls.append(vid)
        return ("https://cdn.example/forced.m3u8", {}, [])

    gql._resolve_vod_playback_uncached = fake
    try:
        gql._vod_cache_put("7654321", ("https://cdn.example/real-cache.m3u8", {}, []))
        out = gql.get_vod_playback_sync(TWITCH_URL, origin="user",
                                        force_refresh=wrong)[0]
        if wrong:
            assert len(calls) == 1 and out.endswith("forced.m3u8"), (calls, out)
            return negative("A18", f"mock_resolver_calls={len(calls)} forced=1")
        assert not calls and out.endswith("real-cache.m3u8"), (calls, out)
        return evidence("A18", f"real_cache_hit=1 mock_resolver_calls={len(calls)}")
    finally:
        gql._resolve_vod_playback_uncached = original
        gql._VOD_PLAYBACK_CACHE.clear()


def a21(wrong: bool) -> int:
    """Unplanned old VOD heads are pruned; in-flight fresh ones get a grace."""
    import os
    import time as _time

    from services.preview import vod_head as vh

    root = vh._vod_head_dir()
    root.mkdir(parents=True, exist_ok=True)
    name = "twitch_probe_vod_480.bin"
    target = root / name
    target.write_bytes(b"x" * 32)
    age = 0.0 if wrong else 1000.0
    old = _time.time() - age
    os.utime(target, (old, old))
    try:
        heads, freed = vh.prune_vod_heads({"twitch_keep_480"}, min_age_sec=10.0)
        if wrong:
            assert heads == 0, heads
            return negative("A21", f"fresh_head_pruned={heads}")
        assert heads >= 1 and freed >= 32, (heads, freed)
        return evidence("A21", f"old_heads_pruned={heads} bytes={freed}")
    finally:
        target.unlink(missing_ok=True)
        vh.invalidate_head_index()


def a22(wrong: bool) -> int:
    """A seek past the cached head falls through; a seek inside it is served."""
    from services.preview.proxy import _range_satisfiable

    data = b"x" * 1024
    if wrong:
        assert _range_satisfiable(data, "bytes=10-99") is True
        return negative("A22", "inside_window=served")
    assert _range_satisfiable(data, "bytes=9999-10000") is False
    return evidence("A22", "past_window=fallthrough")


def a23(wrong: bool) -> int:
    """A second save of the same shell wins; a different tier stays absent."""
    from services.preview import snapshot_store as ss

    first = {"master_url": "https://cdn.example/first.m3u8"}
    second = {"master_url": "https://cdn.example/second.m3u8"}
    ss.save("9988776", 360, first)
    ss.save("9988776", 360, second)
    if wrong:
        assert ss.load("9988776", 240, 3600) is None
        return negative("A23", "other_tier=None")
    loaded = ss.load("9988776", 360, 3600)
    assert loaded and loaded["master_url"] == second["master_url"], loaded
    return evidence("A23", "last_write_wins=second")


def a24(wrong: bool) -> int:
    """Create and snapshot share one body builder; the status poll does not."""
    import inspect

    import routers.preview as rp

    snapshot_src = inspect.getsource(rp.preview_session_snapshot)
    create_src = inspect.getsource(rp.preview_create_session)
    status_src = inspect.getsource(rp.preview_session_status)
    if wrong:
        assert "_preview_session_response" not in status_src
        return negative("A24", "status_uses_a_different_body")
    assert "_preview_session_response(session" in snapshot_src, snapshot_src
    assert "_preview_session_response(" in create_src, create_src
    return evidence("A24", "create_and_snapshot_share_body_builder")


HANDLERS = {
    "cache-decay": a3,
    "pause-resume": a4,
    "freeze-thaw": a5,
    "repeated-toggle": a6,
    "source-switch": a8,
    "stale-cache": a9,
    "absent-dependency": a11,
    "concurrent-consumer": a12,
    "restart-recovery": a13,
    "config-change": a14,
    "language-locale": a15,
    "resource-ceiling": a16,
    "silent-failure": a17,
    "mock-vs-real": a18,
    "data-growth": a21,
    "error-path-degradation": a22,
    "idempotency-ordering": a23,
    "owner-surface-parity": a24,
}


def main(argv: list[str]) -> int:
    if "--all" in argv:
        bad = 0
        for name, handler in HANDLERS.items():
            for wrong in (False, True):
                try:
                    rc = handler(wrong)
                except Exception as exc:  # noqa: BLE001 - report every arm
                    print(f"PROBE-FAIL {name} wrong={wrong} "
                          f"{type(exc).__name__}: {exc}")
                    bad += 1
                    continue
                if rc != 0:
                    print(f"PROBE-FAIL {name} wrong={wrong} rc={rc}")
                    bad += 1
        print(f"vod-preview probe arms: {len(HANDLERS) * 2 - bad}/{len(HANDLERS) * 2} ok")
        return 1 if bad else 0
    if len(argv) < 1 or argv[0] not in HANDLERS:
        print("usage: vod_preview_probe.py <" + "|".join(HANDLERS) + "> [--wrong] [--all]")
        return 2
    wrong = "--wrong" in argv[1:]
    try:
        return HANDLERS[argv[0]](wrong)
    except AssertionError as exc:
        print(f"PROBE-FAIL {argv[0]} {exc}")
        return 1
if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
