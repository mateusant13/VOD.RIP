#!/usr/bin/env python3
"""The warm plan's INPUT: channel VOD lists refreshed instead of trusted.

Measured defect (2026-11-09) these tests pin:
  * the plan read `settings.saved_channels[].vodVideos` — whatever the client
    last fetched — so 262 expired Twitch VODs (dated 2026-08-08 … 2026-11-04)
    occupied 34 of 300 plan rows and held a 1 h cooldown each; and `lubu` had
    170 Twitch rows / 0 Kick rows while `kick.com/lubu` answered 10 VODs.
  * a channel whose list never named a platform could never plan it.

Every arm is offline: the platform fetch is the ONE injected seam
(`_fetch_vod_list`), and the settings write is the second (`persist`).
"""
import datetime
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("VODRIP_NO_DAEMONS", "1")

from services.preview import warm_refresher as WR  # noqa: E402

DAY = 86400.0
NOW = 1_800_000_000.0  # fixed clock: every arm states its own "now"


def _kvid(n) -> str:
    """A Kick VOD id: `vod_identity` only accepts the uuid shape."""
    return f"{int(n):08x}-0000-4000-8000-{int(n):012x}"


def _row(platform, vid, days_old, duration=3600, title=None):
    """A client-shaped `vodVideos` row, dated `days_old` days before NOW."""
    created = datetime.datetime.utcfromtimestamp(NOW - days_old * DAY).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    if platform == "Twitch":
        assert str(vid).isdigit(), "a Twitch vid is numeric (vod_identity)"
        url = f"https://www.twitch.tv/videos/{vid}"
    else:
        url = f"https://kick.com/chan?video={vid}"
    return {
        "id": str(vid),
        "platform": platform,
        "title": title or f"stream {vid}",
        "duration": duration,
        "created_at": created,
        "url": url,
        "content_kind": "vod",
    }


@pytest.fixture(autouse=True)
def _scratch_state(tmp_path, monkeypatch):
    """State file goes to the test's own dir (never the owner's kd_preview)."""
    monkeypatch.setenv("VODRIP_VOD_WARM_STATE", str(tmp_path / "state.json"))


def _capture_persist():
    written = []

    def persist(channels):
        written.append(json.loads(json.dumps(channels)))

    return written, persist


# --- (a) an expired row is not planned --------------------------------------

def test_expired_row_is_not_planned():
    """A Twitch row past the 60 d retention is dropped, not warmed and retried."""
    channels = [{
        "id": "c1", "displayName": "chan",
        "vodVideos": [
            _row("Twitch", 101, days_old=5),     # playable
            _row("Twitch", 102, days_old=90),    # provably gone (measured 2026-08-08)
            _row("Twitch", 103, days_old=61),    # just past the window
        ],
    }]
    plan = WR.build_plan(channels, now=NOW)
    planned = {r["vid"] for r in plan["rows"]}
    assert planned == {"101"}, f"expired rows entered the plan: {sorted(planned)}"
    assert plan["stats"]["expired"] == 2, plan["stats"]


def test_undated_row_is_still_planned():
    """Pruning needs a DATE; a row with no date is kept (the platform answered it)."""
    row = _row("Twitch", 201, days_old=1)
    row["created_at"] = None
    plan = WR.build_plan([{"id": "c1", "vodVideos": [row]}], now=NOW)
    assert [r["vid"] for r in plan["rows"]] == ["201"]


def test_retention_window_is_per_platform():
    """90 d is inside Kick's window and outside Twitch's."""
    plan = WR.build_plan([{
        "id": "c1",
        "vodVideos": [
            _row("Kick", _kvid(301), days_old=80),
            _row("Twitch", 302, days_old=80),
        ],
    }], now=NOW)
    assert {r["vid"] for r in plan["rows"]} == {_kvid(301)}


# --- (b) a stale list is refreshed once per threshold -----------------------

def test_stale_list_refreshes_once_per_threshold():
    calls = []

    def fetch(platform, slug, limit):
        calls.append((platform, slug, limit))
        vid = (900 + len(calls)) if platform == "Twitch" else _kvid(900 + len(calls))
        return [_row(platform, vid, days_old=1)]

    channels = [{"id": "c1", "displayName": "chan", "twitchSlug": "chan",
                 "vodVideos": [_row("Twitch", 501, days_old=3)]}]
    written, persist = _capture_persist()

    first = WR.refresh_channel_lists(channels, fetch=fetch, persist=persist, now=NOW)
    assert first["fetch_calls"] == 2, first          # Twitch + Kick fallback slug
    assert first["wrote_channels"] == 1
    assert len(written) == 1
    ids = {str(r["id"]) for r in written[0][0]["vodVideos"]}
    assert ids == {"901", _kvid(902)}, (
        f"refreshed rows are not what got written: {sorted(ids)}"
    )

    # 60 s later the list is NOT stale: zero fetches, zero writes.
    second = WR.refresh_channel_lists(channels, fetch=fetch, persist=persist,
                                     now=NOW + 60)
    assert second["fetch_calls"] == 0
    assert second["skipped_fresh"] == 2
    assert len(written) == 1, "a fresh list was persisted again"

    # Past the threshold it refreshes again.
    third = WR.refresh_channel_lists(channels, fetch=fetch, persist=persist,
                                     now=NOW + WR.LIST_REFRESH_AFTER_SEC + 1)
    assert third["fetch_calls"] == 2
    assert len(written) == 2


def test_refresh_discovers_a_platform_the_list_never_had():
    """`lubu`: 170 Twitch rows, 0 Kick rows — the Kick list must be discovered."""
    calls = []

    def fetch(platform, slug, limit):
        calls.append((platform, slug))
        if platform == "Kick":
            return [_row("Kick", _kvid(700 + i), days_old=1) for i in range(3)]
        if platform == "YouTube":
            return [_ytrow("YTROW00000" + str(i), days_old=1, order=i + 1) for i in range(2)]
        return [_row("Twitch", 800 + i, days_old=1) for i in range(2)]

    channels = [{"id": "lubu", "displayName": "lubu / lubumr",
                 "twitchSlug": "lubu", "youtubeSlug": "lubumr",
                 "vodVideos": [_row("Twitch", 600 + i, days_old=2) for i in range(5)]}]
    written, persist = _capture_persist()
    # `clip_fetch` answers nothing: this arm counts VOD rows per platform, and a
    # clip is a separate row class whose own coverage is `test_warm_clip_list*`.
    # Leaving it uninjected would make the counting arms depend on clips that
    # the test never describes (and on a live network call).
    summary = WR.refresh_channel_lists(
        channels, fetch=fetch, clip_fetch=lambda p, s, n: [], persist=persist, now=NOW
    )
    # YouTube is a LIST platform too (see `_LIST_PLATFORMS`): its list was only
    # ever written by the client, which is why its coverage trailed Twitch/Kick.
    assert calls == [("Twitch", "lubu"), ("Kick", "lubu"), ("YouTube", "lubumr")], calls
    assert "lubu|Kick" in summary["refreshed"], summary

    vods = written[0][0]["vodVideos"]
    assert sum(1 for r in vods if r["platform"] == "Kick") == 3, (
        "the Kick rows the channel never had are still missing"
    )
    assert sum(1 for r in vods if r["platform"] == "YouTube") == 2, vods
    # The Twitch slice was refreshed too (it was stale as well) — and no
    # duplicate of the old rows survived.
    assert sum(1 for r in vods if r["platform"] == "Twitch") == 2, vods

    plan = WR.build_plan(written[0], now=NOW)
    per = {}
    for r in plan["rows"]:
        per[r["platform"]] = per.get(r["platform"], 0) + 1
    assert per == {"Twitch": 2, "Kick": 3}, per


# --- (c) a failed fetch touches nothing ------------------------------------

def test_failed_fetch_leaves_vod_videos_and_dead_map_untouched():
    def fetch(platform, slug, limit):
        return None  # the platform refused / timed out

    original = [_row("Twitch", 801, days_old=2)]
    channels = [{"id": "c1", "displayName": "chan", "twitchSlug": "chan",
                 "vodVideos": json.loads(json.dumps(original))}]
    written, persist = _capture_persist()

    summary = WR.refresh_channel_lists(channels, fetch=fetch, persist=persist, now=NOW)
    assert summary["fetch_calls"] == 2
    assert summary["failed"] == ["c1|Twitch", "c1|Kick"]
    assert summary["wrote_channels"] == 0
    assert written == [], "a failed fetch wrote vodVideos"
    assert channels[0]["vodVideos"] == original

    state = WR.load_state()
    assert not state.get("dead"), f"a failed LIST marked rows dead: {state.get('dead')}"
    assert state["lists"]["c1|Twitch"] == NOW, "the attempt was not stamped"


def test_empty_answer_never_overwrites_a_good_list():
    """An empty list is not a failure, and it is not a reason to delete rows."""
    def fetch(platform, slug, limit):
        return []

    channels = [{"id": "c1", "twitchSlug": "chan",
                 "vodVideos": [_row("Twitch", 901, days_old=2)]}]
    written, persist = _capture_persist()
    summary = WR.refresh_channel_lists(channels, fetch=fetch, persist=persist, now=NOW)
    assert summary["wrote_channels"] == 0
    assert written == []


# --- (d) the pass stays bounded to N channels ------------------------------

def test_pass_is_bounded_to_max_channels_and_resumes():
    fetched = []

    def fetch(platform, slug, limit):
        fetched.append(slug)
        vid = (1000 + len(fetched)) if platform == "Twitch" else _kvid(1000 + len(fetched))
        return [_row(platform, vid, days_old=1)]

    channels = [
        {"id": f"c{i}", "twitchSlug": f"slug{i}",
         "vodVideos": [_row("Twitch", 7000 + i, days_old=30)]}
        for i in range(5)
    ]
    _, persist = _capture_persist()

    first = WR.refresh_channel_lists(channels, fetch=fetch, persist=persist,
                                     max_channels=2, now=NOW)
    assert first["channels"] == 2, first
    assert len(fetched) == 4, f"bound N=2 channels fetched {len(fetched)} lists"
    assert first["skipped_bound"] == 3

    # The next tick picks up where this one stopped (oldest-list-first).
    second = WR.refresh_channel_lists(channels, fetch=fetch, persist=persist,
                                      max_channels=2, now=NOW + 60)
    assert second["channels"] == 2, second
    assert second["skipped_bound"] == 1
    third = WR.refresh_channel_lists(channels, fetch=fetch, persist=persist,
                                     max_channels=2, now=NOW + 120)
    assert third["channels"] == 1, third
    assert sorted(set(fetched)) == [f"slug{i}" for i in range(5)]


# --- the seam is the route's own service function --------------------------

def test_default_fetch_uses_the_channel_route_service_functions(monkeypatch):
    """The refresh must not grow a second fetch path: assert the default seam
    calls `kick_api_service.list_channel_videos_sync` /
    `twitch_gql_service.list_channel_videos_sync` — the two functions
    `routers/channels.py::channel_videos` calls."""
    from services import kick_api_service, twitch_gql_service

    seen = []

    def kick(url, limit, **kw):
        seen.append(("kick", url, limit))
        return [{"id": _kvid(1), "title": "t",
                 "url": f"https://kick.com/x?video={_kvid(1)}",
                 "thumbnail": "thumb", "duration": 60, "duration_string": "1m",
                 "created_at": "2026-11-01T00:00:00Z", "views": 1, "channel": "x"}]

    def twitch(login, limit, **kw):
        seen.append(("twitch", login, limit))
        return [{"id": "12345", "platform": "Twitch", "title": "t",
                 "duration": 60, "duration_string": "1m",
                 "created_at": "2026-11-01T00:00:00Z", "views": 1,
                 "thumbnail_url": "thumb", "url": "https://www.twitch.tv/videos/12345"}]

    # A pass also asks each platform for its CLIPS (`_fetch_clip_list`), so the
    # default seam now has four service functions to reach, not two. Pinning the
    # two clip ones keeps this arm offline and keeps its claim exact: the refresh
    # must reach the route's own listers and nothing else.
    def kick_clips(url, limit, **kw):
        seen.append(("kick_clips", url, limit))
        return []

    def twitch_clips(login, limit, **kw):
        seen.append(("twitch_clips", login, limit))
        return []

    monkeypatch.setattr(kick_api_service, "list_channel_videos_sync", kick)
    monkeypatch.setattr(twitch_gql_service, "list_channel_videos_sync", twitch)
    monkeypatch.setattr(kick_api_service, "list_channel_clips_sync", kick_clips)
    monkeypatch.setattr(twitch_gql_service, "list_channel_clips_sync", twitch_clips)

    written, persist = _capture_persist()
    channels = [{"id": "someone", "displayName": "someone", "kickSlug": "someone"}]
    # No `fetch=` injection: this arm exercises the DEFAULT seam, so replacing it
    # with anything but the route's own service calls turns this test RED.
    WR.refresh_channel_lists(channels, persist=persist, now=NOW)
    assert seen == [("twitch", "someone", 16),
                    ("twitch_clips", "someone", WR.CLIP_WARM_PER_CHANNEL),
                    ("kick", "https://kick.com/someone/videos", 16),
                    ("kick_clips", "https://kick.com/someone/clips",
                     WR.CLIP_WARM_PER_CHANNEL)], seen
    assert written[0][0]["vodVideos"], written
    assert len(written[0][0]["vodVideos"]) == 2, written

    kick_rows = WR._fetch_vod_list("Kick", "someone", 16)
    twitch_rows = WR._fetch_vod_list("Twitch", "someone", 16)
    assert kick_rows[0]["platform"] == "Kick" and kick_rows[0]["thumbnail_url"] == "thumb"
    assert twitch_rows[0]["platform"] == "Twitch"
    assert kick_rows[0]["content_kind"] == "vod"


def test_default_persist_writes_settings(monkeypatch):
    """Default `persist` is a settings write (the UI reads the same list)."""
    from deps import settings_mgr

    calls = []

    def fake_save(obj):
        calls.append(obj)
        return obj

    monkeypatch.setattr(settings_mgr, "save", fake_save)

    def fetch(platform, slug, limit):
        return [_row("Kick", _kvid(1301), days_old=1)]

    channels = [{"id": "p1", "displayName": "p", "kickSlug": "p", "vodVideos": []}]
    saved = list(getattr(settings_mgr.get(), "saved_channels", None) or [])
    monkeypatch.setattr(
        WR, "_settings_saved_channels",
        lambda: json.loads(json.dumps([dict(ch) for ch in channels])),
    )
    summary = WR.refresh_channel_lists(saved_channels=None, fetch=fetch, now=NOW)

    # `save` was patched above, so the real settings object was never replaced.
    assert list(getattr(settings_mgr.get(), "saved_channels", None) or []) == saved
    assert summary["persisted"] is True
    assert calls and calls[0].saved_channels[0]["vodVideos"][0]["platform"] == "Kick"


# --- the plan reaches 8 per platform when the list has 8 -------------------

def test_plan_covers_eight_per_platform_from_a_refreshed_list():
    def fetch(platform, slug, limit):
        rows = []
        for i in range(limit):
            vid = (2000 + i) if platform == "Twitch" else _kvid(2000 + i)
            rows.append(_row(platform, vid, days_old=1 + i))
        return rows

    channels = [{"id": "full", "displayName": "full",
                 "kickSlug": "full", "twitchSlug": "full", "vodVideos": []}]
    written, persist = _capture_persist()
    WR.refresh_channel_lists(channels, fetch=fetch, persist=persist, now=NOW)
    plan = WR.build_plan(written[0], now=NOW)
    per = {}
    for row in plan["rows"]:
        per[row["platform"]] = per.get(row["platform"], 0) + 1
    assert per == {"Twitch": WR.PLAN_PER_PLATFORM, "Kick": WR.PLAN_PER_PLATFORM}, per


# --- still-recording VODs: not dead, not recaptured, no planned slot -------

def test_in_progress_row_does_not_take_a_planned_slot():
    """A live channel's 8 completed VODs must be planned around the recording row."""
    rows = [_row("Twitch", 3000, days_old=0)]                 # still recording
    rows += [_row("Twitch", 3001 + i, days_old=1 + i) for i in range(9)]
    plan = WR.build_plan([{"id": "live", "vodVideos": rows}], now=NOW,
                         skip_keys={"twitch_3000"})
    vids = [r["vid"] for r in plan["rows"]]
    assert "3000" not in vids, vids
    assert len(vids) == WR.PLAN_PER_PLATFORM, vids
    assert plan["stats"]["in_progress"] == 1


def _patch_pass_network(monkeypatch, still_recording, captured):
    from services import rate_budget
    from services.preview import vod_head as VH

    monkeypatch.setattr(VH, "head_age_sec", lambda p, v: 10 ** 9)
    monkeypatch.setattr(
        VH, "playlist_age_sec",
        lambda p, v: None if v in still_recording else 0.0,
    )
    monkeypatch.setattr(VH, "vod_head_status", lambda url, plat: {"bytes": 1000})
    monkeypatch.setattr(WR, "_capture", lambda row: (
        captured.append(row["key"]) or {"ok": True, "error": "", "ms": 1}))
    monkeypatch.setattr(rate_budget, "in_backoff", lambda platform: False)
    monkeypatch.setattr(rate_budget, "backoff_seconds", lambda platform, src: 0.0)
    import services.user_activity as UA

    monkeypatch.setattr(UA, "wait_until_idle", lambda **kw: True)


def test_in_progress_capture_is_not_dead_and_is_not_recaptured(monkeypatch):
    """Head stored + playlist refused = STILL RECORDING: short cooldown, no dead."""
    live = "3100"
    rows = [_row("Twitch", live, days_old=0)]
    rows += [_row("Twitch", 3101 + i, days_old=2 + i) for i in range(3)]
    channels = [{"id": "live", "displayName": "live", "vodVideos": rows}]
    captured = []
    _patch_pass_network(monkeypatch, {live}, captured)

    first = WR.run_pass(saved_channels=channels, resolve_phase=False, budget_s=30)
    assert first["in_progress"] == 1, first
    assert first["failed"] == 0
    assert first["captured"] == 3
    state = WR.load_state()
    assert f"twitch_{live}" not in (state.get("dead") or {}), (
        f"a still-recording row was marked dead: {state.get('dead')}"
    )
    assert f"twitch_{live}" in (state.get("in_progress") or {})

    # Next tick: the row is not planned (so no slot, no capture) and the state
    # still holds it for the cooldown.
    captured.clear()
    second = WR.run_pass(saved_channels=channels, resolve_phase=False, budget_s=30)
    assert f"twitch_{live}" not in captured, "the recording row was re-captured"
    assert second["plan_in_progress"] == 1, second
    assert second["dead_skipped"] == 0

    # After the cooldown it is tried again (the stream may have ended).
    import time as _time

    state = WR.load_state()
    state["in_progress"][f"twitch_{live}"] = _time.time() - WR.IN_PROGRESS_COOLDOWN_SEC - 1
    WR._save_state({"in_progress": state["in_progress"]})
    captured.clear()
    WR.run_pass(saved_channels=channels, resolve_phase=False, budget_s=30)
    assert f"twitch_{live}" in captured, "the row was never retried after the cooldown"


def test_unchanged_platform_answer_does_not_rewrite_settings():
    """The owner's settings file is 4.81 MB: a tick that learns nothing new must
    not pay a write for it."""
    rows = [_row("Twitch", 4100 + i, days_old=1 + i) for i in range(3)]

    def fetch(platform, slug, limit):
        if platform == "Kick":
            return None
        return json.loads(json.dumps(rows))

    channels = [{"id": "same", "displayName": "same", "twitchSlug": "same",
                 "vodVideos": json.loads(json.dumps(rows))}]
    written, persist = _capture_persist()
    summary = WR.refresh_channel_lists(channels, fetch=fetch, persist=persist,
                                       force=True, now=NOW)
    assert summary["refreshed"] == ["same|Twitch"], summary
    assert summary["unchanged_channels"] == 1, summary
    assert summary["wrote_channels"] == 0
    assert written == [], "an unchanged list was written back"
    assert summary["persisted"] is False

    # A NEW row on the platform is written (the skip is not a freeze).
    def fetch_new(platform, slug, limit):
        if platform == "Kick":
            return None
        return [_row("Twitch", 4200, days_old=0)] + json.loads(json.dumps(rows))

    summary = WR.refresh_channel_lists(channels, fetch=fetch_new, persist=persist,
                                       force=True, now=NOW + 1)
    assert summary["wrote_channels"] == 1 and len(written) == 1, summary
    assert str(written[0][0]["vodVideos"][0]["id"]) == "4200", written[0][0]["vodVideos"][0]


# --- the list clock must outrun the row rotation ---------------------------

def test_list_ttl_and_bound_cycle_every_saved_channel_inside_the_ttl():
    """The plan can only be as fresh as its INPUT list.

    Measured 2026-11-10 with a 6 h TTL: stamped ages ran 2.1-5.5 h and on `xqc`
    5 of the 8 Kick rows the platform returned were not in the plan at all, so a
    click on a visible row paid the cold resolve. Two numbers have to hold
    together — a list TTL that is shorter than the head clock (the rows move
    faster than the files), and a per-pass bound big enough that every saved
    channel is revisited inside that TTL. This is the arithmetic, not a probe:
    45 saved channels were in the owner's settings when the gap was measured.
    """
    assert WR.LIST_REFRESH_AFTER_SEC < WR.HEAD_REFRESH_AFTER_SEC, (
        "the list clock must be faster than the head clock"
    )
    saved_channels_measured = 45
    # The LOOP period is not TICK_SEC: `_loop` runs a pass and THEN waits
    # TICK_SEC, and a pass may spend its whole PASS_BUDGET_SEC, so the real
    # period is TICK_SEC + PASS_BUDGET_SEC. Dividing by TICK_SEC alone asserted
    # 45 channels when the loop can only deliver ~23 (review finding 5,
    # 2026-11-10) — the test would have passed while the bound was short.
    period = WR.TICK_SEC + WR.PASS_BUDGET_SEC
    per_ttl = WR.LIST_REFRESH_MAX_PER_PASS * (WR.LIST_REFRESH_AFTER_SEC / period)
    assert per_ttl >= saved_channels_measured, (
        f"{WR.LIST_REFRESH_MAX_PER_PASS} channels per {period} s loop period covers "
        f"{per_ttl:.1f} channels inside a {WR.LIST_REFRESH_AFTER_SEC} s TTL, "
        f"short of the {saved_channels_measured} saved channels — raise "
        f"LIST_REFRESH_MAX_PER_PASS or shorten LIST_REFRESH_AFTER_SEC"
    )


# --- the view is the front door (the plan reads what the grid shows) -------

def test_a_channel_view_writes_its_own_rows_into_the_plan_input(monkeypatch):
    """`note_channel_view` is the seam that makes a row VISIBLE in the grid and
    PLANNED at the same time: it merges the page the route just served into that
    channel's `vodVideos` for that platform only, and leaves every other saved
    channel byte-identical (the plan only plans saved channels, so a write that
    dropped the other 44 would be data loss, not a refresh)."""
    other = {"id": "other", "displayName": "other", "twitchSlug": "otherch",
             "vodVideos": [_row("Twitch", 9000, days_old=1)]}
    xqc = {"id": "xqc", "displayName": "xqc", "kickSlug": "xqc",
           "vodVideos": [_row("Kick", _kvid(1), days_old=2)]}
    store = {"channels": [other, json.loads(json.dumps(xqc))]}

    monkeypatch.setattr(WR, "_settings_saved_channels",
                        lambda: store["channels"])
    monkeypatch.setattr(WR, "_save_state", lambda patch: None)
    written = []
    monkeypatch.setattr(WR, "_persist_saved_channels",
                        lambda chans: (written.append(json.loads(json.dumps(chans))),
                                       store.update(channels=chans)))

    fresh_row = _row("Kick", _kvid(2), days_old=0)
    summary = WR.note_channel_view("Kick", "XQC", [fresh_row])
    assert summary is not None and summary["wrote_channels"] == 1, summary
    assert len(written) == 1, written
    saved = written[0]
    assert [c["id"] for c in saved] == ["other", "xqc"], "a saved channel was dropped"
    assert saved[0] == other, "an unrelated channel's rows changed"
    urls = [r.get("url") for r in saved[1]["vodVideos"]]
    assert fresh_row["url"] in urls, urls
    assert len(urls) == 2, urls

    # An UNSAVED channel has no plan slot: the note is a no-op, not an insert.
    assert WR.note_channel_view("Kick", "nobody", [fresh_row]) is None
    # An empty answer never overwrites a good list.
    assert WR.note_channel_view("Kick", "xqc", []) is None


# --- the VIEW note must not stamp a platform it never asked -----------------

def test_a_scoped_note_stamps_only_its_own_platform():
    """`only_platforms` exists because the note answers `None` for the others.

    A `None` fetch is documented as "the platform FAILED", and the attempt stamp
    is written either way — so a note for Kick stamped `c1|Twitch` as freshly
    checked and the periodic pass then skipped Twitch's REAL refresh for a whole
    `LIST_REFRESH_AFTER_SEC`. Measured by review 2026-11-10 (finding 4).
    """
    channels = [{
        "id": "c1", "displayName": "chan",
        "kickSlug": "chan", "twitchSlug": "chan",
        "vodVideos": [_row("Twitch", 501, days_old=1)],
    }]
    written, persist = _capture_persist()
    summary = WR.refresh_channel_lists(
        channels,
        only_platforms=("Kick",),
        fetch=lambda p, s, limit: ([_row("Kick", _kvid(502), days_old=0)]
                                   if p == "Kick" else None),
        persist=persist, force=True, now=NOW + 1,
    )
    assert summary["fetch_calls"] == 1, summary
    assert summary["refreshed"] == ["c1|Kick"], summary
    stamped = WR.load_state().get("lists") or {}
    assert "c1|Kick" in stamped, stamped
    assert "c1|Twitch" not in stamped, (
        "the note stamped Twitch for a fetch it never made — the periodic pass "
        f"will now skip Twitch as fresh: {stamped}"
    )


# --- a discovered platform must be RENDERABLE ------------------------------

def test_a_platform_found_by_fallback_becomes_the_channels_slug():
    """Rows for a platform the channel does not declare are DEAD DATA.

    The stale scan finds a platform through `_platform_slug`'s cross-platform
    fallback and writes its rows into `vodVideos`, but the panel renders rows by
    the channel's own slugs (`App.tsx:1136`), so on `xqc` 16 Kick rows were
    saved with `kickSlug: ''` and never rendered while the warm plan warmed them
    (measured 2026-11-10). The refresh now records the slug the platform actually
    answered for — and never overwrites a slug the owner declared.
    """
    channels = [
        {"id": "c1", "displayName": "xqc", "kickSlug": "", "twitchSlug": "xqc",
         "vodVideos": [_row("Twitch", 601, days_old=1)]},
        {"id": "c2", "displayName": "declared", "kickSlug": "mine", "twitchSlug": "declared",
         "vodVideos": [_row("Twitch", 602, days_old=1)]},
    ]
    written, persist = _capture_persist()
    WR.refresh_channel_lists(
        channels,
        fetch=lambda p, s, limit: ([_row("Kick", _kvid(603), days_old=0)]
                                   if p == "Kick" else None),
        persist=persist, force=True, now=NOW + 1,
    )
    assert len(written) == 1, written
    by_id = {c["id"]: c for c in written[0]}
    assert by_id["c1"]["kickSlug"] == "xqc", (
        "the discovered Kick slug was not recorded, so its rows stay unrenderable: "
        f'{by_id["c1"].get("kickSlug")!r}'
    )
    assert by_id["c2"]["kickSlug"] == "mine", "an explicit slug must never be overwritten"


# --- an operator can repair a stale list ON DEMAND -------------------------

def test_a_forced_pass_refetches_a_list_the_ttl_would_skip():
    """`run_pass(force_lists=True)` fetches what the 1800 s TTL calls "fresh".

    Measured 2026-11-10: a hand-triggered pass (`POST /api/preview/warm/refresh`)
    answered `lists=9/18 fresh_skipped=9 wrote=0` minutes after a reload, so the
    operator entry point could not refresh the thing it exists for. `force_lists`
    is that seam, and `run_now(force=True)` is what carries it.
    """
    channels = [{
        "id": "c1", "displayName": "chan", "kickSlug": "", "twitchSlug": "chan",
        "vodVideos": [_row("Twitch", 701, days_old=1)],
    }]
    calls: list = []

    def listener(platform, slug, limit):
        calls.append((platform, slug))
        return None

    written, persist = _capture_persist()
    # First pass inside the TTL: the list is fresh, so nothing is fetched.
    WR.refresh_channel_lists(channels, fetch=listener, persist=persist, force=False, now=NOW)
    after_first = len(calls)
    # A forced pass must fetch anyway.
    WR.refresh_channel_lists(channels, fetch=listener, persist=persist, force=True, now=NOW + 60)
    assert len(calls) > after_first, (
        "a forced refresh fetched nothing, so an operator has no way to repair a "
        f"stale list before the TTL expires (calls: {calls})"
    )


def test_a_forced_pass_is_not_bound_to_the_periodic_cap():
    """`?force=1` must repair EVERY list, not the next 20-channel slice.

    Measured 2026-11-10: the forced pass answered `list_bound=20` and left the
    other 25 channels untouched, so reaching channel 41 took three fires. The
    bound exists to keep a PERIODIC tick inside its 420 s budget; an operator who
    asks for a repair is asking for all of it.
    """
    channels = [
        {"id": f"c{i}", "displayName": f"chan{i}", "kickSlug": "", "twitchSlug": f"chan{i}",
         "vodVideos": []}
        for i in range(WR.LIST_REFRESH_MAX_PER_PASS + 6)
    ]
    calls: list = []
    written, persist = _capture_persist()
    WR.refresh_channel_lists(
        channels,
        fetch=lambda p, s, limit: (calls.append((p, s)) or None),
        persist=persist, force=True, now=NOW,
    )
    touched = {slug for _p, slug in calls}
    assert len(touched) == len(channels), (
        f"a forced pass skipped {len(channels) - len(touched)} channel(s) behind the "
        f"periodic cap of {WR.LIST_REFRESH_MAX_PER_PASS}: touched {len(touched)}"
    )


def test_a_queued_forced_pass_is_not_dropped(monkeypatch):
    """`{"queued": true}` must mean the pass RUNS, not that it was discarded.

    `run_pass` takes the pass lock non-blockingly, so a call queued while the
    periodic tick was mid-flight returned immediately and the operator's
    `?force=1` did nothing. Measured 2026-11-10 11:15Z: the forced pass answered
    `lists=0/0` because it never ran.
    """
    import threading
    import time as _time

    WR._pass_lock.acquire()
    seen: list = []
    monkeypatch.setattr(WR, "run_pass", lambda **kw: seen.append(kw) or {"ran": True})
    try:
        WR.run_now(force=True)
        _time.sleep(0.3)
        assert seen == [], "the queued pass ran while another pass held the lock"
    finally:
        WR._pass_lock.release()
    deadline = _time.monotonic() + 5.0
    while _time.monotonic() < deadline and not seen:
        _time.sleep(0.1)
    assert seen and seen[0].get("force_lists") is True, (
        f"the queued forced pass was dropped instead of running: {seen}"
    )


# --- (h) YouTube is a LIST platform, not an invisible one --------------------

def _ytrow(vid: str, *, days_old=None, order=None):
    """A client-shaped YouTube row. `days_old=None` means yt-dlp dated it not at
    all, which is the normal case on a fresh upload (measured 2026-11-10: 7 of 8
    live rows on `NecrosOW` came back with no `created_at`)."""
    row = {
        "id": vid,
        "platform": "YouTube",
        "title": f"video {vid}",
        "duration": 600,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "content_kind": "video",
    }
    if days_old is not None:
        row["created_at"] = datetime.datetime.utcfromtimestamp(
            NOW - days_old * DAY
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
    if order is not None:
        row["_list_order"] = order
    return row


def test_a_youtube_list_is_refreshed_like_the_other_platforms():
    """MEASURED 2026-11-10: with YouTube outside the list-refresh platforms, a
    YouTube list was only ever written by the CLIENT, so the warm leg planned a
    snapshot that could not hold a video published since. On `NecrosOW` the newest
    row (published 2026-11-10T05:00) was absent from the saved list while
    `/api/channel/videos` served it: a row a viewer can click and the leg can never
    plan. YouTube read 43.7 % ready against Twitch's 89.1 % on the same channels."""
    chan = {"id": "necros", "displayName": "NecrosOW", "youtubeSlug": "NecrosOW",
            "vodVideos": [_ytrow("OLDROW00001", days_old=30)]}
    other = {"id": "other", "displayName": "other", "twitchSlug": "otherch",
             "vodVideos": [_row("Twitch", 9000, days_old=1)]}
    seen: list = []
    fetched: list = []

    def fetch(plat, slug, limit):
        fetched.append((plat, slug, limit))
        if plat != "YouTube":
            return None
        return [_ytrow("NEWROW00001", days_old=0, order=1),
                _ytrow("NEWROW00002", days_old=1, order=2)]

    summary = WR.refresh_channel_lists(
        [chan, other], fetch=fetch, persist=lambda chans: seen.append(chans),
        max_channels=1, force=True, now=NOW,
    )
    assert ("YouTube", "NecrosOW", WR.LIST_REFRESH_FETCH_LIMIT) in fetched, fetched
    assert summary["wrote_channels"] == 1, summary
    saved = seen[0]
    assert [c["id"] for c in saved] == ["necros", "other"], "a saved channel was dropped"
    assert saved[1] == other, "an unrelated channel's rows changed"
    heads = [r.get("url") for r in saved[0]["vodVideos"]]
    assert heads[:2] == ["https://www.youtube.com/watch?v=NEWROW00001",
                         "https://www.youtube.com/watch?v=NEWROW00002"], heads
    # A YouTube answer ADDS; it must not delete a row the plan may still hold.
    # Measured 2026-11-10 on a rate-limited forced pass: replace semantics cost
    # the plan 26 of its 38 contract rows.
    assert "https://www.youtube.com/watch?v=OLDROW00001" in heads, heads
    assert [r.get("_list_order") for r in saved[0]["vodVideos"]] == [1, 2, 3], (
        "the fresh answer owns 1..N and the carried rows rank after it"
    )


def test_a_planned_youtube_row_is_ranked_by_platform_order_not_date():
    """`_list_order` is the only ranking that survives an undated row, and an
    undated row is what a fresh upload looks like. A `created_at` sort sinks it to
    the bottom of the channel's list, i.e. the plan stores it and never warms it."""
    rows = [_ytrow(f"OLD{index:08d}", days_old=10 + index, order=index + 2)
            for index in range(8)]
    rows.append(_ytrow("NEWEST00001", days_old=None, order=1))
    chan = {"id": "necros", "displayName": "NecrosOW", "youtubeSlug": "NecrosOW",
            "vodVideos": rows}
    plan = WR.plan_youtube_rows([chan], max_rows=8)
    urls = [r["url"] for r in plan]
    assert urls[0] == "https://www.youtube.com/watch?v=NEWEST00001", urls
    assert "https://www.youtube.com/watch?v=OLD00000007" not in urls, urls


def test_youtube_list_fetches_are_budgeted_per_pass():
    """The YouTube list limiter is GLOBAL and shared with the click path.

    MEASURED 2026-11-10 on a forced pass over 45 channels: 15 YouTube channels x
    2 tabs exhausted the budget, 20 of 103 fetches answered `rate limit budget
    still exhausted after waiting 4s`, 1 channel was written, and the plan's
    overlap with the owner's contract FELL from 38 to 12 of 103 rows. The list
    refresh must spend a slice per pass and let the 30 min TTL carry the rest.
    """
    channels = [
        {"id": f"c{i}", "displayName": f"c{i}", "youtubeSlug": f"yt{i}",
         "vodVideos": [_ytrow(f"ROW{i:08d}", days_old=30)]}
        for i in range(10)
    ]
    fetched = []

    def fetch(plat, slug, limit):
        fetched.append((plat, slug))
        if plat == "YouTube":
            return [_ytrow("NEW" + slug.replace("yt", "").zfill(8), days_old=0, order=1)]
        return None

    summary = WR.refresh_channel_lists(
        channels, fetch=fetch, persist=lambda chans: None, force=True, now=NOW,
    )
    yt_calls = [c for c in fetched if c[0] == "YouTube"]
    assert len(yt_calls) == WR.YOUTUBE_LIST_REFRESH_MAX_PER_PASS, yt_calls
    # The channels left out are DEFERRED, not silently dropped: the scan is
    # oldest-first so they are first in line on the next tick.
    assert summary["skipped_bound"] >= 10 - WR.YOUTUBE_LIST_REFRESH_MAX_PER_PASS, summary


def test_the_youtube_list_is_ranked_the_way_the_grid_ranks_it(monkeypatch):
    """MEASURED 2026-11-10 on `gaveta`: the warm leg's top 8 and the grid's top 8
    shared ZERO ids.

    The leg fetched both tabs with `enrich=False` (no upload dates at all) and
    merged them seeding `/streams` first, so its "rank 1..8" was the channel's 8
    old recorded broadcasts. `GET /api/channel/videos` enriches and sorts by
    date, so the person clicking saw the 8 newest VIDEOS. The leg warmed rows
    nobody sees while the rows on screen stayed cold.

    The control at the end rebuilds the pre-fix merge over the same data: same
    rows, different first pick, so the assertion is about the RANKING and not
    about the fixture.
    """
    from services import youtube_service

    streams = [
        {"id": f"STREAM{index:06d}", "platform": "YouTube", "title": "old broadcast",
         "content_kind": "stream",
         "url": f"https://www.youtube.com/watch?v=STREAM{index:06d}",
         "created_at": datetime.datetime.utcfromtimestamp(
             NOW - (40 + index) * DAY).strftime("%Y-%m-%dT%H:%M:%SZ")}
        for index in range(8)
    ]
    videos = [
        {"id": f"VIDEO{index:06d}", "platform": "YouTube", "title": "new upload",
         "content_kind": "video",
         "url": f"https://www.youtube.com/watch?v=VIDEO{index:06d}",
         "created_at": datetime.datetime.utcfromtimestamp(
             NOW - index * DAY).strftime("%Y-%m-%dT%H:%M:%SZ")}
        for index in range(3)
    ] + [
        # The normal fresh upload: no date at all.
        {"id": f"UNDATED{index:04d}", "platform": "YouTube", "title": "fresh",
         "content_kind": "video",
         "url": f"https://www.youtube.com/watch?v=UNDATED{index:04d}"}
        for index in range(5)
    ]

    def fake_list(ref, limit, *, playlist="videos", enrich=False, **kwargs):
        assert enrich is True, "the leg must enrich: a date-less list cannot rank"
        return list(streams if playlist == "streams" else videos)

    monkeypatch.setattr(
        youtube_service, "list_channel_videos_sync", fake_list, raising=True
    )

    rows = WR._fetch_vod_list("YouTube", "gaveta", 8)
    assert rows, "the list answered and the leg returned nothing"
    ids = [r["id"] for r in rows]
    # 1 = newest, and the newest row is a VIDEO, not a 40-day-old broadcast.
    assert ids[0] == "VIDEO000000", ids
    assert [r["_list_order"] for r in rows] == list(range(1, len(rows) + 1)), ids
    # The dated newest uploads outrank every old broadcast.
    assert ids.index("VIDEO000002") < ids.index("STREAM000000"), ids
    # And the top 8 is the grid's top 8: three dated uploads, then no broadcasts
    # before the undated uploads they tie with.
    assert not any(i.startswith("STREAM") for i in ids[:3]), ids

    # CONTROL: the pre-fix merge over the SAME rows picks a broadcast first.
    by_id = {str(v.get("id") or ""): v for v in streams}
    for v in videos:
        by_id.setdefault(str(v.get("id") or ""), v)
    old_first = next(iter(by_id.values()))["id"]
    assert old_first.startswith("STREAM"), (
        "the control must reproduce the defect: streams seeded first, no sort"
    )
    assert old_first != ids[0], "the ranking change did not move the first pick"
