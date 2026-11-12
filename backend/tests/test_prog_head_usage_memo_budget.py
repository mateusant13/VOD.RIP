"""The tier walk is authoritative, and cheap enough not to be memoised.

History (measured 2026-11-11): the walk ran on EVERY warm decision, so it was
memoised for 2 s. The refutation landed: a positive write by any producer inside
that window was invisible to the memo, and the gate then approved allocations
past the budget (the test below failed with 3 MB landed on a 1 MB tier).

The answer is not a smaller window - `os.scandir` + `DirEntry.stat` reads the
size from the directory entry Windows already returned: **1.1 ms** for the real
tier (659 files, 1 101.95 MB) against **50.7 ms** for `glob` + `Path.stat`
(209 ms under load). The walk stays, authoritative and unmemoised, and these
tests pin the budget behaviour it must keep.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from services.preview import prog_head as ph


def _head(directory: Path, name: str, size: int, age_sec: float = 0.0) -> Path:
    path = directory / f"{name}_720.bin"
    path.write_bytes(b"x" * size)
    when = time.time() - age_sec
    os.utime(path, (when, when))
    return path


@pytest.fixture()
def tier(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, "_budget_limit", lambda _d, max_bytes, _label: max_bytes)
    yield tmp_path


def test_a_writer_behind_the_gates_back_is_seen_immediately(tier):
    limit = 10_000_000
    _head(tier, "a", 1000)
    assert ph._make_room(tier, limit, "t", 1000) == 0
    # A producer writes 8.9 MB outside the gate, with no notification at all:
    # 1000 + 8 900 000 = 8.9 MB of the 10 MB tier is now real.
    _head(tier, "b", 8_900_000)
    # 8.9 MB + 1.5 MB is past the line, so this must be refused on the REAL size,
    # not on a remembered one.
    assert ph._make_room(tier, limit, "t", 1_500_000) == -1


def test_repeated_writes_never_pass_the_limit(tier):
    limit = 1_000_000
    step = 50_000
    for i in range(60):
        if ph._make_room(tier, limit, "t", step) < 0:
            break
        _head(tier, f"h{i:02d}", step, age_sec=3600)
    used = ph._dir_usage(tier)
    assert used <= limit, (used, limit)
    assert used > limit * 0.5, "the gate refused too early to prove anything"


def test_the_trim_path_evicts_back_under_the_limit(tier):
    limit = 1_000_000
    _head(tier, "old", 900_000, age_sec=3600)
    assert ph._make_room(tier, limit, "t", 0) == 0
    _head(tier, "new1", 200_000)
    _head(tier, "new2", 200_000)
    freed = ph._make_room(tier, limit, "t", 0)
    assert freed is not None and freed >= 0
    assert ph._dir_usage(tier) <= limit


def test_the_walk_counts_every_tier_file_kind(tier):
    (tier / "a_720.bin").write_bytes(b"x" * 100)
    (tier / "a_720.json").write_bytes(b"x" * 20)
    (tier / "a_pl_1.m3u8").write_bytes(b"x" * 5)
    (tier / "unrelated.txt").write_bytes(b"x" * 1000)
    assert ph._dir_usage(tier) == 125
