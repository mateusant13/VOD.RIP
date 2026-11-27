"""Moment detection must report audience events, not mechanical slices.

Every arm below is written so that it FAILS if the rule it names is removed —
the mutation named in each docstring was run against the module and observed
red. The two defects these guard were both measured on the real
`twitch-live-cellbit-1795289737000` broadcast (11.2 h, 112 825 chat rows):

1. A whole-broadcast z-score put 43 % of the bins above the growth floor, so
   the detector tiled the VOD in 30-minute blocks and "moment" meant "any
   time". Hence: the curve is a LOCAL surprise, smoothed over seconds, and the
   thresholds are percentiles of the broadcast's own distribution.
2. Spans only grew forward from a seed, so every moment began at its own
   loudest second and the first part of the event was cut off.
"""
import json
import logging

import pytest

from models.schemas import AppSettings
from services import moments

_REAL_SETTINGS_LOOKUP = moments._settings_tuning  # captured before the autouse stub


def _chat(seconds, per_sec, text="oi tudo bem", emotes=""):
    out = []
    for s in range(seconds):
        for _ in range(per_sec):
            out.append({"offset_sec": float(s), "text": text, "emotes": emotes})
    return out


@pytest.fixture(autouse=True)
def _no_owner_settings(monkeypatch):
    """These arms were written against the module constants: the owner's
    settings.json must not silently change their fixture."""
    monkeypatch.setattr(moments, "_settings_tuning", lambda: {})
    monkeypatch.setattr(moments, "_channel_settings_tuning", lambda p, c: {})


def _uneven_storms():
    """The overlap fixture with a spread of amplitudes and distinct words.

    Equal storms all land on the same quantile, so Z_HIGH_PCT cannot move the
    span count; a real settings change must be visible in the detector output.
    """
    msgs = _chat(3600, 2)
    words = (
        "baleia encalhada voltou", "girafa esvoacou", "tromba gigante surgiu",
        "meteoro incandescente caiu", "cachorro falante respondeu",
        "cometa sufocou plateia",
    )
    for k, base in enumerate((200, 800, 1400, 2000, 2600, 3200)):
        for sec in range(base, base + 20):
            for _ in range(3 + k):
                msgs.append({
                    "offset_sec": float(sec),
                    "text": words[k],
                    "emotes": json.dumps([{"name": "pepePanic"}]),
                })
    return msgs


def test_flat_filler_is_not_a_moment():
    """Mutation: remove the filler filter; a 10 min uniform chat then reports a
    moment because it is 'louder than nothing'."""
    assert moments.detect_from_rows(_chat(600, 1), [], [], [], 600.0) == []


def test_a_real_broadcast_yields_minute_scale_moments():
    """The defect this names, measured on 2026-11-27: the pre-fix detector
    returned ONE moment spanning 39 784 s of an 11.2 h cellbit broadcast — the
    whole stream — plus a 505 s tail. A "moment" that covers the broadcast is
    the report inverted, so this arm refuses any span at the width cap and any
    median span longer than 15 minutes.

    It runs against the real archive and skips when the chat is not present on
    this box, because the claim is about real audience behaviour, not a
    synthetic curve (a synthetic uniform chat cannot distinguish the pre-fix
    implementation — verified by mutation, it returned no spans either way).
    """
    from services import archive_db as db

    vid = "twitch-live-cellbit-1795289737000"
    try:
        rows = db.query(
            "SELECT COUNT(*) FROM messages WHERE platform = ? AND video_id = ?",
            ("twitch", vid),
        )
    except Exception:  # no archive on this box
        import pytest

        # skip-until: 2026-12-15 needs the owner's archive DB on the data volume with chat rows for the captured broadcast
        pytest.skip("no archive DB on this box")
    if not rows or not rows[0][0]:
        import pytest

        # skip-until: 2026-12-15 needs a box that captured twitch-live-cellbit-1795289737000 (112k chat rows)
        pytest.skip(f"no chat rows for {vid} on this box")
    result = moments.detect("twitch", vid)
    spans = result["moments"]
    assert spans, "a broadcast with 112 000 messages must produce at least one moment"
    widths = sorted(m["duration_sec"] for m in spans)
    assert widths[-1] <= moments.MAX_SPAN_SEC, widths[-1]
    assert widths[len(widths) // 2] <= 900.0, widths[len(widths) // 2]


def test_a_clip_alone_is_a_prior_not_a_moment():
    """Mutation: put "clip" back in the standalone-reason set; one clip with no
    audience signal then fabricates a 20 s moment."""
    assert moments.detect_from_rows([], [], [], [{"offset_sec": 300.0}], 600.0) == []


def test_a_clip_inside_a_real_reaction_raises_the_score():
    """Mutation: set the clip weight to 0; the two scores become equal."""
    msgs = _chat(600, 1)
    for s in range(300, 340):
        for _ in range(20):
            msgs.append({"offset_sec": float(s), "text": "CARALHO QUE MEDO", "emotes": ""})
    without = moments.detect_from_rows(msgs, [], [], [], 600.0)
    with_clip = moments.detect_from_rows(msgs, [], [], [{"offset_sec": 320.0}], 600.0)
    assert without, "the reaction itself must be a moment"
    assert with_clip, "a clip inside a real reaction must keep it a moment"
    # The clip bin belongs to the same span, so the boosted span is identified
    # by the clip in its evidence rather than by a second span.
    boosted = [m for m in with_clip if m.evidence.get("clips")]
    assert boosted, [m.evidence for m in with_clip]
    assert max(m.score for m in with_clip) > max(m.score for m in without)


def test_span_covers_the_storm_instead_of_starting_at_its_peak():
    """Mutation: delete the backward-growth loop; the span starts at the peak
    (measured 210 s for a storm at 200 s) and loses its first third."""
    msgs = _chat(600, 2)
    for s in range(200, 240):
        for _ in range(25):
            msgs.append(
                {"offset_sec": float(s), "text": "CARALHO QUE MEDO",
                 "emotes": json.dumps([{"name": "pepePanic"}])}
            )
    spans = moments.detect_from_rows(
        msgs, [], [{"start_sec": 200.0, "end_sec": 240.0, "score": 0.9}], [], 600.0
    )
    assert spans, "a 40 s storm must be a moment"
    top = max(spans, key=lambda s: s.score)
    covered = min(top.end_sec, 240.0) - max(top.start_sec, 200.0)
    assert covered >= 32.0, (top.start_sec, top.end_sec, covered)
    assert "burst" in top.reasons, top.reasons


def test_a_thread_opened_at_hour_one_and_paid_off_at_hour_seven_is_one_span():
    """Mutation: delete the continuity merge; the same rare words at hour 1 and
    hour 7 come back as two spans."""
    dur = 8 * 3600.0
    msgs = [{"offset_sec": float(s), "text": "normal", "emotes": ""} for s in range(60)]
    for base in (3600.0, 7 * 3600.0):
        for s in range(int(base), int(base) + 40):
            for _ in range(20):
                msgs.append(
                    {"offset_sec": float(s), "text": "a baleia encalhada voltou", "emotes": ""}
                )
    spans = moments.detect_from_rows(msgs, [], [], [], dur)
    assert any(m.end_sec - m.start_sec > 3600 for m in spans), [
        (m.start_sec, m.end_sec) for m in spans
    ]


def test_spans_never_overlap_and_respect_the_width_cap():
    """Mutation: remove the `covered_until` clamp; backward growth makes each
    new span start before the previous one ended."""
    msgs = _chat(3600, 2)
    for base in range(0, 3600, 180):
        for s in range(base, base + 30):
            for _ in range(15):
                msgs.append(
                    {"offset_sec": float(s), "text": "CARALHO AAAAA QUE MEDO",
                     "emotes": json.dumps([{"name": "pepePanic"}])}
                )
    spans = moments.detect_from_rows(msgs, [], [], [], 3600.0)
    assert len(spans) > 1, "the fixture must produce more than one span"
    for a, b in zip(spans, spans[1:]):
        assert b.start_sec >= a.end_sec, (a.start_sec, a.end_sec, b.start_sec, b.end_sec)
    for s in spans:
        assert s.end_sec - s.start_sec <= moments.MAX_SPAN_SEC, (s.start_sec, s.end_sec)


def test_no_settings_uses_today_constants_exactly():
    assert moments.resolve_tunables() == {
        "local_window_sec": 300.0,
        "smooth_bins": 10,
        "surprise_floor": 1.5,
        "z_high_pct": 0.97,
        "z_low_pct": 0.85,
        "bridge_bins": 120,
        "min_span_sec": 20.0,
        "max_span_sec": 1800.0,
        "weight_norm_msg": 0.6,
        "weight_msg": 1.0,
        "weight_shout": 0.8,
        "weight_prof": 0.6,
        "weight_fear": 0.7,
        "weight_novelty": 0.9,
        "weight_clip": 1.4,
        "weight_acoustic": 0.7,
    }
    assert (
        moments.LOCAL_WINDOW_SEC, moments.SMOOTH_BINS, moments.SURPRISE_FLOOR,
        moments.Z_HIGH_PCT, moments.Z_LOW_PCT, moments.BRIDGE_BINS,
        moments.MIN_SPAN_SEC, moments.MAX_SPAN_SEC,
    ) == (300.0, 10, 1.5, 0.97, 0.85, 120, 20.0, 1800.0)


def test_settings_high_pct_changes_detector_span_count(monkeypatch):
    msgs = _uneven_storms()
    baseline = moments.detect_from_rows(msgs, [], [], [], 3600.0)
    assert len(baseline) == 6, [(s.start_sec, s.end_sec) for s in baseline]
    # Real AppSettings field, real detector: only the settings lookup is a leaf
    # stub, so the count can change for no reason other than the new value.
    settings = AppSettings(moments_tuning={"z_high_pct": 0.99})
    monkeypatch.setattr(moments, "_settings_tuning", lambda: settings.moments_tuning)
    tuned = moments.detect_from_rows(msgs, [], [], [], 3600.0)
    # 4, not 3: the evidence rule keeps the one storm that sits just under the
    # stricter floor while carrying caps + profanity + fear + novelty.
    assert len(tuned) == 4, [(s.start_sec, s.end_sec) for s in tuned]
    assert len(tuned) < len(baseline)


@pytest.mark.parametrize("bad", [0, float("nan"), "0.9", True, 1.5])
def test_invalid_high_pct_falls_back_and_still_detects(monkeypatch, bad):
    monkeypatch.setattr(moments, "_settings_tuning", lambda: {"z_high_pct": bad})
    assert moments.resolve_tunables()["z_high_pct"] == moments.Z_HIGH_PCT
    spans = moments.detect_from_rows(_uneven_storms(), [], [], [], 3600.0)
    assert len(spans) == 6, [(s.start_sec, s.end_sec) for s in spans]


def test_bad_value_logs_once(monkeypatch, caplog):
    moments._tuning_warned.clear()
    monkeypatch.setattr(moments, "_settings_tuning", lambda: {"z_high_pct": "not-a-number"})
    with caplog.at_level(logging.WARNING, logger=moments.logger.name):
        assert moments.resolve_tunables()["z_high_pct"] == 0.97
        assert moments.resolve_tunables()["z_high_pct"] == 0.97
    assert len([r for r in caplog.records if "z_high_pct" in r.message]) == 1


def test_settings_json_roundtrip_drives_the_detector(monkeypatch, tmp_path):
    """Real SettingsManager -> settings.json -> real detector, no HTTP.

    The HTTP route has no per-request options today, so the settings file is
    the only path a change can take; this arm exercises that whole path.
    """
    import deps
    from services.settings import SettingsManager

    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path))
    mgr = SettingsManager()
    mgr._ffmpeg_probe_failed = True  # no PATH/WinGet walk in this test
    mgr.save(AppSettings(moments_tuning={"z_high_pct": 0.99}))
    payload = mgr._settings_file.read_text(encoding="utf-8")
    assert "moments_tuning" in payload, (mgr._settings_file, payload[:200])
    monkeypatch.setattr(deps, "settings_mgr", mgr)
    monkeypatch.setattr(moments, "_settings_tuning", _REAL_SETTINGS_LOOKUP)
    spans = moments.detect_from_rows(_uneven_storms(), [], [], [], 3600.0)
    # 4, not 3: the evidence rule keeps the one storm that sits just under the
    # stricter floor while carrying caps + profanity + fear + novelty.
    assert len(spans) == 4, [(s.start_sec, s.end_sec) for s in spans]


def test_every_span_has_a_short_title_starting_at_its_clock():
    """Mutation: pin `_span_title` to \"\" — the first row of this arm fails."""
    spans = moments.detect_from_rows(_uneven_storms(), [], [], [], 3600.0)
    assert len(spans) == 6, [(s.start_sec, s.end_sec) for s in spans]
    for span in spans:
        row = span.as_dict()
        title = row["title"]
        secs = int(span.start_sec)
        prefix = f"{secs // 60}:{secs % 60:02d} "
        assert title, row
        assert len(title) <= 60, title
        assert title.startswith(prefix), (prefix, title)


def test_continuity_points_at_the_next_span_through_a_shared_rare_token():
    """Two beats of the same thread share ONE rare token, so they stay two
    spans (the merge needs two) but the first must visibly lead to the next."""
    msgs = _chat(1200, 2)
    for base, text in ((200, "baleia encalhada voltou"), (800, "baleia esvoacou")):
        for sec in range(base, base + 40):
            for _ in range(20):
                msgs.append({"offset_sec": float(sec), "text": text, "emotes": ""})
    spans = moments.detect_from_rows(msgs, [], [], [], 1200.0)
    assert len(spans) >= 2, [(s.start_sec, s.end_sec) for s in spans]
    assert "baleia" in spans[0].evidence["distinctive_tokens"], spans[0].evidence
    assert "baleia" in spans[1].evidence["distinctive_tokens"], spans[1].evidence
    rows = [s.as_dict() for s in spans]
    assert rows[0]["continuity"] >= 1 and rows[0]["continues"] is True, rows[0]
    assert rows[-1]["continuity"] == 0 and rows[-1]["continues"] is False, rows[-1]


def test_title_falls_back_to_the_acoustic_event_label():
    """When chat carries no rare word, the PANNs label already in the archive
    names the moment instead of a bare reason list."""
    msgs = _chat(600, 1, text="oi")
    events = [
        {"start_sec": float(sec), "end_sec": float(sec + 1),
         "event": "Laughter", "score": 0.9}
        for sec in range(200, 240)
    ]
    spans = moments.detect_from_rows(msgs, [], events, [], 600.0)
    assert spans, "an acoustic run above the baseline must be a moment"
    assert any("Laughter" in s.as_dict()["title"] for s in spans), [
        s.as_dict()["title"] for s in spans
    ]
def _scratch_archive(path):
    """A real archive schema in a fresh file, no global DB rebinding."""
    import sqlite3
    from services import archive_db as db

    conn = sqlite3.connect(str(path))
    conn.executescript(db.SCHEMA)
    return conn


def _seed_chat(conn, streams):
    stamp = "2026-01-01T00:00:00"
    for vid, rate, seconds in streams:
        conn.execute(
            "INSERT INTO videos (platform, video_id, channel, title, created_at, updated_at, duration_sec) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("twitch", vid, "cellbit", "stream", stamp, stamp, float(seconds)),
        )
        for sec in range(seconds):
            for i in range(rate):
                conn.execute(
                    "INSERT INTO messages (platform, video_id, offset_sec, username, text) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("twitch", vid, float(sec), f"u{i}", f"oi {sec} {i}"),
                )
    conn.commit()


def _calibrate_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import settings as settings_router

    app = FastAPI()
    app.include_router(settings_router.router)
    return TestClient(app)


def test_defaults_level_when_neither_settings_map_has_a_value():
    cfg = moments.resolve_tunables(platform="twitch", channel="cellbit")
    assert cfg["z_high_pct"] == moments.Z_HIGH_PCT
    assert cfg["z_low_pct"] == moments.Z_LOW_PCT


def test_global_map_overrides_defaults_in_the_real_detector(monkeypatch):
    monkeypatch.setattr(moments, "_settings_tuning", lambda: {"z_high_pct": 0.99})
    cfg = moments.resolve_tunables(platform="twitch", channel="cellbit")
    assert cfg["z_high_pct"] == 0.99
    spans = moments.detect_from_rows(
        _uneven_storms(), [], [], [], 3600.0, platform="twitch", channel="cellbit"
    )
    # 4, not 3: the evidence rule keeps the one storm that sits just under the
    # stricter floor while carrying caps + profanity + fear + novelty.
    assert len(spans) == 4, [(s.start_sec, s.end_sec) for s in spans]


def test_channel_map_overrides_global_map_in_the_real_detector(monkeypatch):
    monkeypatch.setattr(moments, "_settings_tuning", lambda: {"z_high_pct": 0.99})
    monkeypatch.setattr(
        moments, "_channel_settings_tuning", lambda p, c: {"z_high_pct": 0.92}
    )
    cfg = moments.resolve_tunables(platform="twitch", channel="cellbit")
    assert cfg["z_high_pct"] == 0.92
    spans = moments.detect_from_rows(
        _uneven_storms(), [], [], [], 3600.0, platform="twitch", channel="cellbit"
    )
    assert len(spans) > 3, [(s.start_sec, s.end_sec) for s in spans]


def test_invalid_channel_value_falls_back_to_the_global_value(monkeypatch):
    monkeypatch.setattr(moments, "_settings_tuning", lambda: {"z_high_pct": 0.99})
    monkeypatch.setattr(
        moments, "_channel_settings_tuning", lambda p, c: {"z_high_pct": "0.5"}
    )
    cfg = moments.resolve_tunables(platform="twitch", channel="cellbit")
    assert cfg["z_high_pct"] == 0.99
    spans = moments.detect_from_rows(
        _uneven_storms(), [], [], [], 3600.0, platform="twitch", channel="cellbit"
    )
    # 4, not 3: the evidence rule keeps the one storm that sits just under the
    # stricter floor while carrying caps + profanity + fear + novelty.
    assert len(spans) == 4, [(s.start_sec, s.end_sec) for s in spans]


def test_calibrate_channel_reads_its_own_two_stream_rates(tmp_path):
    conn = _scratch_archive(tmp_path / "calib.db")
    try:
        _seed_chat(conn, [("fast", 5, 200), ("slow", 2, 200)])
        result = moments.calibrate_channel("twitch", "cellbit", conn=conn)
        tuning = result["tuning"]
        assert result["reason"] == ""
        assert moments.Z_HIGH_PCT <= tuning["z_high_pct"] <= 1.0
        assert moments.Z_LOW_PCT <= tuning["z_low_pct"] <= 1.0
        assert "local_window_sec" not in tuning  # only two streams
        # The same validator that guards settings accepts the learned values.
        assert moments.resolve_tunables(tuning)["z_high_pct"] == tuning["z_high_pct"]
    finally:
        conn.close()


def test_calibrate_channel_adds_local_window_with_three_streams(tmp_path):
    conn = _scratch_archive(tmp_path / "calib3.db")
    try:
        _seed_chat(conn, [("fast", 5, 150), ("mid", 3, 150), ("slow", 2, 150)])
        tuning = moments.calibrate_channel("twitch", "cellbit", conn=conn)["tuning"]
        assert 60.0 <= tuning["local_window_sec"] <= 4 * moments.LOCAL_WINDOW_SEC
    finally:
        conn.close()


def test_channel_without_data_refuses_calibration_with_422(tmp_path, monkeypatch):
    import sqlite3
    from services import archive_db as db

    scratch = tmp_path / "empty.db"
    conn = _scratch_archive(scratch)
    conn.close()
    with sqlite3.connect(str(scratch)) as read_conn:
        empty = moments.calibrate_channel("twitch", "no-data-channel", conn=read_conn)
    assert empty["tuning"] == {}
    assert empty["reason"].strip()
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(scratch))
    db.close_connections()
    db.invalidate_db_path_cache()
    try:
        resp = _calibrate_client().post(
            "/api/moments/calibrate",
            json={"platform": "twitch", "channel": "no-data-channel"},
            timeout=10.0,
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"].strip(), resp.text
    finally:
        db.close_connections()
        db.invalidate_db_path_cache()


def test_calibrate_route_stores_channel_map_through_settings_save(tmp_path, monkeypatch):
    from routers import settings as settings_router
    from services import archive_db as db
    from services.settings import SettingsManager

    scratch = tmp_path / "calib-route.db"
    conn = _scratch_archive(scratch)
    _seed_chat(conn, [("fast", 5, 150), ("mid", 3, 150), ("slow", 2, 150)])
    conn.close()
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(scratch))
    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path / "appdata"))
    db.close_connections()
    db.invalidate_db_path_cache()
    mgr = SettingsManager()
    mgr._ffmpeg_probe_failed = True
    monkeypatch.setattr(settings_router, "settings_mgr", mgr)
    try:
        resp = _calibrate_client().post(
            "/api/moments/calibrate",
            json={"platform": "twitch", "channel": "CELLBIT"},
            timeout=10.0,
        )
        assert resp.status_code == 200, resp.text
        key = moments.channel_key("twitch", "CELLBIT")
        stored = mgr.get().moments_tuning_by_channel[key]
        assert stored == resp.json()["tuning"], (stored, resp.text)
        assert stored["z_high_pct"] >= moments.Z_HIGH_PCT
        monkeypatch.setattr(
            moments,
            "_channel_settings_tuning",
            lambda p, c: mgr.get().moments_tuning_by_channel.get(moments.channel_key(p, c), {}),
        )
        cfg = moments.resolve_tunables(platform="twitch", channel="cellbit")
        assert cfg["z_high_pct"] == stored["z_high_pct"]
    finally:
        db.close_connections()
        db.invalidate_db_path_cache()


# --- the un-chew pass: what was left out, and how close it came ---------------

def _storms_fixture():
    return _uneven_storms()


def test_the_audit_keeps_exactly_what_the_detector_keeps():
    """Mutation: refuse a reason-carrying span in `_select_spans` only for the
    audit path — the two lists then differ and this arm fails.

    The audit exists to explain the detector, so it must not have a second
    opinion about what a moment is: `kept` IS `detect_from_rows`.
    """
    msgs = _storms_fixture()
    report = moments.audit_dropped(msgs, [], [], [], 3600.0)
    assert report["kept"] == [s.as_dict() for s in moments.detect_from_rows(msgs, [], [], [], 3600.0)]
    assert report["kept"], "the fixture must produce moments, or the comparison is empty"


def test_a_region_no_seed_reached_is_reported_with_its_distance_to_the_floor():
    """Mutation: mark every bin as seen (drop the gap scan) — `gaps` goes empty.

    The quiet storms in the fixture are real audience events that the floor
    rejected; a fine-tuning decision needs them ranked, not silently absent.
    """
    report = moments.audit_dropped(_storms_fixture(), [], [], [], 3600.0)
    gaps = report["gaps"]
    assert gaps, "three storms sit below the seed floor: they must be reported"
    ratios = [g["score_vs_seed_floor"] for g in gaps]
    assert ratios == sorted(ratios, reverse=True), ratios
    kept = [(s["start_sec"], s["end_sec"]) for s in report["kept"]]
    for gap in gaps:
        assert gap["why"].strip(), gap
        assert 0.0 <= gap["score_vs_seed_floor"] < 1.0, gap
        for lo, hi in kept:
            assert not (gap["start_sec"] < hi and lo < gap["end_sec"]), (gap, lo, hi)


def test_a_clip_with_no_audience_is_refused_by_name_not_by_a_hundred_rows():
    """Mutation: stop coalescing refusals — 598 rows of one second come back.

    A clip is a prior, not a moment: on a broadcast with nothing else in it the
    seed floor is zero, every second looks like a seed, and the useful report is
    ONE row saying so.
    """
    report = moments.audit_dropped([], [], [], [{"offset_sec": 300.0}], 600.0)
    assert report["kept"] == []
    refused = report["refused_seeds"]
    assert len(refused) == 1, [(r["start_sec"], r["end_sec"], r["decision"]) for r in refused[:5]]
    assert refused[0]["start_sec"] == 0.0 and refused[0]["end_sec"] == 600.0, refused[0]
    assert refused[0]["regions"] > 1, refused[0]
    assert refused[0]["decision"].strip(), refused[0]
    assert report["gaps"] == []


def test_the_summary_accounts_for_every_second_once():
    """Mutation: report `covered_sec` from the seeds instead of the kept spans —
    the kept share then equals the broadcast and `covered_pct` reads 100."""
    report = moments.audit_dropped(_storms_fixture(), [], [], [], 3600.0)
    summary = report["summary"]
    assert summary["covered_sec"] > 0
    assert summary["covered_sec"] + summary["dropped_sec"] == pytest.approx(3600.0, abs=1.0)
    assert summary["seen_by_a_rule_sec"] <= 3600.0
    assert summary["covered_sec"] <= summary["seen_by_a_rule_sec"]
    assert 0.0 < summary["covered_pct"] < 100.0


# --- evidence beats rank -----------------------------------------------------

def test_an_event_just_below_the_floor_with_several_signals_is_kept(monkeypatch):
    """Mutation: set EVIDENCE_FLOOR_RATIO to 1.0 — the strict floor then keeps
    only the ranked spans and the near-miss storm disappears.

    The seed floor is a percentile, so on a loud broadcast it rises above real
    events: measured on the owner's six cellbit lives, 55 regions sat between
    0.92x and 0.999x of the floor carrying caps + profanity + fear + novelty.
    """
    monkeypatch.setattr(moments, "_settings_tuning", lambda: {"z_high_pct": 0.99})
    promoted = moments.detect_from_rows(_uneven_storms(), [], [], [], 3600.0)
    monkeypatch.setattr(moments, "EVIDENCE_FLOOR_RATIO", 1.0)
    rank_only = moments.detect_from_rows(_uneven_storms(), [], [], [], 3600.0)
    assert len(promoted) > len(rank_only), (
        [s.start_sec for s in promoted], [s.start_sec for s in rank_only]
    )
    ranked = {(r.start_sec, r.end_sec) for r in rank_only}
    extra = [s for s in promoted if (s.start_sec, s.end_sec) not in ranked]
    for span in extra:
        assert len(moments._STRONG_REASONS & set(span.reasons)) >= moments.EVIDENCE_MIN_REASONS, (
            span.start_sec, span.reasons
        )


def test_promotion_stops_when_the_region_does_not_carry_enough_signals(monkeypatch):
    """Mutation: ignore EVIDENCE_MIN_REASONS in the promotion check — raising
    it above the promoted span's own count then changes nothing and this arm
    fails on the span that survived.

    Promotion must not become a second detector: a region needs SEVERAL
    different kinds of signal, so the same fixture with the bar raised one step
    above what that region carries must drop it back to the ranked spans.
    """
    monkeypatch.setattr(moments, "_settings_tuning", lambda: {"z_high_pct": 0.99})
    promoted = moments.detect_from_rows(_uneven_storms(), [], [], [], 3600.0)
    monkeypatch.setattr(moments, "EVIDENCE_FLOOR_RATIO", 1.0)
    rank_only = moments.detect_from_rows(_uneven_storms(), [], [], [], 3600.0)
    ranked = {(r.start_sec, r.end_sec) for r in rank_only}
    extra = [s for s in promoted if (s.start_sec, s.end_sec) not in ranked]
    assert extra, "the fixture must promote at least one span, or this arm proves nothing"
    monkeypatch.setattr(moments, "EVIDENCE_FLOOR_RATIO", 0.95)
    for span in extra:
        carried = len(moments._STRONG_REASONS & set(span.reasons))
        monkeypatch.setattr(moments, "EVIDENCE_MIN_REASONS", carried + 1)
        stricter = moments.detect_from_rows(_uneven_storms(), [], [], [], 3600.0)
        assert len(stricter) == len(rank_only), (
            carried, [s.start_sec for s in stricter], [s.start_sec for s in rank_only]
        )


# --- long-range payoff: an hour-1 thread paid off at hour 7 -------------------

def _long_span(start_sec, reasons):
    """A one-minute kept span with an explicit reason set, for grouping tests."""
    return moments.Span(start_sec, start_sec + 60.0, 1.0, list(reasons))


def test_two_caps_beats_an_hour_apart_join_one_event():
    """Mutation: make `_group_events` split every span — this row goes red."""
    spans = [_long_span(3600.0, ("caps", "fear")), _long_span(5460.0, ("caps",))]
    assert moments._group_events(spans, moments.LONG_RANGE_BRIDGE_SEC) == [[0, 1]]
    rows = moments._event_rows(spans)
    assert len(rows) == 1, rows
    assert rows[0]["event_id"] == 1, rows[0]
    assert (rows[0]["start_sec"], rows[0]["end_sec"]) == (3600.0, 5520.0), rows[0]
    assert len(rows[0]["spans"]) == 2, rows[0]
    assert rows[0]["reasons"] == ["caps", "fear"], rows[0]


def test_a_gap_past_the_bridge_never_joins_two_spans():
    """Mutation: ignore `bridge_sec` — the 5400 s silence then becomes an event."""
    spans = [_long_span(3600.0, ("caps",)), _long_span(9060.0, ("caps",))]
    assert moments._group_events(spans, moments.LONG_RANGE_BRIDGE_SEC) == [[0], [1]]
    assert moments._event_rows(spans) == []


def test_disjoint_strong_reasons_never_join_two_spans():
    """Mutation: drop the shared-reason condition — two different signals merge."""
    spans = [_long_span(3600.0, ("caps",)), _long_span(5460.0, ("profanity",))]
    assert moments._group_events(spans, moments.LONG_RANGE_BRIDGE_SEC) == [[0], [1]]
    assert moments._event_rows(spans) == []


def test_a_lone_span_is_not_an_event_but_still_has_an_event_id():
    """Mutation: emit a row per group — the singleton then becomes an event."""
    spans = [_long_span(3600.0, ("caps",))]
    assert moments._event_rows(spans) == []
    annotated = moments._annotate_spans(list(spans))
    assert annotated[0].event_id == 1 and annotated[0].event_size == 1, annotated[0].as_dict()


def test_detect_payload_carries_events_and_event_ids(tmp_path, monkeypatch):
    """Real archive rows through the real detector, not a stubbed resolver."""
    import sqlite3
    from services import archive_db as db

    scratch = tmp_path / "long-range.db"
    conn = _scratch_archive(scratch)
    stamp = "2026-01-01T00:00:00"
    conn.execute(
        "INSERT INTO videos (platform, video_id, channel, title, created_at, updated_at, duration_sec) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("twitch", "long-range", "cellbit", "stream", stamp, stamp, 7200.0),
    )
    for sec in range(7200):
        conn.execute(
            "INSERT INTO messages (platform, video_id, offset_sec, username, text) "
            "VALUES (?, ?, ?, ?, ?)",
            ("twitch", "long-range", float(sec), "u", "oi tudo bem"),
        )
    for base, text in ((600, "BOLA GIGANTE"), (2400, "GIRAFA ENCALHADA")):
        for sec in range(base, base + 40):
            for _ in range(20):
                conn.execute(
                    "INSERT INTO messages (platform, video_id, offset_sec, username, text) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("twitch", "long-range", float(sec), "u", text),
                )
    conn.commit()
    conn.close()

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(scratch))
    db.close_connections()
    db.invalidate_db_path_cache()
    try:
        payload = moments.detect("twitch", "long-range", 7200.0)
    finally:
        db.close_connections()
        db.invalidate_db_path_cache()

    assert payload["moments"], "the fixture must produce spans, or the comparison is empty"
    assert all(s["event_id"] >= 1 and s["event_size"] >= 1 for s in payload["moments"]), payload
    assert payload["events"], payload["events"]
    assert payload["events"][0]["event_id"] >= 1, payload["events"][0]


def test_a_chain_longer_than_the_ceiling_breaks_into_arcs():
    """Mutation: drop the `span_sec <= max_sec` clause — a 40-hour broadcast
    then collapses into one event (measured 2026-11-27: 65 spans, 10.9 h, one
    group, so the owner could not point at "hour 1" or "hour 7")."""
    spans = [
        _long_span(0.0, ("caps",)),
        _long_span(1800.0, ("caps",)),
        _long_span(3600.0, ("caps",)),
        _long_span(5400.0, ("caps",)),
    ]
    groups = moments._group_events(spans, moments.LONG_RANGE_BRIDGE_SEC)
    # The third span would end at 3660 s from the group's first start (0 s),
    # past the 3600 s ceiling, so it opens the second arc.
    assert groups == [[0, 1], [2, 3]], groups
    assert all(
        spans[g[-1]].end_sec - spans[g[0]].start_sec <= moments.MAX_EVENT_SEC for g in groups
    ), groups


def test_event_row_names_the_reason_its_pairs_agree_on():
    """Mutation: label the event with the union of member reasons — on a long
    arc that is every reason the detector knows, which names nothing."""
    spans = [
        _long_span(0.0, ("caps", "novelty")),
        _long_span(300.0, ("caps", "burst")),
        _long_span(600.0, ("caps",)),
    ]
    rows = moments._event_rows(spans)
    assert len(rows) == 1, rows
    assert rows[0]["theme"] == "caps", rows[0]
    assert rows[0]["reasons"] == ["burst", "caps", "novelty"], rows[0]
