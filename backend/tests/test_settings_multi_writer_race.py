"""Two real writers, one settings.json: the in-process serialization arm.

Card #238 (settings multi-writer race): the storm measurement is
runs/TC-20261027-preview-3s.md:10599-10623 — two writers both read before
either replaced the file, `disk.download_threads` reverted to 8 (writer A had
written 3), and the second `os.replace` failed with WinError 5. report.md:59
closes the OS-lock arm; this file guards the other half: the per-file OS lock
is best-effort (read-only data dir, or a host without a locking primitive), and
when it is unavailable the two manager instances in this process must still be
serialised by ONE lock in the settings module. `_try_os_lock` is neutralised
below so that arm is exercised on every host.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from services import settings as settings_module
from services.settings import SettingsManager


@pytest.fixture
def scratch_writers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Two independent managers sharing one scratch settings.json."""
    monkeypatch.setattr(settings_module, "_get_appdata_dir", lambda: tmp_path)
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    # No OS lock primitive on this host: `_try_os_lock` fails instantly and the
    # deadline is zero, so saves do not spend 15 s proving the lock is unavailable.
    # The in-process lock must hold the read -> merge -> replace section on its own.
    monkeypatch.setattr(settings_module, "_SETTINGS_LOCK_TIMEOUT_SEC", 0.0)
    monkeypatch.setattr(settings_module, "_try_os_lock", lambda _fh: False)
    first, second = SettingsManager(), SettingsManager()
    for mgr in (first, second):
        mgr._ffmpeg_probe_failed = True  # no unpinned probe save
    return first, second


def test_two_writers_keep_both_keys(scratch_writers) -> None:
    """B commits inside A's read -> merge -> replace gap; neither key may vanish."""
    first, second = scratch_writers
    assert first._settings_file == second._settings_file

    a = first.get()
    a.download_threads = 3          # non-default (8)
    b = second.get()
    b.cache_dir = "D:/probe-cache"  # non-default ("")

    real_read = first._read_disk_settings

    def slow_read():
        disk = real_read()
        time.sleep(0.05)            # a slow disk / AV scan, inside A's section
        return disk

    first._read_disk_settings = slow_read
    writer = threading.Thread(target=first.save, args=(a,))
    writer.start()
    time.sleep(0.01)                # land B inside A's gap
    second.save(b)
    writer.join(timeout=10)
    assert not writer.is_alive(), "the settings write lock deadlocked"

    disk = json.loads(first._settings_file.read_text(encoding="utf-8"))
    assert disk["download_threads"] == 3, "writer A's field was reverted"
    assert disk["cache_dir"] == "D:/probe-cache", "writer B's field was reverted"
