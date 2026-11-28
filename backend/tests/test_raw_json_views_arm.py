"""Arms for the pre-serialized archive/settings views.

`services.raw_json.raw_json` skips FastAPI's `jsonable_encoder` walk, which was
the dominant cost of the two biggest non-SQLite bodies on this box (measured
2026-11-28: /api/archive/dedupe 396 -> 186 ms p50, /api/settings/saved-channels
124 -> 27 ms of serialization). These tests pin what the shortcut can break:

* the body is still JSON with `application/json`, and still parses to the same
  document the dict-returning handler produced;
* the shape the clients read did not move (dedupe `groups[].videos[]`,
  a top-level JSON ARRAY for saved-channels, which is the one route whose
  response is not an object);
* Pydantic/datetime values still lower correctly — that is the arm a future
  caller adding a model to these payloads would trip.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="raw-json-arm-"))
os.environ.setdefault("VODRIP_ARCHIVE_DB", str(_TMP / "archive.db"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from services.raw_json import raw_json  # noqa: E402


def test_raw_json_is_compact_and_parses_identically():
    payload = {"groups": [{"canonical_key": "k", "videos": [{"platform": "kick"}]}],
               "content_groups": []}
    r = raw_json(payload)
    assert r.media_type == "application/json"
    assert json.loads(r.body) == payload
    assert r.body == json.dumps(payload, ensure_ascii=False,
                               separators=(",", ":")).encode()
    assert b", " not in r.body and b'": ' not in r.body


def test_raw_json_keeps_non_ascii_unescaped():
    payload = {"title": "melhor do brasil — ação"}
    assert json.loads(raw_json(payload).body) == payload
    assert "ação".encode() in raw_json(payload).body


def test_raw_json_reuses_pydantic_serialization():
    """A caller passing a model must pass `.model_dump()`, not the model: the
    helper has no encoder. Pin that the dump is what lowers, and that the
    failure mode is a loud TypeError rather than a wrong body."""
    class Row(BaseModel):
        platform: str
        at: datetime

    row = Row(platform="kick", at=datetime(2026, 11, 28, tzinfo=timezone.utc))
    lowered = {"rows": [row.model_dump(mode="json")]}
    assert json.loads(raw_json(lowered).body) == {
        "rows": [{"platform": "kick", "at": "2026-11-28T00:00:00Z"}]}

    try:
        raw_json({"rows": [row]})
    except TypeError:
        pass
    else:  # pragma: no cover - the shortcut grew an encoder silently
        raise AssertionError("raw_json accepted a model; its docstring says it must not")


def test_saved_channels_route_answers_a_json_array():
    """`/api/settings/saved-channels` is the one route whose body is a top-level
    ARRAY (`App.tsx` does `apiGet<SavedChannel[]>`); a dict-shaped regression
    would be invisible to a truthiness assert."""
    import routers.settings as settings_router

    app = FastAPI()
    app.include_router(settings_router.router)
    r = TestClient(app).get("/api/settings/saved-channels")  # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert isinstance(body, list)
    assert r.content.startswith(b"[")


def test_dedupe_route_shape():
    import routers.archive as archive_router

    app = FastAPI()
    app.include_router(archive_router.router)
    r = TestClient(app).get("/api/archive/dedupe")  # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"groups", "content_groups"}
    assert isinstance(body["groups"], list)
    assert isinstance(body["content_groups"], list)
    for group in body["groups"][:3]:
        assert set(group) == {"canonical_key", "videos"}
        for v in group["videos"]:
            assert set(v) == {"platform", "video_id", "channel", "title", "key"}
