"""The tool locators run ONCE per process, and a miss is re-probed.

MEASURED 2026-11-16 on the API (pid 57212): an 8 s py-spy sample caught three
stacks inside `shutil.which` from `_find_js_runtime`/`_find_ffmpeg`, reached once
per preview download from `_build_ydl_opts`. The process paid 20 379 file ops/s
at 286 B/op — a PATH walk plus ffmpeg's WinGet `rglob`, per preview.
"""
import time
from unittest.mock import patch

from services import ytdlp_ffmpeg as F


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
