#!/usr/bin/env python3
"""media.py — recorded HLS media bytes, replayed through the PRODUCT's own parser.

WHY THIS EXISTS (friction.browser_live_wait's siblings: youtube_live_dep,
twitch_live_dep): `harness/twins/replay.py` proves the *API* half of a preview
offline (InnerTube player JSON, Twitch GQL token + Usher master, CDP version
list, the chat-completions call). None of those twins carries a MEDIA body, so
"the product can still parse a playlist and hand a player real segments" could
only be checked against a live CDN.

This module records the media ladder once and replays it with the network
blocked:

    py -3 harness/twins/media.py record kick  --channel xqc
    py -3 harness/twins/media.py record youtube --watch https://www.youtube.com/@lofigirl/live
    py -3 harness/twins/media.py record twitch  --vod 2935500902
    py -3 harness/twins/media.py verify             # all three, < 5 s each

RULES IT KEEPS
  * Bodies are BYTE-EXACT captures (`sha256` is in the manifest, `Twin` re-hashes
    on load). Nothing is rewritten on disk: the local server rewrites URIs in
    MEMORY when it serves a playlist, so the recording stays the provider's own
    bytes while every URI a player is handed points at 127.0.0.1.
  * URLs are never committed raw: the owner's IP appears as a path segment on
    googlevideo/Twitch (`.../ip/2804:.../...`), and CDN paths carry signed
    tokens. The manifest stores a redacted URL, `origin_url_sha256`, and a
    `route` (a sha256 of the real path) — the route is the only key the server
    and the verifier use, so routing cannot leak a token.
  * Offline is proven, not asserted: `replay._OfflineGuard` refuses every
    non-loopback connect during the whole verify run and reports what was
    dialled. `_SEGMENT_HTTP` is a plain `requests.Session`, so the guard really
    sees its sockets.
  * The consumer is the product's: `services.ytdlp_hls._parse_m3u8`, which
    follows the master to a media playlist and returns segment URLs.

Schema: the same `vodrip.twin/v1` manifest as `replay.py`, one dir per twin
(`harness/twins/{kick,youtube-media,twitch-media}/`), so `scripts/fast-loop.py`,
the friction gate and this module all read one convention.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TWINS = Path(__file__).resolve().parent
if str(TWINS) not in sys.path:
    sys.path.insert(0, str(TWINS))
import replay as twinlib  # noqa: E402  (Twin/TwinMiss/_sha256/_OfflineGuard/_isolate)

ROOT = twinlib.ROOT
BACKEND = twinlib.BACKEND
TWIN_NAMES = ("kick", "youtube-media", "twitch-media")
RECORD_TIMEOUT_S = 25.0
MAX_BODY_BYTES = 1_200_000      # one segment; two are kept per twin
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_TOKENY = re.compile(r"^[A-Za-z0-9_\-=%.]{24,}$")
_IP_SEG = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$|^[0-9a-f]{0,4}(:[0-9a-f]{0,4}){2,}$", re.I)


# --------------------------------------------------------------------------- #
# routing: the only key shared by recorder, server and verifier
# --------------------------------------------------------------------------- #
def route_for(url: str) -> str:
    """Opaque key for a request path — a sha256, never the path with its token."""
    return "/t/" + hashlib.sha256(urllib.parse.urlsplit(url).path.encode()).hexdigest()[:24]


def redact_url(url: str) -> str:
    """The URL a manifest may carry: no query, no IP, no token-shaped segment."""
    parts = urllib.parse.urlsplit(url)
    out = []
    for seg in parts.path.split("/"):
        if _IP_SEG.search(seg) or _TOKENY.match(seg) or seg.upper() == "REDACTED":
            out.append("REDACTED")
        else:
            out.append(seg)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.hostname or "", "/".join(out), "", "")
    )


# --------------------------------------------------------------------------- #
# capture
# --------------------------------------------------------------------------- #
def _get(url: str, *, headers: dict | None = None, byte_range: str | None = None,
         timeout: float = RECORD_TIMEOUT_S) -> tuple[int, dict, bytes]:
    hdr = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    hdr.update(headers or {})
    if byte_range:
        hdr["Range"] = "bytes=%s" % byte_range
    req = urllib.request.Request(url, headers=hdr)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), dict(resp.headers), resp.read(MAX_BODY_BYTES * 4)
    except urllib.error.HTTPError as exc:  # a 403/404 is a finding, not a crash
        return int(exc.code), dict(exc.headers or {}), (exc.read() or b"")[:4096]


def _variants(text: str, base: str) -> list[dict]:
    out: list[dict] = []
    band = height = 0
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#EXT-X-STREAM-INF:"):
            m = re.search(r"BANDWIDTH=(\d+)", s)
            band = int(m.group(1)) if m else 0
            r = re.search(r"RESOLUTION=\d+x(\d+)", s)
            height = int(r.group(1)) if r else 0
            continue
        if s and not s.startswith("#"):
            out.append({"height": height, "bandwidth": band,
                        "url": urllib.parse.urljoin(base, s)})
            band = height = 0
    return out


def _segments(text: str, base: str) -> list[dict]:
    out: list[dict] = []
    dur = None
    rng = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#EXT-X-BYTERANGE:"):
            rng = s.split(":", 1)[1].strip()
            continue
        if s.startswith("#EXTINF:"):
            try:
                dur = float(s.split(":", 1)[1].split(",")[0])
            except (IndexError, ValueError):
                dur = None
            continue
        if s and not s.startswith("#") and dur is not None:
            out.append({"duration": dur, "url": urllib.parse.urljoin(base, s),
                        "byterange": rng})
            dur = rng = None
    return out


class _Recorder:
    def __init__(self, twin: str) -> None:
        self.twin = twin
        self.dir = TWINS / twin
        self.files: list[dict] = []
        self._names: set[str] = set()
        self.variant_height = 0

    def add(self, kind: str, url: str, status: int, headers: dict, body: bytes) -> dict:
        ext = "m3u8" if body.lstrip()[:7] == b"#EXTM3U" else "bin"
        name = "%s.%s" % (kind, ext)
        n = 2
        while name in self._names:  # two segments, both .bin
            name = "%s-%d.%s" % (kind, n, ext)
            n += 1
        self._names.add(name)
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / name).write_bytes(body)
        entry = {
            "name": name,
            "kind": "playlist" if ext == "m3u8" else "media",
            "route": route_for(url),
            "url": redact_url(url),
            "origin_url_sha256": hashlib.sha256(url.encode()).hexdigest(),
            "method": "GET",
            "status": status,
            "content_type": (headers.get("content-type") or headers.get("Content-Type")
                             or "application/octet-stream").split(";")[0].strip(),
            "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
        }
        self.files.append(entry)
        return entry

    def write(self, note: str) -> Path:
        doc = {
            "schema": "vodrip.twin/v1",
            "twin": self.twin,
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "recorder": "py -3 harness/twins/media.py record " + self.twin,
            "note": note,
            "recorded_variant_height": self.variant_height,
            "files": self.files,
        }
        path = self.dir / "manifest.json"
        path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8", newline="\n")
        return path


def _capture_ladder(rec: _Recorder, master_url: str, *, prefer_level: int = 360,
                    segments: int = 2) -> dict:
    """master -> one media playlist -> N segments, all bodies stored byte-exact."""
    status, headers, body = _get(master_url)
    if status != 200 or body.lstrip()[:7] != b"#EXTM3U":
        raise SystemExit("%s: master answered %s without a playlist: %r"
                         % (rec.twin, status, body[:200]))
    master = rec.add("master", master_url, status, headers, body)
    text = body.decode("utf-8", "replace")
    variant = None
    media_url = master_url
    media_text = text
    if "#EXTINF:" not in text:
        variants = _variants(text, master_url)
        if not variants:
            raise SystemExit("%s: no variants in the master" % rec.twin)
        with_height = [v for v in variants if v["height"]]
        below = [v for v in with_height if v["height"] <= prefer_level]
        variant = max(below or with_height or variants,
                      key=lambda v: (v["height"], v["bandwidth"]))
        media_url = variant["url"]
        st2, hd2, body2 = _get(media_url)
        if st2 != 200 or body2.lstrip()[:7] != b"#EXTM3U":
            raise SystemExit("%s: variant answered %s without a playlist: %r"
                             % (rec.twin, st2, body2[:200]))
        media = rec.add("media", media_url, st2, hd2, body2)
        media_text = body2.decode("utf-8", "replace")
    else:
        media = master
    rec.variant_height = (variant or {}).get("height", 0)
    segs = _segments(media_text, media_url)
    if not segs:
        raise SystemExit("%s: media playlist carries no segments" % rec.twin)
    for idx, seg in enumerate(segs[:segments]):
        st, hd, raw = _get(seg["url"], byte_range=seg["byterange"])
        if st not in (200, 206) or not raw:
            raise SystemExit("%s: segment %d answered %s" % (rec.twin, idx, st))
        rec.add("seg%d" % idx, seg["url"], st, hd, raw)
    return {"master": master, "media": media, "variant_height": (variant or {}).get("height", 0),
            "segments": len(segs), "recorded_segments": min(len(segs), segments)}


def record_kick(channel: str) -> int:
    rec = _Recorder("kick")
    status, _hd, body = _get("https://kick.com/api/v2/channels/%s" % channel)
    if status != 200:
        raise SystemExit("kick: channel API answered %s for %s" % (status, channel))
    try:
        playback = json.loads(body.decode("utf-8")).get("playback_url") or ""
    except ValueError:
        raise SystemExit("kick: channel API returned non-JSON")
    if not playback.startswith("http"):
        raise SystemExit("kick: %s has no playback_url (offline?)" % channel)
    info = _capture_ladder(rec, playback)
    path = rec.write(
        "Public Kick channel %r: channel API -> IVS master -> one variant playlist -> "
        "%d segment(s), captured byte-exact. URLs redacted (no query, IP/token segments "
        "replaced by REDACTED); `route` is a sha256 of the real path and is the only key "
        "the server and verifier use." % (channel, info["recorded_segments"]))
    print(json.dumps({"recorded": str(path), "channel": channel, **{
        k: v for k, v in info.items() if k in ("variant_height", "segments")}}, indent=2))
    return 0


def record_twitch(vod: str) -> int:
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "format": "all"}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info("https://www.twitch.tv/videos/%s" % vod, download=False)
    hls = [f for f in info.get("formats") or []
           if str(f.get("protocol") or "").startswith("m3u8")]
    if not hls:
        raise SystemExit("twitch: no HLS format for VOD %s" % vod)
    rec = _Recorder("twitch-media")
    ladder = _capture_ladder(rec, hls[0].get("manifest_url") or hls[0]["url"])
    path = rec.write(
        "Public anonymous Twitch VOD %s, resolved by yt-dlp (manifest_url) -> Usher master "
        "-> variant playlist -> %d segment(s), byte-exact. URLs redacted; `route` is a "
        "sha256 of the real path." % (vod, ladder["recorded_segments"]))
    print(json.dumps({"recorded": str(path), "vod": vod,
                      "variant_height": ladder["variant_height"]}, indent=2))
    return 0


def record_youtube(watch: str) -> int:
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "format": "all"}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(watch, download=False)
    hls = [f for f in info.get("formats") or []
           if str(f.get("protocol") or "").startswith("m3u8")]
    if not hls:
        raise SystemExit("youtube: no HLS format for %s (live-only)" % watch)
    rec = _Recorder("youtube-media")
    ladder = _capture_ladder(rec, hls[0].get("manifest_url") or hls[0]["url"])
    path = rec.write(
        "Public YouTube live %s (video %s), resolved by yt-dlp (manifest_url) -> hls_variant "
        "-> media playlist -> %d segment(s), byte-exact. URLs redacted (googlevideo carries "
        "the client IP as a path segment); `route` is a sha256 of the real path."
        % (watch, info.get("id"), ladder["recorded_segments"]))
    print(json.dumps({"recorded": str(path), "video": info.get("id"),
                      "variant_height": ladder["variant_height"]}, indent=2))
    return 0


# --------------------------------------------------------------------------- #
# replay server
# --------------------------------------------------------------------------- #
def _rewrite_playlist(body: bytes, base: str) -> bytes:
    """Point every URI in a playlist at this server (in memory; disk stays exact)."""
    out: list[str] = []
    for line in body.decode("utf-8", "replace").splitlines():
        s = line.strip()
        if s.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', s)
            if m:
                line = s.replace(m.group(1), base + route_for(m.group(1)))
        elif s and not s.startswith("#"):
            line = base + route_for(s)
        out.append(line)
    return ("\n".join(out) + "\n").encode("utf-8")


class _TwinServer:
    def __init__(self, twins: dict[str, object]) -> None:
        self.by_route: dict[str, tuple[dict, bytes]] = {}
        for twin in twins.values():
            for ent in twin.doc["files"]:
                self.by_route[ent["route"]] = (ent, (twin.dir / ent["name"]).read_bytes())
        self.hits: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
                path = urllib.parse.urlsplit(self.path).path
                outer.hits.append(path)
                found = outer.by_route.get(path)
                if not found:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                ent, data = found
                if data.lstrip()[:7] == b"#EXTM3U":
                    data = _rewrite_playlist(data, outer.base)
                    ctype = "application/vnd.apple.mpegurl"
                else:
                    ctype = ent.get("content_type") or "video/MP2T"
                self.send_response(int(ent.get("status") or 200))
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args) -> None:  # keep the gate output clean
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_TwinServer":
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5.0)


def _twin(name: str):
    return twinlib.Twin(name)


def verify(names: list[str]) -> int:
    """Drive the product's playlist parser against the recorded ladder, offline."""
    twinlib._isolate()
    from services.ytdlp_hls import _SEGMENT_HTTP, _parse_m3u8  # the real consumer

    twins = {name: _twin(name) for name in names}
    arms: list[dict] = []
    failures: list[str] = []
    outer_t0 = time.perf_counter()
    with twinlib._OfflineGuard() as guard, _TwinServer(twins) as server:
        for name in names:
            t0 = time.perf_counter()
            try:
                twin = twins[name]
                master_ent, _body = twin.by_name("master.m3u8")
                prefer = int(twin.doc.get("recorded_variant_height") or 0) or 720
                url = server.base + master_ent["route"]
                segs, info = _parse_m3u8(url, {}, prefer_height=prefer)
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
                        raise AssertionError("segment is neither MPEG-TS nor fMP4: %r"
                                             % data[:16])
                    entry = next((e for e in twin.doc["files"]
                                  if e["sha256"] == hashlib.sha256(data).hexdigest()), None)
                    if entry is None:
                        raise AssertionError("served segment matches NO recorded sha256")
                    fetched.append({"name": entry["name"], "bytes": len(data),
                                    "first_bytes": data[:8].hex()})
                wall = time.perf_counter() - t0
                if wall > 5.0:
                    raise AssertionError("arm took %.2fs (> 5 s budget)" % wall)
                arms.append({"twin": name, "playlist": master_ent["name"],
                             "segments_parsed": len(segs), "stream_info": sorted(info),
                             "fetched": fetched, "wall_s": round(wall, 3)})
            except Exception as exc:  # noqa: BLE001 - report every arm, never hide
                failures.append("%s: %s: %s" % (name, type(exc).__name__, str(exc)[:300]))
    report = {
        "verdict": "PASS" if not failures else "FAIL",
        "failures": failures,
        "twins": arms,
        "network_hosts": sorted(set(guard.hosts)),
        "server_hits": len(server.hits),
        "total_s": round(time.perf_counter() - outer_t0, 3),
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if not failures else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("verb", choices=("record", "verify"))
    ap.add_argument("twin", nargs="?", default="all", choices=(*TWIN_NAMES, "all"))
    ap.add_argument("--channel", help="kick channel slug (record kick)")
    ap.add_argument("--vod", help="twitch VOD id (record twitch)")
    ap.add_argument("--watch", help="youtube watch/live URL (record youtube)")
    args = ap.parse_args(argv)

    if args.verb == "verify":
        names = list(TWIN_NAMES) if args.twin == "all" else [args.twin]
        return verify(names)
    if args.twin == "kick":
        if not args.channel:
            ap.error("record kick needs --channel <slug>")
        return record_kick(args.channel)
    if args.twin == "youtube-media":
        if not args.watch:
            ap.error("record youtube-media needs --watch <url>")
        return record_youtube(args.watch)
    if args.twin == "twitch-media":
        if not args.vod:
            ap.error("record twitch-media needs --vod <id>")
        return record_twitch(args.vod)
    ap.error("record takes exactly one twin: kick|youtube-media|twitch-media")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
