"""The live click must not wait on upstream work it can avoid.

Three costs sat inside ``POST /api/preview/live`` and in front of the first
frame, all measured on 2026-10-26 (see runs/live-load-20261026.md):

1. ``_preview_session_response`` fetched the whole upstream master playlist —
   through ``session_variant_heights`` -> ``get_master_playlist`` — to fill
   ``variant_heights``, which comes back EMPTY for a single-rung live master.
   The player then fetched the identical URL again for itself.
2. The playlist cache wrote its entry with the clock taken BEFORE the fetch, so
   a fetch slower than the TTL produced an entry that was born expired. A live
   master legitimately takes 0.5-3.9 s and the TTL is 2 s.
3. The prewarm thread and the player could be fetching the same playlist or the
   same fragment at the same moment, each paying for its own cold copy.

These tests pin the three fixes plus the VOD behaviour that must not change.
"""

from __future__ import annotations

import threading
import time

import pytest

from services.preview import hls as H
from services.preview import session as S


def _live_session(**over) -> S.PreviewSession:
    sess = S.PreviewSession(
        session_id="live0001",
        vod_url="https://cdn.example/live/master.m3u8",
        master_url="https://cdn.example/live/master.m3u8",
        entry_url="https://cdn.example/live/master.m3u8",
        platform="youtube",
        kind="hls",
        is_live=True,
        playlist_ttl_sec=S.LIVE_MEDIA_PLAYLIST_TTL_SEC,
    )
    for k, v in over.items():
        setattr(sess, k, v)
    return sess


MASTER_WITH_RUNGS = "\n".join(
    [
        "#EXTM3U",
        "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=1280x720",
        "720/index.m3u8",
        "#EXT-X-STREAM-INF:BANDWIDTH=200000,RESOLUTION=640x360",
        "360/index.m3u8",
    ]
)


# --- 1. the live response never fetches upstream ------------------------------


def test_live_heights_do_not_fetch_upstream(monkeypatch):
    """A live session with no known rungs answers [] — it does NOT poll upstream.

    This is the whole 0.5-3.9 s the POST used to spend for a value that was [].
    """
    called = {"n": 0}

    def boom(*a, **k):
        called["n"] += 1
        raise AssertionError("session_variant_heights fetched upstream for a live session")

    monkeypatch.setattr(S, "get_master_playlist", boom, raising=False)
    sess = _live_session()
    assert S.session_variant_heights(sess) == []
    assert called["n"] == 0


def test_live_heights_come_from_the_text_already_in_memory(monkeypatch):
    """Once the background resolve has stored master_text, parsing it is free."""
    monkeypatch.setattr(
        S, "get_master_playlist", lambda *a, **k: pytest.fail("fetched upstream")
    )
    sess = _live_session(master_text=MASTER_WITH_RUNGS)
    assert S.session_variant_heights(sess) == [360, 720]


def test_quality_labels_reuse_the_same_free_path(monkeypatch):
    monkeypatch.setattr(
        S, "get_master_playlist", lambda *a, **k: pytest.fail("fetched upstream")
    )
    sess = _live_session(master_text=MASTER_WITH_RUNGS)
    assert S.session_quality_labels(sess) == ["360p", "720p"]


def test_vod_still_uses_the_fetch_fallback(monkeypatch):
    """Regression guard: a NON-live session keeps the old behaviour."""
    seen = {"n": 0}

    def fake_master(session_id):
        seen["n"] += 1
        return MASTER_WITH_RUNGS

    monkeypatch.setattr(S, "get_master_playlist", fake_master)
    sess = _live_session(is_live=False, master_text=None)
    sess.variant_entries = []
    sess.custom_master = ""
    assert S.session_variant_heights(sess) == [360, 720]
    assert seen["n"] == 1


# --- 2 + 3. the cache is usable, and one URL is fetched once ------------------


@pytest.fixture(autouse=True)
def _clean_live_serve_globals():
    """Process-global floors/claims must not leak between arms.

    `_HIGHEST_SERVED_SEQ` and `_PLAYLIST_REFRESH_PENDING` are keyed by
    `(session_id, url)`, and every arm in this file reuses `live0001` with the
    same rung URL: without this, one arm's floor or one unfinished refresh
    changes what the next arm is allowed to serve.
    """
    with H._HIGHEST_SERVED_SEQ_LOCK:
        H._HIGHEST_SERVED_SEQ.clear()
    with H._PLAYLIST_REFRESH_PENDING_LOCK:
        H._PLAYLIST_REFRESH_PENDING.clear()
    yield
    with H._HIGHEST_SERVED_SEQ_LOCK:
        H._HIGHEST_SERVED_SEQ.clear()
    with H._PLAYLIST_REFRESH_PENDING_LOCK:
        H._PLAYLIST_REFRESH_PENDING.clear()


@pytest.fixture()
def fake_upstream(monkeypatch):
    """Replace the upstream fetch with a controllable, countable one."""
    state = {"calls": 0, "delay": 0.0, "body": b"#EXTM3U\n#EXT-X-VERSION:3\n"}

    def fake_fetch(session, url):
        state["calls"] += 1
        if state["delay"]:
            time.sleep(state["delay"])
        return state["body"], 200

    monkeypatch.setattr(H, "_fetch_and_rewrite_playlist_streaming", fake_fetch)
    monkeypatch.setattr(H, "_is_playlist_url", lambda u: True)
    return state


def _register(sess) -> None:
    with S._manager._lock:
        S._manager._sessions[sess.session_id] = sess


def test_playlist_cache_entry_is_stamped_after_the_fetch(fake_upstream):
    """A fetch slower than the TTL must still leave a USABLE cache entry.

    Before the fix the entry carried the pre-fetch clock, so a 2.5 s fetch
    against a 2 s TTL produced an entry that was already expired and the next
    caller (the player) paid a second cold fetch.
    """
    fake_upstream["delay"] = 2.5
    sess = _live_session()
    sess.playlist_ttl_sec = 0  # use PLAYLIST_REWRITE_TTL_SEC (2 s)
    _register(sess)

    H.proxy_playlist(sess.session_id, sess.master_url)
    assert fake_upstream["calls"] == 1

    age = time.time() - H._playlist_cache(sess)[sess.master_url][1]
    assert age < H.PLAYLIST_REWRITE_TTL_SEC, (
        f"cache entry is {age:.2f}s old immediately after a {fake_upstream['delay']}s fetch "
        f"— it was stamped before the fetch"
    )

    # …and the player's own request is therefore a hit.
    H.proxy_playlist(sess.session_id, sess.master_url)
    assert fake_upstream["calls"] == 1


def test_concurrent_segment_requests_fetch_upstream_once(monkeypatch):
    """Same guarantee for fragments — the 1 MB+ half of the click path."""
    state = {"calls": 0}
    store: dict[str, bytes] = {}

    def fake_bytes(session, url, range_header=None, **kwargs):
        state["calls"] += 1
        time.sleep(1.0)
        return b"\x00" * 1024, "video/mp4", {}, 200

    def fake_write(session, url, data):
        store[url] = data
        return True

    monkeypatch.setattr(H, "_http_get_bytes", fake_bytes)
    monkeypatch.setattr(H, "_is_playlist_url", lambda u: False)
    monkeypatch.setattr(H, "_read_cache", lambda s, u: store.get(u))
    monkeypatch.setattr(H, "_write_cache", fake_write)
    monkeypatch.setattr(
        "services.prefetch_cache.lookup_prefetched_segment", lambda s, u: None
    )
    sess = _live_session()
    _register(sess)

    errors: list[BaseException] = []

    def call():
        try:
            H.proxy_segment(sess.session_id, "https://cdn.example/live/seg1.m4s")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=call) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, errors
    assert state["calls"] == 1, f"{state['calls']} segment fetches for one URL"


# --- 4. a live RUNG past its TTL is served stale, refresh behind it -----------
#
# The rung fetch is a full upstream round trip and it sits in the middle of the
# first-frame path (measured 156-1740 ms on this box, multi-second on bad runs).
# Serving the cached rung and refreshing behind the request removes that hop from
# the click entirely; the price is a preview that starts a couple of segments
# further behind live, which hls.js closes on its next rung reload.


def _backdate(sess, url, age_sec: float) -> None:
    body = H._playlist_cache(sess)[url][0]
    H._playlist_cache(sess)[url] = (body, time.time() - age_sec)


def test_live_rung_inside_the_grace_is_served_without_upstream(fake_upstream, monkeypatch):
    scheduled = []
    monkeypatch.setattr(
        H, "_refresh_playlist_async", lambda sid, url: scheduled.append((sid, url))
    )
    rung = "https://cdn.example/live/160/index.m3u8"
    sess = _live_session(live_open_at=time.time())
    _register(sess)
    H._cache_playlist(sess, rung, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time())
    # Past the 2 s TTL, inside the 8 s grace.
    _backdate(sess, rung, S.LIVE_MEDIA_PLAYLIST_TTL_SEC + 1.0)
    calls_before = fake_upstream["calls"]

    body, ctype, headers, status = H.proxy_playlist(sess.session_id, rung)

    assert status == 200
    assert body.startswith(b"#EXTM3U")
    assert fake_upstream["calls"] == calls_before, "served stale from cache yet fetched upstream"
    assert scheduled == [(sess.session_id, rung)], "no background refresh was scheduled"


def test_live_rung_past_the_declared_ceiling_pays_the_upstream_fetch(
    fake_upstream, monkeypatch
):
    """Past `LIVE_RUNG_SERVED_STALE_MAX_SEC` the shortcut is refused.

    That bound is the live WINDOW, not the click clock: a body older than one
    whole window names segments the CDN has already dropped, so serving it is a
    guaranteed 404 — the reader waits for the real fetch (the recovery path).
    """
    scheduled = []
    monkeypatch.setattr(
        H, "_refresh_playlist_async", lambda sid, url: scheduled.append((sid, url))
    )
    rung = "https://cdn.example/live/160/index.m3u8"
    sess = _live_session()
    _register(sess)
    H._cache_playlist(sess, rung, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time())
    _backdate(sess, rung, S.LIVE_RUNG_SERVED_STALE_MAX_SEC + 5.0)
    calls_before = fake_upstream["calls"]

    H.proxy_playlist(sess.session_id, rung)

    assert fake_upstream["calls"] == calls_before + 1
    assert scheduled == [], "a stale serve was scheduled past the declared ceiling"


_BODY_WITH_TARGET = (
    b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n"
    b"#EXT-X-MEDIA-SEQUENCE:7\n#EXTINF:2.0,\nseg7.ts\n"
)


def test_live_rung_within_its_own_window_is_still_served(fake_upstream, monkeypatch):
    """`ttl + 3 x TARGETDURATION` (2 + 6 = 8 s): 3 s old is inside, and served."""
    scheduled = []
    monkeypatch.setattr(
        H, "_refresh_playlist_async", lambda sid, url: scheduled.append((sid, url))
    )
    rung = "https://cdn.example/live/160/index.m3u8"
    sess = _live_session()
    _register(sess)
    H._cache_playlist(sess, rung, _BODY_WITH_TARGET, time.time())
    _backdate(sess, rung, S.LIVE_MEDIA_PLAYLIST_TTL_SEC + 1.0)
    calls_before = fake_upstream["calls"]

    body, _ctype, _headers, status = H.proxy_playlist(sess.session_id, rung)

    assert status == 200 and body.startswith(b"#EXTM3U")
    assert fake_upstream["calls"] == calls_before, "an inside-window body was refetched"
    assert scheduled == [(sess.session_id, rung)]


def test_live_rung_past_its_own_window_pays_the_upstream_fetch(
    fake_upstream, monkeypatch
):
    """Past `ttl + 3 targets` the body is refused even though the 12 s ceiling
    would still allow it: measured, 13 of 164 serves sat past 4 s and every one
    carried a FROZEN `#EXT-X-MEDIA-SEQUENCE` — the seek-over-hole the player
    pays for. This arm is the one that fails if the bound regresses to the
    ceiling."""
    scheduled = []
    monkeypatch.setattr(
        H, "_refresh_playlist_async", lambda sid, url: scheduled.append((sid, url))
    )
    rung = "https://cdn.example/live/160/index.m3u8"
    sess = _live_session()
    _register(sess)
    H._cache_playlist(sess, rung, _BODY_WITH_TARGET, time.time())
    _backdate(sess, rung, S.LIVE_MEDIA_PLAYLIST_TTL_SEC + 6.5)  # 8.5 s
    calls_before = fake_upstream["calls"]

    H.proxy_playlist(sess.session_id, rung)

    assert fake_upstream["calls"] == calls_before + 1
    assert scheduled == [], "a body past its own window was served stale"


def test_live_master_is_never_served_stale(fake_upstream, monkeypatch):
    """A stale rung LIST can name retired variants (403) = dead preview, not slow."""
    scheduled = []
    monkeypatch.setattr(
        H, "_refresh_playlist_async", lambda sid, url: scheduled.append((sid, url))
    )
    sess = _live_session()
    _register(sess)
    H._cache_playlist(
        sess, sess.master_url, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time()
    )
    _backdate(sess, sess.master_url, S.LIVE_MASTER_PLAYLIST_TTL_SEC + 1.0)
    calls_before = fake_upstream["calls"]

    H.proxy_playlist(sess.session_id, sess.master_url)

    assert fake_upstream["calls"] == calls_before + 1
    assert scheduled == []


def test_vod_playlist_is_never_served_stale(fake_upstream, monkeypatch):
    scheduled = []
    monkeypatch.setattr(
        H, "_refresh_playlist_async", lambda sid, url: scheduled.append((sid, url))
    )
    vod = "https://cdn.example/vod/media.m3u8"
    sess = _live_session(is_live=False, playlist_ttl_sec=0)
    _register(sess)
    H._cache_playlist(sess, vod, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time())
    _backdate(sess, vod, H.PLAYLIST_REWRITE_TTL_SEC + 1.0)
    calls_before = fake_upstream["calls"]

    H.proxy_playlist(sess.session_id, vod)

    assert fake_upstream["calls"] == calls_before + 1
    assert scheduled == []


def test_the_background_refresh_replaces_the_stale_entry(fake_upstream):
    """The stale serve must actually be followed by a fresh body, not just logged."""
    rung = "https://cdn.example/live/160/index.m3u8"
    sess = _live_session()
    _register(sess)
    H._cache_playlist(sess, rung, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time())
    _backdate(sess, rung, S.LIVE_MEDIA_PLAYLIST_TTL_SEC + 1.0)
    assert fake_upstream["calls"] == 0

    H._refresh_playlist_async(sess.session_id, rung)
    deadline = time.time() + 10
    while time.time() < deadline and fake_upstream["calls"] == 0:
        time.sleep(0.02)

    assert fake_upstream["calls"] == 1, "the scheduled refresh never fetched"
    deadline = time.time() + 5
    while time.time() < deadline:
        age = time.time() - H._playlist_cache(sess)[rung][1]
        if age < S.LIVE_MEDIA_PLAYLIST_TTL_SEC:
            break
        time.sleep(0.02)
    assert time.time() - H._playlist_cache(sess)[rung][1] < S.LIVE_MEDIA_PLAYLIST_TTL_SEC


# --- 4b. the refresh receipt exists -------------------------------------------------

def test_the_background_refresh_receipt_is_emitted(monkeypatch, fake_upstream):
    """Every refresh ends in a `playlist_refresh` line NAMING its result.

    The line was there from the start and had never been written: it called
    `log_preview_timing` without `platform=`, which is a required argument, so
    every receipt died as a `TypeError` inside the `except Exception: pass` that
    guards it. Measured 2026-11-01 on the running app: 291 keeper refreshes a
    minute and ZERO `playlist_refresh` lines, so "is the background refresh
    storing or dropping?" could not be answered from the log at all - and the
    live session `a4f0d950` sat on a 17-minute-old cache entry, warming every
    5 s, with the pool idle.
    """
    seen = []
    from services import preview_timing as PT

    real = PT.log_preview_timing

    def spy(**kw):
        seen.append(kw)
        return real(**kw)

    monkeypatch.setattr(PT, "log_preview_timing", spy)
    rung = "https://cdn.example/live/160/index.m3u8"
    sess = _live_session()
    _register(sess)
    H._cache_playlist(sess, rung, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time())
    _backdate(sess, rung, S.LIVE_MEDIA_PLAYLIST_TTL_SEC + 1.0)

    H._refresh_playlist_async(sess.session_id, rung)
    deadline = time.time() + 10
    while time.time() < deadline and not any(
        kw.get("event") == "playlist_refresh" for kw in seen
    ):
        time.sleep(0.02)

    receipts = [kw for kw in seen if kw.get("event") == "playlist_refresh"]
    assert receipts, "no playlist_refresh receipt: the refresh is invisible"
    assert receipts[-1].get("platform") == "youtube", (
        "the receipt must name its platform; a missing required kwarg is what "
        "swallowed every one of these lines"
    )
    assert "result=refreshed" in receipts[-1].get("detail", "")


# --- 5. a live player does not WAIT for the warm's copy of a 5 KB playlist ----
#
# Joining the in-flight leader is right for a 1 MB fragment and wrong for a
# playlist a few KB wide that sits in front of the first frame: the waiter
# inherits the whole upstream TTFB. Measured 2026-10-27 on a RED gate — the
# player's master request landed 1347 ms after the click while the warm's own
# 484 ms fetch was in flight.


def test_live_player_joins_the_warm_playlist_fetch(monkeypatch):
    """The player reuses the warm's in-flight fetch instead of paying twice.

    The join is bounded: a live waiter gives the leader `LIVE_UPSTREAM_JOIN_WAIT_SEC`
    (250 ms) and then fetches its own copy, because a stuck leader must never become
    the player's stall (see `test_a_stuck_leader_never_becomes_the_players_stall`).
    Here the leader answers inside that window, so the player reuses it.
    """
    calls = {"n": 0}

    def slow_fetch(session, url):
        calls["n"] += 1
        time.sleep(0.1)
        return b"#EXTM3U\n#EXT-X-VERSION:3\n", 200

    monkeypatch.setattr(H, "_fetch_and_rewrite_playlist_streaming", slow_fetch)
    monkeypatch.setattr(H, "_is_playlist_url", lambda u: True)
    sess = _live_session()
    _register(sess)
    rung = "https://cdn.example/live/160/index.m3u8"

    leader = threading.Thread(target=H.proxy_playlist, args=(sess.session_id, rung))
    leader.start()
    time.sleep(0.05)
    assert calls["n"] == 1

    body, _ctype, _headers, status = H.proxy_playlist(sess.session_id, rung)
    leader.join(timeout=10)

    assert status == 200 and body.startswith(b"#EXTM3U")
    assert calls["n"] == 1, f"the player fetched its own copy ({calls['n']} fetches)"


def test_concurrent_live_playlist_requests_fetch_upstream_once(fake_upstream):
    """One upstream fetch, however many callers ask for the same live playlist.

    A live joiner waits at most `LIVE_UPSTREAM_JOIN_WAIT_SEC`, so this guarantee
    holds only while the leader is inside that window — asserted here with a
    0.1 s leader. Past it the waiter fetches its own copy on purpose: a duplicated
    5 KB GET is cheaper than a stalled first frame.
    """
    fake_upstream["delay"] = 0.1
    sess = _live_session()
    _register(sess)

    errors: list[BaseException] = []
    bodies: list[bytes] = []

    def call():
        try:
            body, _c, _h, _s = H.proxy_playlist(sess.session_id, sess.master_url)
            bodies.append(body)
        except BaseException as exc:  # noqa: BLE001 - a probe reports, it does not hide
            errors.append(exc)

    threads = [threading.Thread(target=call) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, errors
    assert len(bodies) == 4
    assert fake_upstream["calls"] == 1, (
        f"{fake_upstream['calls']} upstream fetches for four concurrent live callers"
    )


def test_concurrent_vod_playlist_requests_fetch_upstream_once(fake_upstream):
    """VOD keeps the one-fetch guarantee: its media playlist is 0.5-2 MB.

    Duplicating THAT would compete with the player's own first fragment for the
    same upstream budget, so the waiter still joins the leader.
    """
    fake_upstream["delay"] = 1.0
    vod = "https://cdn.example/vod/media.m3u8"
    sess = _live_session(is_live=False, playlist_ttl_sec=0)
    _register(sess)

    errors: list[BaseException] = []

    def call():
        try:
            H.proxy_playlist(sess.session_id, vod)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=call) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, errors
    assert fake_upstream["calls"] == 1, (
        f"{fake_upstream['calls']} upstream fetches for one VOD playlist URL"
    )


def test_vod_player_still_joins_the_leader(fake_upstream):
    """A 0.5-2 MB VOD media playlist must NOT be fetched twice at once."""
    fake_upstream["delay"] = 0.5
    vod = "https://cdn.example/vod/media.m3u8"
    sess = _live_session(is_live=False, playlist_ttl_sec=0)
    _register(sess)

    leader = threading.Thread(target=H.proxy_playlist, args=(sess.session_id, vod))
    leader.start()
    time.sleep(0.05)
    H.proxy_playlist(sess.session_id, vod)
    leader.join(timeout=10)

    assert fake_upstream["calls"] == 1, f"{fake_upstream['calls']} VOD playlist fetches"


def test_a_long_open_session_is_still_served_stale(fake_upstream, monkeypatch):
    """A rung reload must never block on the CDN, however long the popup is open.

    The previous gate (`live_open_at + LIVE_OPEN_WINDOW_SEC`) refused every stale
    serve after the first 10 s, so every rung reload past the 2 s TTL went
    synchronously to the CDN — measured 2026-11-26 as the owner's buffering:
    `6, 149, 5, 106, 7, 100, 40, 120, 5, 123, 7, 94` ms of reload latency. The
    ladder is advanced by the BACKGROUND REFRESH, not by making the reader wait,
    so a long-lived session is served stale + refreshed behind it.
    """
    scheduled = []
    monkeypatch.setattr(
        H, "_refresh_playlist_async", lambda sid, url: scheduled.append((sid, url))
    )
    rung = "https://cdn.example/live/160/index.m3u8"
    monkeypatch.setattr(H, "_warm_served_live_tail", lambda *a, **k: None)
    sess = _live_session(live_open_at=time.time() - 600.0)
    _register(sess)
    H._cache_playlist(sess, rung, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time())
    _backdate(sess, rung, S.LIVE_MEDIA_PLAYLIST_TTL_SEC + 1.0)
    calls_before = fake_upstream["calls"]

    body, _ctype, _headers, status = H.proxy_playlist(sess.session_id, rung)

    assert status == 200 and body.startswith(b"#EXTM3U")
    assert fake_upstream["calls"] == calls_before, (
        "a rung reload blocked on upstream because the popup had been open too long"
    )
    assert scheduled == [(sess.session_id, rung)]


def test_a_stale_serve_never_waits_on_the_upstream_fetch(monkeypatch):
    """Warm cache, expired TTL, upstream HELD OPEN: the reader still returns now.

    This is the defect itself, not a proxy for it. The media playlist is answered
    from the API's own loop, so any wait here is a stalled segment fetch in the
    player. The stale body must come back in single-digit milliseconds while the
    CDN hangs, and the refresh behind it must be submitted EXACTLY ONCE no matter
    how many reloads land while it is still running.
    """
    rung = "https://cdn.example/live/160/index.m3u8"
    sess = _live_session(live_open_at=time.time() - 600.0)
    _register(sess)
    stale_body = (
        b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-MEDIA-SEQUENCE:500\n"
        b"#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\nseg500.ts\n"
    )
    H._cache_playlist(sess, rung, stale_body, time.time())
    _backdate(sess, rung, S.LIVE_MEDIA_PLAYLIST_TTL_SEC + 0.5)

    # The on-serve tail warm is best effort and OFF the request thread; left on,
    # it would call the REAL CDN (this arm deliberately has no fake upstream) and
    # the test would measure its own DNS timeout instead of the serve.
    monkeypatch.setattr(H, "_warm_served_live_tail", lambda *a, **k: None)

    gate = threading.Event()
    fetch_started = threading.Event()
    calls: list[str] = []

    def blocked_fetch(_session, url):
        calls.append(url)
        fetch_started.set()
        gate.wait(15.0)
        return b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:520\n", 200

    monkeypatch.setattr(H, "_proxy_playlist_fetch", blocked_fetch)
    try:
        started = time.monotonic()
        body, _ctype, _headers, status = H.proxy_playlist(sess.session_id, rung)
        first_ms = (time.monotonic() - started) * 1000.0

        assert status == 200
        assert body == stale_body, "the reader did not get the last-good body"
        # THE DISCRIMINATOR IS NOT 20 ms. On an idle box the stale serve reads
        # in 0.3-7 ms, but under a six-lane load the same serve measured 31.0
        # and 47.0 ms, and the arm failed on the box's own queue time rather
        # than on the code (no fetch had run). What a WAIT looks like here is
        # the fetch: `gate` holds it for 15 s, so a serve that depends on it
        # fails this bound by 60x, while a serve that does not cannot reach it.
        assert first_ms < 250.0, f"the reader waited {first_ms:.1f} ms on a hanging CDN"
        assert fetch_started.wait(5.0), "no background refresh was started"

        # A second reload while the refresh is still blocked: instant, and it must
        # NOT post a second refresh (single-flight at SCHEDULE time).
        started = time.monotonic()
        again, _c, _h, _s = H.proxy_playlist(sess.session_id, rung)
        second_ms = (time.monotonic() - started) * 1000.0
        assert again == stale_body
        assert second_ms < 250.0, f"second reload waited {second_ms:.1f} ms"
        assert calls == [rung], f"{len(calls)} concurrent refreshes for one URL"
    finally:
        gate.set()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            with H._PLAYLIST_REFRESH_PENDING_LOCK:
                if not H._PLAYLIST_REFRESH_PENDING:
                    break
            time.sleep(0.01)


def test_a_stale_rung_never_moves_the_media_sequence_backwards(fake_upstream, monkeypatch):
    """hls.js seeks on a lower MEDIA-SEQUENCE — worse than the wait it saves.

    A refresh can land a NEWER body while an older entry is what a reload finds
    stale. Serving the older one would hand the player a sequence it has already
    passed, so that serve is refused and the real fetch answers instead.
    """
    scheduled = []
    monkeypatch.setattr(
        H, "_refresh_playlist_async", lambda sid, url: scheduled.append((sid, url))
    )
    rung = "https://cdn.example/live/160/index.m3u8"
    sess = _live_session()
    _register(sess)
    monkeypatch.setattr(H, "_warm_served_live_tail", lambda *a, **k: None)
    newer = b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:900\n#EXTINF:2.0,\nseg900.ts\n"
    older = b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:800\n#EXTINF:2.0,\nseg800.ts\n"
    H._cache_playlist(sess, rung, newer, time.time())
    calls_before = fake_upstream["calls"]
    with H._HIGHEST_SERVED_SEQ_LOCK:
        H._HIGHEST_SERVED_SEQ.clear()

    # The player has already seen sequence 900 (served from cache)…
    H.proxy_playlist(sess.session_id, rung)
    assert fake_upstream["calls"] == calls_before

    # …and now the entry is an OLDER body, expired but inside the age ceiling.
    H._cache_playlist(sess, rung, older, time.time())
    _backdate(sess, rung, S.LIVE_MEDIA_PLAYLIST_TTL_SEC + 1.0)

    H.proxy_playlist(sess.session_id, rung)

    assert fake_upstream["calls"] == calls_before + 1, (
        "a stale body carrying a LOWER MEDIA-SEQUENCE was served"
    )
    assert scheduled == []


def test_the_open_window_is_stamped_by_the_master_request(fake_upstream):
    """hls.js asks for the master once per open, so that request is the clock."""
    sess = _live_session()
    _register(sess)
    H._cache_playlist(
        sess, sess.master_url, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time()
    )
    assert not getattr(sess, "live_open_at", 0.0)

    H.proxy_master(sess.session_id)

    assert sess.live_open_at > 0.0


def test_master_is_pinned_against_rung_churn():
    """Kick rotates the rung CDN edge per fetch, so rung keys keep multiplying.

    Oldest-first eviction threw the MASTER away while it was still hot and the
    session paid a fresh 690-907 ms master fetch over and over (measured
    2026-10-27: `GET master.m3u8` six times in 15 s on one session).
    """
    sess = _live_session()
    H._cache_playlist(
        sess, sess.master_url, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time()
    )
    for i in range(S._MAX_PLAYLIST_CACHE_ENTRIES * 2):
        H._cache_playlist(
            sess,
            f"https://cdn.example/live/edge{i}/160/index.m3u8",
            b"#EXTM3U\n#EXT-X-VERSION:3\n",
            time.time(),
        )

    cache = H._playlist_cache(sess)
    assert sess.master_url in cache, "the pinned master was evicted by rung churn"
    assert len(cache) <= S._MAX_PLAYLIST_CACHE_ENTRIES


def test_a_hit_refreshes_recency(fake_upstream):
    """LRU, not insertion order: what the player keeps asking for stays."""
    sess = _live_session()
    _register(sess)
    H._cache_playlist(
        sess, sess.master_url, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time()
    )
    other = "https://cdn.example/live/edge9/160/index.m3u8"
    H._cache_playlist(sess, other, b"#EXTM3U\n#EXT-X-VERSION:3\n", time.time())
    assert list(H._playlist_cache(sess))[0] == sess.master_url

    H.proxy_playlist(sess.session_id, sess.master_url)

    assert list(H._playlist_cache(sess))[-1] == sess.master_url


def test_playlist_cache_survives_concurrent_writers():
    """The cache is written from request threads AND from the refresh pool.

    Eviction iterates the dict, so a concurrent pop+insert is the documented way
    to raise `RuntimeError: dictionary changed size during iteration` inside a
    request. The hammer in this test did NOT reproduce that on the unlocked code
    (measured 2026-10-27, three runs), so this asserts the invariant the lock
    exists to guarantee — no exception, bounds held — rather than a reproduced
    crash.
    """
    sess = _live_session()
    errors: list[BaseException] = []

    def writer(n: int) -> None:
        try:
            for i in range(200):
                url = f"https://cdn.example/live/edge{n}-{i}/160/index.m3u8"
                H._cache_playlist(sess, url, b"#EXTM3U" + b"x" * 32, time.time())
                H._playlist_cache_touch(sess, url)
        except BaseException as exc:  # noqa: BLE001 - a probe reports, it does not hide
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not errors, errors
    cache = H._playlist_cache(sess)
    assert len(cache) <= S._MAX_PLAYLIST_CACHE_ENTRIES
    assert sum(len(v[0]) for v in cache.values()) <= S._MAX_PLAYLIST_CACHE_BYTES


def test_a_stuck_leader_never_becomes_the_players_stall(monkeypatch):
    """THE 10-SECOND MASTER REQUEST, pinned.

    Measured 2026-10-27 13:30 with 12 live channels resolving in the background
    (`tmp/probe-chunk.mjs`, page resource timings):

        master.m3u8@610+10003   live@10617+6480   master.m3u8@17098+10004   ...

    three consecutive 10 004 ms master requests, each cut off by hls.js's own
    `manifestLoadingTimeOut`, because every one of them sat in `event.wait()`
    behind a stuck background leader. The fix is not "stop joining" (the join is
    what makes the warm's fetch reusable) but "join briefly": 250 ms, then fetch
    our own 5 KB copy.

    The leader here sleeps 3 s — far past any reasonable budget — and the player
    must still come back in well under a second, with its own fetch.
    """
    calls = {"n": 0}

    def stuck_fetch(session, url):
        calls["n"] += 1
        # The LEADER is stuck; the player's own fallback fetch is fast. Sleeping on
        # every call would just measure the fake's own 3 s.
        time.sleep(3.0 if calls["n"] == 1 else 0.02)
        return b"#EXTM3U\n#EXT-X-VERSION:3\n", 200

    monkeypatch.setattr(H, "_fetch_and_rewrite_playlist_streaming", stuck_fetch)
    monkeypatch.setattr(H, "_is_playlist_url", lambda u: True)
    sess = _live_session()
    _register(sess)
    rung = "https://cdn.example/live/160/index.m3u8"

    leader = threading.Thread(target=H.proxy_playlist, args=(sess.session_id, rung))
    leader.start()
    time.sleep(0.05)

    t0 = time.monotonic()
    body, _c, _h, status = H.proxy_playlist(sess.session_id, rung)
    waited = time.monotonic() - t0
    leader.join(timeout=10)

    assert status == 200 and body.startswith(b"#EXTM3U")
    assert waited < 1.0, f"the player waited {waited:.2f}s behind a stuck leader"
    assert calls["n"] == 2, "the player did not fetch its own copy after the bounded wait"


def test_a_stuck_segment_leader_is_bounded_too(monkeypatch):
    """A 1 MB fragment is worth waiting for a moment — not for a socket timeout."""
    state = {"calls": 0}
    store: dict[str, bytes] = {}

    def stuck_bytes(session, url, range_header=None, **kwargs):
        state["calls"] += 1
        time.sleep(3.0 if state["calls"] == 1 else 0.02)
        return bytes(1024), "video/mp4", {}, 200

    monkeypatch.setattr(H, "_http_get_bytes", stuck_bytes)
    monkeypatch.setattr(H, "_is_playlist_url", lambda u: False)
    monkeypatch.setattr(H, "_read_cache", lambda s, u: store.get(u))
    monkeypatch.setattr(H, "_write_cache", lambda s, u, d: store.setdefault(u, d) or True)
    monkeypatch.setattr(
        "services.prefetch_cache.lookup_prefetched_segment", lambda s, u: None
    )
    sess = _live_session()
    _register(sess)
    seg = "https://cdn.example/live/seg-stuck.m4s"

    leader = threading.Thread(target=H.proxy_segment, args=(sess.session_id, seg))
    leader.start()
    time.sleep(0.05)

    t0 = time.monotonic()
    _body, _c, _h, status = H.proxy_segment(sess.session_id, seg)
    waited = time.monotonic() - t0
    leader.join(timeout=10)

    assert status == 200
    assert waited < 2.5, f"the player waited {waited:.2f}s behind a stuck segment leader"


def test_a_watched_live_master_is_refreshed_before_its_ttl_lapses(monkeypatch):
    """The keeper, pinned: a watched session's master is re-fetched BEFORE the
    60 s TTL lapses, so no click lands in the gap and pays the CDN.

    Measured 2026-10-27 14:23 — the single red arm of the shipped build (live#1
    3097 ms) — the server's share was `upstream_playlist bytes=4922 server_ms=531`
    on the MASTER, with the player's own rung request a 0 ms `cache_hit`. This is
    the one cost a keeper can remove.
    """
    calls = {"n": 0}

    def fetch(session, url):
        calls["n"] += 1
        return MASTER_WITH_RUNGS.encode(), 200

    monkeypatch.setattr(H, "_fetch_and_rewrite_playlist_streaming", fetch)
    monkeypatch.setattr(H, "_is_playlist_url", lambda u: True)
    sess = _live_session()
    sess.last_access = time.time()
    _register(sess)

    H.proxy_playlist(sess.session_id, sess.master_url)
    assert calls["n"] == 1

    # A FRESH entry inside the keep-warm age: the keeper must not fetch.
    H._live_keepwarm_pass()
    time.sleep(0.05)
    assert calls["n"] == 1, "the keeper re-fetched a master that is still fresh"

    # Age the cache entry past the keep-warm age but well inside the 60 s TTL:
    # this is the window a click would have paid for.
    cache = H._playlist_cache(sess)
    body, _stamp = cache[sess.master_url]
    cache[sess.master_url] = (body, time.time() - (H.LIVE_MASTER_KEEPWARM_AGE_SEC + 5.0))
    assert H._playlist_cached(sess, sess.master_url) is not None, "precondition: still inside the TTL"

    H._live_keepwarm_pass()
    deadline = time.time() + 5.0
    while calls["n"] == 1 and time.time() < deadline:
        time.sleep(0.02)
    assert calls["n"] == 2, "the keeper did not refresh a watched master before its TTL lapsed"


def test_the_keepwarm_age_is_a_value_not_a_formula(monkeypatch):
    """The guard the self-referential test above cannot be: a FIXED age.

    `test_a_watched_live_master_is_refreshed_before_its_ttl_lapses` ages its
    cache entry by `LIVE_MASTER_KEEPWARM_AGE_SEC + 5`, so it moves with the
    mutant and stays green when the constant is raised to 120 s — a green that
    cannot be turned red. This one pins the VALUE with numbers written down,
    taken from the two facts the design rests on:

      * the master TTL is 60 s, so a 45 s old entry is still a TTL HIT (precondition);
      * the keep-warm age must be BELOW that, so a 45 s old entry is one the
        keeper has to refresh.

    Raise the constant past 45 and the second assert goes RED.
    """
    calls = {"n": 0}

    def fetch(session, url):
        calls["n"] += 1
        return MASTER_WITH_RUNGS.encode(), 200

    monkeypatch.setattr(H, "_fetch_and_rewrite_playlist_streaming", fetch)
    monkeypatch.setattr(H, "_is_playlist_url", lambda u: True)
    assert H.LIVE_MASTER_KEEPWARM_AGE_SEC < 45.0, (
        f"keep-warm age {H.LIVE_MASTER_KEEPWARM_AGE_SEC}s is not below the 45 s case this test pins"
    )

    sess = _live_session()
    sess.last_access = time.time()
    _register(sess)
    H.proxy_playlist(sess.session_id, sess.master_url)
    assert calls["n"] == 1

    cache = H._playlist_cache(sess)
    body, _stamp = cache[sess.master_url]
    cache[sess.master_url] = (body, time.time() - 45.0)
    assert H._playlist_cached(sess, sess.master_url) is not None, (
        "precondition: a 45 s old master must still be a TTL hit, not an expiry"
    )

    H._live_keepwarm_pass()
    deadline = time.time() + 5.0
    while calls["n"] == 1 and time.time() < deadline:
        time.sleep(0.02)
    assert calls["n"] == 2, (
        "a 45 s old watched master — a TTL hit whose click would pay the CDN — was not kept warm"
    )


def test_the_keeper_stops_warming_an_abandoned_session(monkeypatch):
    """An abandoned tab must not be kept warm forever.

    CONTRACT CHANGED 2026-10-30 (§79). The bound is no longer `last_access` at the
    90 s watched window: a live TILE that nobody has clicked yet has never
    `last_access`-ed at all, and that is exactly the population whose first click
    paid the 2 827 ms master fetch. The keeper now also warms tile sessions, so
    the bound that matters is LIVE_KEEPWARM_TILE_MAX_IDLE_SEC — past it the popup
    is gone and the session is only waiting for the reaper. What must NOT happen
    (and is pinned here) is a refresh of a session past that bound.

    The cost of the widened rule is bounded twice: per pass by
    LIVE_TILE_MASTER_REFRESH_PER_PASS, and the refresh does NOT stamp
    `last_access` (`touch=False`), so a warmed tile never promotes itself into the
    uncapped watched set.
    """
    calls = {"n": 0}

    def fetch(session, url):
        calls["n"] += 1
        return MASTER_WITH_RUNGS.encode(), 200

    monkeypatch.setattr(H, "_fetch_and_rewrite_playlist_streaming", fetch)
    monkeypatch.setattr(H, "_is_playlist_url", lambda u: True)
    sess = _live_session()
    _register(sess)
    H.proxy_playlist(sess.session_id, sess.master_url)
    assert calls["n"] == 1

    cache = H._playlist_cache(sess)
    body, _stamp = cache[sess.master_url]
    cache[sess.master_url] = (body, time.time() - (H.LIVE_MASTER_KEEPWARM_AGE_SEC + 5.0))
    sess.last_access = time.time() - (H.LIVE_KEEPWARM_TILE_MAX_IDLE_SEC + 60.0)

    H._live_keepwarm_pass()
    time.sleep(0.3)
    assert calls["n"] == 1, "the keeper refreshed a session past the abandoned bound"



def test_the_warm_on_serve_hook_is_wired_to_real_state(monkeypatch):
    """The hook used three names it never declared (_WARM_ON_SERVE_SEEN,
    _WARM_ON_SERVE_SEEN_MAX, _live_prewarm_targets). Every call raised
    NameError into the hook's own `except`, so the warm-on-serve path silently
    never ran at all -- no error, no log, no effect (found 2026-11-27 by
    `ruff check --select F821` on backend/services/preview/hls.py).

    Drive the REAL hook. Its dedupe state is the observable: a NameError
    leaves the map empty, a wired hook records the key once.
    """
    import hashlib
    from types import SimpleNamespace

    monkeypatch.setattr(H, "_read_raw_playlist", lambda *a, **k: None)
    H._WARM_ON_SERVE_SEEN.clear()
    sess = SimpleNamespace(session_id="warm-probe")
    url = "https://cdn.example/live/master.m3u8"
    body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nv0/index.m3u8\n"

    H._warm_served_live_tail(sess, url, body)

    key = (sess.session_id, url, hashlib.sha256(body).hexdigest()[:12])
    assert key in H._WARM_ON_SERVE_SEEN, (
        "the warm-on-serve hook did not record its dedupe key: the state it writes is undeclared"
    )


def test_the_warm_on_serve_dedupe_drops_the_oldest_key_at_the_cap(monkeypatch):
    """The cap is a count with oldest-first eviction, not a TTL and not a clear."""
    from types import SimpleNamespace

    monkeypatch.setattr(H, "_read_raw_playlist", lambda *a, **k: None)
    monkeypatch.setattr(H, "_WARM_ON_SERVE_SEEN_MAX", 2)
    H._WARM_ON_SERVE_SEEN.clear()
    sess = SimpleNamespace(session_id="warm-cap")
    url = "https://cdn.example/live/160/index.m3u8"

    H._warm_served_live_tail(sess, url, b"#EXTM3U\n#EXTINF:2.0,\na.ts\n")
    H._warm_served_live_tail(sess, url, b"#EXTM3U\n#EXTINF:2.0,\nb.ts\n")
    H._warm_served_live_tail(sess, url, b"#EXTM3U\n#EXTINF:2.0,\nc.ts\n")

    assert len(H._WARM_ON_SERVE_SEEN) == 2, (
        f"cap 2 kept {len(H._WARM_ON_SERVE_SEEN)} keys: the oldest-eviction path did not run"
    )


def test_the_warm_on_serve_prefetches_the_pin_rung_playlist(monkeypatch):
    """The live popup pins the SOURCE rung after the first frame; its playlist
    was a cold 765 ms upstream fetch at the handover while the lowest rung was
    already warm. Both rungs must be prefetched from the same master body.
    """
    import threading
    from types import SimpleNamespace

    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x360\nlow/index.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1920x1080\nsource/index.m3u8\n"
    ).encode()
    monkeypatch.setattr(H, "_read_raw_playlist", lambda *a, **k: master)
    done = threading.Event()
    calls = []

    def spy(sid, url, *args):
        calls.append(url)
        if len(calls) >= 2:
            done.set()
        return (b"#EXTM3U\n", "application/vnd.apple.mpegurl", {}, 200)

    monkeypatch.setattr(H, "proxy_playlist", spy)
    H._WARM_ON_SERVE_SEEN.clear()
    sess = SimpleNamespace(
        session_id="pin-probe", is_live=False, master_url="", playlist_ttl_sec=2.0,
    )
    H._warm_served_live_tail(sess, "https://cdn.example/live/master.m3u8", master)

    assert done.wait(3.0), f"pin rung was never prefetched: calls={calls}"
    assert calls == [
        "https://cdn.example/live/low/index.m3u8",
        "https://cdn.example/live/source/index.m3u8",
    ], f"wrong rungs warmed: {calls}"
