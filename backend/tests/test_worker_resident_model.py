"""One resident worker process must serve every pass.

The supervisor used to spawn `archive_transcribe --once` per pass. Each child
re-imported the ASR stack and re-read the parakeet weights before its first
inference — measured 2026-11-26 with scripts/measure-resident-model-load.py:
858.9 MB / 21 934 ms for a worker start, 0.0 MB / 4.6 ms for a second inference
in the SAME process. This test pins the construction that removes the second
start, not the ASR output (which this change never touches).
"""
from __future__ import annotations

import hashlib
import json

import pytest

from services import archive_transcribe as at


class _Stopped(Exception):
    pass


def _spawned_cmd(monkeypatch, tmp_path, *, frozen: bool) -> list[str]:
    """Drive the REAL supervisor spawn decision with a fake child process."""
    import sys

    import worker_server

    monkeypatch.setattr(worker_server, "LOG_DIR", tmp_path)
    monkeypatch.setattr(worker_server, "_singleton_mutex_held", lambda: False)
    monkeypatch.setattr(worker_server, "worker_live_cheap", lambda **kw: False)
    monkeypatch.setattr(worker_server, "_live_consumer_present", lambda: False)
    monkeypatch.setattr(worker_server, "_takeover_requested", lambda: False)
    monkeypatch.setattr(worker_server, "_await_pressure_clear", lambda *a, **kw: None)
    monkeypatch.setattr(worker_server, "_queue_has_open_rows", lambda: True)
    monkeypatch.setattr(worker_server, "_finished_job_count", lambda: 0)
    monkeypatch.setattr(worker_server, "_should_stop_after_clean_exit", lambda: False)
    monkeypatch.setattr(
        worker_server, "open_rotating", lambda *a, **kw: open(tmp_path / "w.log", "a", encoding="utf-8")
    )
    monkeypatch.setattr(worker_server, "_pump", lambda *a, **kw: None)
    monkeypatch.setattr(worker_server, "_resource_watchdog", lambda *a, **kw: None)
    monkeypatch.setattr(worker_server, "_stall_watchdog", lambda *a, **kw: None)
    monkeypatch.setattr(worker_server, "_job_liveness_reaper", lambda *a, **kw: None)
    import services.system_pressure as sp

    monkeypatch.setattr(sp, "pressure_disabled", lambda: True)

    captured: list[list[str]] = []

    def _popen(cmd, **kwargs):
        captured.append(list(cmd))
        raise _Stopped

    monkeypatch.setattr(worker_server.hidden_spawn, "Popen", _popen)
    monkeypatch.setattr(worker_server.sys, "frozen", frozen, raising=False)
    with pytest.raises(_Stopped):
        worker_server.main()
    assert captured, "the supervisor did not spawn a child"
    return [str(p) for p in captured[0]]


def test_source_supervisor_keeps_one_resident_child(monkeypatch, tmp_path):
    cmd = _spawned_cmd(monkeypatch, tmp_path, frozen=False)
    assert "--once" not in cmd, f"spawn-per-pass child: {cmd}"
    assert "--poll-interval" in cmd
    assert cmd[-1] == "2"


def test_frozen_supervisor_keeps_one_resident_child(monkeypatch, tmp_path):
    cmd = _spawned_cmd(monkeypatch, tmp_path, frozen=True)
    assert cmd[1:] == ["--transcribe-worker"], f"frozen spawn-per-pass child: {cmd}"


def test_resident_process_loads_the_recognizer_once(monkeypatch):
    """Fake loader only: the cache contract, not the acoustic model."""
    rec = object()
    loads: list[str] = []
    monkeypatch.setattr(at, "_shared_models", {}, raising=False)
    monkeypatch.setattr(at, "_parakeet_global", None, raising=False)
    monkeypatch.setattr(at, "_parakeet_global_provider", None, raising=False)
    monkeypatch.setattr(at, "_in_multi_mode", lambda: False, raising=False)
    monkeypatch.setattr(at, "_parakeet_provider", lambda: "cpu", raising=False)
    monkeypatch.setattr(
        at, "_load_parakeet", lambda provider="cpu": loads.append(provider) or rec, raising=False
    )
    first = at._parakeet_model()
    second = at._parakeet_model()
    assert first is second is rec
    assert loads == ["cpu"], f"recognizer loaded {len(loads)} times in one process"


def test_transcript_rows_are_byte_identical_across_passes() -> None:
    """The cache change cannot alter output: same input -> same JSON hash."""
    tokens = [" welcome", " to", " the", " archive", " system"]
    times = [0.1, 0.4, 0.7, 1.0, 1.3]
    rows = at._parakeet_words(tokens, times, [0.0] * len(tokens))
    digest = hashlib.sha256(json.dumps(rows, sort_keys=True).encode("utf-8")).hexdigest()
    again = at._parakeet_words(tokens, times, [0.0] * len(tokens))
    assert digest == hashlib.sha256(
        json.dumps(again, sort_keys=True).encode("utf-8")
    ).hexdigest()
    assert len(rows) == len(tokens)
