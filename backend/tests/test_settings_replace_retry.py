"""The settings replace must be PATIENT, and it must still give up.

Both directions, because each one alone is a false green: a retry that never gives up wedges a save, and a retry
that gives up in 0.5 s is what produced `PermissionError: [WinError 5] 'settings_*.tmp' -> 'settings.json'` in
the 2026-11-26 preview warm storm (26 rows in api-seat.log.1, 55 in background.log.3).
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from services import settings as settings_mod


def test_replace_retries_a_transient_sharing_violation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "a.tmp"
    dst = tmp_path / "settings.json"
    src.write_text("{}", encoding="utf-8")
    real_replace = settings_mod.os.replace
    calls = {"n": 0}

    def flaky(a, b):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise PermissionError(13, "sharing violation")
        return real_replace(a, b)

    monkeypatch.setattr(settings_mod.os, "replace", flaky)
    settings_mod._replace_with_retry(str(src), dst)
    assert calls["n"] == 4
    assert dst.exists(), "the replace never landed"


def test_replace_gives_up_at_the_declared_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "b.tmp"
    dst = tmp_path / "settings.json"
    src.write_text("{}", encoding="utf-8")
    calls = {"n": 0}

    def never(a, b):
        calls["n"] += 1
        raise PermissionError(13, "still held")

    monkeypatch.setattr(settings_mod.os, "replace", never)
    started = time.monotonic()
    with pytest.raises(PermissionError):
        settings_mod._replace_with_retry(str(src), dst)
    elapsed = time.monotonic() - started
    assert calls["n"] > 1, "no retry was attempted"
    assert elapsed >= settings_mod._SETTINGS_REPLACE_RETRY_SEC * 0.9, elapsed
    assert elapsed < settings_mod._SETTINGS_REPLACE_RETRY_SEC + 1.0, elapsed


def test_lock_patience_outlasts_a_short_critical_section() -> None:
    # A cooperating writer's critical section is a read + a replace of this file; 2 s was the old deadline and it
    # is what let saves run unserialised. The number is the contract, so it is asserted rather than described.
    assert settings_mod._SETTINGS_LOCK_TIMEOUT_SEC >= 10.0
