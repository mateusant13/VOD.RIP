"""The tool locators run ONCE per process, and a miss is re-probed.

MEASURED 2026-11-16 on the API (pid 57212): an 8 s py-spy sample caught three
stacks inside `shutil.which` from `_find_js_runtime`/`_find_ffmpeg`, reached once
per preview download from `_build_ydl_opts`. The process paid 20 379 file ops/s
at 286 B/op — a PATH walk plus ffmpeg's WinGet `rglob`, per preview.
"""
import logging
from pathlib import Path
import time
from unittest.mock import patch

from services import ytdlp_ffmpeg as F

WINGET_WALK_CAP = 4096  # the declared ceiling, pinned here so a change is a deliberate edit


def setup_function(_fn=None):
    F._RUNTIME_CACHE.clear()
    F._RUNTIME_MISS_AT.clear()


def teardown_function(_fn=None):
    # The cache is process-global by design; a fake path left behind here would
    # leak into every later test that asks for ffmpeg (measured: a fake
    # `C:\ffmpeg\bin` broke an unrelated settings test with
    # `'NoneType' object is not subscriptable`).
    F._RUNTIME_CACHE.clear()
    F._RUNTIME_MISS_AT.clear()


def test_ffmpeg_is_located_once_across_many_calls():
    calls = {"n": 0}

    def fake_probe():
        calls["n"] += 1
        return r"C:\ffmpeg\bin"

    with patch.object(F, "_probe_ffmpeg_dir", fake_probe):
        answers = [F._find_ffmpeg() for _ in range(50)]

    assert answers == [r"C:\ffmpeg\bin"] * 50
    assert calls["n"] == 1, f"probed {calls['n']} times for 50 calls"


def test_js_runtime_is_keyed_per_engine():
    calls = []

    def fake_probe(name):
        calls.append(name)
        return f"/usr/bin/{name}"

    with patch.object(F, "_probe_js_runtime", fake_probe):
        assert F._find_js_runtime("node") == "/usr/bin/node"
        assert F._find_js_runtime("deno") == "/usr/bin/deno"
        assert F._find_js_runtime("node") == "/usr/bin/node"

    assert calls == ["node", "deno"], calls


def test_a_miss_is_retried_after_the_ttl_and_a_hit_is_not():
    """The negative arm: a CHANGED filesystem answer must be picked up."""
    state = {"path": None, "n": 0}

    def fake_probe():
        state["n"] += 1
        return state["path"]

    with patch.object(F, "_probe_ffmpeg_dir", fake_probe):
        assert F._find_ffmpeg() is None          # probe 1 -> miss cached
        assert F._find_ffmpeg() is None          # served from the miss cache
        assert state["n"] == 1

        state["path"] = r"C:\ffmpeg\bin"         # the install lands
        # Age the recorded miss instead of sleeping: a frozen clock must not
        # make this arm pass for the wrong reason.
        F._RUNTIME_MISS_AT["ffmpeg"] = time.monotonic() - 3600.0
        assert F._find_ffmpeg() == r"C:\ffmpeg\bin"   # re-probed past the TTL
        assert state["n"] == 2

        F._RUNTIME_CACHE.clear()                 # a hit is NOT re-probed
        assert F._find_ffmpeg() == r"C:\ffmpeg\bin"
        assert state["n"] == 3


def _winget_root(tmp_path: Path) -> Path:
    return tmp_path / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages"


def _deep_filler(root: Path, entries: int) -> None:
    """A deep synthetic tree: six nested dirs per file, all named after `bin`."""
    for i in range(entries):
        parts = [f"lvl{j}_{(i // (64 ** (5 - j))) % 64}" for j in range(6)]
        leaf = root.joinpath(*parts)
        leaf.mkdir(parents=True, exist_ok=True)
        (leaf / f"f{i}.txt").write_bytes(b"")


def _counting_rglob(seen: list[int]):
    real_rglob = Path.rglob

    def counting(self, pattern):
        for entry in real_rglob(self, pattern):
            seen[0] += 1
            yield entry

    return counting


def test_winget_ffmpeg_is_found_when_it_sits_inside_the_walk_cap(tmp_path):
    """The cap must not turn a fast local hit into a miss."""
    root = _winget_root(tmp_path)
    bin_dir = root / "pkg_ffmpeg" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / F._ffmpeg_exe_name()).write_bytes(b"")
    _deep_filler(root / "pkg_ffmpeg" / "zzz_deep", WINGET_WALK_CAP + 64)

    seen = [0]
    with patch.object(Path, "rglob", _counting_rglob(seen)), \
         patch.object(Path, "home", return_value=tmp_path), \
         patch.object(F.shutil, "which", return_value=None):
        found = F._probe_ffmpeg_dir()

    assert found == str(bin_dir), f"found {found!r} instead of the bundled bin"
    assert seen[0] <= WINGET_WALK_CAP, (
        f"walked {seen[0]} entries for a binary inside the first few"
    )
    assert F._WINGET_WALK_MAX_ENTRIES == WINGET_WALK_CAP


def test_winget_walk_stops_at_cap_and_logs_a_truncation(tmp_path, caplog):
    """RED at HEAD: an absent ffmpeg walked the whole WinGet tree, silently."""
    root = _winget_root(tmp_path)
    deep = root / "pkg_ffmpeg" / "zzz_deep"
    _deep_filler(deep, WINGET_WALK_CAP + 128)
    # A binary PAST the cap: if the walk continues, the test sees it and fails.
    late = deep / "lvl0_1" / "lvl1_1" / "lvl2_1" / "lvl3_1" / "lvl4_1" / "lvl5_1"
    late.mkdir(parents=True, exist_ok=True)
    (late / F._ffmpeg_exe_name()).write_bytes(b"")

    seen = [0]
    with caplog.at_level(logging.WARNING, logger=F.logger.name), \
         patch.object(Path, "rglob", _counting_rglob(seen)), \
         patch.object(Path, "home", return_value=tmp_path), \
         patch.object(F.shutil, "which", return_value=None):
        found = F._probe_ffmpeg_dir()

    assert found is None, f"a binary beyond the cap was returned: {found}"
    assert seen[0] == WINGET_WALK_CAP + 1, (
        f"walked {seen[0]} entries; expected the cap ({WINGET_WALK_CAP}) + 1"
    )
    assert any(
        "truncated" in rec.getMessage() and str(WINGET_WALK_CAP) in rec.getMessage()
        for rec in caplog.records
    ), f"no truncation warning with the cap number: {caplog.text}"
