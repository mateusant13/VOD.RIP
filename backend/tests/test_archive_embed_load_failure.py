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


def test_the_warm_waits_for_idle_before_reading_148_mb(monkeypatch):
    """The 148.4 MB model read must not land in the boot window.

    MEASURED 2026-11-16 in a cold process: `_load()` = 148.4 MB / 5.33 s, and it
    started the instant the process did — the exact window a watcher tick billed
    this tree for 136.60 MB / 600 581 read ops in two seconds. The same work one
    idle-wait later is free.
    """
    from services import user_activity

    monkeypatch.setattr(archive_embed, "_WARM_DELAY_S", 0.0)
    order: list[str] = []
    monkeypatch.setattr(
        user_activity, "wait_until_idle",
        lambda **kw: (order.append(f"idle:{kw.get('max_wait_s')}"), True)[1],
    )
    monkeypatch.setattr(archive_embed, "_load", lambda: order.append("load"))
    import services.archive_db as adb
    monkeypatch.setattr(adb, "_embed_matrix", lambda: (order.append("matrix"), ([], None, None))[1])

    archive_embed.warm_after_idle()

    assert order == ["idle:300.0", "load", "matrix"], order


def test_the_warm_delay_is_not_a_test_wait():
    """The module constant is what the boot delay reads, so a test can zero it."""
    assert archive_embed._WARM_DELAY_S > 0