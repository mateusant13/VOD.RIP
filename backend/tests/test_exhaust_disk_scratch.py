#!/usr/bin/env python3
"""DISK-01/DISK-04 + transcribe-selfcheck-gate exhaust fixes.

Mock-only tests:
  - conftest._wipe_vodrip_scratch now covers the non-vodrip leak families
    (ai-ask-tests-*, archive-chat-group-*, kd_test/, vodrip-search-lab/…)
    while still protecting fresh dirs and worker-owned vodrip-shards-*.
  - disk hygiene sweeps the worker's vodrip-transcribe-<platform>-<vid>-
    audio dirs (DISK-04 pairing: worker names + hygiene glob agree).
  - archive_transcribe's import-time selfcheck (nvidia-smi probe) is gated
    behind VODRIP_TRANSCRIBE_SELFCHECK=1.
"""
import os
import subprocess
from services.hidden_spawn import no_window_kwargs
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import importlib.util

import pytest

os.environ.setdefault("VODRIP_NO_DAEMONS", "1")

# Load the ROOT conftest (backend/conftest.py) by file path: pytest imports
# backend/tests/conftest.py into sys.modules as plain 'conftest', so a bare
# `import conftest` would bind the wrong module.
_CT_PATH = os.path.join(os.path.dirname(__file__), "..", "conftest.py")
_ct_spec = importlib.util.spec_from_file_location("_root_conftest", _CT_PATH)
_ct = importlib.util.module_from_spec(_ct_spec)
_ct_spec.loader.exec_module(_ct)

from services.disk_hygiene import sweep_orphaned_temps  # noqa: E402


# --- DISK-01: wipe coverage ---------------------------------------------

def _make_dirs(root, names, age_sec):
    for name in names:
        p = root / name
        p.mkdir(parents=True, exist_ok=True)
        (p / "x.bin").write_bytes(b"x" * 16)
        old = time.time() - age_sec
        os.utime(p, (old, old))
    return root


def test_wipe_covers_non_vodrip_leak_families(monkeypatch, tmp_path):
    """Stale ai-ask/archive/kd_test/vodrip-search-lab scratch must be wiped."""
    _make_dirs(tmp_path, [
        "ai-ask-tests-abc", "archive-chat-group-xyz",
        "archive-enrich-v2-q", "archive-transcribe-download-z",
        "kd_test", "vodrip-search-lab", "vodrip-tests-scope-1",
        "yt-transcribe-abc", "twitch-transcribe-abc",
    ], age_sec=2 * 3600)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    _ct._wipe_vodrip_scratch(min_age_s=0.0)
    left = sorted(p.name for p in tmp_path.iterdir())
    # tmp_path/VOD.RIP is the tests/conftest autouse app-data fixture.
    assert left == ["VOD.RIP"], f"all stale scratch must be wiped, left: {left}"


def test_wipe_keeps_fresh_dirs(monkeypatch, tmp_path):
    _make_dirs(tmp_path, ["ai-ask-tests-fresh", "vodrip-tests-fresh"], age_sec=0)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    with pytest.warns(UserWarning, match="younger than"):
        report = _ct._wipe_vodrip_scratch(min_age_s=3600.0)
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == ["VOD.RIP", "ai-ask-tests-fresh", "vodrip-tests-fresh"]
    # kept ON PURPOSE, and the report says which nodes and why
    assert report.kept_young == ("ai-ask-tests-fresh", "vodrip-tests-fresh"), report
    assert report.removed == (), report


def test_wipe_never_touches_worker_shards(monkeypatch, tmp_path):
    """vodrip-shards-* is worker-owned transient data — never wiped here."""
    _make_dirs(tmp_path, ["vodrip-shards-abc", "vodrip-tests-stale"], age_sec=2 * 3600)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    _ct._wipe_vodrip_scratch(min_age_s=0.0)
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == ["VOD.RIP", "vodrip-shards-abc"]


def test_wipe_ignores_unrelated_dirs(monkeypatch, tmp_path):
    _make_dirs(tmp_path, ["python", "node_modules", "my-app-data"], age_sec=2 * 3600)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    _ct._wipe_vodrip_scratch(min_age_s=0.0)
    left = sorted(p.name for p in tmp_path.iterdir())
    # tmp_path/VOD.RIP is the tests/conftest autouse app-data fixture — the
    # wipe must leave it AND the unrelated dirs alone.
    assert left == ["VOD.RIP", "my-app-data", "node_modules", "python"]


# --- DISK-01b: file-shaped scratch (yt_anon_*) ---------------------------
# services/youtube_session.py:98 mkstemp(prefix="yt_anon_", suffix=".txt")
# puts a regular FILE in the system temp dir. rmtree is dir-only, so with
# ignore_errors=True the NotADirectoryError was swallowed and the cookie jar
# leaked forever — invisible, and it broke test_wipe_covers_* in a full run.

def test_wipe_removes_file_shaped_scratch(monkeypatch, tmp_path):
    """yt_anon_*.txt is a FILE: known prefix + a generic node deleter."""
    jar = tmp_path / "yt_anon_r1t0zag9.txt"
    jar.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    keep = tmp_path / "user-notes.txt"
    keep.write_text("mine", encoding="utf-8")
    old = time.time() - 2 * 3600
    os.utime(jar, (old, old))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    _ct._wipe_vodrip_scratch(min_age_s=0.0)
    left = sorted(p.name for p in tmp_path.iterdir())
    assert not jar.exists(), f"file-shaped scratch must be wiped, left: {left}"
    assert keep.exists(), "an unrelated file is never scratch"


def test_wipe_keeps_fresh_files(monkeypatch, tmp_path):
    """min_age_s still gates file-shaped scratch — a live jar survives."""
    jar = tmp_path / "yt_anon_fresh.txt"
    jar.write_text("x", encoding="utf-8")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    with pytest.warns(UserWarning, match="younger than"):
        report = _ct._wipe_vodrip_scratch(min_age_s=3600.0)
    assert jar.exists()
    assert report.kept_young == ("yt_anon_fresh.txt",), report


def test_wipe_surfaces_unremovable_scratch(monkeypatch, tmp_path):
    """A node that cannot be removed is retried, then SURFACED.

    The old `shutil.rmtree(..., ignore_errors=True)` swallowed every
    failure, so an unremovable leak was indistinguishable from a clean wipe.
    """
    jar = tmp_path / "yt_anon_locked.txt"
    jar.write_text("x", encoding="utf-8")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    real_unlink = Path.unlink
    attempts = []

    def flaky_unlink(self, *a, **k):
        attempts.append(self.name)
        raise PermissionError(5, "Access is denied", str(self))

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    with pytest.warns(UserWarning, match="yt_anon_locked.txt"):
        _ct._wipe_vodrip_scratch(min_age_s=0.0)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    # retried, not given up on after one shot...
    assert len(attempts) >= 2, f"expected a retry, got {len(attempts)} attempt(s)"
    # ...and still present, because nothing could remove it.
    assert jar.exists()


def test_wipe_never_follows_a_link_out_of_temp(monkeypatch, tmp_path):
    """The real data root (%APPDATA%/VOD.RIP) is not under temp, and a
    LINK inside temp must never be recursed into — the wipe unlinks the
    link, leaving its target untouched."""
    outside = tmp_path / "outside" / "VOD.RIP"
    outside.mkdir(parents=True)
    keep = outside / "archive.db"
    keep.write_bytes(b"real user data")
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    link = temp_root / "vodrip-tests-link"
    os.symlink(outside, link, target_is_directory=True)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(temp_root))
    _ct._wipe_vodrip_scratch(min_age_s=0.0)
    assert keep.exists(), "a symlinked scratch entry must not delete its target"
    assert keep.read_bytes() == b"real user data"


def test_wipe_leaves_bare_vodrip_dir_alone(monkeypatch, tmp_path):
    """Bare `VOD.RIP` in the system temp dir is APP scratch, not test scratch.

    routers/disk.py:79, services/updater.py:169 and routers/live.py:1049 all
    create gettempdir()/"VOD.RIP"* for the RUNNING app (bgutil-pot, GPU-ASR
    stamp, live clips). Adding it to the wipe lists would delete live app
    data; in a test's own tmp_path it is the autouse _isolated_download_appdata
    dir every other assertion here requires to survive.
    """
    appdir = tmp_path / "VOD.RIP"
    # exist_ok: the autouse _isolated_download_appdata fixture (tests/conftest.py:99)
    # has ALREADY created this exact dir — the same one every other assertion
    # in this module requires to survive.
    appdir.mkdir(exist_ok=True)
    (appdir / "archive.db").write_bytes(b"real user data")
    old = time.time() - 48 * 3600
    os.utime(appdir, (old, old))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    _ct._wipe_vodrip_scratch(min_age_s=0.0)
    assert (appdir / "archive.db").exists()


# --- DISK-04: hygiene pairs with worker prefix --------------------------

def test_hygiene_sweeps_worker_audio_dirs(tmp_path):
    """The worker's vodrip-transcribe-<platform>-<vid>- dirs are swept by
    the same glob that reaps the e2e scratch (24 h orphan guard)."""
    stale = tmp_path / "vodrip-transcribe-twitch-2833943352-"
    stale.mkdir()
    wav = stale / "audio.wav"
    wav.write_bytes(b"x")
    old = time.time() - 25 * 3600
    # Dir AND child: a child written after the cutoff is a live job (the gate
    # checks the whole subtree, not just the dir mtime).
    for p_ in (stale, wav):
        os.utime(p_, (old, old))
    fresh = tmp_path / "vodrip-transcribe-youtube-aaaaaaaaaaa-"
    fresh.mkdir()
    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")
    assert stats["transcribe"] == 1
    assert not stale.exists() and fresh.exists()


def test_hygiene_reaps_terminal_row_audio_before_the_orphan_gate(tmp_path, monkeypatch):
    """A row parked at its attempt budget can never resume its audio.

    MEASURED 2026-11-13: 7 dirs / 3.14 GB sat behind the 24 h orphan gate at
    3/3 attempts ("ASR worker wedged"). The gate protects a RETRY, so a
    terminal row needs only quiescence. The negative half matters as much: a
    row that still has budget (`failed` written by _park_lane_unavailable,
    attempts 1/3) must KEEP its bytes, or the pull restarts at second 0.
    """
    import services.disk_hygiene as dh
    from services import archive_db as _real_db

    rows = {
        ("twitch", "9999000011"): {"attempts": 3, "max_attempts": 3},   # terminal
        ("twitch", "9999000022"): {"attempts": 1, "max_attempts": 3},   # still has budget
    }

    def _query(sql, params):
        if "status='failed'" not in sql:
            return []
        row = rows.get((params[0], params[1]))
        return [row] if row else []

    monkeypatch.setattr(_real_db, "query", _query)

    quiet = time.time() - (dh._TERMINAL_QUIET_SEC + 60)     # past quiescence,
    assert quiet > time.time() - 24 * 3600                  # but INSIDE the 24 h gate

    dead = tmp_path / "vodrip-transcribe-twitch-9999000011"
    dead.mkdir()
    (dead / "audio.flac").write_bytes(b"x" * 4096)
    alive = tmp_path / "vodrip-transcribe-twitch-9999000022"
    alive.mkdir()
    (alive / "audio.flac").write_bytes(b"x" * 4096)
    for p_ in (dead, dead / "audio.flac", alive, alive / "audio.flac"):
        os.utime(p_, (quiet, quiet))

    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")
    assert stats["transcribe_terminal_reaped"] == 1, stats
    assert not dead.exists(), "a spent-budget row's audio must be reaped"
    assert alive.exists(), "a row with attempts left must keep its resumable audio"


def test_hygiene_keeps_a_freshly_written_terminal_dir(tmp_path, monkeypatch):
    """Quiescence is the gate: a terminal row whose dir was just written stays."""
    import services.disk_hygiene as dh
    from services import archive_db as _real_db

    monkeypatch.setattr(_real_db, "query", lambda sql, params: [{"attempts": 3, "max_attempts": 3}])
    fresh = tmp_path / "vodrip-transcribe-twitch-9999000033"
    fresh.mkdir()
    (fresh / "audio.flac").write_bytes(b"x" * 4096)

    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")
    assert stats["transcribe_terminal_reaped"] == 0, stats
    assert fresh.exists(), "a child may still be flushing; keep it"


def test_hygiene_sweeps_legacy_yt_transcribe_dirs(tmp_path):
    """Pre-fix yt-transcribe-* / twitch-transcribe-* leftovers must be swept."""
    stale = tmp_path / "yt-transcribe-dQw4w9WgXcQ-"
    stale.mkdir()
    old = time.time() - 25 * 3600
    os.utime(stale, (old, old))
    kick = tmp_path / "kick-transcribe-xyz-"
    kick.mkdir()
    os.utime(kick, (old, old))
    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")
    assert stats["transcribe"] == 2
    assert not stale.exists() and not kick.exists()


# --- two families this repo creates and never reaped (measured 2026-10-28) --

def test_hygiene_sweeps_stale_shard_and_pending_dirs(tmp_path):
    """`vodrip-shards-*` (16-bit PCM shards, archive_transcribe) and
    `vodrip-pending-*` (this app's preview pending shell, session.py) were both
    created under tempfile.gettempdir() and swept by nothing. Measured on this
    box 2026-10-28: 326.7 MB of shards from the previous night, still there."""
    shards = tmp_path / "vodrip-shards-alo0zpsm"
    shards.mkdir()
    shard_file = shards / "shard_000000.i16"
    shard_file.write_bytes(bytes(64))
    pending = tmp_path / "vodrip-pending-ur0fs4__"
    pending.mkdir()
    old = time.time() - 25 * 3600
    # The CHILD is aged too: a dir whose mtime is old but whose file was written
    # after the cutoff is a live job (see the test below), not an orphan.
    for d in (shards, shard_file, pending):
        os.utime(d, (old, old))

    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")

    assert stats["transcribe_scratch"] == 2
    assert not shards.exists() and not pending.exists()


def test_hygiene_never_sweeps_a_live_shard_or_pending_dir(tmp_path):
    """A running transcription writes its shard dir continuously, and a pending
    preview shell lives seconds. Age is the only thing that separates them from
    orphans, so the fresh pair must survive."""
    shards = tmp_path / "vodrip-shards-active"
    shards.mkdir()
    (shards / "shard_000000.i16").write_bytes(bytes(64))
    pending = tmp_path / "vodrip-pending-live"
    pending.mkdir()

    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")

    assert stats["transcribe_scratch"] == 0
    assert shards.exists() and (shards / "shard_000000.i16").exists()
    assert pending.exists()


def test_hygiene_keeps_a_dir_whose_child_was_written_after_the_cutoff(tmp_path):
    """A directory's mtime does NOT move when a child file is written.

    Found by the mandated consultgpt review (2026-10-28): the shards family is
    written by a job that appends to the SAME shard files, so its parent dir can
    look days old while the job is running. Deleting on dir mtime alone would
    destroy a live transcription's audio. The gate now requires the whole subtree
    to be older than the cutoff.
    """
    live = tmp_path / "vodrip-shards-running"
    live.mkdir()
    child = live / "shard_000000.i16"
    child.write_bytes(bytes(64))
    old = time.time() - 25 * 3600
    os.utime(live, (old, old))          # dir looks 25 h old …
    # … while the child it holds was written seconds ago (the default mtime).

    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")

    assert stats["transcribe_scratch"] == 0
    assert child.exists(), "a live job's shard file must never be swept"


# --- fix-on-sight: transcribe selfcheck gate ----------------------------

def test_transcribe_selfcheck_gated_behind_env():
    """Import runs the selfcheck only when opted in, with one intended probe.

    The old arm counted nvidia-smi calls and expected one under the opt-in.
    The guarded selfcheck deliberately disables the governor probe so its
    "pure logic; no model load, no GPU" promise holds; an external probe is
    no longer evidence that the selfcheck ran. Count the selfcheck body
    itself; the default arm still asserts a zero-probe import.
    """
    backend = os.path.join(os.path.dirname(__file__), "..")
    code = (
        "import subprocess, os, sys\n"
        "calls = []\n"
        "def fake(*a, **k):\n"
        "    calls.append(a)\n"
        "    raise FileNotFoundError\n"
        "subprocess.run = fake\n"
        "sys.path.insert(0, %r)\n"
        "os.environ['VODRIP_NO_DAEMONS'] = '1'\n"
        "ran = [0]\n"
        "def profile(frame, event, arg):\n"
        "    if event == 'call' and frame.f_code.co_name == '_run_module_selfcheck_body':\n"
        "        ran[0] += 1\n"
        "sys.setprofile(profile)\n"
        "import services.archive_transcribe\n"
        "sys.setprofile(None)\n"
        "print(ran[0], len(calls))\n"
    ) % backend
    base_env = dict(os.environ)
    base_env.pop("VODRIP_TRANSCRIBE_SELFCHECK", None)
    base_env["VODRIP_NO_DAEMONS"] = "1"

    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True,
        env=base_env, timeout=300,
     **no_window_kwargs(),)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "0 0", "no selfcheck and no probe by default"

    env_on = dict(base_env, VODRIP_TRANSCRIBE_SELFCHECK="1")
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True,
        env=env_on, timeout=300,
     **no_window_kwargs(),)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "1 1", (
        "opt-in must run exactly one selfcheck and its one intended nvidia-smi probe"
    )


# --- reaper honesty: a skip is a REPORT, not a silence --------------------
# The reaper used to gate on `now - mtime >= min_age_s` and `continue` when
# that was false, with nothing said. Two things were lost:
#
#  1. "declined on purpose" and "could not do its job" looked identical —
#     a reaper that quietly kept something is indistinguishable from one
#     that cleaned it, and the reader has no way to tell which happened;
#  2. a node whose NTFS mtime is a hair AHEAD of time.time() has a
#     NEGATIVE age, fails `>= 0.0`, and was therefore skipped SILENTLY.
#     That is the flake in test_wipe_surfaces_unremovable_scratch above: it
#     writes a jar and immediately expects the reaper to try (and fail) to
#     remove it; a sub-tick future mtime made the reaper skip instead, no
#     warning was raised, and pytest.warns failed with DID NOT WARN.
#     Real, intermittent, and impossible to reproduce on demand.
#
# Every test below drives mtime EXPLICITLY with os.utime. Nothing here sleeps
# and hopes: the same age is presented on every run, so these tests are red or
# green deterministically, which is the whole point — a flake cannot be pinned
# by a test that would flake with it.


def test_reaper_reaps_a_node_stamped_a_hair_in_the_future(monkeypatch, tmp_path):
    """Sub-tick clock skew is NOT "too young" — it is a node just written.

    A negative age means the FILE timestamp is ahead of our clock read, not
    that the node is fresh: Windows stamps file times from a system clock that
    is coarse (and NTP slews it), so a node written microseconds ago can carry
    an mtime slightly in the future. Treating that as "too young to touch" made
    the reaper skip a node in the caller's own root, silently.

    Skew here is 0.5 s — orders of magnitude above the in-process wall-clock
    drift between the os.utime below and the reaper's own time.time() read
    (microseconds), so the age is negative on EVERY run, not usually.
    """
    jar = tmp_path / "yt_anon_skewed.txt"
    jar.write_text("x", encoding="utf-8")
    skewed = time.time() + 0.5
    os.utime(jar, (skewed, skewed))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    report = _ct._wipe_vodrip_scratch(min_age_s=0.0)

    assert not jar.exists(), (
        "a sub-tick-future mtime is clock skew, not a reason to decline; "
        "the node was written in this same run and min_age_s=0.0 asks for it"
    )
    assert "yt_anon_skewed.txt" in report.removed, (
        f"and the reaper must say it removed it, got {report!r}"
    )


def test_reaper_reports_a_node_younger_than_the_floor(monkeypatch, tmp_path):
    """A node below the age floor is KEPT — deliberately, and said out loud."""
    fresh = tmp_path / "vodrip-tests-young"
    fresh.mkdir()
    old = time.time() - 30.0  # 30 s old, floor is an hour
    os.utime(fresh, (old, old))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    with pytest.warns(UserWarning, match="vodrip-tests-young"):
        report = _ct._wipe_vodrip_scratch(min_age_s=3600.0)

    assert fresh.exists(), "a node below the floor must survive"
    assert "vodrip-tests-young" in report.kept_young, (
        f"the decline must be in the report, got {report!r}"
    )
    assert "vodrip-tests-young" not in report.removed


def test_reaper_keeps_and_warns_about_a_bogus_future_stamp(monkeypatch, tmp_path):
    """A stamp far in the future is an ANOMALY, not freshness.

    Such a node can never age past the floor — its timestamp has to arrive
    first — so every future run skips it too, forever. The old code skipped it
    silently, which is a permanent leak wearing the costume of a policy skip.
    It is kept (we do not delete a node whose timestamp we do not understand)
    but it is reported.
    """
    far = tmp_path / "vodrip-tests-far-future"
    far.mkdir()
    stamped = time.time() + 3600.0  # an hour ahead: far beyond clock skew
    os.utime(far, (stamped, stamped))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    with pytest.warns(UserWarning, match="vodrip-tests-far-future"):
        report = _ct._wipe_vodrip_scratch(min_age_s=0.0)

    assert far.exists(), "a bogus future stamp is kept, not deleted"
    assert "vodrip-tests-far-future" in report.kept_future, (
        f"it must be reported as un-reapable, got {report!r}"
    )
    assert report.kept_young == (), "it is NOT a too-young skip; keep the reasons apart"


def test_reaper_reports_an_unremovable_node_by_name(monkeypatch, tmp_path):
    """Failure to clean stays visible, and the report names the node."""
    jar = tmp_path / "yt_anon_stuck.txt"
    jar.write_text("x", encoding="utf-8")
    old = time.time() - 2 * 3600
    os.utime(jar, (old, old))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    real_unlink = Path.unlink
    attempts = []

    def flaky_unlink(self, *a, **k):
        attempts.append(self.name)
        raise PermissionError(5, "Access is denied", str(self))

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    try:
        with pytest.warns(UserWarning, match="yt_anon_stuck.txt"):
            report = _ct._wipe_vodrip_scratch(min_age_s=0.0)
    finally:
        monkeypatch.setattr(Path, "unlink", real_unlink)

    assert len(attempts) >= 2, f"expected a retry, got {len(attempts)} attempt(s)"
    assert jar.exists(), "nothing could remove it"
    assert "yt_anon_stuck.txt" in report.stuck, (
        f"an uncleaned node must be in the report, got {report!r}"
    )
    assert report.kept_young == () and report.kept_future == (), (
        "a retry failure is 'stuck', not 'too young' — the reasons must not blur"
    )


def test_reaper_report_partitions_every_outcome(monkeypatch, tmp_path):
    """One sweep, five nodes, FOUR different answers — none of them silence.

    This is the property the old signature could not express: a caller could
    only learn the reaper's outcome from the filesystem afterwards, and a node
    it had no intention of removing was indistinguishable from one it cleaned.

    ``skewed`` is the interesting one. Its mtime is AHEAD of the clock, and
    with an hour's floor it must land in kept_young — clamped to an age of
    zero, judged like any node written this second — and NOT in kept_future.
    A regression that read "negative age" as "wrong timestamp" would put it
    with the node that is genuinely future-dated, and this fails.
    """
    stale = tmp_path / "vodrip-tests-stale"
    young = tmp_path / "vodrip-tests-young"
    skewed = tmp_path / "vodrip-tests-skewed"
    future = tmp_path / "vodrip-tests-future"
    stuck = tmp_path / "yt_anon_stuck.txt"
    for d in (stale, young, skewed, future):
        d.mkdir()
    stuck.write_text("x", encoding="utf-8")
    t = time.time()
    os.utime(stale, (t - 2 * 3600, t - 2 * 3600))  # older than the floor
    os.utime(stuck, (t - 2 * 3600, t - 2 * 3600))  # older than the floor...
    os.utime(young, (t - 5, t - 5))                # ...but newer
    os.utime(skewed, (t + 0.5, t + 0.5))           # clock skew, this run
    os.utime(future, (t + 7200, t + 7200))         # bogus stamp
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    real_unlink = Path.unlink

    def locked_unlink(self, *a, **k):
        raise PermissionError(5, "Access is denied", str(self))

    monkeypatch.setattr(Path, "unlink", locked_unlink)
    try:
        with pytest.warns(UserWarning):
            report = _ct._wipe_vodrip_scratch(min_age_s=3600.0)
    finally:
        monkeypatch.setattr(Path, "unlink", real_unlink)

    assert report.removed == ("vodrip-tests-stale",), report
    assert report.kept_young == ("vodrip-tests-skewed", "vodrip-tests-young"), report
    assert report.kept_future == ("vodrip-tests-future",), report
    assert report.stuck == ("yt_anon_stuck.txt",), report
    assert not stale.exists()
    assert young.exists() and skewed.exists() and future.exists()
    assert stuck.exists(), "the locked node is a leak the reaper must report"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


# --- the warm tier is not an orphan (measured 2026-11-04) -----------------

def test_hygiene_never_sweeps_the_warm_cache_tiers(tmp_path, monkeypatch):
    """A cache tier's age is not a lease, and the 24 h orphan gate read it as one.

    Measured on this box 2026-11-04 23:52 -> 23:54: kd_preview held 1.1 GB in
    5 175 dirs, 5 174 of them older than 24 h, and the startup sweep took the
    whole tree down to 9.2 KB / 4 entries while `sessions.json` still said
    `{"version": 1, "sessions": []}` — so not one deleted dir belonged to a live
    session. `full_mux_cache` (7-day TTL, session.FULL_MUX_CACHE_TTL_SEC) and
    `prog_head` are cache tiers that live in the same root; deleting them makes
    the "warm" half of the <3000 ms budget a property of boot time.

    RED before the fix: kd_preview 3, full_mux_cache gone.
    """
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    root = tmp_path / "kd_preview"
    old = time.time() - 25 * 3600

    mux = root / "full_mux_cache"
    mux.mkdir(parents=True)
    mux_entry = mux / "dQw4w9WgXcQ-720.mp4"
    mux_entry.write_bytes(b"\x00" * 32)
    head = root / "prog_head"
    head.mkdir()
    head_entry = head / "dQw4w9WgXcQ.bin"
    head_entry.write_bytes(b"\x00" * 16)
    orphan = root / "9f3c1a2b4d5e6f70"
    orphan.mkdir()
    (orphan / "init.mp4").write_bytes(b"\x00" * 8)

    for p_ in (mux, mux_entry, head, head_entry, orphan, orphan / "init.mp4"):
        os.utime(p_, (old, old))

    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")

    assert stats["kd_preview"] == 1, "only the orphan session dir is a sweep candidate"
    assert not orphan.exists(), "a 25 h old session dir is still an orphan"
    assert mux_entry.exists() and head_entry.exists(), "cache tiers own their TTL"


def test_a_long_lived_session_is_not_swept_while_it_writes(tmp_path, monkeypatch):
    """A directory's mtime does not move when a CHILD is written.

    So a preview session that has been playing for more than a day keeps a 24 h
    old parent mtime while its segments are written every few seconds - and the
    boot sweep judged exactly that as an orphan and deleted the directory the
    running player was reading. Same predicate as the job-scratch families now:
    stale only if the dir AND everything inside it is older than the cutoff.

    RED before the fix: the fresh-child dir was removed.
    """
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    root = tmp_path / "kd_preview"
    root.mkdir(parents=True)
    old = time.time() - 25 * 3600

    live = root / "0123456789abcdef"
    live.mkdir()
    segment = live / "seg-0042.ts"
    segment.write_bytes(b"\x00" * 16)
    # The parent is a day old; the child was written a second ago.
    os.utime(live, (old, old))

    dead = root / "fedcba9876543210"
    dead.mkdir()
    (dead / "init.mp4").write_bytes(b"\x00" * 8)
    for p_ in (dead, dead / "init.mp4"):
        os.utime(p_, (old, old))

    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")

    assert live.exists() and segment.exists(), "a session still writing was swept"
    assert not dead.exists(), "a genuinely dead session dir must still go"
    assert stats["kd_preview"] == 1, stats


def test_periodic_hygiene_keeps_sweeping_after_boot(monkeypatch):
    """The boot sweep was the ONLY sweep, so a long-running server never reaped.

    Measured 2026-11-05: 164 dead session dirs / 16.8 MB accumulated in 85 min
    (~280 MB/day) after a boot that had swept 5 174. This proves the thread body
    actually calls the sweep more than once and stops when told to.
    """
    import threading as _threading

    from services import disk_hygiene as H

    calls = []

    def fake_sweep():
        calls.append(1)
        return {}

    monkeypatch.setattr(H, "run_startup_hygiene", fake_sweep)
    stop = _threading.Event()
    t = _threading.Thread(target=H.run_periodic_hygiene, kwargs={"stop": stop, "interval": 0.02})
    t.start()
    deadline = time.time() + 5.0
    while len(calls) < 3 and time.time() < deadline:
        time.sleep(0.02)
    stop.set()
    t.join(5.0)

    assert len(calls) >= 3, f"the periodic sweep ran {len(calls)} time(s)"
    assert not t.is_alive()


def test_a_failing_sweep_does_not_kill_the_periodic_thread(monkeypatch):
    import threading as _threading

    from services import disk_hygiene as H

    calls = []

    def boom():
        calls.append(1)
        raise OSError("disk gone")

    monkeypatch.setattr(H, "run_startup_hygiene", boom)
    stop = _threading.Event()
    t = _threading.Thread(target=H.run_periodic_hygiene, kwargs={"stop": stop, "interval": 0.02})
    t.start()
    deadline = time.time() + 5.0
    while len(calls) < 3 and time.time() < deadline:
        time.sleep(0.02)
    stop.set()
    t.join(5.0)

    assert len(calls) >= 3, "one exception stopped every later sweep"
    assert not t.is_alive()


def test_a_vodrip_node_that_is_not_test_scratch_is_never_reaped(monkeypatch, tmp_path):
    """The prefix used to be a bare `vodrip-`, which made every node named
    `vodrip-<anything>` a candidate. That already cost a 3.48 GB audio.wav
    (2026-11-07) and it is one keystroke away from costing a worktree, a model
    download or the owner's own directory: the sweep must match only the
    prefixes the TESTS create.

    Driven on the real reaper, not on the tuple: a node the tests never make
    survives a sweep that has no age floor.
    """
    _make_dirs(tmp_path, ["vodrip-mydata", "vodrip-tests-stale"], age_sec=2 * 3600)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    report = _ct._wipe_vodrip_scratch(min_age_s=0.0)
    assert (tmp_path / "vodrip-mydata").exists(), (
        "a vodrip- node that is not test scratch must survive"
    )
    assert report.removed == ("vodrip-tests-stale",), report


# --- the age sweep must not destroy a pull that is still resumable --------

def test_hygiene_keeps_pulled_audio_for_a_row_still_in_the_queue(
        monkeypatch, tmp_path):
    """A stale dir holding real audio for a QUEUED row is work in progress.

    MEASURED 2026-11-10: this sweep deleted 120 stale transcribe dirs / 881 MB,
    25 of them for rows that were still queued — 5.21 h of audio already pulled
    — and the next attempt restarted at media second 0. The age gate stays for a
    row that is done, failed or gone, which is what bounds the keep.
    """
    from services import disk_hygiene

    old = time.time() - 25 * 3600
    pending = tmp_path / "vodrip-transcribe-twitch-2900632885"
    pending.mkdir()
    part = pending / "part-0001.flac"
    part.write_bytes(b"fLaC" + b"x" * 4096)
    for p_ in (pending, part):
        os.utime(p_, (old, old))

    finished = tmp_path / "vodrip-transcribe-kick-b188ee68"
    finished.mkdir()
    gone = finished / "part-0001.flac"
    gone.write_bytes(b"fLaC" + b"x" * 4096)
    for p_ in (finished, gone):
        os.utime(p_, (old, old))

    # raising=False on purpose: the assertion has to be able to fail against
    # the pre-fix module, where the guard does not exist at all.
    monkeypatch.setattr(
        disk_hygiene, "_transcribe_row_pending",
        lambda platform, vid: (platform, vid) == ("twitch", "2900632885"),
        raising=False,
    )
    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")

    assert pending.exists(), "a queued row's pulled audio must survive the sweep"
    assert not finished.exists(), "a row that is gone is still an orphan"
    assert stats["transcribe"] == 1, stats
    assert stats["transcribe_kept"] == 1, stats


def test_hygiene_still_sweeps_a_queued_rows_dir_with_no_audio(
        monkeypatch, tmp_path):
    """Only a NON-EMPTY part is a prefix: an empty attempt leaves garbage."""
    from services import disk_hygiene

    old = time.time() - 25 * 3600
    empty = tmp_path / "vodrip-transcribe-twitch-1"
    empty.mkdir()
    part = empty / "part-0001.flac"
    part.write_bytes(b"")
    for p_ in (empty, part):
        os.utime(p_, (old, old))

    monkeypatch.setattr(
        disk_hygiene, "_transcribe_row_pending", lambda *a: True, raising=False)
    stats = sweep_orphaned_temps(tmp_path, tmp_path / "appdata")

    assert not empty.exists(), "an empty attempt is not a resumable prefix"
    assert stats["transcribe"] == 1 and stats.get("transcribe_kept", 0) == 0, stats
