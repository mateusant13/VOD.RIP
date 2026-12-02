"""Every swallowed exception must leave a line in the log (GAP: silent fallbacks).

Measured on the live route: `/api/archive/search?coverage=true` answered with
`"coverage": {}` when the coverage read raised, and the API log carried no
line about it — a reader cannot tell "30 % of the archive is transcribed"
from "the aggregate blew up". The same shape hid in five more places:

  * archive.py `smart_enrich` — a settings/import failure silently re-armed
    enrichment to `True`, which KICKS transcribe/backfill jobs the user never
    asked for (a side effect, not a no-op);
  * archive.py `/api/archive/context-join` — a real answer with no success
    line, so a degraded answer has no baseline to be compared against;
  * subtitles.py `_caption_family_pref` / `_subtitle_langs_default` — a
    settings failure silently returned the wrong language order.

None of them logged anything.

Contract fixed here, per swallowed branch:
  * ONE structured ``logger.warning`` naming the OPERATION, the EXCEPTION
    TYPE and non-sensitive context (query length, platform, video id —
    never the query text, a payload or a credential);
  * ONE success ``logger.info`` per affected endpoint carrying
    ``elapsed_ms`` where an existing timer already measures the work, and no
    invented dependency where none exists (the settings paths are O(microseconds)
    and have no timer).
"""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="silent-fallback-tel-"))
_DB = _TMP / "archive.db"

# services.archive_db runs a module-level self-check that opens the DB on
# import; point it at scratch BEFORE the first import anywhere in the session.
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

from routers import archive  # noqa: E402
from routers import subtitles  # noqa: E402
from services import archive_db  # noqa: E402

ARCHIVE_LOGGER = archive.logger.name
SUBTITLES_LOGGER = subtitles.logger.name


def _warnings(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelname == "WARNING"]


def _info_lines(caplog, needle: str) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.levelname == "INFO" and needle in r.getMessage()
    ]


def _only_warning(caplog) -> logging.LogRecord:
    warns = _warnings(caplog)
    assert len(warns) == 1, f"exactly one warning, got {[w.getMessage() for w in warns]}"
    return warns[0]


@pytest.fixture
def _scratch_archive(monkeypatch, tmp_path):
    """Isolated archive DB: the search/context-join handlers read the global."""
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    return tmp_path


def _seed_searchable():
    """One chat message on one VOD: enough for a real search to return a hit."""
    archive_db.upsert_video({
        "platform": "twitch", "video_id": "tel-cellbit", "channel": "cellbit",
        "title": "a live", "kind": "vod",
        "started_at": "2026-11-23T22:31:48+00:00", "duration_sec": 3600.0,
    })
    archive_db.insert_messages("twitch", "tel-cellbit", [
        {"offset_sec": 100.0, "username": "u", "text": "navio fantasma"},
    ])


class _BrokenSettings:
    """A settings manager whose `.get()` (or one attribute) raises — the exact
    shape of a locked/corrupt settings file, without depending on one."""

    def __init__(self, exc: Exception, attr: str | None = None) -> None:
        self._exc = exc
        self._attr = attr

    def get(self):
        raise self._exc

    def __getattr__(self, name):
        if name == self._attr:
            raise self._exc
        raise AttributeError(name)


# ── 1. coverage read fails → the field must say so, audibly ──────────────────
async def test_coverage_failure_warns_with_the_operation_and_type(
    _scratch_archive, monkeypatch, caplog
):
    _seed_searchable()

    def _boom(*_a, **_kw):
        raise OSError("archive.db is locked")

    monkeypatch.setattr(archive_db, "transcript_coverage", _boom)
    with caplog.at_level(logging.WARNING, logger=ARCHIVE_LOGGER):
        resp = await archive.archive_search(q="navio fantasma", coverage=True, semantic=False)

    assert resp["coverage"] == {}, "the field stays an empty object (advisory)"
    msg = _only_warning(caplog).getMessage()
    assert "transcript_coverage" in msg, msg           # the OPERATION
    assert "OSError" in msg, msg                       # the EXCEPTION TYPE
    assert "archive.db is locked" in msg, msg          # the reason, verbatim


async def test_coverage_success_is_one_info_line_with_elapsed(_scratch_archive, caplog):
    _seed_searchable()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ARCHIVE_LOGGER):
        resp = await archive.archive_search(q="navio fantasma", coverage=True, semantic=False)

    assert resp["coverage"], "the real coverage block, not an empty stand-in"
    lines = _info_lines(caplog, "transcript_coverage")
    assert len(lines) == 1, f"one success line, got {lines}"
    assert "elapsed_ms=" in lines[0], lines[0]


# ── 2. a settings failure must not silently re-arm enrichment ────────────────
async def test_smart_enrich_settings_failure_warns_with_the_operation_and_type(
    _scratch_archive, monkeypatch, caplog
):
    _seed_searchable()
    import deps
    monkeypatch.setattr(
        deps, "settings_mgr",
        _BrokenSettings(RuntimeError("settings.json is unreadable"), "get"),
    )
    with caplog.at_level(logging.WARNING, logger=ARCHIVE_LOGGER):
        await archive.archive_search(q="navio fantasma", semantic=False)

    msg = _only_warning(caplog).getMessage()
    assert "smart_enrich" in msg, msg                   # the OPERATION
    assert "RuntimeError" in msg, msg                   # the EXCEPTION TYPE


# ── 3. a context-join that answers says so, with its own elapsed time ───────
async def test_context_join_success_is_one_info_line_with_elapsed(_scratch_archive, caplog):
    _seed_searchable()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ARCHIVE_LOGGER):
        out = await archive.archive_context_join(
            archive.ContextJoinRequest(query="navio fantasma")
        )

    assert out["hits"] >= 1, out
    lines = _info_lines(caplog, "context-join")
    assert len(lines) == 1, f"one success line, got {lines}"
    assert "mode=broad" in lines[0], lines[0]
    assert "hits=1" in lines[0], lines[0]
    assert "elapsed_ms=" in lines[0], lines[0]


# ── 4. caption family preference: a settings failure must not be silent ─────
def test_caption_family_pref_settings_failure_warns(monkeypatch, caplog):
    import deps
    monkeypatch.setattr(
        deps, "settings_mgr", _BrokenSettings(OSError("settings.json is locked"), "get")
    )
    with caplog.at_level(logging.WARNING, logger=SUBTITLES_LOGGER):
        fam = subtitles._caption_family_pref()

    assert fam == subtitles._SUBTITLE_FAMILY_PREF, "the fallback is unchanged"
    msg = _only_warning(caplog).getMessage()
    assert "caption_family_pref" in msg, msg
    assert "OSError" in msg, msg
    assert "settings.json is locked" not in msg, msg


@pytest.fixture
def scratch_settings(monkeypatch, tmp_path):
    """The real settings manager pointed at a scratch file (no seam invented)."""
    from deps import settings_mgr
    from models.schemas import AppSettings

    original_file = settings_mgr._settings_file
    original = settings_mgr._settings
    settings_mgr._settings_file = tmp_path / "settings.json"
    settings_mgr._settings = AppSettings()
    yield settings_mgr._settings
    settings_mgr._settings_file = original_file
    settings_mgr._settings = original


def test_caption_family_pref_success_is_one_info_line_without_elapsed(scratch_settings, caplog):
    scratch_settings.ui_language = "pt-BR"
    with caplog.at_level(logging.INFO, logger=SUBTITLES_LOGGER):
        fam = subtitles._caption_family_pref()

    assert fam[0] == "pt", fam
    lines = _info_lines(caplog, "caption_family_pref")
    assert len(lines) == 1, f"one success line, got {lines}"
    # No timer exists in the settings path — invent nothing.
    assert "elapsed_ms=" not in lines[0], lines[0]


def test_subtitle_langs_default_settings_failure_warns(monkeypatch, caplog):
    import deps
    monkeypatch.setattr(
        deps, "settings_mgr", _BrokenSettings(OSError("settings.json is locked"), "get")
    )
    with caplog.at_level(logging.WARNING, logger=SUBTITLES_LOGGER):
        langs = subtitles._subtitle_langs_default()

    assert langs == subtitles._SUBTITLE_LANGS_DEFAULT, "the fallback is unchanged"
    msg = _only_warning(caplog).getMessage()
    assert "subtitle_langs_default" in msg, msg
    assert "OSError" in msg, msg
    assert "settings.json is locked" not in msg, msg


def test_subtitle_langs_default_success_is_one_info_line_without_elapsed(scratch_settings, caplog):
    scratch_settings.ui_language = "es"
    with caplog.at_level(logging.INFO, logger=SUBTITLES_LOGGER):
        langs = subtitles._subtitle_langs_default()

    assert langs.split(",")[0] == "es", langs
    lines = _info_lines(caplog, "subtitle_langs_default")
    assert len(lines) == 1, f"one success line, got {lines}"
    assert "elapsed_ms=" not in lines[0], lines[0]


# ── 5. no query text, payload or credential may reach the log ────────────────
async def test_the_query_text_never_reaches_the_log(_scratch_archive, monkeypatch, caplog):
    _seed_searchable()
    SECRET = "s3cr3t-token-must-not-be-logged"
    canon = f"{SECRET} navio fantasma"

    def _boom(*_a, **_kw):
        raise OSError("archive.db is locked")

    monkeypatch.setattr(archive_db, "transcript_coverage", _boom)
    with caplog.at_level(logging.WARNING, logger=ARCHIVE_LOGGER):
        await archive.archive_search(q=canon, coverage=True, semantic=False)

    text = caplog.text
    assert SECRET not in text, "the query text must not reach the log"
    assert len(canon) >= 20, "the query must be long enough to matter"
    assert "coverage=empty" in text, text


async def test_the_offending_setting_never_reaches_the_log(
    _scratch_archive, monkeypatch, caplog
):
    _seed_searchable()
    import deps
    monkeypatch.setattr(
        deps, "settings_mgr",
        _BrokenSettings(ValueError("bad value: hunter2"), "get"),
    )
    with caplog.at_level(logging.WARNING, logger=ARCHIVE_LOGGER):
        await archive.archive_search(q="navio fantasma", semantic=False)

    assert "hunter2" not in caplog.text, "the offending value must not reach the log"
    assert "bad value" not in caplog.text, caplog.text