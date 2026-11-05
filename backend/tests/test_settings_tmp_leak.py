"""Regression: a settings save whose atomic replace fails must not leak the
written snapshot.

`save()` writes `<dir>/settings_<rand>.tmp` and moves it over `settings.json`.
On Windows the move fails whenever a concurrent reader holds the target open
(PermissionError, WinError 32) — and a save storm retries. The cleanup in the
`finally` only knew the temp path if `os.replace` had SUCCEEDED, so each failed
attempt left a full 4.7 MB settings copy behind:

    measured 2026-11-01 — 15 orphans, 70.4 MB, all written 2026-10-27 12:20-12:28
    in %APPDATA%\\VOD.RIP (one write burst).

The temp path is now bound before the replace, so the leak is closed. The
watched-RED for this test is the pre-fix assignment order: `tmp = tmp_path`
AFTER `os.replace`.

`os.replace` is patched inside a narrow `monkeypatch.context()` and the manager
is pointed at `tmp_path` BEFORE construction, because `settings_module.os` is
the process-wide `os` module: a wide patch would break every sibling test that
saves, and constructing first would write to the real %APPDATA% directory.
"""
from __future__ import annotations

import errno

import pytest

from services import settings as settings_module
from services.settings import SettingsManager


def test_failed_replace_leaves_no_settings_temp(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings_module, "_get_appdata_dir", lambda: tmp_path)
    mgr = SettingsManager()
    assert mgr._settings_file.parent == tmp_path

    def _locked(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "the process cannot access the file")

    with monkeypatch.context() as scoped:
        scoped.setattr(settings_module.os, "replace", _locked)
        with pytest.raises(PermissionError):
            mgr.save(mgr.get())

    leaked = sorted(p.name for p in tmp_path.glob("settings_*.tmp"))
    assert leaked == [], f"failed save leaked {len(leaked)} settings snapshot(s): {leaked}"
