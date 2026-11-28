"""A closed claim gate must be read BEFORE the 1.65 GB model load.

MEASURED 2026-11-11 (stutter DMs dm-332455be / dm-0748946d): `python.exe(20780)`'s
tree held 8-9 % of the machine across three episodes in 60 min. Each `--once`
child loaded torch+panns+parakeet (`CHILD_FIRST_INFERENCE_READ_MB = 1653.6`),
then found `claim_gate_reason()` closed ("user focus on <channel>", "no queued
row is due"), spent its hour claiming nothing, and the supervisor respawned it —
1.65 GB of model re-reads per hour for zero rows.

Arms at the real entry point (`archive_transcribe.run_worker`):
  * gate closed (a reason that is not a CLAIM DEFECT) -> exits before `_run_worker`;
  * gate says CLAIM DEFECT -> the pass RUNS (the defect must stay visible);
  * gate unreadable -> the pass RUNS (a broken probe never skips work).
"""

import sys
import types
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


@pytest.fixture()
def worker(monkeypatch):
    from services import archive_transcribe as at

    ran = {"value": False}

    def fake_run_worker(**_kw):
        ran["value"] = True

    # The real call is `_transcription_worker_owner(owner_name)` (MEASURED
    # 2026-11-28: a zero-arg fake raised TypeError inside run_worker and the two
    # arms below then "passed" on the exception path instead of the gate path).
    monkeypatch.setattr(at, "_has_any_job_row", lambda: True)
    monkeypatch.setattr(at, "_transcription_worker_owner", lambda *_a, **_kw: _NullCtx())
    monkeypatch.setattr(at, "_run_worker", fake_run_worker)
    return at, ran


class _NullCtx:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def test_closed_gate_exits_before_the_model_load(worker, monkeypatch):
    at, ran = worker
    # monkeypatch, never a bare assignment: `at` is a MODULE, so `at.x = v`
    # survives the test and every later file in the session sees it (measured
    # 2026-11-19: this file left `claim_gate_reason` raising "db gone", and all
    # six arms of test_claim_gate_reason.py died on it when both ran in one
    # slice).
    monkeypatch.setattr(
        at, "claim_gate_reason",
        lambda: "user focus on kick titiltei — other transcribe rows wait")

    at.run_worker(once=True)  # returns: under pytest the once-pass never os._exit's

    assert ran["value"] is False, "the pass loaded the model for a gate that could not claim"


def test_the_once_pass_never_exits_the_host_under_pytest(worker):
    """RED ARM: `_finish_once_pass` calling os._exit under pytest kills the suite.

    MEASURED 2026-11-27: the e2e suite vanished with rc 0, no summary and no
    junit file because a preflight os._exit took pytest down with it.
    """
    at, ran = worker
    assert "pytest" in sys.modules
    assert at._finish_once_pass() is True, (
        "a no-work --once pass must RETURN under pytest, never os._exit(0)"
    )
    assert ran["value"] is False


def test_a_claim_defect_still_runs_the_pass(worker, monkeypatch):
    at, ran = worker
    monkeypatch.setattr(
        at, "claim_gate_reason",
        lambda: "659 row(s) are due but none was claimed — that is a CLAIM DEFECT, not a gate")

    at.run_worker(once=True)

    assert ran["value"] is True, "a broken gate must never be hidden by the preflight"


def test_unreadable_gate_runs_the_pass(worker, monkeypatch):
    at, ran = worker

    def boom():
        raise RuntimeError("db gone")

    monkeypatch.setattr(at, "claim_gate_reason", boom)

    at.run_worker(once=True)

    assert ran["value"] is True, "a probe failure must fall back to working"
