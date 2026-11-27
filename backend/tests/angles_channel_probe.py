"""Falsifiable channel-discovery angle probes driven by ``harness/angulos.tsv``.

Every check calls the REAL functions in ``services.channel_discovery``. Only
leaves (HTTP, settings, liveness, clock, thread factory) are substituted, and
``broken=True`` injects a fault into one of those leaves so that the very same
assertion has to fail. No test framework, no stubbing of the function under
test; scratch data dirs are set before the service import.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent.parent
_ROOT = _BACKEND.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

_SCRATCH = Path(tempfile.mkdtemp(prefix="angles-channel-discovery-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_SCRATCH / "archive.db")
os.environ["VODRIP_APP_DATA"] = str(_SCRATCH / "VOD.RIP")
os.environ["VODRIP_COOKIE_DB"] = str(_SCRATCH / "cookies.db")

from services import channel_discovery as cd  # noqa: E402

CHANNEL_ID = "ch_abc"


@contextlib.contextmanager
def _patch(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield value
    finally:
        setattr(obj, name, old)


@contextlib.contextmanager
def _module(name, value):
    old = sys.modules.get(name)
    sys.modules[name] = value
    try:
        yield value
    finally:
        if old is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = old


def _resp(status=200, text=""):
    return types.SimpleNamespace(status_code=status, text=text)


def _payload(handles):
    renderers = [
        {"channelRenderer": {
            "navigationEndpoint": {"browseEndpoint": {"canonicalBaseUrl": "/@" + h}},
            "thumbnail": {"thumbnails": [{"url": "https://yt3.ggpht.com/%s=s88" % h}]},
        }}
        for h in handles
    ]
    data = {"contents": {"twoColumnSearchResultsRenderer": {"primaryContents": {
        "sectionListRenderer": {"contents": [{"itemSectionRenderer": {"contents": renderers}}]}
    }}}}
    return "var ytInitialData = " + json.dumps(data) + ";</script>"


@contextlib.contextmanager
def _http(handles=(), status=200, exc=None, payload=None):
    text = _payload(list(handles)) if payload is None else payload

    class FakeHTTP:
        def get(self, *a, **k):
            if exc is not None:
                raise exc
            return _resp(status, text)

    with _patch(cd, "_HTTP", FakeHTTP()):
        yield


class _Snapshot:
    def __init__(self, rows):
        self.saved_channels = rows

    def model_copy(self, update=None):
        return _Snapshot((update or {}).get("saved_channels", self.saved_channels))


class _Settings:
    def __init__(self, rows, raise_get=False, lose_writes=False):
        self.rows = rows
        self.raise_get = raise_get
        self.lose_writes = lose_writes
        self.saves = []
        self.cur = _Snapshot(rows)

    def get(self):
        if self.raise_get:
            raise RuntimeError("settings unavailable")
        return _Snapshot([dict(r) for r in self.cur.saved_channels])

    def save(self, cur):
        self.saves.append(cur)
        if not self.lose_writes:
            self.cur = cur


@contextlib.contextmanager
def _settings(fake):
    with _module("deps", types.SimpleNamespace(settings_mgr=fake)):
        yield


def _row(**over):
    row = {"id": CHANNEL_ID, "displayName": "Cellbit", "twitchSlug": "cellbit",
           "kickSlug": "", "youtubeSlug": ""}
    row.update(over)
    return row


@contextlib.contextmanager
def _live(mapper):
    """mapper(handle) -> info or raises."""
    with _module("services.live_capture",
                 types.SimpleNamespace(youtube_live_info=mapper)):
        yield


def _clock():
    box = {"now": 1_000_000.0}
    return box, lambda: box["now"]


# ── A3 steady-state decay ────────────────────────────────────────────────────
def a3(broken):
    cd._LAST_ATTEMPT.clear()
    with _patch(cd, "_RETRY_AFTER_SEC", -1.0 if broken else cd._RETRY_AFTER_SEC):
        got = [cd._cooldown_ok(CHANNEL_ID) for _ in range(3)]
    assert got == [True, False, False], got


# ── A4 pause then resume ─────────────────────────────────────────────────────
def a4(broken):
    cd._LAST_ATTEMPT.clear()
    cd._LAST_ATTEMPT[CHANNEL_ID] = time.time() - cd._RETRY_AFTER_SEC - 1
    with _patch(cd, "_RETRY_AFTER_SEC", 10 ** 9 if broken else cd._RETRY_AFTER_SEC):
        got = [cd._cooldown_ok(CHANNEL_ID), cd._cooldown_ok(CHANNEL_ID)]
    assert got == [True, False], got


# ── A5 freeze then thaw ──────────────────────────────────────────────────────
def a5(broken):
    box, fake_now = _clock()
    cd._LAST_ATTEMPT.clear()
    with _patch(time, "time", fake_now):
        first = cd._cooldown_ok("freeze")
        frozen = [cd._cooldown_ok("freeze") for _ in range(3)]
        if not broken:
            box["now"] += cd._RETRY_AFTER_SEC + 1
        thawed = cd._cooldown_ok("freeze")
    assert first is True and frozen == [False, False, False] and thawed is True, (first, frozen, thawed)


# ── A6 repeated toggle cycles ────────────────────────────────────────────────
def a6(broken):
    box, fake_now = _clock()
    cd._LAST_ATTEMPT.clear()
    got = []
    with _patch(time, "time", fake_now):
        for _ in range(3):
            got.append(cd._cooldown_ok("toggle"))
            got.append(cd._cooldown_ok("toggle"))
            box["now"] += 0.001 if broken else cd._RETRY_AFTER_SEC + 1
            if not broken:
                cd._LAST_ATTEMPT.clear()
    assert got == [True, False] * 3, got


# ── A7 rank jump: prefix beats contains, mirror goes last ────────────────────
def a7(broken):
    with _http(["xcellbitfan", "CellbitVODS", "CellbitLives"]), \
            _patch(cd, "_NOISE", () if broken else cd._NOISE):
        ranked = cd.search_channels("Cellbit")
    assert ranked and ranked[0] == "CellbitLives", ranked


# ── A8 switch source away from a VOD mirror ──────────────────────────────────
def a8(broken):
    calls = []

    def info(handle):
        calls.append(handle)
        return None if handle == "LiveOne" and broken else {"url": "https://live/" + handle}

    with _http(["LiveOne", "LiveTwo"]), _live(info):
        got = cd.discover_live_youtube("Live")
    assert got and got[0] == "LiveOne", (got, calls)


# ── A9 a stale slug is never overwritten ─────────────────────────────────────
def a9(broken):
    fake = _Settings([_row()], lose_writes=broken)
    with _settings(fake), _patch(cd, "discover_live_youtube", lambda n: ("FreshHandle", {})):
        first = cd.autodiscover_channel(CHANNEL_ID, claimed=True)
        second = cd.autodiscover_channel(CHANNEL_ID, claimed=True)
    assert first == "FreshHandle" and second is None, (first, second, len(fake.saves))


# ── A10 a slow/failing producer must not kill the search ─────────────────────
def a10(broken):
    def info(handle):
        if broken:
            raise TimeoutError("upstream stalled")
        return None if handle == "CellbitVODS" else {"url": "https://live/" + handle}

    with _http(["CellbitVODS", "CellbitLives"]), _live(info):
        got = cd.discover_live_youtube("Cellbit")
    assert got and got[0] == "CellbitLives", got


# ── A11 absent dependency ────────────────────────────────────────────────────
def a11(broken):
    import requests
    with _http(exc=ValueError("no network") if broken else requests.RequestException("offline")):
        offline = cd.search_channels("Cellbit")
    with _http(payload="<html>no ytInitialData</html>"):
        malformed = cd.search_channels("Cellbit")
    assert offline == [] and malformed == [], (offline, malformed)


# ── A12 concurrent callers, one attempt ──────────────────────────────────────
def a12(broken):
    cd._LAST_ATTEMPT.clear()
    starts = []

    class FakeThread:
        def __init__(self, **kw):
            self.kw = kw

        def start(self):
            starts.append(self.kw)

    fake_threading = types.SimpleNamespace(Thread=FakeThread, Lock=threading.Lock)
    gate = (lambda _id: True) if broken else cd._cooldown_ok
    with _patch(cd, "threading", fake_threading), _patch(cd, "_cooldown_ok", gate):
        threads = [threading.Thread(target=cd.request_discovery, args=(CHANNEL_ID,)) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert len(starts) == 1, starts


# ── A13 restart recovery clears the cooldown map ─────────────────────────────
def a13(broken):
    class NoClearDict(dict):
        def clear(self):
            pass

    cd._LAST_ATTEMPT = NoClearDict() if broken else {}
    cd._LAST_ATTEMPT[CHANNEL_ID] = time.time()
    assert cd._cooldown_ok(CHANNEL_ID) is False
    cd._LAST_ATTEMPT.clear()
    assert cd._cooldown_ok(CHANNEL_ID) is True


# ── A14 config change: display name wins, then twitch slug ───────────────────
def a14(broken):
    seen = []

    def discover(name):
        seen.append(name)
        return "CellbitLives", {}

    rows = [_row()]
    fake = _Settings(rows)
    with _settings(fake), _patch(cd, "discover_live_youtube", discover):
        cd.autodiscover_channel(CHANNEL_ID, claimed=True)
        fake.cur.saved_channels[0]["displayName"] = ""
        fake.cur.saved_channels[0]["twitchSlug"] = "novotwitch"
        fake.cur.saved_channels[0]["youtubeSlug"] = ""
        if broken:
            fake.cur.saved_channels[0]["displayName"] = "Cellbit"
        cd.autodiscover_channel(CHANNEL_ID, claimed=True)
    assert seen == ["Cellbit", "novotwitch"], seen


# ── A15 locale/accent normalisation ──────────────────────────────────────────
def a15(broken):
    import unicodedata
    with _patch(unicodedata, "normalize", (lambda form, s: s) if broken else unicodedata.normalize):
        got = (cd._norm("TiTiltei"), cd._norm("São Paulo"), cd._norm("a-b_c"))
    assert got == ("titiltei", "saopaulo", "abc"), got


# ── A16 liveness probes are bounded by the candidate ceiling ─────────────────
def a16(broken):
    calls = []

    def info(_handle):
        calls.append(_handle)
        return None

    with _http(["h1", "h2", "h3", "h4", "h5"]), _live(info), \
            _patch(cd, "_MAX_CANDIDATES", 99 if broken else cd._MAX_CANDIDATES):
        cd.discover_live_youtube("Whatever", limit=cd._MAX_CANDIDATES)
    assert len(calls) == 4, calls


# ── A17 silent failure stays silent ──────────────────────────────────────────
def a17(broken):
    class ExplodingLogger:
        def debug(self, *a, **k):
            raise RuntimeError("logger blew up")

    def info(_handle):
        raise TimeoutError("stalled")

    with _http(["h1"]), _live(info), \
            _patch(cd, "logger", ExplodingLogger() if broken else cd.logger):
        got = cd.discover_live_youtube("Whatever")
    assert got is None


# ── A18 mocked leaf vs a real HTTP server ────────────────────────────────────
def a18(broken):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    body = _payload(["OtherOne", "OtherTwo"] if broken
                    else ["CellbitLives", "CellbitVODS"])

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, fmt, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with _http(["CellbitLives", "CellbitVODS"]):
            mocked = cd.search_channels("Cellbit")
        with _patch(cd, "_SEARCH_URL",
                    "http://127.0.0.1:%d/q={q}" % server.server_port):
            real = cd.search_channels("Cellbit")
    finally:
        server.shutdown()
        server.server_close()
    assert mocked == real, (mocked, real)


# ── A19 wiring census ────────────────────────────────────────────────────────
def a19(broken):
    router = (_ROOT / "backend" / ("routers/downloads.py" if broken else "routers/live.py")).read_text("utf-8")
    service = (_ROOT / "backend" / "services" / "channel_discovery.py").read_text("utf-8")
    assert "request_discovery" in router and "def request_discovery" in service


# ── A20 doc vs code ──────────────────────────────────────────────────────────
def a20(broken):
    source = (_ROOT / "backend" / "services" / "channel_discovery.py").read_text("utf-8")
    with _patch(cd, "_RETRY_AFTER_SEC", 60.0 if broken else cd._RETRY_AFTER_SEC):
        assert "half hour" in source and cd._RETRY_AFTER_SEC == 1800.0


# ── A21 growth is bounded ────────────────────────────────────────────────────
def a21(broken):
    class LyingDict(dict):
        def __len__(self):
            return 0

    cd._LAST_ATTEMPT = LyingDict() if broken else {}
    for i in range(700):
        cd._cooldown_ok("id-%d" % i)
    assert sum(1 for _ in cd._LAST_ATTEMPT) <= 512, sum(1 for _ in cd._LAST_ATTEMPT)


# ── A22 error-path degradation ───────────────────────────────────────────────
def a22(broken):
    with _http(status=200 if broken else 500,
               payload=_payload(["CellbitLives"]) if broken else "<html>error</html>"):
        got = cd.search_channels("Cellbit")
    assert got == [], got


# ── A23 idempotency / ordering across two ids ────────────────────────────────
def a23(broken):
    cd._LAST_ATTEMPT = {}
    with _patch(cd, "_RETRY_AFTER_SEC", -1.0 if broken else cd._RETRY_AFTER_SEC):
        first = [cd._cooldown_ok("a"), cd._cooldown_ok("b"), cd._cooldown_ok("a")]
        second = [cd._cooldown_ok("b"), cd._cooldown_ok("a"), cd._cooldown_ok("b")]
    assert first == [True, True, False] and second == [False, False, False], (first, second)


# ── A24 router/service surface parity ────────────────────────────────────────
def a24(broken):
    name = "routers/preview.py" if broken else "routers/live.py"
    router = (_ROOT / "backend" / name).read_text("utf-8")
    service = (_ROOT / "backend" / "services" / "channel_discovery.py").read_text("utf-8")
    assert "live-status" in router and "request_discovery" in router
    assert "def autodiscover_channel" in service


_CHECKS = {name: globals()[name] for name in
           ("a3", "a4", "a5", "a6", "a7", "a8", "a9", "a10", "a11", "a12",
            "a13", "a14", "a15", "a16", "a17", "a18", "a19", "a20", "a21",
            "a22", "a23", "a24")}


def run(angle, broken=False):
    name = "a" + str(angle).upper().removeprefix("A").lower()
    fn = _CHECKS.get(name)
    if fn is None:
        return "ANGLE-%s-BROKEN: unknown angle" % angle
    try:
        fn(bool(broken))
    except BaseException as exc:  # a failed assertion IS the falsifier
        return "ANGLE-%s-BROKEN: %s: %s" % (angle, type(exc).__name__, str(exc)[:120])
    return "ANGLE-%s-OK" % angle
