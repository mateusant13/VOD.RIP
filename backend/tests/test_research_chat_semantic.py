"""Real-consumer tests for unified transcript+chat research.

The regression these pin is measured on the live archive (2026-11-29): the
"cursed knife" question has 3 exact hits in CHAT and 0 in transcript. A
transcript-only semantic search answers "nothing found" while the evidence
is sitting in messages_fts. Every test below uses a real sqlite archive with
real FTS tables, not a mocked search result.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import archive_embed, chat_embed, research  # noqa: E402


def _vec(token: str) -> np.ndarray:
    """Deterministic unit vector for a word, no model load."""
    v = np.zeros(384, dtype=np.float32)
    for i, ch in enumerate(token.encode("utf-8")):
        v[i % 384] += float(ch)
    n = float(np.linalg.norm(v))
    return v / (n or 1.0)


@pytest.fixture()
def archive(tmp_path, monkeypatch):
    db = tmp_path / "archive.db"
    con = sqlite3.connect(str(db))
    con.executescript(
        """
        CREATE TABLE videos (
            platform TEXT, video_id TEXT, channel TEXT, title TEXT, started_at TEXT);
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, platform TEXT, video_id TEXT,
            offset_sec REAL, username TEXT, text TEXT);
        CREATE TABLE transcripts (
            id INTEGER PRIMARY KEY, platform TEXT, video_id TEXT,
            start_sec REAL, end_sec REAL, text TEXT, lang TEXT);
        CREATE VIRTUAL TABLE messages_fts USING fts5(text, content='messages', content_rowid='id');
        CREATE VIRTUAL TABLE transcripts_fts USING fts5(text, content='transcripts', content_rowid='id');
        CREATE TABLE transcript_embeddings (transcript_id INTEGER PRIMARY KEY, vec BLOB);
        """
    )
    con.execute(
        "INSERT INTO videos VALUES ('twitch','v1','cellbit','GTA 666','2026-11-26')"
    )
    # The only evidence for the query is in chat; transcript says nothing.
    con.execute(
        "INSERT INTO messages VALUES (1,'twitch','v1',4403.183,'chatuser',"
        "'cade a faca amaldiçoada')"
    )
    con.execute(
        "INSERT INTO messages_fts(rowid,text) VALUES (1,'cade a faca amaldiçoada')"
    )
    con.execute(
        "INSERT INTO messages VALUES (2,'twitch','v1',900.0,'chatuser','so a faca')"
    )
    con.execute(
        "INSERT INTO messages_fts(rowid,text) VALUES (2,'so a faca')"
    )
    con.execute(
        "INSERT INTO messages VALUES (3,'twitch','v1',1000.0,'chatuser',"
        "'faca amaldiçoada de novo')"
    )
    con.execute(
        "INSERT INTO messages_fts(rowid,text) VALUES (3,'faca amaldiçoada de novo')"
    )
    con.execute(
        "INSERT INTO messages VALUES (4,'twitch','v1',1100.0,'chatuser','faca faca faca')"
    )
    con.execute(
        "INSERT INTO messages_fts(rowid,text) VALUES (4,'faca faca faca')"
    )
    con.execute(
        "INSERT INTO transcripts VALUES (1,'twitch','v1',100,105,'nada a ver','pt')"
    )
    con.execute(
        "INSERT INTO transcripts_fts(rowid,text) VALUES (1,'nada a ver')"
    )
    con.execute(
        "INSERT INTO transcript_embeddings VALUES (1, ?)",
        (_vec("unrelated").tobytes(),),
    )
    con.commit()
    con.close()

    idx = tmp_path / "research-index.db"
    monkeypatch.setattr(research, "archive_path", lambda: str(db))
    monkeypatch.setattr(chat_embed, "default_index_path", lambda: idx)
    monkeypatch.setattr(archive_embed, "embed_query", lambda q: _vec("faca"))
    monkeypatch.setattr(archive_embed, "embed_texts", lambda texts, prefix: None)
    return db, idx


def test_chat_bucket_boundaries_are_broadcast_clock_not_row_count():
    rows = [
        {"platform": "twitch", "video_id": "v", "offset_sec": 59.0, "username": "a", "text": "one"},
        {"platform": "twitch", "video_id": "v", "offset_sec": 60.0, "username": "b", "text": "two"},
        {"platform": "twitch", "video_id": "v", "offset_sec": 61.0, "username": "c", "text": "three"},
    ]
    buckets = chat_embed.bucket_rows(rows, bucket_sec=60)
    assert [(b["bucket_sec"], b["n_msgs"]) for b in buckets] == [(0, 1), (60, 2)]
    assert buckets[1]["t_start"] == 60.0 and buckets[1]["t_end"] == 61.0


def test_bucket_text_and_message_counts_are_bounded():
    rows = [
        {"platform": "twitch", "video_id": "v", "offset_sec": float(i), "username": "u", "text": "x" * 500}
        for i in range(200)
    ]
    buckets = chat_embed.bucket_rows(rows, bucket_sec=60, max_msgs=3, max_chars=120)
    assert len(buckets) == 4
    assert all(b["n_msgs"] <= 3 for b in buckets)
    assert all(len(b["text"]) <= 120 for b in buckets)


def test_lexical_hits_rank_bm25_best_first(archive):
    """-bm25 is positive for a better match; ASC would bury the best row."""
    videos = research._candidates("faca", channel="cellbit")
    hits = research.lexical_hits("faca", videos, limit=10)
    chat = [h for h in hits if h["kind"] == "chat_lexical"]
    assert len(chat) >= 4
    assert chat[0]["snippet"].count("faca") == 3, "term-frequency winner must rank first"
    assert chat[-1]["snippet"].count("faca") == 1


def test_raw_arm_finds_chat_only_evidence(archive):
    payload = research.raw_hits("faca amaldiçoada", channel="cellbit")
    assert payload["hits"], "the raw arm must see evidence in messages, not transcripts"
    hit = payload["hits"][0]
    assert hit["kind"] == "raw_scan"
    assert hit["platform"] == "twitch" and hit["video_id"] == "v1"
    assert "faca amaldiçoada" in hit["snippet"]


def test_hybrid_research_ranks_chat_when_transcript_is_empty(archive):
    payload = research.research("faca amaldiçoada", channel="cellbit", limit=5)
    assert any(h["video_id"] == "v1" for h in payload["hits"])
    assert payload["signals"].get("fts", 0) >= 1
    assert payload["counts"]["videos"] == 1


def test_eval_detects_a_ranker_that_ignores_chat(archive, monkeypatch):
    good = research.evaluate("faca amaldiçoada", channel="cellbit")
    assert good["recall"] > 0 and good["shared"] >= 1

    # Break ONLY the chat lexical path; the raw arm stays intact. A tool that
    # can no longer see chat must lose recall, not silently report a pass.
    monkeypatch.setattr(research, "lexical_hits", lambda q, videos, **kw: [])
    bad = research.evaluate("faca amaldiçoada", channel="cellbit")
    assert bad["recall"] == 0
    assert bad["missed_by_tool"], "the disagreement list must name the missed raw hit"


def test_phrase_evidence_outweighs_vector_only_flood(archive, monkeypatch):
    """An exact chat phrase must outrank generic, near-identical chat vectors."""
    phrase = research.lexical_hits("faca amaldiçoada", [{"platform": "twitch", "video_id": "v1"}])[0]
    vectors = [
        {
            "kind": "chat_semantic",
            "platform": "twitch",
            "video_id": "v1",
            "start_sec": float(i * 60),
            "end_sec": float(i * 60 + 60),
            "offset_sec": float(i * 60),
            "score": 0.999 - i * 0.000001,
            "snippet": f"generic vector passage {i}",
        }
        for i in range(60)
    ]
    vectors.extend({**vectors[0], "snippet": f"repeated generic line {i}"} for i in range(30))
    vectors.append({**phrase, "kind": "chat_semantic", "score": 0.99, "snippet": "Unrelated longer excerpt. " * 8})
    monkeypatch.setattr(chat_embed, "vector_search", lambda *a, **k: vectors)

    payload = research.research("faca amaldiçoada", channel="cellbit", limit=5, mode="chat_only")
    assert any("cade a faca amaldiçoada" in h["snippet"] for h in payload["hits"]), (
        "the exact phrase row was buried by vector-only candidates"
    )
    assert payload["signals"].get("fts", 0) >= 2
    assert "fts" in payload["hits"][0]["signals"]
    assert all(len(hit["signals"]) == len(set(hit["signals"])) for hit in payload["hits"])

def test_term_fts_recovers_raw_only_chat(archive):
    """The tool must find rows the exact phrase misses but the raw arm sees."""
    payload = research.research("faca amaldiçoada", channel="cellbit", limit=10)
    starts = {int(h["start_sec"]) for h in payload["hits"]}
    assert 900 in starts, "the 'so a faca' row must surface via term FTS"
    assert payload["signals"].get("fts_terms", 0) >= 1

def test_fts_phrase_is_escaped(archive):
    assert research._fts_phrase('faca "amaldiçoada" OR lixo') == '"faca amaldiçoada OR lixo"'
    assert research._fts_terms("placar campeonato de futebol") == '"placar" OR "campeonato" OR "futebol"'


def _multi_platform_archive(tmp_path, monkeypatch):
    """One personality, three platform slugs, one raw clue on each."""
    db = tmp_path / "platforms.db"
    con = sqlite3.connect(str(db))
    con.executescript(
        """
        CREATE TABLE videos (
            platform TEXT, video_id TEXT, channel TEXT, title TEXT, started_at TEXT);
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, platform TEXT, video_id TEXT,
            offset_sec REAL, username TEXT, text TEXT);
        CREATE TABLE transcripts (
            id INTEGER PRIMARY KEY, platform TEXT, video_id TEXT,
            start_sec REAL, end_sec REAL, text TEXT, lang TEXT);
        CREATE VIRTUAL TABLE messages_fts USING fts5(text, content='messages', content_rowid='id');
        CREATE VIRTUAL TABLE transcripts_fts USING fts5(text, content='transcripts', content_rowid='id');
        CREATE TABLE transcript_embeddings (transcript_id INTEGER PRIMARY KEY, vec BLOB);
        """
    )
    rows = (
        ("youtube", "yt1", "CellbitLives"),
        ("twitch", "tw1", "cellbit"),
        ("kick", "kc1", "cellbit"),
    )
    for i, (platform, vid, channel) in enumerate(rows, 1):
        con.execute(
            "INSERT INTO videos VALUES (?,?,?,?,?)",
            (platform, vid, channel, "live", "2026-11-26"),
        )
        con.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?)",
            (i, platform, vid, 100.0, "u", "faca amaldiçoada na praça"),
        )
        con.execute(
            "INSERT INTO messages_fts(rowid,text) VALUES (?,?)",
            (i, "faca amaldiçoada na praça"),
        )
    con.commit()
    con.close()
    monkeypatch.setattr(research, "archive_path", lambda: str(db))
    monkeypatch.setattr(chat_embed, "default_index_path", lambda: tmp_path / "idx.db")
    monkeypatch.setattr(archive_embed, "embed_query", lambda q: _vec("faca"))
    monkeypatch.setattr(archive_embed, "embed_texts", lambda t, p: None)
    return db


def test_channel_alias_family_spans_all_three_platforms(tmp_path, monkeypatch):
    db = _multi_platform_archive(tmp_path, monkeypatch)
    vids = chat_embed.candidate_videos(db, channel="cellbitlives", limit=1)
    assert sorted(v["platform"] for v in vids) == ["kick", "twitch", "youtube"], (
        "a YouTube slug must not silently drop Twitch and Kick"
    )
    assert chat_embed._channel_key("CellbitLives") == chat_embed._channel_key("cellbit")


def test_explicit_platform_filter_is_reported_not_silent(tmp_path, monkeypatch):
    _multi_platform_archive(tmp_path, monkeypatch)
    default = research.raw_hits("faca amaldiçoada", channel="cellbitlives", limit=5)
    assert default["scope"]["excluded"] == []
    assert default["scope"]["platforms_searched"] == ["kick", "twitch", "youtube"]
    restricted = research.raw_hits("faca amaldiçoada", channel="cellbitlives",
                                   platform="youtube", limit=5)
    removed = restricted["scope"]["excluded"][0]["removed"]
    assert set(removed) == {"twitch", "kick"}
    assert restricted["scope"]["excluded"][0]["reason"] == "explicit platform filter"


def test_research_and_eval_payloads_carry_scope(tmp_path, monkeypatch):
    _multi_platform_archive(tmp_path, monkeypatch)
    answer = research.research("faca amaldiçoada", channel="cellbit", limit=5)
    assert answer["scope"]["platforms_searched"] == ["kick", "twitch", "youtube"]
    graded = research.evaluate("faca amaldiçoada", channel="cellbit", limit=5)
    assert graded["scope"] == answer["scope"]
