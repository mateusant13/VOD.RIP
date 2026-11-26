"""A running supervisor must not outlive the contract it spawns children with.

MEASURED 2026-11-26, this box: pid 87596 (`services.archive_transcribe
--poll-interval 2`) sat at 4 992.9 MiB private commit against 93.0 MiB resident
and 21 threads, hours after `_child_env` pinned the child's BLAS/OpenMP arenas
to 2 threads — because the supervisor that spawns it (uptime 12 000 s) was
never restarted, and the supervisor is the process that decides the child's
environment. Two constructions are pinned here: the pin must WIN over an
inherited value, and a generation older than the sources it spawns from must
recognise itself as stale.
"""
from __future__ import annotations

import os

import worker_server


def test_the_arena_pin_beats_an_inherited_value(monkeypatch):
    """`setdefault` let an outer OMP_NUM_THREADS win; the child then reserved
    one arena per logical core (631.9 MiB private for numpy alone, unpinned)."""
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", r"H:\VOD.RIP-data\archive.db")
    for var in worker_server._BLAS_THREAD_VARS:
        monkeypatch.setenv(var, "20")

    env = worker_server._child_env()

    for var in worker_server._BLAS_THREAD_VARS:
        assert env[var] == "2", f"{var} inherited the outer 20 instead of the pin"
    # The DB override still travels untouched: the pin must not disturb it.
    assert env["VODRIP_ARCHIVE_DB"] == r"H:\VOD.RIP-data\archive.db"


def test_a_generation_older_than_its_sources_is_stale(tmp_path):
    src = tmp_path / "worker_server.py"
    src.write_text("# spec\n", encoding="utf-8")
    born_before = src.stat().st_mtime - 60
    born_after = src.stat().st_mtime + 60

    assert worker_server._newer_code(born_before, root=tmp_path) == "worker_server.py"
    assert worker_server._newer_code(born_after, root=tmp_path) is None
    # A generation whose whole watched set is missing cannot be called stale.
    assert worker_server._newer_code(0, root=tmp_path / "nope") is None


def test_the_newest_watched_source_names_the_reason(tmp_path):
    (tmp_path / "services").mkdir()
    old = tmp_path / "worker_server.py"
    new = tmp_path / "services" / "archive_transcribe.py"
    old.write_text("# old\n", encoding="utf-8")
    new.write_text("# new\n", encoding="utf-8")
    os.utime(old, (1_000_000, 1_000_000))
    os.utime(new, (2_000_000, 2_000_000))

    assert worker_server._newer_code(1_500_000, root=tmp_path) == "services/archive_transcribe.py"
    assert worker_server._newer_code(2_500_000, root=tmp_path) is None
