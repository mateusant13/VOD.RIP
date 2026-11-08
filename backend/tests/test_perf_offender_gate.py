"""The performance-offender gate must be able to FAIL.

Two things are asserted, and the second one is the point:

1. the repository is currently clean (every finding is registered with a stated
   bound, and no registry entry is stale);
2. a NEW offender that nobody registered turns the gate RED.

Without (2) the gate is an unfailable check — the exact thing
`agents/instrument-vs-prose` forbids: a guard nothing can trip is prose.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GATE = REPO / "tools" / "perf_offenders.py"

# A violation the rules DO recognise: a spawn with no timeout.
UNREGISTERED_OFFENDER = """import re
import subprocess


def freshly_added():
    subprocess.run(["x"])
"""


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(GATE), *args],
        capture_output=True, text=True, cwd=str(REPO), timeout=600,
    )


def test_selftest_arms_pass():
    done = _run("--selftest")
    assert done.returncode == 0, done.stdout + done.stderr
    # Every rule carries a must-fire and a must-not-fire arm, plus the four
    # registry arms. Parse the numbers instead of pinning a literal that rots
    # the moment a rule is added.
    m = re.search(r"(\d+) rules, (\d+) fixture arms", done.stdout)
    assert m, done.stdout
    rules, arms = int(m.group(1)), int(m.group(2))
    assert rules >= 8, done.stdout
    assert arms == rules * 2 + 4, done.stdout


def test_repository_is_clean():
    done = _run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "UNREGISTERED: 0" in done.stdout
    assert "stale registry entries: 0" in done.stdout


def test_a_new_unregistered_offender_fails_the_gate(tmp_path):
    (tmp_path / "offender.py").write_text(UNREGISTERED_OFFENDER, encoding="utf-8")
    done = _run("--root", str(tmp_path))
    assert done.returncode != 0, "gate passed a spawn with no timeout: " + done.stdout
    assert "UNREGISTERED" in done.stdout


def test_sse_queue_drops_oldest_and_stays_bounded():
    """The download SSE queue must not grow with a stalled viewer.

    Driven through the real producer helper, not a mock: fill the queue to its
    ceiling, push one more, and the OLDEST row must be gone while the newest
    is present and the size stayed at the ceiling.
    """
    import asyncio

    from services import download_manager as dm

    async def scenario():
        q: asyncio.Queue = asyncio.Queue(maxsize=dm.SSE_QUEUE_MAX)
        for i in range(dm.SSE_QUEUE_MAX):
            dm._offer(q, {"type": "progress", "data": i})
        assert q.qsize() == dm.SSE_QUEUE_MAX
        dm._offer(q, {"type": "progress", "data": "newest"})
        assert q.qsize() == dm.SSE_QUEUE_MAX, "a stalled viewer grew the queue"
        rows = [q.get_nowait() for _ in range(q.qsize())]
        assert rows[-1]["data"] == "newest"
        assert rows[0]["data"] == 1, "the oldest row must be the one dropped"

    asyncio.run(scenario())
