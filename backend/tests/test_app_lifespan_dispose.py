"""The app lifespan OWNS every process-lifetime singleton (report.md #4).

`channel_cache._cache`, the archive/cookie sqlite connections, the rate-limit
gates and the live memo are all built at import, so their lifetime is the
process. That was defended as "deliberate for a single-process server" — which
also meant nothing disposed them and no test could prove the teardown ran.

`app._app_lifespan`'s shutdown block now walks a (label, module, dispose) list.
Remove that loop and every assertion below goes RED, because each singleton was
seeded inside the `TestClient` block and survives it.

The second block is the idempotence arm: the lifespan runs again in the same
process (the TestClient re-enters it per test) and the shutdown must not raise
while disposing already-empty state.
"""

from __future__ import annotations

import sys
import time

from fastapi.testclient import TestClient

from app import app


def _mod(name: str):
    """Resolve through sys.modules: app.py disposes only what the boot loaded."""
    mod = sys.modules.get(name)
    assert mod is not None, f"{name} must be loaded by app import (the owner's list)"
    return mod


def _seed(monkeypatch) -> None:
    """Put one identifiable entry in every disposable singleton."""
    channel_cache = _mod("services.channel_cache")
    channel_cache.set_cached("lifespan-probe", {"n": 1})
    assert channel_cache.get_cached("lifespan-probe") == {"n": 1}

    rate_budget = _mod("services.rate_budget")
    rate_budget._state("kick")
    assert "kick" in rate_budget._states

    yt_gate = _mod("services.yt_gate")
    yt_gate._until = time.monotonic() + 60.0
    assert yt_gate.youtube_gate_active()

    kick_gate = _mod("services.kick_gate")
    kick_gate._until = time.monotonic() + 60.0
    kick_gate._consecutive = 3
    assert kick_gate.kick_gate_active()

    live_capture = _mod("services.live_capture")
    live_capture._yt_live_memo["lifespan-probe"] = (time.monotonic(), 60.0, {})
    live_capture._YT_LIVE_LAST_VID["lifespan-probe"] = "vid"
    assert live_capture._yt_live_memo and live_capture._YT_LIVE_LAST_VID

    backoff = _mod("services.live_upcoming_backoff")
    backoff.note_not_started("lifespan-probe")
    assert "lifespan-probe" in backoff._states

    # Loaded on first use by the settings UI, not at boot — so seed it here.
    # The probe is patched out: only the lru_cache entry matters.
    from services import gpu_detect

    monkeypatch.setattr(gpu_detect, "_probe_encoder_detection", lambda b: {"probe": b})
    # Another test in the same process may already have cached a real key; the
    # claim here is "one seeded entry, and shutdown disposes it", not "the box
    # has never detected an encoder".
    gpu_detect._cached_encoder_detection.cache_clear()
    gpu_detect._cached_encoder_detection("lifespan-probe")
    assert gpu_detect._cached_encoder_detection.cache_info().currsize == 1

    archive_db = _mod("services.archive_db")
    archive_db.get_conn()
    assert archive_db._conns

    cookie_store = _mod("services.cookie_store")
    cookie_store.get_conn()
    assert cookie_store._conns


def _assert_disposed() -> None:
    """Every singleton is empty/reset — the shutdown loop really ran."""
    channel_cache = _mod("services.channel_cache")
    assert channel_cache.get_cached("lifespan-probe") is None
    assert channel_cache._cache._cache == {}

    rate_budget = _mod("services.rate_budget")
    assert rate_budget._states == {}
    assert list(rate_budget._decisions) == []

    yt_gate = _mod("services.yt_gate")
    assert not yt_gate.youtube_gate_active(), yt_gate.gate_remaining_sec()

    kick_gate = _mod("services.kick_gate")
    assert not kick_gate.kick_gate_active(), kick_gate.gate_remaining_sec()
    assert kick_gate._consecutive == 0

    live_capture = _mod("services.live_capture")
    assert live_capture._yt_live_memo == {}
    assert live_capture._YT_LIVE_LAST_VID == {}

    backoff = _mod("services.live_upcoming_backoff")
    assert backoff._states == {}

    gpu_detect = _mod("services.gpu_detect")
    assert gpu_detect._cached_encoder_detection.cache_info().currsize == 0

    archive_db = _mod("services.archive_db")
    assert archive_db._conn is None and archive_db._conns == []
    # Deliberately AFTER the emptiness assert: a read re-opens a per-thread
    # connection, i.e. dispose is a release, not a fatal cut.
    assert archive_db.query("SELECT 1")[0][0] == 1

    cookie_store = _mod("services.cookie_store")
    assert cookie_store._conn is None and cookie_store._conns == []


def test_lifespan_shutdown_disposes_process_singletons(monkeypatch):
    with TestClient(app):
        _seed(monkeypatch)
    _assert_disposed()


def test_second_shutdown_is_idempotent(monkeypatch):
    with TestClient(app):
        _seed(monkeypatch)
    _assert_disposed()

    # Same lifespan, second exit in the same process: disposing empty state
    # must not raise (TestClient re-enters the lifespan once per test).
    with TestClient(app):
        pass
    _assert_disposed()
