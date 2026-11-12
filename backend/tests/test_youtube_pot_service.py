"""youtube_pot_service unit checks.

The behavioural self-check that needs a live connect (`pot_service_ping` on an
unreachable address must answer False and never raise) used to run as an
import-time assert. Measured 2026-11-05: 200.5 ms of every boot, because the
Windows stack drops the SYN to port 1 instead of refusing it, so the probe
burned its whole 0.2 s timeout before the startup arm painted. It is now
deferred to the first POT call and memoised — these tests pin both halves:
no socket at import, loud ERROR on first use when the contract is broken.
"""

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from services.youtube_pot_service import (
    POT_DEFAULT_BASE,
    fetch_video_po_token,
    pot_service_ping,
    schedule_pot_service_warm,
)

BACKEND = Path(__file__).resolve().parents[1]


def _run(code: str) -> subprocess.CompletedProcess:
    """Run *code* in a fresh interpreter rooted at backend/ (real import)."""
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND),
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(BACKEND)},
    )


# --- deferred contract: no network on import -------------------------------

def test_import_opens_no_socket_and_starts_pending():
    """Import must be pure: no connect, and the verdict is still 'pending'.

    RED against the old module: it connected during import (calls non-empty)
    and had no `pot_service_contract_status` to read.
    """
    code = """
import json, socket
calls = []
_orig = socket.socket.connect
def _spy(self, addr):
    calls.append(addr)
    return _orig(self, addr)
socket.socket.connect = _spy
import services.youtube_pot_service as pot
assert calls == [], "import opened a socket: %r" % (calls,)
print(json.dumps({"state": pot.pot_service_contract_status()["state"]}))
"""
    proc = _run(code)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"state": "pending"}


def test_first_use_runs_the_contract_once(monkeypatch):
    """The memoised check runs on the FIRST POT call and never again."""
    import services.youtube_pot_service as pot

    monkeypatch.setattr(pot, "_contract_state", pot._CONTRACT_PENDING)
    probes = []
    real_ping = pot.pot_service_ping

    def counting_ping(base=POT_DEFAULT_BASE, timeout=0.0):
        if base == pot._CONTRACT_PROBE_BASE:
            probes.append(base)
        return real_ping(base, timeout=timeout)

    monkeypatch.setattr(pot, "pot_service_ping", counting_ping)
    monkeypatch.setattr(pot, "_http_post_json", lambda *a, **k: None)

    assert pot.fetch_video_po_token("dQw4w9WgXcQ") is None  # first use
    assert pot.fetch_video_po_token("dQw4w9WgXcQ") is None  # memoised
    assert probes == [pot._CONTRACT_PROBE_BASE], probes
    assert pot.pot_service_contract_status()["state"] == pot._CONTRACT_OK


def test_broken_contract_logs_error_on_first_use_and_never_raises(monkeypatch, caplog):
    """A violated contract fails LOUDLY at first use, not at import.

    Simulates the regression the assert exists to catch: ping claiming an
    unreachable base is up. The caller must still get None, not an exception.
    """
    import services.youtube_pot_service as pot

    monkeypatch.setattr(pot, "_contract_state", pot._CONTRACT_PENDING)
    monkeypatch.setattr(pot, "_contract_detail", None)
    # The regression the assert exists to catch: the HTTP helper claims an
    # unreachable address answered, i.e. ping no longer reports a dead base.
    monkeypatch.setattr(pot, "_http_get", lambda url, *, timeout: b"pong")

    with caplog.at_level(logging.ERROR, logger=pot.__name__):
        # First use of the POT path. The caller still gets the (wrong) True and
        # no exception — the contract verdict is a loud side channel.
        assert pot.pot_service_ping("http://127.0.0.1:4416") is True

    status = pot.pot_service_contract_status()
    assert status["state"] == pot._CONTRACT_FAILED, status
    assert status["detail"] and "AssertionError" in status["detail"], status
    assert any(
        "POT contract self-check FAILED" in r.getMessage() and r.levelno == logging.ERROR
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_dead_pot_url_on_first_use_does_not_kill_the_process():
    """Point the service at a dead base: first use returns None, process lives."""
    code = """
import json
import services.youtube_pot_service as pot
tok = pot.fetch_video_po_token("dQw4w9WgXcQ", base="http://127.0.0.1:1", timeout=0.2)
print(json.dumps({"tok": tok, "state": pot.pot_service_contract_status()["state"]}))
"""
    proc = _run(code)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"tok": None, "state": "ok"}


# --- unchanged public behaviour -------------------------------------------

def test_pot_ping_unreachable():
    assert pot_service_ping("http://127.0.0.1:1", timeout=0.2) is False


def test_fetch_po_token_empty_video_id():
    assert fetch_video_po_token("") is None
    assert fetch_video_po_token("dQw4w9WgXcQ", base="") is None


def test_pot_constants():
    assert POT_DEFAULT_BASE.startswith("http://")


def test_schedule_warm_idempotent():
    t1 = schedule_pot_service_warm()
    t2 = schedule_pot_service_warm()
    assert t1 is not None and t2 is not None
