#!/usr/bin/env python3
"""replay.py — record real provider bytes ONCE, replay them with zero network.

WHY: `revival/FRICTION.json` names four external waits (YouTube InnerTube,
Twitch GQL+Usher, the owner's Chrome over CDP, and the paid chat-completions
API) and one inner-loop cost. Proving "the product still parses what the
provider sends" needed a live provider, so every check was a live check, and a
lane could not run one offline. A twin is a recording of the provider's own
bytes plus a replay that feeds them back through the product's REAL parse path.

The Kick MEDIA ladder has no API-only recording: `harness/twins/media.py`
recorded it, and `verify_kick` replays it here, so this module is the single
verify surface for every twin.

WHAT IS PATCHED (leaves only — never the resolver under test):
  youtube  requests.Session.post          (youtube_innertube._player_request)
  twitch   twitch_gql_service._GQL_OPENER.open   (the module's own documented
           seam — "the twitch rate tests patch _GQL_OPENER.open")
  cdp      httpx.get                      (browser_cookie_cdp.discover / _version_url)
  ai       routers.ai._post_chat_completion      (the documented HTTP boundary:
           "Separated from _ask_llm so tests can stub the HTTP boundary")

So `innertube_extract_info`, `get_vod_playback_sync`, `discover`/`extension_loaded`
and `_ask_llm` all run their real code. Delete a field from the recording and the
arm fails; that is the point.

OFFLINE IS PROVEN, NOT ASSERTED: `_OfflineGuard` patches `socket.socket.connect`
and raises on anything that is not loopback, then reports every host the arm
actually dialled. A twin that quietly fell back to the network prints the host.

INTEGRITY: each `manifest.json` pins a source URL, `recorded_at` (UTC), byte
count and sha256 per file. Replay re-hashes before parsing, so a truncated,
edited or deleted recording fails loudly instead of replaying a lie.

USAGE
  py -3 harness/twins/media.py record kick --channel <slug>   # (media ladder)
  py -3 harness/twins/replay.py record <youtube|twitch|cdp|ai>
  py -3 harness/twins/replay.py verify <twin|all>      # rc 0 only when every arm passes

Every `verify` run is isolated into a scratch data dir (VODRIP_ARCHIVE_DB /
VODRIP_APP_DATA / VODRIP_DATA_DIR) with VODRIP_RATE_BUDGET_PRIME=0: without it
`rate_budget._maybe_prime()` reads the owner's live 17.78 GB archive DB and the
replay costs 12.6 s instead of 1.8 s (measured 2026-11-26).
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
TWINS = Path(__file__).resolve().parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

RECORD_TIMEOUT_S = 30.0
TWIN_NAMES = ("kick", "youtube", "twitch", "cdp", "ai")
KICK_RECORDER = "py -3 harness/twins/media.py record kick"


class TwinMiss(LookupError):
    """The twin has no recording for this request."""


# --------------------------------------------------------------------------- #
# manifest + integrity
# --------------------------------------------------------------------------- #
def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_entry(twin: str, name: str, **meta: Any) -> dict:
    data = (TWINS / twin / name).read_bytes()
    return {"name": name, **meta, "bytes": len(data), "sha256": _sha256(data)}


def _write_manifest(twin: str, entries: list[dict], note: str) -> Path:
    doc = {
        "schema": "vodrip.twin/v1",
        "twin": twin,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "recorder": f"py -3 harness/twins/replay.py record {twin}",
        "note": note,
        "files": entries,
    }
    path = TWINS / twin / "manifest.json"
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8", newline="\n")
    return path


class Twin:
    """One recorded twin directory, verified against its own manifest."""

    def __init__(self, name: str) -> None:
        self.twin = name
        self.dir = TWINS / name
        manifest = self.dir / "manifest.json"
        if not manifest.is_file():
            # `relative_to(ROOT)` raises ValueError when the twin dir was
            # relocated to another drive (tests, scratch twins) — the caller
            # asked about a missing fixture and gets an unrelated crash.
            try:
                shown = str(manifest.relative_to(ROOT))
            except ValueError:
                shown = str(manifest)
            raise TwinMiss(f"twin {name!r}: no {shown}")
        self.doc = json.loads(manifest.read_text(encoding="utf-8"))
        self.entries = {ent["name"]: ent for ent in self.doc["files"]}
        for ent in self.doc["files"]:
            data = (self.dir / ent["name"]).read_bytes()
            if len(data) != ent["bytes"] or _sha256(data) != ent["sha256"]:
                raise TwinMiss(
                    f"twin {name!r}: {ent['name']} does not match its manifest "
                    f"(bytes {len(data)} vs {ent['bytes']}, sha256 {_sha256(data)[:12]} "
                    f"vs {ent['sha256'][:12]}) — re-record with "
                    f"`py -3 harness/twins/replay.py record {name}`"
                )

    def raw(self, url: str, method: str = "GET") -> tuple[dict, bytes]:
        """Recorded body for a request, routed by host+path.

        Query strings vary per call (Twitch appends a random `p`), so routing on
        the full URL would miss on every second replay.
        """
        ent = self.find(url, method)
        return ent, (self.dir / ent["name"]).read_bytes()

    def by_name(self, name: str) -> tuple[dict, bytes]:
        """Explicit file selection — required when two files share one URL."""
        if name not in self.entries:
            raise TwinMiss(f"twin {self.twin!r}: no file {name!r}")
        return self.entries[name], (self.dir / name).read_bytes()

    def find(self, url: str, method: str = "GET") -> dict:
        want = urllib.parse.urlsplit(url)
        for ent in self.doc["files"]:
            have = urllib.parse.urlsplit(str(ent.get("url") or ""))
            if have.hostname != want.hostname or have.path != want.path:
                continue
            if method.upper() != str(ent.get("method") or "GET").upper():
                continue
            return ent
        raise TwinMiss(f"twin {self.twin!r}: no recording for {method} {url}")

    def summary(self, name: str) -> dict:
        ent = self.entries[name]
        return {"file": str((self.dir / name).relative_to(ROOT)).replace("\\", "/"),
                "bytes": ent["bytes"], "sha256": ent["sha256"], "url": ent.get("url")}


# --------------------------------------------------------------------------- #
# offline guard + response shims
# --------------------------------------------------------------------------- #
class _OfflineGuard:
    """Raise on any non-loopback connect, and remember what was dialled."""

    def __init__(self) -> None:
        self.hosts: list[str] = []
        self._orig = socket.socket.connect

    def __enter__(self) -> "_OfflineGuard":
        orig = self._orig

        def guarded(sock: socket.socket, address):  # noqa: ANN001 - socket internal
            host = address[0] if isinstance(address, tuple) else str(address)
            self.hosts.append(str(host))
            if str(host) not in ("127.0.0.1", "::1", "localhost"):
                raise OSError(
                    f"twin replay tried to reach {host} — a twin must be offline; "
                    "patch the leaf, not the resolver"
                )
            return orig(sock, address)

        socket.socket.connect = guarded  # type: ignore[assignment]
        return self

    def __exit__(self, *exc: object) -> None:
        socket.socket.connect = self._orig  # type: ignore[assignment]


class _Resp:
    """The `requests.Response` surface `youtube_innertube` actually reads."""

    def __init__(self, entry: dict, body: bytes) -> None:
        self.status_code = int(entry.get("status") or 200)
        self.content = body
        self.headers = {"content-type": entry.get("content_type") or "application/json"}

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8"))

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"HTTP {self.status_code}")


class _UrlOpenResp:
    """The `urllib` response surface `_GQL_OPENER.open` consumers read."""

    def __init__(self, entry: dict, body: bytes) -> None:
        self.status = int(entry.get("status") or 200)
        self._body = body
        self.headers = {"content-type": entry.get("content_type") or "application/json"}

    def read(self, _n: int | None = None) -> bytes:
        return self._body

    def __enter__(self) -> "_UrlOpenResp":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


@contextlib.contextmanager
def _patch(target: Any, name: str, value: Any):
    """Patch an attribute on a module or instance, always restored."""
    had = hasattr(target, name)
    old = getattr(target, name, None)
    setattr(target, name, value)
    try:
        yield
    finally:
        if had:
            setattr(target, name, old)
        else:
            delattr(target, name)


def _isolate() -> dict:
    """Point every data path at a scratch dir; never the owner's live archive."""
    scratch = Path(tempfile.mkdtemp(prefix="vodrip-twin-", dir=os.environ.get("TEMP")
                                    or os.environ.get("TMP") or None))
    env = {
        "VODRIP_ARCHIVE_DB": str(scratch / "archive.db"),
        "VODRIP_APP_DATA": str(scratch / "app"),
        "VODRIP_DATA_DIR": str(scratch / "data"),
        "VODRIP_RATE_BUDGET_PRIME": "0",
    }
    for key, val in env.items():
        os.environ[key] = val
    return env


# --------------------------------------------------------------------------- #
# youtube
# --------------------------------------------------------------------------- #
_YT_VIDEO_ID = "dQw4w9WgXcQ"


def record_youtube() -> int:
    """One real InnerTube player POST, captured through a Session-level recorder.

    The request goes out unmodified (same URL, same headers, same body) so the
    recording is the provider's answer to the product's own payload.
    """
    import requests

    from services import youtube_innertube as yt

    profile = yt._PROFILE_BY_NAME["ANDROID"]
    body = yt._player_body(_YT_VIDEO_ID, profile, None)
    headers = yt._merge_headers(profile, None)

    real = requests.Session.post

    def rec(self, url, **_kw):  # noqa: ANN001 - recorder
        return real(self, url, json=body, headers=headers,
                    timeout=(yt._CONNECT_TIMEOUT_SEC, yt._READ_TIMEOUT_PLAYER_SEC))

    with _patch(requests.Session, "post", rec):
        resp = requests.Session().post(yt._INNERTUBE_PLAYER_URL)
    out = TWINS / "youtube"
    out.mkdir(parents=True, exist_ok=True)
    (out / "player_android.json").write_bytes(resp.content)
    ent = _file_entry("youtube", "player_android.json", url=yt._INNERTUBE_PLAYER_URL,
                      method="POST", status=resp.status_code,
                      content_type=resp.headers.get("content-type", "application/json"),
                      client=profile.name, video_id=_YT_VIDEO_ID)
    path = _write_manifest("youtube", [ent],
                            note=f"InnerTube player answer for {profile.name} / {_YT_VIDEO_ID}. "
                                 "Replayed through innertube_extract_info with only "
                                 "requests.Session.post patched.")
    print(json.dumps({"recorded": str(path), "status": resp.status_code, "bytes": ent["bytes"]}))
    return 0 if resp.status_code == 200 else 1


class _FakeSession:
    """The transport `youtube_innertube` drives: `.post` (player), `.get` (master).

    MEASURED 2026-11-26: patching `requests.Session.post` alone left 0 recorded
    posts while the arm still "passed" — `_http_for(session)` resolves the
    session through `youtube_session.http_session_for`, which can hand back a
    `curl_cffi` session, so the patch missed the class actually used. The
    factory is the leaf that decides the transport, so that is what gets
    replaced; `_player_request`, `_resolve_profile` and `_race_profiles` all run
    their real code on top of it.
    """

    def __init__(self, ent: dict, body: bytes) -> None:
        self.headers: dict = {}
        self.ent = ent
        self.body = body

    def post(self, url, **_kw):  # noqa: ANN001 - transport
        self.headers["last_post"] = url
        return _Resp(self.ent, self.body)

    def get(self, url, **_kw):  # noqa: ANN001 - transport
        # The master playlist was not recorded: answer the product's own
        # "manifest unparsed" branch (it exposes the master URL and keeps the
        # adaptive ladder) rather than inventing a playlist.
        return _Resp({"status": 403, "content_type": "text/plain"}, b"")


def verify_youtube() -> dict:
    """Replay through `innertube_extract_info` and assert a playable format table."""
    from services import youtube_innertube as yt

    twin = Twin("youtube")
    ent, body = twin.by_name("player_android.json")
    fake = _FakeSession(ent, body)
    calls = {"post": 0}

    def fake_http(_session=None):  # noqa: ANN001 - transport factory leaf
        calls["post"] += 1
        return fake

    with _patch(yt, "_http_for", fake_http):
        info = yt.innertube_extract_info(
            f"https://www.youtube.com/watch?v={_YT_VIDEO_ID}", preview_fast=True, source="user")

    if not info:
        raise AssertionError("innertube_extract_info returned None from the recorded body")
    formats = info.get("formats") or []
    if not formats:
        raise AssertionError("no formats parsed from the recorded InnerTube body")
    if str(info.get("id")) != _YT_VIDEO_ID:
        raise AssertionError(f"video id drifted: {info.get('id')!r}")
    return {"twin": "youtube", **twin.summary("player_android.json"),
            "replayed": {"video_id": info.get("id"), "title": str(info.get("title") or "")[:60],
                         "formats": len(formats), "status": ent.get("status"),
                         "sessions": calls["post"],
                         "posts": fake.headers.get("last_post", "")}}


# --------------------------------------------------------------------------- #
# twitch
# --------------------------------------------------------------------------- #
_TWITCH_VOD_ID = "2918670556"


def record_twitch() -> int:
    """The persisted playback token + the Usher master the token unlocks."""
    import urllib.request

    from services import twitch_gql_service as t

    token_payload = json.dumps({
        "operationName": "PlaybackAccessToken",
        "variables": {"isLive": False, "login": "", "isVod": True,
                      "vodID": _TWITCH_VOD_ID, "playerType": "embed", "platform": "site"},
        "extensions": {"persistedQuery": {"version": 1,
                                          "sha256Hash": t.VOD_PLAYBACK_TOKEN_HASH}},
    }).encode("utf-8")
    gql_req = urllib.request.Request(t.TWITCH_GQL_URL, data=token_payload,
                                      headers=t._gql_headers(), method="POST")
    with urllib.request.urlopen(gql_req, timeout=RECORD_TIMEOUT_S) as resp:
        gql_body = resp.read()
    node = (json.loads(gql_body.decode("utf-8")).get("data") or {}).get(
        "videoPlaybackAccessToken") or {}
    if not node.get("signature") or not node.get("value"):
        raise SystemExit(f"twitch: no playback token for {_TWITCH_VOD_ID} "
                         f"(sub-only/removed?): {gql_body[:200]!r}")

    query = urllib.parse.urlencode({
        "allow_source": "true", "allow_audio_only": "true",
        "playlist_include_framerate": "true", "supported_codecs": "h264",
        "platform": "web", "p": "1", "nauth": node["value"],
        "nauthsig": node["signature"],
    })
    master_url = f"https://usher.ttvnw.net/vod/v2/{_TWITCH_VOD_ID}.m3u8?{query}"
    req = urllib.request.Request(master_url, headers=t.twitch_http_headers(), method="GET")
    with urllib.request.urlopen(req, timeout=RECORD_TIMEOUT_S) as resp:
        master = resp.read()

    out = TWINS / "twitch"
    out.mkdir(parents=True, exist_ok=True)
    (out / "gql_playback_token.json").write_bytes(gql_body)
    (out / "usher_master.m3u8").write_bytes(master)
    entries = [
        _file_entry("twitch", "gql_playback_token.json", url=t.TWITCH_GQL_URL,
                    method="POST", status=200, content_type="application/json",
                    vod_id=_TWITCH_VOD_ID),
        _file_entry("twitch", "usher_master.m3u8", url=master_url,
                    method="GET", status=200, content_type="application/vnd.apple.mpegurl",
                    vod_id=_TWITCH_VOD_ID),
    ]
    path = _write_manifest("twitch", entries,
                            note=f"Public anonymous VOD {_TWITCH_VOD_ID}. The Usher URL embeds "
                                 "Twitch's `nauth` token, which is an expiring playback grant for "
                                 "an already-public VOD, not a credential — replay routes on "
                                 "host+path, so the expiry cannot poison it. Re-record if Twitch "
                                 "refuses it.")
    print(json.dumps({"recorded": str(path), "bytes": [e["bytes"] for e in entries]}))
    return 0


def verify_twitch() -> dict:
    """Replay GQL+Usher through `get_vod_playback_sync` with only the opener patched."""
    from services import twitch_gql_service as t

    twin = Twin("twitch")
    gql_ent, gql_body = twin.by_name("gql_playback_token.json")
    master_ent, master_body = twin.by_name("usher_master.m3u8")

    def fake_open(req, timeout=None):  # noqa: ANN001 - the module's documented seam
        url = req.full_url if hasattr(req, "full_url") else str(req)
        path = urllib.parse.urlsplit(url).path
        if path.endswith(".m3u8"):
            return _UrlOpenResp(master_ent, master_body)
        return _UrlOpenResp(gql_ent, gql_body)

    # `_GQL_OPENER` is a SHIM INSTANCE: patching the instance attribute is not
    # re-bound like a class method, so the replacement takes (req, timeout).
    with _patch(t._GQL_OPENER, "open", fake_open):
        master_url, headers, variants = t.get_vod_playback_sync(
            _TWITCH_VOD_ID, origin="user", force_refresh=True)

    if not variants:
        raise AssertionError("no HLS variants parsed from the recorded Usher master")
    names = [str(v.get("name") or v.get("resolution") or v.get("id") or "?") for v in variants]
    if not master_url.startswith("https://usher.ttvnw.net/vod/v2/"):
        raise AssertionError(f"master url drifted: {master_url[:60]!r}")
    return {"twin": "twitch", **twin.summary("gql_playback_token.json"),
            "usher": twin.summary("usher_master.m3u8"),
            "replayed": {"variants": len(variants), "names": names[:8],
                         "master_host": urllib.parse.urlsplit(master_url).hostname,
                         "headers": len(headers)}}


# --------------------------------------------------------------------------- #
# cdp (the owner's Chrome)
# --------------------------------------------------------------------------- #
def record_cdp() -> int:
    """`/json/version` + `/json/list` from the live debug port.

    `/json/list` is REDACTED to non-page targets: a page target carries the
    owner's tab titles and URLs, and a twin must not be a transcript of his
    browsing. The extension check only needs `chrome-extension://` service
    workers, which is exactly what survives the filter.
    """
    import httpx

    from services import browser_cookie_cdp as cdp

    found = None
    for port in cdp.DEFAULT_PORTS:
        try:
            r = httpx.get(cdp._version_url(port), timeout=cdp._HTTP_TIMEOUT)
            if r.status_code != 200:
                continue
            found = (port, r.content)
            break
        except Exception:  # noqa: BLE001 - a closed port is the normal case
            continue
    if found is None:
        raise SystemExit("cdp: no browser answered on " + ", ".join(map(str, cdp.DEFAULT_PORTS)))
    port, version = found

    list_resp = httpx.get(f"http://127.0.0.1:{port}/json/list", timeout=cdp._HTTP_TIMEOUT)
    targets = json.loads(list_resp.content.decode("utf-8"))
    redacted = [t for t in targets if not str(t.get("url") or "").startswith(("http://", "https://"))]
    body = json.dumps(redacted, indent=2, ensure_ascii=False).encode("utf-8")

    out = TWINS / "cdp"
    out.mkdir(parents=True, exist_ok=True)
    (out / "version.json").write_bytes(version)
    (out / "list.json").write_bytes(body)
    entries = [
        _file_entry("cdp", "version.json", url=cdp._version_url(port), method="GET",
                    status=200, content_type="application/json"),
        _file_entry("cdp", "list.json", url=f"http://127.0.0.1:{port}/json/list",
                    method="GET", status=200, content_type="application/json",
                    redacted_from=len(targets), kept=len(redacted)),
    ]
    path = _write_manifest("cdp", entries,
                            note="Owner Chrome debug port. /json/list keeps only non-page targets "
                                 "(extension service workers); page titles/URLs are the owner's "
                                 "browsing and are never recorded.")
    print(json.dumps({"recorded": str(path), "kept": len(redacted), "dropped": len(targets) - len(redacted)}))
    return 0


def verify_cdp() -> dict:
    """Replay through `discover()` and `extension_loaded()` with only httpx.get patched."""
    import httpx

    from services import browser_cookie_cdp as cdp

    twin = Twin("cdp")
    ver_ent, ver_body = twin.by_name("version.json")
    list_ent, list_body = twin.by_name("list.json")

    def fake_get(url, **_kw):  # noqa: ANN001 - transport leaf
        body = list_body if str(url).endswith("/json/list") else ver_body
        ent = list_ent if str(url).endswith("/json/list") else ver_ent
        return _Resp(ent, body)

    with _patch(httpx, "get", fake_get):
        found = cdp.discover()
        loaded = cdp.extension_loaded("gmdghhhegfcggalimbdaladmebaokcgd")

    if not found:
        raise AssertionError("discover() found no endpoint in the recorded /json/version")
    if loaded is not False:
        raise AssertionError(f"extension_loaded() drifted: {loaded!r} (recorded list has no such id)")
    return {"twin": "cdp", **twin.summary("version.json"), "list": twin.summary("list.json"),
            "replayed": {"endpoints": len(found), "browser": found[0].get("browser"),
                         "extension_loaded": loaded, "kept_targets": list_ent.get("kept")}}


# --------------------------------------------------------------------------- #
# ai (paid chat completions)
# --------------------------------------------------------------------------- #
def record_ai() -> int:
    """Deterministic fixture + dry-run transport — the shape this id asks for.

    MEASURED 2026-11-26 while trying to record a live 200 on this box: OpenRouter
    answered HTTP 429 `free-models-per-day`, AgentRouter answered 401
    `unauthorized client detected`, and api.b.ai answered `insufficient_user_quota`
    (balance=0) for all five BAI keys. A paid provider's 200 is NOT recordable
    here, so this twin is what the audit's plan names for the id: a deterministic
    offline fixture plus a dry-run transport.

    What is NOT invented: the request. It is captured by driving the real
    `routers.ai._ask_llm` with `_post_chat_completion` replaced by a dry-run
    transport, so `request.json` holds the product's own payload
    (`_AI_SYSTEM_PROMPT`, temperature 0, the "Question:/Archive context:" frame).
    The verify arm re-checks that payload field by field, so prompt drift fails
    the arm instead of rotting silently.
    """
    import asyncio

    from routers import ai as ai_router

    question = "quem jogou de ornn?"
    context = "[VOD de teste · 2026-11-20] user: vai de ornn ai"
    answer = 'Pelo contexto, em [VOD de teste · 2026-11-20] o autor fala "vai de ornn ai".'
    seen: dict = {}

    class _Dry:
        """The two attributes `_ask_llm` reads off a response."""

        status_code = 200

        @staticmethod
        def json():
            return {"choices": [{"message": {"role": "assistant", "content": answer}}]}

    async def dry_post(_api_key, payload):  # noqa: ANN001 - dry-run transport
        seen["payload"] = payload
        return _Dry()

    with _patch(ai_router, "_post_chat_completion", dry_post):
        got = asyncio.run(ai_router._ask_llm("twin-dry", question, context))
    if got != answer or "payload" not in seen:
        raise SystemExit(f"ai: dry-run transport did not round-trip ({got!r})")

    out = TWINS / "ai"
    out.mkdir(parents=True, exist_ok=True)
    url = f"{ai_router.AI_BASE_URL}/chat/completions"
    (out / "request.json").write_text(
        json.dumps({"url": url, "body": seen["payload"]}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8", newline="\n")
    (out / "chat_completions.json").write_text(json.dumps({
        "id": "chatcmpl-twin-fixture",
        "object": "chat.completion",
        "created": 0,
        "model": seen["payload"]["model"],
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": answer}}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    (out / "case.json").write_text(json.dumps(
        {"question": question, "context": context, "expect_answer": answer},
        indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    entries = [
        _file_entry("ai", "request.json", url=url, method="POST", status=0,
                    content_type="application/json"),
        _file_entry("ai", "chat_completions.json", url=url, method="POST", status=200,
                    content_type="application/json"),
    ]
    path = _write_manifest("ai", entries,
                            note="FIXTURE RESPONSE (no provider 200 obtainable: OpenRouter 429 daily "
                                 "limit, AgentRouter 401, api.b.ai insufficient_user_quota on 5 keys). "
                                 "request.json is the product's own `_ask_llm` payload captured through "
                                 "a dry-run `_post_chat_completion`; case.json pins the RAG property.")
    print(json.dumps({"recorded": str(path), "bytes": [e["bytes"] for e in entries]}))
    return 0


def verify_ai() -> dict:
    """Replay the fixture through `_ask_llm` AND re-check the product's payload.

    Arm 1: the recorded response parses to the pinned answer.
    Arm 2: the request the product builds NOW still equals the recorded one field
    by field — this is what makes the twin a conformance check instead of a
    copied string. Change the system prompt, the temperature, or the frame and
    the twin goes red.
    """
    import asyncio

    from routers import ai as ai_router

    twin = Twin("ai")
    ent, body = twin.by_name("chat_completions.json")
    recorded = json.loads(body.decode("utf-8"))
    case = json.loads((TWINS / "ai" / "case.json").read_text(encoding="utf-8"))
    recorded_req = json.loads(
        (TWINS / "ai" / "request.json").read_text(encoding="utf-8"))["body"]

    class _Fixed:
        status_code = 200

        @staticmethod
        def json():
            return recorded

    seen: dict = {}

    async def fake_post(_api_key, payload):  # noqa: ANN001 - transport leaf
        seen["payload"] = payload
        return _Fixed()

    with _patch(ai_router, "_post_chat_completion", fake_post):
        answer = asyncio.run(ai_router._ask_llm("twin-key", case["question"], case["context"]))

    if answer != case["expect_answer"]:
        raise AssertionError(f"parsed answer drifted: {answer[:60]!r}")
    payload = seen.get("payload") or {}
    drift = sorted(k for k in set(payload) | set(recorded_req)
                   if payload.get(k) != recorded_req.get(k))
    if drift:
        raise AssertionError(f"routers.ai payload drifted on {drift}")
    return {"twin": "ai", **twin.summary("chat_completions.json"),
            "request": twin.summary("request.json"),
            "replayed": {"answer_chars": len(answer), "answer": answer[:120],
                         "payload_fields": sorted(payload), "payload_drift": drift}}


# --------------------------------------------------------------------------- #
# kick (recorded by harness/twins/media.py — the API twins carry no bodies)
# --------------------------------------------------------------------------- #
def verify_kick() -> dict:
    """The recorded Kick media ladder replayed through the product's parser.

    `harness/twins/media.py` captured the public channel's own ladder (IVS master
    -> variant playlist -> two segments), and `Twin` already re-hashes every file
    before this arm starts. What this arm adds is the manifest contract and the
    real consumer: `services.ytdlp_hls._parse_m3u8` must derive the variant
    playlist and both segments from the recorded bytes over loopback only.
    """
    import media as kick_media
    from services.ytdlp_hls import _SEGMENT_HTTP, _parse_m3u8

    twin = Twin("kick")
    doc = twin.doc
    if doc.get("schema") != "vodrip.twin/v1":
        raise AssertionError(f"kick manifest schema drifted: {doc.get('schema')!r}")
    if doc.get("recorder") != KICK_RECORDER:
        raise AssertionError(
            f"kick manifest recorder drifted: {doc.get('recorder')!r} (expected {KICK_RECORDER!r})")
    if str(doc.get("twin")) != "kick":
        raise AssertionError(f"kick manifest names another twin: {doc.get('twin')!r}")
    prefer = int(doc.get("recorded_variant_height") or 0) or 720

    master_ent, _master_body = twin.by_name("master.m3u8")
    names = {ent["name"] for ent in doc["files"]}
    if len([name for name in names if name.startswith("seg")]) < 2:
        raise AssertionError("kick twin recorded fewer than two segments")

    with kick_media._TwinServer({"kick": twin}) as server:
        url = server.base + master_ent["route"]
        segs, stream_info = _parse_m3u8(url, {}, prefer_height=prefer)
        if not segs:
            raise AssertionError("product parser returned NO segments")
        offhost = sorted({urllib.parse.urlsplit(s["url"]).hostname for s in segs
                          if urllib.parse.urlsplit(s["url"]).hostname
                          not in ("127.0.0.1", "::1", "localhost")})
        if offhost:
            raise AssertionError("parser produced non-loopback segment hosts: %s"
                                 % ", ".join(offhost))
        fetched = []
        for seg in segs[:2]:
            resp = _SEGMENT_HTTP.get(seg["url"], headers={}, timeout=10)
            resp.raise_for_status()
            data = resp.content
            if not data:
                raise AssertionError("segment %s came back empty" % seg["url"])
            ts = data[0] == 0x47
            mp4 = data[4:8] == b"ftyp" or b"moof" in data[:64]
            if not (ts or mp4):
                raise AssertionError("segment is neither MPEG-TS nor fMP4: %r" % data[:16])
            entry = next((e for e in doc["files"]
                          if e["sha256"] == _sha256(data)), None)
            if entry is None:
                raise AssertionError("served segment matches NO recorded sha256")
            fetched.append({"name": entry["name"], "bytes": len(data),
                            "first_bytes": data[:8].hex()})
        routes = sorted(entry["route"] for entry in doc["files"])
        missed = [route for route in routes if route not in server.hits]
        if missed:
            raise AssertionError(f"recorded ladder was not fully replayed: missed {missed}")

    return {"twin": "kick",
            "schema": doc["schema"],
            "recorder": doc["recorder"],
            "recorded_at": doc.get("recorded_at"),
            "channel_note": doc.get("note"),
            "variant_height": prefer,
            **twin.summary(master_ent["name"]),
            "replayed": {"segments_parsed": len(segs), "stream_info": sorted(stream_info),
                         "fetched": fetched, "server_hits": sorted(server.hits)}}


# --------------------------------------------------------------------------- #
# driver
# --------------------------------------------------------------------------- #
_RECORDERS: dict[str, Callable[[], int]] = {
    "youtube": record_youtube, "twitch": record_twitch, "cdp": record_cdp, "ai": record_ai,
}
_VERIFIERS: dict[str, Callable[[], dict]] = {
    "kick": verify_kick, "youtube": verify_youtube, "twitch": verify_twitch, "cdp": verify_cdp,
    "ai": verify_ai,
}


def cmd_verify(names: Iterable[str]) -> int:
    env = _isolate()
    failures: list[str] = []
    twins: list[dict] = []
    t_start = time.perf_counter()
    with _OfflineGuard() as guard:
        for name in names:
            t0 = time.perf_counter()
            try:
                out = _VERIFIERS[name]()
                out["replay_s"] = round(time.perf_counter() - t0, 3)
                twins.append(out)
            except Exception as exc:  # noqa: BLE001 - report, never hide
                failures.append(f"{name}: {type(exc).__name__}: {exc}"[:400])
    report = {
        "verdict": "PASS" if not failures else "FAIL",
        "failures": failures,
        "network_hosts": guard.hosts,
        "env": env,
        "twins": twins,
        "total_s": round(time.perf_counter() - t_start, 3),
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if not failures else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("verb", choices=("record", "verify"))
    ap.add_argument("twin", nargs="?", default="all", choices=(*TWIN_NAMES, "all"))
    args = ap.parse_args(argv)

    names = list(TWIN_NAMES) if args.twin == "all" else [args.twin]
    if args.verb == "record":
        if len(names) != 1:
            ap.error("record takes exactly one twin: " + "|".join(TWIN_NAMES))
        return _RECORDERS[names[0]]()
    return cmd_verify(names)


if __name__ == "__main__":
    raise SystemExit(main())
