"""The API answers BOTH loopback families on one port, and never widens.

MEASURED 2026-11-26 on the owner's box, where the same UI bundle took 286-1339 ms
against 127.0.0.1 but 1927-6438 ms in his own tab at `localhost:7897`:

  getaddrinfo("localhost")         -> ::1 first, then 127.0.0.1 (19 ms)
  netstat                          -> ONE listener, 127.0.0.1:7897
  raw connect to ::1:7897          -> ConnectionRefusedError after 2004 ms
  curl /api/health, same instant   -> 127.0.0.1 total 7.2 ms
                                      localhost  total 235.6 ms (connect 202.8 ms)

So a `localhost:` origin paid a ~200 ms connect tax on EVERY request, and one
preview open issues tens of requests. The fix has to hold four facts, and each is
one arm below:

1. both loopback addresses reach the app (the v6 half is what the resolver picks);
2. the v6 socket is V6ONLY, so it serves ::1 and NOTHING else - the app must not
   become reachable from the LAN;
3. an unavailable ::1 degrades to a WARNING and IPv4 keeps serving;
4. a genuine second app is still refused - on either loopback address.

Run from `backend/`:
    python -m pytest tests/test_dual_stack_loopback.py -q
"""
from __future__ import annotations

import http.client
import logging
import socket
import socketserver
import threading

import pytest

import run

pytestmark = pytest.mark.skipif(
    not socket.has_ipv6, reason="this host has no IPv6 stack to bind ::1 on"
)


def _free_port() -> int:
    """A port free on the v4 loopback (the mandatory half)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.recv(4096)
        self.request.sendall(
            b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n"
            b"Content-Length: 5\r\n\r\nhello"
        )


def _serve(sock: socket.socket) -> socketserver.TCPServer:
    """Wrap a bound+listening socket in a real HTTP loop on a thread."""
    server = socketserver.TCPServer(sock.getsockname()[:2], _Handler,
                                    bind_and_activate=False)
    server.socket.close()
    server.socket = sock
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _get(host: str, port: int) -> str:
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", "/api/health")
        response = conn.getresponse()
        return f"{response.status} {response.read().decode()}"
    finally:
        conn.close()


def test_the_v6_socket_is_v6only_and_bound_to_its_own_address():
    """The v6 half serves ::1 ONLY - the LAN must never see this app."""
    port = _free_port()
    sock = run._bind_listener("::1", port)
    try:
        assert sock.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1, (
            "a dual-stack v6 socket can accept v4-mapped connections"
        )
        assert sock.getsockname()[0] == "::1", (
            f"bound {sock.getsockname()!r} - a wildcard here is LAN exposure"
        )
    finally:
        sock.close()


def test_both_loopback_addresses_reach_the_app_on_one_port():
    """The acceptance arm: ::1 and 127.0.0.1 both answer, same app, same port.

    This arm FAILS on the pre-change code, which bound 127.0.0.1 alone: ::1 was
    refused (2004 ms) while v4 answered in 0.7 ms.
    """
    port = _free_port()
    socks = run._dual_stack_bind(port, attempts=1)
    servers = [_serve(sock) for sock in socks]
    try:
        assert len(socks) == 2, f"the default bind produced {len(socks)} socket(s)"
        assert _get("127.0.0.1", port) == "200 hello"
        assert _get("::1", port) == "200 hello"
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


def test_an_unavailable_v6_path_warns_and_ipv4_keeps_serving(caplog):
    """A ::1 that cannot be bound is a WARNING, never a dead app.

    The fixture is real: a socket that HOLDS ::1:<port> without listening, so the
    v6 bind raises WSAEADDRINUSE (10048, measured on this box) while the v4 half
    of the same port stays free - V6ONLY keeps the two families apart.
    """
    port = _free_port()
    blocker = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    blocker.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    try:
        blocker.bind(("::1", port))
        with caplog.at_level(logging.WARNING, logger="VOD.RIP"):
            socks = run._dual_stack_bind(port, attempts=1)
        try:
            assert len(socks) == 1, "the app must survive without the v6 listener"
            assert socks[0].getsockname()[0] == "127.0.0.1"
            warnings = [
                r.getMessage()
                for r in caplog.records
                if "IPv6 loopback listener unavailable" in r.getMessage()
            ]
            assert warnings, (
                "the degrade was silent: "
                f"{[r.getMessage() for r in caplog.records]}"
            )
            assert ":" in warnings[0], "the warning must name the reason"
        finally:
            for sock in socks:
                sock.close()
    finally:
        blocker.close()


def test_a_second_app_on_the_v4_loopback_is_refused():
    """Single instance survives the dual stack: 127.0.0.1 is still exclusive."""
    port = _free_port()
    first = run._bind_listener("127.0.0.1", port)
    try:
        with pytest.raises(OSError) as excinfo:
            run._bind_listener("127.0.0.1", port)
        assert run._bind_retryable(excinfo.value), (
            "the boot station would not recognise this refusal as port-busy: "
            f"{excinfo.value!r}"
        )
    finally:
        first.close()


def test_a_second_app_on_the_v6_loopback_is_refused():
    """::1 is exclusive too, so the v6 half cannot be silently shared."""
    port = _free_port()
    first = run._bind_listener("::1", port)
    try:
        with pytest.raises(OSError) as excinfo:
            run._bind_listener("::1", port)
        assert run._bind_retryable(excinfo.value), (
            f"a v6 refusal the boot station does not understand: {excinfo.value!r}"
        )
    finally:
        first.close()


def test_a_second_app_is_refused_while_the_first_holds_both_halves():
    """The whole boot refuses instead of half-taking a port a sibling owns."""
    port = _free_port()
    socks = run._dual_stack_bind(port, attempts=1)
    try:
        assert len(socks) == 2
        with pytest.raises(OSError) as excinfo:
            run._bind_listener("127.0.0.1", port)
        assert run._bind_retryable(excinfo.value)
    finally:
        for sock in socks:
            sock.close()


def test_the_explicit_bind_keeps_its_meaning():
    """VODRIP_BIND=0.0.0.0 (or a hostname) is NOT rewired into two sockets."""
    assert run._is_dual_stack_default("127.0.0.1") is True
    assert run._is_dual_stack_default("localhost") is True
    for explicit in ("0.0.0.0", "::", "192.168.0.10", ""):
        assert run._is_dual_stack_default(explicit) is False, (
            f"{explicit!r} must keep its exact pre-change meaning"
        )


def test_a_dead_v6_half_does_not_read_as_a_dead_process():
    """Two sockets must not make liveness judge the OPTIONAL half.

    ::1 is the half that degrades; if it alone could make the watchdog see "no
    listener", the degrade path would trip the process-exit fuse.
    """
    sock6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    sock6.close()
    sock4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock4.bind(("127.0.0.1", 0))
    sock4.listen(1)
    try:
        assert run._listener_socket_alive([sock4, sock6]) is True, (
            "a dead v6 half must not read as 'this process serves nothing'"
        )
        assert run._listener_socket_alive([sock6]) is False
        assert run._listener_socket_alive(sock4) is True, "one socket stays valid"
    finally:
        sock4.close()
