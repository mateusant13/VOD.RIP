"""The stitch CLI must speak the real ``services.research.thread`` contract.

``scripts/vodrip-stitch.py`` maps ``--days``/``--platforms`` onto the service
keyword-only signature (``q``, ``platform``, ``date_from``, ``date_to``); a
``TypeError`` from that boundary is an internal defect, never BAD INPUT rc 2.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

for _var in (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_var, "2")

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from services import research  # noqa: E402


def _load_cli():
    """Load `scripts/vodrip-stitch.py` by path: `scripts/` is not a package."""
    path = ROOT / "scripts" / "vodrip-stitch.py"
    spec = importlib.util.spec_from_file_location("vodrip_stitch_cli", path)
    assert spec and spec.loader, path
    module = importlib.util.module_from_spec(spec)
    sys.modules["vodrip_stitch_cli"] = module
    spec.loader.exec_module(module)
    return module


cli = _load_cli()


def _recording_thread(calls: list, events: list[dict] | None = None):
    """Strict stand-in with the exact origin/main research.thread signature."""

    def thread(
        q: str,
        *,
        platform=None,
        channel=None,
        date_from=None,
        date_to=None,
        window_sec=None,
        max_hops=None,
        use_vector=True,
        refresh=False,
    ) -> dict:
        calls.append({
            "q": q,
            "platform": platform,
            "channel": channel,
            "date_from": date_from,
            "date_to": date_to,
            "window_sec": window_sec,
            "max_hops": max_hops,
            "use_vector": use_vector,
            "refresh": refresh,
        })
        return {"events": list(events or [])}

    return thread


def test_thread_call_maps_days_and_all_platforms_without_typeerror(monkeypatch):
    calls: list = []
    monkeypatch.setattr(research, "thread", _recording_thread(calls, [{"platform": "youtube"}]))

    events = cli._thread_events("faca amaldiçoada", 7, "youtube,twitch,kick")

    assert events == [{"platform": "youtube"}]
    assert len(calls) == 1
    call = calls[0]
    assert call["q"] == "faca amaldiçoada"
    assert call["platform"] is None
    assert call["date_from"] == (date.today() - timedelta(days=7)).isoformat()
    assert call["date_to"] == date.today().isoformat()
    assert call["channel"] is None


def test_single_platform_maps_to_thread_platform_keyword(monkeypatch):
    calls: list = []
    monkeypatch.setattr(research, "thread", _recording_thread(calls))

    cli._thread_events("q", 3, " Twitch ,")

    assert len(calls) == 1
    assert calls[0]["platform"] == "twitch"
    assert calls[0]["date_from"] == (date.today() - timedelta(days=3)).isoformat()
    assert calls[0]["date_to"] == date.today().isoformat()


def test_multiple_platforms_keep_twin_events_from_the_requested_set(monkeypatch):
    events = [
        {"platform": "youtube", "video_id": "yt"},
        {"platform": "twitch", "video_id": "tw", "source": "twin", "twin_of": "youtube/yt"},
        {"platform": "kick", "video_id": "kk", "source": "twin", "twin_of": "youtube/yt"},
    ]
    calls: list = []
    monkeypatch.setattr(research, "thread", _recording_thread(calls, events))

    kept = cli._thread_events("q", 7, "youtube,twitch")

    assert calls[0]["platform"] is None
    assert [e["video_id"] for e in kept] == ["yt", "tw"]


def test_typeerror_from_thread_is_typed_internal_not_bad_input(monkeypatch, capsys):
    def broken_thread(q, *, days=None, platforms=None):
        raise TypeError("legacy signature")

    monkeypatch.setattr(research, "thread", broken_thread)

    rc = cli.main(["stitch", "q", "--days", "7", "--json"])

    assert rc == 4
    err = capsys.readouterr().err
    assert "INTERNAL TYPE ERROR" in err
    assert "BAD INPUT" not in err


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
