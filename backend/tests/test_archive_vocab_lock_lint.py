"""The search-path vocab lock never wraps a corpus-growth probe.

Measured 2026-11-09 on the live archive (H:\\VOD.RIP-data\\archive.db):
`_table_row_count('messages')` — a `SELECT COUNT(*)` over 25 548 583 rows —
took 2 180 ms (`transcripts`: 151 ms over 5 829 596 rows). `_load_vocab` and
`_load_bigrams` ran those probes with `_vocab_lock` HELD on every search whose
60 s row-count TTL had lapsed. `_vocab_lock` is the module-level lock every
concurrent search must take, so one full-table COUNT serialised the entire
search path behind it.

The probe itself is now the O(1) rowid watermark (`_table_watermark`,
`SELECT COALESCE(MAX(id),0)`; measured 3 595 ms -> 0.0 ms on messages), and
the lock discipline is the property this gate protects — a future probe that
takes _vocab_lock would re-serialise the search path no matter how cheap it
is.

Three arms:

  A  production `archive_db.py`, linted with
     `--name-lock _vocab_lock --sink _table_watermark` -> 0 hard.
  B  the same file with the probe nested back inside the lock -> exit 1
     naming `N2 ... _table_watermark`, so the gate can actually fail.
  C  runtime: a spy on `_table_watermark` probes `_vocab_lock` with a
     non-blocking acquire at CALL time. The warm vocab path and the warm
     bigram drift path must never find it held — this is the behavioural
     twin of A/B, and it does not depend on the lint's parse.

Arm B mutates a COPY in a temp directory; the production file is only read.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
LINT = BACKEND / "scripts" / "lock_lint.py"
TARGET = BACKEND / "services" / "archive_db.py"

LOCK = "_vocab_lock"
SINK = "_table_watermark"

# The fixed shape: the probe sits AFTER the lock block in _load_vocab.
FIXED_PROBE = (
    "    if stale is not None:\n"
    "        if _table_watermark(table) - cached_rows < _VOCAB_REBUILD_MIN_GROWTH:\n"
    "            return stale\n"
)
MUTANT_PROBE = (
    "    with _vocab_lock:\n"
    "        if stale is not None:\n"
    "            if _table_watermark(table) - cached_rows < _VOCAB_REBUILD_MIN_GROWTH:\n"
    "                return stale\n"
)


def _lint(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(LINT), str(path), "--name-lock", LOCK, "--sink", SINK],
        capture_output=True, text=True, cwd=str(BACKEND), timeout=120,
    )


def test_vocab_lock_never_holds_a_row_count():
    assert LINT.is_file() and TARGET.is_file()
    r = _lint(TARGET)
    assert r.returncode == 0, (
        "archive_db.py runs %s while holding %s (a full-table COUNT under the "
        "global search lock):\n%s\n%s" % (SINK, LOCK, r.stdout, r.stderr)
    )
    assert "hard violations (N1+N2+N4): 0" in r.stdout, r.stdout


def test_lint_goes_red_when_the_count_is_nested_again():
    src = TARGET.read_text(encoding="utf-8")
    assert src.count(FIXED_PROBE) == 1, (
        "the _load_vocab warm-path probe changed shape: expected exactly one "
        "occurrence of the unlocked probe, found %d. Re-read _load_vocab "
        "before trusting this gate." % src.count(FIXED_PROBE)
    )

    tmp = Path(tempfile.mkdtemp(prefix="vocab-lock-lint-mutant-"))
    mutant = tmp / "archive_db_mutant.py"
    mutant.write_text(
        src.replace(FIXED_PROBE, MUTANT_PROBE, 1), encoding="utf-8", newline="\n"
    )

    r = _lint(mutant)
    assert r.returncode == 1, (
        "the lint accepted the pre-fix nesting, so it cannot catch the "
        "regression it exists for:\n%s\n%s" % (r.stdout, r.stderr)
    )
    assert "N2 lock-taking call in holder: %s" % SINK in r.stdout, r.stdout


def test_row_count_probe_runs_outside_the_vocab_lock(monkeypatch):
    from services import archive_db

    tables = ["videos", "messages", "transcripts"]
    dbp = str(archive_db._db_path())
    now = time.monotonic()
    # Production warm-path shapes: a loaded vocab snapshot and a cached bigram
    # entry whose row counts no longer match (the drift probe).
    monkeypatch.setattr(archive_db, "_kick_vocab_rebuild", lambda *a, **k: None)
    monkeypatch.setattr(archive_db, "_rebuild_bigrams", lambda *a, **k: None)
    monkeypatch.setitem(archive_db._vocab_cache, "transcripts", (dbp, now, {}, 0))
    monkeypatch.setitem(
        archive_db._bigram_cache, dbp + "|" + "|".join(tables), (now, None, [1, 1, 1])
    )

    real = archive_db._table_watermark
    calls: list[str] = []
    held: list[str] = []

    def spy(table: str) -> int:
        calls.append(table)
        if not archive_db._vocab_lock.acquire(blocking=False):
            held.append(table)
        else:
            archive_db._vocab_lock.release()
        return real(table)

    monkeypatch.setattr(archive_db, "_table_watermark", spy)
    with archive_db._rowcount_lock:
        archive_db._watermark_cache.clear()

    archive_db._load_vocab("transcripts")
    archive_db._load_bigrams(tables)

    assert calls, "the warm paths did not probe the row count — test is vacuous"
    assert held == [], (
        "%s ran while %s was held for: %r" % (SINK, LOCK, held)
    )
