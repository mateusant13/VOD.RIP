"""A members-only row is DEAD-MARKED, not re-extracted on every warm pass.

Measured 2026-11-10 on this box's own settings (`/api/preview/warm/status` read
row by row from the app's own saved-channel payload): `Mandiocaa` was 1/8 warm
with seven cold rows, every one of them a 16 000-20 000 s VOD whose resolve ends
in `join this channel from your cookies` — members-only. `seeelbr` and `surtepi`
showed the same shape.

`warm_youtube_resolve_only` already classified that error as FATAL and skipped
the full-chain retry, but nothing RECORDED it: the leg planned the row again on
the next pass, extracted it again, and reported a cold row with no reason. The
two arms below pin the decision — a fatal per-video error marks the video dead
(with its TTL, so an interactive click still resolves it and warm re-validates
when the mark expires), while a soft-negative that is NOT a genuine bot-gate
signal keeps the old behaviour and marks nothing.
"""
from __future__ import annotations

import pytest

from services.preview import warm as W

VID = "dQw4w9WgXcQ"
URL = f"https://www.youtube.com/watch?v={VID}"


@pytest.fixture(autouse=True)
def _clean_marks(monkeypatch):
    """Never read or write the process's real dead set."""
    monkeypatch.setattr(W, "_WARM_DEAD_VIDS", {}, raising=False)
    monkeypatch.setattr(W, "_enqueue_full_warm", lambda *a, **k: None, raising=False)


def _raise(exc: Exception):
    def _boom(*_a, **_k):
        raise exc

    return _boom


def test_a_members_only_row_is_dead_marked_on_the_first_attempt(monkeypatch):
    from services.preview import session as S

    monkeypatch.setattr(
        S, "resolve_stream_info",
        _raise(Exception("Join this channel from your cookies to watch this video")),
    )

    assert W.warm_youtube_resolve_only(URL) is False
    assert W._warm_vid_dead(VID), "the row must be marked unwarmable, not retried forever"


def test_a_dead_marked_row_is_not_extracted_again(monkeypatch):
    from services.preview import session as S

    calls: list[str] = []
    monkeypatch.setattr(
        S, "resolve_stream_info",
        lambda url, **_k: calls.append(url) or {},
    )
    W._mark_vid_warm_dead(VID)

    assert W.warm_youtube_resolve_only(URL) is False
    assert calls == [], "a dead-marked row must not spend an extract on every pass"


def test_a_soft_negative_that_is_not_a_bot_gate_marks_nothing(monkeypatch):
    """The control: only FATAL per-video markers may dead-mark."""
    from services.preview import session as S

    monkeypatch.setattr(
        S, "resolve_stream_info",
        _raise(Exception("preview unavailable for this video")),
    )

    assert W.warm_youtube_resolve_only(URL) is False
    assert not W._warm_vid_dead(VID), "a retryable soft-negative must stay warmable"
