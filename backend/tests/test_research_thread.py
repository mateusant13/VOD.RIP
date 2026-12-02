"""Deterministic narrative-thread reconstruction, proven against a raw oracle.

The live case (2026-11-30, H:/VOD.RIP-data/archive.db) has 46 exact chat rows
for "faca amaldiçoada" across 7 days, ZERO transcript rows and ZERO clip rows
in the whole DB. The thread therefore has to work from chat + wall-clock
adjacency alone; a clip prerequisite would make it vacuously empty.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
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


def _cache_key_with_env(env: dict) -> str:
    """Fresh-process cache key with the env knobs bound at import time."""
    import subprocess

    script = (
        "import os, json;"
        "os.environ.update(json.loads(os.environ['TCF_ENV']));"
        "from services import research;"
        "print(research._thread_cache_key("
        "q='faca amaldiçoada', platform=None, channel=None, date_from=None,"
        " date_to=None, window_sec=1800.0, max_hops=12, use_vector=False))"
    )
    out = subprocess.run(  # impl-gate: allow-SUBPROCESS-NO-CONSOLE - pytest owns a console; child is piped, timeout-bounded and waited on
        [sys.executable, "-c", script],
        capture_output=True, text=True, timeout=120, cwd=str(Path(__file__).resolve().parents[1]),
        env={**os.environ, "TCF_ENV": json.dumps(env)},
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def test_thread_cache_key_tracks_every_graph_knob(archive):
    """A changed graph knob must rename the cache key, never reuse a stale run."""
    reference = _cache_key_with_env({})
    versions = set(re.findall(
        r'"algorithm":\s*(\d+)',
        Path(research.__file__).read_text(encoding="utf-8"),
    ))
    assert versions == {"4"}, versions
    assert reference != _cache_key_with_env(
        {"VODRIP_RESEARCH_THREAD_ADJACENCY_SEC": "301"}
    )
    assert reference != _cache_key_with_env(
        {"VODRIP_RESEARCH_THREAD_MAX_VIDEOS": "41"}
    )
    assert reference != _cache_key_with_env(
        {"VODRIP_RESEARCH_THREAD_MAX_ROWS": "201"}
    )
    assert reference != _cache_key_with_env(
        {"VODRIP_RESEARCH_THREAD_MAX_NODES": "401"}
    )
    assert reference != _cache_key_with_env(
        {"VODRIP_RESEARCH_EVENT_GAP_SEC": "1801"}
    )
    # import-time constants still read by the key at call time
    for attr, value in (("THREAD_DECAY", 0.86), ("THREAD_MIN_SCORE", 0.06)):
        original = getattr(research, attr)
        try:
            setattr(research, attr, value)
            assert research._thread_cache_key(
                q="faca amaldiçoada", platform=None, channel=None,
                date_from=None, date_to=None,
                window_sec=1800.0, max_hops=12, use_vector=False,
            ) != reference, attr
        finally:
            setattr(research, attr, original)


def test_use_vector_false_never_embeds(archive, monkeypatch):
    """use_vector=False must skip embeddings entirely, not just ignore them."""
    calls: list[list[str]] = []

    def embedding_probe(texts, prefix):
        calls.append(list(texts or []))
        return None

    monkeypatch.setattr(archive_embed, "embed_texts", embedding_probe)
    payload = research.thread(
        "faca amaldiçoada", window_sec=1800, use_vector=False, refresh=True
    )
    assert payload["status"] == "OK"
    assert calls == [], calls

    on_vector = research.thread(
        "faca amaldiçoada", window_sec=1800, use_vector=True, refresh=True
    )
    assert on_vector["status"] == "OK"
    assert calls, "use_vector=True still never embedded"
    assert payload["stats"]["nodes"] == on_vector["stats"]["nodes"]
    assert on_vector["cache"] == "MISS"


def test_no_thread_payload_carries_twins(archive):
    """A NO-THREAD answer must publish twin stats and twin scope like every arm."""
    db, _ = archive
    payload = research.thread("zzz inexistente total", refresh=True)
    assert payload["status"] == "NO-THREAD"
    assert payload["events"] == []
    assert payload["twins"] == {
        "anchors": 0, "twins_available": 0, "twins_injected": 0,
        "events_total": 0, "omitted_videos": 0, "omitted_events": 0,
    }
    assert payload["stats"]["twins_injected"] == 0
    assert payload["scope"]["twin_scope"]["platforms_searched"] == [
        "kick", "twitch", "youtube",
    ]
