"""Two cold classes the gate used to price wrong: `hls_master` and a terminal verdict.

CLASS 1 — a Kick row whose format list is EMPTY and whose media lives in the master.

MEASURED 2026-11-11 on a cold row of `tmp/cov-20261111-c.json`
(`tmp/redwatch/probe_kick_master.py`): the PRODUCTION resolver answers
`source="hls"`, `info[5] is None`, `formats 0`, `progressive 0`; the master
(1 341 B, one fetch, 0.74 s) carries FIVE `#EXT-X-STREAM-INF` rungs at 160-1080
and every one names both codecs (`CODECS="avc1…,mp4a.40.2"`); the picked 160p
media playlist ends with `#EXT-X-ENDLIST` (1 407 segments); the production
blocking warm landed `ready=true bytes=365 472 seconds=10.0 playlist_cached=true
head_mode=hls_master height=160` in 4.22 s. The gate asked that empty list "is
there a muxed tier?" and answered "no muxed tier at any height" for the row —
a statement about the instrument, not about the row.

CLASS 2 — a row the platform says is GONE.

`services.preview.upstream` persists the production verdict
(`terminal_reason`: `TwitchVodUnavailable` / `KickVideoUnavailable` /
`ytdlp_hls._youtube_fatal_extract_error`) for `UNAVAILABLE_TTL_SEC` (7 d). The
pass plans with `skip_keys` union those keys, so the row stops being resolved AND
stops spending one of the `PLAN_PER_PLATFORM` slots; the YouTube leg counts it
`upstream_unavailable` without calling the kickoff; the status route names it, so
the coverage gate counts it in its own column instead of `real miss`.

Every arm below fails on the PRE-FIX code (see the RED run quoted in
`runs/TC-20261027-preview-3s.md` §186).
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import pathlib
import time

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
GATE_PATH = BACKEND.parent / "scripts" / "measure-warm-coverage.py"

KICK_URL = "https://kick.com/jb_sniper/videos/c3ff5778-d2c2-4cc8-a512-602f12be2deb"
KICK_VID = "c3ff5778-d2c2-4cc8-a512-602f12be2deb"
OTHER_VID = "408901ab-f2d9-4755-9735-eabb07e5e992"
OTHER_URL = f"https://kick.com/jb_sniper/videos/{OTHER_VID}"
YT_VID = "Mandiocaa01"
YT_URL = f"https://www.youtube.com/watch?v={YT_VID}"


def _gate():
    """The coverage gate, loaded by path (its filename is not importable).

    `VODRIP_GATE_UNDER_TEST` points it at the PRE-CHANGE module
    (`git show HEAD:scripts/measure-warm-coverage.py`), which is how the same
    arms are watched RED without touching the tree.
    """
    path = pathlib.Path(os.environ.get("VODRIP_GATE_UNDER_TEST") or GATE_PATH)
    spec = importlib.util.spec_from_file_location("mwc_under_test", path)
    module = importlib.util.module_from_spec(spec)
    module.__dict__["__name__"] = "mwc_under_test"
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """The roots these classes write: vod_head, prog_head, upstream, pass state."""
    from services.preview import prog_head, upstream, vod_head, warm_refresher

    monkeypatch.setattr(upstream, "preview_root", lambda: tmp_path)
    monkeypatch.setattr(vod_head, "preview_root", lambda: tmp_path)
    monkeypatch.setattr(prog_head, "preview_root", lambda: tmp_path)
    monkeypatch.setattr(warm_refresher, "preview_root", lambda: tmp_path)
    vod_head.invalidate_head_index()
    prog_head.invalidate_prog_head_index()
    return tmp_path


# --- class 1: the Kick master row ------------------------------------------

def test_a_master_row_is_its_own_class_and_stays_priced(store):
    """The gate's ONE reason for a row whose muxed rungs live inside the master.

    Not an exclusion: this row is WARMABLE (the playlist half + first segments
    warm it), so a cold one is a real miss. That is the opposite of the pre-fix
    "no muxed tier at any height", which dropped the row from the denominator.
    """
    gate = _gate()

    verdict = {"source": "hls", "muxed": 0, "progressive": 0, "master": 5}
    why = gate._why_from_verdict(verdict)

    assert why.startswith("hls_master:"), why
    assert "5 rung(s) carry both codecs" in why, "the class must carry its measurement"
    assert gate.real_misses([{"why": why}]), (
        "a master row is warmable - a cold one is a REAL MISS, never an absence"
    )


def test_a_genuinely_empty_format_list_is_still_the_absence_class(store):
    """Negative control: the master class must not swallow every empty resolve."""
    gate = _gate()

    why = gate._why_from_verdict({"muxed": 0, "progressive": 0, "master": 0})

    assert why.startswith("no muxed tier"), why
    assert gate.real_misses([{"why": why}]) == [], (
        "an empty format list with NO master behind it is the recorded absence"
    )


def test_the_master_class_is_what_the_status_route_reports(store):
    """The class file `_warm_hls` writes is what `warm/status` answers."""
    from services.preview import vod_head

    before = vod_head.vod_head_status(KICK_URL, "Kick")
    assert before["ready"] is False
    assert before.get("head_mode") is None, (
        "a row that never went through the master path must stay unlabelled"
    )

    vod_head.note_hls_master_tier("Kick", KICK_VID, "https://stream.kick.com/x/master.m3u8")

    after = vod_head.vod_head_status(KICK_URL, "Kick")
    assert after["head_mode"] == "hls_master", after
    body = json.loads(vod_head._hls_master_path("Kick", KICK_VID).read_text(encoding="utf-8"))
    assert body["reason"] == "hls_master"
    assert body["master"].endswith("/master.m3u8")


def test_a_stale_master_class_is_absent_on_read_and_unlinked(store):
    """TTL ON READ, the same discipline as every other class in this tree."""
    from services.preview import vod_head

    path = vod_head._hls_master_path("Kick", KICK_VID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"ts": time.time() - vod_head._HLS_MASTER_TTL_SEC - 1,
                    "reason": "hls_master", "master": "https://x/master.m3u8"}),
        encoding="utf-8",
    )

    assert vod_head.hls_master_tier("Kick", KICK_VID) is None
    assert not path.exists(), "a stale class must be deleted, not merely ignored"
    assert vod_head.vod_head_status(KICK_URL, "Kick").get("head_mode") is None


def test_an_unrelated_kick_row_is_unchanged(store):
    """The class is per row: a second Kick row answers exactly as before."""
    from services.preview import vod_head

    vod_head.note_hls_master_tier("Kick", KICK_VID, "https://stream.kick.com/x/master.m3u8")

    assert vod_head.hls_master_tier("Kick", OTHER_VID) is None
    assert vod_head.vod_head_status(OTHER_URL, "Kick").get("head_mode") is None
    assert vod_head._hls_master_path("Kick", OTHER_VID).exists() is False


# --- class 2: a terminal verdict -------------------------------------------

def _kick_row(vid: str, url: str, key: str) -> dict:
    return {"platform": "Kick", "vid": vid, "url": url, "channel": "chan", "key": key}


def test_a_terminal_capture_is_persisted_and_a_retryable_one_is_not(store):
    from services.preview import upstream, warm_refresher

    row = _kick_row(KICK_VID, KICK_URL, f"kick_{KICK_VID}")
    assert warm_refresher._record_terminal(
        row, {"terminal": "KickVideoUnavailable: Kick video unavailable: private upstream"}
    )
    assert "private upstream" in upstream.unavailable_reason("Kick", KICK_VID)
    assert f"kick_{KICK_VID}" in upstream.unavailable_keys()

    # A GATE/TIMEOUT answer is the PLATFORM's, not the row's: nothing persisted.
    other = _kick_row(OTHER_VID, OTHER_URL, f"kick_{OTHER_VID}")
    assert not warm_refresher._record_terminal(
        other, {"terminal": "", "error": "KickGateError", "ok": False}
    )
    assert upstream.unavailable_reason("Kick", OTHER_VID) == ""
    assert f"kick_{OTHER_VID}" not in upstream.unavailable_keys()


def test_a_terminal_row_is_off_the_plan_and_frees_its_slot(store):
    """Never retried AND never stealing a slot: the 9th row takes it."""
    from services.preview import upstream, warm_refresher

    rows = [
        {
            "platform": "Kick",
            "url": f"https://kick.com/chan/videos/0000000{i}-1111-2222-3333-44444444444{i}",
            "created_at": f"2026-11-{10 - i:02d}T00:00:00Z",
            "title": f"stream {i}",
            "duration": 3600 + i,
        }
        for i in range(9)
    ]
    channels = [{"displayName": "chan", "vodVideos": rows}]
    now = time.time()

    full = warm_refresher.build_plan(channels, now=now)
    newest = full["rows"][0]
    assert len(full["rows"]) == 8, full["rows"]

    upstream.note_unavailable(newest["platform"], newest["vid"], "KickVideoUnavailable: private")
    skipped = warm_refresher.build_plan(
        channels, now=now, skip_keys=set(upstream.unavailable_keys())
    )

    planned = {r["url"] for r in skipped["rows"]}
    assert newest["url"] not in planned, "a terminal row must not be planned"
    assert len(skipped["rows"]) == 8, (
        f"the 9th row must fill the freed slot, got {len(skipped['rows'])}"
    )
    assert rows[-1]["url"] in planned, "the OUTSIDE-contract row takes the slot"


def _patch_pass_network(monkeypatch, captured):
    """The pass's TWO seams: the vod_head stat family and `_capture`."""
    from services import rate_budget
    from services.preview import vod_head as VH, warm_refresher as WR

    monkeypatch.setattr(VH, "head_age_sec", lambda p, v: 10 ** 9)
    monkeypatch.setattr(VH, "playlist_age_sec", lambda p, v: 0.0)
    monkeypatch.setattr(
        VH, "vod_head_status", lambda url, plat: {"bytes": 1000, "reason": ""}
    )

    def _capture(row):
        captured.append(row["vid"])
        if row["vid"] == KICK_VID:
            return {
                "ok": False, "error": "KickVideoUnavailable", "ms": 5,
                "terminal": "KickVideoUnavailable: Kick video unavailable: private upstream",
            }
        return {"ok": True, "error": "", "ms": 1}

    monkeypatch.setattr(WR, "_capture", _capture)
    monkeypatch.setattr(rate_budget, "in_backoff", lambda platform: False)
    monkeypatch.setattr(rate_budget, "backoff_seconds", lambda platform, src: 0.0)
    import services.user_activity as UA

    monkeypatch.setattr(UA, "wait_until_idle", lambda **kw: True)


def test_the_pass_persists_the_verdict_and_never_retries_the_row(store, monkeypatch):
    """The WIRING: `run_pass` records the verdict and plans AROUND it next tick."""
    from services.preview import upstream
    from services.preview import warm_refresher as WR

    captured: list[str] = []
    _patch_pass_network(monkeypatch, captured)
    channels = [{
        "id": "chan",
        "displayName": "chan",
        "vodVideos": [
            {"platform": "Kick", "url": KICK_URL, "created_at": "2026-11-10T00:00:00Z",
             "title": "gone", "duration": 3600},
            {"platform": "Kick", "url": OTHER_URL, "created_at": "2026-11-09T00:00:00Z",
             "title": "warm", "duration": 3600},
        ],
    }]

    first = WR.run_pass(saved_channels=channels, resolve_phase=False, budget_s=30)
    assert first["terminal"] == 1, first
    assert upstream.unavailable_reason("Kick", KICK_VID).startswith("KickVideoUnavailable"), (
        "the verdict must be persisted, not just counted"
    )
    assert set(captured) == {KICK_VID, OTHER_VID}, captured

    captured.clear()
    second = WR.run_pass(saved_channels=channels, resolve_phase=False, budget_s=30)
    assert KICK_VID not in captured, (
        f"a terminal row was re-resolved next pass: {captured}"
    )
    assert second["plan"] == 1, (
        f"the terminal row must be off the plan (and off the slot math), got {second['plan']}"
    )
    assert "kick_" + KICK_VID not in (WR.load_state().get("dead") or {}), (
        "the verdict is the 7 d fact - a 1 h dead mark would forget it"
    )


def test_a_verdict_is_dropped_when_the_warm_refutes_it(store):
    from services.preview import upstream

    upstream.note_unavailable("Kick", KICK_VID, "KickVideoUnavailable: private")
    assert upstream.unavailable_reason("Kick", KICK_VID)

    upstream.forget("Kick", KICK_VID)

    assert upstream.unavailable_reason("Kick", KICK_VID) == ""
    assert f"kick_{KICK_VID}" not in upstream.unavailable_keys()


def test_a_stale_verdict_expires_on_read(store):
    from services.preview import upstream

    path = upstream._path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"kick_" + KICK_VID: {
            "ts": time.time() - upstream.UNAVAILABLE_TTL_SEC - 1,
            "reason": "KickVideoUnavailable: private",
        }}),
        encoding="utf-8",
    )

    assert upstream.unavailable_reason("Kick", KICK_VID) == ""
    assert f"kick_{KICK_VID}" not in upstream.unavailable_keys()


def test_the_youtube_leg_never_queues_a_terminal_row(store, monkeypatch):
    """`upstream_unavailable` is an outcome: no kickoff, and the counters reconcile."""
    from services.preview import upstream, warm_refresher

    upstream.note_unavailable("YouTube", YT_VID, "RuntimeError: Join this channel ...")
    kicked: list[str] = []

    def _kick(url, prefer_height=360):
        kicked.append(url)
        return "queued"

    monkeypatch.setattr("services.yt_gate.youtube_gate_active", lambda: False)
    monkeypatch.setattr("services.preview.warm._warm_vid_dead", lambda key: False)
    monkeypatch.setattr("services.preview_service.kickoff_youtube_batch_warm", _kick)

    counts = warm_refresher.warm_youtube_rows(
        [{"platform": "YouTube", "vid": YT_VID, "url": YT_URL, "channel": "Mandiocaa"}]
    )

    assert counts["upstream_unavailable"] == 1, counts
    assert kicked == [], "a terminal row must not reach the warm chain"
    assert sum(int(counts.get(k) or 0) for k in warm_refresher._LEG_OUTCOME_KEYS) == 1, counts


def test_the_status_route_names_a_persisted_terminal_verdict(store):
    """The gate reads this name WITHOUT a resolve - that is the point of persisting."""
    from routers.preview import preview_warm_status
    from services.preview import upstream

    cold = asyncio.run(preview_warm_status(url=KICK_URL))
    assert cold.get("head_mode") is None, cold.get("head_mode")

    upstream.note_unavailable("Kick", KICK_VID, "KickVideoUnavailable: private upstream (is_private)")

    body = asyncio.run(preview_warm_status(url=KICK_URL))
    assert body["head_mode"] == "upstream_unavailable", body
    assert "private upstream" in body["unavailable_reason"]


def test_the_gate_counts_a_terminal_row_in_its_own_column(store):
    gate = _gate()

    table = [
        {"channel": "Mandiocaa", "platform": "YouTube", "url": YT_URL, "warm": False,
         "head_mode": "upstream_unavailable",
         "unavailable_reason": "RuntimeError: Join this channel to get access"},
        {"channel": "x", "platform": "Kick", "url": "k", "warm": True, "head_mode": "hls_master"},
    ]
    text, total, misses = gate.render(table)

    assert total == [1, 1], total
    assert gate.real_misses(misses) == [], "a terminal verdict is never a miss"
    assert "upstream_unavailable by class=1" in text, text
    assert "why: upstream_unavailable" in text and "Join this channel" in text
    assert "hls_master by class=1" in text, "the master class prints its own column"
    assert misses[0]["why"].startswith("upstream_unavailable:")


def test_the_gate_classifies_a_probe_failure_with_the_production_predicate(store):
    gate = _gate()

    terminal = gate._why_from_verdict(
        {"error": "RuntimeError: This video has been removed by the uploader",
         "terminal": "RuntimeError: This video has been removed by the uploader"}
    )
    gated = gate._why_from_verdict(
        {"error": "RuntimeError: YouTube preview unavailable for this video", "soft_neg": True}
    )

    assert terminal.startswith("upstream_unavailable:"), terminal
    assert gate.real_misses([{"why": terminal}]) == [], terminal
    assert gated.startswith("platform gate (retryable):"), gated
    assert gate.real_misses([{"why": gated}]) == [], (
        "a bot gate lifts on its own; it is not a defect of the leg"
    )


def test_a_row_the_apps_own_planner_collapsed_is_a_duplicate(store):
    """The twin is the proof, and the exclusion needs it."""
    gate = _gate()

    row = {"channel": "jb_sniper", "platform": "Kick", "url": KICK_URL, "warm": False,
           "head_mode": "hls_master"}
    text, total, misses = gate.render([dict(row)], {KICK_URL: "https://www.twitch.tv/videos/1"})
    assert total == [0, 0], total
    assert gate.real_misses(misses) == []
    assert "duplicate by class=1" in text and "twitch.tv/videos/1" in text

    lone_text, lone_total, lone_misses = gate.render([dict(row)])
    assert lone_total == [1, 0], lone_total
    assert len(gate.real_misses(lone_misses)) == 1, (
        "without a planned twin the same row is a real miss"
    )


# --- class 3: the archive's MENTIONS index surfacing as a VOD row ------------
#
# MEASURED 2026-11-11: the live archive holds 13 rows whose `video_id` is
# `mention-<channel>` (`kind='vod'`, `canonical_key=NULL`, title "Mentions in
# #<channel>"). `/api/channel/videos` turned them into
# `https://www.twitch.tv/videos/mention-<slug>` payload items - a row a human can
# click with no video behind it - on exactly the channels whose platform list
# answered nothing (anabiasos, harufoxy, kawahri). The planner already rejects
# them (`vod_identity` wants a numeric Twitch id); the INDEX is where they leaked.
#
# The gate is the production route's own predicate, next to the watchdog one.


def test_a_mentions_index_row_is_index_only_and_a_real_vod_is_not():
    from routers.channels import _is_index_only_video_id, _is_synthetic_video_id

    assert _is_index_only_video_id("mention-anabiasos") is True
    assert _is_index_only_video_id("2852632431") is False
    assert _is_index_only_video_id("twitch-live-anabiasos-1762870000000") is False, (
        "the watchdog class has its own predicate; the two must not collapse"
    )
    assert _is_synthetic_video_id("mention-anabiasos") is False


def test_the_planner_never_spends_a_slot_on_an_index_only_row():
    """Belt and braces: even if the index filter is bypassed, the plan is clean."""
    from services.preview import warm_refresher

    rows = [
        {
            "platform": "Twitch",
            "url": "https://www.twitch.tv/videos/mention-anabiasos",
            "created_at": "2026-11-11T23:00:00Z",
            "title": "Mentions in #anabiasos",
            "duration": 0,
        }
    ]
    rows += [
        {
            "platform": "Twitch",
            "url": f"https://www.twitch.tv/videos/285263243{i}",
            "created_at": f"2026-11-{10 - i:02d}T00:00:00Z",
            "title": f"stream {i}",
            "duration": 3600 + i,
        }
        for i in range(8)
    ]
    plan = warm_refresher.build_plan(
        [{"displayName": "anabiasos", "twitchSlug": "anabiasos", "vodVideos": rows}],
        now=time.time(),
    )
    urls = [r["url"] for r in plan["rows"]]
    assert all("mention-" not in u for u in urls), urls
    assert len(urls) == 8, f"the index row must not hold a slot, planned {len(urls)}"


# --- class 4: a deleted video whose error message is LOCALIZED ----------------
#
# MEASURED 2026-11-11 in `tmp/vodrip-devall-api.log`:
#   ytdlp:ERROR: [youtube] GrRGS8d_gPU: Este vídeo não está disponível
# after a 24.0 s four-lane race. Every fatal marker was English, so the row was
# never dead-marked: it answered `head_mode: unknown` in the warm status forever
# and every pass and every click re-burned the chain. The classifier now folds
# accents before matching, and the marker list carries the localized variants.


def test_a_deleted_video_is_fatal_in_every_locale_this_box_prints():
    from services.ytdlp_hls import _youtube_fatal_extract_error

    real = (
        'ERROR: [youtube] GrRGS8d_gPU: Este vídeo não está disponível. '
        'O proprietário pode ter removido o vídeo.'
    )
    assert _youtube_fatal_extract_error(RuntimeError(real)) is True
    assert _youtube_fatal_extract_error(Exception("Este video nao esta disponivel")) is True
    assert _youtube_fatal_extract_error(Exception("El vídeo no está disponible")) is True
    assert _youtube_fatal_extract_error(Exception("This video is not available")) is True
    assert _youtube_fatal_extract_error(Exception("Vidéo supprimée par l'utilisateur")) is False


def test_a_transient_error_is_never_fatal():
    from services.ytdlp_hls import _youtube_fatal_extract_error

    assert _youtube_fatal_extract_error(
        Exception("Read timed out after 15 s (network egress)")
    ) is False
    assert _youtube_fatal_extract_error(
        Exception("HTTP Error 429: rate limit budget exhausted")
    ) is False


def test_the_light_warm_path_persists_a_fatal_verdict(monkeypatch, tmp_path):
    """The call site, not the predicate: a fatal resolve must leave a verdict.

    MEASURED 2026-11-11: only the FULL-chain path called
    `upstream.note_unavailable`; the light/gesture path merely dead-marked for
    6 h, so a deleted row returned as "cold with no reason" on every pass and
    `/api/preview/warm/status` kept answering `head_mode: unknown`.
    """
    from services.preview import upstream, warm

    monkeypatch.setenv("VODRIP_PREVIEW_STATE_DIR", str(tmp_path))
    exc = RuntimeError(
        "ERROR: [youtube] TestVid1234: Este vídeo não está disponível"
    )

    def boom(*_a, **_kw):
        raise exc

    monkeypatch.setattr("services.preview.session.resolve_stream_info", boom)
    monkeypatch.setattr(warm, "_mark_vid_warm_dead", lambda *_a, **_kw: None)

    assert warm.warm_youtube_preview_resolve(
        "https://www.youtube.com/watch?v=TestVid1234"
    ) is False
    keys = upstream.unavailable_keys()
    assert any("TestVid1234" in k for k in keys), keys
