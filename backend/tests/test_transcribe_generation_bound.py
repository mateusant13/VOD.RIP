"""A transcribe child's arenas are freed with its PROCESS, so the loop ends its
generation between jobs.

MEASURED 2026-11-27 (DM dm-7cc38de8746e26432453): pid 24004 (born 03:12:47) held
5.01 GB of private commit against rss 1.22 GB and a declared 2.0 GiB ceiling for
one child, while a fresh pinned generation boots at 925-1026 MB with torch
loaded. The decision is a pure predicate so both directions are decidable here;
the loop reads it only when nothing is pending, so no claim is ever orphaned.
"""
from services.archive_transcribe import (
    _GENERATION_MAX_JOBS,
    _GENERATION_MAX_S,
    _generation_should_end,
    _generation_spent,
)


def test_a_child_inside_its_declared_lifetime_keeps_running():
    assert _generation_spent(_GENERATION_MAX_S / 2, _GENERATION_MAX_JOBS - 1) is False


def test_the_wall_clock_ends_the_generation_on_its_own():
    assert _generation_spent(_GENERATION_MAX_S, 0) is True
    assert _generation_spent(_GENERATION_MAX_S + 1.0, 0) is True


def test_the_job_count_ends_the_generation_on_its_own():
    assert _generation_spent(0.0, _GENERATION_MAX_JOBS) is True
    assert _generation_spent(0.0, _GENERATION_MAX_JOBS + 1) is True


def test_a_spent_generation_with_work_in_flight_is_not_ended():
    """The other direction: a 4x-spent child still running a job keeps it.

    Ending the process here hands the row back as a RETRY (its lease only
    expires with the owner), so the bound must never reach a claim.
    """
    assert _generation_should_end(
        _GENERATION_MAX_S * 5.0, _GENERATION_MAX_JOBS * 2, pending=True
    ) is False


def test_the_same_generation_ends_the_moment_nothing_is_in_flight():
    assert _generation_should_end(
        _GENERATION_MAX_S * 5.0, _GENERATION_MAX_JOBS * 2, pending=False
    ) is True


def test_the_in_process_host_is_never_bounded():
    """Only the respawned child ends its generation.

    ``start_worker`` (the app lifespan thread) has NO respawner: ending its loop
    would stop transcription for the life of the app. Measured 2026-11-27: the
    relaunched surface ran the worker in-process (log: "Detached worker exited -
    in-process archive worker started"), so the default must stay unbounded.
    """
    import inspect

    from services import archive_transcribe as at

    assert inspect.signature(at.run_worker).parameters["bounded_generation"].default is False
    assert inspect.signature(at._run_worker).parameters["bounded_generation"].default is False


def test_a_spent_in_process_generation_releases_its_arenas(monkeypatch):
    """The app-hosted worker has no respawner: it must RELEASE, not exit.

    Measured on the relaunch: the live generation is `run.py` hosting the worker
    in-process (bounded_generation=False), so the process exit the detached child
    uses is unavailable - the arenas have to be closed and reloaded instead.
    """
    from services import archive_transcribe as at

    calls = []
    monkeypatch.setattr(at, "close_model", lambda: calls.append("close"))
    monkeypatch.setattr(at, "_drop_thread_models", lambda: calls.append("drop"))
    monkeypatch.setattr(at, "_parakeet_global", object(), raising=False)
    monkeypatch.setattr(at, "_parakeet_resident", False, raising=False)

    assert at._release_generation_arenas(3600.0, 20) is True
    assert calls == ["close"]


def test_a_pinned_recognizer_survives_a_spent_generation(monkeypatch):
    from services import archive_transcribe as at

    calls = []
    monkeypatch.setattr(at, "close_model", lambda: calls.append("close"))
    monkeypatch.setattr(at, "_drop_thread_models", lambda: calls.append("drop"))
    monkeypatch.setattr(at, "_parakeet_global", object(), raising=False)
    monkeypatch.setattr(at, "_parakeet_resident", True, raising=False)

    assert at._release_generation_arenas(3600.0, 20) is False
    assert calls == []

def test_the_in_process_host_releases_where_the_child_exits():
    """The WIRING, not the helper: an unbounded host must resolve to `release`.

    Measured 2026-11-27: the first cut put the release branch inside
    `if not once and bounded_generation:`, so it could never run for the app-hosted
    worker while helper-only arms stayed green. This arm fails on that shape.
    """
    from services import archive_transcribe as at

    assert at._generation_action(True, 3600.0, 20, []) == "exit"
    assert at._generation_action(False, 3600.0, 20, []) == "release"
    assert at._generation_action(False, 3600.0, 20, [object()]) == "keep"
    assert at._generation_action(False, 60.0, 2, []) == "keep"
