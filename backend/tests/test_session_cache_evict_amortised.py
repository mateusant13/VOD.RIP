"""The session cache ceiling is enforced on ONE write in N - and still enforced.

`_evict_cache_if_needed` used to sweep the whole session directory
(`iterdir` + `stat` + `sort`) on EVERY segment write once the cap was reached:
measured 2026-11-05 at 15.4 ms per write with 400 files in the directory, on
the code path whose only job is writing one fragment. It now runs on one write
in `_EVICT_EVERY_WRITES`, plus immediately when a write takes the overshoot past
`_EVICT_SLACK_BYTES`.

Amortising must not turn the cap into a suggestion, so these two tests drive real
writes through `_write_cache` and check the disk and the bookkeeping, not the
implementation: the sweep happens within the amortisation window, files are
actually deleted, and a fragment big enough to blow the slack is handled at once.

`_writes_since_evict` is a module counter (same shape as
`snapshot_store._saves_since_prune`), so each test pins it to 0 first.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from services.preview import session as S

_KB = 1024


def _session(tmp_path: Path) -> "S.PreviewSession":
    session = S.PreviewSession(
        session_id="evicttest01",
        vod_url="https://www.youtube.com/watch?v=x",
        platform="YouTube",
        master_url="",
        entry_url="https://example.com/v.m3u8",
        cache_dir=tmp_path,
        crop_start=0,
        crop_end=25,
    )
    session.cache_dir.mkdir(parents=True, exist_ok=True)
    return session


def _fill(session: "S.PreviewSession", files: int, size: int) -> None:
    """Populate the directory and set the bookkeeping bytes `_write_cache` uses."""
    for i in range(files):
        (session.cache_dir / f"{i:032d}.ts").write_bytes(b"y" * size)
    session.cache_bytes = files * size


def test_the_amortised_sweep_still_evicts_and_lands_under_the_cap(tmp_path, monkeypatch):
    cap = 64 * _KB
    monkeypatch.setattr(S, "SESSION_CACHE_MAX_BYTES", cap)
    monkeypatch.setattr(S, "_EVICT_SLACK_BYTES", 0)  # the modulo is the only gate
    monkeypatch.setattr(S, "_writes_since_evict", 0)
    session = _session(tmp_path)
    baseline = len(list(tmp_path.iterdir()))  # conftest may leave a marker here
    _fill(session, files=16, size=8 * _KB)
    assert session.cache_bytes > cap
    assert len(list(tmp_path.iterdir())) == baseline + 16

    for i in range(S._EVICT_EVERY_WRITES + 1):
        S._write_cache(session, f"https://cdn.example/seg{i}.ts", b"x" * 4096)

    written = S._EVICT_EVERY_WRITES + 1
    remaining = len(list(tmp_path.iterdir()))
    assert session.cache_bytes <= cap, (
        f"{written} writes left the cache at "
        f"{session.cache_bytes} > {cap}; the amortised sweep never ran"
    )
    assert remaining < baseline + 16 + written, (
        "not one file was evicted inside the amortisation window"
    )


def test_a_write_that_blows_the_slack_sweeps_at_once(tmp_path, monkeypatch):
    cap = 64 * _KB
    monkeypatch.setattr(S, "SESSION_CACHE_MAX_BYTES", cap)
    monkeypatch.setattr(S, "_EVICT_SLACK_BYTES", 16 * _KB)
    monkeypatch.setattr(S, "_writes_since_evict", 0)
    session = _session(tmp_path)
    _fill(session, files=16, size=8 * _KB)

    # 40 KB over the cap is past a 16 KB slack: this ONE write must not wait for
    # the window, or a cache of 11 MB fragments could grow by 30 of them.
    S._write_cache(session, "https://cdn.example/big.ts", b"x" * (40 * _KB))

    assert session.cache_bytes <= cap, (
        "a write past the slack budget did not sweep: the cap bounds disk, "
        "not just latency"
    )
