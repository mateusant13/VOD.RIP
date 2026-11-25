"""VODRIP_NO_DAEMONS=1 must suppress every boot-time network warm.

MEASURED 2026-11-25: a flag-on uvicorn boot spawned yt-dlp JS challenge
children (bun/deno/node) and ran youtube_live_info probes. The three sources
were the live-transport warm, the yt-warm entry point, and the archive
watchdog's live capture — so the flag is checked in ONE shared gate that
every warm entry point consults before doing network work.
"""
from __future__ import annotations

import inspect
import logging

import app


def test_flag_suppresses_the_warm_entry_point(monkeypatch, caplog):
    """The flag alone decides: warm is suppressed and announced exactly once."""
    monkeypatch.setenv("VODRIP_NO_DAEMONS", "1")
    app._warm_skip_announced = False
    with caplog.at_level(logging.WARNING, logger=app.logger.name):
        assert app._no_daemons_warm_skip() is True
        assert app._no_daemons_warm_skip() is True  # every entry point calls it
    lines = [r.getMessage() for r in caplog.records if "warm skipped" in r.getMessage()]
    assert lines == ["warm skipped (VODRIP_NO_DAEMONS=1): no network warm or background ingest"]


def test_flag_off_leaves_the_warm_path_untouched(monkeypatch, caplog):
    """No flag: the gate is a no-op and emits nothing."""
    monkeypatch.delenv("VODRIP_NO_DAEMONS", raising=False)
    app._warm_skip_announced = False
    with caplog.at_level(logging.WARNING, logger=app.logger.name):
        assert app._no_daemons_warm_skip() is False
    assert [r for r in caplog.records if "warm skipped" in r.getMessage()] == []


def test_every_network_warm_entry_point_consults_the_gate():
    """All seven lifespan launches plus the session warm share the one gate."""
    lifespan = inspect.getsource(app._app_lifespan)
    assert lifespan.count("_no_daemons_warm_skip()") >= 7, (
        "a warm launch escaped the gate — its yt-dlp extract can spawn "
        "node/deno/bun children on a daemon-free boot"
    )
    assert "_no_daemons_warm_skip()" in inspect.getsource(app._warm_youtube_session), (
        "the module-level session warm must consult the same gate"
    )
