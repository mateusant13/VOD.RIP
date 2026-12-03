"""Deterministic narrative-thread reconstruction, proven against a raw oracle.

The live case (2026-11-30, H:/VOD.RIP-data/archive.db) has 46 exact chat rows
for "faca amaldiçoada" across 7 days, ZERO transcript rows and ZERO clip rows
in the whole DB. The thread therefore has to work from chat + wall-clock
adjacency alone; a clip prerequisite would make it vacuously empty.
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
    v = np.zeros(384, dtype=np.float32)
    for i, ch in enumerate(token.encode("utf-8")):
        v[i % 384] += float(ch)
    n = float(np.linalg.norm(v))
    return v / (n or 1.0)


@pytest.fixture()
def archive(tmp_path, monkeypatch):
    """Three platforms, same wall-clock minute, exact anchor only on Twitch."""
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
        CREATE VIRTUAL TABLE messages_fts
            USING fts5(text, content='messages', content_rowid='id');
        CREATE VIRTUAL TABLE transcripts_fts
            USING fts5(text, content='transcripts', content_rowid='id');
        CREATE TABLE transcript_embeddings (transcript_id INTEGER PRIMARY KEY, vec BLOB);
        """
    )
    con.executemany(
        "INSERT INTO videos VALUES (?,?,?,?,?)",
        [
            ("twitch", "v1", "cellbit", "cursed knife", "2026-11-26T20:00:00+00:00"),
            ("youtube", "v2", "CellbitLives", "GTA", "2026-11-26T21:00:00+00:00"),
            ("kick", "v3", "cellbit", "GTA", "2026-11-26T21:10:00+00:00"),
        ],
    )
    rows = [
        (1, "twitch", "v1", 4403.183, "a", "cade a faca amaldiçoada"),
        (2, "youtube", "v2", 800.0, "b", "o quadro de investigação com símbolos"),
        (3, "kick", "v3", 200.0, "c", "torre de rádio e o diário do agente"),
        (4, "twitch", "v1", 4410.0, "d", "e a faca amaldiçoada de novo"),
    ]
    con.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?)", rows)
    con.executemany(
        "INSERT INTO messages_fts(rowid,text) VALUES (?,?)",
        [(r[0], r[5]) for r in rows],
    )
    con.commit()
    con.close()

    idx = tmp_path / "research-index.db"
    monkeypatch.setattr(research, "archive_path", lambda: str(db))
    monkeypatch.setattr(chat_embed, "default_index_path", lambda: idx)
    monkeypatch.setattr(archive_embed, "embed_query", lambda q: _vec("faca"))
    monkeypatch.setattr(archive_embed, "embed_texts", lambda texts, prefix: None)
    monkeypatch.setattr(archive_embed, "embed_fingerprint", lambda: "test-fp")
    return db, idx


def test_exact_hits_outside_recent_vods_keep_the_source_offset(archive, monkeypatch):
    db, _ = archive
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE videos SET started_at = NULL WHERE video_id = 'v1'")
        conn.executemany(
            "INSERT INTO videos VALUES ('twitch', ?, 'cellbit', 'recent', '2026-11-29')",
            [(f"recent-{index}",) for index in range(3)],
        )
    monkeypatch.setattr(research, "THREAD_MAX_VIDEOS", 1)
    recent = research._candidates("faca amaldiçoada", platform="twitch", limit=3)
    assert "v1" not in {video["video_id"] for video in recent}

    payload = research.thread(
        "faca amaldiçoada", platform="twitch", use_vector=False, refresh=True
    )
    assert payload["status"] == "OK"
    assert payload["threads"] == []
    assert payload["stats"]["undated_events"] == 1
    event, = payload["events"]
    assert (event["video_id"], event["start_sec"], event["end_sec"]) == ("v1", 4380, 4440)
    assert event["wall_ts"] is None
    assert event["sources"] == ["chat"]
    assert len(event["snippets"]) == 2

    dated_only = research.thread(
        "faca amaldiçoada", platform="twitch", date_from="2026-01-01",
        use_vector=False, refresh=True,
    )
    assert dated_only["events"] == []


def test_thread_crosses_platforms_without_any_clip(archive):
    """No clips table exists; the thread must still follow wall-clock context."""
    payload = research.thread("faca amaldiçoada", window_sec=1800, refresh=True)
    assert payload["status"] == "OK"
    assert payload["stats"]["anchors"] >= 1
    assert payload["stats"]["clip_hints"] == 0
    platforms = {e["platform"] for e in payload["events"]}
    assert platforms == {"twitch", "youtube", "kick"}, platforms
    assert all(not e["clip"] for e in payload["events"])
    assert set(payload["scope"]["platforms_searched"]) == {"twitch", "youtube", "kick"}


def test_thread_is_reproducible_and_cache_hits(archive):
    first = research.thread("faca amaldiçoada", window_sec=1800, refresh=True)
    second = research.thread("faca amaldiçoada", window_sec=1800)
    assert first["cache"] if "cache" in first else True
    assert second["cache"] == "HIT"
    assert [(e["platform"], e["video_id"], e["start_sec"]) for e in first["events"]] == [
        (e["platform"], e["video_id"], e["start_sec"]) for e in second["events"]
    ]


def test_thread_no_anchor_is_typed_not_an_exception(archive):
    payload = research.thread("zzz inexistente total", refresh=True)
    assert payload["status"] == "NO-THREAD"
    assert payload["events"] == []
    assert payload["threads"] == []
    assert payload["scope"]["archive"] == str(archive[0])


def test_thread_expansion_obeys_node_ceiling(archive, monkeypatch):
    """A poisoned long VOD must stop at the product ceiling, not the corpus size."""
    monkeypatch.setattr(research, "THREAD_MAX_NODES", 3)
    monkeypatch.setattr(research, "THREAD_MAX_ROWS", 200)
    payload = research.thread("faca amaldiçoada", window_sec=1800, refresh=True)
    assert payload["stats"]["nodes"] <= 3
    assert payload["stats"]["omitted_nodes"] >= 0


def test_thread_cache_key_tracks_graph_knobs(archive, monkeypatch):
    """Every env-derived graph knob must invalidate a cached thread key."""
    def key() -> str:
        return research._thread_cache_key(
            "faca amaldiçoada", platform=None, channel=None,
            date_from=None, date_to=None, window_sec=1800.0,
            max_hops=12, use_vector=True,
        )

    baseline = key()
    changed: dict[str, str] = {}
    for knob, value in (
        ("THREAD_ADJACENCY_SEC", 137.0),
        ("THREAD_DECAY", 0.42),
        ("THREAD_MIN_SCORE", 0.42),
        ("THREAD_MAX_VIDEOS", 7),
        ("THREAD_MAX_ROWS", 17),
        ("THREAD_MAX_NODES", 11),
        ("EVENT_GAP_SEC", 60.0),
    ):
        monkeypatch.setattr(research, knob, value)
        changed[knob] = key()
    assert len({baseline, *changed.values()}) == len(changed) + 1, changed


def test_thread_use_vector_false_skips_embeddings(archive, monkeypatch):
    """The off arm must not pay for passage embeddings; the on arm must."""
    calls: list[int] = []
    monkeypatch.setattr(research, "_node_vectors", lambda nodes: calls.append(len(nodes)))

    on = research.thread("faca amaldiçoada", window_sec=1800,
                         use_vector=True, refresh=True)
    assert on["events"] and calls, "control: the vector walk never ran"
    calls.clear()
    off = research.thread("faca amaldiçoada", window_sec=1800,
                          use_vector=False, refresh=True)
    assert off["status"] == "OK" and off["events"]
    assert calls == []


def test_no_thread_payload_reports_twins(archive):
    """The early NO-THREAD exit must match the normal twins/scope contract."""
    empty = research.thread("zzz inexistente total", refresh=True)
    full = research.thread("faca amaldiçoada", window_sec=1800, refresh=True)
    assert empty["status"] == "NO-THREAD"
    assert empty["twins"]["twins_injected"] == 0
    assert empty["twins"]["events_total"] == 0
    assert empty["twins"].keys() == full["twins"].keys()
    assert empty["scope"].keys() == full["scope"].keys()
    assert set(empty["scope"]["twin_scope"]["platforms_searched"]) == {
        "twitch", "youtube", "kick"}
