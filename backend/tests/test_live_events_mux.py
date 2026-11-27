"""The page's single multiplexed live stream (services/live_events.py).

WHY these tests exist: measured 2026-11-19 the per-popup caption/chat
``EventSource``s exhausted Chrome's six sockets per origin for ``localhost:7897``
and froze the app (a 70 ms preview POST took 12.7 s client-side, ``/api/health``
hung 120 s, the new ``<video>`` never left ``readyState=0``). The regression that
matters is therefore not "a frame arrives" but the two invariants the old design
broke:

  * ONE stream serves every chat + caption subscription of a page;
  * a repeated subscription set never restarts a chat sink or a captioner
    (a restart tears down the upstream socket and re-reads 1.6 GB of ASR
    models), while a DEAD sub is rebuilt on the next resend.
"""

import asyncio
import json

import pytest

# ---------------------------------------------------------------------------
# Fakes for the leaves only (the sink factory and the captioner), never for the
# resolver under test.
# ---------------------------------------------------------------------------


class _FakeSink:
    built = 0
    started = 0
    stopped = 0
    last = None

    def __init__(self, platform, slug, push):
        type(self).built += 1
        type(self).last = self
        self.platform = platform
        self.slug = slug
        self.push = push
        self.video_id = f"viewer-{platform}-{slug}-test"

    def start(self):
        type(self).started += 1

    def stop(self, timeout=None):
        type(self).stopped += 1

    def emit(self, rows):
        self.push(rows)

    @classmethod
    def reset(cls):
        cls.built = cls.started = cls.stopped = 0
        cls.last = None


class _FakeCaptioner:
    instances = 0

    def __init__(self, platform, channel):
        type(self).instances += 1
        self.platform = platform
        self.channel = channel
        self.refcount = 0
        self.acquired = []
        self.released = 0
        self.queue = None

    def acquire(self, lang=None):
        self.refcount += 1
        self.acquired.append(lang)

    def subscribe(self):
        self.queue = asyncio.Queue()
        return self.queue

    def unsubscribe(self, q):
        self.queue = None

    def release(self):
        self.refcount -= 1
        self.released += 1

    def emit(self, event, data):
        assert self.queue is not None, "emit after unsubscribe"
        self.queue.put_nowait((event, data))


@pytest.fixture()
def mux(monkeypatch):
    """A mux module whose leaves are fakes; registries reset per test."""
    from services import live_events

    _FakeSink.reset()
    _FakeCaptioner.instances = 0
    captioners: dict = {}

    monkeypatch.setattr(
        live_events,
        "build_viewer_chat_sink",
        lambda platform, slug, push: _FakeSink(platform, slug, push),
    )

    def _get_captioner(platform, channel, loop):
        return captioners.setdefault((platform, channel), _FakeCaptioner(platform, channel))

    monkeypatch.setattr("services.live_captions.get_captioner", _get_captioner)
    # The caption gate + ASR runtime probe are the leaves; the test drives the
    # mux's own add/drop/emit logic, not the model downloader.
    monkeypatch.setattr("services.plugin_registry.is_enabled", lambda pid: True)
    monkeypatch.setattr("services.asr_runtime.ensure_runtime", lambda progress=None: None)
    monkeypatch.setattr(live_events, "_CHAT_FANOUT", {})
    monkeypatch.setattr(live_events, "_MUX", {})
    monkeypatch.setattr(live_events, "ATTACH_GRACE_SEC", 0.05)
    return live_events, captioners


async def _frames(session, count: int, timeout: float = 5.0) -> list:
    out = []
    for _ in range(count):
        frame = await asyncio.wait_for(session.out.get(), timeout=timeout)  # fail-fast-ok: session.get() is an in-process mapping/queue access, not an HTTP request
        event, data = frame.split("\n")[0][len("event: "):], frame.split("\n")[1][len("data: "):]
        out.append((event, json.loads(data)))
    return out


# ---------------------------------------------------------------------------
# Two subscriptions, ONE socket
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_chat_and_caption_share_one_session_and_one_fanout(mux):
    """A chat sub and a caption sub of the same page ride one MuxSession, and
    the chat fanout is shared across the page's popups."""
    live_events, captioners = mux
    loop = asyncio.get_running_loop()
    session = live_events.attach_mux_session("page-1", loop)
    session.attach()

    active = await session.set_subs(
        [
            {"kind": "chat", "platform": "twitch", "channel": "alanzoka"},
            {"kind": "caption", "platform": "twitch", "channel": "alanzoka", "lang": "pt"},
        ]
    )
    assert active == 2
    assert _FakeSink.built == 1 and _FakeSink.started == 1
    assert captioners[("twitch", "alanzoka")].acquired == ["pt"]

    # One chat flush becomes ONE batched frame naming its platform + channel.
    _FakeSink.last.emit([{"username": "a", "text": "oi"}, {"username": "b", "text": "ea"}])
    captioners[("twitch", "alanzoka")].emit("caption", {"text": "olá", "start": 1.0, "end": 2.0})

    # Two independent pumps -> the arrival order of the two kinds is not
    # contractual; the FRAME CONTENT is.
    frames = {event: data for event, data in await _frames(session, 2)}
    assert set(frames) == {"chat", "caption"}
    assert frames["chat"]["platform"] == "twitch" and frames["chat"]["channel"] == "alanzoka"
    assert [r["text"] for r in frames["chat"]["rows"]] == ["oi", "ea"]
    assert frames["caption"] == {
        "platform": "twitch",
        "channel": "alanzoka",
        "block": {"text": "olá", "start": 1.0, "end": 2.0},
    }


@pytest.mark.anyio
async def test_resending_the_same_set_restarts_nothing(mux):
    """Idempotent set: a re-render / EventSource reconnect re-sends the same
    topics and must NOT restart the chat sink or the caption pipeline (that is
    a 1.6 GB model re-read per popup render)."""
    live_events, captioners = mux
    session = live_events.attach_mux_session("page-2", asyncio.get_running_loop())
    subs = [
        {"kind": "chat", "platform": "kick", "channel": "srdoglol"},
        {"kind": "caption", "platform": "kick", "channel": "srdoglol"},
    ]
    assert await session.set_subs(subs) == 2
    sink = _FakeSink.last
    captioner = captioners[("kick", "srdoglol")]

    # Identical resend, twice.
    assert await session.set_subs([dict(s) for s in subs]) == 2
    assert await session.set_subs([dict(s) for s in subs]) == 2

    assert _FakeSink.built == 1 and _FakeSink.started == 1
    assert _FakeSink.last is sink
    assert captioner.acquired == [None]        # acquire called once
    assert captioner.released == 0             # never torn down
    assert sink is _FakeSink.last


@pytest.mark.anyio
async def test_removing_a_topic_releases_only_that_topic(mux):
    """Dropping the caption topic releases the captioner refcount and leaves
    the chat subscription (and its upstream socket) running."""
    live_events, captioners = mux
    session = live_events.attach_mux_session("page-3", asyncio.get_running_loop())
    await session.set_subs([
        {"kind": "chat", "platform": "twitch", "channel": "gaules"},
        {"kind": "caption", "platform": "twitch", "channel": "gaules"},
    ])
    captioner = captioners[("twitch", "gaules")]

    assert await session.set_subs([{"kind": "chat", "platform": "twitch", "channel": "gaules"}]) == 1
    assert captioner.released == 1
    assert _FakeSink.stopped == 0  # chat untouched

    assert await session.set_subs([]) == 0
    assert _FakeSink.stopped == 1  # last chat viewer leaves -> upstream socket closes


@pytest.mark.anyio
async def test_offline_retires_the_sub_so_a_resend_rebuilds_it(mux):
    """A confirmed offline ENDS the captioner, and the client's resend (the
    popup's bounded reconnect) must build a FRESH captioner — diffing to a
    no-op against the dead one would leave a silently dead caption stream."""
    live_events, captioners = mux
    session = live_events.attach_mux_session("page-4", asyncio.get_running_loop())
    subs = [{"kind": "caption", "platform": "twitch", "channel": "cellbit"}]
    await session.set_subs(subs)
    first = captioners[("twitch", "cellbit")]

    first.emit("offline", {})
    frames = await _frames(session, 1)
    assert frames[0] == ("offline", {"platform": "twitch", "channel": "cellbit"})
    assert first.released == 1

    # The next resend (same topic) must CREATE, not diff.
    await session.set_subs(subs)
    second = captioners[("twitch", "cellbit")]
    assert second is first and second.acquired == [None, None]  # same registry entry, re-acquired
    assert second.refcount == 1


@pytest.mark.anyio
async def test_caption_gate_refusal_is_a_frame_not_a_dead_page(mux, monkeypatch):
    """Plugin gate off: the chat subscription of the SAME page still works and
    the refusal arrives as one ``sub-error`` frame (the retired endpoint 503'd
    the whole connection, which would have taken chat down with it)."""
    live_events, _captioners = mux
    monkeypatch.setattr("services.plugin_registry.is_enabled", lambda pid: False)
    session = live_events.attach_mux_session("page-5", asyncio.get_running_loop())

    await session.set_subs([
        {"kind": "chat", "platform": "twitch", "channel": "alanzoka"},
        {"kind": "caption", "platform": "twitch", "channel": "alanzoka"},
    ])
    frames = await _frames(session, 1)
    assert frames[0][0] == "sub-error"
    assert frames[0][1]["channel"] == "alanzoka"
    # The detail names the gate that refused; it is a diagnostic, not copy —
    # do not pin the plugin id (live-captions is now the alias of live-subtitles).
    assert "disabled" in frames[0][1]["detail"]

    # Chat is unaffected by the caption refusal.
    _FakeSink.last.emit([{"username": "a", "text": "still here"}])
    frames = await _frames(session, 1)
    assert frames[0][0] == "chat"


@pytest.mark.anyio
async def test_captioner_cap_hit_is_a_frame(mux, monkeypatch):
    """The concurrent-captioner cap answers one sub with a sub-error frame."""
    live_events, _captioners = mux
    monkeypatch.setattr("services.live_captions.get_captioner", lambda p, c, loop: None)
    session = live_events.attach_mux_session("page-6", asyncio.get_running_loop())

    await session.set_subs([{"kind": "caption", "platform": "kick", "channel": "x"}])
    frames = await _frames(session, 1)
    assert frames[0][0] == "sub-error"
    assert "too many" in frames[0][1]["detail"]


@pytest.mark.anyio
async def test_detach_keeps_the_session_for_the_grace_window(mux):
    """A dropped socket (reload, blip) must not kill a running captioner: the
    session survives the grace window, then closes and releases everything."""
    live_events, captioners = mux
    session = live_events.attach_mux_session("page-7", asyncio.get_running_loop())
    session.attach()
    await session.set_subs([{"kind": "caption", "platform": "twitch", "channel": "y"}])
    captioner = captioners[("twitch", "y")]

    session.detach()
    assert captioner.released == 0, "the socket dropping tore down the ASR pipeline"
    assert live_events.get_mux_session("page-7") is session

    # Reconnect inside the window reuses the same session (nothing rebuilt).
    session.attach()
    await asyncio.sleep(0.12)
    assert captioner.released == 0
    assert captioner.acquired == [None]

    session.detach()
    await asyncio.sleep(0.12)
    assert captioner.released == 1
    assert live_events.get_mux_session("page-7") is None


@pytest.mark.anyio
async def test_frames_leave_as_a_bounded_queue(mux):
    """A viewer that stops reading drops frames instead of blocking the chat
    sink thread or the ASR worker."""
    live_events, _captioners = mux
    session = live_events.attach_mux_session("page-8", asyncio.get_running_loop())
    session.attach()
    await session.set_subs([{"kind": "chat", "platform": "twitch", "channel": "z"}])
    for i in range(live_events.OUT_QUEUE_MAX + 50):
        session._emit("chat", {"platform": "twitch", "channel": "z", "rows": [{"text": str(i)}]})
    assert session.out.qsize() == live_events.OUT_QUEUE_MAX


# ---------------------------------------------------------------------------
# HTTP surface
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_subs_before_the_stream_exists_is_404(mux):
    """The client opens GET first; a POST for an unknown mux id is a clear 404
    (the client retries after ``open`` re-sends the set)."""
    from app import app as _app
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        res = await client.post("/api/live/subs", params={"mux": "nope"}, json={"subs": []}, timeout=10.0)
        assert res.status_code == 404
        res = await client.post("/api/live/subs", json={"subs": []}, timeout=10.0)
        assert res.status_code == 400


@pytest.mark.anyio
async def test_http_subs_then_stream_carries_chat_and_captions(mux):
    """End to end over the real routes: POST the set, read the SSE body."""
    from app import app as _app
    from httpx import ASGITransport, AsyncClient

    live_events, captioners = mux

    class _Request:
        async def is_disconnected(self):
            return False

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        # The client's order: GET creates the session, then POST declares.
        session = live_events.attach_mux_session("http-1", asyncio.get_running_loop())
        res = await client.post(
            "/api/live/subs",
            params={"mux": "http-1"},
            json={
                "subs": [
                    {"kind": "chat", "platform": "twitch", "channel": "alanzoka"},
                    {"kind": "caption", "platform": "twitch", "channel": "alanzoka"},
                ]
            },
         timeout=10.0)
        assert res.status_code == 200 and res.json() == {"ok": True, "active": 2}

        _FakeSink.last.emit([{"username": "u", "text": "sse"}])
        captioners[("twitch", "alanzoka")].emit("caption", {"text": "legenda", "start": 3.0, "end": 4.0})

        gen = __import__("routers.live", fromlist=["live"])._live_stream_gen(_Request(), session)
        try:
            body = await asyncio.wait_for(gen.__anext__(), timeout=5)
            second = await asyncio.wait_for(gen.__anext__(), timeout=5)
        finally:
            await gen.aclose()

    frames = {}
    for chunk in (body, second):
        event = chunk.split("\n")[0][len("event: "):]
        frames[event] = json.loads(chunk.split("\n")[1][len("data: "):])
    assert frames["chat"] == {
        "platform": "twitch",
        "channel": "alanzoka",
        "rows": [{"username": "u", "text": "sse"}],
    }
    assert frames["caption"]["block"]["text"] == "legenda"
    # Generator teardown detached the stream (grace timer armed, not a hard close).
    assert session.attached == 0
