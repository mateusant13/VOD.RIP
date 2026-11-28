#!/usr/bin/env python3
"""TASK RESOLVER GATE - the acceptance-to-gate map and the fleet-gate reading,
checked against the receipt bytes instead of trusted from prose.

WHY THIS EXISTS
---------------
`AGENTS.md` says "Record the gate status and the metrics it printed at that
moment, with the date, in the task receipt - not in this file", and `todo.md`
carries it as an open owner directive. Nothing enforced it: the rule lived in
prose, so a receipt could omit the reading and still be quoted as closure. The
same gap exists for the task-resolver contract itself - a `MECHANICAL`
acceptance row is supposed to name an executable gate and a negative control
that must produce EXPECTED-RED, and no checker read those cells.

So this gate reads the receipt and refuses three things:

  1. a task receipt dated on/after ADOPTION_DATE with no `performance-gate:`
     reading (status + date + at least one `key=value` metric), because a
     receipt without the reading is an opinion with a shelf life;
  2. a `MECHANICAL` acceptance row whose gate names no executable file in this
     repo, or whose control cell does not name EXPECTED-RED - a gate that
     cannot be run is not a gate, and a control that never fails proves
     nothing;
  3. an open row (`UNKNOWN` / `NOT RUN`) counted at closure, and a
     `## SELF-AUDIT` block without the `gate-doubt:` field and its two
     required sub-questions.

SCOPE, NAMED NOT SILENT
-----------------------
The candidate corpus is built from TWO arms, because a path glob alone cannot
see a shape nobody has invented yet. Only receipts touched by the work being
verified are then checked; `--all` checks the whole candidate corpus.

**Path arm** - the documented homes: `state/work/<task>/<lane>/
receipt*.md` (lane dispatch receipts, the subagent-worklist contract) plus
`runs/TC-*.md` and `runs/PM-*.md` (task records / postmortems). A file here is
opened even if it is empty, so a receipt that forgot its markers is still
refused rather than skipped.

**Shape arm** - any markdown file under `state/` or `runs/` that CARRIES a
receipt marker: a `## SELF-AUDIT` heading, a `## Acceptance` heading, or a
`performance-gate:` reading. Measured 2026-10-26: two receipt-shaped files
planted at `state/audit/<probe>/handoff.md` and `state/work/<task>/<lane>/
handoff.md` carried a `## SELF-AUDIT` claim with no reading, and the path-only
corpus neither opened them nor failed them - a silent miss, which reads exactly
like a clean corpus. Shape, not path, is what makes a file a receipt.

Excluded, by name, both arms:
  * `runs/DIAG-*.md` - a measured diagnosis capsule under
    `docs/instrumentation-protocol.md`, not a task receipt; it makes no closure
    claim.
  * `state/**` markdown that carries no marker - `state/audit/QUEUE.md`,
    `state/audit/resolutions/*.md`, `state/friction/FRICTION-LEDGER.md`, and a
    lane's `todo.md` / `todo.r0.md`. A worklist and a resolution note are not
    receipts; they are admitted only if they start making a receipt claim.
  * non-markdown state (`state/audit/queue.json`, `state/elevation/*`) - data,
    not records.

**Change-set scope (default)** - the two arms above define what *can* be a
receipt; the gate checks only receipts touched by the work being verified. The
change set is `git diff --name-only HEAD` + `git ls-files --others
--exclude-standard`, the same convention `scripts/fast-loop.py` uses for "what
I just changed". Every explicit `--receipt PATH` is in scope. Measured
2026-11-28: 83 ignored historical `runs/*.md` records with no fleet-gate
reading reddened every STEP 0 run of `scripts/verify.ps1`, including records no
lane was touching. A gitignored receipt is archive material; name it with
`--receipt` to put it in scope (control S5). An unreadable change set is
CANNOT-MEASURE (rc=3, `code=CHANGE-SET-UNREADABLE`): "I could not see the diff"
never reads green.

The fleet-gate reading is required for every checked receipt dated
ADOPTION_DATE or later. Earlier receipts are reported as `legacy` with their
date and are not failed: the rule was adopted 2026-10-25, and a gate that
retro-fails records it never governed is a gate nobody can turn on.

The `## Acceptance` table and the `## SELF-AUDIT` block are required only for
receipts that declare `## Acceptance` - i.e. receipts that claim the
task-resolver contract. A `runs/` capsule keeps its own template.

CONTRACT (`--help` is the contract)
-----------------------------------
    py -3 scripts/task-resolver-gate.py --repo . [--receipt PATH]... [--allow-open] [--all] [--json]
    py -3 scripts/task-resolver-gate.py --todo PATH --snapshot PATH

Exit codes carry the verdict, never a cause:
    0  PASS       every checked receipt satisfied every required predicate;
                an empty change set checks nothing and says so
    1  RED        a verdict about the records; the printed line names `code=`
    2  NO-VERDICT an input could not be read, or `--all` found no receipts
    3  USAGE / CANNOT-MEASURE  bad arguments, or the change set could not be
                read; the printed line names `code=`

`code=` values: NO-RECEIPTS, CHANGE-SET-UNREADABLE, NO-RECEIPTS-IN-SCOPE,
UNREADABLE, GATE-READING-MISSING,
GATE-READING-NO-METRICS, GATE-READING-NO-DATE, NO-ACCEPTANCE-TABLE,
ROW-SHAPE, CLASS-INVALID, VERDICT-INVALID, GATE-NOT-EXECUTABLE,
CONTROL-MISSING, FALSIFIER-MISSING, ROW-OPEN, SELF-AUDIT-MISSING,
GATE-DOUBT-MISSING, GATE-DOUBT-SHALLOW, TODO-SNAPSHOT-MISMATCH,
TODO-SNAPSHOT-UNREADABLE.

Read-only: it opens receipts, resolves paths, and asks git what changed. It
runs none of the gates it finds.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ADOPTION_DATE = "2026-10-25"

MECHANICAL = "MECHANICAL"
JUDGMENT = "JUDGMENT"
CLASSES = (MECHANICAL, JUDGMENT)

VERDICTS = (
    "PASS",
    "EXPECTED-RED",
    "FAIL",
    "NO-VERDICT",
    "UNKNOWN",
    "NOT RUN",
    "NOT APPLICABLE",
)
OPEN_VERDICTS = ("UNKNOWN", "NOT RUN")

# Files a gate cell may name. The first token that matches one of these
# suffixes is resolved against the repo; it must exist.
GATE_SUFFIXES = (".py", ".ps1", ".mjs", ".js", ".sh", ".cmd", ".exe", ".ts")

# `gate-doubt:` anywhere on the line, or `**gate-doubt**` with the closing `**`
# immediately after the word. Mirrors the manager linter's two accepted
# spellings so a receipt cannot pass one house checker and fail the other.
GATE_DOUBT_RE = re.compile(r"gate-doubt:|(?<!\*)\*\*gate-doubt\*\*")
GATE_READING_RE = re.compile(r"performance-gate:\s*(GREEN|AMBER|RED)\b")

# The shape arm's marker. A file that carries one of these is making a receipt
# claim, whatever it is called and wherever it sits; the path arm alone missed
# exactly that (measured 2026-10-26, see the module docstring).
RECEIPT_MARKER_RE = re.compile(
    r"^##\s+(?:SELF-AUDIT|Acceptance)\s*$|performance-gate:\s*(?:GREEN|AMBER|RED)\b",
    re.M,
)
MARKER_ROOTS = ("state", "runs")
# Named, not silent: a diagnosis capsule makes no closure claim.
MARKER_EXCLUDED_PREFIXES = ("DIAG-",)
DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
FILENAME_DATE_RE = re.compile(r"(?:TC|PM|DIAG)-(\d{4})(\d{2})(\d{2})")
METRIC_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*\s*=\s*-?\d")


def force_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT - a capture stream without reconfigure must not change the verdict
            pass


class Finding:
    """One refusal, or one non-failing note."""

    __slots__ = ("path", "code", "detail", "fatal")

    def __init__(self, path: Path, code: str, detail: str, fatal: bool = True):
        self.path = path
        self.code = code
        self.detail = detail
        self.fatal = fatal

    def line(self) -> str:
        kind = "RED" if self.fatal else "note"
        return "  %-4s %-26s %s  %s" % (kind, self.code, self.path.name, self.detail)


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _git_kwargs() -> dict:
    # ponytail: one Windows flag; upgrade path = scripts/lib/hidden_exec.py's
    # no_window_kwargs if this file stops being copied wholesale into fixtures.
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}


def _changed_paths(repo: Path) -> tuple[set[str], str | None]:
    """The files this work touched: tracked diff against HEAD + new untracked files.

    Ignored files are deliberately excluded: the archive's historical receipts
    are gitignored (`runs/*.md`), so they are not part of a change set and must
    not block a run that never touched them. A failed query returns no verdict,
    never an empty (green) change set.
    """
    out: set[str] = set()
    try:
        # core.quotePath=false: a C-quoted `TC-...-\303\255cone.md` from git
        # never matches the on-disk path, so a changed receipt escapes the gate.
        for args in (["-c", "core.quotePath=false", "diff", "--name-only", "HEAD"],
                     ["-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard"]):
            proc = subprocess.run(  # impl-gate: allow-SUBPROCESS-NO-CONSOLE - **_git_kwargs() carries CREATE_NO_WINDOW
                ["git", "-C", str(repo), *args], capture_output=True,
                text=True, timeout=20, **_git_kwargs())
            if proc.returncode != 0:
                return set(), "git %s rc=%d: %s" % (" ".join(args), proc.returncode,
                                                    proc.stderr.strip()[:200])
            out |= {line.strip().replace("\\", "/")
                    for line in proc.stdout.splitlines() if line.strip()}
    except (OSError, subprocess.SubprocessError) as exc:  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT - failure is returned as rc=3 CANNOT-MEASURE, never swallowed
        return set(), "git unavailable (%s)" % type(exc).__name__
    return out, None


def _scope_key(path: Path, repo: Path) -> str:
    """Repo-relative, forward-slash path; '' when the path is outside the repo."""
    try:
        return str(path.resolve().relative_to(repo)).replace("\\", "/")
    except ValueError:
        return ""


def _cells(line: str) -> list[str] | None:
    stripped = line.strip()
    if not stripped.startswith("|") or not stripped.endswith("|"):
        return None
    return [c.strip() for c in stripped[1:-1].split("|")]


def _receipt_date(text: str, path: Path) -> str | None:
    """A `date:` field wins; the file name is the fallback."""
    for line in text.splitlines():
        m = re.match(r"^\s*date:\s*(20\d{2}-\d{2}-\d{2})\s*$", line)
        if m:
            return m.group(1)
    m = FILENAME_DATE_RE.search(path.name)
    if m:
        return "%s-%s-%s" % (m.group(1), m.group(2), m.group(3))
    return None


def _gate_paths(cell: str, repo: Path) -> list[Path]:
    """Every path-looking token in the cell that ends in a gate suffix."""
    out: list[Path] = []
    for token in re.split(r"[\s`'\"]+", cell):
        token = token.strip("()[],;")
        if not token or not token.lower().endswith(GATE_SUFFIXES):
            continue
        candidate = Path(token)
        out.append(candidate if candidate.is_absolute() else repo / candidate)
    return out


def check_reading(path: Path, text: str, date: str | None) -> list[Finding]:
    findings: list[Finding] = []
    if date is not None and date < ADOPTION_DATE:
        findings.append(
            Finding(path, "LEGACY-READING", "dated %s, before the %s adoption" % (date, ADOPTION_DATE),
                    fatal=False)
        )
        return findings

    if not GATE_READING_RE.search(text):
        findings.append(
            Finding(path, "GATE-READING-MISSING",
                    "no `performance-gate: GREEN|AMBER|RED` line (required from %s)" % ADOPTION_DATE)
        )
        return findings

    if not DATE_RE.search(text):
        findings.append(Finding(path, "GATE-READING-NO-DATE",
                                "the reading carries no YYYY-MM-DD date"))
    if not METRIC_RE.search(text):
        findings.append(Finding(path, "GATE-READING-NO-METRICS",
                                "the reading carries no key=value metric"))
    return findings


def _acceptance_table(text: str) -> list[list[str]] | None:
    """Rows of the first `## Acceptance` table, header excluded; None if absent."""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^##\s+Acceptance\s*$", line):
            start = i + 1
            break
    if start is None:
        return None

    rows: list[list[str]] = []
    seen_header = False
    for line in lines[start:]:
        if re.match(r"^##\s+\S", line):
            break
        if not line.strip().startswith("|"):
            if rows:
                break
            continue
        cells = _cells(line)
        if cells is None:
            return rows if seen_header else None
        if not seen_header:
            seen_header = True
            continue
        if all(set(c) <= set("-: ") for c in cells if c) or not any(cells):
            continue
        rows.append(cells)
    return rows if seen_header else None


ACCEPT_HEADER = ["id", "class", "claim", "gate", "control", "verdict"]


def check_acceptance(path: Path, text: str, repo: Path, allow_open: bool) -> list[Finding]:
    findings: list[Finding] = []
    rows = _acceptance_table(text)
    if rows is None:
        findings.append(
            Finding(path, "NO-ACCEPTANCE-TABLE",
                    "declares `## Acceptance` but carries no `| %s |` table"
                    % " | ".join(ACCEPT_HEADER))
        )
        return findings
    if not rows:
        findings.append(Finding(path, "NO-ACCEPTANCE-TABLE", "the acceptance table has no rows"))
        return findings

    for row in rows:
        if len(row) != len(ACCEPT_HEADER):
            findings.append(
                Finding(path, "ROW-SHAPE",
                        "row %r has %d cells, expected %d" % (row[0] if row else "?", len(row), len(ACCEPT_HEADER)))
            )
            continue
        rid, klass, _claim, gate, control, verdict = row

        if klass not in CLASSES:
            findings.append(Finding(path, "CLASS-INVALID",
                                    "%s class %r is not one of %s" % (rid, klass, "/".join(CLASSES))))
            continue

        if verdict not in VERDICTS:
            findings.append(Finding(path, "VERDICT-INVALID",
                                    "%s verdict %r is not in the evidence vocabulary" % (rid, verdict)))
        elif verdict in OPEN_VERDICTS and not allow_open:
            findings.append(Finding(path, "ROW-OPEN",
                                    "%s is %s - open work cannot close a task" % (rid, verdict)))

        if klass == MECHANICAL:
            paths = _gate_paths(gate, repo)
            if not paths:
                findings.append(Finding(path, "GATE-NOT-EXECUTABLE",
                                        "%s names no gate file (%s)" % (rid, gate or "empty cell")))
            else:
                missing = [p for p in paths if not p.exists()]
                if missing:
                    findings.append(
                        Finding(path, "GATE-NOT-EXECUTABLE",
                                "%s gate %s does not exist" % (rid, missing[0]))
                    )
            if "EXPECTED-RED" not in control.upper():
                findings.append(
                    Finding(path, "CONTROL-MISSING",
                            "%s control cell names no EXPECTED-RED arm" % rid)
                )
        else:
            if not gate.strip() or gate.strip() in ("-", "none"):
                findings.append(Finding(path, "FALSIFIER-MISSING",
                                        "%s JUDGMENT row names no evidence/falsifier" % rid))

    findings.extend(check_self_audit(path, text))
    return findings


def check_self_audit(path: Path, text: str) -> list[Finding]:
    findings: list[Finding] = []
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^##\s+SELF-AUDIT\s*$", line):
            start = i + 1
            break
    if start is None:
        findings.append(Finding(path, "SELF-AUDIT-MISSING", "no `## SELF-AUDIT` section"))
        return findings

    body = []
    for line in lines[start:]:
        if re.match(r"^##\s+\S", line):
            break
        body.append(line)
    block = "\n".join(body)

    if not GATE_DOUBT_RE.search(block):
        findings.append(
            Finding(path, "GATE-DOUBT-MISSING",
                    "no `gate-doubt:` field (the two accepted spellings are in the skill)")
        )
        return findings
    for required in ("verde-de-verdade:", "falta-no-gate:"):
        if required not in block:
            findings.append(Finding(path, "GATE-DOUBT-SHALLOW",
                                    "gate-doubt lacks `%s`" % required))
    return findings


CACHE_CITE_RE = re.compile(r"\bhash\b[^\n]{0,14}[0-9a-f]{8,}", re.I)
CACHE_CUTOVER = "2026-10-25"
CACHE_KEYS = ("cache", "price", "when-failed", "where-failed", "source")
CACHE_STUB_RE = re.compile(r"^\s*(n/?a|none|unknown|tbd|-|-|\?)\s*$", re.I)


def _section_body(text: str, heading_pattern: str) -> str | None:
    """The body of the first `## <heading>` section, or None when the heading is absent."""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.match(heading_pattern, line, re.I):
            start = i + 1
            break
    if start is None:
        return None
    body: list[str] = []
    for line in lines[start:]:
        if re.match(r"^##\s+\S", line):
            break
        body.append(line)
    return "\n".join(body)


def check_cache_source(path: Path, text: str, date: str | None) -> list[Finding]:
    """A receipt that CITES a cache hash must name where that cache came from.

    Measured 2026-10-25 in vod-rip: this lane's receipt cited a `CACHED GREEN` and a cache hash for
    a whole round while the checker that produced them had been rebuilt underneath it, and the
    payload carried no tool identity at all — so the citation could not be attributed. The
    manager's own rule (`## CACHE/PRICE` with `cache`, `price`, `when-failed`, `where-failed`,
    `source`) is the fix; this arm makes it load-bearing here instead of optional prose.

    Two deliberate narrowings, both learned from the corpus rather than invented:

    * the trigger is a **cache hash citation**, not the words `CACHED GREEN` — three older records
      discuss `CACHED GREEN` as a defect class ("a CACHED GREEN is not evidence") and would be
      reddened for naming the thing they warn about;
    * it is **forward-looking from `CACHE_CUTOVER`**, the same one-marker convention as the
      manager's own rule. A rule born red over the existing corpus is a defect, not a standard.
    """
    findings: list[Finding] = []
    if not CACHE_CITE_RE.search(text):
        return findings
    if date is not None and date < CACHE_CUTOVER:
        findings.append(
            Finding(path, "CACHE-SOURCE-LEGACY",
                    "cites a cache hash but is dated %s, before the %s cutover" % (date, CACHE_CUTOVER),
                    fatal=False)
        )
        return findings
    body = _section_body(text, r"^##\s+CACHE/PRICE\s*$")
    if body is None:
        findings.append(
            Finding(path, "CACHE-SOURCE-MISSING",
                    "cites a cache hash but has no `## CACHE/PRICE` section naming its source")
        )
        return findings
    missing: list[str] = []
    for key in CACHE_KEYS:
        m = re.search(r"^\s*[-*]?\s*%s\s*:\s*(.*)$" % re.escape(key), body, re.M | re.I)
        value = (m.group(1) if m else "").strip()
        if not value or CACHE_STUB_RE.match(value):
            missing.append(key)
    if missing:
        findings.append(
            Finding(path, "CACHE-SOURCE-STUB",
                    "`## CACHE/PRICE` leaves %s without a usable value" % ", ".join(missing))
        )
    return findings


def check_receipt(path: Path, repo: Path, allow_open: bool) -> list[Finding]:
    text = _read(path)
    if text is None:
        return [Finding(path, "UNREADABLE", "cannot be read as UTF-8 text")]

    findings: list[Finding] = []
    date = _receipt_date(text, path)
    findings.extend(check_reading(path, text, date))
    if _acceptance_table(text) is not None or re.search(r"^##\s+Acceptance\s*$", text, re.M):
        findings.extend(check_acceptance(path, text, repo, allow_open))
    findings.extend(check_cache_source(path, text, date))
    return findings


def _marker_receipts(repo: Path, known: set[str]) -> list[Path]:
    """The shape arm: markdown under `state/`/`runs/` that carries a receipt marker.

    A path glob enumerates only the shapes somebody already thought of. Measured
    2026-10-26 in vod-rip: a receipt-shaped file planted at
    `state/audit/<probe>/handoff.md` (and a second at
    `state/work/<task>/<lane>/handoff.md`) carried a `## SELF-AUDIT` claim and no
    reading; the path-only corpus neither opened it nor failed it, so the defect
    read exactly like a clean corpus. Reading the bytes for a marker is what
    turns "a shape a future lane invents" into "checked".
    """
    found: list[Path] = []
    for root in MARKER_ROOTS:
        base = repo / root
        if not base.is_dir():
            continue
        for candidate in sorted(base.glob("**/*.md")):
            if candidate.name.startswith(MARKER_EXCLUDED_PREFIXES):
                continue
            if str(candidate.resolve()).lower() in known:
                continue
            text = _read(candidate)
            if text is not None and RECEIPT_MARKER_RE.search(text):
                found.append(candidate)
    return found


def corpus(repo: Path, explicit: list[str]) -> list[Path]:
    paths: list[Path] = []
    # `receipt*.md` and not just `receipt.md`: a lane that keeps its first receipt (and
    # the digests bound to it) writes round 2+ into `receipt-r2.md`, `receipt-r3.md`, ...
    # Measured 2026-10-25 in vod-rip: appending to `receipt.md` would have invalidated 24
    # settled rows' whole-file digests, so round-2 evidence landed in `receipt-r2.md` and
    # this gate silently did not read it. A receipt the corpus does not open is a receipt
    # nobody checks.
    for pattern in ("state/work/*/*/receipt*.md", "runs/TC-*.md", "runs/PM-*.md"):
        paths.extend(sorted(repo.glob(pattern)))
    # The shape arm runs after the path arm and only adds: a path-arm file stays in
    # the corpus even with no marker, so an empty receipt is still refused.
    paths.extend(_marker_receipts(repo, {str(p.resolve()).lower() for p in paths}))
    for item in explicit:
        candidate = Path(item)
        paths.append(candidate if candidate.is_absolute() else repo / candidate)
    seen, unique = set(), []
    for p in paths:
        key = str(p.resolve()).lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(p)
    return unique


def check_todo_snapshot(todo: Path, snapshot: Path) -> tuple[list[Finding], str]:
    raw = snapshot.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return [Finding(snapshot, "TODO-SNAPSHOT-UNREADABLE", "not JSON: %s" % exc)], ""
    record = data.get("todo") or {}
    want_sha = record.get("sha256")
    want_bytes = record.get("bytes")
    if not want_sha or want_bytes is None:
        return [Finding(snapshot, "TODO-SNAPSHOT-UNREADABLE",
                        "no todo.sha256 / todo.bytes in the snapshot")], ""

    try:
        blob = todo.read_bytes()
    except OSError as exc:
        return [Finding(todo, "TODO-SNAPSHOT-UNREADABLE", "cannot read: %s" % exc)], ""

    got_sha = hashlib.sha256(blob).hexdigest()
    detail = "bytes=%d sha256=%s" % (len(blob), got_sha)
    if len(blob) != want_bytes or got_sha != want_sha:
        return [Finding(todo, "TODO-SNAPSHOT-MISMATCH",
                        "got %s, snapshot wants bytes=%s sha256=%s"
                        % (detail, want_bytes, want_sha))], detail
    return [], detail


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="task-resolver-gate.py",
        description="Check task receipts for the acceptance-to-gate map, the fleet-gate "
                    "reading, the SELF-AUDIT block, and (with --todo/--snapshot) the frozen "
                    "dispatch snapshot.",
        epilog="Exit codes: 0 PASS / 1 RED / 2 NO-VERDICT / 3 USAGE or CANNOT-MEASURE.",
    )
    parser.add_argument("--repo", default=".", help="repository root (default: .)")
    parser.add_argument("--all", action="store_true",
                        help="check every receipt in the corpus, not just receipts touched "
                             "by the current change set (archive audits)")
    parser.add_argument("--receipt", action="append", default=[],
                        help="extra receipt path to check (repeatable; always in scope)")
    parser.add_argument("--allow-open", action="store_true",
                        help="permit UNKNOWN / NOT RUN verdicts (mid-flight check; never closure)")
    parser.add_argument("--todo", help="TODO path for the dispatch-snapshot arm")
    parser.add_argument("--snapshot", help="dispatch-snapshot.json for the dispatch-snapshot arm")
    parser.add_argument("--json", action="store_true", help="machine-readable report on stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    force_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if bool(args.todo) != bool(args.snapshot):
        parser.print_usage(sys.stderr)
        print("task-resolver-gate: --todo and --snapshot must be given together", file=sys.stderr)
        return 3

    repo = Path(args.repo).resolve()
    findings: list[Finding] = []
    checked: list[str] = []
    detail = ""
    scope = "dispatch snapshot"

    if args.todo:
        findings, detail = check_todo_snapshot(Path(args.todo), Path(args.snapshot))
        checked.append("dispatch-snapshot")
    else:
        paths = corpus(repo, args.receipt)
        if args.all:
            scope = "full corpus"
            if not paths:
                print("task-resolver-gate: NO-VERDICT code=NO-RECEIPTS - the corpus under %s is empty"
                      % repo)
                return 2
        else:
            scope = "change set (git diff HEAD + untracked)"
            changed, err = _changed_paths(repo)
            if err:
                detail = "CHANGE-SET-UNREADABLE - %s" % err
                if args.json:
                    print(json.dumps({"verdict": "CANNOT-MEASURE", "checked": [], "scope": scope,
                                      "detail": detail, "findings": []}, indent=2))
                else:
                    print("task-resolver-gate: CANNOT-MEASURE code=%s" % detail)
                return 3
            # Windows is case-insensitive but git reports its own spelling: a
            # case-only rename of a receipt must not drop it from the change set.
            changed = {name.lower() for name in changed}
            explicit = set()
            for item in args.receipt:
                candidate = Path(item)
                explicit.add(str((candidate if candidate.is_absolute() else repo / candidate)
                                 .resolve()).lower())
            paths = [p for p in paths
                     if _scope_key(p, repo).lower() in changed
                     or str(p.resolve()).lower() in explicit]
            if not paths:
                findings.append(Finding(repo / "<change-set>", "NO-RECEIPTS-IN-SCOPE",
                                        "no receipts touched by the current change set", fatal=False))
        for path in paths:
            checked.append(str(path.relative_to(repo)) if path.is_relative_to(repo) else str(path))
            findings.extend(check_receipt(path, repo, args.allow_open))

    fatal = [f for f in findings if f.fatal]
    notes = [f for f in findings if not f.fatal]
    verdict = "RED" if fatal else "PASS"

    if args.json:
        print(json.dumps({
            "verdict": verdict,
            "checked": checked,
            "scope": scope,
            "detail": detail,
            "findings": [{"code": f.code, "path": f.path.name, "detail": f.detail,
                          "fatal": f.fatal} for f in findings],
        }, indent=2))
    else:
        print("task-resolver-gate: %s - %d receipt(s)/record(s) checked" % (verdict, len(checked)))
        print("  scope  %s" % scope)
        for name in checked:
            print("  checked %s" % name)
        for finding in notes + fatal:
            print(finding.line())
        if detail:
            print("  detail  %s" % detail)
        if fatal:
            print("task-resolver-gate: rc=1 code=%s" % fatal[0].code)

    return 1 if fatal else 0


if __name__ == "__main__":
    sys.exit(main())
