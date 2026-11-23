"""An age-gate park holds for good; an ordinary captionless verdict still expires.

Owner decision 2026-11-23: using the user's cookies on an age-restricted video
risks their account, so VOD.RIP never does it. The age-gate park therefore does
not expire when a session appears — there is no un-park path and no session
probe in the sweep. The marker's 24h cooldown remains right for an ordinary
"no captions" verdict (the uploader may add captions later, so re-test it).

Seams monkeypatched (_deep_enumerate / _deep_fetch_transcript) — no network.

Run from backend/: python -m pytest tests/test_age_park_holds_while_signed_out.py
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

from routers import archive
from services import archive_db

from services.archive_db import (
    CAPTIONS_PARK_AGE_GATE_NO_SESSION,
    CAPTIONS_PARK_AGE_GATE_SESSION_REJECTED,
)

GATED = "VzuPKrGl0z8"      # age-gated in the field
PLAIN = "aaaaaaaaaaa"      # ordinary captionless verdict


def _video(vid: str, created: str = "2024-01-03T00:00:00+00:00") -> dict:
    return {
        "id": vid,
        "title": "t",
        "url": f"https://www.youtube.com/watch?v={vid}",
        "created_at": created,
        "channel": "deepchan",
        "content_kind": "video",
        "duration": 60,
        "duration_string": "1:00",
        "views": 10,
        "thumbnail_url": None,
    }


@pytest.fixture()
def fast_pace(monkeypatch):
    monkeypatch.setattr(archive, "_DEEP_MIN_GAP_S", 0.0)


@pytest.fixture(autouse=True)
def isolate_deep_jobs():
    """Deep jobs are module-global; the markers are PERSISTED, so clear both —
    one test's park would otherwise pre-skip the next test's video."""
    def _clear() -> None:
        with archive._deep_jobs_lock:
            archive._deep_jobs.clear()
        try:
            archive_db.execute(
                "UPDATE videos SET captions_unavailable_at = NULL, "
                "captions_unavailable_kind = NULL WHERE platform = 'youtube'"
            )
        except Exception:  # noqa: BLE001 — schema probe, never a test failure
            pass

    _clear()
    yield
    with archive._deep_jobs_lock:
        for j in archive._deep_jobs.values():
            j["cancel"].set()
    _clear()


def _seed_expired(vid: str, kind: str | None) -> None:
    """Seed *vid* with a no-captions marker OLDER than the cooldown.

    An expired marker is the interesting case: under the old TTL it was
    automatically a re-attempt candidate.
    """
    archive._deep_seed_video_rows("deepchan", [_video(vid)])
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    archive_db.execute(
        "UPDATE videos SET captions_unavailable_at = ?, captions_unavailable_kind = ? "
        "WHERE platform = 'youtube' AND video_id = ?",
        (old, kind, vid),
    )
    assert archive_db.captions_unavailable_at("youtube", vid), "seed failed"


@pytest.mark.parametrize(
    "kind", [CAPTIONS_PARK_AGE_GATE_NO_SESSION, CAPTIONS_PARK_AGE_GATE_SESSION_REJECTED]
)
def test_expired_age_gate_park_is_still_held(kind):
    """A 30-day-old age-gate park is STILL a park: zero fetches, any session."""
    _seed_expired(GATED, kind)
    _covered, marked = archive._deep_covered_ids([GATED])
    assert GATED in marked, "an age-gate park must never become a re-attempt candidate"


def test_expired_age_gate_park_is_not_rearmed_by_a_session(monkeypatch):
    """A signed-in session does not make the sweep spend cookies on the gate."""
    import services.youtube_session as ys

    monkeypatch.setattr(ys, "youtube_session_configured", lambda: True, raising=False)
    _seed_expired(GATED, CAPTIONS_PARK_AGE_GATE_NO_SESSION)
    _covered, marked = archive._deep_covered_ids([GATED])
    assert GATED in marked, "a session must not release or expire the age-gate park"


def test_expired_ordinary_verdict_still_expires():
    """Only the age-gate kind holds; ordinary verdicts keep their TTL."""
    _seed_expired(PLAIN, None)
    _covered, marked = archive._deep_covered_ids([PLAIN])
    assert PLAIN not in marked, (
        "an ordinary no-captions verdict must keep expiring so added captions "
        "are re-tested; only an age-gate park holds"
    )


def test_fresh_age_gate_park_is_held():
    """The fresh park was already held by the cooldown; that must not regress."""
    _seed_expired(GATED, CAPTIONS_PARK_AGE_GATE_NO_SESSION)
    now = datetime.now(timezone.utc).isoformat()
    archive_db.execute(
        "UPDATE videos SET captions_unavailable_at = ? "
        "WHERE platform = 'youtube' AND video_id = ?",
        (now, GATED),
    )
    _covered, marked = archive._deep_covered_ids([GATED])
    assert GATED in marked


def test_held_park_means_the_sweep_makes_zero_fetches(monkeypatch, fast_pace):
    """End-to-end: the held park is invisible to the sweep — zero attempts."""
    _seed_expired(GATED, CAPTIONS_PARK_AGE_GATE_NO_SESSION)
    calls: list[str] = []

    def fetcher(vid: str) -> dict:
        calls.append(vid)
        return {"url": "", "lang": None, "source": None, "has_subtitles": False, "rows": []}

    videos = [_video(GATED), _video(PLAIN)]
    monkeypatch.setattr(archive, "_deep_enumerate", lambda handle: (videos, False, len(videos)))
    monkeypatch.setattr(archive, "_deep_fetch_transcript", fetcher)

    job_id = asyncio.run(
        archive.archive_search_deep_start(
            archive.DeepSearchRequest(channel="deepchan", query="cesar")
        )
    )["job_id"]
    for _ in range(400):
        with archive._deep_jobs_lock:
            job = dict(archive._deep_jobs[job_id])
        if job["status"] != "running":
            break
        time.sleep(0.025)
    else:
        raise AssertionError("deep job did not settle in 10s")

    assert job["status"] == "done"
    assert GATED not in calls, (
        f"sweep re-attempted a held age-gate park {calls.count(GATED)} time(s)"
    )
    # The ordinary expired verdict is a candidate again and IS fetched.
    assert PLAIN in calls


def test_probe_failure_cannot_release_a_park(monkeypatch):
    """A broken session probe cannot re-arm an age gate: no probe, no risk."""
    import services.youtube_session as ys

    def _boom():
        raise RuntimeError("session probe unavailable")

    monkeypatch.setattr(ys, "youtube_session_configured", _boom, raising=False)
    assert not hasattr(archive, "_age_park_holds_while_signed_out")

    _seed_expired(GATED, CAPTIONS_PARK_AGE_GATE_NO_SESSION)
    _covered, marked = archive._deep_covered_ids([GATED])
    assert GATED in marked
