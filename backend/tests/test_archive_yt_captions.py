"""YT captions-first slice — /api/settings roundtrip for yt_subtitles_first,
the ASR skip guard (captions present + toggle on -> no model load), and
the caption fetch format fallback (vtt 429 -> json3) with json3/srv3 parsing.

Scratch env only: the shared settings manager is redirected to a temp file,
the archive DB is rebound to a temp DB per module, and ASR never runs
(transcribe_video / _transcribe_youtube_captionless / _job_engine are
patched — dispatch tests are hermetic, never depending on the real engine
probe).

Run from backend/: python -m pytest tests/test_archive_yt_captions.py
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app import app
from deps import settings_mgr
from models.schemas import AppSettings
from services import archive_db, archive_transcribe, archive_ytdlp


@pytest.fixture(scope="module", autouse=True)
def _captions_scratch_db():
    """Rebind the shared archive conn to THIS module's scratch DB (same
    pattern as test_archive_retention) and restore the env after."""
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(
        Path(tempfile.mkdtemp(prefix="yt-captions-test-")) / "archive.db")
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev
    archive_db._conn = None
    archive_db._schema_ready = False


@pytest.fixture(autouse=True)
def _reset_settings(tmp_path):
    """Redirect the shared settings manager to a scratch file (no real
    %APPDATA% writes; mirrors test_whisper_model_settings)."""
    original_file = settings_mgr._settings_file
    original_dir = settings_mgr._settings_dir
    scratch_dir = tmp_path / "VOD.RIP"
    scratch_dir.mkdir(parents=True, exist_ok=True)
    settings_mgr._settings_dir = scratch_dir
    settings_mgr._settings_file = scratch_dir / "settings.json"
    settings_mgr._settings = AppSettings()
    yield
    settings_mgr._settings_file = original_file
    settings_mgr._settings_dir = original_dir


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


# --- /api/settings roundtrip ------------------------------------------------

@pytest.mark.asyncio
async def test_yt_subtitles_first_roundtrip(client):
    resp = await client.get("/api/settings", timeout=10.0)
    assert resp.status_code == 200
    assert resp.json()["yt_subtitles_first"] is True, "default must be captions-first"

    resp = await client.post("/api/settings", json={"yt_subtitles_first": False}, timeout=10.0)
    assert resp.status_code == 200
    assert resp.json()["yt_subtitles_first"] is False

    resp = await client.get("/api/settings", timeout=10.0)
    assert resp.status_code == 200
    assert resp.json()["yt_subtitles_first"] is False, "toggle must persist"

    resp = await client.post("/api/settings", json={"yt_subtitles_first": True}, timeout=10.0)
    assert resp.status_code == 200
    assert resp.json()["yt_subtitles_first"] is True


# --- captions-first skip guard ---------------------------------------------

def _seed_job(platform: str, video_id: str) -> str:
    job_id = f"job-{platform}-{video_id}"
    archive_db.enqueue_job(job_id, "transcribe", platform, video_id)
    return job_id


def _job_status(job_id: str) -> str:
    rows = archive_db.query(
        "SELECT status FROM archive_jobs WHERE id = ?", (job_id,))
    return rows[0]["status"] if rows else None


def test_captions_first_skips_whisper_when_captions_exist(monkeypatch):
    """Toggle on + youtube + non-empty transcripts -> job done, whisper never runs."""
    archive_db.insert_transcript("youtube", "vid1", [
        {"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0, "text": "Não sei."},
    ])
    job_id = _seed_job("youtube", "vid1")
    with patch("deps.settings_mgr") as mgr, \
         patch.object(archive_transcribe, "transcribe_video",
                      side_effect=AssertionError("whisper must not run")) as tv:
        mgr.get.return_value = SimpleNamespace(yt_subtitles_first=True)
        stats = archive_transcribe._process_job({"id": job_id, "platform": "youtube", "video_id": "vid1"})
    assert stats["skipped"] == "captions-first"
    tv.assert_not_called()
    assert _job_status(job_id) == "done"


def test_captions_first_toggle_off_runs_whisper(monkeypatch):
    """Toggle OFF is the explicit override: youtube ALWAYS runs ASR (even a
    captionless video — the marker makes it an ASR candidate, audio is
    downloaded at transcribe time)."""
    archive_db.upsert_video({
        "platform": "youtube",
        "video_id": "vid2",
        "channel": "chan",
        "title": "t",
        "kind": "vod",
    })
    archive_db.mark_captions_unavailable("youtube", "vid2")
    job_id = _seed_job("youtube", "vid2")
    with patch("deps.settings_mgr") as mgr, \
         patch.object(archive_transcribe, "_job_engine", return_value="parakeet"), \
         patch.object(archive_transcribe, "_transcribe_youtube_captionless",
                      return_value={"segments": 1}) as tv:
        mgr.get.return_value = SimpleNamespace(yt_subtitles_first=False)
        stats = archive_transcribe._process_job({"id": job_id, "platform": "youtube", "video_id": "vid2"})
    assert "skipped" not in stats
    tv.assert_called_once()
    assert _job_status(job_id) == "done"


def test_missing_archive_file_skips_gracefully(monkeypatch):
    """FileNotFoundError (no archived row / archive file evicted) -> failed
    job + skipped marker, no traceback-level error and nothing propagates
    out of _process_job. Runs on Twitch: file-less rows route through the
    at-transcribe-time downloader, which raises FileNotFoundError when the
    video is gone (or its audio is unreachable). YouTube ASR goes through
    the captionless download path (no local archive_path), covered in
    test_yt_transcribe_policy."""
    job_id = _seed_job("twitch", "vid-missing")
    with patch.object(
        archive_transcribe, "_job_engine", return_value="parakeet",
    ), patch.object(
        archive_transcribe, "_transcribe_remote_twitch_kick",
        side_effect=FileNotFoundError(
            f"archive file missing for twitch/vid-missing: {job_id}"),
    ) as remote:
        stats = archive_transcribe._process_job(
            {"id": job_id, "platform": "twitch", "video_id": "vid-missing"})
    assert stats["skipped"] == "archive-file-missing"
    remote.assert_called_once()
    assert _job_status(job_id) == "failed"


def test_captions_first_defaults_on_when_setting_absent(monkeypatch):
    """Old settings objects lack yt_subtitles_first -> treated as True
    (captions-first skip fires when caption rows exist)."""
    archive_db.insert_transcript("youtube", "vid3", [
        {"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0, "text": "legenda."},
    ])
    job_id = _seed_job("youtube", "vid3")
    with patch("deps.settings_mgr") as mgr, \
         patch.object(archive_transcribe, "transcribe_video",
                      side_effect=AssertionError("whisper must not run")) as tv:
        mgr.get.return_value = SimpleNamespace()
        stats = archive_transcribe._process_job({"id": job_id, "platform": "youtube", "video_id": "vid3"})
    assert stats["skipped"] == "captions-first"
    tv.assert_not_called()
    assert _job_status(job_id) == "done"


def test_captions_first_non_youtube_still_transcribes(monkeypatch):
    job_id = _seed_job("twitch", "vid4")
    with patch("deps.settings_mgr") as mgr, \
         patch.object(archive_transcribe, "_job_engine", return_value="parakeet"), \
         patch.object(archive_db, "transcript_for", return_value=[{"seg_idx": 0}]) as tf, \
         patch.object(archive_transcribe, "_transcribe_remote_twitch_kick",
                      return_value={"segments": 1}) as remote:
        mgr.get.return_value = SimpleNamespace(yt_subtitles_first=True)
        archive_transcribe._process_job({"id": job_id, "platform": "twitch", "video_id": "vid4"})
    tf.assert_not_called()
    remote.assert_called_once()
    assert _job_status(job_id) == "done"


def test_captions_first_no_captions_no_marker_waits(monkeypatch):
    """Toggle on + youtube + NO caption rows + NO availability marker ->
    the job is REQUEUED with 'waiting for caption decision' (never done,
    never ASR): the caption question is undetermined while the ingest leg
    is still extracting/retrying."""
    job_id = _seed_job("youtube", "vid5")
    with patch("deps.settings_mgr") as mgr, \
         patch.object(archive_transcribe, "_transcribe_youtube_captionless",
                      side_effect=AssertionError("ASR must not run")) as tv:
        mgr.get.return_value = SimpleNamespace(yt_subtitles_first=True)
        stats = archive_transcribe._process_job({"id": job_id, "platform": "youtube", "video_id": "vid5"})
    assert stats["requeued"] == "waiting-caption"
    tv.assert_not_called()
    assert _job_status(job_id) == "queued"
    row = archive_db.query(
        "SELECT error, next_retry_at FROM archive_jobs WHERE id = ?", (job_id,))[0]
    assert "waiting for caption decision" in row["error"]
    assert row["next_retry_at"] is not None, "must re-check after a delay"


# --- caption fetch format fallback + parsing -------------------------------

_JSON3 = (
    '{"events": ['
    '{"tStartMs": 18800, "dDurationMs": 7160, "segs": ['
    '{"utf8": "Não ", "tOffsetMs": 0},'
    '{"utf8": "somos ", "tOffsetMs": 346},'
    '{"utf8": "estranhos", "tOffsetMs": 692}]},'
    '{"tStartMs": 25960, "dDurationMs": 3000, "segs": [{"utf8": " "}]}'
    ']}'
)
_SRV3 = (
    '<?xml version="1.0" encoding="utf-8" ?>'
    '<timedtext format="3"><body>'
    '<p t="18800" d="7160"><s ac="0">Não </s><s t="346" ac="0">somos </s>'
    '<s t="692" ac="0">estranhos</s></p>'
    '<p t="25960" d="3000">Ih.</p>'
    '</body></timedtext>'
)
_INFO = {
    "id": "vid1",
    "automatic_captions": {
        "pt": [
            {"ext": "vtt", "url": "https://cap/vtt"},
            {"ext": "json3", "url": "https://cap/json3"},
        ],
        "en": [{"ext": "srv3", "url": "https://cap/srv3"}],
    },
}


class _Resp:
    def __init__(self, payload: bytes):
        self.payload = payload

    def read(self) -> bytes:
        return self.payload


class _HTTP429(Exception):
    code = 429


class _FakeYdl:
    """url -> bytes payload or exception; records every urlopen call."""

    def __init__(self, responses: dict):
        self.responses = responses
        self.calls: list[str] = []

    def urlopen(self, url: str):
        self.calls.append(url)
        got = self.responses[url]
        if isinstance(got, Exception):
            raise got
        return _Resp(got)


def test_caption_fetch_vtt_429_retries_then_falls_back_to_json3(monkeypatch):
    sleeps = []
    monkeypatch.setattr(archive_ytdlp.time, "sleep", sleeps.append)
    ydl = _FakeYdl({
        "https://cap/vtt": _HTTP429(),
        "https://cap/json3": _JSON3.encode("utf-8"),
        "https://cap/srv3": _HTTP429(),
    })
    lang, fmt, data = archive_ytdlp._fetch_caption(ydl, _INFO)
    assert (lang, fmt) == ("pt", "json3"), "429 on vtt must fall through to json3"
    assert ydl.calls.count("https://cap/vtt") == 2, "429 must be retried once"
    assert sleeps == [1.0], "backoff must run between the 429 attempts"
    segs = archive_ytdlp._parse_caption(fmt, data)
    assert segs[0]["start_sec"] == 18.8 and segs[0]["end_sec"] == 25.96
    assert segs[0]["text"] == "Não somos estranhos"


def test_caption_fetch_prefers_vtt_when_it_serves(monkeypatch):
    sleeps = []
    monkeypatch.setattr(archive_ytdlp.time, "sleep", sleeps.append)
    ydl = _FakeYdl({"https://cap/vtt": b"WEBVTT\n\n00:00:03.000 --> 00:00:20.470\nOi.\n"})
    lang, fmt, data = archive_ytdlp._fetch_caption(ydl, _INFO)
    assert (lang, fmt) == ("pt", "vtt")
    assert ydl.calls == ["https://cap/vtt"]
    assert sleeps == []
    segs = archive_ytdlp._parse_caption(fmt, data)
    assert segs[0]["text"] == "Oi."


def test_parse_json3_segments():
    segs = archive_ytdlp._parse_json3(_JSON3)
    assert len(segs) == 1, "filler events must be dropped"
    assert segs[0]["text"] == "Não somos estranhos"
    assert segs[0]["words"] == [
        {"word": "Não", "start": 18.8, "end": 19.146},
        {"word": "somos", "start": 19.146, "end": 19.492},
        {"word": "estranhos", "start": 19.492, "end": 25.96},
    ]


def test_parse_srv3_segments():
    segs = archive_ytdlp._parse_srv3(_SRV3)
    assert len(segs) == 2
    assert segs[0]["text"] == "Não somos estranhos"
    assert segs[0]["words"][0] == {"word": "somos", "start": 19.146, "end": 19.492}
    assert segs[1]["text"] == "Ih." and segs[1]["start_sec"] == 25.96


# --- speaker-turn markers ("&gt;&gt;" / ">>") must never reach segment text --

def test_parse_vtt_strips_speaker_turn_markers():
    vtt = (
        "WEBVTT\n\n"
        "00:00:00.000 --> 00:00:04.000\n"
        "&gt;&gt; E aí maranguap.\n\n"
        "00:00:04.000 --> 00:00:08.000\n"
        "velho. >> Nossa, &gt;&gt; suporte.\n"
    )
    segs = archive_ytdlp._parse_vtt(vtt)
    assert segs[0]["text"] == "E aí maranguap."
    assert segs[1]["text"] == "velho. Nossa, suporte."


def test_parse_vtt_drops_marker_only_cue():
    vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:04.000\n&gt;&gt;\n"
    assert archive_ytdlp._parse_vtt(vtt) == []


def test_parse_json3_strips_speaker_turn_markers():
    payload = (
        '{"events": [{"tStartMs": 0, "dDurationMs": 4000, "segs": ['
        '{"utf8": "&gt;&gt; "}, {"utf8": "E aí ", "tOffsetMs": 0},'
        '{"utf8": "maranguap", "tOffsetMs": 500}]}]}'
    )
    segs = archive_ytdlp._parse_json3(payload)
    assert segs[0]["text"] == "E aí maranguap"


def test_parse_srv3_strips_speaker_turn_markers():
    payload = (
        '<?xml version="1.0" encoding="utf-8" ?>'
        '<timedtext format="3"><body>'
        '<p t="0" d="4000">&gt;&gt; oi <s t="200">tudo</s> bem</p>'
        '</body></timedtext>'
    )
    segs = archive_ytdlp._parse_srv3(payload)
    assert segs[0]["text"] == "oi tudo bem"
def test_caption_speaker_markers_stripped():
    """YouTube ASR '>>' speaker markers never reach stored transcript text.

    The VTT payload ships them XML-escaped ('&gt;&gt;', '&amp;'); json3/srv3
    fallbacks can carry the marker raw. All three parsers must unescape and
    strip it at segment AND word level, keeping genuine '&' text.
    """
    vtt = (
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:04.000\n"
        "&gt;&gt; E aí maranguap.\n\n"
        "00:00:04.000 --> 00:00:07.000\n"
        "olha &gt;&gt; isso, R&amp;B &gt;&gt; e aí?\n"
    )
    segs = archive_ytdlp._parse_vtt(vtt)
    assert [s["text"] for s in segs] == ["E aí maranguap.", "olha isso, R&B e aí?"]

    json3 = (
        '{"events": [{"tStartMs": 1000, "dDurationMs": 3000, "segs": ['
        '{"utf8": ">> ", "tOffsetMs": 0}, {"utf8": "oi", "tOffsetMs": 200}]}]}'
    )
    segs = archive_ytdlp._parse_json3(json3)
    assert len(segs) == 1
    assert segs[0]["text"] == "oi"
    assert segs[0]["words"] == [{"word": "oi", "start": 1.2, "end": 4.0}]

    srv3 = (
        '<?xml version="1.0" encoding="utf-8" ?>'
        '<timedtext format="3"><body>'
        '<p t="1000" d="3000">&gt;&gt; <s t="200">oi</s></p>'
        "</body></timedtext>"
    )
    segs = archive_ytdlp._parse_srv3(srv3)
    assert len(segs) == 1
    assert segs[0]["text"] == "oi"
    assert segs[0]["words"] == [{"word": "oi", "start": 1.2, "end": 4.0}]

# --- caption body shape vs requested format (regression, 2026-10-06) -------
# Measured: the InnerTube ANDROID timedtext endpoint answered a fmt=vtt
# request with srv3 XML for every video probed (232 kB body,
# <timedtext format="3"> with <p>/<s> paragraphs). Dispatching on the
# REQUESTED fmt handed that XML to _parse_vtt, which found no WEBVTT header
# and returned []. /api/subtitles then answered 200 with has_subtitles=true
# and rows=[] -- the caption track was found, fetched, and silently dropped,
# indistinguishable from a caption-less video. These pin the PARSER to the
# BODY, not to the request.

_XML_SERVED_AS_VTT = (
    '<?xml version="1.0" encoding="utf-8" ?>'
    '<timedtext format="3">\n<head>\n<ws id="0"/>\n</head>\n<body>\n'
    '<w t="0" id="1" wp="1" ws="1"/>\n'
    '<p t="268080" d="3000" w="1"><s ac="0">Olha</s></p>\n'
    '<p t="297880" d="3000" w="1"><s ac="0">o jeito</s></p>\n'
    "</body></timedtext>"
)


def test_parse_caption_reads_srv3_xml_served_as_vtt():
    segs = archive_ytdlp._parse_caption("vtt", _XML_SERVED_AS_VTT)
    assert len(segs) == 2, (
        "srv3 XML served on a fmt=vtt entry must not parse to zero rows "
        "(this is the bug: 200 OK, has_subtitles=true, rows=[])"
    )
    assert segs[0]["text"] == "Olha"
    assert abs(segs[0]["start_sec"] - 268.08) < 0.01
    assert segs[1]["text"] == "o jeito"


def test_parse_caption_sniffer_leaves_a_matching_payload_alone():
    """Additive by construction: a body matching the request is unchanged."""
    vtt = "WEBVTT\n\n00:00:03.000 --> 00:00:20.470\nOi.\n"
    assert archive_ytdlp._parse_caption("vtt", vtt) == archive_ytdlp._parse_vtt(vtt)
    assert archive_ytdlp._parse_caption("json3", _JSON3) == archive_ytdlp._parse_json3(_JSON3)
    assert archive_ytdlp._parse_caption("srv3", _SRV3) == archive_ytdlp._parse_srv3(_SRV3)


def test_sniff_caption_format_uses_the_body_and_falls_back():
    assert archive_ytdlp._sniff_caption_format("WEBVTT\n", "srv3") == "vtt"
    assert archive_ytdlp._sniff_caption_format(
        '<?xml version="1.0"?><timedtext format="3"/>', "vtt") == "srv3"
    assert archive_ytdlp._sniff_caption_format(
        '<timedtext format="1"><body/></timedtext>', "vtt") == "srv3"
    assert archive_ytdlp._sniff_caption_format('{"events": []}', "vtt") == "json3"
    # unrecognised / empty bodies keep the requested format
    assert archive_ytdlp._sniff_caption_format("", "vtt") == "vtt"
    assert archive_ytdlp._sniff_caption_format("garbage", "json3") == "json3"


def test_payload_from_info_returns_rows_when_vtt_entry_serves_xml():
    """The real seam: the router's own walk, with a vtt entry answering XML."""
    from routers import subtitles as S

    info = {
        "subtitles": {},
        "automatic_captions": {"pt": [{"ext": "vtt", "url": "u"},
                                      {"ext": "json3", "url": "j"}]},
    }

    class _Op:
        def urlopen(self, url):
            return _Resp(_XML_SERVED_AS_VTT.encode("utf-8"))

    payload = S._payload_from_info("https://youtu.be/abc", info, _Op())
    assert payload is not None
    assert payload["has_subtitles"] is True
    assert payload["lang"] == "pt" and payload["source"] == "auto"
    assert len(payload["rows"]) == 2, (
        "preview-panel caption rows must survive an XML body on a vtt entry"
    )
    assert payload["rows"][0]["text"] == "Olha"
    assert abs(payload["rows"][0]["offset_sec"] - 268.08) < 0.01
