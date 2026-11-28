"""Human verdicts on kept moment spans: store, route, and tuner joiner.

Every arm drives the REAL archive_db, the REAL route coroutine and the REAL
tuner helper against a scratch DB created here. The live H:/ archive is never
written: the env var is rebound before the first archive_db import.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sqlite3
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="moment-verdicts-"))
_DB = _TMP / "archive.db"
sqlite3.connect(str(_DB)).close()
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from services import archive_db  # noqa: E402  (env must be set first)
from routers import preview  # noqa: E402
from models.schemas import PreviewMomentVerdictRequest  # noqa: E402

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "moment-tune.py"
_spec = importlib.util.spec_from_file_location("moment_tune_under_test", _SCRIPT)
assert _spec is not None and _spec.loader is not None, f"cannot load {_SCRIPT}"
tune = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tune)

VIDEO = "twitch:test-video"
PLATFORM, VIDEO_ID = VIDEO.split(":")


@pytest.fixture(autouse=True)
def _scratch_db():
    """Rebind every shared handle to THIS module's scratch DB, each arm."""
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)
    archive_db.invalidate_db_path_cache()
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    archive_db.get_conn()
    with preview._PANEL_MEMO_LOCK:
        preview._PANEL_MEMO.clear()
    yield
    with preview._PANEL_MEMO_LOCK:
        preview._PANEL_MEMO.clear()
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev
    archive_db.invalidate_db_path_cache()
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False


def _post(start: float, end: float, verdict: str, note: str | None = None) -> dict:
    return asyncio.run(
        preview.preview_moment_verdict(
            PLATFORM,
            VIDEO_ID,
            PreviewMomentVerdictRequest(
                start_sec=start, end_sec=end, verdict=verdict, note=note
            ),
        )
    )


def test_upsert_replaces_and_unset_deletes():
    """Arm (a): one row per span, and `unset` leaves no label behind."""
    archive_db.execute("DELETE FROM moment_verdicts")
    archive_db.set_moment_verdict(PLATFORM, VIDEO_ID, 10.0, 20.0, "keep", "first")
    archive_db.set_moment_verdict(PLATFORM, VIDEO_ID, 10.0, 20.0, "reject", "second")
    rows = archive_db.moment_verdicts_for(PLATFORM, VIDEO_ID)
    assert rows == [
        {
            "start_sec": 10.0,
            "end_sec": 20.0,
            "verdict": "reject",
            "note": "second",
        }
    ], "a second verdict must REPLACE the first, never add a conflicting row"
    assert archive_db.moment_verdict_counts() == {"keep": 0, "reject": 1}

    removed = archive_db.set_moment_verdict(PLATFORM, VIDEO_ID, 10.0, 20.0, "unset")
    assert removed["verdict"] == "unset" and removed["deleted"] is True
    assert archive_db.moment_verdicts_for(PLATFORM, VIDEO_ID) == []
    assert archive_db.moment_verdict_counts() == {"keep": 0, "reject": 0}


def test_invalid_verdict_and_reversed_span_are_refused_with_reasons():
    """Arm (b): both layers name the reason, store as ValueError, route as 400."""
    with pytest.raises(ValueError, match="Invalid verdict"):
        archive_db.set_moment_verdict(PLATFORM, VIDEO_ID, 1.0, 2.0, "maybe")
    with pytest.raises(ValueError, match="start_sec must be < end_sec"):
        archive_db.set_moment_verdict(PLATFORM, VIDEO_ID, 2.0, 1.0, "keep")

    for start, end, verdict, reason in (
        (1.0, 2.0, "maybe", "Invalid verdict"),
        (2.0, 1.0, "keep", "start_sec must be < end_sec"),
    ):
        with pytest.raises(HTTPException) as caught:
            _post(start, end, verdict)
        assert caught.value.status_code == 400, "a bad verdict is a client error"
        assert reason in str(caught.value.detail), "the 400 must name why"
    assert archive_db.moment_verdicts_for(PLATFORM, VIDEO_ID) == []


def test_get_shows_a_verdict_posted_after_the_first_get(monkeypatch):
    """Arm (c): the detector memo hits, but verdicts are read fresh every GET."""
    detector_calls = {"n": 0}

    def _fake_detect(platform: str, video_id: str, duration_sec):
        detector_calls["n"] += 1
        return {"moments": [{"start_sec": 10.0, "end_sec": 20.0}], "title": "t"}

    monkeypatch.setattr(preview.moments, "detect", _fake_detect)

    first = asyncio.run(preview.preview_moments(PLATFORM, VIDEO_ID, None))
    assert first["verdicts"] == []

    stored = _post(10.0, 20.0, "reject", "bad cut")
    assert stored == {
        "platform": PLATFORM,
        "video_id": VIDEO_ID,
        "start_sec": 10.0,
        "end_sec": 20.0,
        "verdict": "reject",
        "note": "bad cut",
    }

    second = asyncio.run(preview.preview_moments(PLATFORM, VIDEO_ID, None))
    assert detector_calls["n"] == 1, "the 30 s detector memo really did hit"
    assert second["verdicts"] == [
        {
            "start_sec": 10.0,
            "end_sec": 20.0,
            "verdict": "reject",
            "note": "bad cut",
        }
    ], "a POST inside the memo window must still be visible on the next GET"

    _post(10.0, 20.0, "unset")
    third = asyncio.run(preview.preview_moments(PLATFORM, VIDEO_ID, None))
    assert detector_calls["n"] == 1
    assert third["verdicts"] == [], "unset must clear the row from GET too"


def test_joiner_prints_support_and_refuses_a_rule_without_rejects(capsys):
    """Arm (d): keep/reject counts from the scratch DB; M == 0 refuses a rule."""
    archive_db.execute("DELETE FROM moment_verdicts")
    archive_db.set_moment_verdict(PLATFORM, VIDEO_ID, 1.0, 2.0, "keep", "z_high_pct ok")
    support, rules = tune.report_verdict_support([VIDEO], ["z_high_pct"])
    printed = capsys.readouterr().err
    assert "keep 1 / reject 0" in printed
    assert support == {
        "keep": 1,
        "reject": 0,
        "by_knob": {"z_high_pct": {"keep": 1, "reject": 0}},
    }
    assert rules == [], "no reject span means no tightening rule may be printed"
    assert "no reject spans" in printed

    archive_db.set_moment_verdict(
        PLATFORM, VIDEO_ID, 3.0, 4.0, "reject", "z_high_pct too loose"
    )
    support, rules = tune.report_verdict_support([VIDEO], ["z_high_pct"])
    printed = capsys.readouterr().err
    assert "keep 1 / reject 1" in printed
    assert support["keep"] == 1 and support["reject"] == 1
    assert rules == [{"tunable": "z_high_pct", "direction": "tighten", "support": 1}]
    assert "rule tighten z_high_pct" in printed
    assert "set_moment_verdict(" not in _SCRIPT.read_text(encoding="utf-8"), (
        "the joiner is a reader: it must never write verdicts"
    )
