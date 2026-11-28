"""Detector faults on the moments routes must be marked, never cached as healthy.

Measured 2026-11-27 with a one-shot TestClient harness on the real router: a
row-read fault, a score_bins fault and a merge fault each answered
``500 text/plain 'Internal Server Error'`` — no stage, no reason, no JSON. The
cut panel's ``.catch()`` then paints an empty span list, which the owner cannot
tell from a broadcast with no moments. These arms pin the consumer-visible
answer: a failure status with a body naming the stage, and no partial list.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from routers import preview  # noqa: E402
from services import archive_db as db  # noqa: E402
from services import moments  # noqa: E402

PLATFORM = "twitch"
VIDEO_ID = "fault-video"
URL = f"/api/preview/moments/{PLATFORM}/{VIDEO_ID}"
DROPPED_URL = f"{URL}/dropped"
DURATION_SEC = 600.0

STAMP = "2026-01-01T00:00:00"


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A scratch archive with a real reaction, the real router, no memo bleed."""
    scratch = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(scratch))
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path / "data"))
    db.close_connections()
    db.invalidate_db_path_cache()
    assert db._db_path() == scratch

    db.execute(
        "INSERT INTO videos "
        "(platform, video_id, channel, title, created_at, updated_at, duration_sec) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (PLATFORM, VIDEO_ID, "channel", "VOD", STAMP, STAMP, DURATION_SEC),
    )
    rows = [
        {"offset_sec": float(s), "username": f"u{s}", "text": "oi tudo bem", "emotes": ""}
        for s in range(int(DURATION_SEC))
    ]
    for s in range(300, 340):
        for j in range(20):
            rows.append({
                "offset_sec": float(s),
                "username": f"burst{s}_{j}",
                "text": "CARALHO QUE MEDO pepePanic",
                "emotes": "",
            })
    db.insert_messages(PLATFORM, VIDEO_ID, rows)

    _clear_memo()
    app = FastAPI()
    app.include_router(preview.router)
    yield TestClient(app)
    _clear_memo()
    db.close_connections()
    db.invalidate_db_path_cache()


def _clear_memo():
    with preview._PANEL_MEMO_LOCK:
        preview._PANEL_MEMO.clear()


def _row_read_fault():
    """A DB hiccup on the chat read, with the video lookup still working."""
    real_query = db.query

    def query(sql, params=()):
        if "FROM messages" in sql:
            raise RuntimeError("database is locked")
        return real_query(sql, params)

    return patch.object(db, "query", query)


def _detection_fault():
    """A malformed row reaches scoring and breaks the detector mid-pipeline."""
    def explode(*args, **kwargs):
        raise ValueError("bad chat row at 12")

    return patch.object(moments, "score_bins", explode)


def _merge_fault():
    """The merge fails AFTER spans were selected: the tempting partial list."""
    def explode(*args, **kwargs):
        raise RuntimeError("merge lost its input")

    return patch.object(moments, "merge_continuity", explode)


def _healthy_spans(client):
    resp = client.get(URL)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["spans"], "the fixture must yield a real span before a fault is injected"
    return body


def _assert_degraded(resp, stage):
    assert resp.status_code >= 400, (resp.status_code, resp.text)
    body = resp.json()
    detail = body.get("detail")
    assert isinstance(detail, dict), body
    degraded = detail.get("degraded")
    assert degraded, body
    assert degraded["stage"] == stage, degraded
    assert degraded["reason"], degraded
    assert "spans" not in body, "a failed detector must not present any span list"


def test_row_read_fault_is_a_marked_failure(client):
    """A DB hiccup during the chat read cannot be a silent empty broadcast."""
    _healthy_spans(client)
    _clear_memo()
    with _row_read_fault():
        resp = client.get(URL)
    _assert_degraded(resp, "rows")
    assert "database is locked" in resp.json()["detail"]["degraded"]["reason"]


def test_detection_fault_is_a_marked_failure(client):
    """A bad row that breaks scoring names the stage, not a generic 500."""
    _healthy_spans(client)
    _clear_memo()
    with _detection_fault():
        resp = client.get(URL)
    _assert_degraded(resp, "detection")
    assert "bad chat row" in resp.json()["detail"]["degraded"]["reason"]


def test_merge_fault_never_presents_a_partial_span_list(client):
    """The merge is the last stage: selected spans must not leak as complete."""
    _healthy_spans(client)
    _clear_memo()
    with _merge_fault():
        resp = client.get(URL)
    _assert_degraded(resp, "merge")
    assert "merge lost its input" in resp.json()["detail"]["degraded"]["reason"]


def test_a_failed_detector_is_not_memoised(client):
    """A 30 s poisoned memo would serve a failure as a healthy empty answer."""
    with _row_read_fault():
        failed = client.get(URL)
    _assert_degraded(failed, "rows")
    key = ("moments", "kept", PLATFORM, VIDEO_ID, None)
    with preview._PANEL_MEMO_LOCK:
        assert key not in preview._PANEL_MEMO, "a failure must never enter the 30 s memo"
    recovered = client.get(URL)
    assert recovered.status_code == 200, recovered.text
    body = recovered.json()
    assert "degraded" not in body, body
    assert body["spans"], body


def test_dropped_route_fault_is_marked_too(client):
    """The sibling route shares the memo and must not keep the silent 500."""
    baseline = client.get(DROPPED_URL)
    assert baseline.status_code == 200, baseline.text
    assert baseline.json()["summary"]["covered_pct"] >= 0
    _clear_memo()
    with _row_read_fault():
        failed = client.get(DROPPED_URL)
    _assert_degraded(failed, "rows")
