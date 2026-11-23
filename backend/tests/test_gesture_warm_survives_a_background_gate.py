"""A background-armed freeze must not refuse the person's own gesture.

MEASURED 2026-11-22 15:04 on this box: the archive chat capture and the
downloader keep calling `yt_gate.note_youtube_gate(origin="auto")` on their own
failures, which re-arms the process-wide freeze every few seconds. The batch
warm route honoured it unconditionally:

    POST /api/preview/warm/batch {"wave": true}   -> warmed 0
    Batch warm skipped 1 YouTube URL(s): bot-gate armed for 1797s more

so the channel the owner had just opened was never warmed, and every row he
then clicked paid a full cold resolve. `yt_gate.user_attempt_allowed()` already
answers this question - the click's own resolve uses it through
`preview/session.py gate_user_bypass` - and the gesture lane must use it too.
A refusal that came from a PERSON still freezes the lane: that one arms
`origin="user"` and `user_attempt_allowed()` returns False for it.
"""
import pytest

from services import yt_gate


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(yt_gate, "_until", 0.0, raising=False)
    monkeypatch.setattr(yt_gate, "_armed_origin", "", raising=False)
    monkeypatch.setattr(yt_gate, "_record_history", lambda *a, **k: None, raising=False)


def test_a_background_arm_leaves_the_gesture_lane_open():
    yt_gate.note_youtube_gate("LOGIN_REQUIRED bot gate", surface="chat", origin="auto")
    assert yt_gate.youtube_gate_active()
    assert yt_gate.user_attempt_allowed(), (
        "a background pass guessing about the IP must not freeze the person's "
        "own hover/open warm"
    )


def test_a_user_arm_still_closes_the_gesture_lane():
    yt_gate.note_youtube_gate("LOGIN_REQUIRED bot gate", surface="metadata", origin="user")
    assert yt_gate.youtube_gate_active()
    assert not yt_gate.user_attempt_allowed(), (
        "the click that proved the wall real must close the lane for everything"
    )
