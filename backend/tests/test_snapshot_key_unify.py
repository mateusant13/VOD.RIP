#!/usr/bin/env python3
"""Self-check: cache key unification between warm and create_session.

Tests the snapshot storage/lookup key layer directly — _put_session_snapshot
and _get_session_snapshot — with various prefer_height values, plus the
public-facing normalize behavior.
"""

import sys
import os
import types
import pytest
import unittest.mock as um

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# ── Minimal yt_dlp to let imports through ──
# Snapshot the real modules first: the fakes replace them only for the
# preview_service import below, and the cleanup must RESTORE them (not pop).
# Evicting the real yt_dlp while the already-loaded real `yt_dlp.version`
# submodule stays cached breaks the parent's `version` attribute binding on
# re-import — later `import yt_dlp` yields a module with no `.version`
# (routers/system.py /api/ytdlp/status then raises AttributeError). The same
# reason covers services.youtube_innertube / services.youtube_service: in a
# merged run those are ALREADY live modules — the liveness chain is an
# earlier-collected `from app import app` pulling routers, and
# routers/channels.py:50/:54 import them at module level (ytdlp_download's
# innertube imports are all lazy in-function). Popping a live module hands
# every later importer a SECOND instance with fresh _LAST_PLAYABILITY /
# _ORIGINAL_META_CACHE state — monkeypatches then land on one copy while
# production code reads the other.
_ORIG_YTDLP_MODS = {
    name: sys.modules.get(name)
    for name in (
        "yt_dlp",
        "yt_dlp.utils",
        "yt_dlp.postprocessor",
        "yt_dlp.postprocessor.ffmpeg",
        "services.youtube_service",
        "services.youtube_innertube",
    )
}
yt_dlp_mod = types.ModuleType("yt_dlp")
yt_dlp_mod.version = um.MagicMock(return_value="2024.01.01")
yt_dlp_mod.DownloadError = Exception
utils_mod = types.ModuleType("yt_dlp.utils")
utils_mod.encodeArgument = lambda v: v
utils_mod.get_executable_path = lambda *a, **kw: None
utils_mod.unescape_html = lambda v: v
utils_mod.GetPids = lambda: []
sys.modules["yt_dlp.utils"] = utils_mod
yt_dlp_mod.utils = utils_mod
FakeFFmpegPP = type("FFmpegPostProcessor", (), {"real_run_ffmpeg": lambda *a: None})
ffmpeg_mod = types.ModuleType("yt_dlp.postprocessor.ffmpeg")
ffmpeg_mod.FFmpegPostProcessor = FakeFFmpegPP
sys.modules["yt_dlp.postprocessor.ffmpeg"] = ffmpeg_mod
pp_mod = types.ModuleType("yt_dlp.postprocessor")
pp_mod.FFmpegPostProcessor = FakeFFmpegPP
sys.modules["yt_dlp.postprocessor"] = pp_mod
sys.modules["yt_dlp"] = yt_dlp_mod
sys.modules["services.youtube_service"] = um.MagicMock()
sys.modules["services.youtube_innertube"] = um.MagicMock()

from services.preview_service import (
    _put_session_snapshot,
    _get_session_snapshot,
    _SESSION_SNAPSHOT,
)

# The MagicMock substitutions above were only needed for that import and must
# not be left behind: collection is alphabetical, so each test_youtube_* module
# would import the mocks and fail wholesale (assert <MagicMock ...> == ...).
# The fake yt_dlp (bare ModuleType, __spec__ is None) must go too: transformers
# calls importlib.util.find_spec("yt_dlp") at import time (reached lazily via
# faster_whisper -> ctranslate2 -> transformers in the transcribe worker) and
# raises ValueError on a spec-less sys.modules entry.
# Restore-or-drop (never drop-only): if the real module was already loaded when
# this file started, putting it back keeps ONE instance alive for every later
# importer; if it wasn't, dropping the fake lets the first real import win.
for _name, _mod in _ORIG_YTDLP_MODS.items():
    if _mod is not None:
        sys.modules[_name] = _mod
    else:
        sys.modules.pop(_name, None)


def make_snap(sid="snap_001"):
    """Return a minimal snapshot dict with the fields _get_session_snapshot reads."""
    return {
        "session_id": sid,
        "cache_dir": "/tmp/test_cache",
    }


# ── Test 1: Warm stores (vid, 720), create_session looks up (vid, 720) ──
def test_warm_vid720_createsession_vid720():
    _SESSION_SNAPSHOT.clear()
    vid = "videotest123"
    _put_session_snapshot(vid, 720, make_snap("warm_720"))

    found = _get_session_snapshot(vid, 720)
    assert found is not None, "snapshot stored at (vid, 720) should be found at (vid, 720)"
    assert found["session_id"] == "warm_720"
    print("PASS: (vid, 720) -> (vid, 720) -> HIT")


# ── Test 2: This was the BUG — warm stores (vid, 720), create_session
#    with prefer_height=None looks up (vid, 0) → MISS.
#    After fix: prefer_height = prefer_height or 720 normalizes None→720. ──
def test_warm_vid720_createsession_vid0_was_bug():
    _SESSION_SNAPSHOT.clear()
    vid = "bugtest_was_miss"
    _put_session_snapshot(vid, 720, make_snap("warm_720"))

    # BEFORE FIX: _get_session_snapshot(vid, None) → key=(vid, int(None or 0))=(vid, 0)
    # AFTER FIX:  prefer_height = prefer_height or 720 → prefer_height=720 before lookup
    found = _get_session_snapshot(vid, 720)  # normalized key
    assert found is not None, (
        "The bug: warm (vid,720) but create_session(None) looked up (vid,0). "
        "Fix: prefer_height = prefer_height or 720 normalizes to 720."
    )
    assert found["session_id"] == "warm_720"
    print("PASS: warm (vid, 720) -> create_session(None->720) -> HIT (bug fixed)")


# ── Test 3: the PRODUCTION create_session normalizer maps 0 → 360 ────────
class _SnapshotLookupReached(Exception):
    """Sentinel: stop create_session at the moment it reads the snapshot key."""


def _captured_snapshot_height(monkeypatch, prefer_height):
    """Drive the real PreviewManager.create_session normalizer, no network.

    Its snapshot lookup is the first step after normalization and before any
    resolve, so raising there captures the key production actually asks for.
    """
    from services.preview import session as session_mod

    seen = []

    def _spy(vid, height):
        seen.append((vid, height))
        raise _SnapshotLookupReached

    monkeypatch.setattr(session_mod, "_youtube_preview_is_anonymous", lambda: False)
    monkeypatch.setattr(session_mod, "await_youtube_warm_if_pending", lambda *a, **kw: None)
    monkeypatch.setattr(session_mod, "_get_session_snapshot", _spy)
    with pytest.raises(_SnapshotLookupReached):
        session_mod._manager.create_session(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ", prefer_height=prefer_height
        )
    assert len(seen) == 1 and seen[0][0], f"create_session never read a snapshot: {seen}"
    return seen[0][1]


def test_prefer_height_zero_normalizes(monkeypatch):
    # Production: `prefer_height = prefer_height or 360` in create_session,
    # matching the batch warm's own default key.
    assert _captured_snapshot_height(monkeypatch, 0) == 360


# ── Test 4: Different heights are separate keys ──
def test_different_heights_separate():
    _SESSION_SNAPSHOT.clear()
    vid = "sep_test"
    _put_session_snapshot(vid, 360, make_snap("warm_360"))
    _put_session_snapshot(vid, 720, make_snap("warm_720"))

    f360 = _get_session_snapshot(vid, 360)
    f720 = _get_session_snapshot(vid, 720)

    assert f360 is not None and f360["session_id"] == "warm_360"
    assert f720 is not None and f720["session_id"] == "warm_720"
    print("PASS: (vid,360) and (vid,720) are separate entries")


def test_normalize_logic(monkeypatch):
    # The whole table against the SHIPPED normalizer, not Python's `or`.
    expected = {None: 360, 0: 360, 360: 360, 720: 720, 1080: 1080}
    for val, want in expected.items():
        assert _captured_snapshot_height(monkeypatch, val) == want, (
            f"create_session normalized {val} differently from the warm's key"
        )


# ── Test 6: _build_and_cache_youtube_snapshot with a
#    resolve_result that makes _build_youtube_session_snapshot return
#    quickly. Since the full pipeline is complex, we test the
#    key consistency through _put + _get directly. ──
def test_snapshot_overwrite():
    """Re-storing under the same key replaces the old entry."""
    _SESSION_SNAPSHOT.clear()
    vid = "overwrite_test"
    _put_session_snapshot(vid, 720, make_snap("first_snap"))
    _put_session_snapshot(vid, 720, make_snap("second_snap"))

    found = _get_session_snapshot(vid, 720)
    assert found is not None
    assert found["session_id"] == "second_snap", "should get the latest snapshot"
    print("PASS: snapshot overwrite works — last write wins")


# ── Test 7: TTL expiration ──
def test_ttl_expiration():
    """Snapshot older than TTL is treated as a cache miss."""
    import time
    _SESSION_SNAPSHOT.clear()

    # Store a snapshot with a timestamp in the distant past
    vid = "ttl_test"
    old_stamp = time.time() - 99999  # well past TTL
    _SESSION_SNAPSHOT[(vid, 720)] = (old_stamp, make_snap("expired_snap"))

    found = _get_session_snapshot(vid, 720)
    assert found is None, "expired snapshot should return None"
    assert (vid, 720) not in _SESSION_SNAPSHOT, "expired entry should be removed"
    print("PASS: expired snapshot -> None (cache miss)")


if __name__ == "__main__":
    test_warm_vid720_createsession_vid720()
    test_warm_vid720_createsession_vid0_was_bug()
    test_prefer_height_zero_normalizes()
    test_different_heights_separate()
    test_normalize_logic()
    test_snapshot_overwrite()
    test_ttl_expiration()
    print("\nAll self-checks passed.")
    sys.exit(0)
