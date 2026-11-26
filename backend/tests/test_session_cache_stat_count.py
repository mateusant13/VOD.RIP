"""The two cache sweeps reach the filesystem through ONE `os.scandir` pass.

`_enforce_full_mux_cache_budget` used to call `Path.stat()` three times per file
(`glob("*.mp4")` for the size sum, the `Path.stat` sort key, and one more
`Path.stat` per eviction), and `_evict_cache_if_needed` re-walked `iterdir()` +
`Path.stat()` + sort every time its amortisation window fired. Windows hands the
size AND the mtime back from the directory entry `os.scandir` already read —
the same measurement `window_hls._scan_segments` cites (48.7 ms of
`glob` + `Path.stat` against 0.45 ms of one `scandir` over 400 entries, 108x).

These arms patch `pathlib.Path.stat` so that a single use on the sweep path is
a test failure, then check the LRU outcome on real files: the oldest entries go
first and the sweep stops at the ceiling. Nothing here asserts how the code
looks; the patch and the surviving file set are the whole contract.
"""
from __future__ import annotations

import os
import pathlib
import time

from services.preview import session as S

_KB = 1024


def _key(path: pathlib.Path) -> str:
    """Case-folded absolute form WITHOUT touching the filesystem.

    `Path.resolve()` is not usable here: it stats the path itself, so calling it
    from the guard re-entered the guard and died on RecursionError.
    """
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _forbid_stat_on(paths: list[pathlib.Path], monkeypatch) -> list[str]:
    """A `Path.stat()` on any SEEDED file is a failure (scandir entries are free).

    Scoped to the seeded files, not the whole class: pytest's own cache
    provider and `cache_dir.is_dir()` legitimately stat paths of their own, and
    a global patch turned the harness into the red arm instead of the sweep.
    """
    guarded = {_key(p) for p in paths}
    hits: list[str] = []
    real_stat = pathlib.Path.stat

    def _guarded(self, *args, **kwargs):
        key = _key(self)
        if key in guarded:
            hits.append(key)
            raise AssertionError(
                "Path.stat must not be used; scandir entries are free"
            )
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "stat", _guarded)
    return hits


def _seed(directory: pathlib.Path, count: int, size: int) -> list[pathlib.Path]:
    """`count` real files of `size` bytes with strictly increasing mtime/atime."""
    directory.mkdir(parents=True, exist_ok=True)
    base = time.time() - 10_000
    made: list[pathlib.Path] = []
    for i in range(count):
        path = directory / f"file_{i:02d}.mp4"
        path.write_bytes(b"z" * size)
        stamp = base + i * 60.0
        os.utime(path, (stamp, stamp))
        made.append(path)
    return made


def _session(cache_dir: pathlib.Path) -> "S.PreviewSession":
    return S.PreviewSession(
        session_id="statcount01",
        vod_url="https://www.youtube.com/watch?v=x",
        platform="YouTube",
        master_url="",
        entry_url="https://example.com/v.m3u8",
        cache_dir=cache_dir,
        crop_start=0,
        crop_end=25,
    )


def test_full_mux_budget_sweeps_without_a_single_path_stat(tmp_path, monkeypatch):
    cache = tmp_path / "full_mux_cache"
    files = _seed(cache, count=12, size=300 * _KB)
    monkeypatch.setattr(S, "_full_mux_cache_dir", lambda: cache)
    hits = _forbid_stat_on(files, monkeypatch)

    # 12 x 300 KB = 3 600 KB against a 1 MB ceiling: nine oldest files go and
    # the three newest stay (3 686 400 - 9 x 307 200 = 921 600 <= 1 048 576).
    S._enforce_full_mux_cache_budget(max_mb=1)

    assert hits == [], "the mux sweep called Path.stat on a cached file"
    assert sorted(p.name for p in cache.iterdir()) == sorted(
        p.name for p in files[9:]
    ), "LRU did not evict the nine oldest full-mux files"


def test_evict_sweep_uses_scandir_and_decrements_cache_bytes(tmp_path, monkeypatch):
    cache = tmp_path / "session"
    files = _seed(cache, count=12, size=100 * _KB)
    cap = 400 * _KB
    monkeypatch.setattr(S, "SESSION_CACHE_MAX_BYTES", cap)
    monkeypatch.setattr(S, "_EVICT_SLACK_BYTES", 0)  # the modulo is the only gate
    monkeypatch.setattr(S, "_writes_since_evict", 0)
    session = _session(cache)
    # Bookkeeping as `_write_cache` leaves it: every seeded byte counted.
    session.cache_bytes = 12 * 100 * _KB
    hits = _forbid_stat_on(files, monkeypatch)

    S._evict_cache_if_needed(session)

    assert hits == [], "the session sweep called Path.stat on a cached file"
    # LRU by atime: 12 x 100 KB is 1 228 800 B; eight oldest files (819 200 B)
    # take it to exactly the 409 600 B ceiling.
    assert session.cache_bytes == cap
    assert sorted(p.name for p in cache.iterdir()) == sorted(
        p.name for p in files[8:]
    ), "LRU did not evict the eight oldest session-cache files"
