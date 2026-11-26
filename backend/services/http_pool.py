"""One place that builds an HTTP session sized for this app's real concurrency.

MEASURED 2026-11-21 (`python -m watcher perf` on the boot wave): volume I at
1044-3670 % busy and 586.8 ms/op while the API process tree ran 160 172 I/O
ops/s at 20.6 B/op. 20.6 bytes per syscall is a TCP+TLS handshake, not data.
The producer was the 58-channel live warm wave: every fetch on a session with
the urllib3 default ``pool_maxsize=10`` while 32 workers were in flight, so
every returned connection was discarded and the next call re-paid the
handshake (the log carries 20 `Connection pool is full, discarding
connection: www.youtube.com` lines inside 364 ms).

The fix is one pool size that matches the wave, applied everywhere a session is
minted. A cap on the wave was NOT used: the work is legitimate and must land.
"""
from __future__ import annotations

import requests

#: 32 workers is the live warm wave's width (`routers/live.py` `_LIVE_WARM_POOL`).
DEFAULT_POOL_MAXSIZE = 32


def requests_session_with_pool(maxsize: int = DEFAULT_POOL_MAXSIZE) -> requests.Session:
    """A plain ``requests`` Session whose pool never evicts a live connection."""
    from requests.adapters import HTTPAdapter

    # A session mints connections later; make sure the SSL-context cache is in
    # force at the call site by then (see services/http_opener.py).
    from services.http_opener import apply_urllib3_context_patch

    apply_urllib3_context_patch()

    http = requests.Session()
    adapter = HTTPAdapter(pool_connections=8, pool_maxsize=maxsize, max_retries=0)
    http.mount("https://", adapter)
    http.mount("http://", adapter)
    return http


def cffi_session(maxsize: int = DEFAULT_POOL_MAXSIZE):
    """A curl_cffi Session with the same width, when curl_cffi is importable.

    Returns ``None`` when it is not installed, so callers can fall back to
    :func:`requests_session_with_pool` without duplicating the import guard.
    """
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        return None
    try:
        return cffi_requests.Session(impersonate="chrome", max_clients=maxsize)
    except TypeError:  # older curl_cffi without the knob
        return cffi_requests.Session(impersonate="chrome")


def selfcheck() -> None:
    def width(sess: requests.Session) -> int:
        return int(getattr(sess.get_adapter("https://www.youtube.com/"), "_pool_maxsize", 0))

    assert width(requests_session_with_pool()) == DEFAULT_POOL_MAXSIZE
    assert width(requests_session_with_pool(4)) == 4
    c = cffi_session()
    if c is not None:
        assert hasattr(c, "get"), type(c)
