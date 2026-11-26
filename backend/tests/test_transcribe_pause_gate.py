"""Owner switch: pause TRANSCRIPTION only (Settings > Danger Zone).

Owner order 2026-11-24, verbatim: *"como assim vod sem wave? o transcricao tu ta
contando tambem historico de chat, que e super barato de conseguir e que nao
depende de modelos locais?"* The switch stops ASR models and ffmpeg media work;
chat backfill, warm passes and prefetch keep running because chat is the only
source of the UI heat waves.

These arms drive the REAL gates. `user_activity.transcribe_paused()` is never
stubbed: its state comes from the real setter or from a real settings.json in a
temp app-data dir. Claim arms use the real `_claim_next_job` against a scratch
archive DB; leaf stubs only mark "this leg ran", never replace the gate.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import user_activity  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_switch():
    user_activity.reset_for_tests()
    yield
    user_activity.reset_for_tests()


@pytest.fixture
def scratch_db(monkeypatch, tmp_path):
    """Fresh archive DB per test; the real claim resolves the real file."""
    from services import archive_db

    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    archive_db._conn = None
    archive_db._schema_ready = False


def _claim_as_worker():
    """The worker's one claim decision with a free ASR lane and chat slot.

    `_worker_claim_mode` is the real production helper `_refill()` calls; it
    reads the real switch. Passing `clamped=False` is the unpaused-capacity
    case, so a paused arm can ONLY pass by taking the network-only path.
    """
    from services.archive_transcribe import _claim_next_job, _worker_claim_mode

    may_claim, network_only = _worker_claim_mode(
        clamped=False, chat_has_room=True, asr_has_room=True
    )
    assert may_claim is True
    return _claim_next_job(network_only=network_only)


def _record(calls, name):
    def _stub(*args, **kwargs):  # noqa: ARG001 - leaf marker
        calls.append(name)

    return _stub


def test_paused_transcribe_only_job_is_not_claimed(scratch_db):
    """Paused + a transcribe row in the queue => no claim, row stays queued."""
    from services import archive_db

    user_activity.set_transcribe_paused(True)
    assert user_activity.transcribe_paused() is True
    archive_db.enqueue_job("pause-t1", "transcribe", "twitch", "pause-v1")

    assert _claim_as_worker() is None
    row = archive_db.get_job("pause-t1")
    assert row is not None and row["status"] == "queued"


def test_paused_chat_job_is_claimed(scratch_db):
    """Paused + a chat row => the chat job IS claimed (UI heat keeps flowing)."""
    from services import archive_db

    user_activity.set_transcribe_paused(True)
    archive_db.enqueue_job("pause-c1", "chat", "twitch", "pause-v1")

    claimed = _claim_as_worker()
    assert claimed is not None
    assert claimed["id"] == "pause-c1"
    assert claimed["kind"] == "chat"
    row = archive_db.get_job("pause-c1")
    assert row is not None and row["status"] == "running"


def test_resume_restores_the_transcribe_claim(scratch_db):
    """A job queued while paused runs once the owner resumes transcription."""
    from services import archive_db

    user_activity.set_transcribe_paused(True)
    archive_db.enqueue_job("pause-r1", "transcribe", "twitch", "pause-v1")
    assert _claim_as_worker() is None

    user_activity.set_transcribe_paused(False)
    assert user_activity.transcribe_paused() is False
    claimed = _claim_as_worker()
    assert claimed is not None and claimed["id"] == "pause-r1"


def test_paused_with_no_chat_slot_claims_nothing():
    """The clamp path stays bounded: no chat slot means no claim at all."""
    from services.archive_transcribe import _worker_claim_mode

    user_activity.set_transcribe_paused(True)
    assert _worker_claim_mode(
        clamped=False, chat_has_room=False, asr_has_room=True
    ) == (False, False)


def test_persisted_switch_reaches_a_reader_that_never_called_the_setter(monkeypatch):
    """A fresh process starts with `_transcribe_paused = None`: only the file answers."""
    from services import settings

    path = settings._get_appdata_dir() / "settings.json"
    monkeypatch.setattr(user_activity, "_transcribe_paused", None)
    monkeypatch.setattr(user_activity, "_pause_file_state", None)
    stamp = [time.time() + 10]

    def _write(payload):
        path.write_text(json.dumps(payload), encoding="utf-8")
        stamp[0] += 10  # force a distinct mtime: the cache is mtime-keyed
        os.utime(path, (stamp[0], stamp[0]))

    _write({"transcribe_paused": False})
    assert user_activity.transcribe_paused() is False
    _write({"transcribe_paused": True})
    assert user_activity.transcribe_paused() is True
    # A detached child may still read a file the settings loader has not
    # migrated yet — the old key is the migration reader, not the live switch.
    _write({"background_paused": True})
    assert user_activity.transcribe_paused() is True
    _write({})
    assert user_activity.transcribe_paused() is False  # absent is not paused


def test_settings_loader_migrates_legacy_pause_key_once(monkeypatch):
    """The real loader adopts `background_paused` and drops it from the file."""
    from services import settings

    path = settings._get_appdata_dir() / "settings.json"
    path.write_text(
        json.dumps({"background_paused": True, "video_encoder": "auto"}),
        encoding="utf-8",
    )

    mgr = settings.SettingsManager()
    assert mgr._settings.transcribe_paused is True
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["transcribe_paused"] is True
    assert "background_paused" not in payload

    before = path.read_text(encoding="utf-8")
    second = settings.SettingsManager()
    assert second._settings.transcribe_paused is True
    assert path.read_text(encoding="utf-8") == before  # idempotent rewrite

    monkeypatch.setattr(user_activity, "_transcribe_paused", None)
    monkeypatch.setattr(user_activity, "_pause_file_state", None)
    assert user_activity.transcribe_paused() is True


def test_settings_loader_survives_a_half_written_file():
    """A truncated JSON file must neither crash the loader nor be rewritten."""
    from services import settings

    path = settings._get_appdata_dir() / "settings.json"
    broken = '{"transcribe_paused":'
    path.write_text(broken, encoding="utf-8")

    mgr = settings.SettingsManager()
    assert mgr._settings.transcribe_paused is False
    assert path.read_text(encoding="utf-8") == broken


def test_scheduler_keeps_chat_legs_and_skips_only_transcription(monkeypatch):
    """`_run_pass` runs every chat/metadata leg while the switch is on."""
    from services import archive_scheduler
    from services import instant_preview, prefetch_cache

    user_activity.set_transcribe_paused(True)
    calls = []
    monkeypatch.setattr(archive_scheduler, "_channels", lambda: [{"id": "ch"}])
    monkeypatch.setattr(archive_scheduler, "_ordered_channels", lambda ch: ch)
    monkeypatch.setattr(archive_scheduler, "_owner_took_over", lambda stage: False)
    monkeypatch.setattr(archive_scheduler, "_own_written_bytes", lambda: 0.0)
    monkeypatch.setattr(archive_scheduler, "_pace_own_writes", lambda stage: None)
    monkeypatch.setattr(
        archive_scheduler.archive_db, "expire_channel_priorities", lambda: None
    )
    monkeypatch.setattr(archive_scheduler.archive_db, "dedupe_view", lambda: {})
    monkeypatch.setattr(instant_preview, "refresh_async", _record(calls, "refresh"))
    monkeypatch.setattr(prefetch_cache, "kick_prefetch_pass", _record(calls, "prefetch"))
    for name in (
        "_ingest_twitch",
        "_ingest_kick",
        "_ingest_youtube",
        "_backfill_twitch_chat",
        "_backfill_youtube_chat",
        "_backfill_original_titles",
        "_enqueue_transcriptions",
    ):
        monkeypatch.setattr(archive_scheduler, name, _record(calls, name))

    archive_scheduler._run_pass()

    assert "_backfill_twitch_chat" in calls
    assert "_backfill_youtube_chat" in calls
    assert "_backfill_original_titles" in calls
    assert "refresh" in calls and "prefetch" in calls
    assert "_enqueue_transcriptions" not in calls


def test_owner_takeover_ignores_the_transcription_switch(monkeypatch):
    """The pass-level activity gate no longer answers for the switch."""
    from services import archive_scheduler

    user_activity.set_transcribe_paused(True)
    monkeypatch.setattr(user_activity, "user_is_active", lambda: False)
    assert archive_scheduler._owner_took_over("ingest") is False
    assert archive_scheduler._owner_took_over("chat backfill") is False


def _boom_when_acquired():
    class _Lock:
        def acquire(self, blocking=False):  # noqa: ARG002
            raise AssertionError("paused warm pass took the pass lock")

    return _Lock()


def test_warm_pass_reaches_its_lock_while_paused(monkeypatch):
    """No `{"paused": True}` shortcut: a warm pass still starts."""
    from services.preview import warm_refresher

    monkeypatch.setattr(warm_refresher, "_pass_lock", _boom_when_acquired())
    user_activity.set_transcribe_paused(True)
    with pytest.raises(AssertionError, match="paused warm pass took the pass lock"):
        warm_refresher.run_pass()


def test_background_daemon_spawns_a_worker_while_paused(monkeypatch):
    """A chat job needs a worker; the daemon's only gates are queue + liveness."""
    from services import archive_db, hidden_spawn
    import background_server

    user_activity.set_transcribe_paused(True)
    monkeypatch.setattr(archive_db, "has_pending_jobs", lambda: True)
    monkeypatch.setattr(archive_db, "worker_live", lambda **kw: False)
    monkeypatch.setattr(hidden_spawn, "mutex_exists", lambda name: False)
    spawned = []
    monkeypatch.setattr(hidden_spawn, "Popen", lambda *a, **kw: spawned.append(a[0]))

    background_server._maybe_spawn_worker()

    assert spawned, "paused daemon did not spawn a worker for chat jobs"
    assert "worker_server.py" in str(spawned[0][1])


def test_worker_supervisor_spawns_a_child_while_paused(tmp_path, monkeypatch):
    """The supervisor keeps booting children; the child's claim picks chat."""
    from services import system_pressure
    import worker_server

    class _Stopped(Exception):
        pass

    class _Capture:
        def __init__(self):
            self.lines = []

        def write(self, text):
            self.lines.append(text)

        def flush(self):
            pass

        def close(self):
            pass

    user_activity.set_transcribe_paused(True)
    monkeypatch.setattr(worker_server, "LOG_DIR", tmp_path)
    monkeypatch.setattr(worker_server, "_singleton_mutex_held", lambda: False)
    monkeypatch.setattr(worker_server, "worker_live_cheap", lambda **kw: False)
    monkeypatch.setattr(worker_server, "_live_consumer_present", lambda: False)
    monkeypatch.setattr(worker_server, "_await_pressure_clear", lambda *a, **kw: None)
    monkeypatch.setattr(system_pressure, "pressure_disabled", lambda: True)
    monkeypatch.setattr(worker_server, "_queue_has_open_rows", lambda: True)
    capture = _Capture()
    monkeypatch.setattr(worker_server, "open_rotating", lambda *a, **kw: capture)

    spawned = []

    def _spawn(cmd, **kwargs):  # noqa: ARG001 - leaf capture, not the gate
        spawned.append(cmd)
        raise _Stopped  # stop the real loop after the real spawn decision

    monkeypatch.setattr(worker_server.hidden_spawn, "Popen", _spawn)
    with pytest.raises(_Stopped):
        worker_server.main()

    assert spawned, "paused supervisor did not spawn a child"
    assert all("--once" not in str(part) for part in spawned[0]), (
        f"the supervisor must keep ONE resident child, not spawn per pass: {spawned[0]}"
    )
    assert "--poll-interval" in " ".join(str(part) for part in spawned[0])
    assert "PAUSED by the owner" not in "".join(capture.lines)
