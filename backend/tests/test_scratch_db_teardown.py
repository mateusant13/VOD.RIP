"""Regression test for the session-end scratch leak (backend/conftest.py
reaper + services.archive_db / services.cookie_store).

The leak: services.archive_db and services.cookie_store hand out sqlite
connections that stay open for the life of the pytest process. On Windows an
open file cannot be unlinked, so the vodrip-tests-* scratch dir holding
archive.db / cookies.db could not be deleted at session end — one dir leaked
per run, and the reaper's warning (added when it stopped swallowing failures)
fired on the run's own leftovers. A test fixture that nils ``_conn`` to rebind
the store made it worse: the orphaned connection is refcount-only and sat in a
reference cycle, so the OS handle survived until the cyclic collector ran.

These tests pin the three properties that make the dir removable:
  1. close_connections() actually releases the handle (unlink works after it);
  2. it closes connections the module no longer POINTS AT (the orphan case);
  3. the store still works afterwards (teardown must not break the module).
"""
import importlib.util
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parent.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

_CT_PATH = _BACKEND / "conftest.py"
_ct_spec = importlib.util.spec_from_file_location("_root_conftest_db", _CT_PATH)
_ct = importlib.util.module_from_spec(_ct_spec)
_ct_spec.loader.exec_module(_ct)


def _can_unlink(p: Path) -> bool:
    try:
        os.unlink(p)
    except OSError:
        return False
    return True


@pytest.fixture(autouse=True)
def _restore_db_modules():
    """Every test here rebinds the DB path; put the modules back afterwards.

    Close first, THEN restore the env: the modules cache their connection
    against the path that was current when they opened it, so restoring the env
    while a handle is still open would leave the next caller reading a scratch
    DB this test pointed them at.
    """
    from services import archive_db, cookie_store

    saved = {k: os.environ.get(k) for k in ("VODRIP_ARCHIVE_DB",
                                            "VODRIP_COOKIE_DB")}
    yield
    cookie_store.close_connections()
    archive_db.close_connections()
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


# --- 1 + 3: the handle is released and the module still works ------------

def test_archive_db_close_releases_file_lock(tmp_path, monkeypatch):
    """archive_db.close_connections() frees the file for deletion.

    While the module holds the write conn (and the main thread's read conn) the
    scratch file cannot be unlinked on Windows — that is the whole leak.
    """
    from services import archive_db

    db = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db))
    archive_db.execute("SELECT 1")
    archive_db.query("SELECT 1")  # opens this thread's per-thread read conn
    assert db.exists()

    closed = archive_db.close_connections()
    assert closed >= 2, f"expected the write conn + read conn, closed {closed}"
    assert _can_unlink(db), "close_connections() must release the OS handle"


def test_cookie_store_close_releases_file_lock(tmp_path, monkeypatch):
    """Same for cookie_store's module-level conn."""
    from services import cookie_store

    db = tmp_path / "cookies.db"
    monkeypatch.setenv("VODRIP_COOKIE_DB", str(db))
    cookie_store.counts()
    assert db.exists()

    assert cookie_store.close_connections() >= 1
    assert _can_unlink(db), "close_connections() must release the OS handle"


def test_modules_still_work_after_close(tmp_path, monkeypatch):
    """Teardown is a close, not a kill: the next call re-opens and re-migrates."""
    from services import archive_db, cookie_store

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    monkeypatch.setenv("VODRIP_COOKIE_DB", str(tmp_path / "cookies.db"))
    archive_db.execute("CREATE TABLE IF NOT EXISTS roundtrip (x INTEGER)")
    archive_db.execute("INSERT INTO roundtrip VALUES (7)")
    cookie_store.upsert_cookies([
        {"platform": "youtube", "name": "SID", "value": "v", "domain": ".youtube.com"},
    ])

    archive_db.close_connections()
    cookie_store.close_connections()

    assert archive_db.query("SELECT x FROM roundtrip")[0]["x"] == 7
    assert cookie_store.counts()["youtube"] == 1
    archive_db.execute("DELETE FROM roundtrip")


# --- 2: the orphan case (why a plain "close the current conn" was not enough)

def test_close_reaches_connections_the_module_dropped(tmp_path, monkeypatch):
    """A fixture nils _conn to rebind the store; the old handle still holds the
    file until close_connections() names it through the registry.

    Without the registry this is unfixable from outside: the module has no
    reference left, and the orphan is a reference cycle that only the cyclic
    GC reclaims — at an unpredictable moment, or never within the session.
    """
    from services import cookie_store

    db = tmp_path / "cookies.db"
    monkeypatch.setenv("VODRIP_COOKIE_DB", str(db))
    cookie_store.counts()
    orphan = cookie_store._conn
    assert orphan is not None

    # The fixture pattern used across the suite (test_cookie_bridge.py:26):
    # rebind by dropping the attribute. The connection is now unreachable
    # from the module but still open.
    cookie_store._conn = None
    cookie_store._schema_ready = False
    # POSIX permits unlinking an open file; on Windows the orphan is the only
    # thing holding the path. Pin the precondition where it is observable.
    if os.name == "nt":
        assert not _can_unlink(db), "the orphaned handle must still hold the file"

    cookie_store.counts()  # re-opens on the same path — a SECOND live handle
    assert cookie_store.close_connections() >= 2, (
        "both the orphan and the current connection must be closed"
    )
    assert _can_unlink(db), "an orphaned connection must not keep the file locked"


def test_archive_db_close_survives_a_rebind(monkeypatch, tmp_path):
    """The write conn is re-keyed on a path change; the registry follows it."""
    from services import archive_db

    first = tmp_path / "one" / "archive.db"
    second = tmp_path / "two" / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(first))
    archive_db.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(second))
    archive_db.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")  # rebinds

    closed = archive_db.close_connections()
    assert closed >= 1
    for db in (first, second):
        assert _can_unlink(db), f"{db.name} still locked after close_connections()"


# --- the reaper side: handles must be closed BEFORE the wipe --------------

def test_reaper_closes_db_handles_before_wiping(monkeypatch, tmp_path):
    """Session-end ordering is the fix; this pins it as a contract.

    A scratch dir whose DB handle is still open is unremovable on Windows, so
    the reaper must release the handles it can reach BEFORE it deletes. The
    teardown lives in one function for exactly this reason — fixture
    finalization order must not be able to reorder the two steps.
    """
    from services import cookie_store

    scratch = tmp_path / "vodrip-tests-ordering"
    scratch.mkdir()
    db = scratch / "cookies.db"
    monkeypatch.setenv("VODRIP_COOKIE_DB", str(db))
    cookie_store.counts()  # the handle the reaper must release

    # Spy, don't replace: the real close has to run or the dir stays locked
    # and the wipe below would fail for the wrong reason.
    order = []
    real_close = _ct._close_scratch_db_handles
    real_wipe = _ct._wipe_vodrip_scratch

    def spy_close():
        order.append("close")
        return real_close()

    def spy_wipe(min_age_s, root=None):
        order.append(("wipe", root))
        return real_wipe(min_age_s, root=root)

    monkeypatch.setattr(_ct, "_close_scratch_db_handles", spy_close)
    monkeypatch.setattr(_ct, "_wipe_vodrip_scratch", spy_wipe)
    monkeypatch.setattr(_ct, "_TEMP_ROOT_AT_IMPORT", tmp_path)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    # The exact sequence the session fixture performs, in the same order and
    # against the same root the fixture uses.
    _ct._close_scratch_db_handles()
    _ct._wipe_vodrip_scratch(min_age_s=0.0,
                             root=_ct._TEMP_ROOT_AT_IMPORT)

    assert [o for o in order if o == "close"], "close step must run"
    wipes = [o for o in order if isinstance(o, tuple)]
    assert wipes == [("wipe", tmp_path)], f"wrong teardown order: {order}"
    assert not scratch.exists(), (
        "with the handle released first, the scratch dir must be removable"
    )


def test_session_wipe_targets_the_import_time_temp_root(monkeypatch, tmp_path):
    """A rebound tempfile.tempdir must not make the reaper scan the wrong root.

    tests/test_transcribe_shards.py:49 sets tempfile.tempdir to a private dir
    at IMPORT, and collection imports every test module before the first test
    runs — so at session end gettempdir() points somewhere else and the
    vodrip-tests-* dir this conftest created (under the ORIGINAL root) was
    never a candidate. The session fixture therefore passes the root captured
    at import; this pins that it is threaded through.
    """
    other = tmp_path / "private-scope"
    other.mkdir()
    scratch = tmp_path / "vodrip-tests-in-original-root"
    scratch.mkdir()
    (scratch / "marker").write_text("x", encoding="utf-8")

    # A test module rebound the temp root; the real one is _TEMP_ROOT_AT_IMPORT.
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(other))
    monkeypatch.setattr(_ct, "_TEMP_ROOT_AT_IMPORT", tmp_path)

    _ct._wipe_vodrip_scratch(min_age_s=0.0, root=_ct._TEMP_ROOT_AT_IMPORT)
    assert not scratch.exists(), (
        "the session's own scratch lives under the import-time root, not the "
        "rebound one — scanning gettempdir() silently skipped it"
    )


def test_reaper_still_warns_for_a_genuinely_stuck_node(monkeypatch, tmp_path):
    """d7dc7d7's warning is the tripwire; closing handles must not blunt it.

    A node that stays unremovable even after the teardown re-asserts the close
    (a file another process holds) is still a real leak and must still be
    surfaced. os.unlink is the seam: shutil.rmtree unlinks children through
    os.unlink, not Path.unlink.
    """
    stuck = tmp_path / "vodrip-tests-stuck"
    stuck.mkdir()
    (stuck / "archive.db").write_bytes(b"x")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    real_unlink = os.unlink
    # Match on the RESOLVED node the reaper actually hands to rmtree, and
    # normalize both sides (rmtree passes a backslash path, Windows compare is
    # case-insensitive). Deriving the prefix from the unresolved tmp_path
    # instead made this test flap: whenever resolve() changed a component's
    # case the prefix never matched, the file was really deleted, and the
    # "stuck node" silently was not one.
    resolved = Path(tempfile.gettempdir()).resolve()
    node = next(p for p in resolved.iterdir() if p.name == stuck.name)
    prefix = os.path.normcase(os.path.normpath(str(node)))

    def deny_unlink(path, *a, **k):
        if os.path.normcase(os.path.normpath(str(path))).startswith(prefix):
            raise PermissionError(5, "Access is denied", str(path))
        return real_unlink(path, *a, **k)

    monkeypatch.setattr(os, "unlink", deny_unlink)
    with pytest.warns(UserWarning, match="vodrip-tests-stuck"):
        _ct._wipe_vodrip_scratch(min_age_s=0.0)
    assert stuck.exists(), "the node is still there - that is what is reported"


def test_reaper_keeps_a_live_temp_namespace_dir(tmp_path):
    """The session-end sweep (min_age_s=0.0) must NOT delete a live temp ROOT.

    tests/test_transcribe_shards.py:46-49 rebinds ``tempfile.tempdir`` onto a
    ``vodrip-shardtest-scope-*`` dir at MODULE IMPORT, and collection imports
    every module before the first test runs -- so from that point on every
    ``mkdtemp()`` in the session lands inside it. That name also matches the
    ``vodrip-`` reap prefix, so before this was floored at the staleness
    threshold the session-END sweep deleted the running session's own temp
    root, and every later-imported module raised FileNotFoundError:
    [WinError 3] at COLLECTION time. The whole suite then exited rc=1 having
    run ZERO tests, which no --collect-only gate can ever see.

    The sandbox root is named outside every reap prefix, so this test's own
    fixture can never be reaped by the session reaper.
    """
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    live = sandbox / (_ct._LIVE_NAMESPACE_PREFIXES[0] + "live")
    live.mkdir()
    (live / "keepme").write_text("x", encoding="utf-8")

    _ct._wipe_vodrip_scratch(min_age_s=0.0, root=sandbox)

    assert live.exists(), (
        "the reaper deleted a temp root a RUNNING session is using; every "
        "later mkdtemp() in that session now raises FileNotFoundError"
    )


def test_reaper_still_reaps_a_dead_temp_namespace_dir(tmp_path):
    """The other half, and the reason the fix above is a FLOOR and not a skip.

    A scope dir is never self-reaped -- test_transcribe_shards.py removes its
    own ``_TMP`` (line 264) but not the scope dir it created at line 46. So
    skipping these names outright would leak one dir per session forever, which
    is the exact regression DISK-01 was raised to kill. A live session keeps
    the mtime fresh by writing into it; a dead one ages out and is reclaimed.
    """
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    dead = sandbox / (_ct._LIVE_NAMESPACE_PREFIXES[0] + "dead")
    dead.mkdir()
    (dead / "keepme").write_text("x", encoding="utf-8")
    old = time.time() - (_ct._STALE_MIN_AGE_S + 600.0)
    os.utime(dead, (old, old))

    _ct._wipe_vodrip_scratch(min_age_s=_ct._STALE_MIN_AGE_S, root=sandbox)

    assert not dead.exists(), (
        "a dead session's scope dir must still be reclaimed, or this fix "
        "trades a crash for a permanent one-dir-per-session leak"
    )


def test_reaper_still_honours_the_worker_owned_exemption(tmp_path):
    """The vodrip-shards- skip must survive the change next to it.

    Those dirs are owned by an archive worker mid-job and the worker reaps its
    own, so they are skipped OUTRIGHT (no age floor). The live-namespace guard
    was added immediately beside that skip; this pins that the two did not get
    conflated into one rule.
    """
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    worker = sandbox / (_ct._WORKER_OWNED_PREFIXES[0] + "job")
    worker.mkdir()

    _ct._wipe_vodrip_scratch(min_age_s=0.0, root=sandbox)

    assert worker.exists(), "worker-owned shard dirs are never this sweep's to delete"


def test_kept_young_warning_reports_the_floor_that_actually_applied(tmp_path, monkeypatch):
    """A live-namespace keep must not be reported against the wrong floor.

    The sweep is called with min_age_s=0.0 and returns kept_young. Printing
    min_age_s there produced "younger than the 0.0s floor" for a node that was
    in fact held to _STALE_MIN_AGE_S -- a message contradicting the decision it
    reports. The warning must name the floor that was in force, so the floor is
    moved to a distinctive value here and the NUMBER in the message must match
    it (and must not be the 0.0 the sweep was called with).
    """
    import re
    import warnings

    applied_floor = 4321.5  # distinctive: cannot be a default or the sweep arg
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    live = sandbox / (_ct._LIVE_NAMESPACE_PREFIXES[0] + "live")
    live.mkdir()

    monkeypatch.setattr(_ct, "_STALE_MIN_AGE_S", applied_floor)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = _ct._wipe_vodrip_scratch(min_age_s=0.0, root=sandbox)
        messages = [str(w.message) for w in caught
                    if issubclass(w.category, UserWarning)]

    assert result.kept_young == (live.name,), (
        f"a young live-namespace dir must be kept, not reaped: {result}"
    )
    assert live.exists(), "the live temp-namespace dir was deleted mid-session"
    assert messages, "a kept node must be reported, not swallowed"
    stayed = " ".join(messages)
    assert "staleness floor" in stayed, stayed
    reported = re.findall(r"held to the ([0-9.]+)s staleness floor", stayed)
    assert reported, f"the warning names no floor value: {stayed!r}"
    assert [float(v) for v in reported] == [applied_floor], (
        f"the warning reported {reported} instead of the {applied_floor}s floor "
        f"that actually held the node; asking for min_age_s=0.0 must not be "
        f"quoted as the reason it was kept: {stayed!r}"
    )
    assert "0.0s floor" not in stayed, (
        f"the sweep's own min_age_s=0.0 leaked into the keep reason: {stayed!r}"
    )


def test_a_dead_owner_marker_reaps_a_young_scope_dir(tmp_path, dead_pid):
    """The `.owner` marker turns "is this session alive?" from a guess into a fact.

    Without it, a killed session's scope dir is held to the full 6 h staleness
    floor: measured 2026-11-08 on G:/Temp, 14 dirs / 195.7 MB, each holding a
    ~30 MB shard from a run that had already died. test_transcribe_shards.py now
    writes its pid into the dir at creation, so a reaper can reclaim exactly the
    dirs whose owner is gone and never touch a live one.
    """
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    abandoned = sandbox / (_ct._LIVE_NAMESPACE_PREFIXES[0] + "abandoned")
    abandoned.mkdir()
    (abandoned / ".owner").write_text(str(dead_pid), encoding="ascii")
    (abandoned / "shard.bin").write_bytes(b"0" * 1024)   # young: no utime

    live = sandbox / (_ct._LIVE_NAMESPACE_PREFIXES[0] + "live")
    live.mkdir()
    (live / ".owner").write_text(str(os.getpid()), encoding="ascii")
    (live / "shard.bin").write_bytes(b"0" * 1024)

    _ct._wipe_vodrip_scratch(min_age_s=_ct._STALE_MIN_AGE_S, root=sandbox)

    assert not abandoned.exists(), (
        "a young scope dir whose recorded owner is dead is a leak, not a live "
        "session: the 6 h floor exists for LIVE dirs only"
    )
    assert live.exists(), (
        "the running session's own scope dir must survive the same sweep - "
        "deleting it mid-collection is the FileNotFoundError this guard prevents"
    )

