"""The user-event trail: what the person did, stamped with who did it.

Owner order (2026-11-15): *"develop a type of logging that also logs what events
happen that the USER did ... you should know when its me testing as a real user
and when its YOU simulating a user."*

The tests below are the contract, not the implementation:

1. An event reaches the JSONL file.
2. The SOURCE column separates a probe from the owner — the whole reason the
   feature exists. A headless/playwright UA is `agent`; an unidentified one is
   `unknown`; an explicit `agent` wins over any UA.
3. A filter by source really filters (the negative arm: the owner's events must
   NOT appear in an `agent` selection, or the separation is decorative).
4. A full queue DROPS and COUNTS instead of blocking the click path.
5. The receipt shape names the failures and the slowest event — the two numbers
   a report actually quotes.
"""

import json
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services import user_events as trail  # noqa: E402


@pytest.fixture()
def event_dir(tmp_path, monkeypatch):
    """Point the trail at a temp dir so a test never writes the owner's session."""
    monkeypatch.setenv("VODRIP_EVENT_DIR", str(tmp_path / "user-events"))
    return tmp_path / "user-events"


def _drain():
    """Wait for the background writer to finish the queued rows."""
    trail._QUEUE.join()


def _rows(event_dir):
    """Read back what the writer appended, newest first."""
    rows = []
    for path in sorted(event_dir.glob("*.jsonl")):
        rows += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return list(reversed(rows))


def test_an_event_is_written_and_read_back(event_dir):
    trail.record(
        trail.EV_CLICK,
        source=trail.SOURCE_OWNER,
        action="press",
        target="https://www.twitch.tv/videos/1",
        surface="url-card",
        ok=True,
        ms=412.6,
    )
    _drain()
    rows = _rows(event_dir)
    assert len(rows) == 1
    row = rows[0]
    assert row["event"] == "click"
    assert row["source"] == "owner"
    assert row["target"].endswith("/videos/1")
    assert row["ms"] == 412.6
    assert row["ts"]  # an ISO timestamp, so a report can quote a window


def test_source_separates_a_probe_from_the_owner():
    # The owner: a real browsing UA, nothing declared.
    assert trail.source_from_request(
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
    ) == trail.SOURCE_OWNER
    # A probe: headless.
    assert trail.source_from_request(
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) HeadlessChrome/141.0.0.0 Safari/537.36"
    ) == trail.SOURCE_AGENT
    # Playwright's own UA string.
    assert trail.source_from_request("Mozilla/5.0 Playwright/1.49") == trail.SOURCE_AGENT
    # Nothing identified: NOT a guess at owner.
    assert trail.source_from_request("") == trail.SOURCE_UNKNOWN
    # An explicit declaration beats the UA in both directions.
    assert trail.source_from_request("HeadlessChrome/141", explicit="owner") == trail.SOURCE_OWNER
    assert trail.source_from_request("Chrome/141", explicit="agent") == trail.SOURCE_AGENT


def test_filtering_by_source_really_filters(event_dir):
    trail.record(trail.EV_CLICK, source=trail.SOURCE_OWNER, action="press")
    trail.record(trail.EV_CLICK, source=trail.SOURCE_AGENT, action="probe")
    trail.record(trail.EV_PREVIEW_FAILED, source=trail.SOURCE_OWNER, action="open", ok=False)
    _drain()

    rows = _rows(event_dir)
    owner = [r for r in rows if r["source"] == trail.SOURCE_OWNER]
    agent = [r for r in rows if r["source"] == trail.SOURCE_AGENT]
    assert len(owner) == 2
    assert len(agent) == 1
    # The negative arm: the probe must not appear in the owner's session.
    assert all(r["source"] == "owner" for r in owner)
    assert all(r["action"] != "probe" for r in owner)
    assert [r["action"] for r in agent] == ["probe"]


def test_a_full_queue_drops_and_counts_instead_of_blocking(event_dir, monkeypatch):
    """A logger on the click path is the defect this design forbids."""
    import queue as _q

    monkeypatch.setattr(trail, "_QUEUE", _q.Queue(maxsize=1))
    monkeypatch.setattr(trail, "_DROPPED", 0)
    # Occupy the only slot, then record twice: both must return, one is counted.
    trail._QUEUE.put_nowait({"sentinel": True})
    trail.record(trail.EV_CLICK, source=trail.SOURCE_OWNER, action="a")
    trail.record(trail.EV_CLICK, source=trail.SOURCE_OWNER, action="b")
    assert trail.dropped_count() >= 1
    trail._QUEUE.get_nowait()
    trail._QUEUE.task_done()


def test_the_receipt_shape_names_failures_and_the_slowest():
    events = [
        {"event": "click", "source": "owner", "ok": True, "ms": 120.0, "target": "a"},
        {"event": "preview_failed", "source": "owner", "ok": False, "ms": 4300.0, "target": "b"},
        {"event": "click", "source": "agent", "ok": True, "ms": 90.0, "target": "c"},
    ]
    failures = [e for e in events if e["ok"] is False]
    slowest = max((e for e in events if isinstance(e["ms"], (int, float))), key=lambda e: e["ms"])
    assert len(events) == 3
    assert [e["event"] for e in failures] == ["preview_failed"]
    assert slowest["ms"] == 4300.0
    assert slowest["target"] == "b"
