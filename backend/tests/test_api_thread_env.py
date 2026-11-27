"""The API pins torch's import-time arenas; the detached worker keeps its own.

Both invariants are assert-based self-checks on the change in this lane:
  * `run.py` ASSIGNS 1 to OMP/MKL before any torch import, so an inherited
    value cannot re-inflate the API's private commit by ~613 MB;
  * `worker_server._child_env()` still ASSIGNS 2, so ASR keeps its threads;
  * the live-probe session uses the one measured HTTP pool width, not 64.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


def test_api_pins_torch_arenas_over_an_inherited_value():
    env = os.environ.copy()
    env["OMP_NUM_THREADS"] = "8"
    env["MKL_NUM_THREADS"] = "8"
    proc = subprocess.run(
        [sys.executable, "-c", "import os, run; print(os.environ['OMP_NUM_THREADS'], os.environ['MKL_NUM_THREADS'])"],
        cwd=str(BACKEND),
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert proc.returncode == 0, proc.stderr[-1000:]
    assert proc.stdout.strip() == "1 1", f"run.py must override inherited OMP/MKL: {proc.stdout!r}"


def test_detached_worker_keeps_its_own_thread_count():
    from worker_server import _child_env

    env = _child_env()
    assert env["OMP_NUM_THREADS"] == "2", "ASR child must not inherit the API's pin"
    assert env["MKL_NUM_THREADS"] == "2"


def test_live_probe_session_uses_the_measured_pool_width():
    from services import http_pool, live_capture

    adapter = live_capture._LIVE_HTTP.get_adapter("https://example.invalid/")
    assert getattr(adapter, "_pool_maxsize", 0) == http_pool.DEFAULT_POOL_MAXSIZE
