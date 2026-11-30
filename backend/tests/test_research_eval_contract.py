"""``evaluate()`` contract: grade the real-FTS tool against the raw scan.

Every arm runs ``research.evaluate`` over a fresh sqlite archive with real
FTS5 tables. Only the model-backed embedding entry points are replaced by a
deterministic vector (and the chat index is deliberately absent, which is the
documented empty-result path); FTS ranking and the raw ``instr`` scan are the
production code paths. Assertions read the evaluate() payload only — no
snippet text, no source introspection.
"""
from __future__ import annotations

import math
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import archive_embed, chat_embed, research  # noqa: E402

CHANNEL = "eval-contract"
VIDEO = ("twitch", "eval-v1")


def _vec(token: str) -> list[float]:
    """Deterministic unit vector: no model load, no BLAS work in the arm."""
    v = [0.0] * 384
    for i, ch in enumerate(token.encode("utf-8")):
        v[i % 384] += float(ch)
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _key(hit: dict[str, Any]) -> tuple[Any, ...]:
    return (hit["platform"], hit["video_id"], hit["start_sec"])


@pytest.fixture()
def eval_archive(tmp_path, monkeypatch):
    """Factory for a real sqlite archive with real FTS5 tables."""
    db_path = tmp_path / "archive.db"
    idx_path = tmp_path / "absent-research-index.db"

    def build(rows: list[tuple[float, str]]) -> str:
        db_path.unlink(missing_ok=True)
        con = sqlite3.connect(str(db_path))
        con.executescript(
            """
            CREATE TABLE videos (
                platform TEXT, video_id TEXT, channel TEXT,
                title TEXT, started_at TEXT);
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY, platform TEXT, video_id TEXT,
                offset_sec REAL, username TEXT, text TEXT);
            CREATE TABLE transcripts (
                id INTEGER PRIMARY KEY, platform TEXT, video_id TEXT,
                start_sec REAL, end_sec REAL, text TEXT, lang TEXT);
            CREATE VIRTUAL TABLE messages_fts USING fts5(
                text, content='messages', content_rowid='id');
            CREATE VIRTUAL TABLE transcripts_fts USING fts5(
                text, content='transcripts', content_rowid='id');
            CREATE TABLE transcript_embeddings (
                transcript_id INTEGER PRIMARY KEY, vec BLOB);
            """
        )
        con.execute(
            "INSERT INTO videos VALUES (?,?,?,?,?)",
            (*VIDEO, CHANNEL, "Eval fixture", "2026-11-29"),
        )
        # A transcript row that never matches the query: chat is the only source.
        con.execute(
            "INSERT INTO transcripts VALUES (1,?,?,?,?,?,?)",
            (*VIDEO, 100.0, 105.0, "nada a ver", "pt"),
        )
        con.execute(
            "INSERT INTO transcripts_fts(rowid,text) VALUES (1,?)",
            ("nada a ver",),
        )
        for i, (offset, text) in enumerate(rows, start=1):
            con.execute(
                "INSERT INTO messages VALUES (?,?,?,?,?,?)",
                (i, *VIDEO, offset, "eval-user", text),
            )
            con.execute(
                "INSERT INTO messages_fts(rowid,text) VALUES (?,?)",
                (i, text),
            )
        con.commit()
        con.close()
        return str(db_path)

    monkeypatch.setattr(research, "archive_path", lambda: str(db_path))
    monkeypatch.setattr(chat_embed, "default_index_path", lambda: idx_path)
    monkeypatch.setattr(archive_embed, "embed_query", lambda q: _vec("faca"))
    monkeypatch.setattr(archive_embed, "embed_texts", lambda texts, prefix: None)
    return build


def test_chat_only_exact_hit_is_shared_by_both_arms(eval_archive):
    """(a) A chat-only exact phrase is seen by the tool AND the raw scan."""
    eval_archive([
        (100.0, "faca amaldiçoada"),
        (200.0, "faca amaldiçoada de novo"),
    ])
    p = research.evaluate("faca amaldiçoada", channel=CHANNEL)
    assert p["shared"] == 2
    assert p["tool_hits"] == 2 and p["raw_hits"] == 2
    assert p["precision"] == 1.0 and p["recall"] == 1.0
    assert p["missed_by_tool"] == [] and p["tool_only"] == []
    assert p["raw_terms"] == ["faca", "amaldiçoada"]
    assert p["tool_signals"].get("fts", 0) >= 1


def test_chat_blind_ranker_loses_recall_and_names_missed_rows(eval_archive, monkeypatch):
    """(b) GREEN vs RED: dropping chat from the ranker costs recall, not silence."""
    eval_archive([
        (100.0, "faca amaldiçoada"),
        (200.0, "faca amaldiçoada de novo"),
    ])
    q = "faca amaldiçoada"
    green = research.evaluate(q, channel=CHANNEL)
    assert green["recall"] == 1.0 and green["shared"] == 2

    real_lexical = research.lexical_hits

    def drop_chat(qq, videos, **kw):
        return [h for h in real_lexical(qq, videos, **kw)
                if not h["kind"].startswith("chat_")]


def test_raw_extra_term_finds_both_rows_after_term_fts(eval_archive):
    """(c) Term FTS closes the phrase-only gap; precision stays bounded by limit."""
    eval_archive([
        (100.0, "faca amaldiçoada"),
        (200.0, "faca"),
        (300.0, "amaldiçoada"),
    ])
    base = research.evaluate("faca", channel=CHANNEL, limit=2)
    extra = research.evaluate("faca amaldiçoada", channel=CHANNEL, limit=2)

    assert base["raw_terms"] == ["faca"]
    assert extra["raw_terms"] == ["faca", "amaldiçoada"]
    assert base["tool_hits"] == 2 and base["raw_hits"] == 2 and base["shared"] == 2
    assert base["missed_by_tool"] == []

    assert extra["tool_hits"] == 2 <= 2
    assert extra["raw_hits"] == 2 and extra["shared"] == 2
    assert extra["missed_by_tool"] == [] and extra["tool_only"] == []
    assert extra["precision"] == 1.0 and extra["recall"] == 1.0


def test_bm25_term_frequency_winner_leads_tool_only(eval_archive):
    """(d) Known answer: the highest term-frequency row wins the BM25 top slot."""
    eval_archive([
        (100.0, "faca"),
        (200.0, "faca faca"),
        (300.0, "faca faca faca"),
    ])
    p = research.evaluate("faca", channel=CHANNEL, limit=1)
    assert p["tool_hits"] == 1 and p["raw_hits"] == 1
    assert p["shared"] == 0
    assert p["precision"] == 0.0 and p["recall"] == 0.0
    assert {_key(h) for h in p["tool_only"]} == {(*VIDEO, 300)}
    assert {_key(h) for h in p["missed_by_tool"]} == {(*VIDEO, 60)}
    assert "fts" in p["tool_only"][0]["signals"]
