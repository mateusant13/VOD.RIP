"""ONE fetch per job — a doomed download must not be re-run by a second lane,
by the in-pass engine retry, or by the hourly scheduler requeue.

RED ARM (the defect this file pins): MEASURED in backend/logs/worker.log on
2026-11-09 for the SAME job id, twice, 10 s apart:

    02:18:44 ERROR services.ytdlp_guard: yt-dlp: ERROR: [youtube] U_d1pSDFdoY:
             Requested format is not available.
    02:18:54 ERROR services.ytdlp_guard: yt-dlp: ERROR: [youtube] U_d1pSDFdoY:
             Requested format is not available.
    02:18:54 WARNING __main__: transcribe job transcribe-youtube-U_d1pSDFdoY
             failed (yt-dlp): ...

The I/O-pool prefetch fetched once and its exception was swallowed at debug
level; _transcribe_youtube_captionless then saw no stashed wav and fetched
the same video AGAIN. Every terminal fetch failure (members-only, deleted,
private, "Requested format is not available") cost two extractions.

Also pinned here: the chat leg's permanent failure must leave a verdict that
survives the job row (before: chat-youtube-zJeYYFlGkwo failed 51 times with
the same members-only message because nothing marked the video terminal).

Run from backend/: python -m pytest tests/test_transcribe_fetch_once.py
"""
from __future__ import annotations

import os
import tempfile
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch

import pytest

_FETCH_DB = str(Path(tempfile.mkdtemp(prefix="fetch-once-")) / "archive.db")
_FETCH_APP = str(Path(tempfile.mkdtemp(prefix="fetch-once-app-")))
os.environ["VODRIP_ARCHIVE_DB"] = _FETCH_DB
os.environ["VODRIP_APP_DATA"] = _FETCH_APP

from services import archive_db, archive_scheduler, archive_transcribe  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _scratch_db():
    prev_db = os.environ.get("VODRIP_ARCHIVE_DB")
    prev_app = os.environ.get("VODRIP_APP_DATA")
    os.environ["VODRIP_ARCHIVE_DB"] = _FETCH_DB
    os.environ["VODRIP_APP_DATA"] = _FETCH_APP
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    archive_db.get_conn()
    yield
    for var, prev in (("VODRIP_ARCHIVE_DB", prev_db), ("VODRIP_APP_DATA", prev_app)):
        if prev is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = prev
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False


class _InlinePool:
    """A download pool that runs the submitted call on the calling thread.

    The real pool is a thread hop, which would make the fetch counter a race;
    the CONTRACT under test (one submit, one fetch) is identical.
    """

    def submit(self, fn, *args, **kwargs):
        fut: Future = Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001 — mirror executor semantics
            fut.set_exception(exc)
        return fut


def _seed_youtube_video(video_id: str, *, kind: str = "video") -> None:
    archive_db.upsert_video({
        "platform": "youtube", "video_id": video_id, "channel": "fetch-once",
        "title": f"fetch once {video_id}", "canonical_key": f"ck-{video_id}",
        "started_at": "2026-11-09T00:00:00Z", "kind": kind,
        "status": "ready", "archive_path": None,
    })


def _job_status(job_id: str) -> str:
    rows = archive_db.query("SELECT status FROM archive_jobs WHERE id = ?", (job_id,))
    return rows[0]["status"] if rows else None


def _job_error(job_id: str) -> str:
    rows = archive_db.query("SELECT error FROM archive_jobs WHERE id = ?", (job_id,))
    return (rows[0]["error"] or "") if rows else ""


# ---------------------------------------------------------------------------
# 1. Terminal fetch failure: exactly ONE extraction, job failed verbatim
# ---------------------------------------------------------------------------

def test_permanent_fetch_failure_runs_the_download_once():
    from yt_dlp.utils import DownloadError

    video_id = "vidfetchonce"
    _seed_youtube_video(video_id)
    job_id = f"transcribe-youtube-{video_id}"
    archive_db.enqueue_job(job_id, "transcribe", "youtube", video_id)
    message = (
        "ERROR: [youtube] vidfetchonce: Requested format is not available. "
        "Use --list-formats for a list of available formats"
    )
    calls: list[str] = []

    def _fake_download(vid, outdir, **kwargs):
        calls.append(vid)
        raise DownloadError(message)

    with patch.object(archive_transcribe, "youtube_gate_active", return_value=False), \
         patch.object(archive_transcribe, "_youtube_transcribe_verdict",
                      return_value="run-asr"), \
         patch.object(archive_transcribe, "_job_engine", return_value="parakeet"), \
         patch.object(archive_transcribe, "_get_download_pool",
                      return_value=_InlinePool()), \
         patch.object(archive_transcribe, "_governor_download_acquire",
                      return_value=True), \
         patch("services.archive_ytdlp.download_bestaudio", side_effect=_fake_download):
        archive_transcribe._process_job(
            {"id": job_id, "kind": "transcribe", "platform": "youtube",
             "video_id": video_id}
        )

    assert len(calls) == 1, (
        f"the audio fetch must happen ONCE per job, got {len(calls)} "
        "(prefetch + inline re-fetch is the defect)"
    )
    assert _job_status(job_id) == "failed"
    # The user-facing message keeps the real yt-dlp reason, verbatim.
    assert "Requested format is not available" in _job_error(job_id)


# ---------------------------------------------------------------------------
# 2. The engine retry must still exist, and must not re-fetch
# ---------------------------------------------------------------------------

def test_engine_failure_still_retries_once_and_reuses_the_fetch():
    video_id = "videngineretry"
    _seed_youtube_video(video_id)
    job_id = f"transcribe-youtube-{video_id}"
    archive_db.enqueue_job(job_id, "transcribe", "youtube", video_id)
    fetches: list[str] = []

    def _fake_download(vid, outdir, **kwargs):
        fetches.append(vid)
        path = Path(outdir) / "audio.webm"
        path.write_bytes(b"fake audio")
        return str(path)

    engine_calls: list[int] = []

    def _fake_captionless(vid, **kwargs):
        engine_calls.append(1)
        if len(engine_calls) == 1:
            raise RuntimeError("recognizer crash (engine, not fetch)")
        return {"segments": 1, "lang": "pt"}

    with patch.object(archive_transcribe, "youtube_gate_active", return_value=False), \
         patch.object(archive_transcribe, "_youtube_transcribe_verdict",
                      return_value="run-asr"), \
         patch.object(archive_transcribe, "_job_engine", return_value="parakeet"), \
         patch.object(archive_transcribe, "_get_download_pool",
                      return_value=_InlinePool()), \
         patch.object(archive_transcribe, "_governor_download_acquire",
                      return_value=True), \
         patch.object(archive_transcribe, "_transcribe_youtube_captionless",
                      side_effect=_fake_captionless), \
         patch.object(archive_transcribe, "optimize_fts", create=True), \
         patch("services.archive_ytdlp.download_bestaudio", side_effect=_fake_download):
        archive_transcribe._process_job(
            {"id": job_id, "kind": "transcribe", "platform": "youtube",
             "video_id": video_id}
        )

    assert len(engine_calls) == 2, "an ENGINE failure must still retry once"
    assert len(fetches) == 1, "the ENGINE retry must reuse the stashed audio"
    assert _job_status(job_id) == "done"


# ---------------------------------------------------------------------------
# 3. Chat: a permanent (localized) fetch failure leaves a terminal verdict
# ---------------------------------------------------------------------------

def test_chat_permanent_failure_marks_the_video_blocked():
    from yt_dlp.utils import DownloadError

    video_id = "vidmembersonly"
    _seed_youtube_video(video_id, kind="stream")
    job_id = f"chat-youtube-{video_id}"
    archive_db.enqueue_job(job_id, "chat", "youtube", video_id)
    message = (
        "ERROR: [youtube] vidmembersonly: Seja membro do canal para ter acesso "
        "a conteúdo exclusivo, como este vídeo, e a outros benefícios especiais."
    )

    with patch.object(archive_transcribe, "youtube_gate_active", return_value=False), \
         patch.object(archive_transcribe, "_pace_youtube_chat", return_value=None), \
         patch("services.archive_ytdlp.backfill_live_chat",
               side_effect=DownloadError(message)):
        archive_transcribe._process_job(
            {"id": job_id, "kind": "chat", "platform": "youtube",
             "video_id": video_id}
        )

    assert archive_db.video_transcript_kind("youtube", video_id) == "blocked", (
        "a members-only fetch failure is a verdict about the VIDEO — without it "
        "the producer leg re-enqueues the doomed job once an hour forever"
    )
    assert _job_status(job_id) == "failed"
    assert "Seja membro do canal" in _job_error(job_id), "verbatim reason kept"
    # Producer-side dedupe: the single predicate every lane consults.
    assert archive_scheduler._chat_job_guard("youtube", video_id) is True
    assert archive_scheduler._chat_job_guard(
        "youtube", video_id, retry_fresh_failed=True
    ) is True


def test_localized_permanent_markers_are_classified():
    from services.archive_ytdlp import _is_permanent_download_error
    from yt_dlp.utils import DownloadError

    for msg in (
        "ERROR: [youtube] x: Seja membro do canal para ter acesso a conteúdo exclusivo",
        "ERROR: [youtube] x: Este vídeo não está disponível",
    ):
        assert _is_permanent_download_error(DownloadError(msg)), msg
    # A transient failure stays transient — nothing may become terminal.
    assert not _is_permanent_download_error(
        DownloadError("ERROR: [youtube] x: HTTP Error 429: Too Many Requests")
    )
