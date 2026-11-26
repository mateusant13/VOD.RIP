"""The supervisor swaps itself at a clean boundary instead of outliving its spec.

MEASURED 2026-11-26, this box: the resident child of a 12 000 s-old supervisor
still ran the unpinned BLAS arenas (4 992.9 MiB private commit against 93.0 MiB
resident, 21 threads) hours after `_child_env` pinned the child to 2 threads.
Nothing restarts a healthy supervisor, so the fix it did not contain could never
reach the pipeline. These arms drive the REAL `main()` loop with a fake child
that exits cleanly, which is the only boundary where the swap is safe.
"""
from __future__ import annotations

import pytest

import worker_server


class _Stopped(Exception):
    pass


class _CleanChild:
    """A child that finishes one pass and exits rc=0."""

    pid = 4242
    stdout = None

    def wait(self) -> int:
        return 0


def _drive_one_clean_pass(monkeypatch, tmp_path, *, stale: str | None):
    """Run main() up to the post-pass decision; return the supersede calls."""
    monkeypatch.setattr(worker_server, "LOG_DIR", tmp_path)
    monkeypatch.setattr(worker_server, "_singleton_mutex_held", lambda: False)
    monkeypatch.setattr(worker_server, "worker_live_cheap", lambda **kw: False)
    monkeypatch.setattr(worker_server, "_takeover_requested", lambda: False)
    monkeypatch.setattr(worker_server, "_await_pressure_clear", lambda *a, **kw: None)
    monkeypatch.setattr(worker_server, "_queue_has_open_rows", lambda: True)
    monkeypatch.setattr(
        worker_server, "open_rotating", lambda *a, **kw: open(tmp_path / "w.log", "a", encoding="utf-8")
    )
    monkeypatch.setattr(worker_server, "_pump", lambda *a, **kw: None)
    monkeypatch.setattr(worker_server, "_resource_watchdog", lambda *a, **kw: None)
    monkeypatch.setattr(worker_server, "_stall_watchdog", lambda *a, **kw: None)
    monkeypatch.setattr(worker_server, "_job_liveness_reaper", lambda *a, **kw: None)
    monkeypatch.setattr(worker_server, "_proc_birth", lambda pid: None)
    monkeypatch.setattr(worker_server, "_child_cost", lambda *a, **kw: None)
    monkeypatch.setattr(worker_server, "_should_stop_after_clean_exit", lambda: False)
    monkeypatch.setattr(worker_server, "_newer_code", lambda born, root=None: stale)
    monkeypatch.setattr(worker_server.hidden_spawn, "Popen", lambda cmd, **kw: _CleanChild())
    import services.system_pressure as sp

    monkeypatch.setattr(sp, "pressure_disabled", lambda: True)

    superseded: list[str] = []
    monkeypatch.setattr(
        worker_server, "_supersede_self", lambda logf, reason: superseded.append(reason) or (_ for _ in ()).throw(_Stopped())
    )
    # `_finished_job_count` is read ONCE before the spawn and once again after
    # the pass, so the stop belongs to the SECOND call: the negative arm must
    # get past the supersede decision and die immediately after it.
    calls: list[int] = []

    def _finished() -> int:
        calls.append(1)
        if len(calls) > 1:
            raise _Stopped
        return 0

    monkeypatch.setattr(worker_server, "_finished_job_count", _finished)
    with pytest.raises(_Stopped):
        worker_server.main()
    return superseded


def test_a_stale_generation_replaces_itself_after_a_clean_pass(monkeypatch, tmp_path):
    superseded = _drive_one_clean_pass(monkeypatch, tmp_path, stale="worker_server.py")
    assert superseded == ["worker_server.py"], (
        "a generation older than its sources kept supervising — the landed pin "
        f"would never reach the child (calls: {superseded})"
    )


def test_a_current_generation_keeps_supervising(monkeypatch, tmp_path):
    superseded = _drive_one_clean_pass(monkeypatch, tmp_path, stale=None)
    assert superseded == [], "a current generation restarted itself — a boot loop"
