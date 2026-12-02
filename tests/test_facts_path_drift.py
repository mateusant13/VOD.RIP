"""Every archive candidate is reported, with the status that names what it is.

WHY THIS EXISTS
---------------
Measured on this box 2026-12-02: `scripts/facts.mjs:87-105` picked the single
`archive.db` with the newest `mtime` and silently dropped the others. Sorting by
mtime is a claim `stat()` cannot prove — it is how an ORPHANED predecessor gets
named as the archive while the live file's real state never appears. This box has
carried exactly that shape repeatedly: the live `H:` archive's main file has been
absent while only `archive.db-wal` and `archive.db-shm` survived, and a `G:`
orphan (`docs/workspace.md:220-225`, `scripts/observability/probe.py:101-102`)
carried a newer mtime. Two separate wrong reports this project has had came from
reading an orphan.

The second defect is the census instrument: `scripts/archive-census.py:48` has no
schema guard, so `--db H:/VOD.RIP-data/research-index.db` died with a raw
`sqlite3.OperationalError: no such table: videos` instead of a typed refusal
naming what is actually in that file, and `:154` reported `db_bytes` from the
module-level `DB` (the volume default), not from `--db` — a refused or
sidecar-only path gets a number belonging to a different file.

Contract pinned here:
  * one row PER candidate, each with the path, its status
    (live / orphan / missing / sidecar-only), and its instrument;
  * a marker for a path with only `-wal`/`-shm` sidecars left is `sidecar-only`,
    never `missing` and never renamed `live`;
  * an existing orphan is never renamed `live` by mtime;
  * archive-census refuses a wrong-schema DB with a typed CANNOT-MEASURE and the
    ACTUAL table list, refuses `-wal`/`-shm` paths with a typed error, keeps the
    rc-4 missing-path arm, and reports `db_bytes` of `args.db`.

Every arm builds its own synthetic candidates. Nothing here reads a real archive
and no live path's size or mtime is asserted: a test that touches the 19 GB file
describes the box, not the code, and this box's archive state changes under an
open app (measured twice within one hour on 2026-12-02 — a stale hardcoded fact
is exactly what this lane exists to stop).
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FACTS = REPO / "scripts" / "facts.mjs"
CENSUS = REPO / "scripts" / "archive-census.py"

REQUIRED_TABLES = ("videos", "transcripts", "archive_jobs")


# ==========================================================================
# 1. facts.mjs — ONE row per archive candidate, with an explicit status
# ==========================================================================
class TestFactsReportsEveryArchiveCandidate:
    """A dropped candidate is a missing fact, and a silent orphan is a lie.

    Each arm pins the candidate paths through `VODRIP_ARCHIVE_DB` +
    `VODRIP_DATA_DIR` inside a scratch dir, so the real `H:`/`G:` archives are
    never read and the assertion cannot drift with the box.
    """

    @staticmethod
    def _run_facts(env_extra: dict[str, str]) -> dict:
        env = dict(os.environ)
        env.setdefault("VODRIP_API", "http://127.0.0.1:9")  # nothing listens: facts must stay honest
        env.update(env_extra)
        # Run from the REPO (where scripts/facts.mjs lives), never from tmp_path:
        # the candidate paths come from the env, so the byte shape is synthetic
        # while the entrypoint stays the real one. cwd also drives facts' git arm.
        proc = subprocess.run(
            ["node", "scripts/facts.mjs", "--json"],
            cwd=REPO, env=env, capture_output=True, text=True,
            timeout=180, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        return {row["label"]: row for row in payload["rows"]}

    @staticmethod
    def _seed(path: Path, size: int = 4 * 1024 * 1024, mtime_s: float | None = None) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\0" * size)
        if mtime_s is not None:
            os.utime(path, (mtime_s, mtime_s))
        return path

    def test_every_candidate_is_reported_with_path_and_size(self, tmp_path: Path):
        """Two existing candidates must both appear, never only the newest."""
        data_dir = tmp_path / "data"
        orphan_dir = tmp_path / "orphans"
        resolved = self._seed(data_dir / "archive.db", 4096, mtime_s=1_000_000_000)
        orphan = self._seed(
            # The APPDATA candidate is <APPDATA>/VOD.RIP/archive.db, so the orphan
            # is seeded where the probe will actually look for it.
            orphan_dir / "VOD.RIP" / "archive.db", 8192, mtime_s=2_000_000_000
        )

        rows = self._run_facts(
            {
                "VODRIP_DATA_DIR": str(data_dir),
                "APPDATA": str(orphan_dir),
                "VODRIP_ARCHIVE_DB": "",
                # No fixed-drive fallbacks: the real H:/G: archives on this box
                # must never leak into an arm about a scratch tree.
                "VODRIP_ARCHIVE_DRIVE_CANDIDATES": "",
            },
        )

        note = rows["archive.db"]["note"]
        assert str(resolved) in note, (
            f"the candidate {resolved} was silently dropped: {note}"
        )
        assert str(orphan) in note, (
            f"the newer-mtime candidate {orphan} was silently dropped: {note}"
        )
        # The live answer follows the PRODUCT's resolution order, not mtime.
        assert rows["archive.db"]["instrument"] == f"stat({resolved})", (
            f"mtime must not decide which file is live: {note}"
        )

    def test_a_path_with_only_wal_and_shm_is_not_reported_as_missing(
        self, tmp_path: Path
    ):
        """A main file gone with sidecars left is its own state.

        Calling it `missing` loses the bytes still on disk; calling it `live`
        attributes a write-ahead log to a file that does not exist.
        """
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True)
        wal_size = 927_984_128
        self._seed(data_dir / "archive.db-wal", wal_size, mtime_s=1_000_000_000)
        self._seed(data_dir / "archive.db-shm", 32_768, mtime_s=1_000_000_000)

        rows = self._run_facts(
            {
                "VODRIP_DATA_DIR": str(data_dir),
                # APPDATA and the drive fallbacks must both be neutralised: the
                # real %APPDATA%\VOD.RIP\archive.db (24 576 B) and the live
                # H:/VOD.RIP-data\archive.db exist on this box, and unpinned they
                # win the resolution order and mask the state under test.
                "APPDATA": str(tmp_path / "no-appdata"),
                "VODRIP_ARCHIVE_DRIVE_CANDIDATES": "",
                "VODRIP_ARCHIVE_DB": "",
            }
        )

        note = rows["archive.db"]["note"]
        assert "sidecar-only" in note.lower(), (
            "a candidate whose only survivors are -wal/-shm must be named "
            f"sidecar-only, not missing and not live: {note}"
        )
        assert "archive.db-wal" in note, "the exact sidecar path must be named"
        # The raw bytes still on disk must not be folded into the missing file.
        assert rows["archive.db"]["value"] == "unavailable", rows["archive.db"]

    def test_an_orphan_is_never_renamed_live(self, tmp_path: Path):
        """A path that exists is reported as it is, not promoted by mtime."""
        data_dir = tmp_path / "data"
        orphan_dir = tmp_path / "orphans"
        resolved = self._seed(data_dir / "archive.db", 4096, mtime_s=1_000_000_000)
        orphan = self._seed(
            # The APPDATA candidate is <APPDATA>/VOD.RIP/archive.db, so the orphan
            # is seeded where the probe will actually look for it.
            orphan_dir / "VOD.RIP" / "archive.db", 8192, mtime_s=2_000_000_000
        )

        rows = self._run_facts(
            {
                "VODRIP_DATA_DIR": str(data_dir),
                "APPDATA": str(orphan_dir),
                "VODRIP_ARCHIVE_DRIVE_CANDIDATES": "",
            }
        )

        note = rows["archive.db"]["note"]
        assert str(resolved) in note and str(orphan) in note, note
        # The newest-by-mtime file is an ORPHAN of the resolved data root, and the
        # row that names it must say so rather than calling it live.
        assert f"orphan:{orphan}" in note, (
            f"a resolved-order orphan must be labelled orphan, not live: {note}"
        )
        assert f"live:{resolved}" in note, (
            f"the resolved path must be the live one: {note}"
        )

    def test_no_candidate_at_all_is_still_a_fact(self, tmp_path: Path):
        empty = tmp_path / "data"
        empty.mkdir(parents=True)
        rows = self._run_facts(
            {
                "VODRIP_DATA_DIR": str(empty),
                "APPDATA": str(tmp_path / "no-appdata"),
                "VODRIP_ARCHIVE_DRIVE_CANDIDATES": "",
                "VODRIP_ARCHIVE_DB": "",
            }
        )
        assert rows["archive.db"]["value"] == "unavailable"
        assert "candidate" in rows["archive.db"]["note"].lower()


# ==========================================================================
# 2. archive-census.py — typed schema guard, sidecar refusal, honest db_bytes
# ==========================================================================
def _make_db(path: Path, tables: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(tables)
        conn.commit()
    finally:
        conn.close()
    return path


def _make_valid_db(path: Path) -> Path:
    """A scratch DB with the three tables the census queries."""
    return _make_db(
        path,
        """
        CREATE TABLE videos (platform TEXT, video_id TEXT, channel TEXT,
                             title TEXT, captions_unavailable_at TEXT,
                             transcript_kind TEXT);
        CREATE TABLE transcripts (platform TEXT, video_id TEXT, text TEXT);
        CREATE TABLE archive_jobs (id TEXT, kind TEXT, video_id TEXT,
                                   status TEXT, created_at TEXT);
        INSERT INTO videos VALUES ('twitch','v1','c1','t',NULL,NULL);
        INSERT INTO transcripts VALUES ('twitch','v1','hello');
        INSERT INTO archive_jobs VALUES ('j1','transcribe','v1','queued',
                                         '2026-01-01T00:00:00Z');
        """,
    )


def _make_sidecar_db(path: Path) -> Path:
    """The real shape of the wrong-schema DB that crashed the raw error.

    `research-index.db` holds sidecar/index tables — `chat_buckets`,
    `index_meta`, `thread_nodes`, `thread_runs` — a different architecture from
    an archive.db, and none of the three tables a census reads.
    """
    return _make_db(
        path,
        """
        CREATE TABLE chat_buckets (b INTEGER, n INTEGER);
        CREATE TABLE index_meta (k TEXT, v TEXT);
        CREATE TABLE thread_nodes (id INTEGER);
        CREATE TABLE thread_runs (id INTEGER);
        INSERT INTO chat_buckets VALUES (1, 2);
        INSERT INTO index_meta VALUES ('rows', '867');
        INSERT INTO thread_nodes VALUES (1);
        INSERT INTO thread_runs VALUES (1);
        """,
    )


def _run_census(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "scripts/archive-census.py", *args],
        cwd=REPO, capture_output=True, text=True, timeout=180,
        encoding="utf-8", errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


class TestArchiveCensusIsTypedOnAWrongSchema:
    """A wrong-schema DB is a missing measurement, never a traceback."""

    def test_a_sidecar_shaped_db_refuses_with_the_actual_table_list(self, tmp_path: Path):
        db = _make_sidecar_db(tmp_path / "research-index.db")
        proc = _run_census(["--db", str(db), "--json"])
        out = proc.stdout + proc.stderr

        assert proc.returncode == 4, (
            f"wrong schema must be a typed refusal, not rc={proc.returncode}: {out}"
        )
        assert "CANNOT-MEASURE" in out, out
        assert "no such table: videos" not in out, (
            f"the raw sqlite error leaked to the caller: {out}"
        )
        # The table list is the diagnosis; a bare "wrong schema" is a guess.
        for table in ("chat_buckets", "index_meta", "thread_nodes", "thread_runs"):
            assert table in out, f"the actual table {table} must be named: {out}"
        assert "videos" in out, f"the missing required table must be named: {out}"

    def test_a_valid_scratch_db_still_reports_a_census(self, tmp_path: Path):
        db = _make_valid_db(tmp_path / "archive.db")
        proc = _run_census(["--db", str(db), "--json"])
        assert proc.returncode == 0, proc.stdout + proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["transcripts"]["segments"] == 1
        assert payload["queue"]["transcribe_queued"] == 1
        assert payload["db_bytes"] == db.stat().st_size

    def test_a_missing_path_keeps_its_rc4_arm(self, tmp_path: Path):
        proc = _run_census(["--db", str(tmp_path / "nope.db")])
        assert proc.returncode == 4
        assert "no DB at" in (proc.stdout + proc.stderr)

    def test_a_wal_or_shm_path_is_refused_typed_not_treated_as_a_db(self, tmp_path: Path):
        db = _make_valid_db(tmp_path / "archive.db")
        wal = Path(str(db) + "-wal")
        wal.write_bytes(b"\0" * 8192)
        proc = _run_census(["--db", str(wal), "--json"])
        out = proc.stdout + proc.stderr
        assert proc.returncode == 4, (
            f"a -wal path must be refused typed, not opened: rc={proc.returncode} {out}"
        )
        assert "CANNOT-MEASURE" in out, out
        assert str(db) in out, "the main file it belongs to must be named: " + out
        assert "-wal" in out, "the sidecar itself must be named: " + out

    def test_the_sidecar_refusal_reports_that_a_main_file_is_gone(
        self, tmp_path: Path
    ):
        """The sidecar-only state: main file absent, sidecar bytes remaining."""
        wal = tmp_path / "sub" / "archive.db-wal"
        wal.parent.mkdir(parents=True)
        wal.write_bytes(b"\0" * 8192)
        proc = _run_census(["--db", str(wal), "--json"])
        out = proc.stdout + proc.stderr
        assert proc.returncode == 4, out
        assert "CANNOT-MEASURE" in out, out
        assert "does not exist" in out, (
            "a sidecar whose main file is gone must say so, with the byte count: "
            + out
        )

    def test_db_bytes_comes_from_the_requested_db_not_the_module_default(
        self, tmp_path: Path
    ):
        """The old line read the module-level DB, so --db got someone else's size."""
        big = _make_valid_db(tmp_path / "a" / "archive.db")
        small = _make_valid_db(tmp_path / "b" / "archive.db")
        # Grow one DB past a page boundary so the two files cannot be the same
        # size. SQLite reserves whole pages, so the row counts alone can leave both
        # at one page — which made this arm RED 16384 == 16384 on the first run.
        conn = sqlite3.connect(big)
        try:
            conn.executemany(
                "INSERT INTO transcripts (platform, video_id, text) VALUES (?,?,?)",
                [("twitch", f"v{i}", "x" * 512) for i in range(200)],
            )
            conn.commit()
        finally:
            conn.close()
        p1 = json.loads(_run_census(["--db", str(big), "--json"]).stdout)
        p2 = json.loads(_run_census(["--db", str(small), "--json"]).stdout)
        assert p1["db_bytes"] == big.stat().st_size
        assert p2["db_bytes"] == small.stat().st_size
        assert p1["db_bytes"] != p2["db_bytes"], (
            "two different DBs must give two numbers, not the same module-default "
            f"bytes: {p1['db_bytes']} vs {p2['db_bytes']}"
        )


# ==========================================================================
# 3. the guards are not vacuous
# ==========================================================================
def test_the_sidecar_classifier_is_not_vacuous(tmp_path: Path):
    """Negative control: the sidecar-only classification must actually fire."""
    sys.path.insert(0, str(REPO / "scripts"))
    from archive_schema_guard import sidecar_bytes

    assert sidecar_bytes(tmp_path / "archive.db") is None, (
        "a path with no sidecars must answer None (no sidecar), never 0"
    )
    (tmp_path / "archive.db-wal").write_bytes(b"\0" * 8192)
    (tmp_path / "archive.db-shm").write_bytes(b"\0" * 4096)
    assert sidecar_bytes(tmp_path / "archive.db") == 8192 + 4096, (
        "the sidecar sum must be the real byte total on disk"
    )
    # A sidecar PATH asked for its own sidecars answers None: there is no
    # archive.db-wal-wal. That is the honest answer, never a sibling's bytes.
    for suffix in ("-wal", "-shm"):
        assert sidecar_bytes(Path(str(tmp_path / "archive.db") + suffix)) is None, (
            f"asking {suffix} for ITS sidecars must be None, not a sibling's bytes"
        )


def test_the_census_guard_is_not_vacuous():
    """The required-table predicate must fire on the sidecar shape itself."""
    sys.path.insert(0, str(REPO / "scripts"))
    from archive_schema_guard import missing_required_tables, tables_present

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(
            "CREATE TABLE chat_buckets (b INTEGER); CREATE TABLE index_meta (k TEXT);"
        )
        got = missing_required_tables(conn, REQUIRED_TABLES)
        assert got == ("videos", "transcripts", "archive_jobs"), got
        assert tables_present(conn) == ["chat_buckets", "index_meta"], tables_present(conn)
        conn.executescript("CREATE TABLE videos (a); CREATE TABLE transcripts (b); "
                           "CREATE TABLE archive_jobs (c);")
        assert missing_required_tables(conn, REQUIRED_TABLES) == (), (
            "an archive-shaped DB has no missing tables: () is the green"
        )
    finally:
        conn.close()