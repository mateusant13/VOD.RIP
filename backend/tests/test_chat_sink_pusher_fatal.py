
MEASURED 2026-11-19, `tmp/devall-restart.log`: 2 955 `subscribed` lines against
2 984 `App key ... not in this cluster` errors — one TLS socket per 3-6 s for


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

    connects = 0

    def connect(self):  # noqa: D401 - same contract as WSClient.connect
        type(self).connects += 1
        return super().connect()



    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger.setLevel(logging.DEBUG)
    logger.handlers = [_Collect()]
    logger.propagate = False

    sink = kp.KickPusherSink(
        video_id="pusherfatal",
        channel="kingsman265_twitch",
        slug="kingsman265_twitch",
    )
    sink.chatroom_id = 105273700

    t0 = time.monotonic()
    sink._run()
    waited = time.monotonic() - t0

    assert waited < 15.0, f"sink held the thread {waited:.1f}s — the loop is back"

        sink.disconnect_reason

    messages = [r.getMessage() for r in records]
    assert len([m for m in messages if "will not reconnect" in m]) == 1, messages


@pytest.mark.network


