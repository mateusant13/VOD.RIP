"""Review fixes (batch P1-2, P2-3, P2-4) around the transcribe audio path.

Covers:

  * P1-2: the fetch watchdog — a slow HLS/ffmpeg download refreshes the job
    row's heartbeat mid-run, so the 45 min reclaim window can never fire
    while a legitimate fetch is in flight; the transcribe stale window is
    now 45 min (was: 30 min == the fetch timeout, so a reclaim could
    double-download the same VOD);
  * P2-3: the Twitch chat sweep heartbeats BEFORE every page fetch — a
    429-stormed page (backoff sleeps) can no longer push the row past
    _CHAT_HEARTBEAT_STALE and let a second lane claim the job mid-sweep;
  * P2-4: the parakeet->whisper fallback reuses the audio downloaded by the
    first engine attempt (one HLS fetch for the whole job, not two).

No network: the fetch (sp.run / GQL playback / _post_comments_page) is
monkeypatched everywhere. Fresh VODRIP_ARCHIVE_DB per test.
"""
from __future__ import annotations

import os
import pathlib
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="archive-transcribe-download-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")

from services import archive_db  # noqa: E402  (env must be set first)
from services import archive_twitch  # noqa: E402
from services import archive_transcribe as at  # noqa: E402


@pytest.fixture
def scratch_db(monkeypatch, tmp_path):
    """Fresh archive DB per test; module connection rebound to tmp path."""
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    archive_db._conn = None
    archive_db._schema_ready = False


def _seed_twitch(vid: str, duration_sec: float = 600.0) -> None:
    archive_db.upsert_video({
        "platform": "twitch",
        "video_id": vid,
        "channel": "cellbit",
        "title": f"vod {vid}",
        "started_at": "2026-08-01T00:00:00Z",
        "kind": "vod",
        "duration_sec": duration_sec,
    })


def _iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).isoformat(timespec="seconds")


def _node(offset: float, text: str = "hi") -> dict:
    return {
        "id": f"c{int(offset)}",
        "contentOffsetSeconds": offset,
        "createdAt": "2026-08-01T20:00:00Z",
        "commenter": {"id": f"u{int(offset)}", "login": "lubu", "displayName": "lubu"},
        "message": {"fragments": [{"text": text}], "userBadges": []},
    }


# --- P1-2: fetch watchdog + widened reclaim window -------------------------


def test_fetch_heartbeat_watchdog_refreshes_job_mid_fetch(scratch_db, monkeypatch, tmp_path):
    """A slow ffmpeg HLS fetch must refresh the job row's heartbeat while
    it runs — the 45 min reclaim window can never fire mid-download."""
    _seed_twitch("hb-0001")
    job_id = "transcribe-twitch-hb-0001"
    archive_db.enqueue_job(job_id, "transcribe", "twitch", "hb-0001", priority=0)
    archive_db.update_job(job_id, status="running")
    at._job_id_tls.job_id = job_id
    try:
        monkeypatch.setattr(at, "_FETCH_HEARTBEAT_INTERVAL_S", 0.02)
        monkeypatch.setattr(
            "services.twitch_gql_service.get_vod_playback_sync",
            lambda video_id: (
                "http://hls.test/master.m3u8",
                {"Origin": "https://www.twitch.tv"},
                [{"name": "audio_only", "tbr": 128, "url": "http://hls.test/a.m3u8"}],
            ),
        )

        # The seam moved when the fetch gained a stall watchdog: the pull is
        # launched by `_run_fetch_child` (Popen + poll loop), not by `sp.run`, so
        # patching `sp.run` let a REAL ffmpeg run against http://hls.test and the
        # arm failed on DNS ("Failed to resolve hostname hls.test"). Measured
        # 2026-11-09 by running this file. Patching the child runner keeps the
        # arm about the WATCHDOG, which is what it asserts.
        def fake_fetch(cmd, timeout, watch_path=None, **_kw):
            time.sleep(0.15)  # a throttled CDN — the pull blocks for 150 ms
            pathlib.Path(watch_path or cmd[-1]).write_bytes(b"\x00" * 64)
            return 0, b""

        monkeypatch.setattr(at, "_run_fetch_child", fake_fetch)
        # Backdate the heartbeat: the watchdog (not the claim-time stamp)
        # must be what refreshes it during the fetch.
        stale = _iso(timedelta(minutes=-40))
        archive_db.execute(
            "UPDATE archive_jobs SET heartbeat=?, updated_at=? WHERE id=?",
            (stale, stale, job_id),
        )

        at._fetch_remote_audio("twitch", "hb-0001", "cellbit", tmp_path / "a.flac")

        row = archive_db.query(
            "SELECT heartbeat FROM archive_jobs WHERE id=?", (job_id,)
        )[0]
        assert row["heartbeat"] and row["heartbeat"] > stale, (
            "the watchdog must refresh the job row while the fetch is in flight"
        )
    finally:
        at._job_id_tls.job_id = None


def test_transcribe_reclaim_window_is_45min(scratch_db):
    """The 45 min constant governs 'chat' and every other kind; a TRANSCRIBE
    row is governed by its WORK mark inside `_TRANSCRIBE_WORK_WINDOW_S`.

    2026-11-09: the transcribe cap stopped counting a row whose work mark is
    older than 1500 s (worker_server.JOB_LIVENESS_BOUND_S 1350 + 150 margin), so
    the reclaim has to use the SAME window — otherwise the cap frees the lane
    and the reclaim keeps the row for another 20 minutes, and the next claim
    starts a SECOND row instead of recovering the first. This test pins both:
    the constant stays 45 min for the kinds it still governs, and the transcribe
    row is reclaimable exactly when its work mark leaves the work window.
    """
    assert at._STALE_JOB_TIMEDELTA == timedelta(minutes=45), (
        "the chat/reclaim window must exceed the 30 min fetch timeout"
    )
    window = at._TRANSCRIBE_WORK_WINDOW_S
    assert window == 1500.0, "the work window is derived: 1350 s + 150 s margin"
    _seed_twitch("wnd-0001")
    job_id = "transcribe-twitch-wnd-0001"
    archive_db.enqueue_job(job_id, "transcribe", "twitch", "wnd-0001", priority=0)
    archive_db.update_job(job_id, status="running")

    # Inside the window: THREE stamps backdated together — heartbeat, updated_at
    # and the work mark. Backdating only the heartbeat would leave the work mark
    # at claim time, and the row would (correctly) still hold the lane.
    inside = _iso(timedelta(seconds=-(window - 60.0)))
    archive_db.execute(
        "UPDATE archive_jobs SET heartbeat=?, updated_at=?, work_heartbeat=? WHERE id=?",
        (inside, inside, inside, job_id),
    )
    assert at._claim_next_job() is None, (
        "a row whose work mark is INSIDE its window is live work — must NOT be reclaimed"
    )

    outside = _iso(timedelta(seconds=-(window + 60.0)))
    archive_db.execute(
        "UPDATE archive_jobs SET heartbeat=?, updated_at=?, work_heartbeat=? WHERE id=?",
        (outside, outside, outside, job_id),
    )
    claimed = at._claim_next_job()
    assert claimed is not None and claimed["id"] == job_id, (
        "past the WORK window a wedged transcribe job IS reclaimed"
    )


# --- P2-3: chat sweep heartbeats BEFORE every page fetch -------------------


def test_chat_backfill_heartbeats_before_page_fetch(scratch_db, monkeypatch):
    """A stormed page (long backoff inside the fetch) must find the job row
    already refreshed by the pre-fetch heartbeat — a stale row could
    otherwise be claimed by a second lane mid-sweep."""
    _seed_twitch("hbch-0001", duration_sec=600.0)
    job_id = "tw-backfill-hbch-0001"
    archive_db.enqueue_job(job_id, "chat", "twitch", "hbch-0001")
    archive_db.update_job(job_id, status="running")
    # 19 min stale heartbeat: inside the 20 min _CHAT_HEARTBEAT_STALE window,
    # but ONLY the pre-fetch heartbeat keeps it fresh through the storm.
    stale = _iso(timedelta(minutes=-19))
    archive_db.execute(
        "UPDATE archive_jobs SET heartbeat=?, updated_at=? WHERE id=?",
        (stale, stale, job_id),
    )

    seen = {"fetches": 0, "hb_at_first_fetch": None}

    def fake_page(vid, offset, size, **kw):
        seen["fetches"] += 1
        if seen["fetches"] == 1:
            row = archive_db.query(
                "SELECT heartbeat FROM archive_jobs WHERE id=?", (job_id,)
            )[0]
            seen["hb_at_first_fetch"] = row["heartbeat"]
        time.sleep(0.05)  # the storm: no stored-row progress while fetching
        return [_node(5.0), _node(10.0)]

    monkeypatch.setattr(archive_twitch, "_post_comments_page", fake_page)
    archive_twitch._backfill_locked(
        job_id, "hbch-0001", "cellbit", 0.0, 600.0,
        max_messages=2, page_size=2, seed_offset_sec=None,
        progress_cb=None, interactive=False,
    )

    hb = seen["hb_at_first_fetch"]
    assert hb and hb > stale, (
        "P2-3: the pre-fetch heartbeat must refresh the row before the page fetch"
    )
    row = archive_db.query(
        "SELECT heartbeat, status FROM archive_jobs WHERE id=?", (job_id,)
    )[0]
    assert row["heartbeat"] > stale and row["status"] == "done"


# --- P2-4: whisper fallback reuses the downloaded audio --------------------


def test_whisper_fallback_reuses_downloaded_audio(scratch_db, monkeypatch):
    """parakeet fails mid-job -> whisper retries the SAME job — the audio
    downloaded for the first attempt must be reused, not fetched twice."""
    _seed_twitch("reuse-0001")
    job_id = "transcribe-twitch-reuse-0001"
    archive_db.enqueue_job(job_id, "transcribe", "twitch", "reuse-0001", priority=0)

    calls = {"fetch": 0, "core": 0}
    fetch_outdirs = []

    def fake_fetch(platform, video_id, channel, out_wav, job_id=None):
        calls["fetch"] += 1
        fetch_outdirs.append(out_wav.parent)
        out_wav.write_bytes(b"\x00" * 64)

    monkeypatch.setattr(at, "_fetch_remote_audio", fake_fetch)
    monkeypatch.setattr(at, "_should_shard", lambda path, ffmpeg_bin=None: False)
    monkeypatch.setattr(at, "_job_engine", lambda language: "parakeet")
    monkeypatch.setattr(at, "_resolve_job_language", lambda p, v: None)

    def fake_core(platform, video_id, audio_path, language, progress_cb, events_cb,
                  t0, sharded=False, shard_dir=None):
        calls["core"] += 1
        if calls["core"] == 1:
            raise RuntimeError("parakeet decode error: index out of range")
        return {"segments": 5, "lang": "pt"}

    monkeypatch.setattr(at, "_transcribe_audio_source", fake_core)

    stats = at._process_job({
        "id": job_id, "kind": "transcribe",
        "platform": "twitch", "video_id": "reuse-0001",
    })

    assert calls["core"] == 2, "parakeet fails once, whisper succeeds"
    assert calls["fetch"] == 1, (
        "P2-4: the whisper retry must reuse the stashed audio — one fetch per job"
    )
    assert stats["segments"] == 5
    assert not fetch_outdirs[0].exists(), "the job-level finally releases the stash dir"
    job = archive_db.latest_job("twitch", "reuse-0001", kind="transcribe")
    assert job is not None and job["status"] == "done"
