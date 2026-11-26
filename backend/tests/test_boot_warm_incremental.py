"""Boot warm work is content-keyed and batched, not redone on every restart.

Measured 2026-11-26 on a fresh instance of this repo (63 saved channels, real
settings, scratch data dir): `live warm: channels=63 lookups=63 ms=6141-7952
burst=2x2` and a 10 s sequential `STARTUP_SYNC_WARM` tail, all behind the owner's
first paint. The live-status cache is already hydrated from disk before the
lifespan starts, so re-probing every row is duplicate work. These tests pin the
two halves of the fix: skip what disk already answered, and batch the rest.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from routers import live as live_router
from services import archive_db, cross_platform


def _settings(monkeypatch, channels):
    monkeypatch.setattr(
        live_router, "settings_mgr",
        SimpleNamespace(get=lambda: SimpleNamespace(saved_channels=channels)),
    )


def _fresh_cache(monkeypatch, ids):
    saved = dict(live_router._LIVE_STATUS_CACHE)
    for cid in ids:
        live_router._LIVE_STATUS_CACHE[cid] = (
            time.monotonic(), {"live": [], "channel_id": cid}
        )
    monkeypatch.setattr(live_router, "_LIVE_STATUS_CACHE", live_router._LIVE_STATUS_CACHE)
    yield
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
        live_router._LIVE_STATUS_CACHE.update(saved)


def test_live_warm_skips_every_fresh_persisted_channel(monkeypatch, caplog):
    """A restart with a warm on-disk cache pays ZERO lookups."""
    channels = [{"id": cid, "youtubeSlug": f"@{cid}"} for cid in ("a", "b")]
    _settings(monkeypatch, channels)
    fixture = _fresh_cache(monkeypatch, ("a", "b"))
    next(fixture)

    def _must_not_submit(*args, **kwargs):
        raise AssertionError("a fresh cached channel was re-probed at boot")

    monkeypatch.setattr(live_router, "_submit_refresh", _must_not_submit)
    try:
        with caplog.at_level(logging.INFO, logger="routers.live"):
            live_router.warm_all_saved_channel_live_status()
    finally:
        try:
            next(fixture)
        except StopIteration:
            pass
    assert any(
        "lookups=0" in r.getMessage() and "skipped_fresh=2" in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_live_warm_batches_stale_channels_without_a_per_channel_sleep(monkeypatch):
    """12 stale channels submit in one pass; the old stagger slept ~1.2 s."""
    channels = [{"id": f"c{i}", "youtubeSlug": f"@c{i}"} for i in range(12)]
    _settings(monkeypatch, channels)
    submitted: list[str] = []

    def _submit(cid, channel, **kwargs):
        submitted.append(cid)
        fut: Future = Future()
        fut.set_result(None)
        return fut

    monkeypatch.setattr(live_router, "_submit_refresh", _submit)
    started = time.perf_counter()
    live_router.warm_all_saved_channel_live_status()
    elapsed = time.perf_counter() - started
    assert sorted(submitted) == sorted(ch["id"] for ch in channels)
    assert elapsed < 0.4, (
        f"boot warm spent {elapsed:.2f}s just submitting 12 channels - "
        "the per-channel jitter is still there"
    )


@pytest.fixture()
def scratch_archive(tmp_path, monkeypatch):
    db_path = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db_path))
    archive_db.close_connections()
    yield db_path
    archive_db.close_connections()


def test_stored_plans_are_bulk_read_with_their_ttl(scratch_archive):
    archive_db.query("SELECT 1")
    archive_db._meta_set(
        "mirror_plan:fresh",
        json.dumps({
            "proved_at": time.time() - 5.0,
            "plan": {"url": "https://example.test/fresh"},
        }),
    )
    archive_db._meta_set(
        "mirror_plan:expired",
        json.dumps({
            "proved_at": time.time() - 10_000.0,
            "plan": {"url": "https://example.test/expired"},
        }),
    )
    plans = cross_platform._all_stored_plans()
    assert set(plans) == {"fresh"}, plans


def test_walled_plan_warm_skips_a_persisted_plan(scratch_archive, monkeypatch, caplog):
    """The resolver must not be called for a row whose plan is still fresh."""
    archive_db.query("SELECT 1")
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    archive_db.execute(
        "INSERT INTO videos (platform, video_id, channel, title, created_at, "
        "updated_at, vod_unavailable_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("twitch", "already-planned", "a-channel", "a stream",
         now_iso, now_iso, time.time()),
    )
    archive_db._meta_set(
        "mirror_plan:already-planned",
        json.dumps({
            "proved_at": time.time() - 5.0,
            "plan": {"url": "https://example.test/mirror"},
        }),
    )

    def _must_not_resolve(**kwargs):
        raise AssertionError("a persisted mirror plan was resolved again at boot")

    monkeypatch.setattr(cross_platform, "mirror_plan_for_source", _must_not_resolve)
    done = threading.Event()

    with caplog.at_level(logging.INFO, logger="services.cross_platform"):
        cross_platform.warm_walled_plans()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not any(
            "walled-plan warm: rows=" in r.getMessage() for r in caplog.records
        ):
            time.sleep(0.01)
        done.set()

    assert done.is_set()
    assert any(
        "rows=1 cached=1 resolved=0" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
