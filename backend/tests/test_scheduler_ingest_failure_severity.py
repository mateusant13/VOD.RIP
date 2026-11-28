"""A broken collaborator inside an ingest leg must not read as a channel state.

MEASURED 2026-11-28: `test_scheduler_twitch_snapshot_gate` was green while its
fake had a stale signature - the TypeError was swallowed by `_ingest_twitch`'s
own `except Exception` and logged at `info` beside GQL 429s. A live capture path
can be dead for a day while the log says "channel offline", so the severity is
the observable, and these arms pin it.
"""

import logging
import os
import pathlib
import tempfile

import pytest

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="ingest-severity-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")

from services import archive_db  # noqa: E402  (env must be set first)
from services import archive_scheduler  # noqa: E402
from services import archive_twitch  # noqa: E402


@pytest.fixture
def scratch_db(monkeypatch, tmp_path):
    """Fresh archive DB per test; module connection rebound to tmp path."""
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    archive_db._conn = None
    archive_db._schema_ready = False


def _channel():
    return {"twitchSlug": "cellbit", "platforms": ["twitch"]}


def _ingest_raises(exc):
    def _fake(*args, **kwargs):
        raise exc

    return _fake


def test_a_signature_error_is_logged_as_a_defect(scratch_db, monkeypatch, caplog):
    monkeypatch.setattr(
        archive_twitch, "ingest_channel_vods", _ingest_raises(TypeError("unexpected keyword 'groups'"))
    )
    with caplog.at_level(logging.DEBUG, logger=archive_scheduler.logger.name):
        archive_scheduler._ingest_twitch(_channel())  # must not propagate

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors, "a TypeError from a collaborator must not be logged at info"
    assert errors[0].exc_info is not None, "the defect must carry its traceback"
    assert "code defect" in errors[0].getMessage()
    # The snapshot must NOT be touched: nothing was ingested.
    assert archive_db.channel_snapshot_age_sec("twitch", "cellbit") is None


def test_a_rate_limit_stays_an_ordinary_failure(scratch_db, monkeypatch, caplog):
    monkeypatch.setattr(
        archive_twitch, "ingest_channel_vods", _ingest_raises(RuntimeError("429 Too Many Requests"))
    )
    with caplog.at_level(logging.DEBUG, logger=archive_scheduler.logger.name):
        archive_scheduler._ingest_twitch(_channel())

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, "a 429 is a channel state, not a defect"
    infos = [r for r in caplog.records if "scheduler twitch ingest cellbit failed" in r.getMessage()]
    assert infos and infos[0].levelno == logging.INFO


@pytest.mark.parametrize("exc_type", [TypeError, AttributeError, NameError])
def test_every_defect_class_is_classified(scratch_db, monkeypatch, caplog, exc_type):
    monkeypatch.setattr(
        archive_twitch, "ingest_channel_vods", _ingest_raises(exc_type("boom"))
    )
    with caplog.at_level(logging.DEBUG, logger=archive_scheduler.logger.name):
        archive_scheduler._ingest_twitch(_channel())
    assert any(r.levelno >= logging.ERROR for r in caplog.records), exc_type.__name__
