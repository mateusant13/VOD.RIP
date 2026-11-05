"""A process that lost its listener must die, not linger holding the DB.

Captured 2026-10-20 from this box's dev log, after an accept failure:

    OSError: [WinError 64] The specified network name is no longer available
    ERROR asyncio: Accept failed on a socket
    socket: <asyncio.TransportSocket fd=1992 ... laddr=('127.0.0.1', 7897)>

`uvicorn.run()` never returned, so the process stayed alive at 367 MB with the
archive DB open and nothing listening. The healthy instance then hit
`database is locked` on its first write, its health check failed, and it was
restarted into the same wall - two `run.py` processes, one a zombie.

`_start_listener_watchdog` closes that hole: three consecutive missed probes
after a startup grace period means this process serves nothing, so it exits and
lets the supervisor start a clean one.

**What "missed" means changed on 2026-10-23, and these tests changed with it.**
The probe used to be a bare `socket.create_connection`, so a socket that accepts
and never answers counted as healthy. That is exactly the state the dev API was
in for hours: connect in 0.7 ms, zero bytes back, uvicorn logging nothing, main
thread frozen in `connection_made -> get_local_addr -> getsockname`. The kernel
completes the handshake from the listen backlog, so the watchdog could not fire
while the owner's backend was dead. A bare listening socket is therefore no
longer a valid "healthy" fixture - `_MiniHttpServer` answers like the real thing,
and `test_a_listener_that_accepts_but_never_answers_is_a_strike` pins the state
that used to be invisible.
"""
from __future__ import annotations

import socket
import threading
import time

import run


def _dead_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _listen_only_port() -> tuple[int, socket.socket]:
    """Accepts from the kernel backlog and reads nothing - the deaf state."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    return sock.getsockname()[1], sock


class _MiniHttpServer:
    """A listener that really answers HTTP, on an ephemeral port."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            with conn:
                try:
                    conn.settimeout(0.5)
                    conn.recv(1024)
                    conn.sendall(
                        b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n"
                        b"Connection: close\r\n\r\nok"
                    )
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def _owned() -> threading.Event:
    """The event run.py sets once ITS OWN uvicorn is serving the socket.

    Required since 2026-11-01: the watchdog refuses to arm (and refuses to
    strike) before this is set, so a probe answered by a sibling on the port can
    never make a fresh boot count someone else's refusals.
    """
    event = threading.Event()
    event.set()
    return event


def _live_port() -> tuple[int, _MiniHttpServer]:
    server = _MiniHttpServer()
    return server.port, server


def _fast_watchdog(monkeypatch) -> threading.Event:
    exited = threading.Event()

    def _exit(code: int) -> None:  # stands in for os._exit
        exited.set()
        # Stop the watchdog loop: the real os._exit never returns, and a stub
        # that returns would have it strike again forever, racing pytest's
        # capture streams during shutdown.
        raise SystemExit(code)

    monkeypatch.setattr(run, "_WATCHDOG_GRACE_SEC", 0.0)
    monkeypatch.setattr(run, "_WATCHDOG_INTERVAL_SEC", 0.02)
    monkeypatch.setattr(run, "_WATCHDOG_STRIKES", 2)
    # A deaf probe must not cost the real 2 s budget per strike inside a test.
    monkeypatch.setattr(run, "_WATCHDOG_PROBE_TIMEOUT_SEC", 0.25)
    monkeypatch.setattr(run.os, "_exit", _exit)
    return exited


def test_it_exits_when_the_listener_disappears(monkeypatch):
    """The zombie case: it answered, then the accept loop died."""
    exited = _fast_watchdog(monkeypatch)
    port, sock = _live_port()

    run._start_listener_watchdog("127.0.0.1", port, _owned())
    # Give it a few 20 ms intervals to arm against the live listener.
    time.sleep(0.2)
    assert not exited.is_set(), "a healthy listener must never trigger an exit"
    sock.close()

    assert exited.wait(5.0), (
        "the watchdog did not exit a process that lost its listener - that is "
        "the zombie that wedges the archive DB"
    )


def test_it_never_fires_before_the_listener_has_ever_answered(monkeypatch):
    """A slow cold boot must not be mistaken for a dead process.

    The watchdog arms on the first successful probe on purpose: a boot on this
    box (archive open + WAL checkpoint) outlives any fixed grace period, and
    counting boot seconds as strikes would kill a healthy process and produce a
    restart loop that looks exactly like the bug this guard prevents.
    """
    exited = _fast_watchdog(monkeypatch)

    run._start_listener_watchdog("127.0.0.1", _dead_port(), _owned())

    assert not exited.wait(0.5)


def test_an_unowned_listener_never_arms_the_watchdog(monkeypatch):
    """The 2026-11-01 defect: a sibling's listener must arm, and strike, nobody.

    Measured in tmp/vodrip-devall-api.log: a fresh boot logged
    "listener watchdog: strike 1/3 verdict=refused loop_beat=0->0" 80 ms after
    "Waiting for application startup" - the probe was talking to the sibling
    that still held :7897, and this process counted those refusals as its own.
    `owned` is the fix: it is set only when OUR uvicorn is serving the socket
    run.py bound, so before that the watchdog must neither arm on a listener
    that answers nor strike when one disappears.
    """
    exited = _fast_watchdog(monkeypatch)
    port, sock = _live_port()
    not_owned = threading.Event()
    try:
        run._start_listener_watchdog("127.0.0.1", port, not_owned)
        assert not exited.wait(0.3), (
            "a listener this process does not own must never arm the watchdog"
        )
        # And once it disappears, the miss is still not ours to count.
        sock.close()
        assert not exited.wait(0.5), (
            "an unowned listener's disappearance must never strike this process"
        )
    finally:
        sock.close()


def test_it_stays_alive_while_the_listener_answers(monkeypatch):
    exited = _fast_watchdog(monkeypatch)
    port, sock = _live_port()
    try:
        run._start_listener_watchdog("127.0.0.1", port, _owned())
        assert not exited.wait(0.5), "a healthy listener must never trigger an exit"
    finally:
        sock.close()


def test_the_kill_switch_is_honoured(monkeypatch):
    exited = _fast_watchdog(monkeypatch)
    monkeypatch.setenv("VODRIP_NO_LISTENER_WATCHDOG", "1")

    run._start_listener_watchdog("127.0.0.1", _dead_port(), _owned())

    assert not exited.wait(0.5)


def test_probe_accepts_a_listener_that_answers(monkeypatch):
    monkeypatch.setattr(run, "_WATCHDOG_PROBE_TIMEOUT_SEC", 0.5)
    port, server = _live_port()
    try:
        assert run._probe_listener("127.0.0.1", port) is True
    finally:
        server.close()


def test_probe_rejects_a_listener_that_accepts_but_never_answers(monkeypatch):
    """The 2026-10-23 hang, as a unit.

    Measured on this box's dev API: a bare connect succeeded in 0.7 ms, the
    request was written, ZERO bytes came back for 15 s, uvicorn logged no
    request at all, and two py-spy dumps 3 s apart showed the main thread frozen
    inside `connection_made -> get_local_addr -> getsockname`. A connect-only
    probe called that process healthy for hours while every client timed out.
    If the probe ever goes back to `socket.create_connection` alone, this test
    fails - which is the point.
    """
    monkeypatch.setattr(run, "_WATCHDOG_PROBE_TIMEOUT_SEC", 0.25)
    port, sock = _listen_only_port()
    try:
        assert run._probe_listener("127.0.0.1", port) is False
    finally:
        sock.close()


def test_probe_rejects_a_port_nothing_listens_on(monkeypatch):
    monkeypatch.setattr(run, "_WATCHDOG_PROBE_TIMEOUT_SEC", 0.25)
    assert run._probe_listener("127.0.0.1", _dead_port()) is False
