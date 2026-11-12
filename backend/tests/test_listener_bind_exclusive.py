"""One port, one listener.

measured 2026-11-05 on this box: three ``run.py`` processes held
``LISTEN 127.0.0.1:7897`` at once after a dev reload, and probes of the same URL
returned 200 in 5 ms, hung for 60 s, or were refused, depending on which socket
Windows routed the connection to. ``SO_REUSEADDR`` on Windows does not mean
"reuse a TIME_WAIT port" - it means "another socket may bind this port too".

The gate: while ``run._bind_listener`` holds a port, no second socket may join
it, and a close + immediate rebind must still work (a restart cannot become a
crash loop).

Run from `backend/`:
    python -m pytest tests/test_listener_bind_exclusive.py -q
"""
import os
import socket

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="SO_EXCLUSIVEADDRUSE is a Winsock rule")


def _free_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def test_a_second_socket_cannot_join_the_listener_port():
    run = pytest.importorskip("run")
    port = _free_port()
    first = run._bind_listener("127.0.0.1", port)
    try:
        second = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        second.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            with pytest.raises(OSError) as excinfo:
                second.bind(("127.0.0.1", port))
        finally:
            second.close()
        assert getattr(excinfo.value, "winerror", None) in (10048, 10013), (
            f"a second listener joined {port} instead of failing: {excinfo.value!r}"
        )
    finally:
        first.close()


def test_the_old_reuseaddr_bind_would_have_let_it_in():
    """The control: the pre-fix semantics ARE joinable on this box.

    Without this arm a green gate could mean "two binds never worked here",
    which would say nothing about the defect.
    """
    port = _free_port()
    old_style = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    old_style.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    old_style.bind(("127.0.0.1", port))
    old_style.listen(2048)
    try:
        second = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        second.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            second.bind(("127.0.0.1", port))
            second.listen(2048)
            joined = True
        except OSError:
            joined = False
        finally:
            second.close()
    finally:
        old_style.close()
    assert joined, (
        "SO_REUSEADDR refused a second bind on this host, so the 2026-11-05 "
        "triple-listener cannot be explained by it - re-diagnose before trusting "
        "the exclusive bind as the fix"
    )


def test_close_and_rebind_is_immediate():
    """A restart must not become a crash loop: no TIME_WAIT refusal on rebind."""
    run = pytest.importorskip("run")
    port = _free_port()
    first = run._bind_listener("127.0.0.1", port)
    first.close()
    rebind = run._bind_listener("127.0.0.1", port)
    rebind.close()
