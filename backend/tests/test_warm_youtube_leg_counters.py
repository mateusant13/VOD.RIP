"""The YouTube warm leg's counters must RECONCILE with the rows it planned.

Five arms, each naming a different way the leg used to report a number nobody
could act on:

1. `already` is unreachable without a READY head — the leg reads the SAME
   predicate `/api/preview/warm/status` reads (`prog_head_status` +
   `warm_session_available`), so a row the status route calls cold can never be
   reported as warm by the leg. The nasty shape is a session snapshot with NO
   head, which is the state that made the ticket read "already 80" while six
   gaveta rows answered `ready=False`.

2. `captured` means the DISK read back a head written NOW — not that a job was
   submitted and not that a stale head happens to still be readable. Measured
   2026-11-12: six rows counted `captured` with `answer=gate` because the
   post-read saw the 35-44 h old head the refresh was supposed to replace.

3. `queued` means the warm chain TOOK the row.  Measured 2026-11-10
   (`tmp/vodrip-devall-api.log`, 00:30:12): `queued=6` in a pass whose log
   carries two warm attempts for those six — the other four were refused by the
   chain (dead mark, bot-gate pause, rate cooldown, executor verdict) after the
   leg had already counted them queued.  A refusal is its own outcome.

4. A walk CUT by the pass deadline reports the rows it examined, not the rows it
   planned. Without this the leg printed `planned=96 queued=0 already=0` (the
   detached worker, `backend/logs/background.log`, 00:02:31) for a plan it never
   looked at — 96 rows and no trace of where they went.

5. THE LEG CAPTURES, IT DOES NOT QUEUE. Measured 2026-11-12: eight consecutive
   passes reported `queued=29..35` and the store gained no file, while the same
   row captured 934 kB in 3.0 s from a fresh process. The capture runs inside
   the leg's own ceiling and is counted only when `prog_head_status` comes back
   with a head written seconds ago.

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
    "captured",
    "dead",
    "upstream_unavailable",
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
    head,
    session: bool = False,
    capture_returns="captured",
    kickoff_returns="queued",
    deadline=None,
    rows=None,
):
    """Drive one leg pass over fake disk answers.

    `head` is either a single status dict (the head never changes) or a couple
    `(before, after)` so the capture's effect on disk can be asserted.
    """
    from services.preview import warm_refresher

    if callable(head):
        before = after = head  # a stateful fake: `head(url, call_index)`
    else:
        before, after = head if isinstance(head, tuple) else (head, head)
    # `_stale_first` reads every row's head once (disk only), then the walk
    # re-reads the row it is about to act on; both must see the BEFORE state.
    pre_calls = len(rows or _rows()) + 1
    calls = {"n": 0}
    kicked: list[str] = []
    captured: list[str] = []

    def _status(url):
        calls["n"] += 1
        if callable(before):
            return dict(before(url, calls["n"]))
        # ordering + the leg's own pre-check see BEFORE; later reads are the
        # post-capture verification.
        return dict(before) if calls["n"] <= pre_calls else dict(after)

    def _capture(url, height=360, force=False):
        captured.append(url)
        return capture_returns

    def _kick(url, prefer_height=360):
        kicked.append(url)
        return kickoff_returns

    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr("services.preview.prog_head.prog_head_status", _status)
    monkeypatch.setattr(
        "services.preview.prog_head.warm_prog_head_blocking", _capture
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
    return counts, captured, kicked


def _outcome_sum(counts) -> int:
    return sum(int(counts.get(k) or 0) for k in OUTCOMES)


READY = {"ready": True, "age_sec": 120.0, "bytes": 2_100_000}
STALE = {"ready": True, "age_sec": 140_000.0, "bytes": 2_100_000}
GONE = {"ready": False, "age_sec": None, "bytes": 0}


def test_a_row_whose_head_is_not_ready_is_never_counted_already(monkeypatch):
    """No head on disk: the status route says cold, so `already` is impossible."""
    counts, captured, kicked = _drive(
        monkeypatch, head=(GONE, READY), session=True
    )

    assert counts.get("already") == 0, counts
    assert counts.get("captured") == 1, counts
    assert captured == ["https://www.youtube.com/watch?v=vid00000000"], counts
    assert _outcome_sum(counts) == counts["planned"], counts


def test_a_ready_head_with_a_live_snapshot_is_already(monkeypatch):
    """Positive control: both halves warm and the head is young => untouched."""
    counts, captured, kicked = _drive(monkeypatch, head=READY, session=True)

    assert counts.get("already") == 1, counts
    assert captured == [], "a row the status route calls warm must not be re-warmed"
    assert kicked == [], "a row the status route calls warm must not be queued"


def test_a_stale_head_is_refreshed_not_counted_already(monkeypatch):
    """A head older than the refresh clock is rebuilt (bytes on disk, meta old)."""
    counts, captured, kicked = _drive(
        monkeypatch, head=(STALE, READY), session=True
    )

    assert counts.get("already") == 0, counts
    assert counts.get("captured") == 1, counts
    assert captured == ["https://www.youtube.com/watch?v=vid00000000"], counts


def test_a_refused_capture_is_not_counted_captured(monkeypatch):
    """`captured` needs a head written NOW; the old head still reads ready."""
    counts, captured, kicked = _drive(
        monkeypatch, head=(STALE, STALE), session=True, capture_returns="gate"
    )

    assert captured == ["https://www.youtube.com/watch?v=vid00000000"], captured
    assert counts.get("captured") == 0, counts
    assert counts.get("failed") == 1, counts
    assert _outcome_sum(counts) == counts["planned"], counts


def test_a_live_head_with_a_dead_snapshot_is_queued(monkeypatch):
    """The session half is the chain's: only the resolve is outstanding."""
    counts, captured, kicked = _drive(monkeypatch, head=READY, session=False)

    assert counts.get("queued") == 1, counts
    assert kicked == ["https://www.youtube.com/watch?v=vid00000000"], counts
    assert captured == [], "a live head must not be re-captured for a resolve"
    assert _outcome_sum(counts) == counts["planned"], counts


def test_a_refused_queue_is_not_counted_queued(monkeypatch):
    """The chain answers WHY it did not take the row; that answer is a counter."""
    counts, captured, kicked = _drive(
        monkeypatch, head=READY, session=False, kickoff_returns="paused"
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
        counts, _captured, _kicked = _drive(
            monkeypatch, head=READY, session=False, kickoff_returns=answer
        )
        assert counts.get(counter) == 1, (answer, counts)
        assert _outcome_sum(counts) == counts["planned"], (answer, counts)
    # The leg must not invent a bucket for an answer it does not know: an
    # unknown answer is a failed queue, never a silent `queued`.
    counts, _captured, _kicked = _drive(
        monkeypatch, head=READY, session=False, kickoff_returns="surprise"
    )
    assert counts.get("failed") == 1 and counts.get("queued") == 0, counts


def test_the_capture_ceiling_rotates_the_tail_instead_of_starving_it(monkeypatch):
    """Under a one-capture ceiling the walk must spend it on the WORST head.

    The plan is rank-major and identical on every pass, so a fixed suffix is the
    only thing a ceiling can cost — unless the walk orders by head age. Here the
    first row of the plan is fresh, the second stale and the third has no head;
    a `capture=1` ceiling has to take the third, and the pass after it has to
    take the second (the third is now fresh), so every row is reached in turn.
    """
    from services.preview import warm_refresher

    rows = _rows(3)
    fresh_url, stale_url, gone_url = (r["url"] for r in rows)
    state = {
        fresh_url: {"ready": True, "age_sec": 60.0, "bytes": 2_000_000},
        stale_url: {"ready": True, "age_sec": 200_000.0, "bytes": 2_000_000},
        gone_url: {"ready": False, "age_sec": None, "bytes": 0},
    }
    seen: list[str] = []

    def _head(url, _n=0):
        return dict(state[url])

    def _capture(url, height=360, force=False):
        seen.append(url)
        state[url] = {"ready": True, "age_sec": 1.0, "bytes": 2_000_000}
        return "warmed"

    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr("services.preview.prog_head.prog_head_status", _head)
    monkeypatch.setattr(
        "services.preview.prog_head.warm_prog_head_blocking", _capture
    )
    monkeypatch.setattr(
        "services.preview.session.warm_session_available", lambda url, h=360: True
    )
    monkeypatch.setattr("services.preview.warm._warm_vid_dead", lambda key: False)
    monkeypatch.setattr(
        "services.preview.prog_head.no_progressive_tier", lambda vid, h=360: False
    )
    monkeypatch.setattr(
        "services.preview_service.kickoff_youtube_batch_warm",
        lambda url, prefer_height=360: "queued",
    )
    monkeypatch.setattr(warm_refresher, "YOUTUBE_LEG_WARM_MAX_ROWS", 1)

    first = warm_refresher.warm_youtube_rows(rows)
    assert seen == [gone_url], (seen, first)
    # the fresh row is warm and skipped; the stale one waits its turn
    assert first["captured"] == 1 and first["already"] == 1, first
    assert first["deferred"] == 1, first

    seen.clear()
    second = warm_refresher.warm_youtube_rows(rows)
    assert seen == [stale_url], (seen, second)
    assert second["captured"] == 1 and second["already"] == 2, second

    seen.clear()
    third = warm_refresher.warm_youtube_rows(rows)
    assert seen == [], "every row is now fresh; nothing left to capture"
    assert third["already"] == 3, third


def test_a_walk_cut_by_the_deadline_reports_the_rows_it_deferred(monkeypatch):
    """planned = examined + deferred, and every examined row has an outcome."""
    counts, captured, kicked = _drive(
        monkeypatch,
        head=GONE,
        deadline=time.monotonic() - 1.0,
        rows=_rows(3),
    )

    assert counts["planned"] == 3, counts
    assert counts.get("examined") == 0, counts
    assert counts.get("deferred") == 3, counts
    assert captured == [], "a deferred row must not be captured"
    assert kicked == [], "a deferred row must not be queued"
    assert _outcome_sum(counts) == counts["planned"], counts
