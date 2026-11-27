"""Falsifiable download + archive-chat angle probes for ``harness/angulos.tsv``.

Every check drives the REAL product service (``services.download_manager``,
``services.download_persistence``, ``services.archive_db``, the real chat sinks
and the real router helper). Only leaves -- a clock, a file write, a parser, a
DB resolver, a config knob or an input row -- are substituted. ``break`` injects
a fault into one of those leaves so the same assertion has to fail. No test
framework, no fake service standing in for the code under test; every
invocation gets its own scratch dirs before any service is imported.
"""
from __future__ import annotations
import asyncio
import contextlib
import importlib
import json
import os
import sys
import tempfile
import threading
import types
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent.parent
_ROOT = _BACKEND.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

_SCRATCH = Path(tempfile.mkdtemp(prefix="angles-download-chat-"))
os.environ["VODRIP_DATA_DIR"] = str(_SCRATCH / "data")
os.environ["VODRIP_ARCHIVE_DB"] = str(_SCRATCH / "archive.db")
os.environ["VODRIP_APP_DATA"] = str(_SCRATCH / "VOD.RIP")
os.environ["VODRIP_COOKIE_DB"] = str(_SCRATCH / "cookies.db")
os.environ["VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER"] = "0"


# Product modules load on demand: a static/wiring arm must not pay the multi-second
# download_manager import chain (the harness allots 240 s for 48 arms).
_MODULES = {
    "DownloadState": "models.schemas:DownloadState",
    "dm": "services.download_manager",
    "dp": "services.download_persistence",
    "du": "services.download_utils",
    "uv": "services.url_validation",
    "ydl": "services.ytdlp_download",
    "adb": "services.archive_db",
    "sink_base": "services.chat_sinks.base",
    "kick_realtime": "services.chat_sinks.kick_realtime",
    "twitch_irc": "services.chat_sinks.twitch_irc",
}
DownloadState = dm = dp = du = uv = ydl = adb = None
sink_base = kick_realtime = twitch_irc = None


def _need(*aliases):
    for alias in aliases:
        if globals().get(alias) is None:
            spec = _MODULES[alias]
            module_name, _, attr = spec.partition(":")
            module = importlib.import_module(module_name)
            globals()[alias] = getattr(module, attr) if attr else module


VIDEO = "2536167775"
URL = f"https://www.twitch.tv/videos/{VIDEO}"
APP_DIR = _SCRATCH / "VOD.RIP"


@contextlib.contextmanager
def _patch(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


def _state(download_id: str, status: str, started_at: str, url: str = URL) -> DownloadState:
    _need("DownloadState")
    return DownloadState(download_id=download_id, url=url, status=status,
                         started_at=started_at, platform="Twitch")


def _row(offset: float, text: str) -> dict:
    return {"offset_sec": float(offset), "user_id": "u1", "username": "alice",
            "text": text, "badges": [], "emotes": [],
            "ts": "2026-01-01T00:00:00+00:00"}


def _video(**over):
    adb.upsert_video({"platform": "twitch", "video_id": VIDEO,
                      "channel": "cellbit", "title": "vod",
                      "duration_sec": 1800.0, **over})


def _source(path: str, broken: bool, wrong: str) -> str:
    rel = wrong if broken else path
    return (_ROOT / rel).read_text("utf-8")


# ── download ─────────────────────────────────────────────────────────────────
def d3(broken):
    stamp = 1_000_000.0
    with _patch(dm.time, "time", lambda: stamp):
        dm.note_user_activity(3)
    clock = (lambda value: stamp + 10_000) if broken else (lambda value: value)
    got = [dm.user_downloads_active(now=clock(stamp + delta))
           for delta in (0, 119, 121)]
    assert got == [3, 3, 0], got
    return "samples=%s" % ",".join(map(str, got))


def d5(broken):
    stall = {"armed": True, "last_move_wall": 100.0}
    first = dm._stall_state(stall, 189.0, True, stall_sec=90.0)
    detected = dm._stall_state(stall, 191.0, True, stall_sec=90.0)
    if not broken:  # byte progress thaws the watchdog
        stall["last_move_wall"] = 191.0
    after_thaw = dm._stall_state(stall, 280.0, True, stall_sec=90.0)
    got = [bool(first), bool(detected), bool(after_thaw)]
    assert got == [False, True, False], got
    return "states=%s" % ",".join(map(str, map(int, got)))


def d6(broken):
    stamp = [1_000_000.0]
    with _patch(dm.time, "time", lambda: stamp[0]):
        dm.note_user_activity(2)
        with _patch(dm.os, "replace", (lambda *a: None) if broken else dm.os.replace):
            got = []
            for value in (0, 2, 0):
                stamp[0] += 1
                dm.note_user_activity(value)
                got.append(dm.user_downloads_active(now=stamp[0]))
    assert got == [0, 2, 0], got
    return "toggles=%s" % ",".join(map(str, got))


def d7(broken):
    url = f"https://www.twitch.tv/videos/{VIDEO}?t=00h10m00s"
    with _patch(uv, "parse_qs", (lambda _q: {}) if broken else uv.parse_qs):
        got = uv.normalize_vod_url(url)
    assert got == url, got
    return "seek=t=00h10m00s"


def d8(broken):
    urls = (URL, "https://kick.com/cellbit/videos/123456",
            "https://www.youtube.com/watch?v=abc123")
    host = (lambda _u: "www.twitch.tv") if broken else ydl._hostname_from_url
    with _patch(ydl, "_hostname_from_url", host):
        got = [ydl.detect_platform(u) for u in urls]
    assert got == ["Twitch", "Kick", "YouTube"], got
    return "platforms=%s" % ",".join(got)


def d9(broken):
    p = dp.DownloadPersistence()
    p.maybe_persist_queue_progress("dl9", _state("dl9", "Downloading 42%",
                                                 "2026-01-01T00:00:01"), None)
    with _patch(dp, "_status_phase",
                (lambda _s: "downloading") if broken else dp._status_phase):
        p.maybe_persist_queue_progress("dl9", _state("dl9", "Paused",
                                                    "2026-01-01T00:00:01"), None)
    stored = json.loads((APP_DIR / "queue.json").read_text("utf-8"))
    status = [e["status"] for e in stored if e.get("download_id") == "dl9"]
    assert status == ["Paused"], status
    return "status=Paused"


def d11(broken):
    path = dm.user_activity_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not-json-at-all", encoding="utf-8")
    with _patch(dm.json, "loads",
                (lambda _s: {"active": 9, "ts": 1.0e12}) if broken else json.loads):
        got = dm.user_downloads_active(now=1_000_000.0)
    assert got == 0, got
    return "degraded=0"


def d12(broken):
    now = 1_000_000.0
    with _patch(dm.time, "time", lambda: now):
        dm.note_user_activity(3)
    good = dm.user_activity_path()
    wrong = _SCRATCH / "wrong-activity.json"
    wrong.write_text(json.dumps({"active": 1, "ts": now}), encoding="utf-8")
    calls = [0]

    def path_fn():
        calls[0] += 1
        return wrong if broken and calls[0] > 4 else good

    barrier = threading.Barrier(8)
    seen = []

    def reader():
        barrier.wait()
        seen.append(dm.user_downloads_active(now=now + 5))

    threads = [threading.Thread(target=reader) for _ in range(8)]
    with _patch(dm, "user_activity_path", path_fn):
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
    assert len(seen) == 8 and seen == [3] * 8, seen
    return "readers=8,all=3"


def d13(broken):
    p = dp.DownloadPersistence()
    p.upsert_queue_entry(_state("dl13", "Paused", "2026-01-01T00:00:01"),
                         {"quality": "1080p"})
    other = _SCRATCH / "different-app"
    with _patch(dp, "_get_appdata_dir",
                (lambda: other) if broken else dp._get_appdata_dir):
        p2 = dp.DownloadPersistence()
    entries = [e for e in p2.queue if e.get("download_id") == "dl13"]
    assert len(entries) == 1 and entries[0]["status"] == "Paused", entries
    return "recovered=1"


def d14(broken):
    class Snapshot:
        def __init__(self, threads):
            self.threads = threads

        def get(self):
            return types.SimpleNamespace(download_threads=self.threads)

    m = dm.DownloadManager()
    with _patch(dm.DownloadManager, "set_max_workers",
                (lambda self, n: None) if broken else dm.DownloadManager.set_max_workers):
        m.apply_settings(Snapshot(9))
        first = m._executor._max_workers
        m.apply_settings(Snapshot(2))
        second = m._executor._max_workers
    assert (first, second) == (9, 2), (first, second)
    return "threads=9,2"


def d15(broken):
    queue = _source("src/components/QueueTab.tsx", broken,
                    "src/components/ChatRangeMarkers.tsx")
    i18n = _source("src/i18n.tsx", False, "src/i18n.tsx")
    assert "t('History')" in queue and "'History': 'Histórico'" in i18n
    return "key=History"


def d16(broken):
    with _patch(dm, "STALL_WATCHDOG_SEC", 1000.0 if broken else 90.0):
        got = [dm.stall_budget_sec(n) for n in (1, 4, 40)]
    assert got == [90.0, 360.0, 360.0], got
    return "budgets=%s" % ",".join("%g" % v for v in got)


def d17(broken):
    blocker = _SCRATCH / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    path = blocker / "activity.json"
    with _patch(dm, "user_activity_path", lambda: path):
        with _patch(dm.logger, "debug",
                    (lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
                    if broken else dm.logger.debug):
            raised = False
            try:
                dm.note_user_activity(2)
            except Exception:
                raised = True
        got = dm.user_downloads_active(now=1_000_000.0)
    assert not raised and got == 0, (raised, got)
    return "silent=0"


def d18(broken):
    m = dm.DownloadManager()
    with _patch(dp.DownloadPersistence, "upsert_queue_entry",
                (lambda self, state, params=None: None) if broken
                else dp.DownloadPersistence.upsert_queue_entry), \
            _patch(dm.DownloadManager, "_spawn_worker", lambda self, did: None):
        did = m.start_download(URL, str(_SCRATCH / "out.mp4"), download_id="dl18")
    memory = len(m.get_active_and_history()["queue"])
    disk = json.loads((APP_DIR / "queue.json").read_text("utf-8"))
    persisted = sum(1 for e in disk if e.get("download_id") == did)
    assert memory == 1 and persisted == 1, (memory, persisted)
    return "mock=%d,real=%d" % (memory, persisted)


def d19(broken):
    src = _source("backend/routers/downloads.py", broken, "backend/routers/live.py")
    assert '@router.get("/api/downloads")' in src and "get_active_and_history" in src
    return "route=/api/downloads"


def d20(broken):
    with _patch(du, "_HISTORY_MAX_ENTRIES", 100 if broken else 200):
        src = _source("backend/services/download_manager.py", False,
                      "backend/services/download_manager.py")
        assert "history.json" in src and du._HISTORY_MAX_ENTRIES == 200
    return "max_entries=200"


def d21(broken):
    p = dp.DownloadPersistence()
    cap = 50 if broken else 200
    counts = []
    with _patch(dp, "_HISTORY_MAX_ENTRIES", cap):
        for start, stop in ((0, 10), (10, 100), (100, 250)):
            for i in range(start, stop):
                p.record_history(_state(f"dl21_{i}", "Completed",
                                        "2026-01-01T00:00:01"))
            counts.append(len(p.history))
    assert counts == [10, 100, 200], counts
    return "growth=%s" % ",".join(map(str, counts))


def d23(broken):
    m = dm.DownloadManager()
    m._downloads["dl23a"] = _state("dl23a", "Interrupted", "2026-01-01T00:00:02")
    m._downloads["dl23b"] = _state("dl23b", "Interrupted", "2026-01-01T00:00:01")
    with _patch(dm, "_UNFINISHED_STATUSES",
                frozenset() if broken else dm._UNFINISHED_STATUSES):
        queue = m.get_active_and_history()["queue"]
    assert len(queue) == 1 and queue[0].download_id == "dl23a", queue
    return "dedup=1"


def d24(broken):
    hook = _source("src/hooks/useDownloadQueue.ts", broken,
                   "src/components/ChatRangeMarkers.tsx")
    m = dm.DownloadManager()
    keys = list(m.get_active_and_history().keys())
    assert "'/api/downloads'" in hook and keys == ["queue", "recent", "history"], keys
    return "buckets=%s" % ",".join(keys)


# ── archive-chat ─────────────────────────────────────────────────────────────
def c3(broken):
    adb.insert_messages("twitch", VIDEO, [_row(10.0, "A"), _row(10.5, "B")])
    with _patch(adb, "_CROSS_FLUSH_DEDUPE_WIN_S", 0.0 if broken else 2.0):
        adb.insert_messages("twitch", VIDEO, [_row(10.1, "A")])
    rows = adb.query("SELECT COUNT(*) n FROM messages")[0]["n"]
    assert rows == 2, rows
    return "rows=2"


def c4(broken):
    _video()
    sink = twitch_irc.TwitchIRCSink(video_id=VIDEO, channel="cellbit",
                                    login="cellbit", flush_interval=999.0)
    sink.handle_row(_row(0.0, "one"))
    sink.handle_row(_row(10.0, "two"))
    with _patch(adb, "insert_messages",
                (lambda *_a: 0) if broken else adb.insert_messages):
        accepted = sink.flush(force=True)
    rows = adb.chat_for("twitch", VIDEO)
    assert accepted == 2 and len(rows) == 2, (accepted, rows)
    return "rows=2"


def c6(broken):
    for cycle in range(3):
        vid = f"{VIDEO}-cycle{cycle}" if broken else VIDEO
        sink = twitch_irc.TwitchIRCSink(video_id=vid, channel="cellbit",
                                        login="cellbit", flush_interval=999.0)
        sink.handle_row(_row(0.0, "same"))
        sink.flush(force=True)
    rows = adb.query("SELECT COUNT(*) n FROM messages")[0]["n"]
    assert rows == 1, rows
    return "cycles=3,rows=1"


def c7(broken):
    for off in (0.0, 600.0, 1200.0):
        adb.insert_messages("twitch", VIDEO, [_row(off, f"at{int(off)}")])
    rows, _truncated = adb.chat_window("twitch", VIDEO, 600.0,
                                       half=1.0e9 if broken else 30.0)
    texts = [r["text"] for r in rows]
    assert texts == ["at600"], texts
    return "window=1"


def c8(broken):
    _video(canonical_key="simulcast")
    adb.upsert_video({"platform": "kick", "video_id": "kick123",
                      "channel": "cellbit", "title": "t",
                      "canonical_key": None if broken else "simulcast"})
    adb.insert_messages("twitch", VIDEO, [_row(0.0, "tw")])
    adb.insert_messages("kick", "kick123", [_row(1.0, "ki")])
    sources = adb.chat_sources("twitch", VIDEO)
    narrow = adb.chat_sources("twitch", VIDEO, platforms=["twitch"])
    assert len(sources) == 2 and narrow == [{"platform": "twitch",
                                             "video_id": VIDEO}], (sources, narrow)
    return "sources=2,filtered=1"


def c9(broken):
    adb.insert_messages("twitch", VIDEO, [_row(1.0, "fresh")])
    with _patch(adb, "chat_row_id",
                (lambda _p, _v: "stale-id") if broken else adb.chat_row_id):
        rows = adb.chat_for("twitch", VIDEO)
    assert len(rows) == 1 and rows[0]["text"] == "fresh", rows
    return "text=fresh"


def c10(broken):
    real = adb.insert_messages
    rows = [_row(i * 60.0, f"m{i}") for i in range(61)]
    with _patch(adb, "insert_messages",
                (lambda p, v, rs: real(p, v, list(rs)[:10])) if broken else real):
        adb.insert_messages("twitch", VIDEO, rows)
    got = adb.chat_for("twitch", VIDEO)
    assert len(got) == 61 and max(r["offset_sec"] for r in got) == 3600.0, len(got)
    return "rows=61,last=3600"


def c11(broken):
    with _patch(adb, "has_chat_literal",
                (lambda _p, _v: True) if broken else adb.has_chat_literal):
        got = (adb.has_chat("twitch", VIDEO),
               len(adb.chat_for("twitch", VIDEO)),
               len(adb.chat_history_for_channel("twitch", "cellbit")))
    assert got == (False, 0, 0), got
    return "empty=0,0,0"


def c13(broken):
    adb.insert_messages("twitch", VIDEO, [_row(0.0, "a"), _row(1.0, "b")])
    if broken:
        os.environ["VODRIP_ARCHIVE_DB"] = str(_SCRATCH / "other.db")
    adb.close_connections()
    rows = adb.chat_for("twitch", VIDEO)
    assert len(rows) == 2, rows
    return "recovered=2"


def c14(broken):
    for i in range(6):
        adb.insert_messages("twitch", VIDEO, [_row(i * 10.0, f"b{i}")])
    first = adb.chat_heatmap("twitch", VIDEO, bucket_sec=10.0)
    with _patch(adb, "query",
                (lambda _sql, _params=(): []) if broken else adb.query):
        second = adb.chat_heatmap("twitch", VIDEO, bucket_sec=30.0)
    assert (len(first["buckets"]), len(second["buckets"]),
            second["total_rows"]) == (6, 2, 6), (len(first["buckets"]),
                                                len(second["buckets"]),
                                                second["total_rows"])
    return "buckets=6,2"


def c15(broken):
    panel = _source("src/components/PreviewChatPanel.tsx", False,
                    "src/components/PreviewChatPanel.tsx")
    i18n = _source("src/i18n.tsx", broken, "src/i18n.tsx")
    if broken:
        i18n = i18n.replace("'Search chat history': 'Pesquisar no histórico do chat'", "")
    assert "t('Search chat history')" in panel and \
        "'Search chat history': 'Pesquisar no histórico do chat'" in i18n
    return "key=Search chat history"


def c16(broken):
    for i in range(12):
        adb.insert_messages("twitch", VIDEO, [_row(float(i), f"m{i}")])
    cap = 100 if broken else 3
    full = adb.chat_for("twitch", VIDEO, limit=cap)
    window, truncated = adb.chat_window("twitch", VIDEO, 0.0, half=-1.0, limit=cap)
    assert len(full) == 3 and len(window) == 3 and truncated is True, \
        (len(full), len(window), truncated)
    return "limited=3,3"


def c18(broken):
    stamp_ms = 1_767_225_600_000.0
    line = ("@badges=moderator/1;display-name=alice;tmi-sent-ts=1767225600000;"
            "user-id=42 :alice!alice" + chr(64) +
            "alice.tmi.twitch.tv PRIVMSG #cellbit :hello")
    kick_event = {"id": "x", "content": "hi",
                  "created_at": "2026-01-01T00:00:10+00:00",
                  "sender": {"id": 42, "username": "bareuser"}}
    with _patch(twitch_irc, "_int_or_none",
                (lambda _v: 5000) if broken else twitch_irc._int_or_none):
        tw = twitch_irc.parse_privmsg(line, stream_start_ms=stamp_ms)
    ki = kick_realtime.parse_chat_event(kick_event, stream_start_ms=stamp_ms)
    got = (round(tw["offset_sec"], 1), round(ki["offset_sec"], 1))
    assert got == (0.0, 10.0), got
    adb.insert_messages("twitch", VIDEO, [tw, ki])
    return "parsed=2,offsets=0.0,10.0"


def c19(broken):
    router = _source("backend/routers/archive.py", False,
                     "backend/routers/archive.py")
    ui = _source("src/components/ArchiveSearchPopup.tsx", broken,
                 "src/components/PreviewChatPanel.tsx")
    assert '@router.get("/api/archive/videos/{platform}/{video_id}/chat")' in router \
        and "/api/archive/videos/${encodeURIComponent(hit.platform)}" in ui
    return "route=/chat"


def c20(broken):
    adb.insert_messages("twitch", VIDEO, [_row(0.0, "one")])
    source = _source("backend/services/archive_db.py", False,
                     "backend/services/archive_db.py")
    if broken:
        source = source.replace("platform/video_id stay on every row", "")
    rows = adb.chat_for("twitch", VIDEO)
    assert rows and all("platform" in r and "video_id" in r for r in rows) \
        and "platform/video_id stay on every row" in source
    return "rows=1,keys=platform,video_id"


def c21(broken):
    counts = []
    real = adb.insert_messages
    for start, stop in ((0, 5), (5, 10), (10, 15)):
        rows = [_row(float(i), f"m{i}") for i in range(start, stop)]
        with _patch(adb, "insert_messages",
                    (lambda p, v, rs: real(p, v, list(rs)[:2])) if broken and start
                    else real):
            adb.insert_messages("twitch", VIDEO, rows)
        counts.append(adb.count_messages("twitch", VIDEO))
    assert counts == [5, 10, 15], counts
    return "counts=%s" % ",".join(map(str, counts))

def c22(broken):
    from fastapi import HTTPException
    from routers import archive as archive_router

    with _patch(adb, "PLATFORMS",
                ("youtube", "twitch", "kick", "bogus") if broken else adb.PLATFORMS):
        invalid = None
        try:
            archive_router._require_platform("bogus")
        except HTTPException as exc:
            invalid = exc.status_code
    valid = archive_router._require_platform("Twitch")
    assert invalid == 400 and valid == "twitch", (invalid, valid)
    return "invalid=400,valid=twitch"


def c24(broken):
    adb.insert_messages("twitch", VIDEO, [_row(2.0, "hello")])
    ui = _source("src/components/ArchiveSearchPopup.tsx", broken,
                 "src/components/ChatRangeMarkers.tsx")
    row = adb.chat_for("twitch", VIDEO)[0]
    fields = ("platform", "offset_sec", "username", "text")
    assert all(f in row for f in fields) and all(f"m.{f}" in ui for f in fields)
    return "fields=%s" % ",".join(fields)


def d1(broken):
    from routers import downloads as router

    m = dm.DownloadManager()
    with _patch(router, "download_mgr", m), \
            _patch(dm.DownloadManager, "get_active_and_history",
                   (lambda self: {"queue": []}) if broken
                   else dm.DownloadManager.get_active_and_history):
        got = asyncio.run(router.list_downloads())
    assert got == ["queue", "recent", "history"], got
    return "keys=%s" % ",".join(got)


# ── fast replacements for the four download pytest arms ──────────────────────
# The harness allots 240 s to the whole family; under heavy-lock contention the
# pytest arms alone consumed 219 s and starved 20 rows (measured 2026-11-27).
# These drive the same product surfaces with real services and leaf faults.
def d2(broken):
    class WidePool:
        def __init__(self, max_workers=4):
            self._max_workers = 8

        def submit(self, fn):
            pass

        def shutdown(self, wait=False):
            pass

    with _patch(dm, "ThreadPoolExecutor", WidePool) if broken else contextlib.nullcontext():
        m = dm.DownloadManager()
        pool = m._executor
        workers = pool._max_workers
        m.set_max_workers(4)
        assert workers == 4 and m._executor is pool, (workers, m._executor is pool)
    return "workers=4"


def d4(broken):
    m = dm.DownloadManager()
    with _patch(dm.DownloadManager, "_spawn_worker", lambda self, did: None), \
            _patch(dp.DownloadPersistence, "upsert_queue_entry",
                   (lambda self, state, params=None: None) if broken
                   else dp.DownloadPersistence.upsert_queue_entry):
        did = m.start_download(URL, str(_SCRATCH / "out.mp4"),
                               download_id="dl4", crop_start=0.0, crop_end=10.0)
        paused = m.pause(did)
        state1 = m.get(did).status
        resumed = m.resume(did)
        state2 = m.get(did).status
        persisted = [e["status"] for e in m._db.queue
                     if e.get("download_id") == did]
    assert paused and resumed == did and (state1, state2) == ("Paused", "Starting...") \
        and persisted == ["Starting..."], (paused, resumed, state1, state2, persisted)
    return "states=Paused,Starting..."


def d10(broken):
    stall = {"armed": True, "last_move_wall": 100.0, "error": None}
    cancel = threading.Event()
    aborts = []
    with _patch(dm, "_stall_state",
                (lambda *a, **k: None) if broken else dm._stall_state):
        got = dm._stall_tick(stall, 191.0, True, cancel,
                             [lambda: aborts.append(1)], stall_sec=90.0)
    assert got is True and cancel.is_set() and aborts == [1], (got, cancel.is_set(), aborts)
    return "cancelled=1,aborts=1"


def d22(broken):
    source = _source("backend/services/download_manager.py", False,
                     "backend/services/download_manager.py")
    if broken:
        source += "\n# regression: _cap_estimated_bytes(req) trims the crop\n"
    m = dm.DownloadManager()
    with _patch(dm.DownloadManager, "_spawn_worker", lambda self, did: None):
        did = m.start_download(URL, str(_SCRATCH / "out.mp4"), download_id="dl22",
                               crop_start=0.0, crop_end=2400.0,
                               estimated_bytes=2_600_000_000)
    params = m._worker_params[did]
    assert "_cap_estimated_bytes" not in source and params["crop_end"] == 2400.0 \
        and params["estimated_bytes"] == 2_600_000_000, params
    return "crop_end=2400"


# The live-HTTP A1 row could not be measured without the owner's app; drive the
# real router handler against the scratch archive instead.
def c1(broken):
    from routers import archive as router

    _video()
    adb.insert_messages("twitch", VIDEO, [_row(0.0, "hello")])
    with _patch(adb, "chat_window",
                (lambda *a, **k: ([], False)) if broken else adb.chat_window):
        got = router.archive_chat_window("twitch", VIDEO, offset=0.0,
                                         half=0.0, limit=10)
    messages = got["messages"]
    assert len(messages) == 1 and messages[0]["text"] == "hello" \
        and got["platforms"] == ["twitch"], got
    return "messages=1,platforms=twitch"


_REQUIRES = {
    "d1": ("dm",), "d2": ("dm",), "d3": ("dm",), "d4": ("dm", "dp"),
    "d5": ("dm",), "d6": ("dm",), "d7": ("uv",), "d8": ("ydl",),
    "d9": ("dp",), "d10": ("dm",), "d11": ("dm",), "d12": ("dm",),
    "d13": ("dp",),
    "d14": ("dm",), "d15": (), "d16": ("dm",), "d17": ("dm",),
    "d18": ("dm", "dp"), "d19": (), "d20": ("du",), "d21": ("dp",),
    "d22": ("dm",), "d23": ("dm",), "d24": ("dm",),
    "c1": ("adb",), "c3": ("adb",), "c4": ("adb", "twitch_irc"),
    "c6": ("adb", "twitch_irc"),
    "c7": ("adb",), "c8": ("adb",), "c9": ("adb",), "c10": ("adb",),
    "c11": ("adb",), "c13": ("adb",), "c14": ("adb",), "c15": (),
    "c16": ("adb",), "c18": ("adb", "twitch_irc", "kick_realtime"),
    "c19": (), "c20": ("adb",), "c21": ("adb",), "c22": ("adb",),
    "c24": ("adb",),
}


def _lazy(fn, needs):
    def wrapped(broken):
        _need(*needs)
        return fn(broken)
    return wrapped


_CHECKS = {
    "download": {f"a{n}": _lazy(globals()[f"d{n}"], _REQUIRES[f"d{n}"]) for n in
                 (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16,
                  17, 18, 19, 20, 21, 22, 23, 24)},
    "chat": {f"a{n}": _lazy(globals()[f"c{n}"], _REQUIRES[f"c{n}"]) for n in
             (1, 3, 4, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16, 18, 19, 20,
              21, 22, 24)},
}

def run(family: str, angle: str, broken: bool = False) -> str:
    key = "a" + str(angle).upper().removeprefix("A").lower()
    table = _CHECKS.get("chat" if family == "archive-chat" else family, {})
    fn = table.get(key)
    if fn is None:
        return "ANGLE-%s/%s-BROKEN: unknown angle" % (family, angle)
    try:
        evidence = fn(bool(broken))
    except BaseException as exc:  # a failed assertion IS the falsifier
        return "ANGLE-%s/%s-BROKEN: %s: %s" % (
            family, angle, type(exc).__name__, str(exc)[:140])
    return "ANGLE-%s/%s-OK %s" % (family, angle, evidence)


if __name__ == "__main__":
    print(run(sys.argv[1], sys.argv[2], len(sys.argv) > 3))
