"""The archive_db DB-backed self-check is OPT-IN, and this is its one owner.

`backend/conftest.py` used to set VODRIP_ARCHIVE_SELFCHECK=1 for the whole
suite, so every pytest process paid the check at first import. The suite now
defaults it to 0; the invariants stay exercised HERE, with the var set to 1
and a scratch DB, and they are asserted on their OUTPUT (the self-check's own
marker writes), not merely on "the function ran".
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import archive_db  # noqa: E402
from services.hidden_spawn import no_window_kwargs  # noqa: E402

MARKER = "__archive_selfcheck__"

# Set BEFORE archive_db is imported in the child: the module gate is at import.
CHILD = r'''
import sys
seen = []
def tracer(frame, event, arg):
    if event == "call" and frame.f_code.co_name == "_run_module_selfcheck":
        seen.append(frame.f_code.co_filename)
    return tracer
sys.path.insert(0, {backend!r})
sys.settrace(tracer)
import services.archive_db as db
sys.settrace(None)
print("SELFCHECK_CALLS=%d" % len(seen))
'''.format(backend=str(BACKEND))


def _rebind(monkeypatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    monkeypatch.setenv("VODRIP_ARCHIVE_SELFCHECK", "1")
    archive_db._conn = None
    archive_db._schema_ready = False


def _restore_conn() -> None:
    archive_db._conn = None
    archive_db._schema_ready = False


def test_unset_var_does_not_run_the_selfcheck(tmp_path) -> None:
    env = dict(os.environ)
    env.pop("VODRIP_ARCHIVE_SELFCHECK", None)  # the module default is under test
    env["VODRIP_ARCHIVE_DB"] = str(tmp_path / "archive.db")
    proc = subprocess.run(
        [sys.executable, "-c", CHILD], cwd=str(BACKEND), env=env,
        capture_output=True, text=True, timeout=120, **no_window_kwargs(),
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "SELFCHECK_CALLS=0" in proc.stdout, proc.stdout[-2000:]


def test_opted_in_selfcheck_writes_its_marker_then_cleans_it(tmp_path, monkeypatch) -> None:
    _rebind(monkeypatch, tmp_path)
    writes: list[tuple[str, str]] = []
    real_insert = archive_db.insert_transcript

    def spy(platform, video_id, segments, **kw):
        writes.append((platform, video_id))
        return real_insert(platform, video_id, segments, **kw)

    monkeypatch.setattr(archive_db, "insert_transcript", spy)
    try:
        archive_db._run_module_selfcheck()
        assert any(v == MARKER for _, v in writes), (
            f"self-check produced no transcript rows for its marker: {writes}"
        )
        rows = archive_db.query(
            "SELECT COUNT(*) AS n FROM videos WHERE video_id=?", (MARKER,)
        )[0]["n"]
        assert rows == 0, "the self-check left its own marker video behind"
    finally:
        _restore_conn()


def test_the_selfcheck_can_fail_on_a_broken_invariant(tmp_path, monkeypatch) -> None:
    """A gate that cannot fail is not a gate: break one invariant and prove it."""
    _rebind(monkeypatch, tmp_path)
    monkeypatch.setattr(archive_db, "_HITS_PER_VIDEO_CAP", 0)
    try:
        with pytest.raises(AssertionError, match="small limits"):
            archive_db._run_module_selfcheck()
    finally:
        _restore_conn()
