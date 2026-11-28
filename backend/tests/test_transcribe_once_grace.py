"""A `--once` pass keeps a LOADED ASR graph across a momentary queue gap.

WHY (measured 2026-11-09, psutil io_counters over a real `--once` pass —
runs/TC-20261109-transcribe-read.md): one child reads 1 653.6 MB before its
first inference (torch/torchaudio/panns_inference import for the events stage
~1.1 GB + parakeet weights 416.5 MB), bursting at 343 MB/s and putting 3.5 GB
of PHYSICAL reads on the volume — the interactive stutter that was reported as
"11.7 MB/s, 45 ms per disk op". Every LATER job in the SAME process reads ~0,
because the recognizer is cached in `_shared_models`. The defect was the pass
ENDING at the first instant nothing was claimable (a row in its retry backoff,
a gate cooldown, an orphan 'running' row holding the cap): the supervisor then
spawned a fresh child and re-paid the whole 1 653.6 MB for the next job.

The two arms below are the SAME workload with different grace:
  * grace 0  -> the pre-fix behaviour: the pass ends after its first job.
  * grace > 0 -> the job that becomes claimable inside the window is served by
                 the SAME process and the recognizer is loaded ONCE.

No DB, no network, no model: `_claim_next_job`, `_process_job` and
`_load_parakeet` are scripted, so the assertion is about the LOOP's residency
contract, which is the thing the measurement attributed the bytes to.
"""
import time

import pytest

from services import archive_transcribe as at


def _run_pass(monkeypatch, grace_s: float, *, any_row: bool = True) -> dict:
    """One `--once` pass over a queue where job-b arrives mid-gap.

    ``any_row=False`` models a queue that HAD rows at boot (so the `--once`
    preflight passes) and is drained by the time the pass goes idle: the pass
    must then exit instead of waiting out the grace.
    """
    monkeypatch.setenv(at.ONCE_GRACE_ENV, str(grace_s))
    monkeypatch.setattr(at, "_parakeet_cuda_available", lambda: False)
    seen = {"n": 0}

    def fake_any_row() -> bool:
        seen["n"] += 1
        return True if any_row else seen["n"] <= 1  # boot sees rows, then drained

    monkeypatch.setattr(at, "_has_any_job_row", fake_any_row)
    monkeypatch.setattr(at, "_pool_plan", lambda max_workers=None: [("cpu", "int8")])
    monkeypatch.setattr(at, "_reap_stale_shard_dirs", lambda *a, **k: None)
    monkeypatch.setattr(at, "_maybe_close_idle_model", lambda: None)
    monkeypatch.setattr(at, "_parakeet_provider", lambda: "cpu")
    monkeypatch.setattr(at, "_last_reap_at", time.monotonic())
    monkeypatch.setattr(
        at.archive_db, "reap_orphaned_running_jobs", lambda **k: 0
    )
    monkeypatch.setattr(at.archive_db, "worker_heartbeat", lambda *a, **k: None)

    loads: list = []

    def fake_load(provider="cpu"):
        loads.append(provider)
        return object()  # a recognizer stand-in

    monkeypatch.setattr(at, "_load_parakeet", fake_load)
    monkeypatch.setattr(at, "_parakeet_global", None)
    monkeypatch.setattr(at, "_shared_models", {})

    processed: list = []

    def fake_process(job, *, multi=False):
        # line at which the real `_process_job` path touches the recognizer
        # (archive_transcribe.py:5024): a no-speech job never gets here.
        at._parakeet_model()
        processed.append(job["id"])
        return {"job_id": job["id"]}

    monkeypatch.setattr(at, "_process_job", fake_process)

    job_a = {"id": "job-a", "kind": "transcribe", "platform": "twitch", "video_id": "1"}
    job_b = {"id": "job-b", "kind": "transcribe", "platform": "twitch", "video_id": "2"}
    # Claim script: job-a, then a GAP of 3 empty claims (≈0.6 s at the 0.2 s
    # poll below), then job-b, then nothing. A drained queue never offers b.
    script = [job_a, None, None, None, job_b] if any_row else [job_a]

    def fake_claim(exclude_ids=None, *, allow_chat=True, network_only=False):
        return script.pop(0) if script else None

    monkeypatch.setattr(at, "_claim_next_job", fake_claim)
    monkeypatch.setattr(at, "_WORKER_STOP", __import__("threading").Event())

    t0 = time.monotonic()
    at._run_worker(once=True, poll_interval=0.2, max_workers=1)
    return {
        "processed": processed,
        "loads": len(loads),
        "wall_s": time.monotonic() - t0,
    }


def test_once_pass_serves_a_job_that_arrives_inside_the_grace(monkeypatch):
    out = _run_pass(monkeypatch, grace_s=2.0)
    assert out["processed"] == ["job-a", "job-b"], (
        "the pass ended at the first empty claim instead of waiting out the grace: "
        f"processed={out['processed']}"
    )
    assert out["loads"] == 1, (
        "the second job paid a second recognizer load "
        f"({out['loads']} loads for 2 jobs)"
    )


def test_without_grace_the_pass_still_ends_at_the_first_gap(monkeypatch):
    """The pre-fix behaviour, pinned: it is what the fix is measured against."""
    out = _run_pass(monkeypatch, grace_s=0.0)
    assert out["processed"] == ["job-a"], out["processed"]
    assert out["loads"] == 1


def test_drained_queue_does_not_pay_the_grace(monkeypatch):
    """No open row at all = nothing can ARRIVE: the grace must not hold the pass.

    The grace is for work that EXISTS but cannot be claimed yet (retry backoff,
    gate cooldown, an orphan 'running' row). A drained queue must exit at once,
    or every `--once` child would linger `DEFAULT_ONCE_GRACE_SEC` after its last
    job holding ~2.5 GB of RSS for nothing.
    """
    out = _run_pass(monkeypatch, grace_s=10.0, any_row=False)
    assert out["processed"] == ["job-a"], out["processed"]
    assert out["wall_s"] < 5.0, (
        f"a drained queue kept the pass alive {out['wall_s']:.1f}s of a 10s grace"
    )
