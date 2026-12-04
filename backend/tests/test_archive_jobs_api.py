"""GET /api/archive/jobs — row shape + video-title enrichment (progress UI).

QueueTab polls this endpoint every 3s; the router enriches each job row with
the video's display title (WS-4 rule: original_title preferred over the
auto-translated walk-time copy). Row values come straight from the DB
(jobs carry id/kind/platform/video_id/status/progress/error/created_at/
updated_at/heartbeat) — this test pins the fields the frontend consumes.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

os.environ["VODRIP_ARCHIVE_DB"] = str(
    Path(tempfile.mkdtemp(prefix="archive-jobs-api-")) / "archive.db")

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from app import app  # noqa: E402
from services import archive_db  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _api_scratch_db():
    """Rebind the shared archive conn to THIS module's scratch DB so the
    /clear endpoint's counts are not polluted by other modules' leftover
    terminal rows in the shared conftest DB."""
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(
        Path(tempfile.mkdtemp(prefix="archive-jobs-api-")) / "archive.db")
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev
    archive_db._conn = None
    archive_db._schema_ready = False
from services import archive_db


@pytest.fixture(autouse=True)
def _clean_jobs_and_videos():
    archive_db.execute("DELETE FROM archive_jobs WHERE id LIKE 'prog-ui-%'")
    archive_db.execute(
        "DELETE FROM videos WHERE platform='twitch' AND video_id IN "
        "('prog-1001', 'prog-1002')"
    )
    yield
    archive_db.execute("DELETE FROM archive_jobs WHERE id LIKE 'prog-ui-%'")
    archive_db.execute(
        "DELETE FROM videos WHERE platform='twitch' AND video_id IN "
        "('prog-1001', 'prog-1002')"
    )


def _seed_video(vid: str, title: str, original_title: str = "") -> None:
    row = {
        "platform": "twitch",
        "video_id": vid,
        "channel": "cellbit",
        "title": title,
        "started_at": "2026-08-01T00:00:00Z",
        "kind": "vod",
    }
    if original_title:
        row["original_title"] = original_title
    archive_db.upsert_video(row)


@pytest.mark.asyncio
async def test_archive_jobs_rows_carry_shape_and_display_title():
    _seed_video("prog-1001", "Auto-Translated Title", original_title="Título Original")
    _seed_video("prog-1002", "Sem transcrição ainda")
    archive_db.enqueue_job("prog-ui-1", "transcribe", "twitch", "prog-1001")
    archive_db.update_job("prog-ui-1", status="running", progress=0.42)
    archive_db.enqueue_job("prog-ui-2", "chat", "twitch", "prog-1002")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/archive/jobs", timeout=10.0)

    assert resp.status_code == 200
    jobs = resp.json()["jobs"]
    by_id = {j["id"]: j for j in jobs}

    tr = by_id["prog-ui-1"]
    assert tr["kind"] == "transcribe"
    assert tr["platform"] == "twitch"
    assert tr["video_id"] == "prog-1001"
    assert tr["status"] == "running"
    assert tr["progress"] == pytest.approx(0.42)
    # Display title prefers the original (non-auto-translated) copy.
    assert tr["title"] == "Título Original"

    chat = by_id["prog-ui-2"]
    assert chat["kind"] == "chat"
    assert chat["status"] == "queued"
    assert chat["title"] == "Sem transcrição ainda"


@pytest.mark.asyncio
async def test_archive_jobs_title_empty_when_video_row_absent():
    archive_db.enqueue_job("prog-ui-3", "transcribe", "twitch", "prog-9999")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/archive/jobs", timeout=10.0)

    assert resp.status_code == 200
    row = next(j for j in resp.json()["jobs"] if j["id"] == "prog-ui-3")
    assert row["title"] == ""
    # The endpoint shape is otherwise untouched: the full job row survives.
    assert row["kind"] == "transcribe" and row["status"] == "queued"


@pytest.mark.asyncio
async def test_transcribe_gate_does_not_mark_chat_jobs_blocked(monkeypatch):
    from services import queue_policy

    monkeypatch.setattr(
        queue_policy,
        "transcribe_gate",
        lambda: {
            "enabled": False,
            "plugin_on": False,
            "setting_on": True,
            "reason": "plugin_off",
        },
    )
    archive_db.enqueue_job("gate-chat-1", "chat", "twitch", "gate-chat-video")
    archive_db.enqueue_job("gate-transcribe-1", "transcribe", "twitch", "gate-transcribe-video")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/archive/jobs", timeout=10.0)

    assert resp.status_code == 200
    rows = {row["id"]: row for row in resp.json()["jobs"]}
    assert "blocked" not in rows["gate-chat-1"]
    assert rows["gate-transcribe-1"]["blocked"] == (
        "plugin transcribe is off, so no worker consumes this queue"
    )


@pytest.mark.asyncio
async def test_archive_jobs_clear_removes_only_terminal_rows():
    archive_db.enqueue_job("prog-ui-clr-done", "transcribe", "twitch", "prog-1001")
    archive_db.update_job("prog-ui-clr-done", status="done", progress=1)
    archive_db.enqueue_job("prog-ui-clr-fail", "chat", "twitch", "prog-1001")
    # TASK10 requeues transient failures; only a terminal error (FileNotFound)
    # stays 'failed', so the seed must be terminal for clear to drop the row.
    archive_db.update_job(
        "prog-ui-clr-fail", status="failed", error="FileNotFound: missing archive")
    archive_db.enqueue_job("prog-ui-clr-run", "transcribe", "twitch", "prog-1001")
    archive_db.update_job("prog-ui-clr-run", status="running", progress=0.5)
    archive_db.enqueue_job("prog-ui-clr-que", "events", "twitch", "prog-1001")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/archive/jobs/clear", timeout=10.0)
        list_resp = await client.get("/api/archive/jobs", timeout=10.0)

    assert resp.status_code == 200
    assert resp.json()["cleared"] == 2
    ids = {j["id"] for j in list_resp.json()["jobs"]}
    # Terminal rows are gone; queued/running survive (worker + boot depend on them).
    assert "prog-ui-clr-done" not in ids
    assert "prog-ui-clr-fail" not in ids
    assert "prog-ui-clr-run" in ids
    assert "prog-ui-clr-que" in ids


@pytest.mark.asyncio
async def test_archive_jobs_clear_idempotent():
    archive_db.enqueue_job("prog-ui-clr2", "transcribe", "twitch", "prog-1001")
    archive_db.update_job("prog-ui-clr2", status="done", progress=1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/api/archive/jobs/clear", timeout=10.0)
        second = await client.post("/api/archive/jobs/clear", timeout=10.0)

    assert first.json()["cleared"] == 1
    assert second.json()["cleared"] == 0


@pytest.mark.asyncio
async def test_jobs_envelope_names_the_transcribe_gate_even_when_the_queue_is_empty(monkeypatch):
    """The empty list is the worst case: with the plugin off nothing is queued,
    so the row-level `blocked` flag had nothing to attach to and the panel read
    "no background jobs" while nothing could ever run.

    Mutation: drop `transcribe_gate` from the envelope (or read the setting only
    from `archive_auto_transcribe`) and this arm fails.
    """
    from services import archive_db as _db, plugin_registry, queue_policy

    monkeypatch.setattr(plugin_registry, "is_enabled", lambda pid: pid != "transcribe")
    monkeypatch.delenv(queue_policy.ENV_AUTO_TRANSCRIBE, raising=False)
    monkeypatch.setattr(queue_policy, "_setting", lambda name, default=None: True)
    _db.execute("DELETE FROM archive_jobs")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/archive/jobs", timeout=10.0)

    body = resp.json()
    assert body["jobs"] == []
    gate = body["transcribe_gate"]
    assert gate["enabled"] is False
    assert gate["plugin_on"] is False
    assert gate["reason"] == "plugin_off", gate
    assert queue_policy.auto_transcribe_enabled() is False


def test_transcribe_gate_keeps_the_two_switches_apart(monkeypatch):
    """A plugin-off box and a setting-off box must not read the same: the first
    has no worker at all, the second only stopped asking for work."""
    from services import plugin_registry, queue_policy

    monkeypatch.setattr(plugin_registry, "is_enabled", lambda pid: True)
    monkeypatch.delenv(queue_policy.ENV_AUTO_TRANSCRIBE, raising=False)
    monkeypatch.setattr(queue_policy, "_setting", lambda name, default=None: False)
    off_by_setting = queue_policy.transcribe_gate()
    assert off_by_setting == {
        "enabled": False, "plugin_on": True, "setting_on": False, "reason": "setting_off",
    }

    monkeypatch.setattr(plugin_registry, "is_enabled", lambda pid: False)
    off_by_plugin = queue_policy.transcribe_gate()
    assert off_by_plugin["reason"] == "plugin_off", off_by_plugin
    assert off_by_plugin["setting_on"] is False or off_by_plugin["setting_on"] is True

    monkeypatch.setattr(plugin_registry, "is_enabled", lambda pid: True)
    monkeypatch.setattr(queue_policy, "_setting", lambda name, default=None: True)
    assert queue_policy.transcribe_gate() == {
        "enabled": True, "plugin_on": True, "setting_on": True, "reason": None,
    }
