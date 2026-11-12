"""One SSL context and one opener for the whole process.

Measured 2026-10-13 with py-spy against a SILENT API process. The MainThread was
idle in asyncio _poll - the event loop was fine - while a worker thread held the
GIL inside:

    _load_windows_store_certs (ssl.py:588)
    load_default_certs (ssl.py:596)
    create_default_context (ssl.py:775)
    __init__ (http/client.py:1437)
    urlopen (urllib/request.py:216)

urllib.request.urlopen() builds a NEW HTTPSHandler for every call, and that calls
ssl.create_default_context(), which on Windows enumerates the ENTIRE certificate
store. It is slow and it holds the GIL, so the event loop cannot run, /api/health
stops answering, and the supervisor restarts an API that was never hung - the
"o backend sempre cai" the owner reported, with a different cause each time.

Import `open_url` (or the OPENER) instead of calling urllib.request.urlopen
directly. The store is then loaded ONCE per process.
"""
from __future__ import annotations

import ssl
import urllib.request

__all__ = ["OPENER", "open_url"]

SSL_CONTEXT = ssl.create_default_context()
OPENER = urllib.request.build_opener(urllib.request.HTTPSHandler(context=SSL_CONTEXT))

# Systemic closure, re-measured 2026-10-26: the same stall was caught again by
# py-spy while /api/health was slow, this time in a site that never learned
# about OPENER -
#     asyncio_3 (active+gil): _load_windows_store_certs (ssl.py:588)
#     -> load_default_certs -> create_default_context -> http.client:1437
# - i.e. any remaining (or future) urllib.request.urlopen / HTTPSConnection
# still builds a fresh context per call and re-enumerates the Windows store
# with the GIL held. Redirecting the default factory makes every such call site
# cheap without editing it, so the defect cannot come back through a new file.
_REAL_CREATE_DEFAULT_CONTEXT = ssl.create_default_context


def _shared_default_context(*args, **kwargs):
    # Honour an explicit cafile/capath/cadata request - only the no-argument
    # default (the expensive one) is redirected to the process-wide context.
    if args or kwargs:
        return _REAL_CREATE_DEFAULT_CONTEXT(*args, **kwargs)
    return SSL_CONTEXT


ssl._create_default_https_context = _shared_default_context


def open_url(req, timeout: float = 20.0):
    """urlopen through the shared opener - same signature, one SSL context."""
    return OPENER.open(req, timeout=timeout)
