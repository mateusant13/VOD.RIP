"""Hover warm for a Twitch VOD resolve — the one preview path that had none.

Measured context (runs/TC-20261027-preview-3s.md §48.2): a Twitch VOD preview
spent **409–1 069 ms** in `POST /api/preview/session` before it could ask for a
single playlist byte, and that POST is where the GQL resolve happens. YouTube
rows warm InnerTube on hover (grid row and row Preview button) and live tiles
warm their own session, so a Twitch/Kick VOD row was the only preview with a cold
resolve on click.

These tests pin the two things a warm must never do — create a session, or turn a
swept mouse into a resolve storm — as well as the one thing it must do.
"""
from __future__ import annotations

import pytest

from routers import preview as P


class _Req:
    def __init__(self, url: str, platform: str = ""):
        self.url = url
        self.platform = platform


def _run(coro):
    import asyncio

    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _fresh_window(monkeypatch):
    monkeypatch.setattr(P, "_warm_recent", {})
    called: list[tuple] = []

    class _InlineThread:
        def __init__(self, target=None, name=None, daemon=None):
            self._target = target
            called.append(("thread", name))

        def start(self):
            if self._target is not None:
                self._target()  # run inline so the test can see the resolve

        def join(self, timeout=None):
            return None

    def _fake_thread(target=None, name=None, daemon=None):
        return _InlineThread(target=target, name=name, daemon=daemon)

    monkeypatch.setattr(P.threading, "Thread", _fake_thread)
    return called


def _stub_resolver(monkeypatch):
    import services.twitch_gql_service as G

    calls: list[tuple] = []

    def _sync(url, *, origin="auto", force_refresh=False):
        calls.append((url, origin))
        return ("https://master", {}, [])

    monkeypatch.setattr(G, "get_vod_playback_sync", _sync)
    return calls


def test_a_twitch_vod_hover_resolves_once(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    out = _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/123456")))
    assert out.get("warmed") is True and out.get("queued") is True
    assert calls == [("https://www.twitch.tv/videos/123456", "auto")]


def test_a_second_hover_inside_the_window_does_not_resolve_again(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/999")))
    out = _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/999")))
    assert out.get("coalesced") is True
    assert len(calls) == 1, calls


def test_a_different_vod_still_resolves(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/1")))
    _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/2")))
    assert len(calls) == 2


def test_kick_is_refused_because_its_preview_is_a_capture(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    out = _run(P.preview_warm_vod(_Req("https://kick.com/video/abc", platform="kick")))
    assert out.get("warmed") is False
    assert "capture" in str(out.get("reason"))
    assert calls == []


def test_a_kick_WAVE_is_admitted_through_one_slot(monkeypatch):
    """The owner's order has no Kick exception: a channel OPEN may spend a Kick
    capture, a hover may not. `wave=True` is that distinction, and it must reach
    the single-slot scheduler instead of the refusal."""
    calls = _stub_resolver(monkeypatch)
    queued: list[tuple[str, int]] = []

    def _fake_wave(url: str, height: int, **_kwargs) -> bool:
        queued.append((url, height))
        return True

    monkeypatch.setattr(P, "_kick_wave_warm", _fake_wave)

    class _WaveReq(_Req):
        wave = True

    url = "https://kick.com/titiltei/videos/e49628fa-c77b-4070-b7f8-17845878c7e7"
    out = _run(P.preview_warm_vod(_WaveReq(url, platform="kick")))
    assert out == {"warmed": True, "queued": True, "platform": "kick", "wave": True}, out
    assert queued == [(url, 720)], queued
    assert calls == [], "a Kick wave must not go through the Twitch GQL resolver"


def test_a_full_kick_wave_queue_says_so_instead_of_pretending(monkeypatch):
    monkeypatch.setattr(P, "_kick_wave_warm", lambda url, height, **_kwargs: False)

    class _WaveReq(_Req):
        wave = True

    out = _run(P.preview_warm_vod(_WaveReq("https://kick.com/x/videos/abc", platform="kick")))
    assert out["warmed"] is False
    assert out["reason"] == "kick_wave_queue_full"
    assert out["max_pending"] == P._KICK_WAVE_MAX_PENDING


def test_the_slot_runs_one_capture_at_a_time(monkeypatch):
    """The lock is the whole point of the distinction: two queued captures must
    never be inside `_kick_capture` together."""
    import threading
    import time as _t

    depth = {"now": 0, "peak": 0}
    guard = threading.Lock()

    def _fake_capture(url: str, height: int) -> None:
        with guard:
            depth["now"] += 1
            depth["peak"] = max(depth["peak"], depth["now"])
        _t.sleep(0.05)
        with guard:
            depth["now"] -= 1

    monkeypatch.setattr(P, "_kick_capture", _fake_capture)
    monkeypatch.setattr(P, "_kick_wave_pending", 0)
    # _kick_wave_warm spawns its own threads; queue four and wait for the drain.
    admitted = [P._kick_wave_warm(f"https://kick.com/c/videos/{i}", 720) for i in range(4)]
    assert all(admitted), admitted
    deadline = _t.monotonic() + 10
    while _t.monotonic() < deadline:
        with P._kick_wave_pending_lock:
            if P._kick_wave_pending == 0 and depth["peak"] > 0:
                break
        _t.sleep(0.02)
    assert depth["peak"] == 1, depth


def test_youtube_is_not_this_endpoint(monkeypatch):
    calls = _stub_resolver(monkeypatch)
    out = _run(P.preview_warm_vod(_Req("https://www.youtube.com/watch?v=abcdefghijk", platform="youtube")))
    assert out.get("warmed") is False
    assert calls == []


def test_a_failing_resolve_never_raises(monkeypatch):
    import services.twitch_gql_service as G

    def _boom(*a, **k):
        raise RuntimeError("GQL 500")

    monkeypatch.setattr(G, "get_vod_playback_sync", _boom)
    out = _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/777")))
    # The endpoint answered before the resolve ran, and the failure stayed inside.
    assert out.get("queued") is True


def test_the_warm_creates_no_session(monkeypatch):
    """A hover is not a click: nothing may open a preview session."""
    _stub_resolver(monkeypatch)
    opened: list = []
    monkeypatch.setattr(P, "get_session", lambda sid: opened.append(sid), raising=False)
    src_open = getattr(P, "create_session", None)
    if src_open is not None:
        monkeypatch.setattr(P, "create_session", lambda *a, **k: opened.append(a), raising=False)
    _run(P.preview_warm_vod(_Req("https://www.twitch.tv/videos/555")))
    assert opened == []


# --- the tier budget under a FULL tier ---------------------------------------
# Measured 2026-11-08 on this box: a tier whose every head was younger than the
# 180 s grace window (one fleet pass in flight) made `_budget_allows` answer
# False with 277.1 MB of perfectly evictable heads on disk, so the fresh head was
# refused with `reason="budget"` instead of displacing an older one. The gate is
# now two passes: grace window first, then a 30 s hard floor (a cached head is
# read once off local disk in well under 2 s). These pin both halves.
import os  # noqa: E402
import time  # noqa: E402

from services.preview import prog_head as PH  # noqa: E402


def _fake_head(directory, key: str, size: int, mtime: float):
    bin_path = directory / f"{key}.bin"
    bin_path.write_bytes(b"\0" * size)
    (directory / f"{key}.json").write_text("{}", encoding="utf-8")
    os.utime(bin_path, (mtime, mtime))
    return bin_path


def test_full_tier_evicts_the_lru_head_instead_of_refusing(tmp_path):
    d = tmp_path / "prog_head"
    d.mkdir()
    now = time.time()
    oldest = _fake_head(d, "vidA_360", 4_000_000, now - 4000)
    kept = _fake_head(d, "vidB_360", 4_000_000, now - 10)
    cap = PH._dir_usage(d)  # at the cap exactly: a new head needs an eviction
    assert PH._budget_allows(d, cap, "prog head", 2_000_000) is True
    assert not oldest.exists(), "the oldest head is the one that dies"
    assert kept.exists(), "a head inside the grace window is not a candidate"
    assert PH._dir_usage(d) <= cap


def test_a_whole_young_tier_still_makes_room(tmp_path):
    """The regression: every head younger than the grace window used to lock the
    tier — nothing was a candidate, so the newest heads could never land."""
    d = tmp_path / "prog_head"
    d.mkdir()
    now = time.time()
    _fake_head(d, "vidA_360", 4_000_000, now - 60)
    _fake_head(d, "vidB_360", 4_000_000, now - 60)
    cap = PH._dir_usage(d)
    assert PH._budget_allows(d, cap, "prog head", 2_000_000) is True
    assert PH._dir_usage(d) <= cap


def test_heads_inside_the_read_floor_are_never_evicted(tmp_path):
    d = tmp_path / "prog_head"
    d.mkdir()
    now = time.time()
    a = _fake_head(d, "vidA_360", 4_000_000, now - 5)
    b = _fake_head(d, "vidB_360", 4_000_000, now - 5)
    cap = PH._dir_usage(d)
    assert PH._budget_allows(d, cap, "prog head", 2_000_000) is False
    assert a.exists() and b.exists(), "a head this new may still be a read in flight"


def test_a_head_bigger_than_the_whole_tier_is_refused(tmp_path):
    d = tmp_path / "prog_head"
    d.mkdir()
    _fake_head(d, "vidA_360", 1_000_000, time.time() - 4000)
    cap = PH._dir_usage(d)
    assert PH._budget_allows(d, cap, "prog head", cap + 1) is False


def test_the_trim_uses_the_same_rule_as_the_gate(tmp_path):
    """`_enforce_dir_budget` must not be a second, laxer eviction policy: a tier
    over its limit with only young heads is trimmed like the gate would trim it."""
    d = tmp_path / "prog_head"
    d.mkdir()
    now = time.time()
    for i in range(4):
        _fake_head(d, f"vid{i}_360", 1_000_000, now - 60)
    limit = int(PH._dir_usage(d) * 0.5)
    PH._enforce_dir_budget(d, limit, "prog head")
    assert PH._dir_usage(d) <= limit
