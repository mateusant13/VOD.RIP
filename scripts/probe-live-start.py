#!/usr/bin/env python3
"""Real-network timing of the live-preview START chain.

The owner's budget is "a live loads in less than 3 s from the click". This
probe drives the API the way the UI does, with no mocked upstream:

  1. GET  /api/channels/live-status       -> pick a currently-live entry
  2. POST /api/preview/live               -> session create
  3. GET  /api/preview/hls/<sid>/master.m3u8
  4. GET  the media playlist it points at (via the same proxy)
  5. GET  its init segment (when present) and first media segment

Every hop asserts playable content (playlist text, MPEG-TS sync byte or fMP4
ftyp), so a fast 200 carrying an error page cannot pass. Stage splits from
``state/preview-timing.jsonl`` for the probed session ids are printed too.

    python scripts/probe-live-start.py --base http://127.0.0.1:7897 \
        --ledger state/preview-timing.jsonl --reps 2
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


def http(url: str, *, method: str = "GET", body=None, timeout: float = 30.0,
         headers: Optional[dict] = None):
    hdrs = {"Accept-Encoding": "identity", "User-Agent": "vodrip-live-start-probe/1"}
    hdrs.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            first = resp.read(1)
            ttfb = (time.perf_counter() - t0) * 1000.0
            rest = resp.read()
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        raise ProbeError(f"{method} {url[:110]} -> HTTP {e.code} {e.read()[:300]!r}") from e
    except Exception as e:
        raise ProbeError(f"{method} {url[:110]} -> {type(e).__name__}: {e}") from e
    return first + rest, status, ctype, ttfb, (time.perf_counter() - t0) * 1000.0


def pick_live(base: str, platform: str):
    body, _, _, _, _ = http(urljoin(base, "/api/channels/live-status"), timeout=90)
    payload = json.loads(body)
    for _key, channel in (payload.get("statuses") or {}).items():
        for entry in channel.get("live") or []:
            if not entry.get("is_live"):
                continue
            if str(entry.get("platform", "")).lower() != platform:
                continue
            if not entry.get("url", "").endswith(".m3u8") and "?" not in entry.get("url", ""):
                continue
            return str(channel.get("name") or _key), entry
    return None, None


def request_body(entry: dict) -> dict:
    body = {"url": entry["url"], "platform": entry["platform"], "is_live": True}
    for key in ("preview_url", "audio_url", "preview_height", "preview_ladder", "vod_url"):
        if entry.get(key):
            body[key] = entry[key]
    return body


def uris(text: bytes) -> list:
    return [m.group(1) for line in text.decode("utf-8", "replace").splitlines()
            if (m := URI_LINE.match(line))]


def media_playlist_uri(master: bytes) -> str:
    lines = master.decode("utf-8", "replace").splitlines()
    if not lines or not lines[0].startswith("#EXTM3U"):
        raise ProbeError(f"master is not an HLS playlist: {master[:200]!r}")
    candidates = uris(master)
    if not candidates:
        raise ProbeError("master has no variant/media playlist URI")
    # A media playlist is the cheapest playable rung; the ladder is ordered
    # opening-rung-first by the backend, so the first URI is the one hls.js uses.
    return candidates[0]


def first_segments(media: bytes) -> tuple[str, str]:
    text = media.decode("utf-8", "replace")
    if not text.startswith("#EXTM3U") or "#EXTINF" not in text:
        raise ProbeError(f"media playlist is not HLS: {media[:200]!r}")
    found = uris(media)
    if not found:
        raise ProbeError("media playlist has no segment URI")
    init = ""
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', text)
    if m:
        init = m.group(1)
    return init, found[0]


def check_segment(body: bytes, label: str) -> str:
    if len(body) < 512:
        raise ProbeError(f"{label}: only {len(body)} bytes, not a media segment")
    if body[0] == 0x47 and body[188:189] == b"\x47":
        return "MPEG-TS"
    if body[4:8] == b"ftyp":
        return "fMP4"
    raise ProbeError(f"{label}: no TS sync byte / ftyp: {body[:32]!r}")


def one_click(base: str, rep: int, name: str, entry: dict, ledger: str) -> dict:
    print(f"\n  rep {rep}: {entry['platform']} {name}")
    splits = {}
    body, _, _, _, post_ms = http(
        urljoin(base, "/api/preview/live"), method="POST", body=request_body(entry), timeout=60
    )
    sess = json.loads(body)
    if not sess.get("session_id") or not sess.get("master_url"):
        raise ProbeError(f"no session from POST /api/preview/live: {body[:300]!r}")
    if sess.get("resolving"):
        raise ProbeError("session still resolving at POST answer")
    sid = sess["session_id"]
    splits["post_live_ms"] = round(post_ms)
    print(f"    POST /api/preview/live   {post_ms:8.0f} ms  sid={sid[:8]} resolve_ms={sess.get('resolve_ms')}")

    master_url = urljoin(base, sess["master_url"])
    master, _, _, _, master_ms = http(master_url, timeout=40)
    splits["master_ms"] = round(master_ms)
    print(f"    GET master               {master_ms:8.0f} ms  ({len(master)} bytes)")

    next_url = urljoin(master_url, media_playlist_uri(master))
    media, _, _, _, media_ms = http(next_url, timeout=40)
    splits["media_playlist_ms"] = round(media_ms)
    print(f"    GET media playlist       {media_ms:8.0f} ms  ({len(media)} bytes)")

    init_uri, seg_uri = first_segments(media)
    chain_total = post_ms + master_ms + media_ms
    if init_uri:
        init, _, _, _, init_ms = http(urljoin(next_url, init_uri), timeout=40,
                                      headers={"Range": "bytes=0-65535"})
        splits["init_segment_ms"] = round(init_ms)
        chain_total += init_ms
        print(f"    GET init segment         {init_ms:8.0f} ms  {check_segment(init, 'init')}")
    seg, status, _, seg_ttfb, seg_ms = http(urljoin(next_url, seg_uri), timeout=40,
                                            headers={"Range": "bytes=0-65535"})
    if status not in (200, 206):
        raise ProbeError(f"segment HTTP {status}")
    kind = check_segment(seg, "segment")
    splits["first_segment_ms"] = round(seg_ms)
    splits["segment_ttfb_ms"] = round(seg_ttfb)
    chain_total += seg_ms
    print(f"    GET first segment        {seg_ms:8.0f} ms  {kind} {len(seg)} bytes (TTFB {seg_ttfb:.0f})")

    splits["chain_total_ms"] = round(chain_total)
    print(f"    CHAIN TOTAL              {chain_total:8.0f} ms  {'PASS' if chain_total < 3000 else 'OVER 3s'}")
    print(f"    ledger splits: {json.dumps(splits, sort_keys=True)}")
    print_ledger(ledger, sid)
    return splits


def print_ledger(path: str, sid: str) -> None:
    wanted = ("preview_open", "session_created", "seg0_ready", "upstream_playlist",
              "playlist_serve", "segment_serve", "first_playable", "preview_failed")
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if sid[:8] not in line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("event") in wanted:
                    rows.append(rec)
    except OSError as e:
        print(f"    ledger unavailable: {e}")
        return
    for rec in rows[-14:]:
        detail = str(rec.get("detail") or "")[:170]
        ms = rec.get("server_ms") if rec.get("server_ms") is not None else rec.get("open_ms")
        print(f"    ledger {rec.get('ts')} {rec.get('event'):<18} ms={ms} {detail}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="http://127.0.0.1:7897/")
    ap.add_argument("--ledger", default="state/preview-timing.jsonl")
    ap.add_argument("--platform", choices=("kick", "twitch", "both"), default="both")
    ap.add_argument("--channel", default="", help="substring of the saved channel name")
    ap.add_argument("--reps", type=int, default=2)
    args = ap.parse_args()
    platforms = ("kick", "twitch") if args.platform == "both" else (args.platform,)
    try:
        for platform in platforms:
            name, entry = pick_live(args.base, platform)
            if entry is None:
                print(f"NO LIVE {platform} channel in /api/channels/live-status", file=sys.stderr)
                return 2
            if args.channel and args.channel.lower() not in name.lower():
                print(f"SKIP {platform} {name} (--channel {args.channel})")
                continue
            print(f"\n=== {platform.upper()} live channel: {name} ===")
            results = [one_click(args.base, rep, name, entry, args.ledger)
                       for rep in range(1, args.reps + 1)]
            for i, r in enumerate(results[1:], 1):
                if r["chain_total_ms"] > results[i - 1]["chain_total_ms"]:
                    print(f"WARM REGRESSION: rep {i + 1} {r['chain_total_ms']} ms > "
                          f"rep {i} {results[i - 1]['chain_total_ms']} ms")
    except ProbeError as e:
        print(f"PROBE FAIL: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
