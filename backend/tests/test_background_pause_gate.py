"""Owner switch: pause slow-and-steady work (Settings > Danger Zone).

Order 2026-11-23, verbatim: *"bota sair do app, e pausar o 'slow and steady' ou
entao o run de qualquer coisa em background que nao seja fruto do que o usuario
interagiu diretamente. só esses."*

These arms drive the REAL gates at each background-work chokepoint. Each one asserts that
the pass body never runs while paused — monkeypatching the first data access to
raise, so a gate that forgot to check fails loudly instead of quietly doing work.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import user_activity  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_switch():
    user_activity.reset_for_tests()
    yield
    user_activity.reset_for_tests()


def test_warm_pass_returns_paused_without_planning(monkeypatch):
    from services.preview import warm_refresher

    monkeypatch.setattr(warm_refresher, "_pass_lock", _boom_when_acquired())
    user_activity.set_background_paused(True)
    assert warm_refresher.run_pass() == {"paused": True}


def _boom_when_acquired():
    class _Lock:
        def acquire(self, blocking=False):  # noqa: ARG002
            raise AssertionError("paused warm pass took the pass lock")

    return _Lock()


def test_scheduler_takeover_reports_paused_and_pass_never_starts(monkeypatch):
    from services import archive_scheduler

    user_activity.set_background_paused(True)
    # Unbounded by design: unlike the activity gate there is no streak that
    # opens by itself while the switch is on.
    for _ in range(5):
        assert archive_scheduler._owner_took_over("ingest") is True

    def _boom():
        raise AssertionError("paused scheduler pass read channels")

    monkeypatch.setattr(archive_scheduler, "_channels", _boom)
    archive_scheduler._run_pass()  # must return before touching the archive


def test_resume_lets_the_gates_through_again():
    from services import archive_scheduler

    user_activity.set_background_paused(True)
    assert archive_scheduler._owner_took_over("ingest") is True
    user_activity.set_background_paused(False)
    assert archive_scheduler._owner_took_over("ingest") is False
    assert user_activity.background_paused() is False


def test_transcribe_claim_loop_stops_before_claiming():
    """The worker loop's claim site consults the switch BEFORE `_claim_next_job`.

    Proven at the gate, not by running a decode: the function under test is the
    real loop helper that owns the claim, and a paused arm must never reach the
    claim call.
    """
    import re
    from pathlib import Path as _P

    src = (_P(__file__).resolve().parent.parent / "services" / "archive_transcribe.py").read_text(
        encoding="utf-8"
    )
    # The gate must sit above the claim in the same block, importing the REAL
    # flag (a same-named local would be the bug this asserts against).
    block = re.search(
        r"from services\.user_activity import background_paused as _bg_paused\s*\n\s*\n?\s*if _bg_paused\(\):\s*\n\s*return\s*\n\s*job = _claim_next_job\(",
        src,
    )
    assert block, "pause gate missing or moved below the claim"


def test_persisted_switch_reaches_a_reader_that_never_called_the_setter(tmp_path, monkeypatch):
    """A fresh process starts with `_background_paused = None`: only the file answers."""
    import json
    import time

    from services import settings

    # Ask the same resolver the real reader calls: the suite's autouse appdata
    # fixture redirects it to this test's tmp_path/VOD.RIP.
    path = settings._get_appdata_dir() / "settings.json"
    monkeypatch.setattr(user_activity, "_background_paused", None)
    monkeypatch.setattr(user_activity, "_pause_file_state", None)
    stamp = [time.time() + 10]

    def _write(payload):
        path.write_text(json.dumps(payload), encoding="utf-8")
        stamp[0] += 10  # force a distinct mtime: the cache is mtime-keyed
        os.utime(path, (stamp[0], stamp[0]))

    _write({"background_paused": False})
    assert user_activity.background_paused() is False
    _write({"background_paused": True})
    assert user_activity.background_paused() is True
    _write({})
    assert user_activity.background_paused() is False  # absent is not paused


def test_background_daemon_does_not_boot_a_worker_while_paused(monkeypatch, caplog):
    from services import archive_db, hidden_spawn
    import background_server

    user_activity.set_background_paused(True)
    # Every later guard says "spawn"; only the switch may stop this call.
    monkeypatch.setattr(archive_db, "has_pending_jobs", lambda: True)
    monkeypatch.setattr(archive_db, "worker_live", lambda **kw: False)
    monkeypatch.setattr(hidden_spawn, "mutex_exists", lambda name: False)

    def _boom(*args, **kwargs):  # leaf stub: the real spawn is the failure signal
        raise AssertionError("paused daemon spawned a worker")

    monkeypatch.setattr(hidden_spawn, "Popen", _boom)
    with caplog.at_level(logging.DEBUG, logger=background_server.logger.name):
        background_server._maybe_spawn_worker()
    assert "background work is PAUSED by the owner" in caplog.text

    src = Path(background_server.__file__).read_text(encoding="utf-8")
    assert re.search(
        r'if background_paused\(\):\s*\n\s*_log\.debug\("background work is PAUSED[^"]*"\)\s*\n\s*return\s*\n\s*if not archive_db\.has_pending_jobs\(\):',
        src,
    ), "pause gate missing or moved below the spawn checks"


def test_worker_supervisor_pauses_before_spawning_a_child(tmp_path, monkeypatch):
    from services import system_pressure
    import worker_server

    class _Stopped(Exception):
        pass

    class _Capture:
        def __init__(self):
            self.lines = []

        def write(self, text):
            self.lines.append(text)

        def flush(self):
            pass

        def close(self):
            pass

    user_activity.set_background_paused(True)
    monkeypatch.setattr(worker_server, "LOG_DIR", tmp_path)
    monkeypatch.setattr(worker_server, "_singleton_mutex_held", lambda: False)
    monkeypatch.setattr(worker_server, "worker_live_cheap", lambda **kw: False)
    monkeypatch.setattr(worker_server, "_live_consumer_present", lambda: False)
    monkeypatch.setattr(worker_server, "_await_pressure_clear", lambda *a, **kw: None)
    monkeypatch.setattr(system_pressure, "pressure_disabled", lambda: True)
    monkeypatch.setattr(worker_server, "_queue_has_open_rows", lambda: True)
    capture = _Capture()
    monkeypatch.setattr(worker_server, "open_rotating", lambda *a, **kw: capture)

    def _boom(*args, **kwargs):  # leaf stub: the real spawn is the failure signal
        raise AssertionError("paused supervisor spawned a child")

    monkeypatch.setattr(worker_server.hidden_spawn, "Popen", _boom)
    waits = []

    def _stop(*args, **kwargs):
        waits.append(args)
        raise _Stopped

    monkeypatch.setattr(worker_server, "_sleep", _stop)
    with pytest.raises(_Stopped):
        worker_server.main()
    assert waits, "paused branch never reached its wait"
    assert "background work is PAUSED by the owner" in "".join(capture.lines)

    src = Path(worker_server.__file__).read_text(encoding="utf-8")
    assert re.search(
        r'if background_paused\(\):\s*\n\s*_log\(logf, "background work is PAUSED[^"]*"\)\s*\n\s*_sleep\([^\n]*\)\s*\n\s*continue\s*\n\s*done_before = _finished_job_count\(\)',
        src,
    ), "pause gate missing or moved below the child spawn"
