"""YouTube session helpers — the cold-visit network arms live in *_e2e_real.py."""
import threading
import time

from services import youtube_session as YS
from services.youtube_session import (
    bootstrap_anonymous_session,
    invalidate_anonymous_session,
    youtube_session_from_values,
)


def test_bootstrap_anonymous_session_uses_the_network_leaf(monkeypatch, tmp_path):
    """The offline half of the bootstrap contract: one leaf call, cached result.

    The real InnerTube visit is in test_youtube_session_e2e_real.py; this arm
    pins the wiring around it without putting TLS in the default suite.
    """
    YS.invalidate_anonymous_session()
    cookie_file = tmp_path / "cookies.txt"
    sentinel_http = object()
    seen = []

    def _fake_bootstrap(video_id, timeout):
        seen.append((video_id, timeout))
        cookie_file.write_text("YSC=1\n", encoding="ascii")
        return "visitor-data-123456", "YSC=1; VISITOR=2", str(cookie_file), sentinel_http

    monkeypatch.setattr(YS, "_bootstrap_network", _fake_bootstrap)
    vd, cookies, path, http = YS.bootstrap_anonymous_session(force=True)
    assert seen == [(None, YS._READ_TIMEOUT_SEC)], seen
    assert vd == "visitor-data-123456" and cookies == "YSC=1; VISITOR=2"
    assert path == str(cookie_file) and cookie_file.is_file()
    assert http is sentinel_http
    assert YS._ANON_CACHE["visitor_data"] == vd


def test_parallel_bootstrap_single_flight(monkeypatch):
    """Four cold callers must share ONE network bootstrap, not four."""
    YS.invalidate_anonymous_session()
    threads_count = 4
    results: list[tuple] = []
    calls: list[int] = []
    barrier = threading.Barrier(threads_count)

    def _fake_bootstrap(video_id, timeout):
        calls.append(1)
        time.sleep(0.05)
        return "visitor-data-single", "YSC=single", None, None

    monkeypatch.setattr(YS, "_bootstrap_network", _fake_bootstrap)

    def _worker():
        barrier.wait()
        results.append(bootstrap_anonymous_session(force=True))

    threads = [threading.Thread(target=_worker) for _ in range(threads_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=45)
    assert all(not t.is_alive() for t in threads), "bootstrap workers hung"
    assert len(results) == threads_count
    assert len(calls) == 1, f"four callers made {len(calls)} network bootstraps"
    assert all(r[1] == "YSC=single" for r in results)


def test_session_defaults_anonymous():
    s = youtube_session_from_values()
    assert s.visitor_data is None or len(s.visitor_data) > 8


def test_the_anonymous_http_session_is_reused_not_minted_per_call():
    """One `requests.Session` per process, not one per InnerTube call.

    Measured 2026-11-01 with cProfile on a warm process: a live resolve spent
    734 ms of 1 390 ms in `_ssl_wrap_socket` - two fresh TLS handshakes - and a
    py-spy stack showed `weakref._close_pool_connections` tearing the previous
    pool down. `http_session_for(None)` minted a Session on every call and
    never cached it. After caching: the same resolve for a NEW channel fell to
    531 ms.
    """
    from services.youtube_session import http_session_for
    from services import youtube_session as YS

    YS.invalidate_anonymous_session()
    first = http_session_for(None)
    second = http_session_for(None)
    assert first is second, "the anonymous session must be cached: a new one per call pays a TLS handshake"

    own = __import__("requests").Session()
    carried = __import__("dataclasses").replace(
        youtube_session_from_values(), http_session=own,
    )
    assert http_session_for(carried) is own, "a caller's own session always wins"
