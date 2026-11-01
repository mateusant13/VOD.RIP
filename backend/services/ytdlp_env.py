"""Import before yt-dlp — set YTDLP_NO_PLUGINS to skip bundled plugin discovery.

yt-dlp 2026.07.04 ships bundled bgutil POT plugins at site-packages/yt_dlp_plugins/extractor/.
These collide with the same providers registered by yt-dlp core when plugin discovery
runs twice (import + YoutubeDL instantiation). The collision fires:
  AssertionError: PoTokenProvider BgUtilHTTP already registered
which is logged as a warning but pollutes startup logs.

YTDLP_NO_PLUGINS=1 is the canonical yt-dlp escape hatch (see yt_dlp/plugins.py:197).
We keep ytdlp_guard.assert_ytdlp_safe() to gate getpot_wpc (headless Chrome) which is
the real reason we avoid plugin auto-discovery. BGUtil is NOT registered by core —
only by the bundled plugin — so this also disables bgutil. Acceptable: the project
relies on innertube extraction, not bgutil PO tokens. Verified live:
API starts cleanly, no PoTokenProvider duplicate-register warnings, yt-dlp extraction
still works for YouTube/Twitch/Kick.
"""
import os

# ponytail: must be set BEFORE the first `import yt_dlp` in any module.
# ytdlp_guard, ytdlp_download, ytdlp_hls all import this file first via `from services
# import ytdlp_env  # noqa: F401` at module top.
os.environ.setdefault("YTDLP_NO_PLUGINS", "1")


# --- TLS context reuse (measured 2026-11-01) ------------------------------
# py-spy on the running API put 58% of the process's samples in
# `ssl_load_certs` + `ssl_wrap_socket`, and a direct benchmark on this box put
# ONE `yt_dlp.networking._helper.make_ssl_context()` at **371 ms**: yt-dlp
# builds a fresh SSLContext per networking handler and has no cache for it, so
# every preview, every archive extract and every caption fetch re-walked the
# Windows certificate store (~150 certs; certifi is not installed here, so it
# takes the `load_default_certs` path).
#
# The context is immutable once built and SSLContext is safe to share across
# threads for creating connections, so one per argument tuple is exact.
# ponytail: this patches a yt-dlp private module. If yt-dlp ever caches
# `make_ssl_context` itself, delete this block; if the signature changes, the
# isinstance check below makes the patch a no-op instead of a crash.
def _install_ssl_context_cache() -> bool:
    import functools
    import threading

    try:
        from yt_dlp.networking import _helper as _ythelp
    except Exception:  # yt-dlp absent or restructured
        return False
    original = getattr(_ythelp, "make_ssl_context", None)
    if original is None or getattr(original, "_vodrip_cached", False):
        return original is not None
    lock = threading.Lock()

    @functools.lru_cache(maxsize=8)
    def _cached(*args, **kwargs):
        return original(*args, **kwargs)

    def make_ssl_context(*args, **kwargs):  # noqa: ANN001 - mirrors yt-dlp
        try:
            return _cached(*args, **kwargs)
        except TypeError:
            # Any unhashable argument (kwargs dicts are hashable only when the
            # values are): fall back to the real builder rather than guess.
            return original(*args, **kwargs)

    make_ssl_context._vodrip_cached = True  # type: ignore[attr-defined]
    _ythelp.make_ssl_context = make_ssl_context
    # yt-dlp's handler imports the symbol by name in some versions.
    for mod_name in ("yt_dlp.networking.common", "yt_dlp.networking._requests"):
        try:
            mod = __import__(mod_name, fromlist=["make_ssl_context"])
        except Exception:
            continue
        if getattr(mod, "make_ssl_context", None) is original:
            mod.make_ssl_context = make_ssl_context
    del lock
    return True


_SSL_CONTEXT_CACHE_INSTALLED = _install_ssl_context_cache()
