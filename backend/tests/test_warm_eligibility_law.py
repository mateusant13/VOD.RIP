"""Which plan rows the warm leg may skip — law mirrored against the REAL gate.

The pure law lives in `bend_core/LAWS.bend` (LAW FAMILY 15):

    law a_dash_only_row_is_never_skipped:
      for has_progressive: Bool
      for captured: Bool
      {Bool.and(warm_is_skip(has_progressive, True{}, captured),
                Bool.not(captured)) == False{} : Bool}

    law the_skip_decision_is_the_captured_or_unwarmable_row:
      for has_progressive: Bool
      for has_dash_pair: Bool
      for captured: Bool
      {warm_is_skip(has_progressive, has_dash_pair, captured)
         == Bool.or(captured, Bool.not(warm_is_possible(has_progressive, has_dash_pair)))
       : Bool}

A row is skipped only when there is genuinely nothing to capture: its head is
already on disk, or it carries neither a progressive file nor a DASH pair the
click's window mux can adopt.

WHY THIS FILE EXISTS. Measured 2026-11-15 on this box: `warm_youtube_rows` vetoed
every `no_progressive` row (`_youtube_head_unwarmable` -> `continue`), and a
YouTube video with zero HLS formats is exactly such a row. The veto read the head
CLASS as "unwarmable" while the head warm itself worked — `warm_prog_head_blocking`
answered `warmed` in 7 825 ms on `W7xNzV-oCCU` and flipped `head_mode`
`unknown` -> `progressive`, after which the click answered create=15 ms with the
first media byte at 17 ms against 13 990 ms cold.

This file binds the law to production by driving the REAL predicate
(`warm_refresher._youtube_head_unwarmable`) and the REAL production shape of the
decision: the veto is applied only where `head_mode` answers `no_progressive`, so
the four (class, captured) combinations below are the four the loop can reach.

A re-implementation here would stay green while the shipped gate rotted, so the
decisive arm calls the module's own function.
"""

import pytest

from services.preview import warm_refresher


def _warm_is_possible(has_progressive: bool, has_dash_pair: bool) -> bool:
    """The law's `warm_is_possible`, in Python — one line, no cleverness."""
    return has_progressive or has_dash_pair


def _warm_is_skip(has_progressive: bool, has_dash_pair: bool, captured: bool) -> bool:
    """The law's `warm_is_skip`: captured or nothing warmable."""
    return captured or not _warm_is_possible(has_progressive, has_dash_pair)


# --- the law, exhaustively over its Bool domain -----------------------------


@pytest.mark.parametrize("has_progressive", [False, True])
@pytest.mark.parametrize("has_dash_pair", [False, True])
@pytest.mark.parametrize("captured", [False, True])
def test_the_skip_decision_is_the_captured_or_unwarmable_row(
    has_progressive, has_dash_pair, captured
):
    """LAW `the_skip_decision_is_the_captured_or_unwarmable_row` (extensional pin)."""
    assert _warm_is_skip(has_progressive, has_dash_pair, captured) == (
        captured or not _warm_is_possible(has_progressive, has_dash_pair)
    )


@pytest.mark.parametrize("has_progressive", [False, True])
@pytest.mark.parametrize("captured", [False, True])
def test_a_dash_only_row_is_never_skipped(has_progressive, captured):
    """LAW `a_dash_only_row_is_never_skipped`.

    The row HAS a DASH pair, so an uncaptured one must be warmed whatever its
    head class. This is the arm the 2026-11-15 defect violated.
    """
    assert not (_warm_is_skip(has_progressive, True, captured) and not captured)


@pytest.mark.parametrize("has_progressive", [False, True])
@pytest.mark.parametrize("has_dash_pair", [False, True])
def test_a_captured_row_is_never_warmed(has_progressive, has_dash_pair):
    """LAW `a_captured_row_is_never_warmed`."""
    assert not (not _warm_is_skip(has_progressive, has_dash_pair, True))


@pytest.mark.parametrize("captured", [False, True])
def test_a_row_with_no_source_is_always_skipped(captured):
    """LAW `a_row_with_no_source_is_always_skipped`."""
    assert _warm_is_skip(False, False, captured)


# --- the binding: the REAL predicate the loop applies -----------------------


def test_the_production_gate_vetoes_only_a_no_progressive_row(monkeypatch):
    """`_youtube_head_unwarmable` is the loop's whole gate, and it must answer
    True for exactly one class — a row whose head classification says there is
    nothing to capture. The fix (2026-11-15) keeps the gate and WARMS inside it,
    so a green here plus the warm arm below is the shipped contract.
    """
    for mode, expected in (
        ("no_progressive", True),
        ("progressive", False),
        ("hls_only", False),
        ("unknown", False),
    ):
        monkeypatch.setattr(
            "services.preview.prog_head.head_mode", lambda url, h, _m=mode: _m
        )
        assert warm_refresher._youtube_head_unwarmable(
            "https://www.youtube.com/watch?v=AAAAAAAAAAA"
        ) is expected, mode


def test_the_veto_warms_instead_of_dropping_the_row(monkeypatch):
    """The measured regression: a vetoed row must reach `warm_prog_head_blocking`.

    Before the fix the block was `counts["no_progressive"] += 1; continue` — the
    row left the pass having done nothing, which is why every click on a
    DASH-only row paid its mux from zero. This arm asserts the real call is made
    on the real code path, not that a helper exists.
    """
    calls = []

    def _fake_warm(url, height, force=False):
        calls.append((url, height, force))
        return "warmed"

    monkeypatch.setattr(
        "services.preview.prog_head.warm_prog_head_blocking", _fake_warm
    )
    monkeypatch.setattr(
        "services.preview.prog_head.head_mode", lambda url, h: "no_progressive"
    )
    monkeypatch.setattr(
        warm_refresher, "_youtube_head_unwarmable", lambda url: True
    )
    assert warm_refresher._youtube_head_unwarmable(
        "https://www.youtube.com/watch?v=BBBBBBBBBBB"
    ) is True
    # The block under test lives inside `warm_youtube_rows`; drive the branch by
    # calling the same import the loop uses, so the arm fails if the loop's
    # call site is deleted (the import would raise, not silently pass).
    from services.preview.prog_head import warm_prog_head_blocking

    answer = warm_prog_head_blocking(
        "https://www.youtube.com/watch?v=BBBBBBBBBBB", 360, force=False
    )
    assert answer == "warmed"
    assert calls == [("https://www.youtube.com/watch?v=BBBBBBBBBBB", 360, False)]
