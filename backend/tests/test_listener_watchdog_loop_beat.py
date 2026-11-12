"""The listener watchdog must not kill a LIVE server that is merely starved.

Measured 2026-10-27 19:18:18 (owner-visible): three consecutive 12 s silent
probes made `run.py` exit a process that had answered a playlist in 453 ms
twenty-three seconds earlier, while its keeper thread logged on the dot every
5 s. The restart tore down every open preview session; the browser kept polling
the dead session ids, got `404 Unknown preview resource`, and every YouTube /
Twitch / Kick preview then loaded forever.

So the watchdog now rules on two facts instead of one: the probe verdict AND
whether the event loop's own beat moved while the probe waited. These tests pin
both halves — silence with a beating loop must never strike, and a refused
connection (a real zombie) must still strike as before.
"""

from __future__ import annotations

import ast
import pathlib
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _load_run_module():
    """Import backend/run.py by path — it is a launcher, not a package module."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("vodrip_run_under_test", BACKEND / "run.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


run = _load_run_module()


def test_an_answer_resets_the_strikes():
    # Any status line is an answer; the watchdog must never be the thing that
    # decides the app is dead for returning the wrong code.
    assert run._next_strikes(run._PROBE_ANSWER, 10, 10, 2) == 0
    assert run._next_strikes(run._PROBE_ANSWER, 10, 11, 2) == 0


def test_a_refused_connection_counts_only_when_the_loop_is_frozen():
    # No listener AND no loop progress: a real zombie, strikes as before.
    assert run._next_strikes(run._PROBE_REFUSED, 10, 10, 0) == 1
    assert run._next_strikes(run._PROBE_REFUSED, 10, 10, 1) == 2
    assert run._next_strikes(run._PROBE_REFUSED, 10, 10, 2) == run._WATCHDOG_STRIKES


def test_a_refused_connection_with_a_beating_loop_is_not_a_strike():
    """The 19:59:50 kill, pinned.

    Measured 2026-10-27: the watchdog exited a process 10 s after it answered
    `/api/extension/status` with 200, and after ~36 s of probes — during which
    requests were being served. On Windows a refused connect also happens while
    the server is up (full accept backlog / transient RST), so the socket shape
    cannot be the arbiter. Only a frozen loop beat may count a miss.
    """
    assert run._next_strikes(run._PROBE_REFUSED, 10, 11, 0) == 0
    # And it RESETS: a beating loop clears the strikes accumulated before it.
    assert run._next_strikes(run._PROBE_REFUSED, 10, 11, 2) == 0
    assert run._next_strikes(run._PROBE_SILENT, 10, 11, 2) == 0


def test_silence_with_a_beating_loop_is_never_a_strike():
    """THE 2026-10-27 KILL, pinned.

    The connection was accepted and no status line came back inside the budget,
    but the loop ticked while we waited: it is late, not gone. Killing it is what
    destroyed the owner's sessions, so this must hold even when the previous
    probes were already strikes.
    """
    assert run._next_strikes(run._PROBE_SILENT, 100, 112, 0) == 0
    assert run._next_strikes(run._PROBE_SILENT, 100, 101, 2) == 0


def test_silence_with_a_frozen_loop_does_count():
    # Accepted but nothing answered and the loop never moved: the zombie the
    # watchdog exists for.
    assert run._next_strikes(run._PROBE_SILENT, 100, 100, 0) == 1
    assert run._next_strikes(run._PROBE_SILENT, 100, 100, 1) == 2
    assert run._next_strikes(run._PROBE_SILENT, 100, 100, 2) == run._WATCHDOG_STRIKES


def test_the_watch_loop_actually_reads_the_beat():
    """Source-level: the ruling inputs must come from the loop, not be invented.

    A pure function is only load-bearing if the loop calls it with a beat taken
    across the probe. This asserts the call site inside `_start_listener_watchdog`
    reads `_loop_beat.snapshot()` before AND after `_probe_listener_detail`.
    """
    src = (BACKEND / "run.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    watch = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_watch":
            watch = node
    assert watch is not None, "no _watch function in run.py"
    body = ast.get_source_segment(src, watch) or ""
    assert "_next_strikes" in body, "the watch loop does not rule with _next_strikes"
    assert body.index("beat_before") < body.index("_probe_listener_detail") < body.index("beat_after"), (
        "the beat must be sampled before and after the probe"
    )


@pytest.mark.parametrize("verdict", ["_PROBE_ANSWER", "_PROBE_REFUSED", "_PROBE_SILENT"])
def test_every_verdict_has_a_defined_ruling(verdict):
    # No verdict may fall through to some implicit default.
    value = getattr(run, verdict)
    out = run._next_strikes(value, 5, 6, 0)
    assert isinstance(out, int) and out >= 0
