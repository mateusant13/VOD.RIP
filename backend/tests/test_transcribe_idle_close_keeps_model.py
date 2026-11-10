"""An idle unload must never happen while work is still waiting — but the hold
itself is BOUNDED, because what is held is 4.31 GB of private commit.

WHY (measured 2026-11-10, the watcher's `history.jsonl`, the transcribe child
as the accused tree of a stutter): pid 46064 read up to **522 MB/s** in single
ticks at 03:52:17-03:53:31Z with cpu 4 % while its RSS went **1 270 -> 2 082
MB** and back. That pair — memory climbing by the weight-set size while the
disk streams at hundreds of MB/s and the CPU stays idle — is a parakeet
reload, and `_maybe_close_idle_model` was unloading the recognizer on a queue
that still held 644 rows. `close_model` also shuts the download pool, so an
"idle" tick during a 25 min pull dropped the weights AND the pull executors.

WHAT THE OTHER SIDE COSTS (watcher commit DM dm-004cf065aa255ec326cf, same
day): the loaded engine parks 4.31 GB of private commit at 70 % charge with no
CPU progress, and a pull-only wait on one 24.5 ks VOD lasts ~25 min. So the
recognizer is held across a SHORT gap and released past `_idle_hold_seconds()`
(default 1800 s), even though rows are queued.

The arms below pin all three directions: a short gap with rows waiting -> the
model stays; rows waiting past the hold ceiling -> the commit is released; no
rows -> released exactly as before (the RAM saving the idle path exists for).
"""
from __future__ import annotations

import pytest

from services import archive_transcribe as at


@pytest.fixture()
def loaded_model(monkeypatch):
    """A populated recognizer cache plus a handle on what was unloaded."""
    monkeypatch.setattr(at, "_parakeet_resident", False, raising=False)
    monkeypatch.setattr(at, "_shared_models", {"cpu": object()}, raising=False)
    monkeypatch.setattr(at, "_parakeet_global", object(), raising=False)
    monkeypatch.setattr(at, "_idle_close_seconds", lambda: 600.0, raising=False)
    monkeypatch.setattr(at, "_idle_hold_seconds", lambda: 1800.0, raising=False)
    closed: list[str] = []
    monkeypatch.setattr(at, "close_model", lambda: closed.append("closed"))
    return closed


def _idle_for(monkeypatch, seconds: float) -> None:
    monkeypatch.setattr(
        at, "_parakeet_last_used", at.time.monotonic() - seconds, raising=False
    )


def test_a_waiting_queue_keeps_the_recognizer_loaded(loaded_model, monkeypatch):
    """A gap between jobs costs ~1.2 GiB of reads to close; 700 s of it is not."""
    _idle_for(monkeypatch, 700.0)
    monkeypatch.setattr(at, "_has_any_job_row", lambda: True)

    at._maybe_close_idle_model()

    assert loaded_model == [], "an unload happened during a short waiting gap"


def test_a_waiting_queue_past_the_hold_ceiling_releases_the_commit(
    loaded_model, monkeypatch
):
    """4.31 GB parked through a whole pull is a freeze the owner pays for."""
    _idle_for(monkeypatch, 1900.0)
    monkeypatch.setattr(at, "_has_any_job_row", lambda: True)

    at._maybe_close_idle_model()

    assert loaded_model == ["closed"], "the commit stayed parked past the ceiling"


def test_an_empty_queue_still_frees_the_recognizer(loaded_model, monkeypatch):
    """The idle-close path must survive: no rows waiting -> unload."""
    _idle_for(monkeypatch, 700.0)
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
