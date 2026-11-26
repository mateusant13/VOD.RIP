#!/usr/bin/env python3
"""Real-HTTP falsifier for the first preview segment 404.

Drives ONE live click the way hls.js does (POST /api/preview/live -> master ->
media playlist -> first segment), with a real supervised API and real upstream
network. A first-segment non-2xx is a FAILURE, not a retried nuisance: this
script records the 404 body, retries the SAME URL once to show the second
answer, and exits 1 until the first answer is a playable 2xx.

    py -3 scripts/probe-first-segment-404.py --base http://127.0.0.1:7901/ \
        --platform kick --log tmp/preview7901/server-before.log

No mocks. Content checks: playlists start with #EXTM3U; a segment has an MPEG-TS
sync byte or an fMP4 ftyp box and at least 512 bytes.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Optional
from urllib.parse import urljoin

URI_LINE = re.compile(r"^\s*(?!#)(\S+)")


class ProbeError(RuntimeError):
    pass


def box_load() -> str:
    """1.5 s sample: box busy % and its top three CPU holders."""
    try:
        import psutil

        top = []
        procs = list(psutil.process_iter(["pid", "name", "cpu_percent"]))
        for p in procs:
            try:
                p.cpu_percent(None)
            except (psutil.Error, OSError):
                pass
        busy = psutil.cpu_percent(interval=1.5)
        for p in procs:
            try:
                cpu = p.cpu_percent(None)
                if cpu and cpu > 0:
                    top.append((cpu, p.info["pid"], p.info["name"]))
            except (psutil.Error, OSError):
                pass
        top.sort(reverse=True)
        holders = ", ".join(f"{name}:{pid}={cpu:.0f}%" for cpu, pid, name in top[:3])
        return f"box busy={busy:.0f}% top3=[{holders}]"
    except Exception as exc:  # box load is context, never the verdict
        return f"box unavailable: {type(exc).__name__}: {exc}"

def http(url: str, *, method: str = "GET", body=None, timeout: float = 60.0,
         headers: Optional[dict] = None) -> dict:
    hdrs = {"Accept-Encoding": "identity", "User-Agent": "vodrip-first-segment-probe/1"}
    hdrs.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    t0 = time.perf_counter()
    status = 0
    detail = ""
    ctype = ""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            first = resp.read(1)
            ttfb = (time.perf_counter() - t0) * 1000.0
            payload = first + resp.read()
            status, ctype = resp.status, resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        ttfb = (time.perf_counter() - t0) * 1000.0
        status, detail = exc.code, exc.reason
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
    except Exception as exc:
        raise ProbeError(f"{method} {url[:110]} -> {type(exc).__name__}: {exc}") from exc
    return {
        "status": status, "body": payload, "ctype": ctype, "detail": detail,
        "ttfb_ms": round(ttfb), "ms": round((time.perf_counter() - t0) * 1000.0),
    }


def pick_live(base: str, platform: str, channel: str) -> tuple[str, dict]:
    r = http(urljoin(base, "/api/channels/live-status"), timeout=90)
    if r["status"] != 200:
        raise ProbeError(f"live-status HTTP {r['status']}: {r['body'][:200]!r}")
    payload = json.loads(r["body"])
    for _key, ch in (payload.get("statuses") or {}).items():
        for e in ch.get("live") or []:
            if not e.get("is_live"):
                continue
            if str(e.get("platform", "")).lower() != platform:
                continue
            if ".m3u8" not in str(e.get("url", "")):
                continue
            name = str(ch.get("name") or _key)
            if channel and channel.lower() not in name.lower():
                continue
            return name, e
    raise ProbeError(f"no live {platform} entry in live-status (channel={channel!r})")


def request_body(entry: dict) -> dict:
    body = {"url": entry["url"], "platform": entry["platform"], "is_live": True}
    for key in ("preview_url", "audio_url", "preview_height", "preview_ladder",
                "vod_url", "headers"):
        if entry.get(key):
            body[key] = entry[key]
    return body


def uris(text: bytes) -> list[str]:
    return [m.group(1) for line in text.decode("utf-8", "replace").splitlines()
            if (m := URI_LINE.match(line))]


def check_playlist(body: bytes, label: str) -> None:
    if not body.lstrip().startswith(b"#EXTM3U"):
        raise ProbeError(f"{label} is not HLS: {body[:160]!r}")


def check_segment(body: bytes, label: str) -> str:
    if len(body) < 512:
        raise ProbeError(f"{label}: only {len(body)} bytes, not a media segment")
    if body[0] == 0x47 and body[188:189] == b"\x47":
        return "MPEG-TS"
    if body[4:8] == b"ftyp":
        return "fMP4"
    raise ProbeError(f"{label}: no TS sync / ftyp: {body[:32]!r}")


def first_segment_uri(media: bytes) -> tuple[str, str]:
    text = media.decode("utf-8", "replace")
    found = uris(media)
    if not found:
        raise ProbeError("media playlist has no segment URI")
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', text)
    return (m.group(1) if m else ""), found[0]


def server_log(log: str, sid: str) -> None:
    if not log:
        return
    try:
        with open(log, encoding="utf-8", errors="replace") as fh:
            rows = [line.rstrip() for line in fh if sid[:8] in line]
    except OSError as exc:
        print(f"  server log unavailable: {exc}")
        return
    for line in rows[-12:]:
        print("  server |", line[:260])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="http://127.0.0.1:7901/")
    ap.add_argument("--platform", choices=("kick", "twitch"), default="kick")
    ap.add_argument("--channel", default="")
    ap.add_argument("--log", default="")
    ap.add_argument("--seg-delay-ms", type=int, default=0,
                    help="wait after the media playlist before the first segment GET")
    ap.add_argument("--url", default="", help="VOD URL: POST /api/preview/session instead of live")
    ap.add_argument("--twin", action="store_true",
                    help="create a twin session for the same URL just before the measured one")
    args = ap.parse_args()

    print("BOX   ", box_load())
    if args.url:
        name, entry = "", {"url": args.url, "platform": "vod"}
        print(f"VOD    {args.url[:120]}")
    else:
        name, entry = pick_live(args.base, args.platform, args.channel)
        print(f"LIVE   {args.platform} {name}  {entry['url'][:90]}...")

    rows: list[tuple[str, int, str]] = []
    t0 = time.perf_counter()

    def row(label: str, r: dict, note: str = "") -> None:
        at = round((time.perf_counter() - t0) * 1000.0)
        rows.append((label, at, f"{r['status']} {r['ms']:>5} ms {note}"))
        print(f"  {label:<22} +{at:>6} ms  HTTP {r['status']}  {note}")

    if args.url:
        endpoint, body = "/api/preview/session", {"url": args.url, "prefer_height": 360}
    else:
        endpoint, body = "/api/preview/live", request_body(entry)
    if args.twin and args.url:
        twin = http(urljoin(args.base, endpoint), method="POST", body=body, timeout=90)
        print(f"  twin POST HTTP {twin['status']} "
              f"sid={json.loads(twin['body']).get('session_id', '?')[:8] if twin['status'] == 200 else '?'}")
    post = http(urljoin(args.base, endpoint), method="POST",
                body=body, timeout=90)
    row(f"POST {endpoint.rsplit('/', 1)[-1]}", post, f"{len(post['body'])} B")
    if post["status"] != 200:
        raise ProbeError(f"session create HTTP {post['status']}: {post['body'][:300]!r}")
    sess = json.loads(post["body"])
    sid = sess["session_id"]
    print(f"  session {sid} resolve_ms={sess.get('resolve_ms')} kind={sess.get('kind')}")

    master_url = urljoin(args.base, sess["master_url"])
    master = http(master_url, timeout=60)
    row("GET master", master, f"{len(master['body'])} B")
    check_playlist(master["body"], "master")
    media_uri = uris(master["body"])
    if not media_uri:
        raise ProbeError("master has no variant")
    media_url = urljoin(master_url, media_uri[0])

    media = http(media_url, timeout=60)
    row("GET media playlist", media, f"{len(media['body'])} B")
    check_playlist(media["body"], "media")
    init_uri, seg_uri = first_segment_uri(media["body"])
    print(f"  first segment URL  {urljoin(media_url, seg_uri)[:180]}")

    if init_uri:
        init = http(urljoin(media_url, init_uri), timeout=60)
        row("GET init", init, f"{len(init['body'])} B")
        if init["status"] not in (200, 206):
            raise ProbeError(f"init HTTP {init['status']}: {init['body'][:200]!r}")

    if args.seg_delay_ms:
        time.sleep(args.seg_delay_ms / 1000.0)
    seg_url = urljoin(media_url, seg_uri)
    first = http(seg_url, timeout=60)
    body_head = first["body"][:160].decode("utf-8", "replace").replace("\n", " ")
    row("GET first segment", first,
        f"{len(first['body'])} B body={body_head!r}")

    second = None
    if first["status"] not in (200, 206):
        time.sleep(0.5)
        second = http(seg_url, timeout=60)
        row("RETRY same segment", second, f"{len(second['body'])} B")

    print("\nWATERFALL (same probe, ms from POST start):")
    for label, at, note in rows:
        print(f"  {label:<22} +{at:>6} ms  {note}")
    print("BOX   ", box_load())
    server_log(args.log, sid)

    if first["status"] not in (200, 206):
        print(f"FAIL: first segment HTTP {first['status']} "
              f"(retry HTTP {second['status'] if second else 'n/a'})", file=sys.stderr)
        return 1
    kind = check_segment(first["body"], "first segment")
    print(f"PASS: first segment HTTP {first['status']} {kind} "
          f"{len(first['body'])} B, no retry")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
