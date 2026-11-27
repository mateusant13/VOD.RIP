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

        # skip-until: 2027-05-27 the video archive lives on the owner's data volume
        pytest.skip("no archive DB on this box")
    if not rows or not rows[0][0]:
        import pytest

        # skip-until: 2027-05-27 only a box that captured this broadcast can measure it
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
    assert len(tuned) == 3, [(s.start_sec, s.end_sec) for s in tuned]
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
    assert len(spans) == 3, [(s.start_sec, s.end_sec) for s in spans]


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
