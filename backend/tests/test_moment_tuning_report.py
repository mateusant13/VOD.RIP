"""The tuning report must aggregate BROADCASTS of evidence, not guess numbers.

Every arm below is written to fail if the rule it names is removed from
``services.moment_tuning_report``. The payloads are the shape returned by
``services.moments.audit_dropped``: ``gaps[]`` carries the two ratios and
``why``, ``refused_seeds[]`` carries ``decision`` and ``reasons``. This is a
pure aggregation module, so these unit arms are the strictest available check.
"""
import json

from services.moment_tuning_report import propose_tuning


def _gap(*, score=0.93, growth=0.40, why="score never peaked above the seed floor", reasons=()):
    return {
        "start_sec": 100.0,
        "end_sec": 140.0,
        "why": why,
        "score_vs_seed_floor": score,
        "growth_vs_end_floor": growth,
        "reasons": list(reasons),
        "evidence": {"messages": 12},
    }


def _refused(*reasons, decision="shorter than min_span_sec"):
    return {
        "start_sec": 0.0,
        "end_sec": 8.0,
        "decision": decision,
        "reasons": list(reasons),
        "regions": 1,
        "messages": 5,
        "evidence": {"messages": 5},
    }


def _report(gaps=(), refused=(), **extra):
    report = {
        "kept": [],
        "refused_seeds": list(refused),
        "gaps": list(gaps),
        "thresholds": {"seed_floor": 4.2, "end_floor": 1.1},
        "summary": {"bins": 600, "kept_spans": 0, "gap_regions": len(gaps)},
    }
    report.update(extra)
    return report


def _by_tunable(result, name):
    return next((p for p in result["proposals"] if p["tunable"] == name), None)


def test_near_miss_strong_reasons_lower_seed_floor_with_exact_support():
    """Arm (a): distinct strong reasons near the floor count once per broadcast."""
    reports = [
        _report(gaps=[_gap(reasons=("caps",)), _gap(reasons=("novelty",))]) for _ in range(3)
    ]
    reports.append(_report(gaps=[_gap(reasons=(), score=0.30)]))

    proposal = _by_tunable(propose_tuning(reports), "z_high_pct")

    assert proposal is not None
    assert proposal["support"] == 3          # two regions in one broadcast = one vote
    assert proposal["total_broadcasts"] == 4
    assert proposal["confident"] is True
    assert proposal["suggested_value"]["relative_delta"] < 0
    assert "gaps[].score_vs_seed_floor" in proposal["evidence"]
    assert "gaps[].reasons" in proposal["evidence"]
    assert proposal["evidence"].endswith("lower z_high_pct.")


def test_removing_strong_reasons_removes_the_seed_floor_proposal():
    """Arm (b): the same near misses without a strong reason argue for nothing."""
    reports = [_report(gaps=[_gap(reasons=())]) for _ in range(3)]

    result = propose_tuning(reports)

    assert result["proposals"] == []
    assert _by_tunable(result, "z_high_pct") is None


def test_below_min_support_is_present_but_not_confident():
    """Arm (c): two votes are visible and labelled weak, not silently dropped."""
    reports = [_report(gaps=[_gap(reasons=("fear",))]) for _ in range(2)]

    weak = _by_tunable(propose_tuning(reports), "z_high_pct")
    assert weak is not None
    assert weak["support"] == 2
    assert weak["total_broadcasts"] == 2
    assert weak["confident"] is False

    strong = _by_tunable(propose_tuning(reports, min_support=2), "z_high_pct")
    assert strong is not None
    assert strong["confident"] is True


def test_empty_input_returns_reason_and_no_proposals():
    """Arm (d): no reports is an explained empty result, not a zero-vote proposal."""
    result = propose_tuning([])

    assert set(result) == {"proposals", "reason"}
    assert result["proposals"] == []
    assert isinstance(result["reason"], str) and result["reason"]


def test_two_calls_produce_equal_json():
    """Arm (e): no clock, randomness or set-ordering leaks into the output."""
    reports = [
        _report(gaps=[_gap(reasons=("caps",))], refused=[_refused("acoustic")]),
        _report(gaps=[_gap(why="growth never reached the end-of-span floor",
                           growth=0.92, reasons=("profanity",))]),
        _report(gaps=[_gap(why="growth never reached the end-of-span floor",
                           growth=0.30, reasons=("novelty",))]),
    ]

    first = propose_tuning(reports)
    second = propose_tuning(reports)

    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_zero_support_rules_are_omitted_but_other_rules_survive():
    """A weak or absent tunable must not suppress evidence for another one."""
    reports = [_report(refused=[_refused("caps")]) for _ in range(3)]

    result = propose_tuning(reports)

    assert [p["tunable"] for p in result["proposals"]] == ["min_span_sec"]
    assert _by_tunable(result, "z_high_pct") is None


def test_growth_miss_bands_map_to_their_own_tunables():
    """Near growth misses move the end floor; far ones move the local window."""
    near = [_report(gaps=[_gap(why="growth never reached the end-of-span floor",
                               growth=0.92, score=0.20, reasons=("caps",))]) for _ in range(3)]
    far = [_report(gaps=[_gap(why="growth never reached the end-of-span floor",
                              growth=0.40, score=0.20, reasons=("caps",))]) for _ in range(3)]

    near_result = propose_tuning(near)
    far_result = propose_tuning(far)

    assert [p["tunable"] for p in near_result["proposals"]] == ["z_low_pct"]
    assert [p["tunable"] for p in far_result["proposals"]] == ["local_window_sec"]
    assert "gaps[].growth_vs_end_floor" in near_result["proposals"][0]["evidence"]
    assert "gaps[].why" in far_result["proposals"][0]["evidence"]


def test_short_refusal_needs_both_the_decision_and_a_strong_reason():
    """A length refusal without a strong reason is filler, not a tuning vote."""
    with_reason = [_report(refused=[_refused("acoustic")]) for _ in range(3)]
    without = [_report(refused=[_refused()]) for _ in range(3)]
    other_decision = [
        _report(refused=[_refused("acoustic", decision="no messages, no transcript, no sound")])
        for _ in range(3)
    ]

    assert [p["tunable"] for p in propose_tuning(with_reason)["proposals"]] == ["min_span_sec"]
    assert propose_tuning(without)["proposals"] == []
    assert propose_tuning(other_decision)["proposals"] == []


def test_suggested_value_is_a_bounded_relative_delta_not_an_absolute_number():
    """No tunable value is fabricated; only a capped relative change is proposed."""
    unanimous = [_report(gaps=[_gap(reasons=("caps",))]) for _ in range(3)]
    minority = unanimous + [_report() for _ in range(9)]

    full = _by_tunable(propose_tuning(unanimous), "z_high_pct")
    partial = _by_tunable(propose_tuning(minority), "z_high_pct")

    assert full is not None and partial is not None
    assert set(full["suggested_value"]) == {"relative_delta"}
    assert -0.20 <= full["suggested_value"]["relative_delta"] <= -0.01
    assert -0.20 <= partial["suggested_value"]["relative_delta"] <= -0.01
    assert partial["suggested_value"]["relative_delta"] > full["suggested_value"]["relative_delta"]
    assert "4.2" not in full["evidence"]       # thresholds[] is not an invented value


def test_channel_labels_and_noise_fields_do_not_change_a_proposal():
    """There are no per-channel constants: extra labels are inert."""
    base = [_report(gaps=[_gap(reasons=("caps",))]) for _ in range(3)]
    labeled = [
        _report(gaps=[_gap(reasons=("caps",))], channel=f"chan:{i}", duration_sec=3600.0 + i)
        for i in range(3)
    ]

    assert propose_tuning(labeled) == propose_tuning(base)


def test_malformed_payloads_are_inert_not_crashes():
    """A missing or malformed field is a non-vote, never an exception."""
    reports = [{"gaps": None}, {"gaps": [{"reasons": None}]}, {}, 42]

    result = propose_tuning(reports)

    assert result["proposals"] == []
