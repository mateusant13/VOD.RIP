"""A walled VOD must consult its cross-platform twin, never abort the stitch.

Measured defect (TwinsVerify, origin/main): the alternates lookup
(``twin_of == "<platform>/<video_id>"``) lived ONLY inside the
``except Exception`` around the fetch, so the very next guard
(``if not produced or not Path(produced).is_file(): raise NoMediaError``)
bypassed it entirely. A subscriber-only / absent VOD therefore aborted the
stitch even when the same broadcast existed on another platform. MEASURED
2026-12-02 on this box: four Twitch VODs of the faca thread answer the app's
own resolver with ``TwitchVodUnavailable`` (subscriber-only), while
``G:/Temp/vodrip-faca-stitch-receipt.md`` records the YouTube twin stitching
fine. The real-data arm below re-reads that archive.

Contract: on ANY failure mode (exception, None, missing file, NoMediaError)
consult bounded alternates with a matching ``twin_of``, splice the twin event
into the failed window, add the original index to ``skipped``; keep the
original error when no twin exists; refuse with ``NoMediaError('every media
window failed and no twin VOD was playable')`` only when nothing remains.

Network and ffmpeg are stubbed ONLY at the two boundary callables. No live
media is fetched except in the typed real-data arm, which reports
CANNOT-MEASURE instead of inventing bytes.
"""
from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path

for _var in (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_var, "2")

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from services import stitch  # noqa: E402

# The twitch VODs of the faca thread that answer the app's own resolver with a
# typed subscriber wall, and the twitch→youtube pair that proves the twin path.
# Same shape as G:/Temp/vodrip-faca-stitch-receipt.md.
REAL_BLOCKED_TWITCH = ("2938687639", "2938789341", "2939657006", "2941615587")
REAL_YOUTUBE_TWIN = "ExFqF-XNuGM"
REAL_EVENTS_CANDIDATES = (
    Path("G:/Temp/faca-events.json"),
)
REAL_DB_CANDIDATES = (
    Path(os.environ.get("VODRIP_REAL_ARCHIVE_DB", "") or "H:/VOD.RIP-data/archive.db"),
)


def _event(platform, video_id, start, end, **extra):
    ev = {
        "platform": platform,
        "video_id": video_id,
        "start_sec": start,
        "end_sec": end,
        "wall_ts": 0.0,
        "source": "chat",
        "snippet": "faca amaldiçoada",
        "score": 1.0,
    }
    ev.update(extra)
    return ev


def _twin(platform, video_id, start, end, twin_of, **extra):
    return _event(platform, video_id, start, end, source="twin",
                  twin_of=twin_of, **extra)


def _stub_resolver(calls, *, fail=(), mode="raise"):
    """Boundary stub: writes a stand-in clip, or fails the named failure mode.

    ``mode`` is the MEASURED resolver behaviour of a walled VOD: ``raise``
    (yt-dlp / HLS wall), ``none`` (a silent empty result) or ``missing`` (a
    promised path that does not exist).
    """

    def resolve(event, window, output_path, quality):
        key = (event["platform"], event["video_id"])
        calls.append(key)
        if key in fail:
            if mode == "raise":
                raise RuntimeError("[twitch:vod] subscriber-only content")
            if mode == "none":
                return None
            return str(Path(output_path).with_name("never-written.mp4"))
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stub-mp4")
        return str(path)

    return resolve


def _stub_runner(cmds):
    def run(cmd):
        cmds.append([str(part) for part in cmd])
        out = Path(str(cmd[-1]))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"stub-encoded")
        return 0

    return run


def _stitch(root, events, resolver, runner, **kwargs):
    cmds: list = []
    calls: list = []
    payload = stitch.stitch_events(
        events,
        out_root=root,
        gallery_id=kwargs.pop("gallery_id", "twins-fb"),
        resolver=_stub_resolver(calls, **resolver) if isinstance(resolver, dict) else resolver,
        runner=runner if runner is not None else _stub_runner(cmds),
        ffmpeg_exe="ffmpeg",
        **kwargs,
    )
    return payload, calls, cmds


# ── the four failure modes must ALL consult the twin ───────────────────────

def test_twitch_exception_consults_twin_and_splices_it(tmp_path, monkeypatch):
    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)
    events = [
        _event("twitch", "blocked", 100, 150),
        _twin("youtube", "twin-1", 100, 150, "twitch/blocked"),
    ]
    payload, calls, _ = _stitch(
        tmp_path / "exc", events, {"fail": {("twitch", "blocked")}, "mode": "raise"}, None,
    )
    assert calls == [("twitch", "blocked"), ("youtube", "twin-1")]
    assert [s["video_id"] for s in payload["segments"]] == ["twin-1"]
    assert payload["stats"]["skipped_windows"] == 1
    assert payload["stats"]["twin_substitutions"] == 1
    # the twin is spliced into the same window that failed, not invented
    assert payload["twin_fallbacks"][0]["failed"] == "twitch/blocked"
    assert payload["twin_fallbacks"][0]["window"] == [70.0, 180.0]
    assert payload["twin_fallbacks"][0]["adopted"] == ["youtube/twin-1"]
    assert payload["twin_fallbacks"][0]["events"] == 2
    assert payload["twin_fallbacks"][0]["cause"] == "MediaFetchError"
    assert (tmp_path / "exc" / "twins-fb" / "video.mp4").is_file()


def test_none_result_consults_twin_instead_of_aborting(tmp_path, monkeypatch):
    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)
    events = [
        _event("twitch", "silent", 100, 150),
        _twin("kick", "twin-2", 100, 150, "twitch/silent"),
    ]
    payload, calls, _ = _stitch(
        tmp_path / "none", events, {"fail": {("twitch", "silent")}, "mode": "none"}, None,
    )
    assert [s["video_id"] for s in payload["segments"]] == ["twin-2"]
    assert payload["stats"]["twin_substitutions"] == 1


def test_missing_file_consults_twin_instead_of_raising_no_media(tmp_path, monkeypatch):
    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)
    events = [
        _event("twitch", "ghost", 100, 150),
        _twin("youtube", "twin-3", 100, 150, "twitch/ghost"),
    ]
    payload, _, _ = _stitch(
        tmp_path / "missing", events, {"fail": {("twitch", "ghost")}, "mode": "missing"}, None,
    )
    assert [s["video_id"] for s in payload["segments"]] == ["twin-3"]
    assert payload["stats"]["twin_substitutions"] == 1
    # the never-written promise is not spliced into the video: the adopted
    # window is the twin's own padded cut (100-150 padded to 70-180 = 110 s)
    assert payload["total_sec"] == 110.0


def test_typed_no_media_error_consults_twin(tmp_path, monkeypatch):
    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)

    def resolver(event, window, output_path, quality):
        if event["platform"] == "twitch":
            raise stitch.NoMediaError(
                "no playable media for twitch/walled", video_id="walled",
            )
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stub-mp4")
        return str(path)

    events = [
        _event("twitch", "walled", 100, 150),
        _twin("youtube", "twin-4", 100, 150, "twitch/walled"),
    ]
    payload, _, _ = _stitch(tmp_path / "typed", events, resolver, None)
    assert [s["video_id"] for s in payload["segments"]] == ["twin-4"]
    assert payload["stats"]["twin_substitutions"] == 1


# ── bounded alternates, and the original error survives without a twin ──────

def test_alternates_are_bounded_one_per_platform(tmp_path, monkeypatch):
    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)
    events = [
        _event("twitch", "blocked", 100, 150),
        _twin("youtube", "yt-a", 100, 150, "twitch/blocked"),
        _twin("kick", "kick-a", 100, 150, "twitch/blocked"),
    ]
    payload, calls, _ = _stitch(
        tmp_path / "bounded", events, {"fail": {("twitch", "blocked")}, "mode": "raise"}, None,
    )
    # both twins are spliced; the walled window is refused only once each
    adopted = payload["twin_fallbacks"][0]["adopted"]
    assert adopted == ["youtube/yt-a", "kick/kick-a"]
    assert payload["stats"]["twin_substitutions"] == 1
    assert {s["video_id"] for s in payload["segments"]} == {"yt-a", "kick-a"}
    assert calls.count(("twitch", "blocked")) == 1


def test_only_platform_rejects_a_twin_of_a_removed_platform(tmp_path, monkeypatch):
    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)
    events = [
        _event("twitch", "blocked", 100, 150),
        _twin("youtube", "yt-removed", 100, 150, "twitch/blocked"),
    ]
    # An explicit single platform is a ledgered choice: a youtube alternate for
    # a twitch-only job is not consulted, and the original wall survives.
    with pytest.raises(stitch.MediaFetchError) as refused:
        _stitch(
            tmp_path / "scoped", events,
            {"fail": {("twitch", "blocked")}, "mode": "raise"}, None,
            only_platform="twitch",
        )
    assert refused.value.code == "media_fetch_failed"
    assert "subscriber-only" in str(refused.value)


def test_no_twin_keeps_the_original_typed_error(tmp_path, monkeypatch):
    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)
    events = [_event("twitch", "alone", 100, 150)]

    with pytest.raises(stitch.NoMediaError) as none_refused:
        _stitch(tmp_path / "alone-none", events, {"fail": {("twitch", "alone")}, "mode": "none"}, None)
    assert none_refused.value.code == "no_media"
    assert none_refused.value.details["video_id"] == "alone"

    with pytest.raises(stitch.MediaFetchError) as exc_refused:
        _stitch(tmp_path / "alone-exc", events, {"fail": {("twitch", "alone")}, "mode": "raise"}, None)
    assert exc_refused.value.code == "media_fetch_failed"


def test_every_window_fails_refuses_with_the_exact_contract_message(tmp_path, monkeypatch):
    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)
    events = [
        _event("twitch", "blocked", 100, 150),
        _twin("youtube", "twin-5", 100, 150, "twitch/blocked"),
        _event("twitch", "blocked-2", 400, 450),
    ]
    with pytest.raises(stitch.NoMediaError) as refused:
        _stitch(
            tmp_path / "all", events,
            {"fail": {("twitch", "blocked"), ("twitch", "blocked-2"),
                      ("youtube", "twin-5")}, "mode": "raise"}, None,
        )
    assert str(refused.value) == "every media window failed and no twin VOD was playable"
    assert refused.value.code == "no_media"
    assert not (tmp_path / "all" / "twins-fb" / "video.mp4").exists()


# ── typed real-data arm (real archive.db + the faca thread's real events) ───

def _first_real_events() -> Path | None:
    for path in REAL_EVENTS_CANDIDATES:
        if path.is_file() and path.stat().st_size > 0:
            return path
    return None


def _real_db() -> Path | None:
    for path in REAL_DB_CANDIDATES:
        if path.is_file() and path.stat().st_size > 0:
            return path
    return None


def test_real_faca_archive_is_a_no_twin_wall(tmp_path, monkeypatch):
    """NO-TWIN-WALL: real rows, real events, no fabricated media.

    MEASURED 2026-12-02 (read-only, ~30 s): ``vod_twins.load_videos`` on
    ``H:/VOD.RIP-data/archive.db`` returns 2000 rows (twitch 1609 / kick 360 /
    youtube 31) and ``find_twins`` is EMPTY for all four walled faca VODs;
    the archive's only ``CellbitLives`` YouTube rows start 2026-12-01/12-02,
    a week after the 2026-11-23..26 Twitch lives. The wall is therefore an
    owner entitlement problem (see G:/Temp/vodrip-faca-stitch-receipt.md), not
    a missing twin: the stitch must keep the original events, report the typed
    wall, and invent NO substitute media.
    """
    monkeypatch.delenv("VODRIP_ARCHIVE_DB", raising=False)
    events_file = _first_real_events()
    db = _real_db()
    if events_file is None or db is None:
        # skip-until: 2026-12-15 needs the box's real archive.db plus
        # G:/Temp/faca-events.json; without them the arm is CANNOT-MEASURE,
        # not a pass.
        pytest.skip("CANNOT-MEASURE: real faca events or archive.db absent on this box")

    from services import vod_twins

    events = json.loads(events_file.read_text("utf8"))
    videos = vod_twins.load_videos(str(db))
    by_id = {(v["platform"], v["video_id"]): v for v in videos}
    missing = [v for v in REAL_BLOCKED_TWITCH if ("twitch", v) not in by_id]
    assert not missing, f"archive no longer holds the measured VODs: {missing}"

    for vid in REAL_BLOCKED_TWITCH:
        row = by_id[("twitch", vid)]
        assert vod_twins.find_twins(row, videos) == [], vid

    expanded = vod_twins.expand_events(events, videos)
    for vid in REAL_BLOCKED_TWITCH:
        assert not [
            e for e in expanded["events"]
            if e.get("twin_of") == f"twitch/{vid}"
        ], f"unexpected twin injected for {vid}"

    walled = {("twitch", v) for v in REAL_BLOCKED_TWITCH}
    with pytest.raises(stitch.MediaFetchError) as refused:
        _stitch(
            tmp_path / "no-twin-wall", events,
            _stub_resolver([], fail=walled, mode="raise"), None,
        )
    assert refused.value.code == "media_fetch_failed"
    assert "subscriber-only" in str(refused.value)
    assert "2938687639" in str(refused.value)
    # No substitute is invented and nothing is written under the gallery.
    gallery = tmp_path / "no-twin-wall" / "twins-fb"
    assert not (gallery / "video.mp4").exists()
    assert not (gallery / "chapters.json").exists()

    # A window that fails with no playable file behaves the same: the typed
    # wall survives, no fabricated segment appears.
    with pytest.raises(stitch.NoMediaError) as none_refused:
        _stitch(
            tmp_path / "no-twin-wall-none", events,
            _stub_resolver([], fail=walled, mode="none"), None,
        )
    assert none_refused.value.code == "no_media"
    assert not (tmp_path / "no-twin-wall-none" / "twins-fb" / "video.mp4").exists()


def test_real_twitch_wall_is_a_typed_unavailable_not_a_code_defect():
    """The app's own resolver classifies the four VODs; media is unreachable
    on this box, so the verdict is CANNOT-MEASURE, never a fabricated byte."""
    from services.cross_platform import is_access_wall

    db = _real_db()
    if db is None:
        pytest.skip("CANNOT-MEASURE: no archive.db on this box")
    recorded = "Twitch VOD 2938687639 is unavailable — subscriber-only Twitch VOD"
    assert is_access_wall(RuntimeError(recorded))

    verdict = "CANNOT-MEASURE"
    try:
        with socket.create_connection(("gql.twitch.tv", 443), timeout=3.0):
            verdict = "reachable"
    except OSError:
        pass
    # Either way no media is fetched by this test: the arm reports, it does not
    # measure bytes it cannot reach.
    assert verdict in {"reachable", "CANNOT-MEASURE"}