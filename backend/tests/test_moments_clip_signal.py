"""The moment detector's 1.4 clip weight must be fed by a real clip store.

Every arm drives the real detector over a temp archive DB (no mocked
detector, no mocked ingest, no mocked router). The router arm drives the real
POST /api/twitch/clips/record route with only the network leaf stubbed, then
reads the row back and proves ``moments.detect`` scores it.
"""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import twitch_clips
from services import archive_db as db
from services import clips
from services import moments

VIDEO_ID = "2536167775"
DURATION_SEC = 600.0
BURST_START = 300
BURST_END = 340
CLIP_END = 330.0
CLIP_DURATION = 30.0
CLIP_ID = "MomentMarker1"
CLIP_URL = f"https://clips.twitch.tv/{CLIP_ID}"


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


def _seed_video(with_chat=True):
    db.execute(
        "INSERT INTO videos "
        "(platform, video_id, channel, title, created_at, updated_at, duration_sec) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("twitch", VIDEO_ID, "channel", "VOD", "2026-01-01", "2026-01-01", DURATION_SEC),
    )
    if not with_chat:
        return
    rows = [
        {"offset_sec": float(s), "username": f"u{s}", "text": f"oi tudo bem {s}", "emotes": ""}
        for s in range(int(DURATION_SEC))
    ]
    for s in range(BURST_START, BURST_END):
        for j in range(20):
            rows.append({
                "offset_sec": float(s),
                "username": f"burst{s}_{j}",
                "text": f"CARALHO QUE MEDO {j}",
                "emotes": json.dumps([{"name": "pepePanic"}]),
            })
    db.insert_messages("twitch", VIDEO_ID, rows)


def _score_and_moments():
    result = moments.detect("twitch", VIDEO_ID)
    assert result["counts"]["messages"] > 0, result
    return max((m["score"] for m in result["moments"]), default=0.0), result


def _clip_info(**overrides):
    info = {
        "id": CLIP_ID,
        "title": "the punchline",
        "duration_sec": CLIP_DURATION,
        "url": CLIP_URL,
        # Twitch GQL's videoOffsetSeconds is the clip END, not its start.
        "offset_sec": CLIP_END,
    }
    info.update(overrides)
    return info


def test_differential_clip_at_offset_raises_the_real_detector_score(archive):
    _seed_video()
    without, _ = _score_and_moments()
    assert without > 0, "the fixture must contain a real reaction"

    clips.ingest("twitch", VIDEO_ID, _clip_info())
    with_clip, result = _score_and_moments()
    print(f"SCORE without_clip={without:.6f} with_clip={with_clip:.6f}")

    assert with_clip > without, (without, with_clip)
    covering = [m for m in result["moments"] if m["start_sec"] <= 300.0 < m["end_sec"]]
    assert covering, result["moments"]
    assert any(m["evidence"].get("clips") for m in covering), result["moments"]
    assert result["counts"]["clips"] == 1, result["counts"]


def test_clip_only_db_is_still_no_moment(archive):
    """The owner's rule: a clip is a prior, never sufficient on its own."""
    _seed_video(with_chat=False)
    assert clips.ingest("twitch", VIDEO_ID, _clip_info()) == 1
    result = moments.detect("twitch", VIDEO_ID)
    assert result["counts"]["clips"] == 1, result
    assert result["moments"] == [], result


def test_ingest_is_idempotent_and_updates_offset_and_title(archive):
    _seed_video(with_chat=False)
    assert clips.ingest("twitch", VIDEO_ID, _clip_info()) == 1
    assert clips.ingest(
        "twitch", VIDEO_ID, _clip_info(title="renamed", offset_sec=360.0)
    ) == 1
    # A fresh open re-runs the schema script: IF NOT EXISTS must stay a no-op.
    db.close_connections()
    db.invalidate_db_path_cache()
    rows = db.query("SELECT platform, video_id, clip_id, offset_sec, title FROM clips")
    assert len(rows) == 1, [tuple(r) for r in rows]
    # 360 - 30 = the START of the second published range.
    assert tuple(rows[0]) == ("twitch", VIDEO_ID, CLIP_ID, 330.0, "renamed")


def test_pre_fix_absent_table_guard_loses_the_signal(archive, monkeypatch):
    """Mutation proof: restore the pre-fix absent-return and the differential
    disappears — this arm is RED against the original moments.py."""
    _seed_video()
    baseline, _ = _score_and_moments()
    clips.ingest("twitch", VIDEO_ID, _clip_info())
    boosted, _ = _score_and_moments()
    assert boosted > baseline, (baseline, boosted)

    monkeypatch.setattr(moments, "_table_exists", lambda name: False)
    pre_fix, _ = _score_and_moments()
    assert pre_fix == pytest.approx(baseline, abs=1e-9), (baseline, boosted, pre_fix)


def test_record_route_writes_clip_row_and_detector_reads_it(archive, monkeypatch):
    """Real POST route -> real archive row -> real detector differential.

    Only the network leaf is stubbed: no monkeypatched `ingest`, no mocked DB.
    """
    _seed_video()
    baseline, _ = _score_and_moments()
    monkeypatch.setattr(
        "services.twitch_gql_service.get_clip_info_sync", lambda url: {}
    )
    app = FastAPI()
    app.include_router(twitch_clips.router)
    client = TestClient(app)
    payload = {
        "url": CLIP_URL,
        "title": "the punchline",
        "channel": "channel",
        "vod_id": VIDEO_ID,
        "offset_sec": int(CLIP_END),
        "duration_sec": int(CLIP_DURATION),
    }
    posted = client.post("/api/twitch/clips/record", json=payload, timeout=10.0)
    assert posted.status_code == 200, posted.text
    rows = db.query(
        "SELECT platform, video_id, clip_id, offset_sec, title FROM clips"
    )
    assert [tuple(r) for r in rows] == [
        ("twitch", VIDEO_ID, CLIP_ID, 300.0, "the punchline")
    ]
    boosted, result = _score_and_moments()
    print(f"SCORE route_without={baseline:.6f} route_with={boosted:.6f}")
    assert boosted > baseline, (baseline, boosted)
    assert result["counts"]["clips"] == 1, result["counts"]

    # A re-post of the same clip updates the marker instead of duplicating it.
    repost = client.post(
        "/api/twitch/clips/record", json={**payload, "title": "renamed", "offset_sec": 360},
        timeout=10.0,
    )
    assert repost.status_code == 200, repost.text
    rows = db.query("SELECT clip_id, offset_sec, title FROM clips")
    assert [tuple(r) for r in rows] == [(CLIP_ID, 330.0, "renamed")]

    # Missing offset is refused by name; no clip is silently placed at zero.
    refused = client.post(
        "/api/twitch/clips/record",
        json={"url": "https://clips.twitch.tv/NoOffsetClip", "vod_id": VIDEO_ID},
        timeout=10.0,
    )
    assert refused.status_code == 422, refused.text
    assert "offset_sec" in refused.text, refused.text
    assert db.query("SELECT clip_id FROM clips WHERE clip_id='NoOffsetClip'") == []
