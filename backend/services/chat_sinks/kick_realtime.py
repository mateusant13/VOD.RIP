"""Kick live chat sink — Centrifugo WebSocket over stdlib sockets (no PyPI deps).

Kick's chat no longer rides the public Pusher
endpoint. MEASURED 2026-11-19 — `wss://ws-us2.pusher.com/app/32cbd69e...` answers
`pusher:error` code 4001 ("App key ... not in this cluster") with AND without
`&cluster=us2`, so every Kick live recorded zero chat rows.

Kick's web client now negotiates a transport at runtime, and today gets
Centrifugo. The sink does the same three calls the bundle does (probed live
2026-11-19 against chatroom 668, 3 real chat rows in 2.8 s):

  1. POST {REALTIME_API}/channels/{chatroom_id}/chat/connection
     body {"client": {"id": ..., "type": "web"},
           "capabilities": {"accepted_providers": [{"provider": "centrifugo"}]}}
     → {"data": {"mode": "websocket", "connections": [
          {"provider": "centrifugo",
           "credentials": {"url": "wss://realtime.<region>.platform.kick.com/connection/websocket"}}]}}
  2. POST {REALTIME_API}/auth/connection {"client_id": ...} → {"data": {"token": "<jwt>"}}
  3. dial that url, `{"id":1,"connect":{"token":...}}`, then
     `{"id":2,"subscribe":{"channel":"chatrooms.<chatroom_id>.v2"}}`

The cluster host is READ FROM THE NEGOTIATION, never pinned — it rotated between
`realtime.us-west-2` and `realtime.us-east-1` in two probes minutes apart. The
chatroom id and stream start come from the same `/api/v2/channels/<slug>` payload
the live-status poller reads (kick_api_service).

Frames are newline-separated JSON; `{}` is the server's ping and must be answered
with `{}` or it closes the socket with "no pong" (measured: 27 s). The connection
token expires (`ttl` 2699 s), which is why a reconnect fetches a fresh one.

offset_sec = (msg created_at − stream_start) / 1000, anchored on the first
seen message when the stream start is unknown (ChatSink.handle_row).
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Optional

from services._version import USER_AGENT
from services.chat_sinks._ws import WSClient, WSHandshakeRefused
from services.chat_sinks.base import ChatSink

logger = logging.getLogger(__name__)

# The web client's own API host (`NEXT_PUBLIC_APP_WEB_URL` = https://web.kick.com,
# paths prefixed `/api`). NOT api.kick.com: that surface answers 401 to the web
# client's anonymous negotiation (probed).
REALTIME_API = "https://web.kick.com/api/v1/realtime"
CHAT_EVENT = "App\\Events\\ChatMessageEvent"
CHAT_CHANNEL = "chatrooms.{}.v2"
HTTP_TIMEOUT_SEC = 20.0
READ_TIMEOUT_SEC = 60.0  # the server pings every 25 s; tolerate one missed
RECONNECT_BASE_SEC = 3.0
RECONNECT_MAX_SEC = 60.0
# Centrifugo error codes that a fresh connection token fixes; everything else
# is the server saying no.
_TOKEN_ERROR_CODES = frozenset({109, 112})


class RealtimeRefused(RuntimeError):
    """A refused handshake: negotiation, auth, or the socket upgrade said no.

    MEASURED 2026-11-19 in `tmp/devall-restart.log`: 2 955 `subscribed` lines
    against 2 984 `not in this cluster` errors — one TLS socket per 3-6 s for
    hours, on a key that could never work. A refusal is not a blip, so the sink
    closes once with the server's own words instead of reconnecting."""


def resolve_chat_config(slug: str) -> dict:
    """Live payload → {chatroom_id, livestream_id, start_time (epoch s), title}.

    Reuses the exact Kick v2 channel payload the live poller reads (via
    kick_api_service._get_json) — no second API implementation. Missing
    fields yield None so the sink degrades to first-message anchoring.
    """
    from services.kick_api_service import _get_json

    data = _get_json(f"/api/v2/channels/{slug}", f"https://kick.com/{slug}")
    if not isinstance(data, dict):
        raise RuntimeError("Unexpected Kick channel API response")
    ls = data.get("livestream") if isinstance(data.get("livestream"), dict) else {}
    chatroom = ls.get("chatroom") if isinstance(ls.get("chatroom"), dict) else {}
    # Offline channels carry the chatroom at the payload top level; live
    # payloads nest it under livestream. Try both so the sink can subscribe
    # even before a stream starts (chat usually opens at stream start).
    if not chatroom.get("id") and isinstance(data.get("chatroom"), dict):
        chatroom = data["chatroom"]
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    return {
        "chatroom_id": _int_or_none(ls.get("chatroom_id") or chatroom.get("id")),
        "livestream_id": _int_or_none(ls.get("id")),
        "start_time": _float_or_none(ls.get("start_time")),  # epoch seconds
        "title": ls.get("session_title") or user.get("username") or slug,
    }


# ---------------------------------------------------------------------------
# realtime handshake (the three calls the web client makes)
# ---------------------------------------------------------------------------

def _realtime_post(path: str, payload: dict) -> dict:
    """One POST to Kick's realtime API; an HTTP answer is a refusal.

    Transport failures (DNS, reset, timeout) propagate as OSError so the sink's
    reconnect ladder owns them — an HTTP status is the server saying no, and
    retrying it is the same no.
    """
    from services.http_opener import open_url  # lazy: it builds a TLS context

    req = urllib.request.Request(
        REALTIME_API + path,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://kick.com",
            "Referer": "https://kick.com/",
            "x-app-platform": "web",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with open_url(req, timeout=HTTP_TIMEOUT_SEC) as resp:
            raw = resp.read(1 << 20)
    except urllib.error.HTTPError as exc:
        raise RealtimeRefused(f"HTTP {exc.code} from {path}") from exc
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RealtimeRefused(f"non-JSON reply from {path}") from exc
    data = parsed.get("data") if isinstance(parsed, dict) else None
    if not isinstance(data, dict):
        raise RealtimeRefused(f"no data object from {path}")
    return data


def negotiate_transport(chatroom_id: int, client_id: str) -> str:
    """Ask Kick's realtime API which socket to dial → the wss URL.

    The URL is the server's answer (region-rotating), never a pinned host.
    """
    data = _realtime_post(
        f"/channels/{chatroom_id}/chat/connection",
        {
            "client": {"id": client_id, "type": "web"},
            "capabilities": {"accepted_providers": [{"provider": "centrifugo"}]},
        },
    )
    for conn in data.get("connections") or []:
        if not isinstance(conn, dict) or conn.get("provider") != "centrifugo":
            continue
        if conn.get("mode", "websocket") != "websocket":
            continue
        credentials = conn.get("credentials")
        url = credentials.get("url") if isinstance(credentials, dict) else None
        if isinstance(url, str) and url.startswith("wss://"):
            return url
    raise RealtimeRefused(f"no websocket transport offered: {data!r:.160}")


def connection_token(client_id: str) -> str:
    """The JWT the socket's `connect` command carries (expires, so per dial)."""
    token = _realtime_post("/auth/connection", {"client_id": client_id}).get("token")
    if not isinstance(token, str) or not token:
        raise RealtimeRefused("auth returned no token")
    return token


# ---------------------------------------------------------------------------
# frame → archive row
# ---------------------------------------------------------------------------

def parse_chat_event(event_text, stream_start_ms: Optional[float] = None) -> Optional[dict]:
    """Parse one frame (a JSON string, or an already-parsed dict) into a row.

    Accepts the Centrifugo push envelope (``{"push": {"pub": {"data": {...}}}}``)
    and the bare message object it carries. The message itself is wrapped
    Pusher-style by the API (``{"event": ..., "data": "<json>"}``); both
    wrappings decode to the same row.
    """
    if isinstance(event_text, str):
        try:
            obj = json.loads(event_text)
        except (TypeError, ValueError):
            return None
    else:
        obj = event_text
    msg = _chat_message(obj)
    if msg is None:
        return None
    text = msg.get("content")
    if not isinstance(text, str):
        return None
    sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
    identity = sender.get("identity") if isinstance(sender.get("identity"), dict) else {}
    created_ms = _created_at_ms(msg.get("created_at"))
    badges = identity.get("badges_v2") or identity.get("badges") or msg.get("badges")
    user_id = sender.get("id")
    return {
        "offset_sec": ((created_ms - stream_start_ms) / 1000.0
                       if (created_ms is not None and stream_start_ms is not None)
                       else None),
        "user_id": _int_or_none(user_id) if user_id is not None else None,
        "username": str(sender.get("username") or ""),
        "text": text,
        "badges": badges if isinstance(badges, list) else [],
        "emotes": msg.get("emotes") if isinstance(msg.get("emotes"), list) else [],
        "ts": _iso_from_epoch_ms(created_ms),
    }


def _chat_message(obj) -> Optional[dict]:
    """The message dict inside a frame, or None when the frame is not chat."""
    if not isinstance(obj, dict):
        return None
    push = obj.get("push")
    if isinstance(push, dict):  # Centrifugo publication
        pub = push.get("pub") if isinstance(push.get("pub"), dict) else {}
        obj = pub.get("data")
        if not isinstance(obj, dict):
            return None
    name = obj.get("event")
    if name is None:  # already the bare message object
        return obj
    if name != CHAT_EVENT:  # any other App\Events\* publication
        return None
    data = obj.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


class KickRealtimeSink(ChatSink):
    """Kick chat over the negotiated Centrifugo socket (name kept: registry id)."""

    platform = "kick"
    kind = "centrifugo"

    def __init__(self, *, slug: str, **kwargs):
        super().__init__(**kwargs)
        self.slug = (slug or self.channel).strip()
        self.chatroom_id: Optional[int] = None
        self.client_id = uuid.uuid4().hex
        self._ws: Optional[WSClient] = None

    def _interrupt(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                logger.debug("kick_realtime: swallowed in a best-effort path", exc_info=True)

    def _run(self) -> None:
        # Same defect class as twitch_irc's empty login (measured 2026-11-14):
        # a sink with no channel opens an upstream socket for nobody and its
        # reconnect loop keeps it alive, so it is invisible work. Say so once.
        if not str(getattr(self, "slug", "") or "").strip():
            self.disconnect_reason = "empty slug"
            logger.warning(
                "kick pusher sink started with no slug (video_id=%r); not connecting",
                self.video_id,
            )
            return
        backoff = RECONNECT_BASE_SEC
        while not self.stop_requested():
            try:
                self._connect_and_read()
                backoff = RECONNECT_BASE_SEC
            except RealtimeRefused as exc:
                # Refused handshake: retrying is the same refusal, so the sink
                # closes once with the server's own words. Bounded wait, named
                # reason — never an unbounded reconnect storm.
                self.disconnect_reason = f"realtime refused: {exc}"
                self._log.warning("kick pusher %s will not reconnect (%s)", self.slug, exc)
                return
            except Exception as exc:
                if self.stop_requested():
                    break
                self._log.warning("kick pusher %s error (%s); reconnect in %.0fs",
                                  self.slug, exc, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, RECONNECT_MAX_SEC)
        self.disconnect_reason = self.disconnect_reason or "stopped"

    def _connect_and_read(self) -> None:
        if self.chatroom_id is None:
            config = resolve_chat_config(self.slug)
            self.chatroom_id = config.get("chatroom_id")
            # Kick gives the stream start in the live payload — adopt it when
            # the watchdog did not already have one.
            start = config.get("start_time")
            if start and self.stream_start_ts is None:
                self.stream_start_ts = float(start) * 1000.0
            if not self.title and config.get("title"):
                self.title = config["title"]
        if not self.chatroom_id:
            raise RuntimeError(f"no chatroom id for kick channel {self.slug}")

        url = negotiate_transport(self.chatroom_id, self.client_id)
        token = connection_token(self.client_id)
        ws = WSClient(url, origin="https://kick.com")
        self._ws = ws
        try:
            try:
                ws.connect()
            except WSHandshakeRefused as exc:
                raise RealtimeRefused(str(exc)) from exc
            self._send(ws, {"id": 1, "connect": {"token": token, "name": "js",
                                                 "version": "5.0.0"}})
            self._await_reply(ws, 1, "connect")
            self._send(ws, {"id": 2, "subscribe": {
                "channel": CHAT_CHANNEL.format(self.chatroom_id)}})
            self._await_reply(ws, 2, "subscribe")
            self._log.info("kick pusher subscribed to chatrooms.%s.v2 (%s)",
                           self.chatroom_id, url)
            while not self.stop_requested():
                self._consume(ws)
        finally:
            self._ws = None
            try:
                ws.close()
            except Exception:
                logger.debug("kick_realtime: swallowed in a best-effort path", exc_info=True)

    # -- socket plumbing ---------------------------------------------------

    @staticmethod
    def _send(ws: WSClient, command: dict) -> None:
        ws.send_text(json.dumps(command, separators=(",", ":")))

    def _frames(self, ws: WSClient):
        """Yield parsed frames line by line; answer the server's `{}` ping."""
        for line in ws.recv_text(timeout=READ_TIMEOUT_SEC).split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if not obj:  # Centrifugo ping: `{}` in, `{}` out
                self._send(ws, {})
                continue
            yield obj

    def _await_reply(self, ws: WSClient, cmd_id: int, what: str) -> dict:
        """Read until the reply to `cmd_id`; a refusal raises, else returns it."""
        while True:
            for obj in self._frames(ws):
                if obj.get("id") != cmd_id:
                    continue
                error = obj.get("error")
                if isinstance(error, dict):
                    _refuse(error, what)
                return obj

    def _consume(self, ws: WSClient) -> None:
        for obj in self._frames(ws):
            error = obj.get("error")
            if isinstance(error, dict):
                _refuse(error, "socket")
            push = obj.get("push")
            if not isinstance(push, dict):
                continue
            disconnect = push.get("disconnect")
            if isinstance(disconnect, dict):
                # Server-initiated (token expired, restart): a fresh token on
                # the next dial is the fix, so this is retryable, not refused.
                raise RuntimeError(
                    f"server disconnect {disconnect.get('code')}: "
                    f"{str(disconnect.get('reason') or '').strip()}".rstrip(": "))
            pub = push.get("pub")
            data = pub.get("data") if isinstance(pub, dict) else None
            if isinstance(data, dict) and str(data.get("event") or "") == CHAT_EVENT:
                row = parse_chat_event(obj, self.stream_start_ts)
                if row:
                    self.handle_row(row)


def _refuse(error: dict, what: str) -> None:
    """Raise for a Centrifugo error reply; a token error is retryable."""
    code = error.get("code")
    detail = f"{what} error {code}"
    message = str(error.get("message") or "").strip()
    if message:
        detail += f": {message}"
    if code in _TOKEN_ERROR_CODES:
        raise RuntimeError(detail)
    raise RealtimeRefused(detail)


# ---------------------------------------------------------------------------
# canonical_key — identical copy in twitch_irc.py / kick_realtime.py / yt_live.py
# (Main's cross-platform dedupe contract; keep the three copies the same).
# ---------------------------------------------------------------------------

def _canonical_key(title: str, started_at: Optional[str]) -> str:
    """Normalized title + UTC date: NFKD → drop combining marks → lower →
    runs of [^0-9a-z] → '-' → strip → '|' + YYYY-MM-DD (empty title → 'untitled')."""
    t = unicodedata.normalize("NFKD", title or "")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"[^0-9a-z]+", "-", t.lower()).strip("-")
    if not t:
        t = "untitled"
    day = _utc_date(started_at)
    return f"{t}|{day}" if day else t


def _utc_date(started_at: Optional[str]) -> Optional[str]:
    """UTC YYYY-MM-DD from an ISO string or a numeric epoch (s/ms)."""
    value = started_at
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 10_000_000_000:  # epoch ms
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------

def _int_or_none(value) -> Optional[int]:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _float_or_none(value) -> Optional[float]:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _created_at_ms(value) -> Optional[float]:
    """Kick created_at is ISO-8601 (UTC, Z or +00:00); tolerate numeric epochs."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts if ts > 10_000_000_000 else ts * 1000.0  # s → ms
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() * 1000.0


def _iso_from_epoch_ms(ms: Optional[float]) -> Optional[str]:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(timespec="seconds")


# Module self-check: the real frame captured 2026-11-19 (chatroom 668) parses,
# non-chat publications are ignored, canonical key holds. No network.
_PUSH = json.dumps({"push": {"channel": "chatrooms.668.v2", "pub": {"data": {
    "event": CHAT_EVENT,
    "data": json.dumps({
        "id": "6c0b91ae", "chatroom_id": 668, "content": "[emote:37226:KEKW]",
        "type": "message", "created_at": "2026-11-19T04:25:04+00:00",
        "sender": {"id": 100715279, "username": "Scrotal_Malware",
                   "identity": {"badges": [], "badges_v2": [{"name": "level"}]}},
    }, separators=(",", ":")),
}}}}, separators=(",", ":"))
_row = parse_chat_event(_PUSH, _created_at_ms("2026-11-19T04:24:59+00:00"))
assert _row is not None
assert _row["username"] == "Scrotal_Malware" and _row["user_id"] == 100715279
assert _row["text"] == "[emote:37226:KEKW]"
assert abs(_row["offset_sec"] - 5.0) < 1e-9, _row
assert _row["ts"] == "2026-11-19T04:25:04+00:00"
assert _row["badges"] == [{"name": "level"}], _row["badges"]
_BARE = ('{"id":"x","content":"hi","created_at":"2026-11-19T04:25:10+00:00",'
         '"sender":{"id":2,"username":"old"}}')
_row2 = parse_chat_event(_BARE, _created_at_ms("2026-11-19T04:25:00+00:00"))
assert _row2 is not None and _row2["username"] == "old" and _row2["text"] == "hi"
assert abs(_row2["offset_sec"] - 10.0) < 1e-9
assert parse_chat_event('{"push":{"channel":"chatrooms.668.v2","pub":{"data":'
                        '{"event":"App\\\\Events\\\\UserBannedEvent","data":"{}"}}}}') is None
assert parse_chat_event("{}") is None and parse_chat_event("not json") is None
assert _canonical_key("Último dia do Mundial!", "2026-08-01T22:30:00Z") == \
    "ultimo-dia-do-mundial|2026-08-01"
assert _canonical_key("Stream!", 1750000000) == "stream|2025-06-15"
