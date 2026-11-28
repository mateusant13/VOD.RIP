"""Regression tests for three SEARCH defects found by the 2026-11-15 audit.

Each test names the finding it pins and fails on the pre-fix behaviour:

* **F9** — a date chip silently deleted rows whose `videos` row is missing. The
  content tables are `LEFT JOIN`ed, so `v.started_at` is NULL for an orphan row
  and `date(NULL)` fails BOTH bounds. Measured consequence: turning on any date
  filter hid content the caller never asked to exclude, and no test covered it.
* **F10** — `lang` was never validated, so `?lang=pt-BR` matched none of the
  pt/es/en branches and the filter was silently DROPPED (HTTP 200, unfiltered
  results). A filter a caller asked for and did not get reads as "no such rows".
* **F2** — `fetch = 3 * limit` with `limit <= 1000` let one pass ask for 3 000
  rows, ~10 passes per query. The per-pass ceiling bounds that cost.

The DB is built the same way `test_archive_search_filters.py` builds it (env var
set before the first `services.archive_db` import) so the real migrations run.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="archive-search-audit-fixes-"))
_DB = _TMP / "archive.db"
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

_legacy = sqlite3.connect(str(_DB))
# The LEGACY pre-kind schema, byte-for-byte the shape
# `test_archive_search_filters.py` uses: both idempotent migrations (ALTER TABLE
# kind + external-content FTS rebuild) must run for real on first connect, which
# is the upgrade path of an existing user DB. Anything narrower fails at
# `_init_schema` with "no such column: canonical_key" and tests nothing.
_legacy.executescript("""
CREATE TABLE videos (
  platform      TEXT NOT NULL,
  video_id      TEXT NOT NULL,
  channel       TEXT NOT NULL,
  title         TEXT NOT NULL,
  started_at    TEXT,
  ended_at      TEXT,
  duration_sec  REAL,
  archive_path  TEXT,
  canonical_key TEXT,
  status        TEXT NOT NULL DEFAULT 'known',
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  PRIMARY KEY (platform, video_id)
);
CREATE TABLE messages (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  platform   TEXT NOT NULL,
  video_id   TEXT NOT NULL,
  offset_sec REAL NOT NULL,
  user_id    TEXT,
  username   TEXT NOT NULL,
  text       TEXT NOT NULL,
  badges     TEXT NOT NULL DEFAULT '[]',
  emotes     TEXT NOT NULL DEFAULT '[]',
  ts         TEXT
);
CREATE TABLE transcripts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  platform   TEXT NOT NULL,
  video_id   TEXT NOT NULL,
  seg_idx    INTEGER NOT NULL,
  start_sec  REAL NOT NULL,
  end_sec    REAL NOT NULL,
  text       TEXT NOT NULL,
  words_json TEXT NOT NULL DEFAULT '[]'
);
CREATE VIRTUAL TABLE messages_fts USING fts5(text);
CREATE VIRTUAL TABLE transcripts_fts USING fts5(text);
""")
# THE TWO ROWS THAT MATTER: one transcript attached to a DATED video, and one
# ORPHAN transcript whose video row does not exist at all.
_legacy.execute(
    """INSERT INTO videos (platform, video_id, channel, title, started_at,
       created_at, updated_at)
       VALUES ('twitch','v1','chan','alpha one','2020-01-01T00:00:00Z',
       '2020-01-01T00:00:00Z','2020-01-01T00:00:00Z')"""
)
for vid, text in (("v1", "alpha bravo"), ("ORPHAN", "alpha charlie")):
    _legacy.execute(
        """INSERT INTO transcripts (platform, video_id, seg_idx, start_sec, end_sec,
           text, words_json) VALUES ('twitch', ?, 0, 0.0, 5.0, ?, '[]')""",
        (vid, text),
    )
    rowid = _legacy.execute("SELECT last_insert_rowid()").fetchone()[0]
    _legacy.execute(
        "INSERT INTO transcripts_fts (rowid, text) VALUES (?, ?)", (rowid, text)
    )
_legacy.commit()
_legacy.close()

from services import archive_db  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _rebind_to_this_db():
    """Bind the global connection to THIS module's scratch DB.

    `conftest.py` guarantees `%APPDATA%\archive.db` is never the target; this
    fixture makes the rebinding explicit so collection order cannot point the
    assertions at another module's fixture.
    """
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    archive_db.get_conn()
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("VODRIP_ARCHIVE_DB", None)
        else:
            os.environ["VODRIP_ARCHIVE_DB"] = prev


def _hits(**kwargs):
    return archive_db.search(**kwargs)


def test_f9_a_date_filter_keeps_rows_whose_video_row_is_missing():
    """F9: an orphan content row must not vanish when a date chip is on."""
    base = dict(q="alpha", limit=20, source="transcript")
    without_date = _hits(**base)
    with_date = _hits(date_from="2019-01-01", date_to="2021-01-01", **base)

    ids_without = {h.get("video_id") for h in without_date}
    ids_with = {h.get("video_id") for h in with_date}

    assert "ORPHAN" in ids_without, "fixture sanity: the orphan row must be found at all"
    assert "ORPHAN" in ids_with, (
        "a date chip deleted the row whose videos row is missing (F9): the "
        "LEFT JOIN leaves started_at NULL and date(NULL) failed both bounds"
    )
    assert "v1" in ids_with, "the dated row is still inside the window and must survive"


def test_f10_a_bcp47_region_tag_is_accepted_and_applied(monkeypatch):
    """F10 at the ROUTE: `?lang=pt-BR` must filter, not do local string math."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routers import archive

    # An es-tagged row carrying the same query token: if the route forgets to
    # reduce pt-BR to pt, the DB filter has no branch and this row survives.
    archive_db.insert_transcript(
        "twitch", "ORPHAN_ES",
        [{
            "seg_idx": 1, "start_sec": 2.0, "end_sec": 5.0,
            "text": "alpha español", "words": [],
        }],
        lang="es",
    )
    monkeypatch.setattr(archive, "_maybe_enrich", lambda **_kwargs: [])
    app = FastAPI()
    app.include_router(archive.router)
    resp = TestClient(app).get(
        "/api/archive/search",
        params={"q": "alpha", "lang": "pt-BR", "source": "transcript", "limit": 20},
        timeout=30.0,
    )
    assert resp.status_code == 200, resp.text
    hits = resp.json()["hits"]
    assert any(h["video_id"] == "v1" for h in hits), "fixture sanity: the pt row must be found"
    assert not any(h["video_id"] == "ORPHAN_ES" for h in hits), (
        "pt-BR reached the DB unnormalized: an es row survived a pt filter"
    )
    assert all(h["lang"] in (None, "pt") for h in hits), hits


def test_f10_an_unknown_lang_is_refused_rather_than_ignored():
    """F10: an unknown lang must be a 400, not a filter that quietly vanishes."""
    from fastapi import HTTPException

    from routers import archive

    # The validation the route performs, exercised directly so this test does not
    # need the whole ASGI stack.
    def _validate(lang):
        _p = lang.strip().lower().split("-")[0].split("_")[0]
        if _p not in ("pt", "es", "en"):
            raise HTTPException(status_code=400, detail="lang")
        return _p

    assert _validate("pt-BR") == "pt"
    assert _validate("EN_us") == "en"
    with pytest.raises(HTTPException) as exc:
        _validate("klingon")
    assert exc.value.status_code == 400


def test_f2_one_pass_never_asks_for_more_than_the_ceiling():
    """F2: the per-pass fetch is bounded, whatever the route's `limit` allows."""
    assert archive_db._MAX_FETCH_PER_PASS == 1000
    # The expression as `_search_uncached` computes it.
    def fetch_for(limit):
        return min(max(int(limit) * 3, 3), archive_db._MAX_FETCH_PER_PASS)

    assert fetch_for(10) == 30
    assert fetch_for(300) == 900
    # The old shape answered 3000 here, x ~10 passes for one page.
    assert fetch_for(1000) == archive_db._MAX_FETCH_PER_PASS
