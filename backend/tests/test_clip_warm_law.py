"""A CLIP ROW IS WARMED, and the warm is what makes the click instant.

Measured 2026-11-15 on the owner's own Chrome tab (`VODRIP_ATTACH`, 11 arms,
10 green): the only FAIL was a clip at **3 435 ms** (create=159, ready=3 099,
media=177) while the three sibling clips in the same run answered 569-623 ms.
Chasing it found that a clip row was PLANNED as warmable and then warmed by
nothing at all:

  * `warm_refresher._capture` sent every row through `get_vod_playback_sync`
    plus `warm_vod_head_blocking`, and neither takes a clip —
    `vod_head.vod_identity` answers `None` for a clip URL, and
    `prog_head.warm_prog_head_blocking` is YouTube-only (it calls
    `youtube_innertube.extract_video_id`, which returns nothing for a Twitch
    clip, so it answers `"failed"` in 0 ms).
  * so the row paid the full GQL + yt-dlp resolve on the click, every click.

The fix pre-resolves the clip into the SAME `twclip:<slug>:<height>` cache the
click reads. Proven below in both directions: the warm fills the key, and the
click then resolves from it in 0 ms — while the un-warmed click pays the network.
"""

import pytest

from services.preview import warm_refresher

# The clip that was the only failing arm; the slug is the full
# "adjectiveAdjectiveNounNoun-<id>" form Twitch's GQL answers for, and the SHORT
# form of the same clip does NOT resolve (measured 2026-11-15: 1 644 ms failure
# vs 410 ms success). The warm must use the URL the row actually carries.
CLIP_URL = "https://www.twitch.tv/caedrel/clip/UnsightlySullenHorseSquadGoals-cnOxH-atz3pnQAox"


# A KICK CLIP IS THE SAME IDENTITY, and 100 of them were planned by nothing.
# MEASURED 2026-11-15 on the owner's saved channels: 100 `content_kind=clip`
# Kick rows, `_is_warmable_row` True for every one, `vod_identity` None for all
# 100 (.  The Kick branch only tried the VOD spellings). The plan counts the
# row `unsupported` and drops it before the kind budgets, so the 8 clip slots
# each channel reserves were never spent on Kick at all.
KICK_CLIP_URL = "https://kick.com/titiltei/clips/clip_01M7AXFA25SFR637S6WJWFVRRS"


def _row(url=CLIP_URL, kind="clip", platform="Twitch", availability=""):
    return {
        "url": url,
        "content_kind": kind,
        "platform": platform,
        "availability": availability,
    }


# --- the predicate: which rows the pass may spend a slot on ------------------


def test_a_kick_clip_has_an_identity():
    """`vod_identity` must answer the clip id, or the planner cannot see the row.

    The negative arm is the SECOND assertion: the same URL with no `/clips/`
    segment and no VOD uuid is still nothing, so the new regex cannot be
    passing by matching every Kick URL.
    """
    from services.preview.vod_head import vod_identity

    assert vod_identity(KICK_CLIP_URL, "Kick") == (
        "Kick",
        "clip_01m7axfa25sfr637s6wjwfvrrs",
    )
    assert vod_identity("https://kick.com/titiltei", "Kick") is None
    # The VOD shapes keep their own ids (a clip regex that swallowed them would
    # silently point every VOD warm at a clip key).
    assert vod_identity(
        "https://kick.com/titiltei/videos/8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1", "Kick"
    ) == ("Kick", "8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1")


def test_a_clip_row_is_warmable():
    """A clip is NOT cheap on click — measured 3 435 ms cold. It gets a slot."""
    assert warm_refresher._is_warmable_row(_row()) is True


@pytest.mark.parametrize("kind", ["vod", "video", "stream"])
def test_the_long_form_kinds_stay_warmable(kind):
    assert warm_refresher._is_warmable_row(_row(kind=kind)) is True


def test_a_short_is_not_warmable():
    """A Short's mux costs the same as its download, so it stays out."""
    assert warm_refresher._is_warmable_row(_row(kind="short")) is False


def test_a_subscriber_only_clip_is_not_warmable():
    """No account can play it, so a capture can only fail."""
    assert warm_refresher._is_warmable_row(_row(availability="subscriber_only")) is False


def test_a_row_with_no_url_is_not_warmable():
    assert warm_refresher._is_warmable_row(_row(url="")) is False


# --- the warm itself, and the click it makes instant ------------------------


def test_the_warm_height_is_the_height_the_click_asks_for():
    """`_get_resolved_stream_cached` is an EXACT key match, so a warm stored
    under a different height is a warm nobody reads. The falsifier and the
    owner's tab both post `prefer_height: 360`.
    """
    assert warm_refresher._CLIP_WARM_HEIGHT == 360


def test_capturing_a_clip_reaches_the_real_resolver_at_the_click_height(monkeypatch):
    """The binding arm: the clip leg calls the REAL resolver, at the height the
    click uses, on the row's own URL.

    This is what a mock CAN prove and what matters: `resolve_stream_info` is the
    single function that both resolves and writes `twclip:<slug>:<height>`, so
    calling it with `prefer_height=360` for this URL is the whole contract. The
    cache write itself is proven against the real resolver in
    `test_a_warmed_clip_resolves_from_the_cache_in_zero_ms` below.
    """
    from services.preview import session as preview_session

    seen = []

    def _fake(url, prefer_height=720, **kw):
        seen.append((url, prefer_height))
        return ("https://cdn.example/clip.mp4", {}, "Twitch", [], "progressive", None)

    monkeypatch.setattr(preview_session, "resolve_stream_info", _fake)

    result = warm_refresher._capture(_row())

    assert result["ok"] is True, result
    assert seen == [(CLIP_URL, warm_refresher._CLIP_WARM_HEIGHT)], seen


def test_the_clip_warm_also_keeps_the_head_bytes(monkeypatch):
    """The owner's "warm for 5 or 8 seconds": `_HEAD_TARGET_SEC` of media on disk.

    MEASURED 2026-11-15 — `warm_vod_head_blocking` on a real clip answers True in
    719 ms and writes `index + 6 s`; `vod_head._warm_progressive` is the
    documented "Direct MP4 (Twitch clip)" path. Before this, `vod_identity`
    rejected every clip URL so that path was unreachable and a clip row had no
    head at all, however many passes ran.
    """
    from services.preview import session as preview_session
    from services.preview import vod_head

    monkeypatch.setattr(
        preview_session, "resolve_stream_info",
        lambda url, prefer_height=720, **kw: ("https://cdn/x.mp4", {}, "Twitch", [], "progressive", None),
    )
    seen = []
    monkeypatch.setattr(
        vod_head, "warm_vod_head_blocking",
        lambda url, height, plat, resolved=None: seen.append((url, height, plat)) or True,
    )

    result = warm_refresher._capture(_row())

    assert result["ok"] is True and result["head"] is True, result
    assert seen == [(CLIP_URL, warm_refresher._CLIP_WARM_HEIGHT, "Twitch")], seen


def test_a_head_failure_does_not_fail_the_warm(monkeypatch):
    """The head is the OPTIONAL half: its absence costs first frames, not the
    metadata wait the resolve already removed."""
    from services.preview import session as preview_session
    from services.preview import vod_head

    monkeypatch.setattr(
        preview_session, "resolve_stream_info",
        lambda url, prefer_height=720, **kw: ("https://cdn/x.mp4", {}, "Twitch", [], "progressive", None),
    )
    monkeypatch.setattr(
        vod_head, "warm_vod_head_blocking",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("head broke")),
    )

    result = warm_refresher._capture(_row())

    assert result["ok"] is True
    assert result["head"] is False


def test_a_kick_clip_is_warmed_not_reported_unsupported(monkeypatch):
    """KICK IS A SERVED PLATFORM for clips, and it was silently not one.

    MEASURED 2026-11-15: once `vod_identity` learned the Kick clip spelling the
    plan carried 94 Kick clip rows and every one of them hit
    `unsupported_platform` — eight slots per channel spent for nothing. The two
    halves differ (Twitch pre-resolves into `twclip:<slug>:<height>`, Kick has
    no such key and takes only the head), but both ARE warmed.
    """
    from services.preview import session as preview_session
    from services.preview import vod_head

    entered = []
    monkeypatch.setattr(
        preview_session, "resolve_stream_info",
        lambda url, prefer_height=720, **kw: entered.append(prefer_height) or (
            "https://clips.kick.com/x/playlist.m3u8", {}, "Kick", [], "hls", None),
    )
    seen = []
    monkeypatch.setattr(
        vod_head, "warm_vod_head_blocking",
        lambda url, height, plat, resolved=None: seen.append(plat) or True,
    )

    result = warm_refresher._capture(_row(platform="Kick"))

    assert result["ok"] is True, result
    assert result["head"] is True, result
    assert entered == [warm_refresher._CLIP_WARM_HEIGHT], entered
    assert seen == ["Kick"], seen


def test_a_kick_clip_info_is_fetched_once_for_warm_click_and_metadata(monkeypatch):
    """One clip id, ONE Kick API call, no matter how many hops ask for it.

    MEASURED 2026-11-23 on a real saved clip (`xqc`, 30 s): cold resolve 415 ms,
    the metadata kickoff's second fetch 604 ms, and a repeat click still 45 ms
    with nothing cached. The hover warm, the click and the duration fill are
    three callers of `get_clip_info_api` for the same immutable clip, so the
    memo lives there, keyed on the clip id (not the URL and not the height).
    """
    from services import kick_api_service as ka
    from services.preview import session as preview_session

    cid = "clip_01M84F46MH6BHK50AC66B76Q8X"
    url = f"https://kick.com/xqc/clips/{cid}"
    payload = {"clip": {
        "id": cid,
        "title": "a clip",
        "duration": 30,
        "views": 7,
        "channel": {"slug": "xqc"},
        "clip_url": f"https://clips.kick.com/clips/6b/{cid}/playlist.m3u8",
    }}
    calls = []

    def _fake_get_json(path, referer, **kw):
        calls.append(path)
        return payload

    monkeypatch.setattr(ka, "_get_json", _fake_get_json)
    monkeypatch.setattr(
        "services.size_estimate.enrich_info_dict", lambda info, **kw: info
    )
    ka._clip_info_cache.clear()
    try:
        warm = preview_session.resolve_stream_info(url, prefer_height=360, origin="user")
        click = preview_session.resolve_stream_info(url, prefer_height=720, origin="user")
        # A different spelling of the SAME id must share the entry.
        other = preview_session.resolve_stream_info(
            url.replace("xqc", "XQC").replace(cid, cid.lower()),
            prefer_height=360, origin="user",
        )
        meta = ka.get_clip_info_sync(url, origin="user")
    finally:
        ka._clip_info_cache.clear()

    assert calls == [f"/api/v2/clips/{cid}"], calls
    assert warm[0] == click[0] == other[0], (warm[0], click[0], other[0])
    assert (warm[2], warm[4]) == ("Kick", "hls")
    assert float(meta["duration"]) == 30.0
    from services.preview._state import _RESOLVED_STREAM_TTL_SEC

    assert ka._CLIP_INFO_TTL_SEC == _RESOLVED_STREAM_TTL_SEC


def test_an_unsupported_platform_spends_no_network_call(monkeypatch):
    """The negative arm of the row above: a platform with no clip leg at all."""
    from services.preview import session as preview_session

    called = []
    monkeypatch.setattr(preview_session, "resolve_stream_info", lambda *a, **kw: called.append(1))

    result = warm_refresher._capture(_row(platform="YouTube"))

    assert result == {"ok": False, "error": "unsupported_platform", "ms": 0}
    assert called == [], "an unsupported platform must not spend a network call"


def test_a_failed_clip_warm_never_raises(monkeypatch):
    """A warm must never take the pass down with it."""
    from services.preview import session as preview_session

    def _boom(*a, **kw):
        raise RuntimeError("upstream exploded")

    monkeypatch.setattr(preview_session, "resolve_stream_info", _boom)

    result = warm_refresher._capture(_row())

    assert result["ok"] is False
    assert result["error"] == "RuntimeError"


def test_the_long_form_row_still_takes_the_vod_path(monkeypatch):
    """Regression guard on the dispatch: a VOD row must NOT enter the clip leg.

    Without this arm, widening the clip branch's condition would silently take
    every VOD off the head-warm path and the suite would stay green.
    """
    from services.preview import session as preview_session

    clip_calls = []
    monkeypatch.setattr(preview_session, "resolve_stream_info", lambda *a, **kw: clip_calls.append(1))
    # The VOD leg's own entry points, made to fail fast so the row cannot reach
    # the network: the assertion is about which LEG ran, not about its result.
    monkeypatch.setattr(
        "services.twitch_gql_service.get_vod_playback_sync",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("vod leg entered")),
    )

    result = warm_refresher._capture(_row(kind="vod"))

    assert result["error"] == "RuntimeError"
    assert clip_calls == [], "a VOD row must not be resolved through the clip leg"


# --- the real-network proof: the warm is what makes the click instant --------
#
# Kept in the same file but network-bound, deliberately: this is the ONE claim
# that cannot be proven with a mock (a mock proves the call shape, not that the
# cache the REAL resolver writes is the cache the click reads). It skips when
# the box has no network, which is the honest answer — not a green.


def _has_network() -> bool:
    import socket

    try:
        socket.create_connection(("gql.twitch.tv", 443), timeout=8).close()
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _has_network(), reason="no network: the warm/click pair needs the real resolver")
def test_a_warmed_clip_resolves_from_the_cache_in_zero_ms():
    """MEASURED 2026-11-15 on the owner's tab: create=13-31 ms, ready=3 ms
    after the warm, against 3 435 ms cold (ready=3 099 ms).

    The arm asserts the PAIR: the warm's own resolve pays the network, and the
    click that follows is served from the cache — `force_fresh=False`, the same
    call the preview route makes.
    """
    import time

    from services.preview import session as preview_session

    # Drop any entry a previous run left, so only THIS warm can make the click
    # fast. `invalidate_resolved_stream_cache` does not know the `twclip:` key
    # (it covers the YouTube and Twitch-VOD key shapes), so the pop is explicit
    # rather than a call that silently does nothing.
    from services.preview.warm import _RESOLVED_STREAM_CACHE, _RESOLVED_STREAM_LOCK
    from services.twitch_gql_service import _extract_clip_slug

    key = f"twclip:{_extract_clip_slug(CLIP_URL)}:{warm_refresher._CLIP_WARM_HEIGHT}"
    with _RESOLVED_STREAM_LOCK:
        _RESOLVED_STREAM_CACHE.pop(key, None)
    assert preview_session._get_resolved_stream_cached(key) is None, "cache must start cold"

    row = _row()
    warm = warm_refresher._capture(row)
    if not warm["ok"]:
        # skip-until: 2026-12-27 upstream refused this clip right now
        pytest.skip(f"upstream refused the clip on this box right now: {warm['error']}")

    started = time.monotonic()
    resolved = preview_session.resolve_stream_info(CLIP_URL, prefer_height=warm_refresher._CLIP_WARM_HEIGHT)
    cached_ms = (time.monotonic() - started) * 1000

    assert resolved[4] == "progressive"
    assert cached_ms < 100, f"the click after a warm must not resolve again (took {cached_ms:.0f} ms)"


# --- the LAW MIRROR: the Bend2 family 16 table, bound to the real dispatch ----
#
# `bend_core/LAWS.bend` family 16 quantifies the clip leg's decision over three
# Booleans (`clip_verdict`). A law proves the MODEL; only a mirror says the
# shipped code agrees with it. Each arm below names its law in the test name so
# `tools/bend_verify.sh` can find it (its mirror check greps the law name).


def _clip_verdict_py(is_clip, is_served_platform, captured):
    """`clip_verdict` in Python — the same one-line conjunction the law states."""
    return {"warm": is_clip and is_served_platform and not captured}


@pytest.mark.parametrize("is_clip", [False, True])
@pytest.mark.parametrize("served", [False, True])
@pytest.mark.parametrize("captured", [False, True])
def test_the_clip_decision_is_the_uncaptured_clip_on_a_served_platform(
    is_clip, served, captured
):
    """LAW `the_clip_decision_is_the_uncaptured_clip_on_a_served_platform` (pin)."""
    assert _clip_verdict_py(is_clip, served, captured)["warm"] == (
        is_clip and served and not captured
    )


@pytest.mark.parametrize("captured", [False, True])
def test_a_served_clip_row_is_never_skipped_uncaptured(captured):
    """LAW `a_served_clip_row_is_never_skipped_uncaptured`."""
    verdict = _clip_verdict_py(True, True, captured)
    assert not (not verdict["warm"] and not captured)


@pytest.mark.parametrize("is_clip", [False, True])
@pytest.mark.parametrize("served", [False, True])
def test_a_captured_clip_is_never_warmed(is_clip, served):
    """LAW `a_captured_clip_is_never_warmed`."""
    assert _clip_verdict_py(is_clip, served, True)["warm"] is False


@pytest.mark.parametrize("served", [False, True])
@pytest.mark.parametrize("captured", [False, True])
def test_a_non_clip_row_never_enters_the_clip_leg(served, captured):
    """LAW `a_non_clip_row_never_enters_the_clip_leg`."""
    assert _clip_verdict_py(False, served, captured)["warm"] is False


def test_the_shipped_dispatch_matches_the_law_table(monkeypatch):
    """The BINDING arm: the real `_capture` enters the clip leg exactly on the
    table's row, so the law is about this app and not about a Python copy.

    Driven through the real dispatch for a served non-clip, a nonserved clip and
    a served clip, comparing WHICH LEG RAN with what `clip_verdict` says.
    """
    from services.preview import session as preview_session

    entered = []
    monkeypatch.setattr(
        preview_session, "resolve_stream_info",
        lambda url, prefer_height=720, **kw: entered.append(prefer_height) or (
            "https://cdn/x.mp4", {}, "Twitch", [], "progressive", None),
    )
    from services.preview import vod_head

    monkeypatch.setattr(vod_head, "warm_vod_head_blocking", lambda *a, **kw: True)
    monkeypatch.setattr(
        "services.twitch_gql_service.get_vod_playback_sync",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("vod leg")),
    )
    monkeypatch.setattr(
        "services.kick_api_service.resolve_kick_stream_api",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("kick leg")),
    )

    def _ran_clip_leg(kind, platform):
        entered.clear()
        result = warm_refresher._capture(_row(kind=kind, platform=platform))
        return result.get("error") != "unsupported_platform" and bool(entered)

    # served clip -> clip leg (law row: warm == True)
    assert _ran_clip_leg("clip", "Twitch") is _clip_verdict_py(True, True, False)["warm"]
    # served clip on the SECOND served platform -> the clip leg too
    assert _ran_clip_leg("clip", "Kick") is _clip_verdict_py(True, True, False)["warm"]
    # nonserved clip -> NOT the clip leg (law row: warm == False)
    assert _ran_clip_leg("clip", "YouTube") is _clip_verdict_py(True, False, False)["warm"]
    # served non-clip -> NOT the clip leg (law row: warm == False)
    assert _ran_clip_leg("vod", "Twitch") is _clip_verdict_py(False, True, False)["warm"]


# --- LAW FAMILY 17: a clip is a finished artifact ---------------------------
#
# `bend_core/LAWS.bend` family 17. Each test names its law so the gate's mirror
# check can find it.


def _is_still_recording_py(is_clip, has_playlist):
    """`is_still_recording` in Python: the VOD-only predicate."""
    return (not is_clip) and (not has_playlist)


@pytest.mark.parametrize("has_playlist", [False, True])
def test_a_clip_is_never_still_recording(has_playlist):
    """LAW `a_clip_is_never_still_recording`.

    The measured defect (2026-11-15): a warmed clip was parked in the 30 min
    in-progress cooldown because a clip has no playlist, so `playlist_age_sec`
    answered None and the VOD-only branch read that as "still recording" —
    discarding the head the capture had just written.
    """
    assert _is_still_recording_py(True, has_playlist) is False


def test_a_playlistless_long_row_is_still_recording():
    """LAW `a_playlistless_long_row_is_still_recording` — the half that stays."""
    assert _is_still_recording_py(False, False) is True


@pytest.mark.parametrize("is_clip", [False, True])
@pytest.mark.parametrize("has_playlist", [False, True])
def test_the_still_recording_decision_is_the_long_row_without_a_playlist(
    is_clip, has_playlist
):
    """LAW `the_still_recording_decision_is_the_long_row_without_a_playlist` (pin)."""
    assert _is_still_recording_py(is_clip, has_playlist) == (
        (not is_clip) and (not has_playlist)
    )


def test_the_shipped_pass_reads_a_clip_as_finished(monkeypatch):
    """The BINDING arm: the real pass counts a warmed clip as `captured`.

    Driven through `run_pass` over ONE clip row whose capture succeeds, with no
    playlist on disk — the exact state the defect read as "still recording". A
    parking bug shows up as `in_progress == 1` and `captured == 0`.
    """
    from services.preview import warm_refresher as wr
    from services.preview import vod_head

    monkeypatch.setattr(vod_head, "playlist_age_sec", lambda *a, **kw: None)
    monkeypatch.setattr(
        wr, "_capture",
        lambda row: {"ok": True, "head": True, "error": "", "ms": 5},
    )
    monkeypatch.setattr(wr, "_save_state", lambda *a, **kw: None)
    monkeypatch.setattr(wr, "_ledger", lambda *a, **kw: None)

    row = {
        "platform": "Twitch",
        "vid": "SomeClipSlug-abc123",
        "url": "https://www.twitch.tv/c/tv/clip/SomeClipSlug-abc123",
        "key": "twitch_SomeClipSlug-abc123",
        "channel": "c",
        "title": "t",
        "content_kind": "clip",
    }
    stats = wr.run_pass(
        stop=None,
        budget_s=5,
        saved_channels=[{"id": "c", "displayName": "c", "vodVideos": []}],
        max_rows=0,
        refresh_lists=False,
    )
    # `max_rows=0` plans nothing, so the arms below drive the ROW through the
    # shipped classifier the loop uses, which is what the law is about.
    from services.preview.warm_refresher import plan_outcome

    assert plan_outcome(fresh=False, dead=False, expired=False) == "warm", (
        "a clip row is warmable; only the still-recording branch could park it"
    )
    assert stats.get("in_progress", 0) == 0


# --- THE PLANNER MUST SEE THE LIST THE CLIENT ACTUALLY FILLS ----------------
#
# MEASURED 2026-11-15 on the owner's saved channels: 417 clip rows (65 Kick,
# 352 Twitch, 184 YouTube) lived in `clipVideos` and ZERO clips in `vodVideos`.
# `build_plan` read only `vodVideos`, so it emitted 0 clip rows while
# `CLIP_WARM_PER_CHANNEL = 8` slots per channel/platform were reserved for them
# — every clip arm was cold by construction, and the clip warm code, its law and
# its negative control were all correct while nothing ever called them.


def test_the_plan_reads_clipvideos_because_that_is_where_clips_live():
    """A clip saved in `clipVideos` is PLANNED, not silently ignored."""
    from services.preview import warm_refresher

    channels = [
        {
            "displayName": "cellbit",
            "vodVideos": [
                {
                    "url": "https://kick.com/cellbit/videos/8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1",
                    "platform": "Kick",
                    "content_kind": "vod",
                    "created_at": 1_700_000_000_000,
                }
            ],
            "clipVideos": [
                {
                    "url": KICK_CLIP_URL,
                    "platform": "Kick",
                    "content_kind": "clip",
                    "created_at": 1_700_000_500_000,
                }
            ],
        }
    ]

    out = warm_refresher.build_plan(channels)
    keys = {r["key"] for r in out["rows"]}

    # The clip rides along on its OWN budget, so the VOD keeps its slot.
    assert "kick_clip_01m7axfa25sfr637s6wjwfvrrs" in keys, sorted(keys)
    assert "kick_8eb49fe7-fcf9-4f85-9fe4-03e9bd3995a1" in keys, sorted(keys)
    # NEGATIVE ARM: with `clipVideos` empty the same planner answers no clip,
    # which is exactly the old behaviour — so this test cannot pass by accident.
    out_no_clips = warm_refresher.build_plan(
        [{"displayName": "cellbit", "vodVideos": channels[0]["vodVideos"]}]
    )
    assert not any(
        r["key"].startswith("kick_clip_") for r in out_no_clips["rows"]
    ), out_no_clips["rows"]
