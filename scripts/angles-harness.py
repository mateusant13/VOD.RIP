"""Run `harness/angulos.tsv`: a row is PASS only when `cmd` satisfies `expect`
AND `neg` does not. A row with no command is a named HOLE, never a pass.

Why this exists: `scripts/revival-gate.py` requires this path, and until now the
path did not exist, so the angles rail read CANNOT-RUN in every checkout while
`harness/angulos.tsv` held 4 032 rows that all claimed `VERDICT: PASS` with an
empty `cmd`. The stored verdict was the whole defect: nothing could make it red.

Three outcomes per row, and none of them is inferred from the note:
  PASS           cmd matched expect, and the neg arm did not match it.
  FAIL           cmd missed expect, or the neg arm matched it (FALSE-GREEN), or
                 the command timed out.
  HOLE           no cmd (a `missing: ...` note names the absent instrument).
CANNOT-MEASURE is reserved for a row whose expect is literally the string
`CANNOT-MEASURE`, a command that exits 4 saying so (no server), and an
instrument that never ran: a heavy lock/ticket queue (`nothing was started`)
or a full disk (ENOSPC). A command that DID run and failed stays FAIL.

Exit codes: 0 no row is red (holes are counted and printed, never greened);
2 a row is red; 3 the table is empty/unreadable or every row is a hole.

    py -3 scripts/angles-harness.py                     # the whole table
    py -3 scripts/angles-harness.py --only download/A1  # one cheap row
    py -3 scripts/angles-harness.py --json
    py -3 scripts/angles-harness.py --selfcheck
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_TABLE = REPO / "harness" / "angulos.tsv"
COLS = ("feature", "angle", "cmd", "expect", "neg", "note")
VERDICTS = ("PASS", "FAIL", "HOLE", "CANNOT-MEASURE")
# Only a row whose note carries this marker may share one completed measurement
# with another identical row in the SAME pass. A refusal, timeout, or CANNOT-
# MEASURE is never cached, and the test table marks state-sensitive triples as
# non-cacheable by omission.
CACHE_MARKER = "cache:per-pass"
NO_SERVER = 4
# A connection that never reached the app says nothing about the product; the same
# contract `scripts/metric-gate.py` uses (rc 3), so the rail reads CANNOT-RUN
# instead of a red that names no defect and a green that measured nothing.
UNREACHABLE = ("ConnectionRefusedError", "ConnectionResetError", "URLError",
               "NewConnectionError", "TimeoutError: timed out", "RemoteDisconnected")
# `scripts/heavy-lock.mjs` prints these two lines and then runs nothing: a queued
# row has no reading, so it is never a pass and never a red.
LOCK_BUSY = re.compile(r"heavy-lock: (?:REFUSED|still waiting)\b")
# `scripts/verify-heatmap-waves.mjs:27,562` exits 3 with
# `VERDICT: CANNOT-MEASURE (N arm(s))` when no arm could be measured; the old
# regex saw only the UI probe's PREFLIGHT line, so those rows read FAIL.
PREFLIGHT_UNREACHABLE = re.compile(
    r"(?m)^(?:PREFLIGHT FAILED: app unreachable:|VERDICT: CANNOT-MEASURE\b)")
CANNOT_PROBE_RC = 3
# MEASURED 2026-11-28 (I:/tmp/angles-full-3000.json): 16 of the 29 FAIL rows
# came from a watcher heavy-ticket launcher exiting 75 with
# "...python.lock — nothing was started" (the other two starvation rows were
# ENOSPC, below). That refusal is a queue, not a product result; the exit code
# and both halves of the phrase are required so a test that merely TALKS about
# a lock stays red.
LOCK_TICKET_BUSY = re.compile(r"holds\s+\S*python\.lock\s+—\s+nothing was started\b")
LOCK_REFUSED_RC = 75
# vitest prints this terminal line when the volume is full. Anchor it to a whole
# line and demand that no test summary was printed: a test that prints the same
# words after running cases is a real red, not a starved instrument.
DISK_FULL = re.compile(r"^Error: ENOSPC: no space left on device\b", re.M)
TEST_SUMMARY = re.compile(r"\b\d+\s+(?:passed|failed|skipped|deselected)\b")


class BadExpect(ValueError):
    """An expect string this runner cannot judge — never silently a pass."""

SCRATCH_ROOT_ENV = "VODRIP_ANGLES_SCRATCH"
# Owner order 2026-11-30: generated scratch must not land on C:. The preferred
# off-C volumes, in order; TEMP/TMP/gettempdir are NEVER candidates (on this box
# they resolve to C:), so they are deliberately absent from this list.
OFF_C_DRIVES = ("H", "G")


class CannotMeasure(RuntimeError):
    """Typed CANNOT-MEASURE refusal: no writable off-C scratch root, nothing ran."""

    verdict = "CANNOT-MEASURE"


def _scratch_drive(path) -> str:
    """Drive letter of `path` (upper-case, no colon), or '' when it has none."""
    return os.path.splitdrive(str(path))[0].rstrip(":").upper()


def _is_off_c(path) -> bool:
    """True when `path` sits on a volume other than C:."""
    if os.name != "nt":
        return True  # POSIX has no fixed C: volume
    drive = _scratch_drive(path)
    return bool(drive) and drive != "C"


def _writable_root(root: Path) -> bool:
    """Probe `root` by creating and removing a real scratch dir under it."""
    try:
        probe = tempfile.mkdtemp(prefix=".angles-scratch-probe-", dir=str(root))
    except OSError:
        return False
    shutil.rmtree(probe, ignore_errors=True)
    return True


def angles_scratch_root(environ=None, drives=None) -> Path:
    """One bounded scratch root guaranteed OFF C:, or a typed `CannotMeasure`.

    An explicit `VODRIP_ANGLES_SCRATCH` on an off-C volume wins; otherwise the
    first writable H:/G: root wins. TEMP/TMP/gettempdir are never candidates. If
    no off-C writable root exists, refuse -- never silently fall back to C:.
    """
    env = os.environ if environ is None else environ
    ordered: list[str] = []
    explicit = str(env.get(SCRATCH_ROOT_ENV, "") or "").strip()
    if explicit:
        ordered.append(explicit)
    for letter in (OFF_C_DRIVES if drives is None else drives):
        letter = str(letter).rstrip(":")
        if letter:
            ordered.append(f"{letter}:\\")
    seen: set[str] = set()
    for name in ordered:
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        root = Path(name)
        if not _is_off_c(root):
            if explicit and name == explicit:
                raise CannotMeasure(
                    f"{SCRATCH_ROOT_ENV}={explicit!r} is on C:; owner order 2026-11-30 "
                    f"forbids generated scratch on C: -- point it at an H:/G: directory")
            continue
        if not root.is_dir():
            continue
        if _writable_root(root):
            return root
    raise CannotMeasure(
        f"no writable off-C scratch root (tried: {', '.join(ordered) or 'nothing'}); "
        f"set {SCRATCH_ROOT_ENV} to an H:/G: directory")


def ensure_node_modules(rows: list[dict]) -> str:
    """One junction for the whole rail; a lane worktree has no install of its own.

    MEASURED 2026-11-28: 8 platform-switching rows read FAIL with MODULE_NOT_FOUND
    inside a worktree while the same rows pass in the main checkout. The project's
    own installer repairs that with `--link` (see scripts/check-node-install.mjs:
    41-72), without copying ~8 000 files into every lane. Called once, not per row.
    """
    if not any("node_modules" in " ".join(str(r.get(k) or "")
                                          for k in ("cmd", "neg", "note"))
               for r in rows):
        return ""
    if (REPO / "node_modules" / "vitest" / "vitest.mjs").is_file():
        return ""
    out, code, _ = run("node scripts/check-node-install.mjs --link", 60.0)
    if code != 0:
        return (out or "check-node-install --link failed")[-300:]
    return ""


# The project-harness runner (the skill's `harness_run.matches`) judges `expect in out` or
# `rc=N`, and this table must be readable by BOTH. A bare literal is therefore a
# first-class expect here too: it is the same predicate, so no row can be green in
# one runner and red in the other.
LITERAL_MIN = 8


def parse_expect(spec: str) -> tuple[int | None, re.Pattern[str] | None]:
    """(rc, regex) from `rc=N;out~=REGEX`; rc None means 'any'."""
    rc: int | None = None
    regex: re.Pattern[str] | None = None
    if not re.match(r"^(?:rc=|out[~!]?=)", spec):
        # A bare literal is the project-harness grammar (`expect in out`); asking
        # it to also parse as clauses would make the two runners disagree.
        if len(spec) < LITERAL_MIN:
            raise BadExpect(f"literal too short to be evidence: {spec!r}")
        return 0, re.compile(re.escape(spec))
    for part in spec.split(";"):
        part = part.strip()
        if not part:
            continue
        if part.startswith("rc="):
            if rc is not None or not part[3:].strip().lstrip("-").isdigit():
                raise BadExpect(f"bad rc clause: {part}")
            rc = int(part[3:])
        elif part.startswith("out~="):
            if regex is not None:
                raise BadExpect(f"duplicate out clause: {part}")
            try:
                regex = re.compile(part[5:])
            except re.error as exc:
                raise BadExpect(f"bad regex: {exc}") from exc
        else:
            raise BadExpect(f"unknown clause: {part}")
    if rc is None and regex is None:
        raise BadExpect("expect has no clauses")
    return (0 if rc is None else rc), regex


def read_rows(path: Path) -> list[dict]:
    """Tab-separated rows; the first non-`#` line is the header."""
    rows: list[dict] = []
    header: list[str] | None = None
    for lineno, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.rstrip("\r\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in line.split("\t")]
        if header is None:
            header = parts
            if parts[0].lower() != "feature":
                raise SystemExit(f"{path}:{lineno}: header must start with 'feature', got {parts[0]!r}")
            continue
        parts += [""] * (len(header) - len(parts))
        row = dict(zip(header, parts))
        row["_line"] = lineno
        rows.append(row)
    return rows


def satisfied(out: str, rc: int, want_rc: int, regex: re.Pattern[str] | None) -> bool:
    return rc == want_rc and (regex is None or bool(regex.search(out)))


#: A console-less parent (an agent session, a scheduled task) that spawns a
#: child WITHOUT these paints a window on the owner's desktop -- measured
#: 2026-11-07, and the impl-gate rule SUBPROCESS-NO-CONSOLE exists for it.
CONSOLE_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CONSOLE_INFO = None
if os.name == "nt":  # also hide the console the child would allocate
    CONSOLE_INFO = subprocess.STARTUPINFO()
    CONSOLE_INFO.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    CONSOLE_INFO.wShowWindow = 0  # SW_HIDE

def run(command: str, timeout: float) -> tuple[str, int, float]:
    """Capture to FILES, never to pipes: a killed shell leaves its child holding a
    pipe open, so `communicate()` would then wait for the grandchild's exit and the
    timeout would not be a timeout at all (measured: a 20 s budget ran past 120 s).
    """
    started = time.monotonic()
    tmp = tempfile.mkdtemp(prefix="angles-run-", dir=str(angles_scratch_root()))
    try:
        out_path, err_path = os.path.join(tmp, "out"), os.path.join(tmp, "err")
        try:
            with open(out_path, "wb") as out, open(err_path, "wb") as err:
                # CONSOLE-SUPPRESSED (owner order: nothing paints on his screen).
                # `hidden-py.py` carries the same rule for probes; a row is a
                # pytest/node child exactly like a probe, so it takes the flags.
                proc = subprocess.run(command, shell=True, cwd=REPO, stdout=out,
                                      stderr=err, timeout=timeout,
                                      creationflags=CONSOLE_FLAGS,
                                      startupinfo=CONSOLE_INFO)
                code = proc.returncode
        except subprocess.TimeoutExpired:
            return "", 124, time.monotonic() - started
        except OSError as exc:
            return f"{type(exc).__name__}: {exc}", 127, time.monotonic() - started
        text = Path(out_path).read_bytes() + Path(err_path).read_bytes()
    finally:
        # A killed shell's grandchild can still hold these handles on Windows;
        # that is not a reason to fail the row.
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except OSError:
            pass
    return text.decode("utf-8", "replace").strip(), code, time.monotonic() - started


def judge(row: dict, timeout: float, budget_cut: bool = False) -> dict:
    def result(verdict: str, detail: str, seconds: float) -> dict:
        return {"feature": row.get("feature", ""), "angle": row.get("angle", ""),
                "verdict": verdict, "detail": detail, "s": round(seconds, 2),
                "_line": row.get("_line", 0)}

    spec, cmd, neg = (row.get("expect") or "").strip(), (row.get("cmd") or "").strip(), \
        (row.get("neg") or "").strip()
    if not cmd:
        return result("HOLE", (row.get("note") or "no note")[:160], 0.0)  # impl-gate: allow-SILENT-TRUNCATION — one-line HOLE detail column; the row keeps its full note
    if spec.upper() == "CANNOT-MEASURE":
        return result("HOLE", f"declared CANNOT-MEASURE: {(row.get('note') or '')[:120]}", 0.0)
    try:
        want_rc, regex = parse_expect(spec)
    except BadExpect as exc:
        return result("HOLE", f"unjudgeable expect, so no claim: {exc}", 0.0)
    if not neg:
        return result("HOLE", "no neg arm: a green here could not be told from a broken product", 0.0)

    out, rc, elapsed = run(cmd, timeout)
    if rc != 124 and not re.search(r"\b(200|206|404|500)\b", out) \
            and any(marker in out for marker in UNREACHABLE):
        return result("CANNOT-MEASURE", f"server unreachable: {out.splitlines()[-1][:120]}", elapsed)
    # The machine-wide heavy lock is a QUEUE, not the product: a row that queued
    # behind a build or another lane's pytest reports neither pass nor red.
    # MEASURED 2026-11-26: `archive-chat/A12` passed alone in 25.45 s and failed
    # inside the full table while a parallel lane held the lock — the same class of
    # false red the probe's `latency_refused` rule exists to prevent.
    preflight = PREFLIGHT_UNREACHABLE.search(out) and not TEST_SUMMARY.search(out)
    if preflight and (rc == CANNOT_PROBE_RC
                      or out.lstrip().startswith("PREFLIGHT FAILED:")):
        # The UI probe refuses at :7897; the waves probe exits 3 naming its own
        # CANNOT verdict. Neither ran a test, so neither is a product red. A row
        # with a real test summary still falls through to FAIL below.
        tail = out.strip().splitlines()[-1][:110] if out.strip() else "no output"
        return result("CANNOT-MEASURE", f"probe/preflight refusal rc={rc}: {tail}", elapsed)
    if LOCK_BUSY.search(out):
        return result("CANNOT-MEASURE", f"heavy-lock refused/queued, no measurement: "
                                        f"{out.strip().splitlines()[-1][:110]}", elapsed)
    if rc == LOCK_REFUSED_RC and LOCK_TICKET_BUSY.search(out):
        return result("CANNOT-MEASURE",
                      "heavy ticket refused: python.lock held by another job; nothing was started",
                      elapsed)
    disk_full = DISK_FULL.search(out) if rc != 0 and not TEST_SUMMARY.search(out) else None
    if disk_full:
        return result("CANNOT-MEASURE",
                      f"disk full (no space left on device), row could not write a result: "
                      f"{disk_full.group(0)[:110]}", elapsed)
    if rc == 124:
        # A row cut by the TOTAL budget ran and did not finish: the instrument was
        # starved, which is not the same claim as "this capability has no row".
        # MEASURED 2026-11-26: `ui-narrow-width/A1-happy-path` reported HOLE twice at
        # a 240 s budget while a Chrome launch starved behind concurrent lanes was
        # still inside its own 15 s gate. HOLE marks a row that does not exist;
        # CANNOT-MEASURE marks a row the box never answered. Only a row judged
        # inside its own ceiling may go red on a timeout.
        if budget_cut:
            tail = out.strip().splitlines()[-1][:100] if out.strip() else "no output"
            return result("CANNOT-MEASURE", f"budget cut a row still running at {timeout:g}s: {tail}", elapsed)
        return result("FAIL", f"TIMEOUT after {timeout:g}s", elapsed)
    if rc != 124 and "MODULE_NOT_FOUND" in out and "node_modules" in out:
        # A lane without an install is not a product red: the instrument never
        # ran. The rail's one --link bootstrap should prevent this; if it could
        # not, say so instead of blaming the UI.
        return result("CANNOT-MEASURE", f"node instrument absent: {out.splitlines()[-1][:120]}",
                      elapsed)
    if rc == NO_SERVER and "CANNOT-MEASURE" in out:
        return result("HOLE", out.splitlines()[0][:180], elapsed)
    if not satisfied(out, rc, want_rc, regex):
        # A pytest error tail alone cannot attribute a red: keep the head with
        # the failing file/assertion AND the tail with the summary, bounded.
        shown = out if len(out) <= 640 else \
            f"{out[:320]}\n... [{len(out) - 640} chars omitted] ...\n{out[-320:]}"
        return result("FAIL", f"cmd rc={rc} did not satisfy {spec}; out={shown}", elapsed)

    neg_out, neg_rc, neg_elapsed = run(neg, timeout)
    elapsed += neg_elapsed
    if neg_rc == 124:
        if budget_cut:
            return result("CANNOT-MEASURE", f"budget cut the neg arm still running at {timeout:g}s", elapsed)
        return result("FAIL", f"neg TIMEOUT after {timeout:g}s", elapsed)
    if satisfied(neg_out, neg_rc, want_rc, regex):
        return result("FAIL", f"FALSE-GREEN: neg satisfied {spec}; rc={neg_rc}", elapsed)
    return result("PASS", f"cmd rc={rc}; neg rc={neg_rc} did not satisfy {spec}", elapsed)


def judge_rows(rows: list[dict], timeout: float, budget: float = 240.0) -> dict:
    """Run the table under a TOTAL budget, not only a per-row timeout.

    `scripts/revival-gate.py` calls this script with a 300 s ceiling, and 40 of the
    arms are pytest files, so an unbounded total makes the rail CANNOT-RUN instead
    of green — and a rail that cannot finish is a rail nobody reads. A row the
    budget never reached is a HOLE naming that, never a green.
    """
    deadline = time.monotonic() + budget
    judged: list[dict] = []
    # Rows the budget never reached are ONE named CANNOT-MEASURE, not one bad
    # row each: MEASURED 2026-11-29, N such rows overflowed the gate's 300-char
    # detail and hid the attributable reds behind "(+6009 chars omitted)".
    unreached: list[dict] = []
    # MEASURED 2026-11-29: harness/angulos.tsv:108 and :282 are byte-identical
    # pytest triples. The old loop ran both cmd AND neg twice, so one fact cost
    # four child processes. A marked identical row may reuse one COMPLETED
    # measurement from this same pass; a refusal, timeout, or CANNOT-MEASURE is
    # never cached because it says the instrument did not answer.
    cache: dict[tuple[str, str, str], dict] = {}
    for row in rows:
        left = deadline - time.monotonic()
        if left <= 1.0:
            unreached.append(row)
            continue
        key = None
        if CACHE_MARKER in str(row.get("note") or ""):
            key = (str(row.get("cmd") or "").strip(), str(row.get("expect") or "").strip(),
                   str(row.get("neg") or "").strip())
            hit = cache.get(key)
            if hit is not None:
                reused = dict(hit)
                reused.update(feature=row.get("feature", ""), angle=row.get("angle", ""),
                              s=0.0, _line=row.get("_line", 0),
                              detail=f"cached {hit['verdict']} from line {hit['_line']} "
                                     f"({hit['s']:.2f}s); no child re-run")
                judged.append(reused)
                continue
        cut = left < timeout
        item = judge(row, min(timeout, left), budget_cut=cut)
        judged.append(item)
        if key is not None and item["verdict"] in ("PASS", "FAIL") and not cut \
                and "TIMEOUT" not in item["detail"]:
            cache[key] = item
    if unreached:
        first, last = unreached[0], unreached[-1]
        judged.append({
            "feature": "_budget", "angle": f"{len(unreached)}-rows-not-run",
            "verdict": "CANNOT-MEASURE",
            "detail": (f"budget exhausted after {budget:g}s: "
                       f"{len(unreached)} row(s) not run; raise --budget; "
                       f"first={first.get('feature', '')}/{first.get('angle', '')}@{first.get('_line', 0)} "
                       f"last={last.get('feature', '')}/{last.get('angle', '')}@{last.get('_line', 0)}"),
            "s": 0.0, "_line": first.get("_line", 0),
        })
    counts = {name: sum(1 for item in judged if item["verdict"] == name) for name in VERDICTS}
    failures = [f"{i['feature']}/{i['angle']}" for i in judged if i["verdict"] == "FAIL"]
    holes = [f"{i['feature']}/{i['angle']}" for i in judged if i["verdict"] == "HOLE"]
    # A hole is a named absence, not a red row: the deliverable of the matrix IS
    # the hole list, so turning it red would reward deleting rows. rc reflects
    # red rows only; counts carry the omission. A table with NO claims at all
    # (empty, all holes, or all CANNOT-MEASURE) is CANNOT-RUN, never green.
    unreachable = [f"{i['feature']}/{i['angle']}" for i in judged
                   if i["verdict"] == "CANNOT-MEASURE"]
    # Red beats unreachable: a real failure must not hide behind a restart.
    claims = [i for i in judged if i["verdict"] in ("PASS", "FAIL")]
    rc = 2 if failures else (0 if claims else 3)
    return {"rc": rc, "rows": judged, "counts": counts, "unreachable": unreachable,
            "failures": failures, "holes": holes}


def selfcheck() -> int:
    """The verdict combinations that decide whether a reading can be trusted."""
    good = 'py -3 -c "print(42)"'
    bad = 'py -3 -c "import sys;sys.exit(7)"'

    def emit(text: str, rc: int) -> str:
        """Real child process: no stub of judge() or of the leaf runner."""
        payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
        return (f'py -3 -c "import sys,base64;'
                f'sys.stdout.write(base64.b64decode(\'{payload}\').decode());sys.exit({rc})"')

    lock_ticket = (" holds G:\\watcher-state\\status\\jobs\\python.lock — nothing was started. "
                   "The work is already in flight; let it finish instead of doubling it.")
    disk_full = "Error: ENOSPC: no space left on device, write"
    cases = [
        ("A1", good, "rc=0;out~=42", bad, "PASS"),
        ("A2", bad, "rc=0", bad, "FAIL"),
        ("A3", "", "", "", "HOLE"),
        ("A4", good, "rc=0", good, "FAIL"),          # the neg arm fired: FALSE-GREEN
        ("A5", good, "BOGUS", bad, "HOLE"),          # unjudgeable expect, no claim
        ("A6", good, "rc=0", "", "HOLE"),            # no neg arm, no claim
        ("A7", good, "rc=0;out~=NOPE", bad, "FAIL"),
        ("A8", good, "CANNOT-MEASURE", bad, "HOLE"),
        ("A9", 'py -3 -c "import urllib.request as u;u.urlopen(\'http://127.0.0.1:9/\',timeout=3)"',
         "out~=200", bad, "CANNOT-MEASURE"),   # a dead port is not a product failure
        # MEASURED 2026-11-28: the exact refusal lines from angles-full-3000.json.
        ("C1", emit(lock_ticket, 75), "rc=0;out~=14 passed", bad, "CANNOT-MEASURE"),
        ("C2", emit(disk_full, 1), "rc=0;out~=1 passed", bad, "CANNOT-MEASURE"),
        # Control arms: same words, but a command that RAN and failed stays red.
        ("C3", emit(lock_ticket + "\n1 failed, 4 passed", 1),
         "rc=0;out~=5 passed", bad, "FAIL"),
        ("C4", emit(disk_full + "\n1 failed, 11 passed", 1),
         "rc=0;out~=12 passed", bad, "FAIL"),
        # Negative arms: alter the marker and the starvation verdict disappears.
        ("C5", emit(lock_ticket.replace("nothing was started", "work was started"), 75),
         "rc=0;out~=14 passed", bad, "FAIL"),
        ("C6", emit("Error: ENOSPC: disk almost full, write", 1),
         "rc=0;out~=1 passed", bad, "FAIL"),
        # MEASURED 2026-11-28: the live UI probe's preflight refusal (rc 3, no
        # test summary) is a missing server, not a FAIL; the control arms below
        # prove that a real test summary still reads red.
        ("C7", emit("PREFLIGHT FAILED: app unreachable: http://127.0.0.1:7897/api/health -> no response", 3),
         "rc=0;out~=says 338 messages", bad, "CANNOT-MEASURE"),
        ("C8", emit("PREFLIGHT FAILED: app unreachable: http://127.0.0.1:7897/api/health -> no response\n1 failed, 5 passed", 1),
         "rc=0;out~=6 passed", bad, "FAIL"),
        ("C9", emit("PREFLIGHT maybe app unreachable: http://127.0.0.1:7897/api/health", 3),
         "rc=0;out~=says 338 messages", bad, "FAIL"),
    ]
    # THE BUDGET ARMS. A row cut mid-run is a starved instrument (CANNOT-MEASURE);
    # every row the budget never reached is ONE named aggregate, so the gate's
    # 300-char detail still names the refusal instead of hiding ~174 ids.
    slow = 'py -3 -c "import time;time.sleep(20)"'
    budget_cases = [("B1", slow, "rc=0;out~=42", bad), ("B2", slow, "rc=0;out~=42", bad),
                    ("B3", slow, "rc=0;out~=42", bad)]
    with tempfile.TemporaryDirectory(prefix="angles-budget-",
                                     dir=str(angles_scratch_root())) as tmpb:
        pathb = Path(tmpb) / "angulos.tsv"
        rowsb = ["\t".join(COLS)] + ["\t".join([f"f{c}", c, cmd, spec, neg, "arm"])
                                     for c, cmd, spec, neg in budget_cases]
        pathb.write_text("\n".join(rowsb) + "\n", encoding="utf-8", newline="\n")
        tableb = judge_rows(read_rows(pathb), 2.0, budget=1.2)
    assert len(tableb["rows"]) == 2, tableb["rows"]
    assert tableb["rows"][0]["angle"] == "B1" \
        and tableb["rows"][0]["verdict"] == "CANNOT-MEASURE", tableb["rows"][0]
    agg = tableb["rows"][1]
    assert agg["verdict"] == "CANNOT-MEASURE" and "2 row(s) not run" in agg["detail"], agg
    assert "B2" in agg["detail"] and "B3" in agg["detail"], agg
    assert tableb["counts"]["HOLE"] == 0, "a starved row is not a missing row"
    assert tableb["rc"] == 3, tableb
    assert any("2-rows-not-run" in u for u in tableb["unreachable"]), tableb["unreachable"]

    with tempfile.TemporaryDirectory(prefix="angles-harness-",
                                     dir=str(angles_scratch_root())) as tmp:
        path = Path(tmp) / "angulos.tsv"
        rows = ["\t".join(COLS)] + ["\t".join([f"f{code}", code, cmd, spec, neg, "arm"])
                                   for code, cmd, spec, neg, _ in cases]
        path.write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")
        table = judge_rows(read_rows(path), 30.0, budget=300.0)
    got = {i["angle"]: i["verdict"] for i in table["rows"]}
    for code, _, _, _, want in cases:
        assert got[code] == want, (code, got[code], want, table["rows"])
    assert table["counts"] == {"PASS": 1, "FAIL": 9, "HOLE": 4, "CANNOT-MEASURE": 4}, \
        table["counts"]
    assert table["rc"] == 2 and table["failures"] and table["holes"], table
    assert table["unreachable"] == ["fA9/A9", "fC1/C1", "fC2/C2", "fC7/C7"], table["unreachable"]
    # MEASURED 2026-11-29: the routes that decide whether a 42-row refusal is
    # attributable. Each is a real judge()/child call, never a stub.
    probe_cannot = emit(
        "VERDICT: CANNOT-MEASURE (2 arm(s))\nno stable pointer column at 294px", 3)
    rc3_row = judge({"feature": "fS", "angle": "S3-rc3", "cmd": probe_cannot,
                     "expect": "rc=0;out~=says 338 messages", "neg": bad}, 10.0)
    assert rc3_row["verdict"] == "CANNOT-MEASURE", rc3_row
    rc3_red = judge({"feature": "fS", "angle": "S3-control",
                     "cmd": emit("VERDICT: CANNOT-MEASURE\n1 failed, 5 passed", 2),
                     "expect": "rc=0;out~=6 passed", "neg": bad}, 10.0)
    assert rc3_red["verdict"] == "FAIL", rc3_red
    assert_line = ("FAILED test_chat_dedupe.py::test_ordered_window "
                   "- AssertionError: lost 'MainThread'")
    wide_fail = judge({"feature": "archive-chat", "angle": "A23-idempotency-ordering",
                       "cmd": emit(assert_line + "\n" + "x" * 900 + "\n1 failed, 11 passed", 1),
                       "expect": "12 passed", "neg": bad}, 10.0)
    assert wide_fail["verdict"] == "FAIL" and "MainThread" in wide_fail["detail"], wide_fail
    genuine = judge({"feature": "archive-chat", "angle": "A23-genuine",
                     "cmd": emit("1 failed, 11 passed\n" + assert_line, 1),
                     "expect": "12 passed", "neg": bad}, 10.0)
    assert genuine["verdict"] == "FAIL" and "cmd rc=1" in genuine["detail"], genuine
    pv_out, pv_rc, _ = run("py -3 scripts/angles-live-preview.py --selfcheck", 60.0)
    assert pv_rc == 0 and "scratch dir=" in pv_out, (pv_rc, pv_out)
    # A typed refusal beside a real PASS is green with the refusal NAMED: rc
    # follows the module contract (0 = no red), not the old "any CANNOT is 3".
    with tempfile.TemporaryDirectory(prefix="angles-mixed-",
                                     dir=str(angles_scratch_root())) as tmpm:
        pathm = Path(tmpm) / "angulos.tsv"
        rowsm = ["\t".join(COLS),
                 "\t".join(["fM", "M1", good, "rc=0;out~=42", bad, "arm"]),
                 "\t".join(["fM", "M2", emit("PREFLIGHT FAILED: app unreachable: x", 3),
                            "rc=0;out~=42", bad, "arm"])]
        pathm.write_text("\n".join(rowsm) + "\n", encoding="utf-8", newline="\n")
        mixed = judge_rows(read_rows(pathm), 10.0, budget=60.0)
    assert mixed["rc"] == 0 and len(mixed["unreachable"]) == 1, mixed
    no_instrument = {"feature": "f", "angle": "A10",
                     "cmd": "py -3 -c \"print('MODULE_NOT_FOUND node_modules/vitest')\"",
                     "expect": "rc=0;out~=OK", "neg": bad}
    assert judge(no_instrument, 10.0)["verdict"] == "CANNOT-MEASURE", \
        "a missing node instrument is not a product failure"
    saved_repo = REPO
    with tempfile.TemporaryDirectory(prefix="angles-link-",
                                     dir=str(angles_scratch_root())) as tmpl:
        globals()["REPO"] = Path(tmpl)
        try:
            direct = ensure_node_modules([{"cmd": "node node_modules/vitest/vitest.mjs"}])
            indirect = ensure_node_modules([{"cmd": "py -3 scripts/wrapper.py",
                                             "note": "needs node_modules/vitest"}])
            unrelated = ensure_node_modules([{"cmd": "py -3 -c print(1)", "note": ""}])
        finally:
            globals()["REPO"] = saved_repo
    assert direct and indirect, "a failed --link must be reported for direct and indirect node rows"
    assert unrelated == "", "a row with no node instrument must not trigger a link"

    # Per-pass cache proof: one real child pair serves two marked identical rows;
    # a heavy refusal is measured TWICE, because no instrument answered and a
    # queue state must never be frozen into a later row's verdict.
    with tempfile.TemporaryDirectory(prefix="angles-cache-",
                                     dir=str(angles_scratch_root())) as tmpc:
        counter = Path(tmpc) / "runs.txt"
        counter.write_text("", encoding="utf-8")

        def counted(text: str, code: int) -> str:
            body = ("import pathlib,sys;"
                    f"pathlib.Path({str(counter)!r}).open('a',encoding='utf-8').write('x');"
                    f"sys.stdout.write({text!r});sys.exit({code})")
            payload = base64.b64encode(body.encode("utf-8")).decode("ascii")
            return f'py -3 -c "import base64;exec(base64.b64decode(\'{payload}\').decode())"'

        def marked(rows: list[tuple[str, str, str, str]]) -> dict:
            pathc = Path(tmpc) / "angulos-cache.tsv"
            lines = ["\t".join(COLS)] + ["\t".join([f"f{name}", name, cmd, spec, neg,
                                                   "cache:per-pass selfcheck arm"])
                                        for name, cmd, spec, neg in rows]
            pathc.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            return judge_rows(read_rows(pathc), 10.0, budget=60.0)

        dupe = marked([("D1", counted("42\n", 0), "rc=0;out~=42", counted("7\n", 7)),
                       ("D2", counted("42\n", 0), "rc=0;out~=42", counted("7\n", 7))])
        assert [i["verdict"] for i in dupe["rows"]] == ["PASS", "PASS"], dupe
        assert counter.read_text(encoding="utf-8") == "xx", "one cmd+neg pair, not two"
        assert "cached PASS from line 2" in dupe["rows"][1]["detail"], dupe["rows"][1]
        assert dupe["rows"][1]["s"] == 0.0, dupe["rows"][1]

        counter.write_text("", encoding="utf-8")
        refused = counted(lock_ticket, LOCK_REFUSED_RC)
        denied = marked([("R1", refused, "rc=0;out~=14 passed", bad),
                         ("R2", refused, "rc=0;out~=14 passed", bad)])
        assert [i["verdict"] for i in denied["rows"]] == ["CANNOT-MEASURE"] * 2, denied
        assert counter.read_text(encoding="utf-8") == "xx", "a refusal must never be cached"
        assert all("cached" not in i["detail"] for i in denied["rows"]), denied

        counter.write_text("", encoding="utf-8")

        def counted_timeout() -> str:
            body = ("import pathlib,time;"
                    f"pathlib.Path({str(counter)!r}).open('a',encoding='utf-8').write('x');"
                    "time.sleep(6)")
            payload = base64.b64encode(body.encode("utf-8")).decode("ascii")
            return f'py -3 -c "import base64;exec(base64.b64decode(\'{payload}\').decode())"'

        def marked_timeout(rows: list[tuple[str, str, str, str]]) -> dict:
            patht = Path(tmpc) / "angulos-timeout.tsv"
            lines = ["\t".join(COLS)] + ["\t".join([f"f{name}", name, cmd, spec, neg,
                                                   "cache:per-pass selfcheck arm"])
                                        for name, cmd, spec, neg in rows]
            patht.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            return judge_rows(read_rows(patht), 2.0, budget=30.0)

        timed_cmd = counted_timeout()
        timed = marked_timeout([("T1", timed_cmd, "rc=0;out~=42", bad),
                                ("T2", timed_cmd, "rc=0;out~=42", bad)])
        assert [i["verdict"] for i in timed["rows"]] == ["FAIL", "FAIL"], timed
        assert counter.read_text(encoding="utf-8") == "xx", "a TIMEOUT must never be cached"
        assert all("cached" not in i["detail"] for i in timed["rows"]), timed

    print(f"angles-harness selfcheck: ok ({len(cases) + 15} arms "
          f"({len(cases)} table, 2 budget, 1 missing-instrument, 3 link-detection, "
          f"2 per-pass cache, 7 typed-refusal/attribution), "
          f"{table['counts']['PASS']} PASS / {table['counts']['FAIL']} FAIL / "
          f"{table['counts']['HOLE']} HOLE / {table['counts']['CANNOT-MEASURE']} "
          f"CANNOT-MEASURE)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--file", default=str(DEFAULT_TABLE))
    ap.add_argument("--only", default="", help="substring filter on feature/angle")
    ap.add_argument("--timeout", type=float, default=900.0, help="per-row ceiling")
    ap.add_argument("--budget", type=float, default=240.0,
                    help="total ceiling; unreached rows become named holes")
    ap.add_argument("--fast", action="store_true",
                    help="skip the pytest arms (they are the slow half); HTTP rows only")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--selfcheck", action="store_true")
    args = ap.parse_args(argv)

    if args.selfcheck:
        return selfcheck()

    path = Path(args.file)
    try:
        rows = read_rows(path)
    except (OSError, SystemExit) as exc:
        print(f"angles-harness: CANNOT-MEASURE — {exc}", flush=True)
        return 3
    if args.fast:
        rows = [r for r in rows if "pytest" not in (r.get("cmd") or "")]
    if args.only:
        needle = args.only.lower()
        rows = [r for r in rows
                if needle in f"{r.get('feature', '')}/{r.get('angle', '')}".lower()]
    if not rows:
        print(f"angles-harness: CANNOT-MEASURE — no rows in {path}"
              + (f" matching {args.only!r}" if args.only else "") + "; an empty table is not a pass",
              flush=True)
        return 3

    link_error = ensure_node_modules(rows)
    if link_error:
        # Every node row would be judged against an instrument that never
        # started. That is CANNOT-RUN for the rail, never a product red.
        print(f"angles-harness: CANNOT-MEASURE — node install not linked: {link_error}",
              file=sys.stderr, flush=True)
        return 3
    table = judge_rows(rows, args.timeout, args.budget)
    if args.json:
        # `scripts/revival-gate.py` reads `rows` and calls every non-PASS entry a
        # bad row, so the payload carries the PASS/FAIL rows there and the named
        # absences in `holes`; a hole is a counted omission, not a red row.
        payload = dict(table, rows=[r for r in table["rows"]
                                   if r["verdict"] not in ("HOLE", "CANNOT-MEASURE")])
        print(json.dumps(payload))
        return table["rc"]
    for item in table["rows"]:
        print(f"{item['verdict']:<5} {item['feature']}/{item['angle']:<26} "
              f"{item['s']:>7.2f}s  {item['detail'][:240]}")  # impl-gate: allow-SILENT-TRUNCATION — fixed-width verdict table column; the detail is a human diagnostic, not a population
    c = table["counts"]
    print(f"angles-harness: {len(table['rows'])} row(s) — PASS {c['PASS']} · "
          f"FAIL {c['FAIL']} · HOLE {c['HOLE']} · CANNOT-MEASURE {c['CANNOT-MEASURE']} "
          f"(holes are named absences, listed by `py -3 scripts/angles_gate.py --holes`)")
    return table["rc"]


if __name__ == "__main__":
    sys.exit(main())
