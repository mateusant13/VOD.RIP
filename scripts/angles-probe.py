"""Stdlib-only probes for harness/angulos.tsv.

Every subcommand prints one short line and exits 0 on success, 1 on a measured
failure, or 4 with ``CANNOT-MEASURE ...`` when the input needed to answer is
absent (no server). ``--wrong`` inverts ONLY the success predicate; a
CANNOT-MEASURE stays 4 either way. The harness uses the inverted
arms as its false-green guard. Real-channel and real-VOD paths belong to metric-journeys.
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent / 'lib'))
from hidden_exec import no_window_kwargs  # noqa: E402

import argparse
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ROUTERS = REPO / "backend" / "routers"
METHODS = ("get", "post", "put", "delete", "patch")
HTTP_TIMEOUT = 7.0  # under the harness's 10s row budget, including the neg arm


def base_url() -> str:
    return f"http://127.0.0.1:{os.environ.get('VODRIP_PORT', '7897')}"


def verdict(ok: bool, line: str, wrong: bool = False) -> int:
    print(line)
    good = not ok if wrong else ok
    return 0 if good else 1


def cannot(line: str) -> int:
    print(f"CANNOT-MEASURE {line}")
    return 4


def request(path: str, method: str = "GET", body=None, timeout: float = HTTP_TIMEOUT):
    """Return (status, parsed JSON-or-None, raw bytes). Network failures raise."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        base_url() + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        try:
            parsed = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            parsed = None
        return resp.status, parsed, raw


def find_route(method: str, path: str) -> list[str]:
    """Decorators are file-relative; APIRouter(prefix=...) is the missing half."""
    found: list[str] = []
    files = sorted(ROUTERS.glob("*.py")) + [REPO / "backend" / "app.py"]
    pattern = re.compile(
        r'@(?:router|app)\.(' + "|".join(METHODS) + r')\(\s*["\']([^"\']+)["\']'
    )
    for file in files:
        text = file.read_text(encoding="utf-8", errors="replace")
        prefix_match = re.search(r'APIRouter\(\s*prefix=["\']([^"\']+)["\']', text)
        prefix = prefix_match.group(1) if prefix_match else ""
        for hit in pattern.finditer(text):
            http_method, route_path = hit.group(1).upper(), hit.group(2)
            if http_method == method.upper() and (prefix + route_path).rstrip("/") == path.rstrip("/"):
                found.append(f"{file.relative_to(REPO)}:{text[:hit.start()].count(chr(10)) + 1}")
    return found


def cmd_route(args) -> int:
    hits = find_route(args.method, args.path)
    if not hits:
        return verdict(False, f"route {args.path} NOT-REGISTERED", args.wrong)
    return verdict(True, f"route {args.path} registered at {hits[0]}", args.wrong)


def cmd_http(args) -> int:
    path = args.path if args.path.startswith("/") else "/" + args.path
    try:
        status, _, raw = request(path)
    except urllib.error.HTTPError as exc:
        # A routed answer with a non-2xx status is a measured failure, not a
        # missing server; the harness must see status=<code> and rc 1.
        return verdict(False, f"status={exc.code}", args.wrong)
    except (urllib.error.URLError, OSError) as exc:
        # Connection refused / DNS / timeout: no answer exists, not a failure.
        return cannot(f"no server at {base_url() + path} ({type(exc).__name__})")
    ok = 200 <= status < 300
    head = raw[:80].decode("utf-8", "replace").replace("\n", " ")
    return verdict(ok, f"status={status} out~={head}", args.wrong)


def cmd_shell(args) -> int:
    try:
        proc = subprocess.run(
            args.command,
            shell=True,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=args.timeout,
            cwd=REPO,
         **no_window_kwargs({}), )
    except subprocess.TimeoutExpired:
        return cannot(f"command timed out after {args.timeout}s")
    tail = " | ".join((proc.stdout or proc.stderr).strip().splitlines()[-1:])
    return verdict(proc.returncode == 0, f"rc={proc.returncode} {tail[:120]}", args.wrong)


def selfcheck() -> int:
    assert find_route("GET", "/api/health"), "health route not found"
    assert find_route("POST", "/api/preview/session/{session_id}/seek"), "seek route not found"
    assert not find_route("GET", "/api/definitely/not/a/route"), "nonsense route matched"
    assert find_route("GET", "/api/live/captions/available"), "prefixed live route not found"
    assert verdict(False, "x", True) == 0, "wrong must invert failure"
    assert verdict(True, "x", True) == 1, "wrong must invert success"
    assert cannot("absent input") == 4, "CANNOT-MEASURE must be rc 4"
    print("angles-probe selfcheck: ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selfcheck", action="store_true")
    subs = parser.add_subparsers(dest="sub")
    for name in ("route", "http", "shell"):
        sub = subs.add_parser(name)
        sub.add_argument("--wrong", action="store_true", help="invert the success predicate")
        if name == "route":
            sub.add_argument("method")
            sub.add_argument("path")
        elif name == "http":
            sub.add_argument("path")
        elif name == "shell":
            sub.add_argument("command")
            sub.add_argument("--timeout", type=float, default=9.0)
    args = parser.parse_args(argv)
    if args.selfcheck:
        return selfcheck()
    handlers = {
        "route": cmd_route,
        "http": cmd_http,
        "shell": cmd_shell,
    }
    if args.sub not in handlers:
        parser.print_help()
        return 2
    return handlers[args.sub](args)


if __name__ == "__main__":
    raise SystemExit(main())
