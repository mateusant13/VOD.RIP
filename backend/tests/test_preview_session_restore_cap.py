"""The session table's cap must hold on the path that runs EVERY restart.

Measured on this box 2026-11-15, after a day of dev reloads (each reload
respawns the worker): `GET /api/preview/cache/stats` answered

    sessions: 23, max_sessions: 12,
    cache_bytes: 130 503 015, ceiling_bytes: 104 857 600, used_fraction: 1.2446

`_load_persisted_sessions` restored into `self._sessions` with
`self._sessions.update(restored)` and never called
`_enforce_session_lru_locked`. Every insert path (the three create paths) did.
So the table grew past its own declared cap one restart at a time, and no LRU
check ever fired because each process only ever added a few rows to a table it
had just read from disk.

The negative arm is the point of this file: with the `_enforce_session_lru_locked`
call removed, `test_restore_trims_to_the_cap` fails on the count assertion.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from services.preview import session as preview_session


def _write_registry(root: Path, count: int) -> None:
    rows = []
    now = time.time()
    for i in range(count):
        rows.append(
            {
                "session_id": f"{i:016x}",
                "vod_url": f"https://www.twitch.tv/videos/{1000 + i}",
                "kind": "hls",
                # Strictly increasing ages: row 0 is the COLDEST, and every
                # row is past `_SESSION_READ_PROTECT_SEC` (15 s) so the SOFT
                # tier can actually reject it. A fixture inside the protect
                # window measures the protection, not the cap.
                "last_access": now - (100 + (count - i)),
                "platform": "Twitch",
                "prefer_height": 360,
                "crop_start": 0.0,
                "crop_end": 0.0,
            }
        )
    root.mkdir(parents=True, exist_ok=True)
    (root / "sessions.json").write_text(
        json.dumps({"version": preview_session._PERSISTED_SESSION_VERSION, "sessions": rows}),
        encoding="utf-8",
    )


def test_restore_trims_to_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(preview_session, "preview_root", lambda: tmp_path)
    _write_registry(tmp_path, 20)

    manager = preview_session.PreviewManager()
    cap = manager._max_sessions
    assert cap < 20, "the fixture must exceed the cap or this test proves nothing"

    manager._load_persisted_sessions()

    assert len(manager._sessions) <= cap, (
        f"restore left {len(manager._sessions)} sessions against a cap of {cap}; "
        "the restore path is not enforcing the LRU"
    )


def test_restore_keeps_the_warmest_when_it_trims(tmp_path, monkeypatch):
    """Trimming the coldest is the requirement; trimming anything is not."""
    monkeypatch.setattr(preview_session, "preview_root", lambda: tmp_path)
    _write_registry(tmp_path, 20)

    manager = preview_session.PreviewManager()
    cap = manager._max_sessions
    manager._load_persisted_sessions()

    kept = set(manager._sessions)
    # Rows are aged 20..1 seconds; the newest `cap` rows are the highest ids.
    newest = {f"{i:016x}" for i in range(20 - cap, 20)}
    assert kept == newest, (
        "the cap kept the wrong sessions: a restore that drops the WARM ones "
        "makes the first click after a reload cold again"
    )


def test_stats_reports_the_ceiling_a_session_must_respect(tmp_path, monkeypatch):
    """`used_fraction` above 1 from a healthy cache is the instrument lying.

    `SESSION_CACHE_MAX_BYTES` bounds ONE session's directory. Dividing the sum
    of every session by it reported 1.2446 on this box for a cache whose
    largest directory was well inside its cap.
    """
    monkeypatch.setattr(preview_session, "preview_root", lambda: tmp_path)
    manager = preview_session.PreviewManager()
    cap = manager._max_sessions
    per_session = preview_session.SESSION_CACHE_MAX_BYTES

    for i in range(cap):
        sid = f"{i:016x}"
        manager._sessions[sid] = preview_session.PreviewSession(
            session_id=sid,
            vod_url=f"https://www.twitch.tv/videos/{i}",
            master_url="",
            entry_url="",
            platform="Twitch",
            cache_dir=tmp_path / sid,
            kind="hls",
        )
        manager._sessions[sid].cache_bytes = per_session  # exactly at its own cap

    stats = manager.stats()
    assert stats["max_session_bytes"] == per_session
    assert stats["ceiling_bytes"] == per_session * cap
    assert stats["over_ceiling_sessions"] == 0
    assert stats["used_fraction"] == 1.0, (
        "a table at exactly per-session-cap x table-cap must read used_fraction 1.0"
    )

    # The negative arm: one directory past its own cap is what the ceiling is for.
    manager._sessions["f" * 16] = preview_session.PreviewSession(
        session_id="f" * 16,
        vod_url="https://www.twitch.tv/videos/999",
        master_url="",
        entry_url="",
        platform="Twitch",
        cache_dir=tmp_path / ("f" * 16),
        kind="hls",
    )
    manager._sessions["f" * 16].cache_bytes = per_session + 1
    assert manager.stats()["over_ceiling_sessions"] == 1


def test_the_sweeper_enforces_the_cap_on_warm_rows(tmp_path, monkeypatch):
    """The warm insert paths skip the cap ON PURPOSE (they run on the click).

    Measured 2026-11-15 after warming two channels at 8 slots each plus 11 live
    sessions: `sessions 28 / max_sessions 12`, with `_MAX_SESSIONS` still 20 —
    eight rows past the HARD cap, because nothing swept by COUNT.
    `_cleanup_stale_sessions` only removed closed rows and rows past
    `SESSION_TTL_SEC`.

    The arms below pin both halves of the rule: rows idle past the 15 s protect
    window are trimmed down to the soft cap, and a row read inside that window
    survives — it is the warm row the user is about to click.
    """
    monkeypatch.setattr(preview_session, "preview_root", lambda: tmp_path)
    manager = preview_session.PreviewManager()
    cap = manager._max_sessions

    now = time.time()
    total = cap + 8
    for i in range(total):
        sid = f"{i:016x}"
        sess = preview_session.PreviewSession(
            session_id=sid,
            vod_url=f"https://www.twitch.tv/videos/{i}",
            master_url="",
            entry_url="",
            platform="Twitch",
            cache_dir=tmp_path / sid,
            kind="hls",
        )
        # Row 0 is the coldest; the last row is the one a user is clicking now.
        sess.last_access = now if i == total - 1 else now - (1000 - i)
        manager._sessions[sid] = sess

    manager._cleanup_stale_sessions()

    assert len(manager._sessions) < total, (
        "the sweeper left every warm row in place; a table past its hard cap "
        "is what made /api/preview/cache/stats read 28 against 12"
    )
    assert len(manager._sessions) <= max(cap, 1), (
        f"the sweeper left {len(manager._sessions)} rows against a soft cap of {cap}"
    )
    hottest = f"{total - 1:016x}"
    assert hottest in manager._sessions, (
        "the sweeper evicted the row that was read in the last 15 s — that is "
        "the warm row the click is about to use"
    )
