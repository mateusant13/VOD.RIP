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


# requests/urllib3 does NOT go through `ssl._create_default_https_context`: it
# calls `urllib3.util.ssl_.create_urllib3_context()`, which builds a NEW
# SSLContext and enumerates the whole OS certificate store with the GIL held.
# MEASURED 2026-11-26 on the boot of :7897 against the live data dir
# (`py-spy record --native`, plus psutil on the listener pid): 55.7 % of native
# samples inside `ssl_wrap_socket / _validate_conn / connectionpool.urlopen`,
# 348 114 I/O ops/s at 9 B/op for ~8 s, and the app's own loop-beat observer
# recorded **830 stalls in one process lifetime with a 95.72 s stall (67 beats)**,
# i.e. `/api/health` could not answer and the listener watchdog and every
# measurement arm called the server dead. The store is enumerated once per
# distinct configuration now; the contexts are shared, which is what CPython
# documents as safe.
import threading as _threading

import urllib3.util.ssl_ as _urllib3_ssl

_REAL_CREATE_URLLIB3_CONTEXT = _urllib3_ssl.create_urllib3_context
_URLLIB3_CONTEXTS: dict = {}
_URLLIB3_CONTEXTS_LOCK = _threading.Lock()


def _shared_urllib3_context(*args, **kwargs):
    key = (args, tuple(sorted(kwargs.items())))
    try:
        with _URLLIB3_CONTEXTS_LOCK:
            ctx = _URLLIB3_CONTEXTS.get(key)
            if ctx is None:
                ctx = _REAL_CREATE_URLLIB3_CONTEXT(*args, **kwargs)
                _URLLIB3_CONTEXTS[key] = ctx
            return ctx
    except TypeError:  # an unhashable argument: the caller gets a fresh one
        return _REAL_CREATE_URLLIB3_CONTEXT(*args, **kwargs)


_urllib3_ssl.create_urllib3_context = _shared_urllib3_context


def apply_urllib3_context_patch() -> None:
    """Rebind the memoized factory where urllib3 already imported the old one.

    `urllib3.connection` does `from .util.ssl_ import create_urllib3_context`, so
    patching the defining module alone leaves the REAL function bound at the
    call site (`connection.py:928`, `ssl_.py:407`). Every module that holds the
    name is rewritten; a module imported later is covered because
    `services.http_pool` calls this again whenever a session is minted.
    """
    import sys

    for mod in list(sys.modules.values()):
        try:
            if getattr(mod, "create_urllib3_context", None) is _REAL_CREATE_URLLIB3_CONTEXT:
                setattr(mod, "create_urllib3_context", _shared_urllib3_context)
        except Exception:  # noqa: BLE001 - a frozen/lazy proxy module must not break boot
            continue


apply_urllib3_context_patch()
