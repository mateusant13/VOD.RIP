"""The boot station: run.py takes the listener BEFORE the app boots.

MEASURED 2026-11-01 in tmp/vodrip-devall-api.log: "Daemon warm:" 16 times in 70
minutes, "detached supervisor spawned" 34 times, "API won :7897" once. Each of
those boots ran the entire startup - boot maintenance, the 45-channel live warm,
two YouTube sync-warps, the ONNX load, the embed backfill - and only then called
`uvicorn.run("app:app")`, which imports `app` -> bind. Losing that
bind to a sibling therefore cost ~18 s of CPU and a warm storm on the machine
the winner was serving.

The fix is ordering, and ordering is only load-bearing if two facts hold, so
they are pinned here:

1. The port is ASKED before it is bound. On Windows a SO_REUSEADDR bind succeeds
   over a live listener and steals the port (the murder `guard_api_port`
   documents), so `bind()` failing is NOT how this process may learn the port is
   taken.
2. The two BOOT_STATION counters name the outcome and the CPU burned, because
   "we exited early" is otherwise indistinguishable in the log from "we booted
   and then lost the port".
"""

from __future__ import annotations

import ast
import pathlib
import subprocess
import sys
import logging
import socket
import threading

import pytest

import run


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class _ForeignListener:
    """A listener that is NOT a VOD.RIP API (accepts, answers nothing)."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            conn.close()

    def still_owns_the_port(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                return True
        except OSError:
            return False

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def test_a_port_with_nothing_listening_reads_as_free():
    assert run._listener_present("127.0.0.1", _free_port()) is False


def test_a_port_with_a_listener_reads_as_taken():
    listener = _ForeignListener()
    try:
        assert run._listener_present("127.0.0.1", listener.port) is True
    finally:
        listener.close()


def test_a_healthy_sibling_wins_and_this_boot_exits_zero(monkeypatch, caplog):
    """First-wins, now BEFORE the app is imported rather than after it."""
    listener = _ForeignListener()
    monkeypatch.setattr(
        "services.server_lifecycle.vodrip_api_healthy", lambda *_a, **_k: True
    )
    try:
        with caplog.at_level(logging.WARNING, logger="VOD.RIP"):
            with pytest.raises(SystemExit) as exc:
                run._boot_station_bind("127.0.0.1", listener.port)
        assert exc.value.code == 0, "a lost supervisor race is a clean exit, not a crash"
        assert any(
            "BOOT_STATION ok=0" in r.message and "reason=sibling-healthy" in r.message
            for r in caplog.records
        ), f"missing the wasted-boot counter: {[r.message for r in caplog.records]}"
        assert listener.still_owns_the_port(), (
            "the losing boot stole the healthy sibling's socket"
        )
    finally:
        listener.close()


def test_a_foreign_listener_is_never_hijacked(monkeypatch, caplog):
    """bind() with SO_REUSEADDR would SUCCEED here on Windows - and murder it."""
    listener = _ForeignListener()
    monkeypatch.setattr(
        "services.server_lifecycle.vodrip_api_healthy", lambda *_a, **_k: False
    )
    try:
        with caplog.at_level(logging.WARNING, logger="VOD.RIP"):
            with pytest.raises(SystemExit) as exc:
                run._boot_station_bind("127.0.0.1", listener.port, attempts=1)
        assert exc.value.code not in (None, 0), "a taken port is an error, not a success"
        assert any(
            "BOOT_STATION ok=0" in r.message and "reason=port-busy" in r.message
            for r in caplog.records
        ), f"missing the wasted-boot counter: {[r.message for r in caplog.records]}"
        assert listener.still_owns_the_port(), (
            "run.py bound over a live listener - on Windows that silently steals it"
        )
    finally:
        listener.close()


def test_a_free_port_is_bound_and_counted(caplog):
    port = _free_port()
    with caplog.at_level(logging.INFO, logger="VOD.RIP"):
        sock = run._boot_station_bind("127.0.0.1", port)
    try:
        assert any(
            r.levelno == logging.INFO and "BOOT_STATION ok=1" in r.message and "cpu_s=" in r.message
            for r in caplog.records
        ), f"missing the owned-boot counter: {[r.message for r in caplog.records]}"
        # A real listener, not just a bound socket: the app behind it can serve.
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            pass
    finally:
        sock.close()


def test_both_counters_carry_pid_and_cpu_seconds(caplog):
    with caplog.at_level(logging.INFO, logger="VOD.RIP"):
        run._boot_station(True)
        run._boot_station(False, "some-reason")
    messages = [r.message for r in caplog.records]
    assert any(m.startswith("BOOT_STATION ok=1 pid=") and "cpu_s=" in m for m in messages)
    assert any(
        m.startswith("BOOT_STATION ok=0 pid=")
        and "cpu_s=" in m
        and m.endswith("reason=some-reason")
        for m in messages
    )


def test_pip_install_timeout_reaches_the_spawn_leaf(monkeypatch):
    """GREEN: the leaf subprocess sees the numeric ceiling, and a timeout is fatal."""
    seen = {}

    def fake_check_call(args, **kw):
        seen["args"] = list(args)
        seen["timeout"] = kw.get("timeout")
        raise subprocess.TimeoutExpired(args, seen["timeout"])

    # Patch the LEAF, not hidden_spawn.check_call: the wrapper is what forwards
    # timeout=, so stubbing it would make this arm unfalsifiable.
    monkeypatch.setattr(subprocess, "check_call", fake_check_call)
    with pytest.raises(TimeoutError) as exc:
        run._install_dependencies()
    assert seen["args"] == [
        sys.executable, "-m", "pip", "install", "-r", "requirements.txt",
    ], "the install argv changed while the ceiling was added"
    assert seen["timeout"] == run._PIP_INSTALL_TIMEOUT_S == 900, (
        "timeout did not reach the spawn leaf: %r" % seen
    )
    message = str(exc.value)
    assert "900" in message and "install" in message.lower(), (
        "a timeout must fail loudly with a typed, bounded message: %r" % message
    )


def test_red_control_unbounded_install_call_is_visible_at_the_leaf(monkeypatch):
    """RED: a call shaped like the old run.py:1208 has NO ceiling at the leaf."""
    seen = {}

    def fake_check_call(args, **kw):
        seen.update(kw)
        return 0

    monkeypatch.setattr(subprocess, "check_call", fake_check_call)
    run.hidden_spawn.check_call(
        [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"]
    )
    assert "timeout" not in seen, (
        "the leaf can now see a ceiling on the unbounded call: %r" % seen
    )


def test_main_routes_its_install_through_the_bounded_helper():
    """The runtime arm must exercise what main actually calls, not a twin."""
    tree = ast.parse(pathlib.Path(run.__file__).read_text(encoding="utf-8"))
    main = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "main"
    )
    helper_calls = [
        n for n in ast.walk(main)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id == "_install_dependencies"
    ]
    assert len(helper_calls) == 1, "main no longer calls the bounded install helper"
    helper = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_install_dependencies"
    )
    leaf_calls = [
        n for n in ast.walk(helper)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "check_call"
    ]
    assert len(leaf_calls) == 1, "the helper lost its single spawn site"
    timeout = next(
        (kw.value for kw in leaf_calls[0].keywords if kw.arg == "timeout"), None
    )
    assert isinstance(timeout, ast.Name) and timeout.id == "_PIP_INSTALL_TIMEOUT_S", (
        "the helper's spawn is not keyed on the declared ceiling"
    )
