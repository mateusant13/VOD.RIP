"""Kick clip ingest feeds the same clip store and the same detector.

Every arm uses a scratch archive DB and the real POST /api/kick/clips/record
route, the real services.clips.ingest upsert and the real moments.detect.
Nothing under test is stubbed.
"""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import twitch_clips
from services import archive_db as db
from services import clips
from services import moments

KICK_CLIP_ID = "clip_01M5SKVA6GGAAAT5YPJ7J43WE4"
VOD_ID = "2ba60535-342e-4397-b16a-fb739ca96b21"
# The real Kick v2 clip payload names this `vod_starts_at` (clip START):
# https://kick.com/api/v2/clips
CLIP_START = 12814.0
DURATION = 45.0
VIDEO_DURATION = 13200.0
CLIP_URL = f"https://kick.com/xqc/clips/{KICK_CLIP_ID}"


@pytest.fixture()
def archive(tmp_path, monkeypatch):
    """Fresh archive DB; archive_db rebinds its connections for this path."""
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path / "data"))
    db.close_connections()
    db.invalidate_db_path_cache()
    assert db._db_path() == tmp_path / "archive.db"
    yield tmp_path / "archive.db"
    db.close_connections()
    db.invalidate_db_path_cache()


def _client():
    app = FastAPI()
    app.include_router(twitch_clips.router)
    return TestClient(app)


def _payload(**overrides):
    body = {
        "clip_id": KICK_CLIP_ID,
        "vod_id": VOD_ID,
        "title": "the punchline",
        "duration_sec": DURATION,
        # Kick payload field: vod_starts_at.
        "offset_sec": CLIP_START,
        "url": CLIP_URL,
    }
    body.update(overrides)
    return body


def test_kick_route_upserts_one_row_at_the_payload_start(archive):
    posted = _client().post("/api/kick/clips/record", json=_payload(), timeout=10.0)
    assert posted.status_code == 200, posted.text
    rows = db.query(
        "SELECT platform, video_id, clip_id, offset_sec, duration_sec, title, url FROM clips"
    )
    # The stored offset is the START Kick reported, not END - duration: the
    # route hands the single ingest path an END and ingest stores the START.
    assert [tuple(r) for r in rows] == [
        ("kick", VOD_ID, KICK_CLIP_ID, CLIP_START, DURATION, "the punchline", CLIP_URL)
    ]


def test_kick_reupsert_updates_not_duplicates(archive):
    client = _client()
    first = client.post("/api/kick/clips/record", json=_payload(), timeout=10.0)
    assert first.status_code == 200, first.text
    repost = client.post(
        "/api/kick/clips/record",
        json=_payload(title="renamed", offset_sec=CLIP_START + 300),
        timeout=10.0,
    )
    assert repost.status_code == 200, repost.text
    rows = db.query("SELECT clip_id, offset_sec, title FROM clips")
    assert [tuple(r) for r in rows] == [(KICK_CLIP_ID, CLIP_START + 300, "renamed")]


def test_kick_missing_offset_refuses_422_by_name(archive):
    refused = _client().post(
        "/api/kick/clips/record",
        json={"clip_id": "clip_NoOffset", "vod_id": VOD_ID, "duration_sec": 30},
        timeout=10.0,
    )
    assert refused.status_code == 422, refused.text
    assert "offset_sec" in refused.text, refused.text
    assert "vod_starts_at" in refused.text, refused.text
    assert db.query("SELECT clip_id FROM clips WHERE clip_id='clip_NoOffset'") == []


def test_ingest_refuses_missing_kick_offset(archive):
    with pytest.raises(ValueError, match="offset_sec"):
        clips.ingest("kick", VOD_ID, {"id": KICK_CLIP_ID, "duration_sec": DURATION})
    assert db.query("SELECT clip_id FROM clips") == []


def _seed_kick_vod():
    db.execute(
        "INSERT INTO videos "
        "(platform, video_id, channel, title, created_at, updated_at, duration_sec) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("kick", VOD_ID, "xqc", "VOD", "2026-01-01", "2026-01-01", VIDEO_DURATION),
    )
    rows = [
        {"offset_sec": float(s), "username": f"u{s}", "text": f"oi tudo bem {s}", "emotes": ""}
        for s in range(int(VIDEO_DURATION))
    ]
    for s in range(12800, 12840):
        for j in range(20):
            rows.append({
                "offset_sec": float(s),
                "username": f"burst{s}_{j}",
                "text": f"CARALHO QUE MEDO {j}",
                "emotes": json.dumps([{"name": "pepePanic"}]),
            })
    db.insert_messages("kick", VOD_ID, rows)


def _detect():
    result = moments.detect("kick", VOD_ID)
    assert result["counts"]["messages"] > 0, result
    return max((m["score"] for m in result["moments"]), default=0.0), result


def test_moments_clip_weight_reads_the_kick_row(archive):
    """A real Kick VOD's chat plus the real route's row must raise the score."""
    _seed_kick_vod()
    baseline, _ = _detect()
    assert baseline > 0, "the fixture must contain a real reaction"

    posted = _client().post("/api/kick/clips/record", json=_payload(), timeout=10.0)
    assert posted.status_code == 200, posted.text
    boosted, result = _detect()
    assert result["counts"]["clips"] == 1, result["counts"]
    assert boosted > baseline, (baseline, boosted)
    covering = [m for m in result["moments"] if m["start_sec"] <= CLIP_START < m["end_sec"]]
    assert covering, result["moments"]
    assert any(m["evidence"].get("clips") for m in covering), result["moments"]
