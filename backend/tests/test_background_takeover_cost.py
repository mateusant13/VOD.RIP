"""The daemon's takeover must cost ONE writer's pass per tick, and say what it cost.

Measured, DM dm-be32044fbc66a01cb275 (2026-11-09 11:41 local): one takeover tick
started all four services at once and pid 20420 wrote 21.3 MB/s in that window
and 66.2 MB/s at 14:45:58Z (`I:/!watcher/logs/history.jsonl`, read+write), with
disk 49.4 ms/op — the owner's stutter. The archive scheduler already declares
4 MB/s for itself (`archive_scheduler._OWN_WRITE_CEILING_MBPS`); that number was
never true for the PROCESS, because the other three services write beside it.

Two properties are pinned here, both deterministic (no network, no DB):

1. `_start_services()` begins at most `SERVICES_PER_TICK` (1) service's first
   pass per call, in urgency order, and still gets every service up after four
   ticks — the work COMPLETES, it just stops arriving all at once.
2. While this process is above its declared `WRITE_CEILING_MBPS`, no new pass
   begins at all (the next tick retries).

And the counter the next DM needs: `hidden_spawn.spawn_counts()` names the
executable AND the file:line that asked for it, so a box-wide `creation` number
can be told apart from this tree's own spawns.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


@pytest.fixture()
def starters(monkeypatch):
    """Every service's start() replaced by a recorder; nothing real starts."""
    import background_server as bs
    from services import archive_scheduler, archive_watchdog, entity_watch
    from services.preview import warm_refresher

    started: list[str] = []
    monkeypatch.setattr(archive_watchdog, "start_archive_watchdog", lambda: started.append("watchdog"))
    monkeypatch.setattr(archive_scheduler, "start_archive_scheduler", lambda: started.append("scheduler"))
    monkeypatch.setattr(entity_watch, "start_entity_watcher", lambda: started.append("entity"))
    monkeypatch.setattr(warm_refresher, "start", lambda *a, **k: started.append("vod-refresh"))
    monkeypatch.setattr(bs, "_STARTED", set())
    # No baseline yet => the first tick has no rate to judge; every test that
    # wants a ceiling states one explicitly.
    monkeypatch.setattr(bs, "_io_rate_mbps", lambda: 0.0, raising=False)
    return started


def test_one_service_pass_begins_per_tick(starters):
    import background_server as bs

    bs._start_services()
    assert len(starters) == 1, (
        "one takeover tick must begin ONE service's first pass, not the whole "
        f"set at once (measured 21.3 MB/s): {starters}"
    )


def test_the_work_still_completes_within_four_ticks(starters):
    import background_server as bs

    for _ in range(4):
        bs._start_services()
    assert starters == ["watchdog", "scheduler", "entity", "vod-refresh"], starters
    # Urgency, not alphabet: live-chat capture loses data when it starts late,
    # a warm cache does not.
    assert starters[0] == "watchdog"


def test_extra_ticks_do_not_restart_what_is_already_up(starters):
    import background_server as bs

    for _ in range(6):
        bs._start_services()
    assert sorted(starters) == ["entity", "scheduler", "vod-refresh", "watchdog"], starters


def test_no_new_pass_begins_while_the_process_is_over_its_write_ceiling(starters, monkeypatch, caplog):
    import background_server as bs

    monkeypatch.setattr(bs, "_io_rate_mbps", lambda: bs.WRITE_CEILING_MBPS * 5, raising=False)
    caplog.set_level(logging.INFO)
    bs._start_services()
    assert starters == [], "a pass must not begin while the daemon is still over its ceiling"
    assert any("ceiling" in r.message for r in caplog.records), (
        "a paused takeover must say why: " + repr([r.message for r in caplog.records])
    )


def test_the_declared_numbers_are_the_measured_ones():
    import background_server as bs

    assert bs.SERVICES_PER_TICK == 1
    assert bs.WRITE_CEILING_MBPS == 4.0


def test_the_tick_log_names_io_and_spawns(monkeypatch, caplog):
    """A burst must be answerable by a log line, not by a guess."""
    import background_server as bs
    from services import hidden_spawn

    monkeypatch.setattr(bs, "_io_rate_mbps", lambda: 12.5, raising=False)
    monkeypatch.setattr(
        hidden_spawn, "spawn_counts", lambda: {"node.exe <- background_server.py:999": 1}
    )
    monkeypatch.setattr(hidden_spawn, "reset_spawn_counts", lambda: None)
    caplog.set_level(logging.INFO)
    bs._log_tick_cost()
    line = next(r.message for r in caplog.records if "tick:" in r.message)
    assert "12.5" in line and "node.exe" in line, line


def test_the_spawn_counter_names_the_child_and_the_call_site(monkeypatch):
    from services import hidden_spawn

    seen: list = []
    monkeypatch.setattr(hidden_spawn.subprocess, "run", lambda args, **kw: seen.append(args))
    hidden_spawn.reset_spawn_counts()
    hidden_spawn.run(["node", "build/main.js", "--port", "4416"])
    counts = hidden_spawn.spawn_counts()
    keys = [k for k in counts if k.startswith("node")]
    assert keys, f"the counter must name the child executable: {counts}"
    assert "test_background_takeover_cost.py:" in keys[0], (
        f"the counter must name the call site, not just the program: {keys[0]}"
    )
    assert counts[keys[0]] == 1


def test_the_first_wins_guard_requires_a_LIVE_writer_not_a_fresh_row(monkeypatch):
    """A heartbeat is a record; only a running pid owns the machine.

    Measured 2026-11-09 15:07-15:09Z: pid 20420 was killed at 15:07:47 leaving its
    last `background` beat at 15:07:34, and for the next ninety seconds every
    relaunch printed "already running — nothing to do" and exited 0 — a crashed
    daemon blocking its own replacement for the length of the guard window. Both
    arms here are the same table with one field changed (the pid), so the test
    can only pass when the pid is what decides.
    """
    import background_server as bs
    from services import archive_db

    def fake_query(sql, params=()):
        pid = fake_query.pid
        return [{"pid": pid}]

    monkeypatch.setattr(archive_db, "query", fake_query)

    fake_query.pid = 4  # System: always alive on Windows, so this arm is deterministic
    assert bs._heartbeat_writer_is_alive("background") is True

    fake_query.pid = 0x7FFFFFF0  # not a process on any live box
    assert bs._heartbeat_writer_is_alive("background") is False


def test_a_missing_or_unreadable_heartbeat_stays_conservative(monkeypatch):
    """No row, or a broken table, must not license a second daemon."""
    import background_server as bs
    from services import archive_db

    monkeypatch.setattr(archive_db, "query", lambda sql, params=(): [])
    assert bs._heartbeat_writer_is_alive("background") is True

    def boom(sql, params=()):
        raise RuntimeError("table is gone")

    monkeypatch.setattr(archive_db, "query", boom)
    assert bs._heartbeat_writer_is_alive("background") is True


def test_the_ceiling_sees_the_child_that_writes(tmp_path):
    """The gate must measure the TREE, not the daemon's own counters.

    Stutter dm-3cc029bfa21bcc9640f7 (2026-11-24) named this tree at 16.3 MB/s
    while every one of the daemon's own tick lines read `io 0.0 MB/s`: the cost
    was in `worker_server` -> `archive_transcribe --once` -> `ffmpeg`, two
    levels below `psutil.Process()`. A real child writes 8 MB here and STAYS
    ALIVE for the sample — a child that exits between two ticks takes its
    counters with it, which is why the daemon samples the live tree and this
    arm has to hold the writer open, exactly like the ffmpeg that caused the DM
    (alive 3.6 min, three ticks). The tree delta must show the bytes and the
    self delta must not, which is the blindness the old scope had.
    """
    import subprocess
    import sys

    import background_server as bs

    before_tree = bs._tree_io_snapshot()
    before_self = bs._io_snapshot()
    assert before_tree is not None and before_self is not None

    blob = tmp_path / "tree-child.bin"
    script = (
        "import sys, time\n"
        f"fh = open(r'{blob}', 'wb')\n"
        "fh.write(b'\\0' * (8 << 20))\n"
        "fh.flush()\n"
        "import os; os.fsync(fh.fileno())\n"
        "fh.close()\n"
        "print('written', flush=True)\n"
        "time.sleep(20)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE)
    try:
        assert child.stdout.readline().strip() == b"written"
        assert blob.stat().st_size == 8 << 20

        after_tree = bs._tree_io_snapshot()
        after_self = bs._io_snapshot()
    finally:
        child.kill()
        child.wait(timeout=30)

    assert after_tree is not None and after_self is not None
    tree_mb = (after_tree[0] + after_tree[1] - (before_tree[0] + before_tree[1])) / 1e6
    self_mb = (after_self[0] + after_self[1] - (before_self[0] + before_self[1])) / 1e6
    assert tree_mb >= 4.0, f"the tree must see the child's 8 MB, saw {tree_mb:.1f} MB"
    assert self_mb < 2.0, f"this process wrote nothing itself, saw {self_mb:.1f} MB"
    assert after_tree[4] >= before_tree[4] + 1, (
        f"the tree must count the child process: {before_tree[4]} -> {after_tree[4]}"
    )


def test_the_tick_line_names_the_tree_size(monkeypatch, caplog):
    """The next DM must be checkable against the log without a guess."""
    import logging

    import background_server as bs
    from services import hidden_spawn

    monkeypatch.setattr(bs, "_io_rate_mbps", lambda: 16.3, raising=False)
    monkeypatch.setattr(bs, "_io_ops_rate", lambda: 5541.1, raising=False)
    monkeypatch.setattr(bs, "_tree_io_snapshot", lambda: (1.0, 2.0, 3.0, 4.0, 10), raising=False)
    monkeypatch.setattr(hidden_spawn, "spawn_counts", lambda: {})
    monkeypatch.setattr(hidden_spawn, "reset_spawn_counts", lambda: None)
    caplog.set_level(logging.INFO)
    bs._log_tick_cost()
    line = next(r.message for r in caplog.records if "tick:" in r.message)
    assert "16.3 MB/s" in line and "10 proc(s)" in line, line
