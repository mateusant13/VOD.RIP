"""A resolve error must kill the LIVE badge that put the tile on screen.

Measured 2026-11-15 on the owner's tab: `live#1` sat at "NO MEDIA within 30 s"
for `lubumr`. The backend answered `GET /api/live/twitch?login=lubumr` with
`live=False` in **464 ms**, but the strip had painted the tile from a
`_LIVE_STATUS_CACHE` entry inside its 600 s max-stale window, so the click paid
the whole upstream resolve before `/status` reported

    resolve_error: "ERROR: [twitch:stream] lubumr: The channel is not currently live"

30 s of spinner for a fact the server knew in half a second, and — worse — the
next person hovering the strip got the same dead tile.

`invalidate_live_status_for_url` is the fix: a platform sentence that says the
channel is offline is better evidence than a cached badge, so the badge is
rewritten and the next poll re-probes.

The negative arms are the point: a TRANSIENT failure (a 403, a timeout, an
unparseable body) must NOT erase a confirmed-live badge, because that would
blank the strip during a platform hiccup — the exact opposite failure, which
this repo has already paid for once (`_LIVE_STATUS_MAX_STALE_SEC` exists because
a badge blinked out when one fetch was slow).
"""

from __future__ import annotations

import threading

import pytest

from routers import live as live_router


TWITCH_MASTER = "https://usher.ttvnw.net/api/channel/hls/lubumr.m3u8?allow_source=true"


@pytest.fixture()
def clean_cache(monkeypatch):
    """A cache with one channel holding TWO live rows, saved nowhere."""
    monkeypatch.setattr(live_router, "_save_live_status_cache", lambda: None)
    monkeypatch.setattr(live_router, "_LIVE_REFRESH_BACKOFF", {})
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()
        live_router._LIVE_STATUS_CACHE["ch_x"] = (
            1.0,
            {
                "live": [
                    {"login": "lubumr", "viewers": 2300},
                    {"login": "gaules", "viewers": 4000},
                ],
                "channel_id": "ch_x",
                "name": "multi",
            },
        )
    yield
    with live_router._LIVE_STATUS_LOCK:
        live_router._LIVE_STATUS_CACHE.clear()


def _logins() -> set[str]:
    with live_router._LIVE_STATUS_LOCK:
        rows = live_router._LIVE_STATUS_CACHE["ch_x"][1]["live"]
    return {r["login"] for r in rows}


def test_offline_resolve_error_drops_only_that_login(clean_cache):
    changed = live_router.invalidate_live_status_for_url(
        TWITCH_MASTER,
        "DownloadError: ERROR: [twitch:stream] lubumr: The channel is not currently live",
    )
    assert changed is True
    # The OTHER channel on the same row is untouched: this is a per-login fix,
    # not a "wipe the row" fix, and wiping it would blank a live sibling.
    assert _logins() == {"gaules"}, "only the offline login may be dropped"


def test_invalidation_clears_the_backoff_so_the_next_poll_reprobes(clean_cache):
    live_router._LIVE_REFRESH_BACKOFF["ch_x"] = 99.0
    live_router.invalidate_live_status_for_url(
        TWITCH_MASTER, "The channel is not currently live"
    )
    assert "ch_x" not in live_router._LIVE_REFRESH_BACKOFF, (
        "a cleared badge with a live backoff keeps the row stale for the whole "
        "backoff window; the next poll must re-probe"
    )


@pytest.mark.parametrize(
    "reason",
    [
        # A transient platform failure is NOT proof the stream ended.
        "HTTP Error 403: Forbidden",
        "Read timed out after 30 s",
        "Unable to download JSON metadata",
        "429 Too Many Requests",
        # An empty reason is not proof either.
        "",
    ],
)
def test_transient_failures_never_erase_a_live_badge(clean_cache, reason):
    changed = live_router.invalidate_live_status_for_url(TWITCH_MASTER, reason)
    assert changed is False
    assert _logins() == {"lubumr", "gaules"}, (
        f"reason {reason!r} is not proof of offline; erasing a confirmed-live "
        "badge on it is the blink-out this cache was built to avoid"
    )


def test_unknown_url_shape_cannot_evict_anything(clean_cache):
    changed = live_router.invalidate_live_status_for_url(
        "https://example.invalid/whatever.m3u8", "The channel is not currently live"
    )
    assert changed is False
    assert _logins() == {"lubumr", "gaules"}


def test_invalidation_is_thread_safe(clean_cache):
    """It runs on the /status response path, i.e. concurrently with polls."""
    errors: list[BaseException] = []

    def worker():
        try:
            live_router.invalidate_live_status_for_url(
                TWITCH_MASTER, "The channel is not currently live"
            )
        except BaseException as exc:  # noqa: BLE001 - the point of the arm
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert _logins() == {"gaules"}


def test_login_extraction_covers_the_platform_url_shapes():
    assert live_router._login_from_live_url(TWITCH_MASTER) == "lubumr"
    assert (
        live_router._login_from_live_url(
            "https://kick.com/stream/gaules/playlist.m3u8"
        )
        == "gaules"
    )
    assert live_router._login_from_live_url("https://example.invalid/x.m3u8") == ""
