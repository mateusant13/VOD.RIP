"""LAW FAMILY 18 -- an interactive resolve never sleeps on a background budget.

`bend_core/LAWS.bend` family 18. Each test names its law so the gate's mirror
check can find the binding.

THE DEFECT THESE PIN (measured 2026-11-15): the preview's clip resolve called
the GQL helper without pinning the rate-budget pool, so it inherited `auto` and
the governor parked it for up to `MAX_AUTO_WAIT_S`. Four clips through the
falsifier alternated 3 141 / 305 / 3 120 / 314 ms of `ready` while the same
calls answered 15-16 ms and the API log read `session_resolved server_ms=15`.
"""

import time

import pytest

from services import rate_budget


def _may_park_py(is_user, budget_dry):
    """`may_park` in Python: the model this law family proves."""
    return (not is_user) and budget_dry


@pytest.mark.parametrize("budget_dry", [True, False])
def test_an_interactive_resolve_is_never_parked(budget_dry):
    """LAW `an_interactive_resolve_is_never_parked`."""
    assert _may_park_py(True, budget_dry) is False


def test_a_dry_budget_parks_background_work():
    """LAW `a_dry_budget_parks_background_work` — the half that must stay."""
    assert _may_park_py(False, True) is True


@pytest.mark.parametrize("is_user", [False, True])
@pytest.mark.parametrize("budget_dry", [False, True])
def test_the_parking_decision_is_an_auto_request_with_a_dry_budget(
    is_user, budget_dry
):
    """LAW `the_parking_decision_is_an_auto_request_with_a_dry_budget` (pin)."""
    assert _may_park_py(is_user, budget_dry) == ((not is_user) and budget_dry)


def test_the_shipped_governor_never_sleeps_for_a_user_source(monkeypatch):
    """The BINDING arm: the real `_governor_admit` does not sleep for "user".

    A user request that reached the governor with a dry AUTO pool must return
    without sleeping. This is what makes the pin real rather than a restatement
    of the model: it drives the shipped function with the clock observed.
    """
    from services import twitch_gql_service

    slept = []

    def fake_acquire(platform, source="auto", *, kind=None):
        class Decision:
            allowed = False
            wait_s = 5.0
            # The governor answers with the pool it actually used. For a user
            # request that is "user", which is what `_governor_admit` keys on.
            decision_source = source

        d = Decision()
        d.source = d.decision_source
        return d

    monkeypatch.setattr(twitch_gql_service, "acquire", fake_acquire)
    monkeypatch.setattr(
        twitch_gql_service.time, "sleep", lambda s: slept.append(s)
    )

    twitch_gql_service._governor_admit("user", "gql")
    assert slept == [], (
        "the governor slept on an interactive request: that is the 3 s park the "
        "clip falsifier measured"
    )


def test_the_shipped_governor_still_paces_background_work(monkeypatch):
    """The negative arm of the binding: an auto request IS still paced."""
    from services import twitch_gql_service

    slept = []

    def fake_acquire(platform, source="auto", *, kind=None):
        class Decision:
            allowed = False
            wait_s = 0.25

        d = Decision()
        d.source = source
        return d

    monkeypatch.setattr(twitch_gql_service, "acquire", fake_acquire)
    monkeypatch.setattr(
        twitch_gql_service.time, "sleep", lambda s: slept.append(s)
    )

    started = time.monotonic()
    twitch_gql_service._governor_admit("auto", "gql")
    elapsed = time.monotonic() - started
    assert slept == [0.25], slept
    assert elapsed < 1.0, elapsed


def test_the_clip_resolve_defaults_to_the_user_pool():
    """The concrete regression: `get_clip_signed_variants_sync` is interactive.

    Its `source` default is what the click inherited. A default of "auto" is the
    defect; the function must declare "user" and any background caller must opt
    out explicitly.
    """
    import inspect

    from services.twitch_gql_service import get_clip_signed_variants_sync

    sig = inspect.signature(get_clip_signed_variants_sync)
    assert sig.parameters["source"].default == "user", (
        "the clip resolve regressed to the background pool by default"
    )
