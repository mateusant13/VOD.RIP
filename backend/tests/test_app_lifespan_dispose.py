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
while disposing already-empty state — and must leave that state byte-identical
and call each dispose exactly once.

Both arms read archive_db's connection state from INSIDE the dispose
(`_lifespan()` wraps `close_connections`), because `close_connections()` is a
documented RELEASE and the next read re-opens by design — a check made after the
arm's own `query("SELECT 1")` was measuring the reader, not the teardown.

Each arm states its own claim in its own body (not only through a shared
helper): a helper that asserts internally proves nothing about the arm that
merely calls it.
"""

from __future__ import annotations

import contextlib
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


@contextlib.contextmanager
def _lifespan():
    """Enter/exit the app lifespan, recording archive_db's state AT THE INSTANT
    its dispose returned.

    That instant is the only moment `_conn is None` is a property of the code.
    `archive_db.close_connections()` documents itself as a RELEASE, not a fatal
    cut: the next read from ANY live thread re-opens — `_ensure_schema_ready`
    re-runs `_init_schema`, which rebuilds the shared WRITE connection — so a
    test that checks "no connection" one statement later is measuring whatever
    thread read in between (this is how the second arm went RED: its own
    `query("SELECT 1")` re-opened `_conn`, and the only reason it looked like a
    leaked reader was that the check came after the read).

    The app's shutdown walks modules by name and calls `getattr(mod, fn)`, so
    this wrapper is what the lifespan actually invokes.
    """
    archive_db = _mod("services.archive_db")
    real_close = archive_db.close_connections
    seen: list[dict] = []

    def _spy() -> int:
        # Snapshot BEFORE the call: `close_connections` empties `_conns` and then
        # closes, and any live reader thread may re-register between the two, so a
        # list read AFTER the call measures the reader and not the teardown
        # (measured 2026-11-08: "close_connections() left connections registered").
        registered_before = len(archive_db._conns)
        closed = real_close()
        seen.append({
            "registered_before": registered_before,
            "closed": closed,
            "conn": archive_db._conn,
            "conns": list(archive_db._conns),
            "opener": archive_db.last_open_thread() or "<unnamed>",
        })
        return closed

    archive_db.close_connections = _spy
    try:
        with TestClient(app):
            yield seen
    finally:
        archive_db.close_connections = real_close


def _last(seen: list[dict]) -> dict:
    """The snapshot from the lifespan's own shutdown — never a guess."""
    assert seen, "the lifespan never called archive_db.close_connections()"
    return seen[-1]


def _disposed_state() -> dict:
    """Every in-memory singleton the shutdown owns, as a comparable value.

    Used by the idempotence arm: the second shutdown must leave this map equal
    to what the first one left. Connection registries are excluded on purpose —
    `_assert_disposed` already pins those at the dispose instant, and a live
    reader thread may legitimately re-register one in between.
    """
    return {
        "channel_cache": dict(_mod("services.channel_cache")._cache._cache),
        "rate_budget_states": set(_mod("services.rate_budget")._states),
        "rate_budget_decisions": len(_mod("services.rate_budget")._decisions),
        "yt_gate_active": _mod("services.yt_gate").youtube_gate_active(),
        "kick_gate_active": _mod("services.kick_gate").kick_gate_active(),
        "kick_consecutive": _mod("services.kick_gate")._consecutive,
        "live_memo": set(_mod("services.live_capture")._yt_live_memo),
        "live_last_vid": set(_mod("services.live_capture")._YT_LIVE_LAST_VID),
        "upcoming_backoff": set(_mod("services.live_upcoming_backoff")._states),
        "encoder_cache_size": (
            _mod("services.gpu_detect")._cached_encoder_detection.cache_info().currsize
        ),
    }


def _assert_disposed(at_dispose: dict | None = None) -> None:
    """Every singleton is empty/reset — the shutdown loop really ran.

    `at_dispose` is the snapshot `_lifespan()` took when `close_connections()`
    returned; with it the archive-db half is asserted where it is true."""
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
    assert at_dispose is not None, "the arm must observe the dispose, not guess at it"
    assert at_dispose["conn"] is None, (
        "archive_db._conn was still live when close_connections() returned "
        f"(closed {at_dispose['closed']}, most recent opener "
        f"{at_dispose['opener']!r})"
    )
    assert at_dispose["closed"] == at_dispose["registered_before"], (
        "close_connections() closed %d of the %d connections registered when it "
        "was called" % (at_dispose["closed"], at_dispose["registered_before"]))
    # A read re-opens a per-thread connection (and, through _init_schema, the
    # shared one): dispose is a release, not a fatal cut. Whatever is live from
    # here on is the reader's, and archive_db names it.
    assert archive_db.query("SELECT 1")[0][0] == 1
    if archive_db._conn is not None:
        assert archive_db.last_open_thread(), (
            "a connection is live after the read but archive_db cannot name the "
            "thread that opened it"
        )

    cookie_store = _mod("services.cookie_store")
    assert cookie_store._conn is None and cookie_store._conns == []


def test_lifespan_shutdown_disposes_process_singletons(monkeypatch):
    channel_cache = _mod("services.channel_cache")
    with _lifespan() as disposed:
        _seed(monkeypatch)
        # The seed has to be live DURING the lifespan, or "disposed" is a claim
        # about a value that never existed.
        assert channel_cache.get_cached("lifespan-probe") == {"n": 1}, (
            "the seed never landed in the running lifespan"
        )
    at_dispose = _last(disposed)
    assert channel_cache.get_cached("lifespan-probe") is None, (
        "the lifespan's shutdown left the seeded channel_cache entry in place"
    )
    assert at_dispose["conn"] is None, (
        "archive_db._conn survived the lifespan shutdown (opener %r)"
        % at_dispose["opener"]
    )
    assert at_dispose["closed"] == at_dispose["registered_before"] > 0, (
        "close_connections closed %d of %d registered connections (opener %r)"
        % (at_dispose["closed"], at_dispose["registered_before"], at_dispose["opener"])
    )
    _assert_disposed(at_dispose=at_dispose)


def test_second_shutdown_is_idempotent(monkeypatch):
    channel_cache = _mod("services.channel_cache")
    counts: list[str] = []
    real_clear = channel_cache.clear

    def _counting_clear() -> None:
        counts.append("clear")
        real_clear()

    monkeypatch.setattr(channel_cache, "clear", _counting_clear)

    with _lifespan() as disposed:
        _seed(monkeypatch)
    _assert_disposed(at_dispose=_last(disposed))
    before = _disposed_state()

    # Same lifespan, second exit in the same process: disposing empty state
    # must not raise (TestClient re-enters the lifespan once per test) and must
    # not change the state the first shutdown left.
    with _lifespan() as again:
        pass
    after = _disposed_state()
    assert after == before, (
        "the second shutdown mutated already-disposed state: before=%r after=%r"
        % (before, after)
    )
    assert len(counts) == 2, (
        f"channel_cache.clear ran {len(counts)} time(s) across two lifespans; "
        "each shutdown must dispose the singleton exactly once"
    )
    _assert_disposed(at_dispose=_last(again))
