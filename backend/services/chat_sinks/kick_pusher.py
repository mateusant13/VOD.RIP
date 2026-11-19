

offset_sec = (msg created_at − stream_start) / 1000, anchored on the first
seen message when the stream start is unknown (ChatSink.handle_row).
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from datetime import datetime, timezone
from typing import Optional

from services.chat_sinks.base import ChatSink

logger = logging.getLogger(__name__)

CHAT_EVENT = "App\\Events\\ChatMessageEvent"
RECONNECT_BASE_SEC = 3.0
RECONNECT_MAX_SEC = 60.0



    MEASURED 2026-11-19 in `tmp/devall-restart.log`: 2 955 `subscribed` lines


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



    """
    try:
        try:
            return None
        return None
    identity = sender.get("identity") if isinstance(sender.get("identity"), dict) else {}
        "offset_sec": ((created_ms - stream_start_ms) / 1000.0
                       if (created_ms is not None and stream_start_ms is not None)
                       else None),
        "user_id": _int_or_none(user_id) if user_id is not None else None,
        "ts": _iso_from_epoch_ms(created_ms),
    }


class KickPusherSink(ChatSink):
    platform = "kick"

        super().__init__(**kwargs)
        self.slug = (slug or self.channel).strip()
        self.chatroom_id: Optional[int] = None
        self._ws: Optional[WSClient] = None

    def _interrupt(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                logger.debug("kick_pusher: swallowed in a best-effort path", exc_info=True)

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
                # Refused handshake: retrying is the same refusal, so the sink
                # closes once with the server's own words. Bounded wait, named
                # reason — never an unbounded reconnect storm.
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

        ws = WSClient(url, origin="https://kick.com")
        self._ws = ws
        try:
            while not self.stop_requested():
        finally:
            self._ws = None
            try:
                ws.close()
            except Exception:
                logger.debug("kick_pusher: swallowed in a best-effort path", exc_info=True)


# ---------------------------------------------------------------------------
# canonical_key — identical copy in twitch_irc.py / kick_pusher.py / yt_live.py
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


assert _row is not None
assert abs(_row["offset_sec"] - 5.0) < 1e-9, _row
assert _row2 is not None and _row2["username"] == "old" and _row2["text"] == "hi"
assert abs(_row2["offset_sec"] - 10.0) < 1e-9
assert _canonical_key("Último dia do Mundial!", "2026-08-01T22:30:00Z") == \
    "ultimo-dia-do-mundial|2026-08-01"
assert _canonical_key("Stream!", 1750000000) == "stream|2025-06-15"
