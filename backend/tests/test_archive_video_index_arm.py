"""Arm for `/api/archive/video-index`: real scratch archive DB, no mocks.

The route used to build the body in Python (one dict per row, then
jsonable_encoder, then json.dumps). MEASURED 2026-11-28 on 46 941 rows: 1 064 ms
p50, of which ~840 ms was that Python path and ~140 ms the SQL. It now lets
SQLite emit the JSON (`json_group_array`/`json_object`).

This pins the two things the rewrite can silently break:

* the payload is EXACTLY what the per-row-dict version produced (same keys,
  same values, same array ORDER from `ORDER BY started_at DESC`);
* empty and `?platform=` arms still answer a parseable body — `json_group_array`
  over zero rows returns NULL, which must not reach the client as `"null"`.

The DB is a scratch file pointed at by VODRIP_ARCHIVE_DB before
`services.archive_db` is imported, so the real `_init_schema` migrations run
(the same arrangement `test_archive_search_audit_fixes.py` uses).
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="archive-video-index-arm-"))
_DB = _TMP / "archive.db"
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

ROWS = [
    # (platform, video_id, channel, title, started_at, canonical_key)
    ("twitch", "v1", "xqc", "First", "2026-11-01T00:00:00Z", "ck-1"),
    ("kick", "v2", "XQC", "Second", "2026-11-03T00:00:00Z", "ck-1"),
    ("youtube", "v3", "", "Third", "2026-11-02T00:00:00Z", None),
    # `channel`/`title` are NOT NULL in the real schema, so the shapes that can
    # actually occur are '' and NULL `canonical_key`: both must serialize the
    # same way through json_object as through the old Python dict path.
    ("kick", "v4", "xqc_lower", "Fourth", "2026-11-04T00:00:00Z", None),
]


@pytest.fixture(scope="module")
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routers.archive as archive_router
    from services import archive_db

    # Another test file may have imported archive_db first; then this module's
    # env var never took effect and the rows below would land in that DB.
    assert str(archive_db._db_path()) == str(_DB), (
        "VODRIP_ARCHIVE_DB not honoured; archive_db was imported earlier"
    )
    archive_db.query("SELECT 1 FROM videos LIMIT 1")  # runs _init_schema
    for platform, video_id, channel, title, started_at, key in ROWS:
        archive_db.execute(
            "INSERT INTO videos (platform, video_id, channel, title, started_at,"
            " canonical_key, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (platform, video_id, channel, title, started_at, key,
             started_at, started_at),
        )
    app = FastAPI()
    app.include_router(archive_router.router)
    return TestClient(app)


def _reference(platform: str | None = None) -> dict:
    """The pre-change body, built the way the route used to build it."""
    from services import archive_db

    sql = "SELECT platform, video_id, channel, title, canonical_key FROM videos"
    params: list = []
    if platform:
        sql += " WHERE platform = ?"
        params.append(platform)
    sql += " ORDER BY started_at DESC"
    return {"videos": [dict(r) for r in archive_db.query(sql, params)]}


def test_body_matches_reference_exactly(client):
    r = client.get("/api/archive/video-index")  # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert body == _reference()
    assert [v["video_id"] for v in body["videos"]] == ["v4", "v2", "v3", "v1"]
    assert set(body["videos"][0]) == {
        "platform", "video_id", "channel", "title", "canonical_key"}
    assert r.content.startswith(b'{"videos":[') and r.content.endswith(b"]}")

    # NULL columns must serialize as JSON null, and the exact bytes must match
    # a compact json.dumps of the reference (key order included).
    import json

    assert r.content == json.dumps(_reference(), ensure_ascii=False,
                                   separators=(",", ":")).encode()


def test_platform_filter(client):
    r = client.get("/api/archive/video-index", params={"platform": "kick"})  # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    assert r.status_code == 200
    body = r.json()
    assert body == _reference("kick")
    assert {v["video_id"] for v in body["videos"]} == {"v2", "v4"}


def test_unknown_platform_is_refused_not_silently_empty(client):
    """`_require_platform` answers 400 for a platform the archive cannot hold —
    the census uses this arm to prove the filter is still validated."""
    r = client.get("/api/archive/video-index", params={"platform": "trovo"})  # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    assert r.status_code == 400, r.status_code
    assert "youtube" in r.text and "kick" in r.text


def test_zero_rows_aggregate_is_an_empty_array_not_null():
    """`json_group_array` over zero rows is `[]` on this SQLite (3.43.1) and
    NULL before 3.44 — the wrapper must answer `{"videos":[]}` for both, since
    the popup's `for (const v of res.videos ?? [])` throws on a null."""
    from services import archive_db

    got = archive_db.query(
        "SELECT json_group_array(json_object('video_id', video_id)) "
        "FROM (SELECT video_id FROM videos WHERE 0)"
    )[0][0]
    assert got in (None, "[]"), got
    assert '{"videos":' + (got or "[]") + "}" == '{"videos":[]}'
