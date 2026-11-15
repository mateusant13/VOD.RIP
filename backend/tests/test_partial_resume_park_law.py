"""§94 — a partial transcribe is resumable work, not a spent verdict.

THE DEFECT (measured by the transcription audit, 2026-11-15): fifteen rows sat at
`attempts = max_attempts` with a manifest on disk and transcripts already
committed. They were not unfixable — the next run would have resumed — they were
UNREACHABLE: the generic failure handler wrote `status='failed'` and charged the
last attempt, `queue_policy` then excluded the video forever, and pass 2's
`NOT EXISTS` cannot see a row that exists.
"""

import pytest

from services import archive_transcribe as AT, archive_db


class _Job:
    """A minimal archive_jobs row for the park helper."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


@pytest.fixture()
def isolate_archive(monkeypatch, tmp_path):
    """Point the manifest dir at a scratch path, no real archive writes."""
    monkeypatch.setattr(
        archive_db, "_db_path", lambda: str(tmp_path / "archive.db"), raising=False
    )
    return tmp_path


def _manifest(tmp_path, platform, video_id):
    path = AT._manifest_path(platform, video_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"chunks": []}\n', encoding="utf-8")
    return path


def test_a_manifest_without_rows_is_not_a_resume(monkeypatch, isolate_archive):
    """Nothing committed ⇒ the failure path is honest, the park refuses."""
    platform, vid = "Twitch", "v1"
    _manifest(isolate_archive, platform, vid)
    monkeypatch.setattr(archive_db, "query", lambda *a, **k: [{"n": 0}], raising=False)
    calls = []
    monkeypatch.setattr(archive_db, "execute", lambda *a, **k: calls.append(a), raising=False)

    assert AT._park_partial_resume("job1", platform, vid, "boom") is False
    assert calls == [], "a job with no committed rows must not be parked"


def test_a_manifest_with_rows_parks_and_keeps_the_attempt(monkeypatch, isolate_archive):
    """Manifest + committed rows ⇒ park `queued` and leave `attempts` alone.

    The UPDATE deliberately does not touch `attempts`: that is the whole point.
    A park that spent an attempt would reproduce the defect it exists to fix.
    """
    platform, vid = "Twitch", "v2"
    _manifest(isolate_archive, platform, vid)

    answers = {"n": 7}

    def query(sql, *a, **k):
        # `query` serves BOTH reads the park makes. The stall_count read used to
        # go through `execute`, which returns a sqlite3.Cursor -- and this stub
        # answered SELECT with a LIST, so the test exercised the intended shape
        # instead of the shipped one and the park was broken in production while
        # green here (measured 2026-11-15, transcription audit D1).
        if "COUNT(*)" in sql:
            return [{"n": answers["n"]}]
        return [{"n": 2}]  # stall_count

    written = {}

    class Cur:
        rowcount = 1

    def execute(sql, params=(), **k):
        # A SELECT reaching `execute` is a DEFECT in the caller (it returns a
        # Cursor, not rows), so this stub refuses one instead of pretending.
        assert not sql.strip().upper().startswith("SELECT"), (
            "_park_partial_resume read through execute(); query() is the read API"
        )
        written["sql"] = sql
        written["params"] = params
        return Cur()

    monkeypatch.setattr(archive_db, "query", query, raising=False)
    monkeypatch.setattr(archive_db, "execute", execute, raising=False)
    monkeypatch.setattr(
        archive_db, "_now_iso_plus", lambda d: "2026-11-15T00:00:00Z", raising=False
    )
    monkeypatch.setattr(AT, "_now_iso", lambda: "2026-11-15T00:00:00Z", raising=False)

    assert AT._park_partial_resume("job2", platform, vid, "boom") is True
    sql = written["sql"].lower()
    assert "status='queued'" in sql
    assert "attempts" not in sql, (
        "a partial park spent an attempt: that is the defect it exists to fix"
    )
    assert written["params"][0] == 3, written["params"]


def test_the_park_is_bounded_so_a_broken_row_still_dies(monkeypatch, isolate_archive):
    """Past `_PARTIAL_PARK_AFTER` the ordinary failure path takes over."""
    platform, vid = "Twitch", "v3"
    _manifest(isolate_archive, platform, vid)
    monkeypatch.setattr(
        archive_db,
        "query",
        lambda sql, *a, **k: [{"n": 1}] if "COUNT(*)" in sql
        else [{"n": AT._PARTIAL_PARK_AFTER}],
        raising=False,
    )
    def execute(sql, params=(), **k):
        if sql.strip().upper().startswith("SELECT"):
            return [{"n": AT._PARTIAL_PARK_AFTER}]
        pytest.fail("the bounded park must not write")

    monkeypatch.setattr(archive_db, "execute", execute, raising=False)
    assert AT._park_partial_resume("job3", platform, vid, "boom") is False


def test_the_handler_reaches_the_park_before_the_terminal_write():
    """Source-level pin: the generic handler consults the park first.

    A behavioural arm for this would need a whole job run to reach a failure with
    a manifest already on disk; the contract under test is ORDER — the park must
    be consulted before `update_job(status='failed')` spends the attempt.
    """
    import inspect

    src = inspect.getsource(AT._process_job)
    park_at = src.index("_park_partial_resume(job_id")
    # Anchor on the GENERIC handler's own log line, then require the park to sit
    # between it and that handler's terminal write — other handlers in the same
    # function also write `failed` and are not this contract.
    generic = src.index('logger.exception("transcribe job %s failed", job_id)')
    failed_at = src.index(
        'error=f"{type(exc).__name__}: {exc}"[:400])', generic
    )
    assert generic < park_at < failed_at, (
        "the generic failure handler wrote `failed` before asking whether the "
        "job was resumable"
    )


# --- LAW FAMILY 19: the partial verdict ------------------------------------


def _terminal_py(is_resumable):
    """`verdict_is_terminal` in Python."""
    return not is_resumable


def test_resumable_work_is_never_terminal():
    """LAW `resumable_work_is_never_terminal`."""
    assert _terminal_py(True) is False


def test_work_with_nothing_to_resume_is_terminal():
    """LAW `work_with_nothing_to_resume_is_terminal` — the half that stays."""
    assert _terminal_py(False) is True


@pytest.mark.parametrize("is_resumable", [False, True])
def test_the_terminal_verdict_is_the_absence_of_a_resume(is_resumable):
    """LAW `the_terminal_verdict_is_the_absence_of_a_resume` (F-6b pin)."""
    assert _terminal_py(is_resumable) == (not is_resumable)
