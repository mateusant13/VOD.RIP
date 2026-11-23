"""The data-dir claim must distinguish SERVING from merely ALIVE.

MEASURED 2026-11-20: pid 47244 was alive (`python.exe run.py`, 364 MB) with no
LISTEN socket on :7897 — uvicorn's listener was gone, the process was not. The
old guard called it a live owner and every restart exited 75, 516 times, so the
app never came back. These arms drive the real `_claim_pid_file` against real
child processes: one silent (must be reaped and the dir taken) and one really
listening (must still be refused).
"""
import os
import socket
import subprocess
import sys
import time

import pytest


def _write_record(path, pid, port, started, created):
    path.write_text(f"{pid} {port} {started} {created}\n", encoding="utf-8")


def _claim(tmp_data_dir, monkeypatch, port):
    """Call run._claim_pid_file with `data_dir` pointed at a scratch dir."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from services import disk_hygiene

    monkeypatch.setattr(disk_hygiene, "data_dir", lambda: tmp_data_dir)
    import run

    run._claim_pid_file(port)


@pytest.fixture()
def tmp_data_dir(tmp_path):
    return tmp_path


def test_alive_but_silent_owner_is_reaped_and_dir_taken(tmp_data_dir, monkeypatch):
    silent = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        import psutil

        created = psutil.Process(silent.pid).create_time()
        free = socket.socket()
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
        free.close()
        record = tmp_data_dir / "api.pid"
        # Age past the startup grace: this owner SHOULD have bound by now.
        _write_record(record, silent.pid, port, time.time() - 300.0, created)

        _claim(tmp_data_dir, monkeypatch, port)

        # The silent owner is gone (reaped) and the claim is ours.
        assert silent.poll() is not None, "wedged owner was not terminated"
        assert record.read_text(encoding="utf-8").split()[0] == str(os.getpid())
    finally:
        if silent.poll() is None:
            silent.kill()
            silent.wait(timeout=10)


def test_exited_but_unreaped_owner_is_not_a_duplicate(tmp_data_dir, monkeypatch):
    """MEASURED 2026-11-20: pid 46936 had exited with code 0 while a handle kept
    its PID entry (and a LISTEN entry) readable. `pid_exists` said True, so the
    guard refused every restart. `is_running()` must read False here and the
    data dir must be taken."""
    dead = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    import psutil

    created = psutil.Process(dead.pid).create_time()
    deadline = time.time() + 20
    while time.time() < deadline:
        if not psutil.pid_exists(dead.pid):
            break
        time.sleep(0.05)
    dead.wait(timeout=10)
    assert not psutil.pid_exists(dead.pid)
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    record = tmp_data_dir / "api.pid"
    _write_record(record, dead.pid, port, time.time() - 300.0, created)

    # The observed hole, injected: `pid_exists` True for a process that has
    # already exited (something else still held its handle). The real PID is
    # gone, so `Process(pid)` raises and the guard must take the data dir.
    real_pid_exists = psutil.pid_exists
    monkeypatch.setattr(
        psutil, "pid_exists", lambda pid: True if pid == dead.pid else real_pid_exists(pid)
    )

    _claim(tmp_data_dir, monkeypatch, port)

    assert record.read_text(encoding="utf-8").split()[0] == str(os.getpid())


def test_alive_with_refused_connect_is_wedged_ghost_listener(tmp_data_dir, monkeypatch):
    """MEASURED 2026-11-20 (pid 20532): alive, 126 threads, 0 % CPU, the kernel
    LISTEN entry still present on :7897, and every connect ACTIVELY REFUSED
    (WinError 10061). uvicorn's listener was shut down and the table kept the
    ghost, so a LISTEN-table test declares a dead loop "serving" forever. The
    guard must take the dir here."""
    ghost = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        import psutil

        created = psutil.Process(ghost.pid).create_time()
        # A port nothing listens on: connect is refused, exactly like the ghost.
        free = socket.socket()
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
        free.close()
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=0.5)

        record = tmp_data_dir / "api.pid"
        _write_record(record, ghost.pid, port, time.time() - 300.0, created)

        _claim(tmp_data_dir, monkeypatch, port)

        assert ghost.poll() is not None, "wedged owner with a ghost listener was not reaped"
        assert record.read_text(encoding="utf-8").split()[0] == str(os.getpid())
    finally:
        if ghost.poll() is None:
            ghost.kill()
            ghost.wait(timeout=10)


def test_serving_owner_still_refuses(tmp_data_dir, monkeypatch):
    """A real listener owned by the recorded pid must still be refused."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import socket,time\n"
                "s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
                f"s.bind(('127.0.0.1', {port})); s.listen(4)\n"
                "time.sleep(120)\n"
            ),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    listener.close()
    try:
        import psutil

        created = psutil.Process(child.pid).create_time()
        deadline = time.time() + 15
        while time.time() < deadline:
            if any(
                c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port
                for c in psutil.net_connections(kind="inet")
            ):
                break
            time.sleep(0.05)
        record = tmp_data_dir / "api.pid"
        _write_record(record, child.pid, port, time.time() - 300.0, created)

        with pytest.raises(SystemExit) as excinfo:
            _claim(tmp_data_dir, monkeypatch, port)
        assert excinfo.value.code == 75
        assert child.poll() is None, "a serving owner must never be terminated"
        assert record.read_text(encoding="utf-8").split()[0] == str(child.pid)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)


def test_serve_loop_end_after_serving_exits_the_process(monkeypatch):
    """MEASURED 2026-11-20 (pid 20532): the accept loop died with WinError 64,
    Server.run() returned, and the process lived on with ~126 non-daemon
    threads, no listener, and archive.db open - the zombie every restart was
    refused for. `_finish_serve` must exit instead of returning."""
    import threading

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import run

    exited = {}

    def fake_exit(code):
        exited["code"] = code
        raise SystemExit(code)

    monkeypatch.setattr(run.os, "_exit", fake_exit)
    monkeypatch.setattr(run, "_stop_listener_watchdogs", lambda: 1)

    owned = threading.Event()
    owned.set()
    with pytest.raises(SystemExit):
        run._finish_serve(owned, 7897)
    assert exited["code"] == 1, "a process that served and lost its loop must exit non-zero"


def test_serve_loop_end_without_ever_serving_is_the_first_wins_race(monkeypatch):
    import threading

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import run

    called = []
    monkeypatch.setattr(run.os, "_exit", lambda code: called.append(code))
    monkeypatch.setattr(run, "_stop_listener_watchdogs", lambda: 0)

    run._finish_serve(threading.Event(), 7897)
    assert called == [], "a process that never served must exit 0 via the normal return path"
