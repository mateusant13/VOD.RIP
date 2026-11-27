"""The listener watchdog must not kill a busy but healthy server.

Measured twice on this box:
  * 2026-10-27 19:18:18 — three 12 s silent probes exited a process that had
    answered a playlist 23 s earlier while its keeper thread logged every 5 s.
    Every open preview session was torn down and the browser polled dead ids.
  * 2026-11-26 — a synchronous boot warm (followed by a sqlite lock / a big
    query) froze the loop for >15 s; the beat stopped, three 5 s strikes fired
    and `os._exit(1)` turned a transient stall into a full outage.

The arbiter now is the socket THIS process bound, not the beat: a miss with
our socket still open is a stall (logged loudly, never a strike); a miss with
the socket gone is a dead listener and still strikes to the exit.
"""

from __future__ import annotations

import ast
import pathlib
import socket
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _load_run_module():
    """Import backend/run.py by path — it is a launcher, not a package module."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("vodrip_run_under_test", BACKEND / "run.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


run = _load_run_module()

ALIVE = True
GONE = False


def test_an_answer_resets_the_strikes():
    # Any status line is an answer; the watchdog must never be the thing that
    # decides the app is dead for returning the wrong code.
    assert run._next_strikes(run._PROBE_ANSWER, ALIVE, 2) == 0
    assert run._next_strikes(run._PROBE_ANSWER, GONE, 2) == 0


def test_a_stalled_loop_with_a_live_socket_never_strikes():
    """The 2026-11-26 kill, pinned: this fails on the old beat-only policy."""
    for verdict in (run._PROBE_SILENT, run._PROBE_REFUSED):
        for strikes in (0, 1, 2):
            assert run._next_strikes(verdict, ALIVE, strikes) == 0


def test_a_dead_listener_still_strikes_to_the_exit():
    """The honest direction: no socket, no answer => the zombie case."""
    assert run._next_strikes(run._PROBE_REFUSED, GONE, 0) == 1
    assert run._next_strikes(run._PROBE_SILENT, GONE, 1) == 2
    assert run._next_strikes(run._PROBE_SILENT, GONE, 2) == run._WATCHDOG_STRIKES


def test_a_live_loop_with_a_silent_accept_path_strikes():
    """The wedge of 2026-11-26, pinned: socket bound, loop turning, no answer.

    `OSError: [WinError 64] ... finish_accept` closes asyncio's accept pipe and
    asyncio logs `Accept failed on a socket`. `netstat` keeps showing LISTENING,
    the loop keeps beating in `_poll`, and every request hangs in the backlog -
    /api/health went unanswered for minutes twice in one day while the socket
    looked healthy. A moving beat means the loop is NOT the blocker, so this
    state must strike; a frozen beat is a stall and must never strike.
    """
    for verdict in (run._PROBE_SILENT, run._PROBE_REFUSED):
        assert run._next_strikes(verdict, ALIVE, 0, beat_moved=True) == 1
        assert run._next_strikes(verdict, ALIVE, 2, beat_moved=True) == run._WATCHDOG_STRIKES
        assert run._next_strikes(verdict, ALIVE, 2, beat_moved=False) == 0




def test_the_old_beat_only_policy_would_have_killed_this_stall():
    """Falsifier oracle: the retired rule strikes the exact inputs above.

    Old `run.py::_next_strikes` counted a silent probe with a frozen beat as a
    miss, so the third one reached `_WATCHDOG_STRIKES` and called `os._exit`.
    The new rule returns 0 for the same stall while our socket is alive.
    """
    def _old_next_strikes(verdict, beat_before, beat_after, strikes):
        if verdict == run._PROBE_ANSWER:
            return 0
        if beat_after > beat_before:
            return 0
        if verdict in (run._PROBE_REFUSED, run._PROBE_SILENT):
            return strikes + 1
        return 0

    assert _old_next_strikes(run._PROBE_SILENT, 7, 7, 2) == run._WATCHDOG_STRIKES
    assert run._next_strikes(run._PROBE_SILENT, ALIVE, 2) == 0

def test_the_watch_loop_reads_the_socket_and_logs_the_beat():
    """Source-level: the ruling input comes from OUR socket, not from a guess."""
    src = (BACKEND / "run.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    watch = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_watch":
            watch = node
    assert watch is not None, "no _watch function in run.py"
    body = ast.get_source_segment(src, watch) or ""
    assert "_next_strikes" in body, "the watch loop does not rule with _next_strikes"
    assert "_listener_socket_alive(listener)" in body, "the watch loop never checks the socket"
    assert body.index("beat_before") < body.index("_probe_listener_detail") < body.index("beat_after"), (
        "the beat must still be sampled across the probe for the stall log"
    )


def test_the_socket_liveness_check_uses_the_real_socket():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    try:
        assert run._listener_socket_alive(sock) is True
    finally:
        sock.close()
    assert run._listener_socket_alive(sock) is False
    assert run._listener_socket_alive(None) is False


@pytest.mark.parametrize("verdict", ["_PROBE_ANSWER", "_PROBE_REFUSED", "_PROBE_SILENT"])
def test_every_verdict_has_a_defined_ruling(verdict):
    # No verdict may fall through to some implicit default.
    value = getattr(run, verdict)
    for listener_alive in (ALIVE, GONE):
        out = run._next_strikes(value, listener_alive, 0)
        assert isinstance(out, int) and out >= 0


def test_the_accept_failure_line_ends_the_process_immediately(monkeypatch):
    """`Accept failed on a socket` is a dead accept path, not a stall.

    Nothing in this process can accept again once asyncio closes that pipe, and
    the socket stays bound so the port looks healthy. The instant exit is what
    turns a wedged-but-alive server into a supervised restart.
    """
    exits: list[int] = []
    monkeypatch.setattr(run.os, "_exit", lambda code: exits.append(code))
    monkeypatch.setattr(run.logging, "shutdown", lambda: None)

    run._install_accept_failure_exit()
    handlers = [
        h for h in run.logging.getLogger("asyncio").handlers
        if type(h).__name__ == "_AcceptFailureExit"
    ]
    assert handlers, "handler not installed on the asyncio logger"
    handler = handlers[-1]

    handler.emit(run.logging.LogRecord("asyncio", 40, __file__, 1, "some other error", None, None))
    assert exits == [], "a non-accept error must never end the process"

    handler.emit(
        run.logging.LogRecord("asyncio", 40, __file__, 1, "Accept failed on a socket", None, None)
    )
    assert exits == [1]

    # Idempotent: a second boot must not stack handlers and double-exit.
    run._install_accept_failure_exit()
    again = [
        h for h in run.logging.getLogger("asyncio").handlers
        if type(h).__name__ == "_AcceptFailureExit"
    ]
    assert len(again) == 1

def test_fourth_state_a_responsive_loop_beside_a_silent_socket_strikes():
    """MEASURED 2026-11-26: an HOUR of accepted-but-silent connections with the loop
    idle in `_poll`. The beat is frozen there too, so `beat_moved` alone cannot tell it
    from a sweep holding the loop thread -- and the two demand opposite verdicts:
    a callback the loop RAN PROVES nothing is blocking it, so the accept path is gone
    and the process must exit; a callback the loop could not start proves it is busy.
    """
    wedged = run._next_strikes(
        run._PROBE_SILENT, ALIVE, 0, beat_moved=False, loop_responsive=True
    )
    assert wedged == 1, wedged
    assert (
        run._next_strikes(run._PROBE_SILENT, ALIVE, 2, beat_moved=False, loop_responsive=True)
        == run._WATCHDOG_STRIKES
    )
    busy = run._next_strikes(
        run._PROBE_SILENT, ALIVE, 2, beat_moved=False, loop_responsive=False
    )
    assert busy == 0, busy


def test_responsive_measures_an_idle_loop_and_a_blocked_one():
    """The instrument behind the fourth state, both directions, on real loops."""
    import asyncio
    import threading
    import time

    from services import loop_beat

    assert loop_beat.responsive(0.05) is False, "no loop ever beat: not responsive"

    def _drive(blocking: bool, ready: threading.Event):
        async def _main():
            loop_beat.beat()
            ready.set()
            if blocking:
                time.sleep(0.8)  # exactly the sweep shape: sync work ON the loop thread
            for _ in range(200):
                await asyncio.sleep(0.01)

        asyncio.run(_main())

    ready = threading.Event()
    threading.Thread(target=_drive, args=(True, ready), daemon=True).start()
    assert ready.wait(2.0), "the blocking loop never started"
    start = time.monotonic()
    assert loop_beat.responsive(0.2) is False, "a blocked loop must not read as responsive"
    assert time.monotonic() - start >= 0.15, "the ask must actually wait its budget"

    time.sleep(0.9)  # the blocker finished; the loop is idle again on the same handle
    assert loop_beat.responsive(1.0) is True, "an idle loop must read as responsive"

