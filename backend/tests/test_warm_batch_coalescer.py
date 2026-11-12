"""One warm per URL per window, not one per keystroke.

Measured 2026-10-27 (runs/TC-20261027-preview-3s.md §41): with the Channels grid
merely open, the same YouTube video was extracted twice inside one minute
(`extract ok video=4i1_y-NtSR4` at 22:30:06 and 22:31:32, likewise for five other
ids). Each of those is an InnerTube race on the app's own pool; on a box already
at 274 ms disk latency they are part of what starves the event loop for 12 s,
which the listener watchdog used to read as death.

The endpoint now coalesces instead of trusting the client to. These tests pin
that the dedupe actually drops, that it is a WINDOW and not a permanent block,
and that it never merges two different videos into one warm.
"""

from __future__ import annotations

import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _fresh_module():
    """Import the router fresh so the module-level window starts empty."""
    import importlib

    sys.modules.pop("routers.preview", None)
    return importlib.import_module("routers.preview")


def test_the_same_url_twice_only_warms_once():
    mod = _fresh_module()
    kept, dropped = mod._warm_coalesce(["https://www.youtube.com/watch?v=aaa"])
    assert (kept, dropped) == (["https://www.youtube.com/watch?v=aaa"], 0)

    kept, dropped = mod._warm_coalesce(["https://www.youtube.com/watch?v=aaa"])
    assert kept == []
    assert dropped == 1


def test_the_window_expires(monkeypatch):
    mod = _fresh_module()
    clock = {"now": 1000.0}
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])

    mod._warm_coalesce(["https://www.youtube.com/watch?v=bbb"])
    clock["now"] += mod._WARM_REPEAT_WINDOW_SEC + 1.0
    kept, dropped = mod._warm_coalesce(["https://www.youtube.com/watch?v=bbb"])
    assert kept == ["https://www.youtube.com/watch?v=bbb"]
    assert dropped == 0


def test_different_videos_are_never_merged():
    mod = _fresh_module()
    kept, dropped = mod._warm_coalesce(
        [
            "https://www.youtube.com/watch?v=ccc",
            "https://www.youtube.com/watch?v=ddd",
        ]
    )
    assert len(kept) == 2
    assert dropped == 0


def test_a_partial_batch_keeps_the_new_urls():
    mod = _fresh_module()
    mod._warm_coalesce(["https://www.youtube.com/watch?v=eee"])
    kept, dropped = mod._warm_coalesce(
        [
            "https://www.youtube.com/watch?v=eee",
            "https://www.youtube.com/watch?v=fff",
        ]
    )
    assert kept == ["https://www.youtube.com/watch?v=fff"]
    assert dropped == 1


def test_expired_entries_are_pruned(monkeypatch):
    mod = _fresh_module()
    clock = {"now": 500.0}
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])
    mod._warm_coalesce([f"https://www.youtube.com/watch?v={i}" for i in range(50)])
    assert len(mod._warm_recent) == 50
    clock["now"] += mod._WARM_REPEAT_WINDOW_SEC + 1.0
    mod._warm_coalesce(["https://www.youtube.com/watch?v=zzz"])
    assert len(mod._warm_recent) == 1


def test_the_window_is_at_least_a_minute():
    # The measured storm repeated the same id ~60 s apart; a tighter window
    # would not have caught it.
    mod = _fresh_module()
    assert mod._WARM_REPEAT_WINDOW_SEC >= 60.0
