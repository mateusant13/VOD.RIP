"""The Kick pusher sink must not storm on a refused handshake.

MEASURED 2026-11-19, `tmp/devall-restart.log`: 2 955 `subscribed` lines against
2 984 `App key ... not in this cluster` errors — one TLS socket per 3-6 s for
hours, for two chatrooms whose key can never work. Two defects shared the blame
and both are pinned here:

1. `subscribed` was logged when the frame was SENT, so a refused connection
   still printed a success line. It now prints on `pusher:subscribe_succeeded`.
2. A `pusher:error` frame was dropped and the loop retried forever. It now
   closes the sink once, with the server's own sentence as the reason.

The arm drives the REAL sink against the REAL Pusher endpoint (network, ~2 s).
Only the transport leaf (`WSClient.connect`) is wrapped, to count attempts: the
function under test is never stubbed, so a sink that still loops fails here.
"""
import logging
import sys
import time
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.chat_sinks import kick_pusher as kp  # noqa: E402


class _CountingWS(kp.WSClient):
    """Counts connections; every other byte path is the shipped WSClient."""

    connects = 0

    def connect(self):  # noqa: D401 - same contract as WSClient.connect
        type(self).connects += 1
        return super().connect()


@pytest.mark.network
def test_a_refused_handshake_stops_the_sink_after_one_attempt(monkeypatch):
    _CountingWS.connects = 0
    monkeypatch.setattr(kp, "WSClient", _CountingWS)

    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger("test.kick_pusher.fatal")
    logger.setLevel(logging.DEBUG)
    logger.handlers = [_Collect()]
    logger.propagate = False

    sink = kp.KickPusherSink(
        video_id="pusherfatal",
        channel="kingsman265_twitch",
        slug="kingsman265_twitch",
        log=logger,
    )
    # The chatroom id the log's storm used; setting it skips the Kick REST call,
    # so this arm measures the PUSHER path only.
    sink.chatroom_id = 105273700

    t0 = time.monotonic()
    sink._run()
    waited = time.monotonic() - t0

    # Shape first: it must come back on its own, well inside the old 60 s cap.
    assert waited < 15.0, f"sink held the thread {waited:.1f}s — the loop is back"
    assert _CountingWS.connects == 1, f"{_CountingWS.connects} handshakes; a storm is back"

    # The refusal is named, with the server's own words, never a generic error.
    assert sink.disconnect_reason and sink.disconnect_reason.startswith("pusher refused:"), \
        sink.disconnect_reason
    assert "cluster" in sink.disconnect_reason or "code" in sink.disconnect_reason

    messages = [r.getMessage() for r in records]
    # The success line must NOT be printed for a send that was refused...
    assert not [m for m in messages if m.startswith("kick pusher subscribed to ")], messages
    # ...and the send itself is still visible at DEBUG, where it belongs.
    assert [m for m in messages if "sent subscribe" in m], messages
    # Exactly one giving-up line, naming the channel.
    assert len([m for m in messages if "will not reconnect" in m]) == 1, messages


@pytest.mark.network
def test_the_live_key_is_the_reason_not_the_url(monkeypatch):
    """Guard against the tempting non-fix: `&cluster=us2` does not help.

    Both URLs answer `pusher:error` code 4001 today (probe of the real endpoint,
    two sockets, 3.1 s), so adding a query parameter would hide the real defect
    behind a green arm.
    """
    from services.chat_sinks._ws import WSClient
    import json

    key = kp.DEFAULT_APP_KEY
    base = (f"wss://{kp.PUSHER_HOST}/app/{key}"
            "?protocol=7&client=js&version=8.4.0&flash=false")
    outcomes = {}
    for label, url in (("shipped", base), ("with-cluster", base + "&cluster=us2")):
        ws = WSClient(url, origin="https://kick.com")
        try:
            ws.connect()
            ws.send_text(json.dumps({"event": "pusher:subscribe",
                                     "data": {"auth": "", "channel": "chatrooms.105273700.v2"}}))
            frame = json.loads(ws.recv_text(timeout=8.0))
            outcomes[label] = frame.get("event")
        except Exception as exc:  # network gone: the arm is then not applicable
            pytest.skip(f"{label}: {type(exc).__name__}: {exc}")
        finally:
            try:
                ws.close()
            except Exception:
                pass
    assert outcomes.get("shipped") == "pusher:error", outcomes
    assert outcomes.get("with-cluster") == "pusher:error", outcomes
