#!/usr/bin/env python3
"""metric-load-driver.py — the in-repo load driver for scripts/metric-gate.py.

The gate's bundled driver path (the metric-load-audit skill) is gone, so the gate
Refuses before measuring anything. This is the replacement, driven with
METRIC_LOAD_DRIVER=scripts/metric-load-driver.py. It implements the gate's contract
exactly and nothing more:

    python scripts/metric-load-driver.py --base-url URL --journeys TSV \
        --ramp 1,10,40 --level-seconds 240 --think 1.0 --out SCORECARD.tsv

One scorecard TSV is written with the columns the gate's `judge()` reads:
    id  tier  in_b  out_b  p50  p95  p99  n  ceiling  correctness  verdict  command

Every sample is a REAL HTTP request to --base-url. A row that cannot be executed
(unknown method, malformed body, unresolved {step.field} placeholder) is a typed
CANNOT-EXECUTE refusal with a non-zero exit code and NO scorecard — never a silent
skip and never a fabricated sample. A response that answers but misses its `expect`
predicate is an honest correctness FAIL sample, not a refusal.

`--ramp` lists concurrent user levels; `--level-seconds` is the wall time per level;
`--think` is one user's pause between complete walks of the journey list (the same
user re-enters the flow after reading a page). Latency percentiles are nearest-rank
over the samples actually observed, never interpolated.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

SCORE_COLUMNS = [
    "id", "tier", "in_b", "out_b", "p50", "p95", "p99", "n", "ceiling",
    "correctness", "verdict", "command",
]
REQUIRED_JOURNEY_COLUMNS = ("journey", "step", "method", "path", "body", "expect", "ceiling")
PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_.-]*)\}")
TIMEOUT_SEC = 30


class CannotExecute(Exception):
    """A declared journey row cannot be turned into a real request."""


@dataclass
class Journey:
    journey: str
    step: str
    method: str
    path: str
    body: str
    expect: str
    ceiling: float
    key: str = ""

    def __post_init__(self) -> None:
        self.key = f"{self.journey}.{self.step}"


@dataclass
class Sample:
    ms: float
    out_b: int
    ok: bool


@dataclass
class Recorder:
    """Per-(level, step) samples; one lock because the user threads share it."""
    samples: dict[tuple[int, str], list[Sample]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, level: int, key: str, sample: Sample) -> None:
        with self.lock:
            self.samples.setdefault((level, key), []).append(sample)


def read_journeys(path: Path) -> list[Journey]:
    """Plain tab split, exactly like the gate's `_tsv_parts` reader."""
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        raise CannotExecute(f"journeys file {path} is empty")
    header = [c.strip() for c in lines[0].split("\t")]
    missing = [c for c in REQUIRED_JOURNEY_COLUMNS if c not in header]
    if missing:
        raise CannotExecute(f"journeys file {path} has no column(s): {', '.join(missing)}")
    idx = {c: header.index(c) for c in REQUIRED_JOURNEY_COLUMNS}
    rows: list[Journey] = []
    for ln in lines[1:]:
        cells = [c.strip() for c in ln.split("\t")]
        if len(cells) <= max(idx.values()):
            raise CannotExecute(f"journeys file {path}: row has {len(cells)} cells, header has {len(header)}")
        try:
            ceiling = float(cells[idx["ceiling"]])
        except ValueError as exc:
            raise CannotExecute(f"journey row {cells[idx['journey']]}.{cells[idx['step']]}: "
                                f"ceiling {cells[idx['ceiling']]!r} is not a number") from exc
        row = Journey(
            journey=cells[idx["journey"]], step=cells[idx["step"]],
            method=cells[idx["method"]].upper(), path=cells[idx["path"]],
            body=cells[idx["body"]], expect=cells[idx["expect"]], ceiling=ceiling,
        )
        if not row.journey or not row.step or not row.path:
            raise CannotExecute(f"journey row {row.key}: journey, step and path are required")
        if row.method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            raise CannotExecute(f"journey row {row.key}: unsupported method {row.method!r}")
        if row.body and row.method in ("POST", "PUT", "PATCH"):
            try:
                json.loads(row.body)
            except ValueError as exc:
                raise CannotExecute(f"journey row {row.key}: body is not valid JSON: {exc}") from exc
        rows.append(row)
    if not rows:
        raise CannotExecute(f"journeys file {path} declares no steps")
    return rows


def resolve(template: str, context: dict[str, object], key: str) -> str:
    """Replace {step.field} from earlier responses; refuse on anything unresolved."""
    def sub(match: re.Match[str]) -> str:
        token = match.group(1)
        if "." not in token:
            raise CannotExecute(f"journey row {key}: placeholder {{{token}}} must be step.field")
        step, name = token.split(".", 1)
        value = context.get(step)
        if isinstance(value, dict) and name in value:
            found = value[name]
        elif token in context:
            found = context[token]
        else:
            raise CannotExecute(
                f"journey row {key}: cannot execute {template!r} — no prior response supplied "
                f"{token} (checked step {step!r})"
            )
        if isinstance(found, (dict, list)):
            return json.dumps(found, separators=(",", ":"), ensure_ascii=False)
        return str(found)

    return PLACEHOLDER.sub(sub, template)


def percentile(sorted_values: list[float], fraction: float) -> float:
    """Nearest-rank percentile: sample #ceil(n*fraction), never an invention."""
    if not sorted_values:
        raise CannotExecute("percentile of zero samples")
    rank = max(1, math.ceil(len(sorted_values) * fraction))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def request(base_url: str, method: str, path: str, body: str) -> tuple[int, bytes, float]:
    data = body.encode("utf-8") if body else None
    headers = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(base_url.rstrip("/") + path, data=data,
                                 headers=headers, method=method)
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as response:
            raw, status = response.read(), response.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read(), exc.code
    except (urllib.error.URLError, OSError) as exc:
        # A failed transport is a real observation with no body, not a fabricated
        # latency. The correctness predicate fails and the gate reports the breach.
        return 0, b"", (time.perf_counter() - started) * 1000.0
    return status, raw, (time.perf_counter() - started) * 1000.0


def correct(expect: str, status: int, raw: bytes) -> bool:
    if not 200 <= status < 300 or not expect:
        return False
    text = raw.decode("utf-8", "replace")
    if expect in text:
        return True
    try:
        compact = json.dumps(json.loads(text), separators=(",", ":"), ensure_ascii=False)
    except (ValueError, TypeError):
        return False
    return expect in compact


def walk_user(level: int, rows: list[Journey], base_url: str, think: float,
              deadline: float, recorder: Recorder, abort: threading.Event) -> None:
    """One user walks the journey list until this level's window closes."""
    context: dict[str, object] = {}
    while not abort.is_set() and time.monotonic() < deadline:
        for row in rows:
            if abort.is_set() or time.monotonic() >= deadline:
                return
            path = resolve(row.path, context, row.key)
            body = resolve(row.body, context, row.key) if row.body else ""
            status, raw, ms = request(base_url, row.method, path, body)
            recorder.add(level, row.key, Sample(ms, len(raw), correct(row.expect, status, raw)))
            if 200 <= status < 300:
                try:
                    parsed = json.loads(raw.decode("utf-8", "replace"))
                except (ValueError, TypeError):
                    parsed = None
                if isinstance(parsed, dict):
                    context[row.step] = parsed
                    context[row.key] = parsed
        if think > 0:
            abort.wait(min(think, max(0.0, deadline - time.monotonic())))


def measure(base_url: str, rows: list[Journey], levels: list[int], level_seconds: int,
            think: float, recorder: Recorder) -> None:
    abort = threading.Event()
    try:
        for level in levels:
            deadline = time.monotonic() + level_seconds
            with ThreadPoolExecutor(max_workers=level, thread_name_prefix=f"metric-u{level}") as pool:
                futures = [
                    pool.submit(walk_user, level, rows, base_url, think, deadline, recorder, abort)
                    for _ in range(level)
                ]
                for future in as_completed(futures):
                    try:
                        future.result()
                    except CannotExecute:
                        abort.set()
                        raise
    finally:
        abort.set()


def write_scorecard(out: Path, rows: list[Journey], levels: list[int], recorder: Recorder) -> None:
    lines = ["\t".join(SCORE_COLUMNS)]
    for level in levels:
        for row in rows:
            samples = recorder.samples.get((level, row.key), [])
            if not samples:
                raise CannotExecute(f"journey row {row.key} at level {level}: "
                                    "step produced no sample — refusing instead of skipping it")
            latencies = sorted(s.ms for s in samples)
            p95 = percentile(latencies, 0.95)
            ok = sum(1 for s in samples if s.ok)
            correctness = "PASS" if ok == len(samples) else "FAIL"
            verdict = "OVER" if p95 > row.ceiling * 1000 else ("FAIL" if correctness == "FAIL" else "PASS")
            lines.append("\t".join([
                f"journey.{row.key}@{level}u", f"T{level}",
                "0", str(max(s.out_b for s in samples)),
                f"{percentile(latencies, 0.50):.1f}", f"{p95:.1f}",
                f"{percentile(latencies, 0.99):.1f}", str(len(samples)),
                f"{row.ceiling:g}", correctness, verdict,
                f"{row.method} {row.path}",
            ]))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")


def selfcheck() -> int:
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.95) == 4.0, "nearest-rank p95"
    assert percentile([10.0] * 20, 0.5) == 10.0, "p50"
    assert resolve("{open.session_id}", {"open": {"session_id": "abc"}}, "vod.seek") == "abc"
    try:
        resolve("{missing.field}", {}, "vod.seek")
    except CannotExecute as exc:
        assert "cannot execute" in str(exc) and "missing.field" in str(exc)
    else:
        raise AssertionError("unresolved placeholder must refuse")
    assert correct('"ok":true', 200, b'{"ok": true}'), "compacted JSON predicate"
    assert not correct('"ok":true', 500, b'{"ok":true}'), "HTTP error must fail correctness"
    print("metric-load-driver selfcheck: percentile, placeholder refusal, predicate — PASS", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    if "--selfcheck" in (list(sys.argv[1:]) if argv is None else list(argv)):
        return selfcheck()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--journeys", required=True)
    ap.add_argument("--ramp", default="1")
    ap.add_argument("--level-seconds", type=int, default=240)
    ap.add_argument("--think", type=float, default=1.0)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    out = Path(args.out)
    try:
        rows = read_journeys(Path(args.journeys))
        levels = []
        for part in args.ramp.split(","):
            if not part.strip():
                continue
            try:
                level = int(part)
            except ValueError as exc:
                raise CannotExecute(f"--ramp level {part!r} is not an integer") from exc
            if level < 1:
                raise CannotExecute(f"--ramp level {level} must be >= 1")
            levels.append(level)
        if not levels:
            raise CannotExecute("--ramp declares no levels")
        if args.level_seconds < 1:
            raise CannotExecute("--level-seconds must be >= 1")
        if args.think < 0:
            raise CannotExecute("--think must be >= 0")
        recorder = Recorder()
        measure(args.base_url, rows, levels, args.level_seconds, args.think, recorder)
        write_scorecard(out, rows, levels, recorder)
    except CannotExecute as exc:
        print(f"metric-load-driver: CANNOT-EXECUTE — {exc}", flush=True)
        return 3
    total = sum(len(s) for s in recorder.samples.values())
    print(f"metric-load-driver: {total} real sample(s), {len(rows)} step(s), "
          f"{len(levels)} level(s) — scorecard {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
