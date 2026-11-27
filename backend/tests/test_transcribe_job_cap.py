"""The hard PROCESS CPU cap the transcription worker carries on Windows.

MEASURED 2026-11-09 (stutter DM dm-5b4d34cdfeaeb0809449.md, culprit
`python.exe(49932)` = `backend/worker_server.py`, 16.4% of the machine over 3
procs): the Job Object rate was derived from the ASR THREAD plan
(`_cpu_thread_budget() / cpu_count`), which on a 20-core host is 40% of the whole
machine -- 8 cores for a background lane. Those are two different questions, and
conflating them is what made the ceiling meaningless: the cap must be a number
the owner's interactive work never waits behind.

These tests pin the SEPARATION, not a number: the process rate must come from
`_job_cap_rate()` (its own env knob), the ASR plan must keep its own answer, and
the default must leave most of the box free.
"""
from __future__ import annotations

import os

from services import archive_transcribe as at


def test_the_default_ceiling_leaves_most_of_the_box_free(monkeypatch):
    monkeypatch.delenv(at.JOB_CAP_CORES_ENV, raising=False)
    cpu = max(1, os.cpu_count() or 1)
    rate = at._job_cap_rate()
    cores = rate / 10000.0 * cpu
    assert rate >= 1, "a zero rate would stop the worker entirely"
    if cpu >= 8:
        assert cores <= cpu / 4 + 0.0001, (
            f"the default cap is {cores:.2f} of {cpu} cores -- a background "
            "transcription lane must not own a quarter of the machine"
        )


def test_the_core_knob_pins_the_rate(monkeypatch):
    cpu = max(1, os.cpu_count() or 1)
    monkeypatch.setenv(at.JOB_CAP_CORES_ENV, "1")
    assert abs(at._job_cap_rate() - int(10000 / cpu)) <= 1
    monkeypatch.setenv(at.JOB_CAP_CORES_ENV, "2")
    assert abs(at._job_cap_rate() - int(20000 / cpu)) <= 1


def test_a_bad_or_absurd_knob_never_widens_the_cap(monkeypatch):
    monkeypatch.delenv(at.JOB_CAP_CORES_ENV, raising=False)
    default_rate = at._job_cap_rate()
    monkeypatch.setenv(at.JOB_CAP_CORES_ENV, "not-a-number")
    assert at._job_cap_rate() == default_rate, (
        "an unparsable knob must fall back to the default, never widen the cap"
    )
    monkeypatch.setenv(at.JOB_CAP_CORES_ENV, "100000")
    assert at._job_cap_rate() <= 10000, "a cap above one core-per-core is not a cap"
    assert at._job_cap_rate() == 10000, "the clamped cap must be exactly one core-per-core"
    monkeypatch.setenv(at.JOB_CAP_CORES_ENV, "-3")
    assert at._job_cap_rate() >= 1


def test_the_cap_is_not_the_thread_plan(monkeypatch):
    """The two knobs are independent: widening the ASR plan must not widen the process cap."""
    monkeypatch.delenv(at.JOB_CAP_CORES_ENV, raising=False)
    before = at._job_cap_rate()
    monkeypatch.setenv(at.CPU_CAP_ENV, "0.4")
    assert at._job_cap_rate() == before
    monkeypatch.setenv(at.JOB_CAP_CORES_ENV, "1")
    assert at._job_cap_rate() < before or before <= 1
