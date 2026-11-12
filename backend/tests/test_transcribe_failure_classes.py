"""Failure-class treatment on the transcribe path — transient vs terminal.

Three classes were measured WRONG on the live archive (2026-11-09) and each
test below fails without its fix:

1. A NETWORK-shaped yt-dlp fetch failure was parked as a final verdict. Both
   fetch sites re-raise the raw exception for the retry machinery, and
   archive_db.update_job reads the substring "DownloadError" in
   archive_jobs.error as terminal — so the class name alone parked a
   transient failure on its FIRST attempt (3 live rows:
   "DownloadError: ... unable to download video data: HTTP Error 403").

2. `_resolve_job_language` preferred videos.channel_language over the VIDEO's
   own videos.original_language. 3 706 live videos carry
   original_language='pt' with channel_language='en' and a 40-video sample of
   that set is 35/40 Portuguese by transcript text, so the channel stamp — the
   one the ASR language and every new transcripts.lang row was resolved from —
   is the wrong side.

3. An UNAVAILABLE ENGINE (no sherpa-onnx, VODRIP_PARAAKEET=0, free VRAM under
   the floor) charged the attempt budget, so the row reached max_attempts and
   nothing could revive it: no path resets a transcribe job's attempts. The
   code promised "the scheduler's hourly drain picks it back up ... after
   attempts reset" and that reset does not exist.

No network, no models: yt-dlp's download is monkeypatched, the DB is a fresh
temp VODRIP_ARCHIVE_DB.
"""
from __future__ import annotations

import os
import pathlib
import tempfile

import pytest

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="archive-transcribe-failclass-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")

from yt_dlp.utils import DownloadError  # noqa: E402

from services import archive_db  # noqa: E402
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


def _queued_job(job_id: str = "transcribe-youtube-abc",
                platform: str = "youtube", video_id: str = "abc") -> None:
    archive_db.enqueue_job(job_id, "transcribe", platform, video_id)


def _row(job_id: str) -> dict:
    return dict(archive_db.query("SELECT * FROM archive_jobs WHERE id = ?", (job_id,))[0])


# --- 1. transient fetch failure is retried, not parked ----------------------

_TERMINAL_MARKERS = (
    "DownloadError", "FileNotFound", "archive-file-missing",
    "no HLS source", "ASR unsupported", "ASR unavailable",
)


def test_network_download_failure_is_classified_transient():
    """The measured 403 transfer failure is NETWORK-shaped, not a verdict."""
    exc = DownloadError(
        "ERROR: unable to download video data: HTTP Error 403: Forbidden"
    )
    assert at._is_transient_download_error(exc) is True


def test_a_format_verdict_stays_permanent():
    """The other arm: "Requested format is not available" is a verdict about
    the video (retrying re-fetches the same formats), so it must NOT be swept
    into the transient class — 17 live rows depend on that."""
    exc = DownloadError(
        "ERROR: [youtube] zuM-tAgcuJw: Requested format is not available. "
        "Use --list-formats for a list of available formats"
    )
    assert at._is_transient_download_error(exc) is False


def test_the_wrapper_carries_no_terminal_marker():
    """The mechanism: archive_db.update_job keys on the error TEXT, and
    `f"{type(exc).__name__}: {exc}"` for a yt-dlp failure IS "DownloadError:
    ..." — the class-name copy would re-create the defect. The builder must
    drop that token and keep the reason."""
    source = DownloadError(
        "ERROR: unable to download video data: HTTP Error 503: Service Unavailable"
    )
    exc = at._transient_fetch_error(source)
    text = f"{type(exc).__name__}: {exc}"
    for marker in _TERMINAL_MARKERS:
        assert marker not in text, f"{marker!r} would park the row: {text!r}"
    assert "HTTP Error 503" in text, "the yt-dlp reason must survive verbatim"


def test_prefetch_wraps_the_transient_error(monkeypatch):
    """The live fetch path (the pool prefetch) raises the wrapper, not the raw
    DownloadError, for a network failure."""
    def _boom(*a, **kw):
        raise DownloadError(
            "ERROR: unable to download video data: HTTP Error 403: Forbidden"
        )

    monkeypatch.setattr(
        "services.archive_ytdlp.download_bestaudio", _boom, raising=True,
    )
    monkeypatch.setattr(
        "services.archive_ytdlp._is_permanent_download_error", lambda e: False,
        raising=True,
    )
    stash: dict = {}
    with pytest.raises(at._YoutubeTransientFetch) as info:
        at._prefetch_youtube_audio("abc", stash, None)
    assert "403" in str(info.value)


def test_prefetch_keeps_the_permanent_error_terminal(monkeypatch):
    """A coded verdict keeps the raw DownloadError, so update_job parks it."""
    def _boom(*a, **kw):
        raise DownloadError(
            "ERROR: [youtube] abc: Requested format is not available"
        )

    monkeypatch.setattr(
        "services.archive_ytdlp.download_bestaudio", _boom, raising=True,
    )
    monkeypatch.setattr(
        "services.archive_ytdlp._is_permanent_download_error", lambda e: False,
        raising=True,
    )
    with pytest.raises(DownloadError) as info:
        at._prefetch_youtube_audio("abc", {}, None)
    assert not isinstance(info.value, at._YoutubeTransientFetch)


def test_update_job_requeues_the_wrapper_and_parks_the_raw_error(scratch_db):
    """End to end through the real classifier: the wrapper requeues with a
    backoff deadline, the raw yt-dlp error parks."""
    _queued_job("transcribe-youtube-transient")
    _queued_job("transcribe-youtube-permanent")
    archive_db.update_job("transcribe-youtube-transient", status="running")
    archive_db.update_job("transcribe-youtube-permanent", status="running")

    archive_db.update_job(
        "transcribe-youtube-transient", status="failed",
        error=(
            "YoutubeTransientFetch: transient audio fetch failure: ERROR: "
            "unable to download video data: HTTP Error 403: Forbidden"
        ),
    )
    archive_db.update_job(
        "transcribe-youtube-permanent", status="failed",
        error="DownloadError: ERROR: [youtube] abc: Requested format is not available",
    )

    transient = _row("transcribe-youtube-transient")
    permanent = _row("transcribe-youtube-permanent")
    assert transient["status"] == "queued", transient
    assert transient["next_retry_at"], "a transient failure must come back on a deadline"
    assert permanent["status"] == "failed", permanent


# --- 2. the video's own language clue beats a stale channel stamp ----------

def _video_with(platform_id: str, *, channel: str, channel_lang: str | None,
                original_lang: str | None) -> None:
    archive_db.upsert_video({
        "platform": "youtube",
        "video_id": platform_id,
        "channel": channel,
        "title": f"t {platform_id}",
        "started_at": "2026-08-01T00:00:00Z",
        "kind": "vod",
        "duration_sec": 600.0,
        "original_language": original_lang,
    })
    if channel_lang:
        archive_db.set_channel_language("youtube", channel, channel_lang)


def test_video_clue_wins_over_a_stale_channel_stamp(scratch_db, monkeypatch):
    """Measured shape: channel_language='en', original_language='pt'."""
    _video_with("pt1", channel="gaveta", channel_lang="en", original_lang="pt")
    monkeypatch.setattr(
        "deps.settings_mgr",
        type("S", (), {"get": staticmethod(lambda: type(
            "Cfg", (), {"channel_asr_languages": {}, "asr_language": "auto"})())})(),
        raising=False,
    )
    assert at._resolve_job_language("youtube", "pt1") == "pt"


def test_explicit_override_still_beats_both(scratch_db, monkeypatch):
    """The user's per-channel override outranks every inferred clue."""
    _video_with("pt2", channel="gaveta", channel_lang="en", original_lang="pt")
    monkeypatch.setattr(
        "deps.settings_mgr",
        type("S", (), {"get": staticmethod(lambda: type(
            "Cfg", (), {"channel_asr_languages": {"gaveta": "Spanish"},
                        "asr_language": "auto"})())})(),
        raising=False,
    )
    assert at._resolve_job_language("youtube", "pt2") == "es"


def test_no_video_clue_falls_back_to_the_channel_stamp(scratch_db, monkeypatch):
    """A Twitch/Kick row (original_language always NULL) is unchanged."""
    archive_db.upsert_video({
        "platform": "twitch", "video_id": "tw1", "channel": "cellbit",
        "title": "t", "started_at": "2026-08-01T00:00:00Z", "kind": "vod",
        "duration_sec": 600.0,
    })
    archive_db.set_channel_language("twitch", "cellbit", "pt")
    monkeypatch.setattr(
        "deps.settings_mgr",
        type("S", (), {"get": staticmethod(lambda: type(
            "Cfg", (), {"channel_asr_languages": {}, "asr_language": "auto"})())})(),
        raising=False,
    )
    assert at._resolve_job_language("twitch", "tw1") == "pt"


# --- 3. an unavailable lane does not spend the attempt budget -------------

def test_lane_park_keeps_the_attempt_budget(scratch_db):
    """The row parks with its message but attempts does not move, so the
    scheduler's `attempts < max_attempts` pass can still re-queue it — the
    revival path that did not exist before."""
    _queued_job("transcribe-twitch-lane", platform="twitch", video_id="lane")
    job = "transcribe-twitch-lane"
    archive_db.update_job(job, status="running")
    before = _row(job)
    assert before["status"] == "running"
    assert int(before["attempts"] or 0) == 0

    at._park_lane_unavailable(job, "ASR unavailable: free VRAM is below the floor")

    after = _row(job)
    assert after["status"] == "failed", after
    assert "ASR unavailable" in (after["error"] or "")
    assert int(after["attempts"] or 0) == int(before["attempts"] or 0), (
        "a lane verdict must not spend the attempt budget"
    )
    assert int(after["attempts"] or 0) < int(after["max_attempts"] or 0)


def test_lane_unavailable_through_process_job(scratch_db, monkeypatch):
    """The WIRING, not just the helper: a real _process_job run whose engine
    probe fails must park without spending an attempt. This is the arm that
    re-injecting the old `update_job(... 'failed')` call site turns RED."""
    job_id = "transcribe-twitch-lane2"
    _queued_job(job_id, platform="twitch", video_id="lane2")
    archive_db.update_job(job_id, status="running")
    before = _row(job_id)

    monkeypatch.setattr(at, "_resolve_job_language", lambda *a, **k: None)
    monkeypatch.setattr(at, "_has_local_archive", lambda *a, **k: True)

    def _boom(_lang):
        raise at._AsrLaneUnavailable(
            "ASR unavailable: the parakeet engine (sherpa-onnx) is not importable"
        )

    monkeypatch.setattr(at, "_job_engine", _boom)

    result = at._process_job(dict(before))
    assert "ASR unavailable" in result.get("error", ""), result

    after = _row(job_id)
    assert after["status"] == "failed", after
    assert int(after["attempts"] or 0) == int(before["attempts"] or 0), (
        "the job-level handler must not charge an attempt for a lane verdict"
    )


def test_update_job_would_have_spent_it(scratch_db):
    """Contrast arm proving the defect the fix removes: the generic path
    charges an attempt on every 'failed' write."""
    _queued_job("transcribe-twitch-charged", platform="twitch", video_id="charged")
    job = "transcribe-twitch-charged"
    archive_db.update_job(job, status="running")
    archive_db.update_job(job, status="failed", error="ASR unavailable: no wheel")
    assert int(_row(job)["attempts"] or 0) == 1
