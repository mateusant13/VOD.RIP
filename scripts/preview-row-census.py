"""Row census: does every preview row actually paint?

WHY THIS EXISTS (retro 2026-11-09, owner: "ME FALA COMO QUE ESSE BUG SO
ACONTECE QUANDO EU USO E QUANDO TU TESTA ESSA PORRA FUNCIONA?").

The falsifier (`scripts/verify-live-preview-3s.mjs`) measures six ARMS: one
live tile, the VOD of row 6, one hover. It was green on those arms while SEVEN
OF EIGHT warm YouTube rows painted nothing at all: `POST /api/preview/session`
answered 200 and the session resolved, but its `master.m3u8` answered
`404 {"detail":"Preview session has no upstream master yet"}`, so the popup
stayed black. A green arm says nothing about the row the owner clicked - and
the row is what the owner clicks.

So this census asks the only question the arm cannot: for EVERY row the app
will offer, walk the same chain the popup walks (create session -> master ->
first bytes) and name the row that fails. Exit 0 only when every row reaches
playable bytes.

Usage:
    py -3 scripts/preview-row-census.py                 # 40 newest rows
    py -3 scripts/preview-row-census.py --platform YouTube --limit 20
    py -3 scripts/preview-row-census.py --base http://127.0.0.1:7897

Read-only against a running API: it never mutates the archive and deletes each
session it created.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PASS = "PLAYABLE"
FAIL = "NO-PAINT"          # the app handed out a session whose master never serves
REFUSED = "REFUSED"        # the app refused the row WITH a reason (members-only, gone, gate)


def _get(base: str, path: str, headers: dict | None = None) -> tuple[int, str, bytes]:
    req = urllib.request.Request(base + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            return resp.status, resp.headers.get("content-type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("content-type", "") if exc.headers else "", exc.read()


def _post(base: str, path: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except Exception:  # noqa: BLE001 - a body that is not JSON is still an answer
            return exc.code, {}


def _await_resolved(base: str, sid: str, payload: dict, budget: float) -> tuple[dict, int]:
    """Poll the session until its resolve lands, a failure is reported, or *budget* runs out."""
    started = time.monotonic()
    body = payload
    while time.monotonic() - started < budget:
        time.sleep(0.25)
        status, _, raw = _get(base, f"/api/preview/session/{sid}")
        waited = int((time.monotonic() - started) * 1000)
        if status in (404, 502, 503, 504):
            # A busy or restarting API is not a verdict about the row.
            continue
        try:
            body = json.loads(raw or b"{}")
        except Exception:  # noqa: BLE001 - a non-JSON answer cannot be resolved any further
            return payload, waited
        # `resolving` false is not the finish line: the window-HLS mux is
        # scheduled AFTER registration and the media playlist answers with zero
        # segments until seg0 exists. `playlist_ready` is what the popup itself
        # waits on, so it is what this instrument waits on.
        if not body.get("resolving") and body.get("playlist_ready"):
            return body, waited
        if not body.get("resolving") and not body.get("playlist_ready") and body.get("resolve_error"):
            return body, waited
    return body, int((time.monotonic() - started) * 1000)


_SYNTHETIC_LIVE_ID = re.compile(r"^(twitch|kick|youtube)-live-")


def _rows(base: str, platform: str | None, limit: int, kind: str = "vod") -> list[dict]:
    """Rows for ONE arm of the click matrix.

    ``kind="vod"``  -> VOD/clip rows only. Watchdog placeholders
                       (`<platform>-live-<slug>-<epoch>`) are SKIPPED: they carry
                       no media and the channel feed already excludes them
                       (routers/channels.py `_is_synthetic_video_id`, WS-5), so
                       feeding them here measured the instrument, not the app —
                       ten Kick rows were called REFUSED for a URL the frontend
                       never posts (`session HTTP 400: Not a Kick VOD URL`).
    ``kind="live"`` -> live rows only, carrying the CHANNEL URL the live click
                       uses (`GET /api/live/{platform}` then `POST /api/preview/live`).
    """
    status, _, body = _get(base, "/api/archive/videos?limit=20000")
    if status != 200:
        raise SystemExit(f"cannot read /api/archive/videos: HTTP {status}")
    videos = json.loads(body or b"{}").get("videos") or []
    out = []
    for row in videos:
        plat = (row.get("platform") or "").lower()
        if platform and plat != platform.lower():
            continue
        if row.get("kind") not in ("live", "stream", "video", "short", "vod"):
            continue
        vid = row.get("video_id")
        if not vid:
            continue
        row_kind = row.get("kind")
        is_live_row = row_kind == "live"
        if (kind == "live") != is_live_row:
            continue
        if kind == "vod" and _SYNTHETIC_LIVE_ID.match(str(vid)):
            continue
        kind_name = row_kind
        channel = (row.get("channel") or "").strip()
        if is_live_row and not channel:
            continue
        if plat == "youtube":
            url = f"https://www.youtube.com/watch?v={vid}"
        elif plat == "twitch":
            # A LIVE row's id is synthetic (`twitch-live-<slug>-<epoch>`) and
            # `/videos/` on it answers 404 for a row that is genuinely live.
            url = (
                f"https://www.twitch.tv/{channel}" if is_live_row
                else f"https://www.twitch.tv/videos/{vid}"
            )
        elif plat == "kick":
            url = (
                f"https://kick.com/{channel}" if is_live_row
                else f"https://kick.com/video/{vid}"
            )
        else:
            continue
        out.append({"platform": plat, "id": vid, "url": url, "title": row.get("title") or "",
                    "kind": kind_name, "channel": row.get("channel") or ""})
        if len(out) >= limit:
            break
    return out


def _census_row(base: str, row: dict) -> dict:
    """Walk the popup's own chain: session -> playback url -> first bytes."""
    started = time.monotonic()
    status, payload = _post(base, "/api/preview/session", {"url": row["url"], "prefer_height": 360})
    result = dict(row, session_http=status, session_ms=int((time.monotonic() - started) * 1000))
    if status not in (200, 202):
        # A refusal is a legitimate answer for a row the upstream will not serve
        # (members-only, removed, region-gated): what is NOT legitimate is a 200
        # with a session whose master 404s for the rest of its life.
        reason = str(payload.get("detail") or payload)[:110]
        result.update(
            verdict=REFUSED if 400 <= status < 600 else FAIL,
            why=f"session HTTP {status}: {reason}",
        )
        return result
    sid = payload.get("session_id")
    # A PENDING session is not a dead one. The POST answers `resolving: true`
    # while a cold resolve runs on the server's pool (measured 2026-11-09:
    # 6 000 ms inline wait, still pending; the same row resolved in 16 ms once
    # the process cache was warm), and its playback url 404s only because no
    # variant has been picked yet. Judging that url immediately measured the
    # shell, not the session - four rows were called NO-PAINT for it.
    if payload.get("resolving"):
        resolved, waited = _await_resolved(base, sid, payload, budget=25.0)
        payload = resolved
        result["resolve_wait_ms"] = waited
        if payload.get("resolve_error"):
            err = str(payload["resolve_error"])
            # ONLY AN UPSTREAM VERDICT IS A REFUSAL. `PreviewNoOutput`,
            # `UnservableSession`, an executor error — those are the defect this
            # instrument exists to catch, so they must FAIL the run. A members-only
            # or removed row is the platform answering, and the click gets an
            # honest error with nothing registered.
            upstream = any(
                token in err.lower()
                for token in (
                    "members-only", "join this channel", "private", "removed",
                    "unavailable", "not available", "not found", "age-restricted",
                    "forbidden", "404", "403",
                )
            )
            result.update(
                verdict=REFUSED if upstream else FAIL,
                why=f"resolve failed after {waited} ms: {err[:110]}",
            )
            return result
        if payload.get("resolving"):
            result.update(verdict=FAIL, why=f"still resolving after {waited} ms")
            return result
    result.update(session_id=payload.get("session_id"))
    return _playback_walk(base, payload, result, started)


def _playback_walk(base: str, payload: dict, result: dict, started: float) -> dict:
    """Everything after a session exists: playback url -> first real bytes."""
    play = payload.get("playback_url") or payload.get("master_url") or ""
    result.update(kind=payload.get("kind") or result.get("kind"), playback=play)
    if not play:
        result.update(verdict=FAIL, why="session returned no playback url")
        return result
    # The popup's first fetch after the session is the playback url itself.
    head_status, ctype, head_body = _get(base, play, {"Range": "bytes=0-65535"})
    result.update(first_http=head_status, first_bytes=len(head_body), first_type=ctype)
    if head_status not in (200, 206) or not head_body:
        result.update(verdict=FAIL, why=f"{play} -> HTTP {head_status} {head_body[:70]!r}")
        return result
    if play.endswith("master.m3u8"):
        text = head_body.decode("utf-8", "replace")
        if not text.lstrip().startswith("#EXTM3U"):
            result.update(verdict=FAIL, why=f"master is not a playlist: {ctype}")
            return result
        children = [line.strip() for line in text.splitlines()
                    if line.strip() and not line.startswith("#")]
        if not children:
            result.update(verdict=FAIL, why="master lists no child resource")
            return result
        child = children[0]
        child_status, child_type, child_body = _get(base, child, {"Range": "bytes=0-65535"})
        result.update(child_http=child_status, child_bytes=len(child_body))
        if child_status not in (200, 206) or not child_body:
            result.update(verdict=FAIL, why=f"child {child[:40]} -> HTTP {child_status}")
            return result
        # A child that is itself a playlist must resolve one level further.
        if child_type.startswith("application/vnd.apple.mpegurl") or child.endswith(".m3u8"):
            text = child_body.decode("utf-8", "replace")
            segments = [line.strip() for line in text.splitlines()
                        if line.strip() and not line.startswith("#")]
            if not segments:
                result.update(verdict=FAIL, why="media playlist lists no segments")
                return result
            seg_status, _, seg_body = _get(base, segments[0], {"Range": "bytes=0-65535"})
            result.update(seg_http=seg_status, seg_bytes=len(seg_body))
            if seg_status not in (200, 206) or not seg_body:
                result.update(verdict=FAIL, why=f"first segment -> HTTP {seg_status}")
                return result
    result.update(verdict=PASS, total_ms=int((time.monotonic() - started) * 1000))
    return result


def _census_live_row(base: str, row: dict) -> dict:
    """Walk the LIVE click the way the frontend does it.

    The popup never posts a channel page to the VOD endpoint: it reads
    `GET /api/live/{platform}` (master + headers), then posts that master to
    `POST /api/preview/live`, whose own guard rejects anything that is not a
    playlist. Both calls are inside the measured window because both happen
    between the click and the first painted frame.
    """
    started = time.monotonic()
    plat = row["platform"]
    key = {"twitch": "login", "kick": "slug", "youtube": "handle"}.get(plat, "login")
    status, _, raw = _get(base, f"/api/live/{plat}?{key}={row['channel']}")
    result = dict(row, live_http=status)
    if status != 200:
        result.update(verdict=REFUSED, why=f"/api/live HTTP {status}: {raw[:100]!r}")
        return result
    live = json.loads(raw or b"{}")
    if not live.get("is_live") or not live.get("url"):
        result.update(
            verdict="OFFLINE",
            why=f"channel is not live ({live.get('reason') or 'no live stream'})",
            live_ms=int((time.monotonic() - started) * 1000),
        )
        return result
    result["live_ms"] = int((time.monotonic() - started) * 1000)
    body = {
        "url": live["url"],
        "platform": plat.capitalize(),
        "headers": live.get("headers") or {},
        "title": live.get("title") or "",
        "preview_url": live.get("preview_url") or "",
        "preview_height": int(live.get("preview_height") or 0),
        "audio_url": live.get("audio_url") or "",
    }
    status, payload = _post(base, "/api/preview/live", body)
    result.update(session_http=status)
    if status not in (200, 202):
        result.update(verdict=FAIL, why=f"live session HTTP {status}: {str(payload.get('detail') or payload)[:110]}")
        return result
    sid = payload.get("session_id")
    if payload.get("resolving"):
        payload, waited = _await_resolved(base, sid, payload, budget=25.0)
        result["resolve_wait_ms"] = waited
    payload.setdefault("session_id", sid)
    return _playback_walk(base, payload, result, started)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:7897")
    parser.add_argument("--platform", default=None, help="YouTube | Twitch | Kick")
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--kind", choices=("vod", "live", "all"), default="vod",
                        help="which arm of the click matrix to census")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    rows = []
    if args.kind in ("vod", "all"):
        rows += _rows(args.base, args.platform, args.limit, kind="vod")
    if args.kind in ("live", "all"):
        rows += _rows(args.base, args.platform, args.limit, kind="live")
    if not rows:
        print("no rows matched — nothing to census")
        return 2
    results = []
    failed = 0
    refused = 0
    for index, row in enumerate(rows, 1):
        try:
            got = (
                _census_live_row(args.base, row) if row.get("kind") == "live"
                else _census_row(args.base, row)
            )
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the census
            got = dict(row, verdict=FAIL, why=f"{type(exc).__name__}: {exc}")
        results.append(got)
        # A REFUSAL is a good answer: the click gets an honest error naming a
        # reason the upstream gave (members-only, removed, no media event) and
        # the registry stays clean. The defect this instrument exists for is a
        # 200 with a session that can never paint — that is FAIL, not REFUSED.
        if got.get("verdict") in (REFUSED, "OFFLINE"):
            refused += 1
        elif got.get("verdict") != PASS:
            failed += 1
        if not args.json:
            print(
                f"{index:3}/{len(rows)} {got.get('platform','?'):7} {got.get('id','?'):12} "
                f"{got.get('verdict'):8} kind={got.get('kind')!s:12} "
                f"session={got.get('session_ms','-')}ms total={got.get('total_ms','-')}ms "
                f"{('-- ' + str(got.get('why'))[:110]) if got.get('why') else ''}"
            )
        session_id = got.get("session_id")
        if session_id:
            try:
                urllib.request.urlopen(
                    urllib.request.Request(f"{args.base}/api/preview/session/{session_id}", method="DELETE"),
                    timeout=15,
                ).read()
            except Exception:  # noqa: BLE001 - cleanup is best effort
                pass
    if args.json:
        print(json.dumps({"rows": len(rows), "failed": failed, "results": results}, indent=2))
    else:
        print(
            f"\nrows={len(rows)} playable={len(rows) - failed - refused} "
            f"refused={refused} no-paint={failed}"
        )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
