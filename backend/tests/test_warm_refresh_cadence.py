"""The warm refresh interval has to survive a restart.

MEASURED 2026-11-16: six API restarts in 34 minutes (a lane editing `backend/**`
while measuring) ran a full pass each time — 145.2 s and 168.6 s, writing
19-37 MB per pass, billed to the tree as 40.7 MB/s at 9 953 read ops/s. TICK_SEC
is the declared interval between passes, but the clock started again at every
boot, so a restart always bought a pass.
"""
from __future__ import annotations

import threading
import time

from services.preview import warm_refresher as wr


def _run_loop_once(monkeypatch, last_pass_at: float | None) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(wr, "START_DELAY_SEC", 0.0)
    monkeypatch.setattr(wr, "TICK_SEC", 0.5)
    monkeypatch.setattr(wr, "load_state", lambda: {} if last_pass_at is None else {"last_pass_at": last_pass_at})
    monkeypatch.setattr(wr, "run_pass", lambda stop=None: calls.append(1))
    stop = threading.Event()
    thread = threading.Thread(target=wr._loop, args=(stop,), daemon=True)
    thread.start()
    time.sleep(0.25)
    stop.set()
    thread.join(timeout=2.0)
    return calls


def test_a_restart_inside_the_tick_runs_no_pass(monkeypatch):
    assert _run_loop_once(monkeypatch, time.time()) == []


def test_a_restart_after_the_tick_runs_the_pass(monkeypatch):
    assert _run_loop_once(monkeypatch, time.time() - 3600.0) == [1]


def test_a_pass_records_its_end_time(monkeypatch):
    saved: list[dict] = []
    monkeypatch.setattr(wr, "_save_state", lambda state: saved.append(dict(state)))
    # run_pass is exercised end to end elsewhere; here the contract is the write.
    monkeypatch.setattr(wr, "build_plan", lambda: {"stats": {}, "rows": [], "plan_id": "p"})
    wr.run_pass(stop=threading.Event())
    assert saved and isinstance(saved[-1].get("last_pass_at"), float), saved[-1:]
