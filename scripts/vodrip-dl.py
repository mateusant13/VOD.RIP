#!/usr/bin/env python3
"""vodrip-dl — small CLI for the VOD.RIP download API.

It talks to the running app over loopback; it does NOT implement a second
downloader. All formats, sidecars, cookie injection, queueing and resumes are
owned by the app. Start the app first (see AGENTS.md, "CLI / HTTP API").

Examples:
    py -3 scripts/vodrip-dl.py info "https://www.youtube.com/watch?v=..."
    py -3 scripts/vodrip-dl.py dl URL --quality 1080p --transcript --wait
    py -3 scripts/vodrip-dl.py dl URL --audio --codec mp3 --output talk.mp3
    py -3 scripts/vodrip-dl.py dl URL --from 90 --to 150 --no-transcript
    py -3 scripts/vodrip-dl.py live URL --platform twitch --title "stream"
    py -3 scripts/vodrip-dl.py list
    py -3 scripts/vodrip-dl.py status <download_id>
    py -3 scripts/vodrip-dl.py pause <download_id>   # resume|cancel|remove too

Exit codes: 0 success, 1 job failed/wait interrupted, 2 API error (4xx/5xx),
3 API unreachable. ``--json`` prints raw responses for scripting.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# The app binds PORT (default 7897) on loopback — backend/run.py. VODRIP_API
# lets a caller point at a different host/port without editing this file.
API = os.environ.get("VODRIP_API", f"http://127.0.0.1:{os.environ.get('PORT', '7897')}")
AUDIO_CODECS = ("copy", "aac", "opus", "mp3", "flac")
# The download manager's own status vocabulary — backend/services/download_utils.py.
DONE_STATUSES = {"completed", "cancelled", "failed"}


def is_clip_url(url: str) -> bool:
    """Clips have their own API route (Twitch also uses a clips.* host)."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    return (
        host == "clips.twitch.tv"
        or host.endswith(".clips.twitch.tv")
        or "/clip/" in path
        or "/clips/" in path
    )

def request(method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    """One JSON request; typed errors, no retries (the app owns retry policy)."""
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        API + path,
        data=body,
        method=method,
        headers={"Content-Type": "application/json"} if body else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            raw = res.read().decode("utf-8", "replace")
        return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace").strip()
        try:
            detail = json.loads(detail).get("detail", detail)
        except (ValueError, AttributeError):
            pass
        print(f"vodrip-dl: HTTP {exc.code} {method} {path}: {detail}", file=sys.stderr)
        raise SystemExit(2) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(
            f"vodrip-dl: cannot reach {API} ({exc}). Start VOD.RIP first "
            "(AGENTS.md: server_start), or set VODRIP_API/PORT.",
            file=sys.stderr,
        )
        raise SystemExit(3) from None


def emit(data: Any, as_json: bool, plain: str | None = None) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    elif plain is not None:
        print(plain)
    elif isinstance(data, dict):
        shown = False
        for key in ("download_id", "status", "url", "output_file", "title"):
            if key in data:
                print(f"{key}: {data[key]}")
                shown = True
        if not shown:
            # list/cancel answers have none of those keys — never print nothing.
            print(json.dumps(data, ensure_ascii=False, default=str))
    else:
        print(json.dumps(data, ensure_ascii=False, default=str))


def wait_for(download_id: str, as_json: bool) -> int:
    """Poll the job it was given. No timeout: a long VOD is still the job."""
    last: Any = None
    while True:
        last = request("GET", "/api/download/" + urllib.parse.quote(download_id, safe=""))
        status = str((last or {}).get("status", ""))
        if status.lower() in DONE_STATUSES:
            emit(last, as_json, f"{status} {download_id}")
            return 0 if status.lower() == "completed" else 1
        print(f"{status or 'queued'} {download_id}", file=sys.stderr)
        time.sleep(2)


def cmd_info(args: argparse.Namespace) -> int:
    path = "/api/info/clip" if is_clip_url(args.url) else "/api/info/video"
    data = request("GET", path + "?" + urllib.parse.urlencode({"id": args.url}))
    if args.json:
        emit(data, True)
        return 0
    for key in ("title", "channel", "duration", "qualities", "size_by_quality"):
        if isinstance(data, dict) and key in data:
            print(f"{key}: {data[key]}")
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {
        "url": args.url,
        "quality": args.quality,
        "audio_only": bool(args.audio),
        "audio_codec": args.codec,
    }
    if args.output:
        payload["output_file"] = args.output
    if args.from_sec is not None:
        payload["crop_start"] = args.from_sec
    if args.to_sec is not None:
        payload["crop_end"] = args.to_sec
    if args.transcript is not None:
        payload["include_transcript"] = args.transcript
    if args.chat:
        payload["include_chat"] = True
    if args.title:
        payload["title"] = args.title
    if args.channel:
        payload["channel"] = args.channel
    path = "/api/download/clip" if is_clip_url(args.url) else "/api/download/video"
    data = request("POST", path, payload)
    emit(data, args.json, f"{data.get('download_id')} started" if isinstance(data, dict) else None)
    return wait_for(data["download_id"], args.json) if args.wait and isinstance(data, dict) else 0


def cmd_live(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {
        "url": args.url,
        "platform": args.platform,
        "title": args.title,
    }
    if args.channel:
        payload["channel"] = args.channel
    if args.headers:
        try:
            payload["headers"] = json.loads(args.headers)
        except ValueError:
            print("vodrip-dl: --headers must be a JSON object", file=sys.stderr)
            return 2
    data = request("POST", "/api/download/live", payload)
    emit(data, args.json, f"{data.get('download_id')} started" if isinstance(data, dict) else None)
    return wait_for(data["download_id"], args.json) if args.wait and isinstance(data, dict) else 0


def cmd_id(args: argparse.Namespace, action: str) -> int:
    data = request("POST", f"/api/download/{urllib.parse.quote(args.id, safe='')}/{action}")
    emit(data, args.json)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vodrip-dl", description=__doc__.splitlines()[0])
    parser.add_argument("--api", help="override VODRIP_API for this call")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("info", help="list qualities/size for a URL before downloading")
    p.add_argument("url")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("dl", aliases=["download"], help="download a YouTube/Twitch/Kick VOD or clip")
    p.add_argument("url")
    p.add_argument("--quality", default="source", help="source|best|worst|1080p|720p|raw yt-dlp selector")
    p.add_argument("--audio", action="store_true", help="audio only (bestaudio, no re-encode by default)")
    p.add_argument("--codec", choices=AUDIO_CODECS, default="copy")
    p.add_argument("--from", dest="from_sec", type=float, help="crop start, seconds")
    p.add_argument("--to", dest="to_sec", type=float, help="crop end, seconds")
    p.add_argument("--output", help="output filename")
    p.add_argument("--transcript", dest="transcript", action="store_true", default=None)
    p.add_argument("--no-transcript", dest="transcript", action="store_false")
    p.add_argument("--chat", action="store_true", help="also save the chat sidecar")
    p.add_argument("--title")
    p.add_argument("--channel")
    p.add_argument("--wait", action="store_true", help="print progress until the job ends")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_download)

    p = sub.add_parser("live", help="record a running livestream")
    p.add_argument("url")
    p.add_argument("--platform", choices=("twitch", "kick", "youtube"), required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--channel")
    p.add_argument("--headers", help="JSON object of extra request headers")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_live)

    p = sub.add_parser("list", help="queue + recent + completed history")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=lambda a: emit(request("GET", "/api/downloads"), a.json) or 0)

    p = sub.add_parser("status", help="one job, by download_id")
    p.add_argument("id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=lambda a: emit(request("GET", "/api/download/" + urllib.parse.quote(a.id, safe="")), a.json) or 0)

    for action in ("pause", "resume", "cancel", "remove"):
        p = sub.add_parser(action, help=f"{action} a job by download_id")
        p.add_argument("id")
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=lambda a, action=action: cmd_id(a, action))

    args = parser.parse_args(argv)
    global API
    if args.api:
        API = args.api.rstrip("/")
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
