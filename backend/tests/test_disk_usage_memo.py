"""`/api/disk/usage` is a 0.4-1.2 s scandir walk and must be memoized honestly.

MEASURED 2026-11-28 on the owner's resolved `_category_paths()`: ai_models
8.85 GB walked in 726.3 ms and kd_preview 1.71 GB in 440.5 ms, so one Settings
poll cost 406.9-571.9 ms of H: seeks. The Settings panel only needs a roughly
current number, so the route memoizes for `_USAGE_TTL_S` and every cleanup
invalidates it - a stale total right after the owner frees space is the one
staleness nobody accepts.
"""

import pytest

from routers import disk


@pytest.fixture(autouse=True)
def _fresh_memo():
    disk._invalidate_usage()
    yield
    disk._invalidate_usage()


def _counting(monkeypatch, per_path=100):
    calls = {"n": 0}

    def _fake_size(path):
        calls["n"] += 1
        return per_path

    monkeypatch.setattr(disk, "_path_size", _fake_size)
    return calls


def test_inside_the_window_a_second_poll_never_walks(monkeypatch):
    calls = _counting(monkeypatch)
    first = disk.disk_usage()
    walked = calls["n"]
    assert walked == sum(len(p) for p in disk._category_paths().values())

    second = disk.disk_usage()
    assert calls["n"] == walked, "a poll inside the window must not re-walk the trees"
    assert second == first
    assert first["total"] == sum(v for k, v in first.items() if k != "total")
    assert first["total"] == walked * 100


def test_the_memo_hands_out_copies(monkeypatch):
    _counting(monkeypatch)
    first = disk.disk_usage()
    first["ai_models"] = -1
    assert disk.disk_usage()["ai_models"] == 100


def test_a_cleanup_invalidates_the_memo(monkeypatch):
    calls = _counting(monkeypatch)
    disk.disk_usage()
    walked = calls["n"]

    monkeypatch.setattr(disk, "_delete_contents", lambda root: 42)
    monkeypatch.setattr(disk, "_preview_root", lambda: disk.Path("."))
    assert disk.disk_cleanup(disk.CleanupRequest(category="preview_cache")) == {
        "freed_bytes": 42
    }

    disk.disk_usage()
    assert calls["n"] > walked, "the first poll after a cleanup must see the freed bytes"


def test_a_repointed_category_re_walks_without_waiting_for_the_ttl(monkeypatch):
    """RED ARM: a memo keyed on time alone reports the OLD tree's bytes.

    The owner can repoint the AI-models folder or the cache root in Settings;
    the next poll must measure the new paths, not serve the previous total for
    another minute. Measured 2026-11-28: `test_usage_missing_dirs_are_zero`
    caught exactly this (3000 bytes served for a tree that had none).
    """
    calls = _counting(monkeypatch)
    disk.disk_usage()
    walked = calls["n"]
    assert calls["n"] == walked and disk.disk_usage()["ai_models"] == 100

    moved = {"ai_models": [disk.Path("a-folder-that-does-not-exist")]}
    monkeypatch.setattr(
        disk, "_category_paths", lambda: {**{k: [] for k in moved}, **moved}
    )
    second = disk.disk_usage()
    assert calls["n"] > walked, "a changed path set must be re-measured"
    assert second["ai_models"] == 100


def test_an_expired_window_re_walks(monkeypatch):
    calls = _counting(monkeypatch)
    monkeypatch.setattr(disk, "_USAGE_TTL_S", 0.0)
    disk.disk_usage()
    walked = calls["n"]
    disk.disk_usage()
    assert calls["n"] > walked
