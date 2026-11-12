"""YouTube session helpers."""
import threading

from services.youtube_session import (
    bootstrap_anonymous_session,
    invalidate_anonymous_session,
    youtube_session_from_values,
)


def test_bootstrap_anonymous_session():
    vd, cookies, cookie_file, _http = bootstrap_anonymous_session()
    assert vd is None or len(vd) > 8
    assert cookies is None or "YSC" in cookies or "VISITOR" in cookies
    if cookie_file:
        assert __import__("pathlib").Path(cookie_file).is_file()


def test_parallel_bootstrap_single_flight():
    invalidate_anonymous_session()
    results: list[tuple] = []
    barrier = threading.Barrier(4)

    def _worker():
        barrier.wait()
        results.append(bootstrap_anonymous_session(force=True))

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=45)
    assert len(results) == 4
    cookies = [r[1] for r in results if r[1]]
    assert cookies and all(c == cookies[0] for c in cookies)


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
