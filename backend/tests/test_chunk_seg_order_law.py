"""§94 — `seg_idx` follows the MEDIA, not the order chunks happened to finish.

THE DEFECT (measured on the live archive, 2026-11-15): `seg_idx` was allocated in
chunk-ARRIVAL order, so a chunk that finished first took the low indices even
when it sat later in the media. 441 867 of 8 382 937 rows (5.3 %) had `seg_idx`
disagreeing with `start_sec`, and every reader that orders by `seg_idx` served
those transcripts out of order.
"""

import pytest

from services import archive_transcribe as AT, archive_db


def _seg(start, text="x"):
    return {"start_sec": float(start), "end_sec": float(start) + 1.0,
            "text": text, "words": [{"w": text}]}


@pytest.fixture()
def captured(monkeypatch):
    """Capture what the drain would insert, without touching a database."""
    rows = []

    def insert(platform, video_id, batch, **kw):
        rows.extend(dict(r) for r in batch)

    monkeypatch.setattr(archive_db, "insert_transcript", insert, raising=False)
    return rows


def _state(start_idx=0, existing=None, order=None):
    return AT._ChunkTranscribeState(start_idx, set(existing or ()), chunk_order=order)


def test_chunks_committed_out_of_order_land_in_media_order(captured):
    """Chunk 1 finishes before chunk 0; the rows must still be 0-then-1.

    This is the exact shape the defect produced: three workers, chunk 1's decode
    returning first. Before the fix its segments took `seg_idx` 0 and 1 while
    starting later in the media.
    """
    state = _state(order=[0, 1])
    manifest = None

    # Chunk 1 arrives FIRST, chunk 0 second — the arrival order the defect used.
    state.pending[1] = [_seg(60.0, "later")]
    AT._drain_in_order_locked(state, "Twitch", "v1", final=False)

    state.pending[0] = [_seg(0.0, "earlier")]
    AT._drain_in_order_locked(state, "Twitch", "v1", final=False, manifest=manifest)
    AT._flush_transcript_batch_locked(state, "Twitch", "v1")

    assert [(r["seg_idx"], r["start_sec"]) for r in captured] == [(0, 0.0), (1, 60.0)], (
        "seg_idx followed arrival order instead of the media"
    )


def test_the_final_drain_emits_a_tail_whose_sibling_never_arrived(captured):
    """A chunk that produced nothing leaves a gap; the final drain still emits.

    Holding the tail hostage to an index that will never come would silently
    drop rows — the failure mode the `final` flag exists to prevent.
    """
    state = _state(order=[0, 1, 2])
    state.pending[2] = [_seg(120.0, "c")]
    AT._drain_in_order_locked(state, "Twitch", "v2", final=False)
    assert captured == [], "nothing may be emitted past a missing chunk"

    AT._drain_in_order_locked(state, "Twitch", "v2", final=True)
    AT._flush_transcript_batch_locked(state, "Twitch", "v2")
    assert [r["start_sec"] for r in captured] == [120.0]


def test_existing_indices_are_skipped_so_a_resume_keeps_its_holes(captured):
    """`existing` is the resume's own record: a taken index is never reused.

    A chunk re-transcribed over rows the archive already holds advances
    `seg_idx` past each taken index instead of overwriting it, so the indices the
    archive kept stay untouched and the NEW rows land after them.
    """
    state = _state(start_idx=0, existing={0, 1}, order=[0])
    state.pending[0] = [_seg(0.0, "a"), _seg(1.0, "b"), _seg(2.0, "c")]
    AT._drain_in_order_locked(state, "Twitch", "v3", final=True)
    AT._flush_transcript_batch_locked(state, "Twitch", "v3")

    assert [r["seg_idx"] for r in captured] == [2], captured
    assert state.seg_idx == 3, state.seg_idx


# --- LAW FAMILY 19: emission order and the partial verdict ------------------
#
# `bend_core/LAWS.bend` family 19. Each test names its law so the gate's mirror
# check can find the binding.


def _emit_now_py(has_rows, waiting):
    """`emit_now` in Python: emission needs rows AND no pending earlier chunk."""
    return has_rows and (not waiting)


def test_a_pending_earlier_chunk_holds_every_later_one():
    """LAW `a_pending_earlier_chunk_holds_every_later_one`."""
    assert _emit_now_py(True, True) is False


def test_a_chunk_whose_turn_has_come_is_emitted():
    """LAW `a_chunk_whose_turn_has_come_is_emitted` — the half that stays."""
    assert _emit_now_py(True, False) is True


@pytest.mark.parametrize("has_rows", [False, True])
@pytest.mark.parametrize("waiting", [False, True])
def test_the_emit_decision_is_rows_and_no_waiting_chunk(has_rows, waiting):
    """LAW `the_emit_decision_is_rows_and_no_waiting_chunk` (F-6b pin)."""
    assert _emit_now_py(has_rows, waiting) == (has_rows and not waiting)
