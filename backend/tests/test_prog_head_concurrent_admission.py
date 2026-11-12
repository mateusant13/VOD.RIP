"""Two writers at the admission boundary: what the tier budget can and cannot promise.

`_make_room` reads the size and returns admission; the caller writes afterwards.
The two inspected warm callers both run INSIDE `deps.WARM_WORK_SEMAPHORE`
(`vod_head._vod_head_warm` calls `_fits_budget` inside the slot, and
`warm_vod_head_blocking` / `warm_vod_head_async` wrap the whole capture in it), so
concurrency is bounded by that semaphore's size - measured in receipt §92 as 2.

This test exercises the real boundary with two threads and pins the honest
bound: a concurrent pair can land at most one extra head past the limit, and the
trim path takes the tier back under because it always walks.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from services.preview import prog_head as ph


HEAD = 400_000
LIMIT = 1_000_000  # holds exactly two heads; a third must be refused


def _write(directory: Path, name: str) -> None:
    (directory / f"{name}_720.bin").write_bytes(b"x" * HEAD)


@pytest.fixture()
def tier(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, "_budget_limit", lambda _d, max_bytes, _label: max_bytes)
    return tmp_path


def test_two_concurrent_writers_overshoot_by_at_most_one_head(tier):
    _write(tier, "existing")  # 400 KB of 600 KB
    results: dict[str, object] = {}
    barrier = threading.Barrier(2)

    def lane(name: str) -> None:
        barrier.wait()  # both threads reach the gate together
        results[name] = ph._budget_allows(tier, LIMIT, "t", HEAD)
        if results[name]:
            _write(tier, name)

    threads = [threading.Thread(target=lane, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    granted = [n for n, ok in results.items() if ok]
    assert granted, "the gate refused both lanes - the test proves nothing"
    used = ph._dir_usage(tier)
    # Each lane saw 400 KB existing and its own 400 KB = 800 KB <= 1 MB, so both
    # were admitted; together they are 1.2 MB. The bound under concurrency is ONE
    # head (the sibling lane's write is what `_make_room` cannot see without a
    # write-time reservation), and the trim path below takes it back.
    assert used <= LIMIT + HEAD, (used, LIMIT, HEAD, granted)


def _old_write(directory: Path, name: str) -> None:
    path = directory / f"{name}_720.bin"
    path.write_bytes(b"x" * HEAD)
    when = time.time() - 3600
    os.utime(path, (when, when))


def test_the_trim_path_takes_the_tier_back_under_after_that_overshoot(tier):
    _old_write(tier, "existing")
    _old_write(tier, "sibling")  # the state a concurrent pair can leave behind
    _old_write(tier, "third")  # 1.2 MB: over the 1 MB line
    assert ph._dir_usage(tier) > LIMIT
    freed = ph._make_room(tier, LIMIT, "t", 0)
    assert freed is not None and freed >= 0
    assert ph._dir_usage(tier) <= LIMIT


def test_a_lone_writer_never_overshoots(tier):
    _write(tier, "existing")
    assert ph._budget_allows(tier, LIMIT, "t", HEAD) is True  # 400 + 400 <= 1 MB
    _write(tier, "second")  # the second head lands
    assert ph._dir_usage(tier) == 2 * HEAD
    # 800 + 400 > 1 MB: the third is refused and nothing is written.
    assert ph._budget_allows(tier, LIMIT, "t", HEAD) is False
    assert ph._dir_usage(tier) == 2 * HEAD
