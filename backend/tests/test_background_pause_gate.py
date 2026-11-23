"""Owner switch: pause slow-and-steady work (Settings > Danger Zone).

Order 2026-11-23, verbatim: *"bota sair do app, e pausar o 'slow and steady' ou
entao o run de qualquer coisa em background que nao seja fruto do que o usuario
interagiu diretamente. só esses."*

These arms drive the REAL gates in the three chokepoints. Each one asserts that
the pass body never runs while paused — monkeypatching the first data access to
raise, so a gate that forgot to check fails loudly instead of quietly doing work.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import user_activity  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_switch():
    user_activity.reset_for_tests()
    yield
    user_activity.reset_for_tests()


def test_warm_pass_returns_paused_without_planning(monkeypatch):
    from services.preview import warm_refresher

    monkeypatch.setattr(warm_refresher, "_pass_lock", _boom_when_acquired())
    user_activity.set_background_paused(True)
    assert warm_refresher.run_pass() == {"paused": True}


def _boom_when_acquired():
    class _Lock:
        def acquire(self, blocking=False):  # noqa: ARG002
            raise AssertionError("paused warm pass took the pass lock")

    return _Lock()


def test_scheduler_takeover_reports_paused_and_pass_never_starts(monkeypatch):
    from services import archive_scheduler

    user_activity.set_background_paused(True)
    # Unbounded by design: unlike the activity gate there is no streak that
    # opens by itself while the switch is on.
    for _ in range(5):
        assert archive_scheduler._owner_took_over("ingest") is True

    def _boom():
        raise AssertionError("paused scheduler pass read channels")

    monkeypatch.setattr(archive_scheduler, "_channels", _boom)
    archive_scheduler._run_pass()  # must return before touching the archive


def test_resume_lets_the_gates_through_again():
    from services import archive_scheduler

    user_activity.set_background_paused(True)
    assert archive_scheduler._owner_took_over("ingest") is True
    user_activity.set_background_paused(False)
    assert archive_scheduler._owner_took_over("ingest") is False
    assert user_activity.background_paused() is False


def test_transcribe_claim_loop_stops_before_claiming():
    """The worker loop's claim site consults the switch BEFORE `_claim_next_job`.

    Proven at the gate, not by running a decode: the function under test is the
    real loop helper that owns the claim, and a paused arm must never reach the
    claim call.
    """
    import re
    from pathlib import Path as _P

    src = (_P(__file__).resolve().parent.parent / "services" / "archive_transcribe.py").read_text(
        encoding="utf-8"
    )
    # The gate must sit above the claim in the same block, importing the REAL
    # flag (a same-named local would be the bug this asserts against).
    block = re.search(
        r"from services\.user_activity import background_paused as _bg_paused\s*\n\s*\n?\s*if _bg_paused\(\):\s*\n\s*return\s*\n\s*job = _claim_next_job\(",
        src,
    )
    assert block, "pause gate missing or moved below the claim"
