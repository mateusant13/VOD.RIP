"""`serve-built --port N` must make its CHILD bind N, not the default :7897.

Measured 2026-11-27: a lane started `node scripts/serve-built.mjs --port 7961`
and the child bound `:7897` anyway, because `backend/run.py:1160` reads
`os.environ["PORT"]` and the supervisor passed only `KICK_SERVE_UI`. The owner's
port was taken by a worktree's build, the real API refused to start with
"another VOD.RIP API owns this data dir: pid ... (port 7897)", and the
supervisor watched a port its own child never bound.

The arm runs the REAL supervisor against a five-line stub `run.py` in a temp
tree, so it is fast and deterministic and still exercises the actual spawn path:

    node scripts/heavy-lock.mjs --timeout 300 -- \
        py -3 -m pytest backend/tests/test_serve_built_port.py -q
"""
from __future__ import annotations

import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SUPERVISOR = ROOT / "scripts" / "serve-built.mjs"

_STUB = """\
import os, socket, sys
port = int(os.environ.get("PORT", "7897"))
listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", port))
listener.listen(8)
print(f"stub listening on {port}", flush=True)
while True:
    conn, _ = listener.accept()
    conn.recv(4096)
    conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok")
    conn.close()
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.25)
        return s.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture
def stub_tree(tmp_path: Path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "run.py").write_text(_STUB, encoding="utf-8")
    supervisor = tmp_path / "scripts" / "serve-built.mjs"
    supervisor.write_bytes(SUPERVISOR.read_bytes())
    return tmp_path / supervisor


def test_supervisor_port_reaches_the_child(stub_tree: Path):
    requested = _free_port()
    proc = subprocess.Popen(
        ["node", str(stub_tree), "--port", str(requested)],
        cwd=str(stub_tree.parent),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline and not _listening(requested):
            time.sleep(0.25)
        assert _listening(requested), (
            f"supervisor never bound the requested :{requested} -- the child did not "
            f"receive PORT in its environment\n{_drain(proc)}"
        )
        with urllib.request.urlopen(f"http://127.0.0.1:{requested}/", timeout=5) as r:
            assert r.status == 200
    finally:
        proc.kill()
        proc.communicate(timeout=10)


def _drain(proc: subprocess.Popen) -> str:
    try:
        out, _ = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate(timeout=5)
    return out or ""
