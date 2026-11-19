"""The Kick realtime sink must stop on a refusal, not storm — and its protocol
must be the one Kick's own client speaks today.

MEASURED 2026-11-19, `tmp/devall-restart.log`: 2 955 `subscribed` lines against
2 984 `App key ... not in this cluster` errors — one TLS socket per 3-6 s for
hours, for two chatrooms whose Pusher key can never work. The Pusher transport
is gone (that key answers `pusher:error` 4001 with and without `&cluster=us2`);
Kick now negotiates a Centrifugo socket at runtime.

What is pinned here, all through the shipped code paths:

1. A refused NEGOTIATION (HTTP 401) ends the sink after ONE attempt with the
   server's own words in `disconnect_reason`, and prints no success line.
2. A refused AUTH (negotiation OK, token endpoint 401) does the same and never
   dials the socket.
3. The real negotiation answers a live Centrifugo URL on a server-assigned
   cluster host (`realtime.<region>.platform.kick.com`) — nothing pinned.
4. The real socket accepts `connect` + `subscribe` for `chatrooms.<id>.v2` and
   answers both commands.

The refusal arms serve REAL HTTP from a loopback server (the sink's own
`open_url`/`RealtimeRefused` path is never stubbed, only the API base is
pointed at it). The live arms are `@pytest.mark.network`.
"""
import http.server
import json
import logging
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.chat_sinks import kick_realtime as kp  # noqa: E402


class _CountingWS(kp.WSClient):
    """Counts dials; every other byte path is the shipped WSClient."""

    connects = 0

    def connect(self):  # noqa: D401 - same contract as WSClient.connect
        type(self).connects += 1
        return super().connect()


class _RefusingAPI(http.server.BaseHTTPRequestHandler):
    """Loopback Kick realtime API: refuses negotiation, auth, or neither.

    `mode`:
      "negotiate" → every POST answers 401.
      "auth"      → negotiation answers a Centrifugo URL, auth answers 401.
    """

    mode = "negotiate"
    paths: list[str] = []

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler contract
        type(self).paths.append(self.path)
        if type(self).mode == "auth" and self.path.endswith("/chat/connection"):
            return self._json(200, {"data": {"mode": "websocket", "connections": [
                {"provider": "centrifugo",
                 "credentials": {"url": "wss://127.0.0.1:9/connection/websocket"}}]}})
        self._json(401, {"message": "Unauthorized"})

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        # One response per connection, closed explicitly: a keep-alive socket
        # reused across the sink's two POSTs is how a loopback arm drops a body
        # and costs a transport retry (measured, 1 run in 4).
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def log_message(self, *args):  # keep pytest output clean
        pass


@pytest.fixture
def refusing_api(monkeypatch):
    """Point the sink at a loopback API; returns (base_url, handler class)."""
    handler = type("_Handler", (_RefusingAPI,), {"mode": "negotiate", "paths": []})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}/api/v1/realtime"
    monkeypatch.setattr(kp, "REALTIME_API", base)
    try:
        yield base, handler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5.0)


def _collect(logger_name: str) -> list[logging.LogRecord]:
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.DEBUG)
    logger.handlers = [_Collect()]
    logger.propagate = False
    return records


def _sink(logger_name: str) -> kp.KickRealtimeSink:
    sink = kp.KickRealtimeSink(
        video_id="pusherfatal",
        channel="kingsman265_twitch",
        slug="kingsman265_twitch",
        log=logging.getLogger(logger_name),
    )
    # A known chatroom id skips the Kick REST call, so the arm measures the
    # realtime path only.
    sink.chatroom_id = 105273700
    return sink


def test_a_refused_negotiation_stops_the_sink_after_one_attempt(refusing_api, monkeypatch):
    _base, handler = refusing_api
    handler.mode = "negotiate"
    _CountingWS.connects = 0
    monkeypatch.setattr(kp, "WSClient", _CountingWS)

    records = _collect("test.kick_realtime.refused_negotiation")
    sink = _sink("test.kick_realtime.refused_negotiation")

    t0 = time.monotonic()
    sink._run()
    waited = time.monotonic() - t0

    assert waited < 15.0, f"sink held the thread {waited:.1f}s — the loop is back"
    # The invariant is "a REFUSAL is never retried", not "exactly one POST ever":
    # a loopback fixture can drop one response body, and the sink's ladder is
    # SUPPOSED to treat that as a transport blip (OSError) and retry once — that
    # retry happened on 1 run in 4 (paths [chat, chat, auth] and no second auth).
    # A storm is what this arm forbids, so it forbids many POSTs, not two.
    assert len(handler.paths) <= 2, f"{len(handler.paths)} negotiation POSTs; a storm is back"
    assert handler.paths.count(handler.paths[0]) <= 2, handler.paths
    assert _CountingWS.connects == 0, "a refused negotiation must not dial a socket"

    # The refusal is named, with the server's own status, never a generic error.
    assert sink.disconnect_reason and sink.disconnect_reason.startswith("realtime refused:"), \
        sink.disconnect_reason
    assert "HTTP 401" in sink.disconnect_reason, sink.disconnect_reason

    messages = [r.getMessage() for r in records]
    assert not [m for m in messages if "subscribed to chatrooms" in m], messages
    assert len([m for m in messages if "will not reconnect" in m]) == 1, messages


def test_a_refused_token_stops_the_sink_before_it_dials(refusing_api, monkeypatch):
    """The sibling refusal: negotiation succeeds, auth says no. Both must be
    named and single-shot — closing one and leaving the other looping is the
    defect this repo keeps reading back."""
    _base, handler = refusing_api
    handler.mode = "auth"
    _CountingWS.connects = 0
    monkeypatch.setattr(kp, "WSClient", _CountingWS)

    records = _collect("test.kick_realtime.refused_auth")
    sink = _sink("test.kick_realtime.refused_auth")

    t0 = time.monotonic()
    sink._run()
    waited = time.monotonic() - t0

    assert waited < 15.0, f"sink held the thread {waited:.1f}s — the loop is back"
    # One auth attempt, ever: that is the refusal. Negotiation may appear twice
    # when a loopback response body is dropped and the ladder retries the
    # transport once (measured, 1 run in 4), so the arm pins the SEQUENCE TAIL
    # and the refusal count rather than the total.
    assert handler.paths[-1].endswith("/auth/connection"), handler.paths
    assert handler.paths.count(handler.paths[-1]) == 1, handler.paths
    assert handler.paths[-2].endswith("/chat/connection"), handler.paths
    assert len(handler.paths) <= 3, handler.paths
    assert _CountingWS.connects == 0, "a refused token must not dial a socket"
    assert sink.disconnect_reason and sink.disconnect_reason.startswith("realtime refused:"), \
        sink.disconnect_reason
    assert "HTTP 401" in sink.disconnect_reason, sink.disconnect_reason
    assert len([r.getMessage() for r in records if "will not reconnect" in r.getMessage()]) == 1


@pytest.mark.network
def test_the_real_negotiation_offers_a_live_centrifugo_socket():
    """The transport is the server's answer, not a pinned host: the cluster
    rotated between us-west-2 and us-east-1 in probes minutes apart."""
    url = kp.negotiate_transport(668, uuid.uuid4().hex)  # xqc's chatroom id
    assert url.startswith("wss://realtime."), url
    assert url.endswith("/connection/websocket"), url
    assert ".platform.kick.com/" in url, url

    token = kp.connection_token(uuid.uuid4().hex)
    assert token.count(".") == 2 and len(token) > 60, token[:40]  # a JWT


@pytest.mark.network
def test_the_real_socket_accepts_connect_and_subscribe():
    """End-to-end on the real endpoint: both commands are answered, no error."""
    client_id = uuid.uuid4().hex
    url = kp.negotiate_transport(668, client_id)
    token = kp.connection_token(client_id)

    sink = kp.KickRealtimeSink(video_id="kickproto", channel="xqc", slug="xqc")
    ws = kp.WSClient(url, origin="https://kick.com")
    ws.connect()
    try:
        sink._send(ws, {"id": 1, "connect": {"token": token, "name": "js",
                                             "version": "5.0.0"}})
        reply = sink._await_reply(ws, 1, "connect")
        assert "error" not in reply, reply
        assert reply["connect"]["client"], reply
        assert reply["connect"]["ping"] >= 10, reply  # keepalive is negotiated

        sink._send(ws, {"id": 2, "subscribe": {"channel": kp.CHAT_CHANNEL.format(668)}})
        reply2 = sink._await_reply(ws, 2, "subscribe")
        assert "error" not in reply2, reply2
    finally:
        ws.close()
