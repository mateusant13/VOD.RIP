"""The YouTube warm cache has a GLOBAL cap, not only a per-channel one.

MEASURED 2026-11-27 by reading the code, not the memory: `_CHANNEL_WARM_SLOTS`
is the only eviction path and it runs inside `if channel_key:`. A warm that
arrives without a channel therefore inserted into `_YOUTUBE_WARM_CACHE` and
nothing ever removed it - an unbounded dict in a process that already carries a
1200 MB declared private ceiling.

The arm drives the real `_remember_warm_snapshot`, not a copy of its logic, so
it fails if the cap is dropped from the production helper.
"""

from services.preview import _state
from services.preview.warm import _remember_warm_snapshot


def _reset() -> None:
    with _state._YOUTUBE_WARM_CACHE_LOCK:
        _state._YOUTUBE_WARM_CACHE.clear()


def test_warm_cache_stops_at_its_cap_and_drops_the_oldest():
    _reset()
    cap = _state._YOUTUBE_WARM_CACHE_MAX
    assert cap > 0, "a cache without a cap cannot be measured"
    for i in range(cap + 40):
        _remember_warm_snapshot(f"key-{i}", ("snap", i))

    with _state._YOUTUBE_WARM_CACHE_LOCK:
        keys = list(_state._YOUTUBE_WARM_CACHE)

    assert len(keys) == cap, f"cache grew to {len(keys)} past its cap {cap}"
    assert "key-0" not in keys, "the oldest insert must be the one dropped"
    assert keys[-1] == f"key-{cap + 39}", "the newest insert must be present"
    assert _state._YOUTUBE_WARM_CACHE[f"key-{cap + 39}"] == ("snap", cap + 39)


def test_reinserting_a_key_refreshes_its_position_so_it_survives_the_cap():
    _reset()
    cap = _state._YOUTUBE_WARM_CACHE_MAX
    _remember_warm_snapshot("keep-me", ("old", 0))
    for i in range(cap - 1):
        _remember_warm_snapshot(f"filler-{i}", ("snap", i))
    # The cache is exactly full and "keep-me" is the OLDEST insert. Re-inserting
    # it (a fresh warm of the same video) must move it to the newest position.
    _remember_warm_snapshot("keep-me", ("new", 1))
    _remember_warm_snapshot("overflow", ("snap", -1))

    with _state._YOUTUBE_WARM_CACHE_LOCK:
        keys = list(_state._YOUTUBE_WARM_CACHE)
        value = _state._YOUTUBE_WARM_CACHE.get("keep-me")

    assert len(keys) == cap
    assert "keep-me" in keys, "a re-warmed key was evicted as if it were stale"
    assert value == ("new", 1), "the refreshed value must replace the old one"
    assert "filler-0" not in keys, "the oldest insert is what goes, not the re-warmed key"
