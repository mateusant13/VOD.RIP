"""An idle unload must never happen while work is still waiting.

WHY (measured 2026-11-10, the watcher's `history.jsonl`, the transcribe child
as the accused tree of a stutter): pid 46064 read up to **522 MB/s** in single
ticks at 03:52:17-03:53:31Z with cpu 4 % while its RSS went **1 270 -> 2 082
MB** and back. That pair — memory climbing by the weight-set size while the
disk streams at hundreds of MB/s and the CPU stays idle — is a parakeet
reload, and `_maybe_close_idle_model` was unloading the recognizer on a queue
that still held 644 rows. `close_model` also shuts the download pool, so an
"idle" tick during a 25 min pull dropped the weights AND the pull executors.

The arms below pin BOTH directions: rows waiting -> the model stays; no rows
-> it is unloaded exactly as before (the RAM saving the idle path exists for).
"""
from __future__ import annotations

import pytest

from services import archive_transcribe as at


@pytest.fixture()
def loaded_model(monkeypatch):
    """A populated recognizer cache that is long past its idle window."""
    monkeypatch.setattr(at, "_parakeet_resident", False, raising=False)
    monkeypatch.setattr(at, "_shared_models", {"cpu": object()}, raising=False)
    monkeypatch.setattr(at, "_parakeet_global", object(), raising=False)
    monkeypatch.setattr(at, "_parakeet_last_used", 0.0, raising=False)
    monkeypatch.setattr(at, "_idle_close_seconds", lambda: 600.0, raising=False)
    closed: list[str] = []
    monkeypatch.setattr(at, "close_model", lambda: closed.append("closed"))
    return closed


def test_a_waiting_queue_keeps_the_recognizer_loaded(loaded_model, monkeypatch):
    """The reload costs ~1.2 GiB of reads; the RAM saving is not worth it."""
    monkeypatch.setattr(at, "_has_any_job_row", lambda: True)

    at._maybe_close_idle_model()

    assert loaded_model == [], "an unload happened while rows were queued"


def test_an_empty_queue_still_frees_the_recognizer(loaded_model, monkeypatch):
    """The idle-close path must survive: no rows waiting -> unload."""
    monkeypatch.setattr(at, "_has_any_job_row", lambda: False)

    at._maybe_close_idle_model()

    assert loaded_model == ["closed"]


def test_a_fresh_model_is_never_touched(loaded_model, monkeypatch):
    """Inside the idle window nothing is asked of the queue at all."""
    monkeypatch.setattr(at, "_parakeet_last_used", at.time.monotonic(), raising=False)
    asked: list[str] = []
    monkeypatch.setattr(at, "_has_any_job_row", lambda: asked.append("asked") or True)

    at._maybe_close_idle_model()

    assert loaded_model == [] and asked == []
