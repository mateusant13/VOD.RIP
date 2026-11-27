"""Self-check: degenerate YouTube extracts get short TTL in _EXTRACT_INFO_CACHE."""

import time

from services.ytdlp_hls import _cache_extract_result, _EXTRACT_INFO_CACHE, _EXTRACT_CACHE_TTL_SEC

# Reset cache for clean test
_EXTRACT_INFO_CACHE.clear()


def _implied_ttl(info: dict) -> float:
    """Feed `info` through the production `_cache_extract_result` and return the
    TTL the stored timestamp implies.

    MEASURED 2026-11-27: this used to be `_check_implied_ttl`, which asserted
    INSIDE the helper. The arms below then contained no assertion of their own,
    so `test_quality_audit.py` (correctly) scored all five as zero-assert: the
    arm could not state what it claimed. Each arm now asserts the number it
    expects from the value this returns.
    """
    key = f"test:{id(info)}"
    before = time.time()
    _cache_extract_result(key, info)
    stored_ts = _EXTRACT_INFO_CACHE[key][0]
    # stored_ts may be adjusted backward for degenerate extracts
    # implied TTL = _EXTRACT_CACHE_TTL_SEC - (time_of_store - stored_ts)
    # where time_of_store is ~before (the function runs synchronously)
    return _EXTRACT_CACHE_TTL_SEC - (before - stored_ts)


def test_short_ttl_for_degenerate_youtube():
    """Formats<=1 -> ~60s TTL (not the full 6h)."""
    ttl = _implied_ttl({"formats": []})
    assert 0 < ttl <= 60.2, f"degenerate youtube got {ttl:.2f}s, want <=60.2s"


def test_short_ttl_for_single_format():
    ttl = _implied_ttl({"formats": [{"url": "a.mp4"}]})
    assert 0 < ttl <= 60.2, f"single format got {ttl:.2f}s, want <=60.2s"


def test_full_ttl_for_normal_youtube():
    """Formats>1 -> the full _EXTRACT_CACHE_TTL_SEC."""
    ttl = _implied_ttl({"formats": [{"url": "a.mp4"}, {"url": "b.mp4"}]})
    assert ttl > 60.2, f"normal youtube got {ttl:.2f}s, want the full TTL"
    assert ttl <= _EXTRACT_CACHE_TTL_SEC + 0.2


def test_full_ttl_for_many_formats():
    ttl = _implied_ttl({"formats": [{"url": str(i)} for i in range(10)]})
    assert ttl > 60.2, f"10 formats got {ttl:.2f}s, want the full TTL"
    assert ttl <= _EXTRACT_CACHE_TTL_SEC + 0.2


def test_full_ttl_for_no_formats_key():
    """No 'formats' key -> treated as 0 -> short TTL (a bot-wall could strip it)."""
    ttl = _implied_ttl({})
    assert 0 < ttl <= 60.2, f"missing formats got {ttl:.2f}s, want <=60.2s"


