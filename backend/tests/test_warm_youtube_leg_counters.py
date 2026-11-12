"""The YouTube warm leg's counters must RECONCILE with the rows it planned.

Three arms, each naming a different way the leg used to report a number nobody
could act on:

1. `already` is unreachable without a READY head — the leg reads the SAME
   predicate `/api/preview/warm/status` reads (`prog_head_status` +
   `warm_session_available`), so a row the status route calls cold can never be
   reported as warm by the leg. The nasty shape is a session snapshot with NO
   head, which is the state that made the ticket read "already 80" while six
   gaveta rows answered `ready=False`.

2. `queued` means the warm chain TOOK the row.  Measured 2026-11-10
   (`tmp/vodrip-devall-api.log`, 00:30:12): `queued=6` in a pass whose log
   carries two warm attempts for those six — the other four were refused by the
   chain (dead mark, bot-gate pause, rate cooldown, executor verdict) after the
   leg had already counted them queued.  A refusal is its own outcome.

3. A walk CUT by the pass deadline reports the rows it examined, not the rows it
   planned. Without this the leg printed `planned=96 queued=0 already=0` (the
   detached worker, `backend/logs/background.log`, 00:02:31) for a plan it never
   looked at — 96 rows and no trace of where they went.

`OUTCOMES` is hardcoded (not imported) on purpose: the assertion has to be able
to fail against the old module, which has no such vocabulary at all.
"""

from __future__ import annotations

import pathlib
import sys
import time

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

OUTCOMES = (
    "already",
    "dead",
    "no_progressive",
    "gate_frozen",
    "queued",
    "failed",
    "skipped_paused",
    "skipped_rate_limited",
    "skipped_inflight",
    "skipped_fast_only",
    "deferred",
)


def _rows(n: int = 1):
    return [
        {
            "platform": "YouTube",
            "vid": f"vid{i:08d}",
            "url": f"https://www.youtube.com/watch?v=vid{i:08d}",
            "channel": "chan",
            "title": f"row {i}",
        }
        for i in range(n)
    ]


def _drive(
    monkeypatch,
    *,
    ready: bool,
    session: bool,
    kickoff_returns="queued",
    deadline=None,
    rows=None,
):
    from services.preview import warm_refresher

    kicked: list[str] = []

    def _kick(url, prefer_height=360):
        kicked.append(url)
        return kickoff_returns

    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr(
        "services.preview.prog_head.prog_head_status", lambda url: {"ready": ready}
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available", lambda url, h=360: session
    )
    monkeypatch.setattr("services.preview.warm._warm_vid_dead", lambda key: False)
    monkeypatch.setattr(
        "services.preview.prog_head.no_progressive_tier", lambda vid, h=360: False
    )
    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm", _kick
    )
    counts = warm_refresher.warm_youtube_rows(rows or _rows(), deadline=deadline)
    return counts, kicked


def _outcome_sum(counts) -> int:
    return sum(int(counts.get(k) or 0) for k in OUTCOMES)


def test_a_row_whose_head_is_not_ready_is_never_counted_already(monkeypatch):
    """Session snapshot present, head gone: the status route says cold, so the
    leg must say queued — `already` requires `ready` by construction."""
    counts, kicked = _drive(monkeypatch, ready=False, session=True)

    assert counts.get("already") == 0, counts
    assert counts.get("queued") == 1, counts
    assert kicked == ["https://www.youtube.com/watch?v=vid00000000"], counts
    assert _outcome_sum(counts) == counts["planned"], counts


def test_a_ready_head_with_a_live_snapshot_is_already(monkeypatch):
    """Positive control for the arm above: both halves warm => not re-queued."""
    counts, kicked = _drive(monkeypatch, ready=True, session=True)

    assert counts.get("already") == 1, counts
    assert kicked == [], "a row the status route calls warm must not be queued"


def test_a_refused_queue_is_not_counted_queued(monkeypatch):
    """The chain answers WHY it did not take the row; that answer is a counter."""
    counts, kicked = _drive(
        monkeypatch, ready=False, session=False, kickoff_returns="paused"
    )

    assert kicked == ["https://www.youtube.com/watch?v=vid00000000"], kicked
    assert counts.get("queued") == 0, counts
    assert counts.get("skipped_paused") == 1, counts
    assert _outcome_sum(counts) == counts["planned"], counts


def test_every_refusal_answer_lands_in_its_own_counter(monkeypatch):
    from services.preview.warm import YOUTUBE_QUEUE_OUTCOME_COUNTER

    vocabulary = {
        "queued": "queued",
        "dead": "dead",
        "paused": "skipped_paused",
        "rate_limited": "skipped_rate_limited",
        "inflight": "skipped_inflight",
        "fast_only": "skipped_fast_only",
        "no_key": "failed",
    }
    assert set(vocabulary) == set(YOUTUBE_QUEUE_OUTCOME_COUNTER), (
        "the warm chain's answer vocabulary changed — the leg would count the "
        "new answer as a failure"
    )
    for answer, counter in vocabulary.items():
        counts, _ = _drive(
            monkeypatch, ready=False, session=False, kickoff_returns=answer
        )
        assert counts.get(counter) == 1, (answer, counts)
        assert _outcome_sum(counts) == counts["planned"], (answer, counts)
    # The leg must not invent a bucket for an answer it does not know: an
    # unknown answer is a failed queue, never a silent `queued`.
    counts, _ = _drive(
        monkeypatch, ready=False, session=False, kickoff_returns="surprise"
    )
    assert counts.get("failed") == 1 and counts.get("queued") == 0, counts


def test_a_walk_cut_by_the_deadline_reports_the_rows_it_deferred(monkeypatch):
    """planned = examined + deferred, and every examined row has an outcome."""
    counts, kicked = _drive(
        monkeypatch,
        ready=False,
        session=False,
        deadline=time.monotonic() - 1.0,
        rows=_rows(3),
    )

    assert counts["planned"] == 3, counts
    assert counts.get("examined") == 0, counts
    assert counts.get("deferred") == 3, counts
    assert kicked == [], "a deferred row must not be queued"
    assert _outcome_sum(counts) == counts["planned"], counts
