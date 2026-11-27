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

from services import moments


def _chat(seconds, per_sec, text="oi tudo bem", emotes=""):
    out = []
    for s in range(seconds):
        for _ in range(per_sec):
            out.append({"offset_sec": float(s), "text": text, "emotes": emotes})
    return out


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
