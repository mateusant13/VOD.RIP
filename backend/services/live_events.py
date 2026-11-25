"""ONE SSE connection for the whole app: live chat + live captions muxed.

WHY (measured 2026-11-19 on this box, owner report "cliquei em livestreams e
ta carregando pra sempre"):

Chrome allows SIX HTTP/1.1 sockets per origin. The app, the API and every media
request share ``localhost:7897``, and each live popup held PERMANENT
``EventSource``s: one chat stream per platform the channel is live on (up to 3)
plus the caption stream. With two or three popups open the origin was saturated
by streams that never end:

  * probes 4 and 5 of a 6-request burst reached the server **2 min late** while
    the server answered each in <1 ms (log: a frame at `21:06:21Z` delivered at
    `21:08:21Z`; `GET /api/health` — a 4 ms endpoint measured at 0.004 s idle —
    hung 120 s from a page with 3 popups);
  * `POST /api/preview/live` took 12 734 ms client-side for a session the server
    created in 70 ms, and the new popup's ``<video>`` stayed `readyState=0`
    with `duration=NaN` — no frame, ever. That IS "carregando pra sempre".

So the socket count, not the backend, is the defect. This module keeps ONE
long-lived stream per page and multiplexes every chat/caption subscription over
it; the client sends its desired set and receives only the difference.

Wire contract (parsed by ``src/lib/liveEvents.ts``):

  event: chat     data: {"platform","channel","rows":[{username,text,...}]}
  event: caption  data: {"platform","channel","block":{text,start,end,...}}
  event: offline  data: {"platform","channel"}   -- caption worker ended
  event: error    data: {"platform","channel","detail"}  -- caption refused
  ": keepalive"                                  -- comment, every 15 s idle

``POST subs`` then ``GET stream`` is the order the client uses; a ``GET``
without a prior ``POST`` yields a valid (empty) stream so an EventSource
auto-reconnect never fails, and the client re-sends its subscription set on
every ``open``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from typing import Any

logger = logging.getLogger(__name__)

PLATFORMS = ("twitch", "kick", "youtube")
CAPTION_LANGS = ("pt", "en", "es")

#: Chat sink factory kwargs per platform (also used by /chat/history).
CHAT_PLATFORM_KWARG = {"twitch": "login", "kick": "slug", "youtube": "handle"}

_CHAT_FLUSH_INTERVAL_SEC = 1.0  # live panel needs near-real-time, not the 5s archive cadence
_CHAT_FLUSH_MAX_ROWS = 20

#: Bounded per-session egress queue. A viewer that stops reading (frozen tab,
#: closed lid) drops frames instead of back-pressuring a chat sink or the ASR
#: worker; ~30 s of chat at the flush cadence.
OUT_QUEUE_MAX = 512
#: Idle keepalive cadence — the 15 s the two retired endpoints used.
KEEPALIVE_SEC = 15.0
#: A session whose stream dropped stays alive this long so a network blip does
#: not tear down a running ASR pipeline (a caption restart re-reads models).
ATTACH_GRACE_SEC = 20.0


# ---------------------------------------------------------------------------
# Chat fan-out (one upstream socket per channel, many viewer queues)
# ---------------------------------------------------------------------------


def build_viewer_chat_sink(platform: str, slug: str, push) -> Any:
    """Create a per-viewer chat sink whose flushes forward rows to ``push``.

    Mirrors the archive watchdog's sink factory (login/slug/handle per
    platform) but with a viewer-scoped video_id and a flush callback instead
    of the archive writer. Lazy-imported so this module never pulls chat-sink
    deps (websockets/yt-dlp) into the app boot path unless a stream is open.
    """
    from services.chat_sinks import SINKS

    cls = SINKS[platform]
    kwargs = {
        "video_id": f"viewer-{platform}-{slug}-{uuid.uuid4().hex[:8]}",
        "channel": slug,
        "title": "",
        "stream_start_ts": None,
        "flush_interval": _CHAT_FLUSH_INTERVAL_SEC,
        "flush_max": _CHAT_FLUSH_MAX_ROWS,
        "flush_cb": push,
    }
    kwargs[CHAT_PLATFORM_KWARG[platform]] = slug
    return cls(**kwargs)


class ChatFanout:
    """Ref-counted fan-out of one shared ChatSink to many viewer queues.

    First subscriber builds the sink and starts it; each flush broadcasts the
    row batch to every subscribed queue. Last unsubscribe stops the shared sink
    and the fanout drops out of the registry, so no upstream socket or daemon
    thread outlives the viewers.
    """

    def __init__(self, platform: str, slug: str, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self._refcount = 0
        self._subscribers: set[asyncio.Queue] = set()
        self._sink: Any = None  # built lazily on first subscriber
        self._sink_lock = threading.Lock()
        self._platform = platform
        self._slug = slug

    def _broadcast(self, rows) -> int:
        # Runs on the sink's flush thread — hop to the loop, then fan the batch
        # out to every subscriber queue. Returning len(rows) keeps the ChatSink
        # base flush accounting correct.
        with self._sink_lock:
            targets = tuple(self._subscribers)
        if targets:
            self.loop.call_soon_threadsafe(
                lambda: [q.put_nowait(rows) for q in targets if not q.full()]
            )
        return len(rows)

    def start(self) -> None:
        """Bump the refcount; start the shared sink on the first viewer."""
        with self._sink_lock:
            if self._refcount == 0:
                sink = build_viewer_chat_sink(self._platform, self._slug, self._broadcast)
                self._sink = sink
                sink.start()
            self._refcount += 1

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=OUT_QUEUE_MAX)
        with self._sink_lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        """Drop a viewer; stop + unregister the shared sink on the last one."""
        with self._sink_lock:
            self._subscribers.discard(q)
            self._refcount -= 1
            last = self._refcount <= 0
            sink = self._sink
            if last:
                self._sink = None
        if last and sink is not None:
            sink.stop()
            with _CHAT_FANOUT_LOCK:
                _CHAT_FANOUT.pop((self._platform, self._slug), None)


_CHAT_FANOUT_LOCK = threading.Lock()
_CHAT_FANOUT: dict[tuple[str, str], ChatFanout] = {}


def get_chat_fanout(platform: str, slug: str, loop: asyncio.AbstractEventLoop) -> ChatFanout:
    key = (platform, slug)
    with _CHAT_FANOUT_LOCK:
        fanout = _CHAT_FANOUT.get(key)
        if fanout is None:
            fanout = ChatFanout(platform, slug, loop)
            _CHAT_FANOUT[key] = fanout
        return fanout


# ---------------------------------------------------------------------------
# Per-page multiplexer
# ---------------------------------------------------------------------------


class _Sub:
    """One chat or caption subscription inside a mux session."""

    __slots__ = ("kind", "platform", "channel", "lang", "queue", "fanout", "captioner", "task")

    def __init__(self, kind: str, platform: str, channel: str, lang: str | None = None):
        self.kind = kind
        self.platform = platform
        self.channel = channel
        self.lang = lang
        self.queue: asyncio.Queue | None = None
        self.fanout: ChatFanout | None = None
        self.captioner: Any = None
        self.task: asyncio.Task | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.kind, self.platform, self.channel)


async def _caption_refusal(platform: str, channel: str) -> str | None:
    """None when a caption stream may start, else the reason to report.

    Same gates the retired ``GET /live/captions`` enforced, except the outcome
    is a per-subscription ``error`` frame instead of a 503 for the whole page:
    the mux carries chat too, and one refused caption source must not kill the
    panel's chat. The ASR runtime download is tied to this explicit request,
    not to app startup or the cheap ``/captions/available`` probe.
    """
    try:
        from services.plugin_registry import is_enabled

        if not is_enabled("live-subtitles"):
            return "live-subtitles plugin is disabled"
    except Exception:  # noqa: BLE001 - an unreadable registry is a refusal, not a crash
        return "live-subtitles plugin is disabled"
    from services.asr_runtime import ensure_runtime

    try:
        await asyncio.to_thread(ensure_runtime)
    except Exception as exc:  # noqa: BLE001 - surface the reason to the panel
        return str(exc) or "ASR runtime is unavailable"
    return None


class MuxSession:
    """One page's multiplexed stream: a subscription set + one egress queue.

    Every mutation runs on the event loop, so the sub table needs no lock; the
    fanout/captioner registries it touches carry their own.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.cid = uuid.uuid4().hex
        self.out: asyncio.Queue = asyncio.Queue(maxsize=OUT_QUEUE_MAX)
        self.attached = 0
        self.closed = False
        self._subs: dict[tuple[str, str, str], _Sub] = {}
        self._close_timer: asyncio.TimerHandle | None = None
        self._arm_close_timer()

    # -- attachment ------------------------------------------------------

    def _arm_close_timer(self) -> None:
        self._cancel_close_timer()
        try:
            self._close_timer = self.loop.call_later(ATTACH_GRACE_SEC, self.close)
        except RuntimeError:  # loop already closed (shutdown)
            self._close_timer = None

    def _cancel_close_timer(self) -> None:
        if self._close_timer is not None:
            self._close_timer.cancel()
            self._close_timer = None

    def attach(self) -> None:
        """A stream connection came up (or came back): hold the session open."""
        self.attached += 1
        self._cancel_close_timer()

    def detach(self) -> None:
        """A stream connection dropped: keep the session briefly for reconnects."""
        self.attached = max(0, self.attached - 1)
        if self.attached == 0:
            self._arm_close_timer()

    # -- subscriptions ---------------------------------------------------

    async def set_subs(self, desired: list[dict]) -> int:
        """Replace the subscription set; returns how many are active.

        Diff-based and idempotent: resending the same set touches nothing, so
        a popup re-render (or an EventSource reconnect re-sending its set)
        never restarts a captioner — which would tear down the ASR pipeline —
        or a chat sink, which would drop the upstream socket.
        """
        if self.closed:
            return 0
        wanted: dict[tuple[str, str, str], dict] = {}
        for spec in desired or []:
            if not isinstance(spec, dict):
                continue
            kind = str(spec.get("kind") or "").strip().lower()
            platform = str(spec.get("platform") or "").strip().lower()
            channel = str(spec.get("channel") or "").strip().lower()
            if not channel or platform not in PLATFORMS:
                continue
            if kind == "chat":
                wanted[(kind, platform, channel)] = {"lang": None}
            elif kind == "caption":
                raw_lang = spec.get("lang")
                lang = str(raw_lang).strip().lower() if raw_lang else None
                if lang is not None and lang not in CAPTION_LANGS:
                    continue
                wanted[(kind, platform, channel)] = {"lang": lang}

        for key in [k for k in self._subs if k not in wanted]:
            self._drop(self._subs.pop(key))

        for key, spec in wanted.items():
            existing = self._subs.get(key)
            if existing is not None:
                lang = spec["lang"]
                if key[0] == "caption" and lang is not None and existing.lang != lang:
                    # Same contract the retired endpoint had: the LAST explicit
                    # lang wins for the shared captioner; None keeps it.
                    existing.lang = lang
                    try:
                        if existing.captioner is not None:
                            existing.captioner.acquire(lang)
                    except Exception:  # noqa: BLE001 - a lang change must not kill the stream
                        logger.debug("live_events: caption lang change failed", exc_info=True)
                continue
            await self._create(key[0], key[1], key[2], spec["lang"])
        return len(self._subs)

    async def _create(self, kind: str, platform: str, channel: str, lang: str | None) -> None:
        sub = _Sub(kind, platform, channel, lang)
        try:
            if kind == "chat":
                fanout = get_chat_fanout(platform, channel, self.loop)
                # start() BEFORE subscribe(): the sink must exist before the
                # queue can receive a flush, and the refcount pairs with the
                # unsubscribe in _release.
                fanout.start()
                sub.fanout = fanout
                sub.queue = fanout.subscribe()
            else:
                refusal = await _caption_refusal(platform, channel)
                if refusal is not None:
                    logger.info("live_events: caption refused for %s/%s: %s", platform, channel, refusal)
                    self._emit(
                        "sub-error",
                        {"platform": platform, "channel": channel, "detail": refusal},
                    )
                    return
                from services.live_captions import get_captioner

                captioner = get_captioner(platform, channel, self.loop)
                if captioner is None:
                    # Concurrent-captioner cap — same refusal the endpoint had,
                    # reported per-sub instead of failing the whole stream.
                    self._emit(
                        "sub-error",
                        {
                            "platform": platform,
                            "channel": channel,
                            "detail": "too many active caption streams — try again later",
                        },
                    )
                    return
                captioner.acquire(lang)
                sub.captioner = captioner
                sub.queue = captioner.subscribe()
        except Exception as exc:  # noqa: BLE001 - one bad sub must not kill the page's stream
            logger.warning("live_events: subscribe failed for %s/%s/%s", kind, platform, channel, exc_info=True)
            self._release(sub)
            self._emit("sub-error", {"platform": platform, "channel": channel, "detail": str(exc)})
            return

        self._subs[sub.key] = sub
        sub.task = self.loop.create_task(self._pump(sub))

    def _retire(self, sub: _Sub) -> None:
        """Remove a finished sub from the table and release its resources."""
        if self._subs.get(sub.key) is sub:
            self._subs.pop(sub.key, None)
        self._release(sub)

    def _drop(self, sub: _Sub) -> None:
        if sub.task is not None:
            sub.task.cancel()
            sub.task = None
        self._release(sub)

    @staticmethod
    def _release(sub: _Sub) -> None:
        try:
            if sub.fanout is not None and sub.queue is not None:
                sub.fanout.unsubscribe(sub.queue)
            elif sub.captioner is not None and sub.queue is not None:
                sub.captioner.unsubscribe(sub.queue)
        except Exception:  # noqa: BLE001 - teardown must never raise
            logger.debug("live_events: unsubscribe failed", exc_info=True)
        finally:
            if sub.captioner is not None:
                try:
                    sub.captioner.release()
                except Exception:  # noqa: BLE001
                    logger.debug("live_events: captioner release failed", exc_info=True)
            sub.fanout = None
            sub.captioner = None
            sub.queue = None

    # -- egress ----------------------------------------------------------

    def _emit(self, event: str, data: dict) -> None:
        frame = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        try:
            self.out.put_nowait(frame)
        except asyncio.QueueFull:
            # A viewer that stopped reading: drop, never block a chat sink or
            # the ASR worker behind one frozen tab.
            pass

    async def _pump(self, sub: _Sub) -> None:
        """Forward one subscription's events into the session egress queue."""
        queue = sub.queue
        if queue is None:  # released before the pump was cancelled
            return
        base = {"platform": sub.platform, "channel": sub.channel}
        try:
            while True:
                item = await queue.get()
                if sub.kind == "chat":
                    self._emit("chat", {**base, "rows": item})
                else:
                    event, data = item
                    if event == "offline":
                        self._emit("offline", base)
                        # Retire the sub: a client resend of the same set must
                        # BUILD a fresh captioner, not diff to a no-op against
                        # the dead one (that is the difference between a
                        # recovering caption stream and a silent one).
                        self._retire(sub)
                        return
                    self._emit("caption", {**base, "block": data})
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a broken queue ends this sub, not the page
            logger.debug("live_events: pump stopped", exc_info=True)

    # -- lifecycle -------------------------------------------------------

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._cancel_close_timer()
        for sub in self._subs.values():
            self._drop(sub)
        self._subs.clear()
        with _MUX_LOCK:
            if _MUX.get(self.cid) is self:
                _MUX.pop(self.cid, None)


_MUX_LOCK = threading.Lock()
_MUX: dict[str, MuxSession] = {}


def get_mux_session(cid: str) -> MuxSession | None:
    """The live session registered under ``cid``, or None."""
    with _MUX_LOCK:
        session = _MUX.get(cid)
    if session is None or session.closed:
        return None
    return session


def attach_mux_session(mux_id: str, loop: asyncio.AbstractEventLoop) -> MuxSession:
    """Return the page's session, creating it when ``mux_id`` is new."""
    with _MUX_LOCK:
        session = _MUX.get(mux_id)
        if session is None or session.closed:
            session = MuxSession(loop)
            session.cid = mux_id
            _MUX[mux_id] = session
        return session
