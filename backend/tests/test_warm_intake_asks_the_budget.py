"""The warm intake must ASK the learned budget before it enqueues an extract.

MEASURED 2026-11-22 during the owner's five-channel sweep. The client's own
warm plan is 59 channels x up to 3 platforms x 8 rows (~1 400 URLs), pumped 8
per POST. `kickoff_youtube_batch_warm` checked a 3-CONSECUTIVE-FAILURE circuit
breaker (`_warm_rate_limit_check`) that can only fire AFTER YouTube already
answered with the bot gate; it never asked `services.rate_budget`, the
instrument built to say "the background share is spent". The log:

    services.rate_budget: youtube limit event #1 - ceiling held at 18.9 rpm
    services.yt_gate:     bot-gate cooldown until +1800s (innertube LOGIN_REQUIRED)

and then, for 30 minutes, `preview resolve skipped: YouTube gate armed`.
0 `session snapshot ready` in the sweep window against 274 before it, so every
YouTube preview the owner clicked went cold (9 112 ms `session_ready`).

These arms pin the ordering both ways: dry budget refuses, wet budget admits,
and a USER gesture is never refused by the background pool.
"""
import pytest

from services import rate_budget
from services.preview import warm


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    """No inherited brake, and nothing from the real history file."""
    monkeypatch.setattr(rate_budget, "_maybe_prime", lambda: None)
    monkeypatch.setattr(warm, "_warm_vid_dead", lambda key: False)
    monkeypatch.setattr(warm, "_warm_rate_limit_check", lambda: False)
    monkeypatch.setattr(warm, "_youtube_warm_inflight_key", lambda u: "vid00000000")
    # `preview_fast_only_mode` is imported INSIDE the function, so it is patched
    # at its own module (the import binds to that name at call time).
    import services.ytdlp_hls as _yh

    monkeypatch.setattr(_yh, "preview_fast_only_mode", lambda: False)
    yield


def _dry(monkeypatch, dry: bool):
    monkeypatch.setattr(rate_budget, "auto_exhausted", lambda platform: dry)


def test_a_dry_budget_refuses_the_background_warm(monkeypatch):
    _dry(monkeypatch, True)
    assert warm.kickoff_youtube_batch_warm(
        "https://www.youtube.com/watch?v=vid00000000"
    ) == "rate_limited"


def test_a_dry_budget_never_refuses_a_user_gesture(monkeypatch):
    """A hover / channel-open wave draws on the USER share."""
    _dry(monkeypatch, True)
    outcome = warm.kickoff_youtube_batch_warm(
        "https://www.youtube.com/watch?v=vid00000000", source="user"
    )
    assert outcome != "rate_limited", (
        "a gesture must still work after the background sweep spent AUTO"
    )


def test_a_wet_budget_does_not_refuse(monkeypatch):
    _dry(monkeypatch, False)
    # It may be refused by a LATER arm or fail while running; what matters is
    # that the budget is not what answered.
    outcome = warm.kickoff_youtube_batch_warm(
        "https://www.youtube.com/watch?v=vid00000000"
    )
    assert outcome != "rate_limited"
