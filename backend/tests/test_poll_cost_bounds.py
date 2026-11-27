"""The four poll-path costs, each pinned by a falsifier that counts leaf I/O.

Every arm below counts the WORK a live poll pays for, at the leaf that does it
(SQL, a window file read, a directory scan, a subprocess). None of them stubs
the function under test: the handler/predicate resolves exactly as it does in
production, and only the expensive leaf is instrumented.

1. `archive_search(semantic=True)` probed `archive_db.semantic_status()` twice
   per request (routers/archive.py:1138 and :1303) — 4 aggregates each,
   including `COUNT(*) FROM transcripts` over the 1.79 M-row live archive
   (MEASURED 2026-11-26). HEAD: 2 COUNT passes per semantic search.
2. The panel memo TTL was 2.0 s against a 2 500 ms client cadence
   (`PANEL_POLL_MS = 2500`, src/components/PreviewChatPanel.tsx:188), so every
   poll expired its own answer and re-read transcript offsets + up to 20 000
   audio events. HEAD: 0 memo hits at +2 500 ms.
3. One `/api/preview/status` for a window session read `window.m3u8` 4 times,
   `.mux_start` 2 times and ran 2 `os.scandir` passes, because
   `preview_session_mux_status` asked `preview_mux_ready` twice and each of the
   three predicates re-entered the same files.
4. Boot shelled out to `cmd /c ver` (via `platform.win32_ver`) and blocked the
   event loop: backend/logs/api-seat.log carries `EVENT LOOP LAG 1250 ms` and
   `6266 ms` with the stack ending in `subprocess.check_output` under
   uvicorn/server.py:132 `is_windows = platform.system()`.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
import sys
import time

import pytest


# --- site 1: one semantic_status per semantic search -------------------------

async def test_semantic_search_probes_the_index_once(monkeypatch):
    """HEAD: 2 × `COUNT(*) FROM transcripts` (routers/archive.py:1138, :1303)."""
    import services.archive_db as adb
    import services.archive_embed as embed
    import routers.archive as archive_router

    # The model is the leaf: pretend it resolves, so the ROUTE reaches its
    # served-answer branch (a refusal returns before the second probe and the
    # arm would not be measuring the defect).
    monkeypatch.setattr(embed, "model_available", lambda: True)

    probes = {"status": 0, "count_sql": 0}
    real_status = adb.semantic_status

    def counting_status(*args, **kwargs):
        probes["status"] += 1
        return real_status(*args, **kwargs)

    monkeypatch.setattr(adb, "semantic_status", counting_status)

    real_query = adb.query

    def slow_query(sql, params=()):
        # The aggregate this route pays for twice. 30 ms stands in for the
        # measured cost of a fresh COUNT on a warm 1.79 M-row corpus; it also
        # makes "on the event loop" visible instead of theoretical.
        if "COUNT(*) AS n FROM transcripts" in sql:
            probes["count_sql"] += 1
            time.sleep(0.03)
        return real_query(sql, params)

    monkeypatch.setattr(adb, "query", slow_query)

    def fake_search(q, **kwargs):
        out = kwargs.get("_semantic_out")
        if out is not None:
            out.update({"served": True, "reason": None, "matches": 1})
        return []

    monkeypatch.setattr(adb, "search", fake_search)
    monkeypatch.setattr(archive_router, "_maybe_enrich", lambda **kwargs: [])

    resp = await archive_router.archive_search(q="alpha", semantic=True, limit=20)

    assert resp["semantic"]["served"] is True, resp
    assert probes["status"] == 1, (
        f"semantic_status ran {probes['status']}x in one search; the second "
        "call is a full set of aggregates the answer already carries"
    )
    assert probes["count_sql"] == 1, (
        f"COUNT(*) FROM transcripts ran {probes['count_sql']}x in one search"
    )


# --- site 2: the panel memo must outlive one poll interval ------------------

class _Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now


def _count_panel_leaves(monkeypatch) -> dict:
    import services.archive_db as adb

    calls = {
        "chat_for": 0, "chat_slice_for": 0, "count_messages": 0,
        "transcript_offsets": 0, "audio_events_for": 0,
        "transcript_available": 0, "has_chat": 0,
    }

    def counter(name, value):
        def _f(*args, **kwargs):
            calls[name] += 1
            return value
        return _f

    monkeypatch.setattr(adb, "chat_for", counter("chat_for", []))
    monkeypatch.setattr(adb, "chat_slice_for", counter("chat_slice_for", ([], 0)))
    monkeypatch.setattr(adb, "count_messages", counter("count_messages", 0))
    monkeypatch.setattr(adb, "transcript_offsets", counter("transcript_offsets", []))
    monkeypatch.setattr(adb, "audio_events_for", counter("audio_events_for", []))
    monkeypatch.setattr(adb, "transcript_available", counter("transcript_available", False))
    monkeypatch.setattr(adb, "has_chat", counter("has_chat", False))
    return calls


def test_panel_memo_survives_one_client_poll(monkeypatch):
    """HEAD: TTL 2.0 s < PANEL_POLL_MS 2 500 ms, so every poll re-reads."""
    import routers.preview as preview_router
    import routers.archive as archive_router

    clock = _Clock()
    monkeypatch.setattr(preview_router, "time", clock)
    monkeypatch.setattr(
        archive_router, "preview_backfill_status", lambda p, v: ("idle", 0.0)
    )
    calls = _count_panel_leaves(monkeypatch)
    preview_router._PANEL_MEMO.clear()

    preview_router._preview_panel_sync("twitch", "vid-poll", 2000, 0.0)
    first = dict(calls)
    assert sum(first.values()) > 0, "the first poll must actually read the archive"

    clock.now += 2.5  # exactly one client poll interval
    preview_router._preview_panel_sync("twitch", "vid-poll", 2000, 0.0)

    added = {k: calls[k] - first[k] for k in calls}
    assert sum(added.values()) == 0, (
        f"one poll later the memo had expired and re-read {added}; the client "
        "polls this endpoint every 2 500 ms"
    )


def test_panel_poll_during_backfill_skips_the_static_reads(monkeypatch):
    """A running backfill keeps chat live but must not re-read the static half.

    HEAD: transcript_offsets + audio_events_for (up to 20 000 rows) re-ran on
    every 2.5 s poll for the whole duration of a backfill.
    """
    import routers.preview as preview_router
    import routers.archive as archive_router

    clock = _Clock()
    monkeypatch.setattr(preview_router, "time", clock)
    monkeypatch.setattr(
        archive_router, "preview_backfill_status", lambda p, v: ("running", 0.4)
    )
    calls = _count_panel_leaves(monkeypatch)
    preview_router._PANEL_MEMO.clear()

    first = preview_router._preview_panel_sync("twitch", "vid-run", 2000, 0.0)
    before = dict(calls)
    clock.now += 2.5
    second = preview_router._preview_panel_sync("twitch", "vid-run", 2000, 0.0)

    static_added = {
        k: calls[k] - before[k]
        for k in ("transcript_offsets", "audio_events_for", "transcript_available")
    }
    assert sum(static_added.values()) == 0, (
        f"the static half of the payload was re-read during a poll: {static_added}"
    )
    assert calls["chat_slice_for"] - before["chat_slice_for"] > 0, (
        "a running backfill's chat is the thing the poll exists to display"
    )
    assert second["backfill"] == "running"
    assert second["transcript"] == first["transcript"]
    assert second["events"] == first["events"]


# --- site 3: one window read, not four -------------------------------------

def test_window_status_reads_window_hls_once(monkeypatch, tmp_path):
    """HEAD: 4 × window.m3u8, 2 × .mux_start, 2 × scandir for one status call."""
    import services.preview.session as preview_session
    from services.preview.session import PreviewSession

    session = PreviewSession(
        session_id="poll-cost-window",
        vod_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        master_url="",
        entry_url="",
        platform="YouTube",
        cache_dir=tmp_path,
    )
    session.dash_window_hls = True
    session.window_hls_mux_start = 0.0
    session.window_hls_mux_end = 20.0

    out_dir = tmp_path / "window_hls"
    out_dir.mkdir(parents=True)
    # Two declared segments, NO ENDLIST: the readiness fallback ("every
    # declared segment is on disk") is the branch being measured.
    (out_dir / "window.m3u8").write_text(
        "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10.000,\nseg_000.ts\n"
        "#EXTINF:10.000,\nseg_001.ts\n",
        encoding="utf-8",
    )
    (out_dir / "seg_000.ts").write_bytes(b"\0" * 60_000)
    (out_dir / "seg_001.ts").write_bytes(b"\0" * 50_000)
    (out_dir / ".mux_start").write_text("0.000", encoding="utf-8")

    monkeypatch.setattr(preview_session, "peek_session", lambda sid: session)
    monkeypatch.setattr(preview_session, "get_session", lambda sid: session)

    reads: dict[str, int] = {}
    real_read_text = pathlib.Path.read_text

    def counting_read_text(self, *args, **kwargs):
        reads[self.name] = reads.get(self.name, 0) + 1
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", counting_read_text)

    scans = {"n": 0}
    real_scandir = os.scandir

    def counting_scandir(path="."):
        scans["n"] += 1
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)

    status = preview_session.preview_session_mux_status("poll-cost-window")

    assert status["mux_ready"] is True, status
    assert status["playlist_ready"] is True, status
    assert status["segment_buffer_ready"] is True, status
    assert reads.get("window.m3u8", 0) == 1, (
        f"window.m3u8 was read {reads.get('window.m3u8', 0)}x for one status "
        "poll; every poll of an open preview pays this"
    )
    assert reads.get(".mux_start", 0) == 1, reads
    assert scans["n"] == 1, f"the segment directory was scanned {scans['n']}x"


# --- site 4: boot must not spawn `cmd /c ver` ------------------------------

@pytest.mark.skipif(sys.platform != "win32", reason="win32-only boot path")
def test_boot_platform_probe_never_shells_out(monkeypatch):
    """HEAD: `ver`, `command /c ver`, `cmd /c ver` (EVENT LOOP LAG 6 266 ms).

    The measurement starts from STOCK CPython. That matters here: an outer
    harness on this box (a `sitecustomize` that defuses `cmd /c ver` for the
    whole interpreter) made an earlier version of this arm pass on HEAD — it
    measured the harness's patch, not `run.py`. So the stdlib platform module
    is reloaded to its own `_syscmd_ver` first, and only `run.py` is allowed to
    defuse the probe; the harness's patch is restored afterwards.
    """
    import importlib

    import platform as platform_mod

    saved_syscmd_ver = platform_mod._syscmd_ver
    try:
        importlib.reload(platform_mod)
        import run  # noqa: F401 - the fix installs at import, before uvicorn starts

        # A session that imported `run` before this reload lost its install
        # with the module state; re-run what the import did.
        installer = getattr(run, "_install_fast_win32_ver", None)
        if installer is not None:
            installer()

        spawns: list = []

        def no_subprocess(*args, **kwargs):
            spawns.append(
                (args[0] if args else kwargs.get("args"), kwargs.get("shell"))
            )
            raise OSError("no subprocess on the boot path")

        monkeypatch.setattr(subprocess, "check_output", no_subprocess)
        platform_mod._uname_cache = None
        system = platform_mod.system()
        got = platform_mod.version()
        win_ver = platform_mod.win32_ver()[1]
        plat = platform_mod.platform()
        want = "%d.%d.%d" % tuple(sys.getwindowsversion()[:3])

        # The measurement comes first: HEAD answers these values by SPAWNING a
        # shell (and falling back to the compatibility-mode version when it
        # cannot), so the process count is the defect and the values are the
        # proof the fix did not change them.
        assert spawns == [], (
            f"the boot platform probe spawned {spawns}; each one blocks the "
            "event loop (measured 1 250 ms and 6 266 ms of EVENT LOOP LAG in "
            "backend/logs/api-seat.log)"
        )
        assert system == "Windows", platform_mod.uname()
        assert got == want, f"platform.version()={got!r}, getwindowsversion={want!r}"
        assert win_ver == want, f"win32_ver()[1]={win_ver!r}, want {want!r}"
        assert plat.startswith("Windows-10-"), plat
    finally:
        platform_mod._syscmd_ver = saved_syscmd_ver
        platform_mod._uname_cache = None
