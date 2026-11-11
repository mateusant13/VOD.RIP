"""The YouTube leg runs BEFORE the Twitch/Kick walk inside a pass.

WHY THIS ARM EXISTS (measured 2026-11-11, receipt §80.2): the leg was the LAST
phase of `run_pass`, inside the same `budget_s` as a 314-row Twitch/Kick walk at
2-6 s a capture. The walk consumed the pass, so the leg got the remainder and
often nothing at all - 20 minutes after a boot, gaveta's NEWEST YouTube row
answered `ready:false head_mode:unknown` while the pass reported
`youtube: null` at `cursor=288/314`. The newest-8 contract measures every
platform, so the leg now runs first under `YOUTUBE_LEG_BUDGET_SEC`.

The arm is BEHAVIOURAL: it records the order of the two side effects instead of
reading the source, because the defect was an ORDER, and only a run can witness
an order.
"""
from __future__ import annotations

import pytest


def test_the_youtube_leg_is_planned_before_the_first_vod_capture(monkeypatch):
    from services.preview import warm_refresher as wr

    order: list[str] = []

    def fake_leg(rows, **kwargs):
        order.append("leg")
        assert kwargs.get("deadline") is not None, "the leg must carry a deadline"
        return {"planned": len(rows), "examined": 0}

    def fake_capture(row):
        order.append("walk")
        return {"ok": False, "ms": 1, "error": "stub - no network in this arm"}

    monkeypatch.setattr(wr, "warm_youtube_rows", fake_leg)
    monkeypatch.setattr(wr, "_capture", fake_capture)
    monkeypatch.setattr(wr, "head_is_fresh", lambda *a, **k: (False, None))
    monkeypatch.setattr(wr, "load_state", lambda: {})
    monkeypatch.setattr(wr, "_save_state", lambda *a, **k: None)
    monkeypatch.setattr(wr, "_ledger", lambda *a, **k: None)
    import services.user_activity as ua

    # `run_pass` imports it inside the function, so the patch belongs on the
    # MODULE it imports from, not on warm_refresher.
    monkeypatch.setattr(ua, "wait_until_idle", lambda **k: True)
    monkeypatch.setattr(wr, "_nap", lambda seconds, stop=None: True)

    import services.rate_budget as rb

    monkeypatch.setattr(rb, "in_backoff", lambda platform: False)
    monkeypatch.setattr(rb, "backoff_seconds", lambda platform, kind: 0.0)

    channels = [
        {
            "id": "ch_test",
            "displayName": "ch_test",
            "vodVideos": [
                {"platform": "Twitch", "url": "https://www.twitch.tv/videos/1234567890"},
                {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=abcdefghijk"},
            ],
        }
    ]

    stats = wr.run_pass(
        saved_channels=channels,
        refresh_lists=False,
        resolve_phase=False,
        budget_s=30.0,
    )

    assert order, "the pass ran neither the leg nor the walk"
    assert order[0] == "leg", f"the leg ran after the walk: {order}"
    assert "walk" in order, f"the walk never ran, so the order proves nothing: {order}"
    assert stats.get("youtube") == {"planned": 1, "examined": 0}, stats.get("youtube")


def test_the_leg_gets_its_own_ceiling_and_the_walk_keeps_the_rest(monkeypatch):
    """The leg's deadline is the SMALLER of the pass deadline and its own slice."""
    from services.preview import warm_refresher as wr

    seen: dict = {}

    def fake_leg(rows, **kwargs):
        seen["deadline"] = kwargs.get("deadline")
        return {"planned": 0, "examined": 0}

    monkeypatch.setattr(wr, "warm_youtube_rows", fake_leg)
    monkeypatch.setattr(wr, "head_is_fresh", lambda *a, **k: (True, 0.0))
    monkeypatch.setattr(wr, "load_state", lambda: {})
    monkeypatch.setattr(wr, "_save_state", lambda *a, **k: None)
    import services.user_activity as ua

    monkeypatch.setattr(ua, "wait_until_idle", lambda **k: True)

    import time as _time

    started = _time.monotonic()
    wr.run_pass(
        saved_channels=[{"id": "c", "displayName": "c", "vodVideos": []}],
        refresh_lists=False,
        resolve_phase=False,
        budget_s=3600.0,
    )
    elapsed_deadline = seen["deadline"] - started

    assert elapsed_deadline <= wr.YOUTUBE_LEG_BUDGET_SEC + 1.0, (
        f"the leg was handed {elapsed_deadline:.0f} s of a 3600 s pass; the "
        f"declared ceiling is {wr.YOUTUBE_LEG_BUDGET_SEC:.0f} s"
    )
