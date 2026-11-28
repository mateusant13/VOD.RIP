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


def test_boot_does_not_load_the_embedder(monkeypatch):
    """Boot must not pay the embedder's 463.8 MB before anyone searches.

    MEASURED 2026-11-28 on real `backend/run.py` with an archive that holds
    vectors, BLAS pinned, ZERO requests: health answered 200 at 107.8 MB
    private, and one idle minute later the process was 571.6 MB. With the warm
    gated off the same boot read 123.9 MB.
    """
    calls: list[str] = []
    monkeypatch.setattr(archive_embed, "_load", lambda: calls.append("load"))
    monkeypatch.setattr(
        archive_embed, "start_idle_reaper", lambda: calls.append("reaper")
    )
    monkeypatch.setattr(
        "services.archive_db.query", lambda *a, **k: {"n": 1}
    )

    archive_embed.warmup_if_indexed()

    assert calls == ["reaper"], f"boot must not load the model, got {calls}"


def test_the_reaper_releases_only_after_a_full_idle_window(monkeypatch):
    """`reap_if_idle` is the only thing that gives the 378.1 MB back, and it
    must not take it from a stack that was just used."""
    from services import user_activity

    monkeypatch.setattr(archive_embed, "_loaded", object())
    monkeypatch.setattr(archive_embed, "_last_use", 1000.0)
    monkeypatch.setattr(archive_embed, "_EMBED_IDLE_RELEASE_S", 600.0)
    monkeypatch.setattr(user_activity, "user_is_active", lambda *a: False)
    freed: list[float] = []
    monkeypatch.setattr(
        archive_embed, "release", lambda: (freed.append(378.1), 378.1)[1]
    )

    assert archive_embed.reap_if_idle(now=1000.0 + 599.0) == 0.0, "released too early"
    assert freed == []
    assert archive_embed.reap_if_idle(now=1000.0 + 601.0) == 378.1
    assert freed == [378.1]


def test_the_reaper_leaves_the_stack_alone_while_the_owner_is_active(monkeypatch):
    """A click means the next search is imminent; the 1.5 s reload would be
    charged to the owner for nothing."""
    from services import user_activity

    monkeypatch.setattr(archive_embed, "_loaded", object())
    monkeypatch.setattr(archive_embed, "_last_use", 1000.0)
    monkeypatch.setattr(archive_embed, "_EMBED_IDLE_RELEASE_S", 600.0)
    monkeypatch.setattr(user_activity, "user_is_active", lambda *a: True)
    monkeypatch.setattr(
        archive_embed, "release", lambda: (_ for _ in ()).throw(AssertionError("released"))
    )

    assert archive_embed.reap_if_idle(now=9999.0) == 0.0
    assert archive_embed._last_use == 9999.0, "the window must restart at the sample"
