"""Turn per-broadcast ``audit_dropped`` reports into tuning proposals.

Pure aggregation: no clock, no DB, no network, no per-channel constants. A
report already says how close a dropped region came to the marks a broadcast
actually used; this module only counts how many broadcasts carry each kind of
evidence and turns that count into a bounded RELATIVE delta. It never invents
an absolute value for a tunable, because the right absolute value belongs to
the broadcast distribution, not to this module.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, NamedTuple

#: The reasons the audit contract treats as a strong prior on its own.
_STRONG_REASONS = frozenset({"caps", "profanity", "fear", "acoustic", "novelty"})

#: A region this close to a floor is a near miss, not filler.
_NEAR_MISS_LOW = 0.85
_NEAR_MISS_HIGH = 1.0

#: Every suggested delta stays inside this band; consensus chooses where in it.
_DELTA_FLOOR = 0.01
_DELTA_CAP = 0.20

_GROWTH_WHY = "growth never reached the end-of-span floor"
_SHORT_WHY = "shorter than min_span_sec"


def _rows(report: Any, key: str) -> list[Mapping[str, Any]]:
    rows = report.get(key) if isinstance(report, Mapping) else None
    if not isinstance(rows, (list, tuple)):
        return []
    return [row for row in rows if isinstance(row, Mapping)]


def _has_strong_reason(reasons: Any) -> bool:
    if not isinstance(reasons, (list, tuple, set, frozenset)):
        return False
    return any(isinstance(reason, str) and reason in _STRONG_REASONS for reason in reasons)


def _ratio(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _near_seed_miss(report: Any) -> bool:
    """A region almost reached the seed floor and carried a strong reason."""
    return any(
        _NEAR_MISS_LOW <= _ratio(gap.get("score_vs_seed_floor")) < _NEAR_MISS_HIGH
        and _has_strong_reason(gap.get("reasons"))
        for gap in _rows(report, "gaps")
    )


def _near_growth_miss(report: Any) -> bool:
    """A region almost held a span open and carried a strong reason."""
    return any(
        gap.get("why") == _GROWTH_WHY
        and _NEAR_MISS_LOW <= _ratio(gap.get("growth_vs_end_floor")) < _NEAR_MISS_HIGH
        and _has_strong_reason(gap.get("reasons"))
        for gap in _rows(report, "gaps")
    )


def _far_growth_miss(report: Any) -> bool:
    """Strength with a distant growth miss: the local baseline is too wide."""
    return any(
        gap.get("why") == _GROWTH_WHY
        and _ratio(gap.get("growth_vs_end_floor")) < _NEAR_MISS_LOW
        and _has_strong_reason(gap.get("reasons"))
        for gap in _rows(report, "gaps")
    )


def _short_strong_seed(report: Any) -> bool:
    """A seed refused only for its length, yet carrying a strong reason."""
    return any(
        row.get("decision") == _SHORT_WHY and _has_strong_reason(row.get("reasons"))
        for row in _rows(report, "refused_seeds")
    )


class _Rule(NamedTuple):
    tunable: str
    test: Callable[[Any], bool]
    fields: tuple[str, ...]
    signal: str


#: One rule per tunable the report can actually speak to. Fixed order makes
#: the output deterministic; a rule with zero broadcasts of support is omitted.
_RULES: tuple[_Rule, ...] = (
    _Rule(
        tunable="z_high_pct",
        test=_near_seed_miss,
        fields=("gaps[].score_vs_seed_floor", "gaps[].reasons"),
        signal=(
            f"gaps[].score_vs_seed_floor in [{_NEAR_MISS_LOW:g},{_NEAR_MISS_HIGH:g}) "
            "with a strong reason in gaps[].reasons"
        ),
    ),
    _Rule(
        tunable="z_low_pct",
        test=_near_growth_miss,
        fields=("gaps[].why", "gaps[].growth_vs_end_floor", "gaps[].reasons"),
        signal=(
            f"gaps[].why '{_GROWTH_WHY}' with gaps[].growth_vs_end_floor "
            f"in [{_NEAR_MISS_LOW:g},{_NEAR_MISS_HIGH:g}) and a strong reason in gaps[].reasons"
        ),
    ),
    _Rule(
        tunable="min_span_sec",
        test=_short_strong_seed,
        fields=("refused_seeds[].decision", "refused_seeds[].reasons"),
        signal=(
            f"refused_seeds[].decision '{_SHORT_WHY}' "
            "with a strong reason in refused_seeds[].reasons"
        ),
    ),
    _Rule(
        tunable="local_window_sec",
        test=_far_growth_miss,
        fields=("gaps[].why", "gaps[].growth_vs_end_floor", "gaps[].reasons"),
        signal=(
            f"gaps[].why '{_GROWTH_WHY}' with gaps[].growth_vs_end_floor "
            f"below {_NEAR_MISS_LOW:g} and a strong reason in gaps[].reasons"
        ),
    ),
)


def _relative_delta(support: int, total: int) -> float:
    """Consensus in [0, 1] maps linearly onto a bounded negative delta."""
    magnitude = _DELTA_FLOOR + (_DELTA_CAP - _DELTA_FLOOR) * (support / total)
    return -round(min(_DELTA_CAP, max(_DELTA_FLOOR, magnitude)), 4)


def propose_tuning(reports: list[dict], *, min_support: int = 3) -> dict:
    """Propose bounded relative deltas from N per-broadcast drop audits.

    Support is counted in BROADCASTS, not regions: one broadcast with ten
    near misses is one vote. A rule below `min_support` is still emitted, with
    `"confident": false`, so a human can see the weak signal instead of losing
    it. The output is JSON-serialisable and depends on nothing outside `reports`.
    """
    total = len(reports)
    if not total:
        return {"proposals": [], "reason": "no audit reports supplied; nothing to aggregate"}

    proposals = []
    for rule in _RULES:
        support = sum(1 for report in reports if rule.test(report))
        if not support:
            continue
        proposals.append(
            {
                "tunable": rule.tunable,
                "suggested_value": {"relative_delta": _relative_delta(support, total)},
                "support": support,
                "total_broadcasts": total,
                "confident": support >= min_support,
                "evidence": (
                    f"{support}/{total} broadcasts had {rule.signal}; "
                    f"lower {rule.tunable}."
                ),
                "fields": list(rule.fields),
            }
        )
    return {"proposals": proposals, "reason": ""}
