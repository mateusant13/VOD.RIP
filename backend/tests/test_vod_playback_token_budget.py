"""The cold-VOD playback token must have its OWN budget, and a stall must not
decide the click.

Measured 2026-10-28 (`vod resolve phases`, 12 cold resolves on the running app):

    gql_ms=312 usher_ms=266 total_ms=578
    ...
    gql_ms=3234 usher_ms=250 total_ms=3484      <- the token owned the whole budget

The healthy split makes the token a third of the resolve, so it is not a phase to
leave open-ended: `_gql_persisted` opened with `timeout=20`, i.e. 6.7x the 3 s
preview budget, and the call in `_resolve_vod_playback_uncached` was UNGUARDED, so
a stalled token did not fall through to the cloudfront bypass — it failed the
resolve outright, even though the bypass asks a different query that can serve the
same video.
"""

import logging
import sys
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import twitch_gql_service as G


SIGNED = {"videoPlaybackAccessToken": {"signature": "sig", "value": "tok"}}


class _Resp:
    def __init__(self, body: str):
        self._body = body.encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_a_stalled_token_falls_through_to_the_cloudfront_bypass():
    def _stall(*a, **kw):
        raise urllib.error.URLError("timed out")

    with patch.object(G, "_gql_persisted", side_effect=_stall), \
            patch.object(G, "_get_vod_meta_sync", return_value={}), \
            patch.object(G, "_resolve_cloudfront_variants",
                         return_value=[{"url": "https://cf.example/x.m3u8", "height": 360}]):
        master, _headers, variants = G._resolve_vod_playback_uncached(
            "123456789", "https://www.twitch.tv/videos/123456789", "test")

    assert master == "https://cf.example/x.m3u8"
    assert variants and variants[0]["height"] == 360


def test_the_token_call_carries_its_own_budget():
    """The value must travel all the way to the socket, not just to `_gql_persisted`.

    The first version of this test only asserted the kwarg the resolve PASSES, and
    it stayed green while `_gql_persisted` still opened with the literal
    `timeout=20` - the budget was decoration. Measured on the running app: forcing
    `_GQL_PLAYBACK_TOKEN_TIMEOUT_SEC = 0.05` produced `gql_ms=328` and a clean
    usher resolve, which is what a budget that never reaches the opener looks like.
    """
    seen = {}

    def _capture(*a, **kw):
        seen.update(kw)
        return SIGNED

    fake_master = _Resp("#EXTM3U")
    with patch.object(G, "_gql_persisted", side_effect=_capture), patch.object(
            G._GQL_OPENER, "open", return_value=fake_master):
        G._resolve_vod_playback_uncached("123456789", "https://www.twitch.tv/videos/123456789", "test")

    assert seen.get("timeout") == G._GQL_PLAYBACK_TOKEN_TIMEOUT_SEC
    assert G._GQL_PLAYBACK_TOKEN_TIMEOUT_SEC <= 4.0, "a token budget past 4 s cannot fit a 3 s preview"


def test_the_persisted_query_opens_the_socket_with_the_budget_it_was_given():
    """The seam proof: the number must reach `_GQL_OPENER.open`'s timeout."""
    opened = {}

    def _open(req, timeout=None, **kw):
        opened["timeout"] = timeout
        return _Resp('{"data": {}}')

    with patch.object(G._GQL_OPENER, "open", side_effect=_open):
        G._gql_persisted("Op", "hash", {}, timeout=0.05)

    assert opened["timeout"] == 0.05, opened


def test_a_token_failure_is_named_in_the_cloudfront_phase_line(caplog):
    caplog.set_level(logging.INFO, logger=G.logger.name)

    def _stall(*a, **kw):
        raise RuntimeError("Twitch GQL request failed: timed out")

    with patch.object(G, "_gql_persisted", side_effect=_stall), \
            patch.object(G, "_get_vod_meta_sync", return_value={}), \
            patch.object(G, "_resolve_cloudfront_variants",
                         return_value=[{"url": "https://cf.example/x.m3u8", "height": 360}]):
        G._resolve_vod_playback_uncached("123456789", "https://www.twitch.tv/videos/123456789", "test")

    line = [r.getMessage() for r in caplog.records if "vod resolve phases" in r.getMessage()][-1]
    assert "gql_error=-" not in line, line
    assert "timed out" in line, line


def test_other_persisted_queries_keep_the_default_timeout():
    seen = {}

    def _open(req, timeout=None, **kw):
        seen["timeout"] = timeout
        return _Resp('{"data": {"x": 1}}')

    with patch.object(G._GQL_OPENER, "open", side_effect=_open):
        G._gql_persisted("SomeOp", "hash", {})

    assert seen["timeout"] == 20, seen


def test_a_programming_error_is_not_swallowed_by_the_fallback():
    """The guard is for TRANSPORT failures, not for our own bugs.

    Measured while writing this: a fake `_gql_persisted` that did not accept the
    new `timeout` kwarg made the real seam raise `TypeError`, the broad `except
    Exception` turned it into the cloudfront path, and two tests that used to
    assert origin threading failed with a JSONDecodeError three frames away from
    the cause. A bug must fail loudly at the call, not be re-labelled as a slow
    resolve.
    """
    import pytest

    def _type_error(*a, **kw):
        raise TypeError("_gql_persisted() got an unexpected keyword argument 'timeout'")

    with patch.object(G, "_gql_persisted", side_effect=_type_error):
        with pytest.raises(TypeError):
            G._resolve_vod_playback_uncached(
                "123456789", "https://www.twitch.tv/videos/123456789", "test")


def test_the_vod_meta_lookup_carries_its_own_budget():
    """The FALLBACK needs a budget too, or "trying the cloudfront bypass" is a
    promise the code cannot keep.

    Measured 2026-10-28 with the token budget forced to 50 ms on the running app:
    the guard fired (`playback token failed ... trying the cloudfront bypass`) and
    the bypass then hung for 30 s on `_get_vod_meta_sync` -> `_gql_request`, which
    still opened with the literal `timeout=20`.
    """
    seen = {}

    def _capture(query, variables, *, source="auto", **kw):
        seen.update(kw)
        return {"video": {"seekPreviewsURL": "https://cdn.example/abc/storyboards/x",
                          "broadcastType": "ARCHIVE", "owner": {"login": "c"}}}

    with patch.object(G, "_gql_request", side_effect=_capture):
        G._get_vod_meta_sync("123456789")

    assert seen.get("timeout") == G._GQL_VOD_META_TIMEOUT_SEC
    assert G._GQL_VOD_META_TIMEOUT_SEC <= 4.0


def test_the_plain_gql_request_opens_the_socket_with_the_budget_it_was_given():
    opened = {}

    def _open(req, timeout=None, **kw):
        opened["timeout"] = timeout
        return _Resp('{"data": {}}')

    with patch.object(G._GQL_OPENER, "open", side_effect=_open):
        G._gql_request("query { x }", {}, timeout=0.05)

    assert opened["timeout"] == 0.05, opened
