"""The API start must not fan out over saved channels.

MEASURED 2026-11-21 00:13:40-42 in tmp/vodrip-api-quiet.log: the live-status
boot burst (4 channel workers x 8 platform workers) and the archive watchdog's
first pass (one refresh per saved row, submitted back to back with no grace at
API start) landed in the same second. The log then shows 20+ ``urllib3 ...
Connection pool is full, discarding connection: www.youtube.com`` lines,
``services.yt_gate: YouTube bot-gate cooldown`` and three
``services.rate_budget: youtube limit event``s - 13+ sockets on
www.youtube.com from one boot.

Both passes now dedupe identical handles per pass (``content_key
.channel_identity``) and own two-wide lookup pools. These arms run the REAL
passes - dedupe, pools, single-flight, cache writes - and patch only the
network leaves (``kick_live_info`` / ``twitch_live_info`` /
``youtube_live_info``), so the bound is measured on the lookups the platform
would actually receive, not on a stub of the resolver.
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
import time
from types import SimpleNamespace

import pytest

from routers import live as live_router
from services import archive_watchdog as wd

@pytest.fixture(autouse=True)
def _fresh_stop_event(monkeypatch):
    """A pass returns early when ``_stop`` is set. ``test_archive_watchdog.py``
    calls ``stop()``, which is final for the module, so running the two files in
    one process made this file's passes do zero lookups. Order is not a contract.
    """
    monkeypatch.setattr(wd, "_stop", threading.Event())


DISTINCT = 17
DUPLICATES = 20          # + 17 distinct == the 37-row settings file measured
DELAY_SEC = 0.5          # a platform lookup that outlives the pass's own wait


class _Probe:
    """A platform leaf: records every lookup and how many overlapped."""

    def __init__(self, delay: float = DELAY_SEC):
        self.delay = delay
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.handles: list = []

    def __call__(self, handle):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.handles.append(str(handle).strip().lstrip("@").lower())
        try:
            time.sleep(self.delay)
            return None       # "not live" is a real answer; the refresh caches it
        finally:
            with self.lock:
                self.active -= 1


def _rows() -> list:
    """37 saved rows over 17 channels: the owner's re-adds repeat one handle."""
    rows = [
        {"id": f"ch_{i}", "youtubeSlug": f"@yt{i}", "twitchSlug": f"tw{i}"}
        for i in range(DISTINCT)
    ]
    rows += [
        {"id": f"ch_dup{i}", "youtubeSlug": "@yt3", "twitchSlug": "tw3"}
        for i in range(DUPLICATES)
    ]
    assert len(rows) == 37
    return rows


def _no_sink(*_args, **_kwargs):
    raise AssertionError("nothing is live in this arm: no capture may start")


def _wait_until(cond, timeout: float = 20.0, step: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(step)
    return cond()


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    # Never read/write the install's real live-status snapshot.
    monkeypatch.setattr(live_router, "_live_cache_path", lambda: tmp_path / "live.json")
    monkeypatch.setattr(live_router, "_live_cache_last_save", 0.0)
    _clear_live_state()
    yield
    _clear_live_state()


def _clear_live_state() -> None:
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
        live_router._LIVE_REFRESH_INFLIGHT.clear()
        live_router._LIVE_RECENTLY_ADDED.clear()
    live_router._LIVE_REFRESH_BACKOFF.clear()


def _patch_leaves(monkeypatch, youtube: _Probe) -> None:
    monkeypatch.setattr(live_router, "youtube_live_info", youtube)
    monkeypatch.setattr(live_router, "kick_live_info", lambda slug: None)
    monkeypatch.setattr(live_router, "twitch_live_info", lambda slug: None)


# ---------------------------------------------------------------------------
# The archive watchdog's boot pass
# ---------------------------------------------------------------------------

def test_watchdog_pass_bounds_and_dedupes_the_boot_lookups(monkeypatch, caplog):
    """37 rows => 17 lookups, never more than two platform lookups at once.

    The pass moves on after `_LIVE_REFRESH_WAIT_SEC` (1 s on the box) while the
    refresh keeps running - that abandon-and-submit-next shape is what stacked
    37 refreshes on the shared pools. Both halves are pinned here: the dedupe
    (17, not 37) and the bound (2, measured on the leaf while the refreshes
    overlap).
    """
    probe = _Probe()
    _patch_leaves(monkeypatch, probe)
    monkeypatch.setattr(live_router, "_LIVE_REFRESH_WAIT_SEC", 0.15)
    monkeypatch.delenv("VODRIP_CHAT_LOOKUPS_IN_FLIGHT", raising=False)
    monkeypatch.setattr(wd, "_pools", (None, None))

    with caplog.at_level(logging.INFO, logger="services.archive_watchdog"):
        stats = wd._run_pass(_rows(), wd._poll_live, _no_sink, 0.0)

    assert stats["channels"] == 37 and stats["lookups"] == 17 and stats["deduped"] == 20, stats
    assert _wait_until(lambda: probe.active == 0 and len(probe.handles) == DISTINCT), (
        f"the pass dropped work: {len(probe.handles)} of {DISTINCT} lookups ran"
    )
    assert probe.peak <= 2, f"{probe.peak} concurrent platform lookups, bound is 2"
    assert sorted(probe.handles) == sorted(f"yt{i}" for i in range(DISTINCT)), (
        "every distinct channel must be looked up exactly once"
    )
    assert any(
        "channels=37 lookups=17 deduped=20" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_the_bound_is_what_limits_the_pass(monkeypatch):
    """Negative arm: with the bound raised the SAME pass overlaps >=3 reconciles.

    The old control measured duplicate platform refreshes kicked off by the
    serial loop. Those refreshes are gone by design — the batch's answer is
    reused for the whole pass — so the knob now bounds the reconcile pool.
    """
    probe = _Probe()
    _patch_leaves(monkeypatch, probe)
    monkeypatch.setattr(live_router, "_LIVE_REFRESH_WAIT_SEC", 0.15)
    monkeypatch.setenv("VODRIP_CHAT_LOOKUPS_IN_FLIGHT", "8")
    monkeypatch.setattr(wd, "_pools", (None, None))

    active = {"now": 0, "peak": 0}
    guard = threading.Lock()
    original = wd._reconcile

    def counted(ch, *args, **kwargs):
        with guard:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        try:
            time.sleep(0.05)   # long enough for the other pool workers to overlap
            return original(ch, *args, **kwargs)
        finally:
            with guard:
                active["now"] -= 1

    monkeypatch.setattr(wd, "_reconcile", counted)
    wd._run_pass(_rows(), wd._poll_live, _no_sink, 0.0)
    assert _wait_until(lambda: probe.active == 0 and len(probe.handles) == DISTINCT)
    assert active["peak"] >= 3, (
        f"control arm never overlapped 3 reconciles (peak={active['peak']}) - "
        "the bound assertion above would be vacuous"
    )


# ---------------------------------------------------------------------------
# The boot live-warm burst
# ---------------------------------------------------------------------------

def test_boot_live_warm_bounds_and_dedupes(monkeypatch, caplog):
    """The 4x8 burst becomes 2x2, and every duplicate row still gets a tile."""
    probe = _Probe()
    _patch_leaves(monkeypatch, probe)
    rows = _rows()
    monkeypatch.setattr(
        live_router, "settings_mgr",
        SimpleNamespace(get=lambda: SimpleNamespace(saved_channels=rows)),
    )
    assert isinstance(live_router._LIVE_WARM_POOL, ThreadPoolExecutor), (
        "this arm needs the burst path, not the stubbed-pool fallback"
    )

    with caplog.at_level(logging.INFO, logger="routers.live"):
        live_router.warm_all_saved_channel_live_status()

    assert _wait_until(lambda: probe.active == 0 and len(probe.handles) == DISTINCT), (
        f"the burst dropped work: {len(probe.handles)} of {DISTINCT} lookups ran"
    )
    assert probe.peak <= 2, f"{probe.peak} concurrent YouTube lookups, bound is 2"
    assert sorted(probe.handles) == sorted(f"yt{i}" for i in range(DISTINCT)), (
        "every distinct channel must be looked up exactly once"
    )
    # Deduping the lookup must not leave a duplicate row's tile cold: the strip
    # is read per saved id, and all 37 are served by these 17 payloads.
    ids = [row["id"] for row in rows]
    assert _wait_until(
        lambda: all(cid in live_router._LIVE_STATUS_CACHE for cid in ids)
    ), "a saved row was left without a live-status entry"
    assert any(
        "channels=37 lookups=17 deduped=20" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
