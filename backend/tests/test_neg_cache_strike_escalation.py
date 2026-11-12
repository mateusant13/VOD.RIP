"""A dead YouTube id is a verdict, not a retry — the soft negative cache must lengthen.

Measured 2026-11-08 on this box: three unavailable ids (xcU-KZFptYQ, XH_jXJ4vVKc,
-vkmsrFwK4w) answered 404 to /api/info/video after 25 385 / 25 616 / 25 410 ms, and the
warm refresher re-burned the whole chain on every pass because the soft TTL is 30 s while
a warm pass is spaced wider than that.
"""

import services.ytdlp_hls as h


def _reset():
    h._EXTRACT_NEG_CACHE.clear()
    h._EXTRACT_NEG_STRIKES.clear()
    h._EXTRACT_NEG_TTL_OVERRIDE.clear()


def test_first_strike_keeps_the_short_ttl():
    _reset()
    h._escalate_neg_cache("k1", "")
    assert h._neg_cache_ttl("k1") == h._EXTRACT_NEG_TTL_SEC


def test_second_strike_escalates_and_caps():
    _reset()
    h._escalate_neg_cache("k2", "")
    h._escalate_neg_cache("k2", "")
    assert h._neg_cache_ttl("k2") == h._EXTRACT_NEG_STRIKE_TTL_SEC
    for _ in range(10):
        h._escalate_neg_cache("k2", "")
    assert h._neg_cache_ttl("k2") == h._EXTRACT_NEG_STRIKE_MAX_TTL_SEC


def test_a_bot_gate_verdict_never_escalates():
    """`retry` is the gate telling us it is armed; that must lift on its own schedule."""
    _reset()
    for _ in range(5):
        h._escalate_neg_cache("k3", "retry")
    assert h._neg_cache_ttl("k3") == h._EXTRACT_NEG_TTL_SEC
    assert "k3" not in h._EXTRACT_NEG_STRIKES


def test_strike_map_is_bounded():
    _reset()
    for i in range(700):
        h._escalate_neg_cache(f"k{i}", "")
    assert len(h._EXTRACT_NEG_STRIKES) <= 513


def test_a_successful_resolve_ends_the_strike_history():
    """Strike state must not outlive the failure that produced it.

    Without this, a video that recovered and then failed once more inherited up
    to 900 s of stale "unavailable" (review 2026-11-08, major).
    """
    _reset()
    h._escalate_neg_cache("k3", "")
    h._escalate_neg_cache("k3", "")
    assert h._neg_cache_ttl("k3") == h._EXTRACT_NEG_STRIKE_TTL_SEC

    h._cache_extract_result("k3", {"formats": [{"url": "a"}, {"url": "b"}]})

    assert h._neg_cache_ttl("k3") == h._EXTRACT_NEG_TTL_SEC
    assert "k3" not in h._EXTRACT_NEG_STRIKES


def test_escalation_never_reacquires_the_cache_lock():
    """The call site holds `_EXTRACT_CACHE_LOCK`; re-acquiring it deadlocks.

    `threading.Lock` is not reentrant, so the first escalated id froze the
    worker thread while holding the global extract-cache lock (review
    2026-11-08, blocker). Hold the lock here, escalate from another thread, and
    require it to finish.
    """
    import threading

    _reset()
    assert isinstance(h._EXTRACT_CACHE_LOCK, type(threading.Lock()))

    # The real shape: ONE thread holds the lock and escalates inside it. With
    # the nested acquisition that thread never returns — RED. (A separate
    # thread would merely wait for the outer `with` to exit and pass.)
    def _locked_escalate():
        with h._EXTRACT_CACHE_LOCK:
            h._escalate_neg_cache("k4", "")

    t = threading.Thread(target=_locked_escalate, daemon=True)
    t.start()
    t.join(timeout=5.0)
    assert not t.is_alive(), "_escalate_neg_cache deadlocked on the held cache lock"
    assert h._EXTRACT_NEG_STRIKES.get("k4") == 1
