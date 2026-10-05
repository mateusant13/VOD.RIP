"""An age-gate park holds while the box is signed out; an ordinary captionless
verdict still expires on its cooldown.

The decision this pins. An age gate is CREDENTIAL-bound: YouTube answers
"Sign in to confirm your age" to an anonymous request and no anonymous client
passes it anymore, so a re-attempt while no session is configured cannot
succeed. The marker's 24h cooldown is right for an ordinary "no captions"
verdict (the uploader may add captions later, so re-test it) but for an age
gate it bought exactly one wasted fetch per video per day, forever, on a box
that is signed out by definition.

So: while signed out, an age-gate park outlives its cooldown and the sweep
pre-skips it; the moment a session exists, the park is released and the video
becomes a candidate again. This is the same call the transcribe lane already
made for the identical condition (archive_scheduler._requeue_failed_
transcribe_job keeps an age-gated job parked "while no session is configured").

The ordinary verdict keeps its TTL. If it silently inherited the hold, a video
whose captions were added after the marker would never be re-tested — trading
one invisible loop for a worse one.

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


@pytest.fixture()
def no_session(monkeypatch):
    import services.youtube_session as ys

    monkeypatch.setattr(ys, "youtube_session_configured", lambda: False, raising=False)


@pytest.fixture()
def signed_in(monkeypatch):
    import services.youtube_session as ys

    monkeypatch.setattr(ys, "youtube_session_configured", lambda: True, raising=False)


def _seed_expired(vid: str, kind: str | None) -> None:
    """Seed *vid* with a no-captions marker OLDER than the cooldown.

    An expired marker is the interesting case: before this change it was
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
def test_expired_age_gate_park_is_still_held_while_signed_out(no_session, kind):
    """THE decision: a 30-day-old age-gate park is STILL a park while signed
    out, so the sweep makes zero fetches for it."""
    _seed_expired(GATED, kind)
    _covered, marked = archive._deep_covered_ids([GATED])
    assert GATED in marked, (
        "an expired age-gate park must not become a re-attempt candidate while "
        "no authenticated session exists — the retry cannot pass the gate"
    )


def test_expired_age_gate_park_is_a_candidate_once_signed_in(signed_in):
    """The hold is not a permanent park: a session exists, so the ordinary
    cooldown applies and the un-park path can release it."""
    _seed_expired(GATED, CAPTIONS_PARK_AGE_GATE_NO_SESSION)
    _covered, marked = archive._deep_covered_ids([GATED])
    assert GATED not in marked, "with a session present the park must not hold"


def test_expired_ordinary_verdict_still_expires_while_signed_out(no_session):
    """The TTL must NOT extend to ordinary verdicts. If it did, a video whose
    captions were added after the marker would never be re-tested — a worse
    silent loop than the one this change removes."""
    _seed_expired(PLAIN, None)
    _covered, marked = archive._deep_covered_ids([PLAIN])
    assert PLAIN not in marked, (
        "an ordinary no-captions verdict must keep expiring so added captions "
        "are re-tested; only a credential-bound park holds"
    )


def test_fresh_age_gate_park_is_held_either_way(no_session, signed_in):
    """A FRESH park was already held by the cooldown; this must not regress
    when a session appears (the un-park releases it, not the probe)."""
    _seed_expired(GATED, CAPTIONS_PARK_AGE_GATE_NO_SESSION)
    now = datetime.now(timezone.utc).isoformat()
    archive_db.execute(
        "UPDATE videos SET captions_unavailable_at = ? "
        "WHERE platform = 'youtube' AND video_id = ?",
        (now, GATED),
    )
    _covered, marked = archive._deep_covered_ids([GATED])
    assert GATED in marked


def test_held_park_means_the_sweep_makes_zero_fetches(monkeypatch, fast_pace, no_session):
    """End-to-end: the held park is invisible to the sweep, which is the whole
    point — zero attempts, not one wasted fetch per day."""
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
    # The age-gated, expired, signed-out video is never fetched; the ordinary
    # expired verdict is a candidate again and IS fetched (correctly).
    assert GATED not in calls, (
        f"sweep re-attempted a held age-gate park {calls.count(GATED)} time(s)"
    )


def test_probe_failure_does_not_park_forever(monkeypatch):
    """A broken session probe must fall back to the OLD cooldown behaviour, not
    hold every age-gate park indefinitely on a misconfigured box."""
    import services.youtube_session as ys

    def _boom():
        raise RuntimeError("session probe unavailable")

    monkeypatch.setattr(ys, "youtube_session_configured", _boom, raising=False)
    assert archive._age_park_holds_while_signed_out() is False

    _seed_expired(GATED, CAPTIONS_PARK_AGE_GATE_NO_SESSION)
    _covered, marked = archive._deep_covered_ids([GATED])
    assert GATED not in marked