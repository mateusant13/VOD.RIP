#!/usr/bin/env python3
"""probe.py - ask the RUNNING app what it actually does, instead of guessing.

WHY THIS EXISTS (measured 2026-11-14, one session, six false measurements):
every wasted round in that session was the SAME defect wearing a different
hat -- the instrument asserted a contract the app never had:

  * invented a route (`/api/live/status`) that was never registered  -> 400 x3
  * read the wrong key of a real payload (`live` where the route answers
    `statuses`) and reported "0 channels live" for 14 live channels
  * demanded `master.m3u8` from a PROGRESSIVE session, got the designed
    409, and called it a 25 s timeout
  * POSTed a NEW session on every poll, so it watched six different sessions
    for 15 s and concluded "the resolve never settles"
  * quoted one field of a status line and ignored the rest of it

Each of those is prevented here by construction, not by care:

  routes  -- read from the app's own `/openapi.json`; an unknown route is an
             error that LISTS the near misses instead of a 400 you misread.
  keys    -- `keys` prints the payload's REAL top-level shape; `get` walks a
             dot path and names the path segments that were missing.
  session -- `session` creates ONE session, polls THAT sid, and branches on
             the session's own `kind` (hls -> master.m3u8, progressive ->
             stream.mp4), reporting the media proof, not just an HTTP code.
  matrix  -- runs the same measured arm over many URLs and prints one row per
             arm, never an average, so one bad arm cannot hide in a mean.

Usage (all read-only; never mutates settings):
  py -3 scripts/probe.py routes [-f substring]      # what exists, from openapi
  py -3 scripts/probe.py keys <PATH> [--method GET]
  py -3 scripts/probe.py get <PATH> <dotted.key>
  py -3 scripts/probe.py session <URL> [--height N] # true click->playable ms
  py -3 scripts/probe.py matrix <file-of-urls> [--budget 3000]

Exit: 0 the question was answered (and any budget was met) - 2 a measured arm
missed its budget - 3 the INSTRUMENT could not answer (bad route, missing key,
app down) so no claim may be made from this run.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:7897"
DEFAULT_BUDGET_MS = 3000
_TIMEOUT = 180
# A COST MEASURED UNDER STARVATION IS THE QUEUE, NOT YOUR INSTRUMENT.
# Measured 2026-11-10 (not my session, same box): `watcher run --cpu 40 -- ...`
# reported 60-70 s of startup and it was filed as "the cage has a 60 s floor";
# the same command on a quiet box answered in 0.8 s. Measured 2026-11-14 here:
# 82% CPU (the owner's game) while the preview arms ran, and the arms that
# "failed" were the frames, not the product. A latency verdict above this
# ceiling is VOID unless the caller passes --allow-busy, because the honest
# answer is "measure again", not a number.
QUIET_CEILING_PCT = 50.0


def _box_load_pct(sample_s: float = 1.0) -> float | None:
    try:
        import psutil
    except ImportError:
        return None
    try:
        return float(psutil.cpu_percent(interval=sample_s))
    except Exception:  # noqa: BLE001
        return None


def _load_gate(allow_busy: bool) -> bool:
    """False when a latency verdict must not be taken from this box state."""
    load = _box_load_pct()
    if load is None:
        # A MISSING INSTRUMENT IS NOT A QUIET BOX (review finding 6): returning
        # True here took a full latency verdict with the guard silently absent.
        # It now behaves exactly like a busy box -- no claim, exit 3 -- unless
        # the caller says load is not the subject.
        if allow_busy:
            print("box load: UNMEASURABLE (psutil absent) - --allow-busy given, proceeding")
            return True
        print("box load: UNMEASURABLE (psutil absent) - VOID")
        print("Install psutil, or pass --allow-busy when load is not the subject.")
        return False
    n = os.cpu_count() or 1
    if load > QUIET_CEILING_PCT and not allow_busy:
        print(f"box load: {load:.1f}% > quiet ceiling {QUIET_CEILING_PCT:.0f}% "
              f"({n} cores) - VOID-BUSY")
        print("These numbers would name the neighbour, not the product. "
              "Re-run quiet, or pass --allow-busy when load IS the subject.")
        return False
    print(f"box load: {load:.1f}% (ceiling {QUIET_CEILING_PCT:.0f}%)")
    return True


# --------------------------------------------------------------------------
# HTTP with the failure named, never guessed at
# --------------------------------------------------------------------------
def _req(path: str, *, data: dict | None = None, method: str | None = None,
         headers: dict | None = None, timeout: int = _TIMEOUT, limit: int = 1 << 20):
    url = path if path.startswith("http") else BASE + path
    body = json.dumps(data).encode() if data is not None else None
    hdrs = {"Content-Type": "application/json"} if body else {}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    t0 = time.perf_counter()
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
        # BOUNDED, ALWAYS (review finding 5): `get`/`keys` can name any path,
        # including a media one, and an unbounded read there is the same 90 MB
        # swallow `_probe_body` exists to prevent. A cap this size holds every
        # JSON payload these commands read and refuses to crawl a stream.
        raw = r.read(limit)
        # A TRUNCATED BODY IS NOT MALFORMED JSON, IT IS A BODY WE CHOSE NOT TO
        # READ. Parsing it anyway lands in the decode-error branch and reports
        # "invalid JSON", which is a lie about the server.
        if len(raw) >= limit:
            return r.status, f"[probe: body truncated at {limit} bytes; not parsed]", \
                (time.perf_counter() - t0) * 1000, dict(r.headers)
        ms = (time.perf_counter() - t0) * 1000
        try:
            return r.status, json.loads(raw), ms, dict(r.headers)
        except json.JSONDecodeError:
            return r.status, raw[:400], ms, dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read(limit)
        ms = (time.perf_counter() - t0) * 1000
        try:
            return e.code, json.loads(raw), ms, dict(e.headers or {})
        except json.JSONDecodeError:
            return e.code, raw[:400].decode("utf-8", "replace"), ms, dict(e.headers or {})
    except Exception as e:  # noqa: BLE001 - the instrument must say what broke
        return None, f"{type(e).__name__}: {e}", (time.perf_counter() - t0) * 1000, {}


def _is_truncated(body) -> bool:
    return isinstance(body, str) and body.startswith("[probe: body truncated")


def _openapi() -> dict:
    st, doc, _ms, _h = _req("/openapi.json", timeout=40)
    if st != 200 or not isinstance(doc, dict):
        sys.exit(f"INSTRUMENT FAULT: /openapi.json answered {st} - is the app up at {BASE}?")
    return doc


def cmd_routes(args) -> int:
    filt = ""
    if "-f" in args:
        filt = args[args.index("-f") + 1].lower()
    paths = _openapi().get("paths") or {}
    hits = 0
    for p in sorted(paths):
        if filt and filt not in p.lower():
            continue
        methods = ",".join(sorted(m.upper() for m in paths[p] if m != "parameters"))
        print(f"{methods:12s} {p}")
        hits += 1
    if not hits:
        near = [p for p in sorted(paths) if any(t in p.lower() for t in filt.replace("-", " ").split())]
        print(f"NO ROUTE matches {filt!r}. Near misses:")
        for p in near[:15]:
            print("   ", p)
        return 3
    print(f"\n{hits} route(s)")
    return 0


def _route_registered(doc: dict, path: str) -> bool:
    """True when `path` matches a REGISTERED template, concrete segments allowed.

    `/api/live/twitch?login=x` must match the template `/api/live/{platform}`.
    Comparing raw strings made this check accuse the app of a missing route
    while the route existed (measured 2026-11-14), which is the same "invented
    contract" defect the tool exists to prevent -- patience with the tool's own
    blind spots is how a wrong claim gets made.
    """
    want = path.split("?")[0].rstrip("/").split("/")
    for tmpl in (doc.get("paths") or {}):
        have = tmpl.rstrip("/").split("/")
        if len(have) != len(want):
            continue
        if all(h.startswith("{") or h == w for h, w in zip(have, want)):
            return True
    return False


def cmd_keys(args) -> int:
    if not args:
        sys.exit("usage: probe.py keys <PATH> [--method GET]")
    path = args[0]
    method = "GET"
    if "--method" in args:
        method = args[args.index("--method") + 1].upper()
    doc = _openapi()
    if not _route_registered(doc, path):
        print(f"ROUTE NOT REGISTERED: {path.split('?')[0]}")
        print("Run `probe.py routes -f <word>` - do not guess a route again.")
        return 3
    st, body, ms, _h = _req(path, data={} if method != "GET" else None, method=method)
    print(f"{method} {path} -> {st} in {ms:.0f} ms")
    if _is_truncated(body):
        # N2 (review): the truncation string is truthy and non-dict, so this
        # used to print a "shape" it never read and exit 0 -- a fresh false
        # green of the class this tool exists to kill.
        print(f"BODY TOO LARGE TO READ: {body}")
        print("This command cannot describe a body it refused to read.")
        return 3
    if isinstance(body, dict):
        print("top-level keys:")
        for k, v in body.items():
            preview = json.dumps(v)[:110] if not isinstance(v, str) else v[:110]
            print(f"   {k:26s} {type(v).__name__:8s} {preview}")
    else:
        print(f"body: {str(body)[:400]}")
    return 0 if st and st < 400 else 3


def cmd_get(args) -> int:
    if len(args) < 2:
        sys.exit("usage: probe.py get <PATH> <dotted.key>")
    path, dotted = args[0], args[1]
    st, body, ms, _h = _req(path)
    if _is_truncated(body):
        # N1 (review): blaming the payload for a body we chose not to read is
        # the "invented contract" flavour this tool exists to prevent.
        print(f"{st} in {ms:.0f} ms, but the body was NOT READ: {body}")
        print("Nothing can be said about its keys. Narrow the path, or read it with a limit.")
        return 3
    missing: list[str] = []
    cur = body
    for seg in dotted.split("."):
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        else:
            missing.append(seg)
            break
    if missing:
        print(f"{st} in {ms:.0f} ms, but {'.'.join(missing)!r} is NOT in the payload.")
        if isinstance(body, dict):
            print("payload actually has:", sorted(body)[:30])
        return 3
    print(f"{dotted} = {json.dumps(cur)[:600]}")
    return 0


# --------------------------------------------------------------------------
# The session lifecycle: ONE session, polled by its own id, branched by kind
# --------------------------------------------------------------------------
# THREE OUTCOMES, and the exit code must distinguish them (review finding 3):
#   PLAYABLE     the body's SHAPE was checked (EXTM3U / ftyp), not just its code
#   NOT-PLAYABLE the session answered, the body is not media          -> exit 2
#   CANT-ASK     the instrument could not get an answer               -> exit 3
# Collapsing the last two is how "the product never produced media" got printed
# for a session whose status poll had simply failed.
def _probe_body(url: str, *, limit: int = 2048, timeout: int = 45):
    """Status + the FIRST `limit` bytes of a (possibly huge) body.

    NEVER `r.read()` on a media endpoint: a progressive MP4 is tens of MB and
    reading it whole turns a 3 ms first-byte into a 'timeout' -- measured
    2026-11-14, this instrument reported "MEDIA NOT SERVED / TIMEOUT 30s" for a
    session that served `http=206 ftyp` in 3 ms when read with a limit.
    """
    req = urllib.request.Request(url, headers={"Range": f"bytes=0-{limit - 1}"})
    t0 = time.perf_counter()
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
        head = r.read(limit)
        ct = (r.headers.get("content-type") or "").split(";")[0]
        return r.status, head, (time.perf_counter() - t0) * 1000, ct
    except urllib.error.HTTPError as e:
        return e.code, b"", (time.perf_counter() - t0) * 1000, ""
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}".encode(), (time.perf_counter() - t0) * 1000, ""


def _playable(kind: str, st: int, blob: bytes, ct: str) -> tuple[bool, str]:
    """Is this body actually the media the caller needs? (review finding 1)

    The shape verdict used to be computed and then thrown away, so `-> OK` and
    exit 0 meant "some HTTP 200 arrived". An HLS session serving an HTML error
    page, or a progressive session serving a 200-byte JSON, passed. The proof
    string is now the DECISION, not a label printed beside it.
    """
    if kind == "hls":
        if b"#EXTM3U" in blob:
            return True, "EXTM3U"
        return False, f"http={st} NO-EXTM3U ct={ct or '?'} head={blob[:24]!r}"
    hit = any(m in blob[:64] for m in (b"ftyp", b"styp")) or b"moov" in blob or b"mdat" in blob
    if hit:
        return True, f"http={st} bytes={len(blob)} mp4 ct={ct}"
    return False, f"http={st} bytes={len(blob)} NOT-MP4 ct={ct or '?'} head={blob[:24]!r}"


def _media_ready(sid: str, kind: str, deadline_s: float = 30.0):
    """(ms, proof, outcome) until the session's OWN media endpoint serves MEDIA.

    outcome is "playable" / "not-playable" / "cant-ask". Branching on `kind` is
    the whole point: a progressive session has no master playlist (asking for
    one is a designed 409, not a timeout), and an HLS session's proof is
    `#EXTM3U` -- the body, never the status code alone.
    """
    path = "master.m3u8" if kind == "hls" else "stream.mp4"
    url = f"{BASE}/api/preview/hls/{sid}/{path}"
    t0 = time.perf_counter()
    last = ""
    transient = 0
    while time.perf_counter() - t0 < deadline_s:
        st, blob, _ms, ct = _probe_body(url)
        if st is None:
            # The transport failed: this is NOT a media verdict.
            return None, f"transport: {blob[:80].decode('utf-8', 'replace')}", "cant-ask"
        if st in (200, 206):
            el = (time.perf_counter() - t0) * 1000
            ok, proof = _playable(kind, st, blob, ct)
            return (el, proof, "playable") if ok else (None, proof, "not-playable")
        last = f"http={st}"
        if st == 409:  # kind disagreement: re-read the session, do not spin
            return None, "409 kind mismatch - re-read the session body", "kind-mismatch"
        if st in (429, 503) or st == 502 or st == 504:
            # N4 (review): the backend documents 429 as TRANSIENT and 503 as
            # retryable (`Retry-After: 1`); a gate freeze or a slow DASH mux is
            # not "the session never produced playable media". Keep waiting
            # inside the deadline, and if it never clears, say the truth.
            time.sleep(min(1.0, max(0.2, deadline_s / 30)))
            transient = st
            continue
        if st >= 500:
            time.sleep(0.2)
            continue
        # A 4xx that is not the kind race is the app refusing: terminal.
        return None, f"http={st} refused", "not-playable"
    if last in ("http=429", "http=503", "http=502", "http=504"):
        # The deadline expired while the app was still saying "retry later":
        # that is NOT a measured product failure, it is an unanswerable one.
        return None, f"TRANSIENT for {deadline_s:.0f}s (last={last}) - not a verdict", "cant-ask"
    return None, f"TIMEOUT after {deadline_s:.0f}s last={last}", "not-playable"


def _media_for(sid: str, kind: str, deadline_s: float = 30.0):
    """`_media_ready` with the session's kind reconciled against its OWN truth.

    THE KIND IS THE SESSION'S FACT, NOT THE POST's. A cold row is registered as
    `hls` and its resolve may land on `progressive` (a Twitch clip is a single
    progressive MP4 -- measured 2026-11-14: POST answered `kind=hls` and every
    later read said `progressive`). Re-reading it turns a designed 409 into one
    extra request instead of a false "MEDIA FAIL".

    A status read that FAILS stays `cant-ask` (review finding 4): the 409 is
    documented both as the settled progressive truth and as a race, so a
    transient read failure must never be reported as a product defect.
    """
    ms, proof, outcome = _media_ready(sid, kind, deadline_s)
    if outcome != "kind-mismatch":
        return ms, proof, kind, outcome
    st, fresh, _m, _h = _req(f"/api/preview/session/{sid}/status", timeout=30)
    if st is None or not isinstance(fresh, dict):
        return None, f"409 and the status read failed (http={st}) - cannot ask", kind, "cant-ask"
    actual = fresh.get("kind") or kind
    if actual == kind:
        return None, f"409 but the session still says kind={kind}", kind, "not-playable"
    ms, proof, outcome = _media_ready(sid, actual, deadline_s)
    return ms, f"{proof} (kind={actual})", actual, outcome


def cmd_session(args) -> int:
    if not args:
        sys.exit("usage: probe.py session <URL> [--height N] [--budget MS]")
    url = args[0]
    budget = DEFAULT_BUDGET_MS
    if "--budget" in args:
        budget = int(args[args.index("--budget") + 1])
    if not _load_gate("--allow-busy" in args):
        return 3
    payload = {"url": url}
    if "--height" in args:
        payload["prefer_height"] = int(args[args.index("--height") + 1])

    st, body, post_ms, _h = _req("/api/preview/session", data=payload, method="POST")
    if st is None:
        print(f"POST could not be made: {str(body)[:200]}")
        return 3
    if not isinstance(body, dict):
        print(f"POST {st} answered a non-JSON body: {str(body)[:200]}")
        return 3
    if st >= 400:
        print(f"POST {st} in {post_ms:.0f} ms: {str(body.get('detail'))[:200]}")
        return 2 if st in (400, 403, 404, 410) else 3
    sid = body.get("session_id") or body.get("id")
    if not sid:
        print("no session_id in the POST body - payload keys:", sorted(body)[:25])
        return 3
    kind = body.get("kind") or "hls"
    print(f"session {sid[:8]} kind={kind} resolving={body.get('resolving')} "
          f"ready={body.get('playlist_ready')} POST={post_ms:.0f} ms")

    # Poll THIS session (never re-POST: a fresh POST is a different session).
    polled = 0
    sbody = body
    while sbody.get("resolving") and polled < 40:
        time.sleep(1.0)
        polled += 1
        pst, sbody, _ms, _h = _req(f"/api/preview/session/{sid}/status", timeout=30)
        if pst is None or pst >= 400:
            print(f"  STATUS POLL FAILED (http={pst}) after {polled}s - cannot ask")
            return 3
        if not isinstance(sbody, dict):
            print(f"  status poll answered non-JSON: {str(sbody)[:120]}")
            return 3
        if not sbody.get("resolving"):
            print(f"  resolve settled after {polled}s: "
                  f"ready={sbody.get('playlist_ready')} err={str(sbody.get('resolve_error'))[:90]}")
            kind = sbody.get("kind") or kind
            break

    media_ms, proof, kind, outcome = _media_for(sid, kind)
    if outcome == "cant-ask":
        print(f"CANNOT ASK: {proof}")
        return 3
    if media_ms is None:
        print(f"MEDIA NOT SERVED: {proof}")
        print(f"INSTRUMENT VERDICT: the session answered and the body is not playable "
              f"(resolve_error={str(sbody.get('resolve_error') or '')[:120]!r})")
        return 2
    total = post_ms + media_ms
    flag = "OK" if total <= budget else f"OVER BUDGET by {total - budget:.0f} ms"
    print(f"media={media_ms:.0f} ms total={total:.0f} ms budget={budget} -> {flag} [{proof}]")
    return 0 if total <= budget else 2


def cmd_matrix(args) -> int:
    if not args:
        sys.exit("usage: probe.py matrix <file-of-urls> [--budget MS]")
    src = args[0]
    budget = DEFAULT_BUDGET_MS
    if "--budget" in args:
        budget = int(args[args.index("--budget") + 1])
    urls = [ln.strip() for ln in open(src, encoding="utf-8") if ln.strip() and not ln.startswith("#")]
    if not urls:
        sys.exit(f"{src} holds no URLs")
    if not _load_gate("--allow-busy" in args):
        return 3
    worst = 0
    rows = 0
    served = 0      # rows whose body was PROVEN playable (review finding 2)
    cant_ask = 0
    for u in urls:
        st, body, post_ms, _h = _req("/api/preview/session", data={"url": u}, method="POST")
        if not isinstance(body, dict):
            print(f"{u[-46:]:46s} POST={st} {post_ms:6.0f} ms  CANNOT ASK (non-JSON body)")
            cant_ask += 1
            rows += 1
            continue
        sid = body.get("session_id")
        if not sid:
            detail = body.get("detail")
            print(f"{u[-46:]:46s} POST={st} {post_ms:6.0f} ms  NO SESSION {str(detail)[:60]}")
            rows += 1
            continue
        kind = body.get("kind") or "hls"
        media_ms, proof, kind, outcome = _media_for(sid, kind)
        rows += 1
        if outcome == "cant-ask":
            print(f"{u[-46:]:46s} kind={kind:12s} CANNOT ASK: {proof[:46]}")
            cant_ask += 1
            continue
        if media_ms is None:
            print(f"{u[-46:]:46s} kind={kind:12s} POST={post_ms:6.0f} ms  NOT PLAYABLE: {proof[:46]}")
            continue
        served += 1
        total = post_ms + media_ms
        worst = max(worst, total)
        mark = "ok" if total <= budget else "OVER"
        print(f"{u[-46:]:46s} kind={kind:12s} POST={post_ms:6.0f} media={media_ms:7.0f} "
              f"total={total:7.0f} ms {mark:4s} [{proof[:36]}]")
    print(f"\n{rows} arm(s), {served} served playable media, worst={worst:.0f} ms, "
          f"budget={budget} ms, cannot-ask={cant_ask}")
    if cant_ask:
        # A run that could not ask permits no claim, in either direction.
        print("VERDICT: VOID - at least one arm could not be asked.")
        return 3
    if served != rows or served == 0:
        print(f"VERDICT: FAIL - {rows - served} of {rows} arm(s) served no playable media.")
        return 2
    return 0 if worst <= budget else 2


COMMANDS = {
    "routes": cmd_routes,
    "keys": cmd_keys,
    "get": cmd_get,
    "session": cmd_session,
    "matrix": cmd_matrix,
}


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__)
        return 3
    fn = COMMANDS.get(argv[1])
    if fn is None:
        print(f"unknown command {argv[1]!r}; one of: {', '.join(COMMANDS)}")
        return 3
    return fn(argv[2:])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
