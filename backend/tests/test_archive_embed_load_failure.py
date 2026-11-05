"""The embedder's failure to load must be AUDIBLE.

MEASURED 2026-11-01 on this box: `G:\\VOD.RIP-models\\embed-models\\e5-small-int8`
did not exist, `/api/archive/search?semantic=true` answered 200 with lexical
hits, and the API log carried no line about it — semantic search had been
degraded for the whole life of the feature with nothing saying so. A failure
that changes what the search CAN do is not a debug detail.

Contract fixed here:
  * a missing model returns None (never raises — semantic is optional),
  * exactly ONE warning per process carries the reason and the directory,
  * a later call does not repeat it (the load is re-attempted, so without the
    latch every request would log).
"""
from __future__ import annotations

import logging

from services import archive_embed


def _fresh_state():
    archive_embed._loaded = None
    archive_embed._warned_load_failure = False


def test_a_missing_model_is_reported_once_with_the_directory(tmp_path, monkeypatch, caplog):
    _fresh_state()
    monkeypatch.setattr(archive_embed, "_cache_dir", lambda: tmp_path)
    with caplog.at_level(logging.WARNING, logger="services.archive_embed"):
        first = archive_embed._load()
        second = archive_embed._load()

    assert first is None and second is None, "a missing model degrades, never raises"
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1, f"exactly one warning, got {[r.getMessage() for r in warnings]}"
    msg = warnings[0].getMessage()
    assert "DEGRADED to lexical" in msg
    assert archive_embed.MODEL_ID in msg
    assert str(tmp_path) in msg, "the warning must name the directory to fill"


def test_the_warning_is_re_armed_by_a_process_restart(tmp_path, monkeypatch, caplog):
    """The latch is per process, not per failure class: a fresh process (the
    state a restart produces) must warn again, otherwise a restart after
    installing a broken model stays silent forever."""
    _fresh_state()
    monkeypatch.setattr(archive_embed, "_cache_dir", lambda: tmp_path)
    with caplog.at_level(logging.WARNING, logger="services.archive_embed"):
        archive_embed._load()
    _fresh_state()  # what a new interpreter looks like
    with caplog.at_level(logging.WARNING, logger="services.archive_embed"):
        archive_embed._load()
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2
