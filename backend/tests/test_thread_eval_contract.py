"""Contract test for scripts/vodrip-thread-eval.py.

No result is mocked: a real SQLite archive with real FTS5 tables is built, and
both arms are the real ``research.thread`` / ``research.raw_hits`` functions.
The synthetic gold spans three platforms and one negative row; a clip exists
on only one platform to prove that a missing clip is not a missing event.

VODRIP_THREAD_EVAL_BACKEND may point at another tree's ``backend`` directory
while a thread implementation is still unlanded on the main ref. It changes
which real module is imported, never the values returned by that module.
"""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "vodrip-thread-eval.py"
BACKEND = Path(os.environ.get("VODRIP_THREAD_EVAL_BACKEND", str(ROOT / "backend")))
sys.path.insert(0, str(BACKEND))

# Load the real research package BEFORE the script inserts its own backend at
# sys.path[0]; this keeps the env-selected tree authoritative for both arms.
from services import research as real_research  # noqa: E402,F401
from services import archive_embed  # noqa: E402

_spec = importlib.util.spec_from_file_location("vodrip_thread_eval", SCRIPT)
assert _spec and _spec.loader
eval_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(eval_script)

QUERY = "faca amaldiçoada"
PLATFORMS = ("twitch", "kick", "youtube")
GOLD_OFFSET = 600.0          # bucket 600 (60 s granularity, both sources)
GOLD_BUCKET = 600
NEGATIVE_OFFSET = 1800.0     # no query term: never gold, never a thread anchor
NEGATIVE_BUCKET = 1800
MIN_ARCHIVE_BYTES = 1024 ** 3


def _schema(con: sqlite3.Connection) -> None:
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
        CREATE TABLE transcript_embeddings (
            transcript_id INTEGER PRIMARY KEY, vec BLOB);
        CREATE TABLE clips (
            id INTEGER PRIMARY KEY, platform TEXT, video_id TEXT,
            start_sec REAL, title TEXT);
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            text, content='messages', content_rowid='id');
        CREATE VIRTUAL TABLE transcripts_fts USING fts5(
            text, content='transcripts', content_rowid='id');
        CREATE INDEX messages_video ON messages(platform, video_id, offset_sec);
        CREATE INDEX transcripts_video ON transcripts(platform, video_id, start_sec);
        """
    )


@pytest.fixture()
def gold_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Build a bounded real-FTS5 archive: 3 positive platforms + 1 negative."""
    db = tmp_path / "archive.db"
    idx = tmp_path / "research-index.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db))
    monkeypatch.setenv("VODRIP_RESEARCH_INDEX_DB", str(idx))
    started = (date.today() - timedelta(days=1)).isoformat() + "T12:00:00+00:00"

    con = sqlite3.connect(str(db))
    _schema(con)
    row = 0
    for platform in PLATFORMS:
        channel = "CellbitLives" if platform == "youtube" else "cellbitlives"
        con.execute(
            "INSERT INTO videos VALUES (?,?,?,?,?)",
            (platform, f"vid-{platform}", channel, f"live {platform}", started),
        )
        row += 1
        chat = "a faca amaldiçoada aparece de novo"
        con.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?)",
            (row, platform, f"vid-{platform}", GOLD_OFFSET, "viewer", chat),
        )
        con.execute("INSERT INTO messages_fts(rowid,text) VALUES (?,?)", (row, chat))
        row += 1
        asr = "a faca amaldiçoada brilha"
        con.execute(
            "INSERT INTO transcripts VALUES (?,?,?,?,?,?,?)",
            (row, platform, f"vid-{platform}", GOLD_OFFSET + 20, GOLD_OFFSET + 25, asr, "pt"),
        )
        con.execute("INSERT INTO transcripts_fts(rowid,text) VALUES (?,?)", (row, asr))
    row += 1
    negative = "a colher de ferro brilha"
    con.execute(
        "INSERT INTO messages VALUES (?,?,?,?,?,?)",
        (row, "youtube", "vid-youtube", NEGATIVE_OFFSET, "viewer", negative),
    )
    con.execute("INSERT INTO messages_fts(rowid,text) VALUES (?,?)", (row, negative))
    # One clip hint only: every platform still has a gold event without one.
    con.execute(
        "INSERT INTO clips VALUES (1,?,?,?,?)",
        ("kick", "vid-kick", GOLD_OFFSET + 10, "clipe da faca"),
    )
    con.commit()
    con.close()
    return db, started[:10]


def _both_arms(db: Path, since: str) -> dict:
    return eval_script.compare(
        QUERY, db=str(db), channel="cellbitlives", since=since,
        to=date.today().isoformat(), days=7, use_vector=False,
    )


def test_three_platform_gold_and_one_line_per_arm_per_platform(gold_archive):
    db, since = gold_archive
    payload = _both_arms(db, since)

    assert payload["bucket_sec"] == 60
    assert payload["gold_hits"] == 3
    assert sorted(k[0] for k in payload["gold_keys"]) == sorted(PLATFORMS)
    assert all(k[2] == GOLD_BUCKET for k in payload["gold_keys"])

    rows = payload["rows"]
    assert len(rows) == 6
    assert {r["arm"] for r in rows} == {"thread", "raw"}
    for platform in PLATFORMS:
        assert {(r["arm"], r["platform"]) for r in rows if r["platform"] == platform} == {
            ("thread", platform), ("raw", platform),
        }
    # No average across arms or platforms: every cell carries its own counts.
    assert all({"precision", "recall", "f1", "missing", "bloat", "clips"} <= set(r) for r in rows)


def test_raw_is_the_reference_and_thread_finds_each_gold_bucket(gold_archive):
    db, since = gold_archive
    payload = _both_arms(db, since)
    rows = {(r["arm"], r["platform"]): r for r in payload["rows"]}

    for platform in PLATFORMS:
        raw = rows["raw", platform]
        assert (raw["precision"], raw["recall"], raw["f1"]) == (1.0, 1.0, 1.0)
        assert raw["missing"] == [] and raw["bloat"] == []

        thread = rows["thread", platform]
        assert thread["predicted"] >= 1
        assert thread["shared"] >= 1, f"thread lost the gold bucket on {platform}: {payload}"
        assert thread["recall"] == 1.0
        assert thread["missing"] == []
        assert thread["precision"] == round(thread["shared"] / thread["predicted"], 4)
        assert thread["f1"] == round(
            2 * thread["precision"] * thread["recall"]
            / (thread["precision"] + thread["recall"]), 4,
        )


def test_negative_is_not_gold_and_clips_are_hints_only(gold_archive):
    db, since = gold_archive
    payload = _both_arms(db, since)

    assert all(k[2] != NEGATIVE_BUCKET for k in payload["gold_keys"]), payload["gold_keys"]
    assert all(k[2] != NEGATIVE_BUCKET for k in payload["thread_keys"]), payload["thread_keys"]
    assert payload["clip_buckets"] == 1

    rows = {(r["arm"], r["platform"]): r for r in payload["rows"]}
    assert rows["thread", "kick"]["clips"] == 1
    assert rows["raw", "kick"]["clips"] == 1
    for platform in ("twitch", "youtube"):
        for arm in ("thread", "raw"):
            assert rows[arm, platform]["clips"] == 0
            assert rows[arm, platform]["gold"] == 1
    assert payload["clips_are_hints_only"] is True


def test_cli_defaults_and_60s_granularity():
    args = eval_script.build_parser().parse_args(["q", "--db", "H:/VOD.RIP-data/archive.db"])
    assert args.days == 7.0
    assert args.channel == "cellbitlives"
    assert eval_script.BUCKET_SEC == 60
    assert eval_script.window(7.0, date(2026, 11, 30)) == ("2026-11-23", "2026-11-30")


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """One bounded, waited-on child per call; pytest owns the console."""
    return subprocess.run(  # impl-gate: allow-SUBPROCESS-NO-CONSOLE - pytest owns a console; child is piped, timeout-bounded and waited on
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, timeout=45,
    )


def test_cli_refuses_small_and_off_root_db(tmp_path: Path):
    tiny = tmp_path / "tiny.db"
    tiny.write_bytes(b"not-an-archive")
    sparse = tmp_path / "big-off-root.db"
    with sparse.open("wb") as handle:
        handle.truncate(MIN_ARCHIVE_BYTES + 1)  # sparse: large stat, no 1 GiB write

    for db in (tiny, sparse):
        proc = _run_cli(QUERY, "--db", str(db))
        assert proc.returncode == 3, (db, proc.stdout, proc.stderr)
        assert eval_script.DB_GUARD_WARNING in proc.stderr
        assert str(db) in proc.stderr

    no_db = _run_cli(QUERY)
    assert no_db.returncode == 2


def test_evaluate_keys_bucket_a_fractional_twin_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """evaluate() must floor to 60 s, or a 1234.5 s twin start never matches 1200."""
    assert real_research._eval_key(
        {"platform": "kick", "video_id": "v", "start_sec": 1234.5}
    ) == ("kick", "v", 1200)
    assert real_research._eval_key(
        {"platform": "kick", "video_id": "v", "start_sec": 1239.99}
    ) == ("kick", "v", 1200)
    assert real_research._eval_key(
        {"platform": "kick", "video_id": "v", "start_sec": 1200}
    ) == ("kick", "v", 1200)

    # End-to-end: a twin hit at a fractional start must share the raw bucket.
    db = tmp_path / "archive.db"
    idx = tmp_path / "research-index.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db))
    monkeypatch.setenv("VODRIP_RESEARCH_INDEX_DB", str(idx))
    day = date.today() - timedelta(days=1)

    con = sqlite3.connect(str(db))
    _schema(con)
    con.execute(
        "INSERT INTO videos VALUES (?,?,?,?,?)",
        ("twitch", "vid-src", "cellbitlives", "live",
         day.isoformat() + "T12:00:00+00:00"),
    )
    con.execute(
        "INSERT INTO videos VALUES (?,?,?,?,?)",
        ("kick", "vid-twin", "cellbitlives", "live",
         day.isoformat() + "T12:00:30+00:00"),
    )
    for row, (platform, video_id, offset) in enumerate(
        (("twitch", "vid-src", 1234.5), ("kick", "vid-twin", 1264.5)), start=1
    ):
        text = "a faca amaldiçoada aparece"
        con.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?)",
            (row, platform, video_id, offset, "viewer", text),
        )
        con.execute("INSERT INTO messages_fts(rowid,text) VALUES (?,?)", (row, text))
    con.commit()
    con.close()

    monkeypatch.setattr(archive_embed, "embed_query", lambda q: None)
    payload = real_research.evaluate(
        QUERY, channel="cellbitlives",
        date_from=day.isoformat(), date_to=date.today().isoformat(),
        limit=5,
    )
    assert payload["tool_hits"] >= 1, payload
    assert payload["raw_hits"] >= 1, payload
    assert payload["shared"] >= 1, payload
    assert payload["precision"] == 1.0, payload
    assert payload["recall"] == 1.0, payload
