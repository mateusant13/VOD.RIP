"""Live InnerTube bootstrap for the anonymous YouTube session.

The default suite's twin (`test_youtube_session.py`) pins the wiring around
`_bootstrap_network` with a fake leaf. These two arms are the real cold visit:
they need live YouTube and must never run in the default suite (pytest.ini
excludes -m real; this file name auto-marks both arms `real`).
"""
import threading

from services.youtube_session import (
    bootstrap_anonymous_session,
    invalidate_anonymous_session,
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
