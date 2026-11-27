"""The forbidden-plugin probe must never cache a verdict it did not measure.

MEASURED 2026-11-27 (Law06): `_forbidden_plugin_present()` caught any failure of
`from yt_dlp.plugins import directories` and assigned
`_YTDLP_FORBIDDEN_PLUGIN_CACHED = False` before returning. That cached a CLEAN
bill of health for the life of the process, so `assert_ytdlp_safe()` could
never refuse on this path again — a probe that could not run reported the most
convenient answer instead of refusing.

The probe has exactly three honest outcomes: a marker was found (True, cached),
a complete walk found none (False, cached), or the walk could not finish
(False, NOT cached — the next call re-probes).
"""

from __future__ import annotations

import pathlib
import sys

import pytest

from services import ytdlp_guard


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    """Every arm starts from "never probed" and leaves the module as it found it."""
    monkeypatch.setattr(ytdlp_guard, "_YTDLP_FORBIDDEN_PLUGIN_CACHED", None)


def _roots(monkeypatch, value):
    """Point the probe at `value`, or make the import itself fail when it is an exception."""
    if isinstance(value, Exception):
        def _raise(*_a, **_k):
            raise value

        monkeypatch.setattr("yt_dlp.plugins.directories", _raise)
        return
    monkeypatch.setattr("yt_dlp.plugins.directories", lambda: value)


def test_a_probe_that_cannot_run_caches_nothing(monkeypatch, tmp_path):
    # sys.modules[...] = None makes the `from yt_dlp.plugins import ...` line
    # raise ImportError inside the function under test. The patch is scoped to
    # this block so the re-probe below sees a working import.
    with pytest.MonkeyPatch.context() as broken:
        broken.setitem(sys.modules, "yt_dlp.plugins", None)
        assert ytdlp_guard._forbidden_plugin_present() is False
    assert ytdlp_guard._YTDLP_FORBIDDEN_PLUGIN_CACHED is None, (
        "an unavailable probe must not be remembered as a clean verdict — "
        "that is how assert_ytdlp_safe() stops being able to refuse")

    # Second call re-probes instead of replaying the failed first one.
    poisoned = tmp_path / "getpot_wpc"
    poisoned.mkdir()
    _roots(monkeypatch, [str(tmp_path)])
    assert ytdlp_guard._forbidden_plugin_present() is True


def test_a_planted_marker_is_found_and_cached(monkeypatch, tmp_path):
    (tmp_path / "getpot_wpc").mkdir()
    _roots(monkeypatch, [str(tmp_path)])

    assert ytdlp_guard._forbidden_plugin_present() is True
    assert ytdlp_guard._YTDLP_FORBIDDEN_PLUGIN_CACHED is True


def test_a_complete_clean_walk_is_cached(monkeypatch, tmp_path):
    (tmp_path / "harmless-plugin").mkdir()
    _roots(monkeypatch, [str(tmp_path)])

    assert ytdlp_guard._forbidden_plugin_present() is False
    assert ytdlp_guard._YTDLP_FORBIDDEN_PLUGIN_CACHED is False, (
        "a walk that finished and found nothing IS a verdict and may be cached")


def test_an_unreadable_root_defers_the_verdict(monkeypatch, tmp_path):
    _roots(monkeypatch, [str(tmp_path)])

    def _refuse(_self):
        raise OSError("simulated unreadable plugin root")

    monkeypatch.setattr(pathlib.Path, "iterdir", _refuse)

    assert ytdlp_guard._forbidden_plugin_present() is False
    assert ytdlp_guard._YTDLP_FORBIDDEN_PLUGIN_CACHED is None, (
        "one unreadable root is not proof the others are clean")
