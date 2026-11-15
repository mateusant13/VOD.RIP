---
name: postmortem
description: Turn a contained incident or a meaningful near miss into owned, evidence-backed corrective work in VOD.RIP. Do not use during active diagnosis — active diagnosis stays in BUG-HUNT. Use after containment/resolution, or when the user says postmortem, incident review, RCA, lessons learned, after-action.
---

# Postmortem (VOD.RIP)

Adapted from the shared canonical skill
(`I:\!manager\.agents\skills\postmortem\SKILL.md`); the structure below is that
skill's, with this repo's evidence formats and traps. It is an **extension of the
existing tracker, not a second backlog**: actions live in `runs/` and the
goal/closure files this project already uses.

## When

| the situation | what to run |
|---|---|
| the failure is **still happening** | **BUG-HUNT**. Preserve the failure, reproduce at the real caller, compare/minimize, replay. A postmortem written from inside a live incident records a guess, then defends it. |
| contained, resolved, **or** a near miss already understood | this skill → `runs/PM-YYYYMMDD-<slug>.md` |
| trivial, no user effect, nothing to learn | one line saying so. No ceremony. |

**Blameless means the receipt never names a person's carelessness as a cause** — not
that it goes soft. "The lane forgot" and "I misread the log" are where the analysis
stopped, not a cause. The cause must be a **system gap**: a missing guard, a green
that could not go red, a knob that lied, a symptom indistinguishable from another,
a convention nobody could discover.

## 1. Record the event

**Impact.** The user-visible effect first, quantified, with its population and time
window; the mechanism second. The owner does not experience "the event loop was
blocked", he experiences "the button does nothing for seven seconds" — say both,
in that order.

Every number carries **what was measured, the instrument, and the date**, in the
same breath: `POST /api/preview/live 7356 ms`, `tmp/probe-live-post.mjs`,
`2026-10-24`. A backend-only number is labelled backend-only in the same sentence
(AGENTS.md, "Testing rule: the FULL user path").

Separate the three kinds of statement explicitly — **measured / inferred /
unknown**. An inference promoted to a fact is how this repo has produced three
wrong reports about the archive database.

**Timeline.** Observed entries with their observation attached: not "around 9am"
but `09:31:15 routers.system: Exit requested via API` (app log). Never fill a gap
from memory. Say "no record" when there is no record — and check that the
instrument was actually recording before reading silence as evidence (an empty
Windows event log is a disabled log, not a quiet night).

**Mechanism.** A causal chain: **trigger → the invariant or control that should
have stopped it → impact.** 5 Whys only where it clarifies a testable mechanism,
and it must terminate in a system gap. The test for "have I got there yet": *would
the fix survive a different, equally diligent agent?* If it depends who is on
shift, keep asking.

Name the **class**, because the class predicts the next incident. Known classes
here: a knob that produces a symptom indistinguishable from a real defect
(`VODRIP_NO_DAEMONS`); a status field that answers a different question than the
one asked (`installed: true` with `platforms: {}`); a decoy that looks like
production (the orphan `archive.db`); a supervisor whose decisions are not
persisted anywhere (a restart loop that leaves no reason on disk).

**Why it escaped.** Name the exact gap in detection, tests or gates, and the path
through which it reached the owner. Not "no tests" — *which* predicate was
missing, or which green could not go red.

## 2. Minimize and replay before you explain it

**The reducer is `tools/delta_minimize.py`** (in-tree since 2026-10-24; run its
`--selftest` before citing it). It shrinks a *captured, deterministic* repro to a
1-minimal failing case plus the single element whose removal passes:

```powershell
py -3 tools/delta_minimize.py --input case.txt --out-dir <scratch> `
  --cmd '["py","-3","tmp\repro.py","{case}"]' --timeout 20 --max-trials 200
```

Exit codes are verdicts: `0` MINIMIZED · `1` UNKNOWN · `2` NO-REPRO · `3` USAGE. A
timeout, a spawn error, an unexpected exit code or an exhausted trial budget is
`UNKNOWN` — record it as `UNKNOWN`, never as "it stopped failing". The reducer is
**bounded by form** (at most `--max-trials` runs) and each run is wall-clock
bounded as a process **tree**, including when the direct child exits first: on
Windows the job object is created **before** the oracle exists, the child is
spawned suspended, assigned, and only then resumed, so no oracle code and no
descendant it spawns can run outside the job (`taskkill /T` needs a live root and
is not used; if the job cannot be established the trial refuses with `UNKNOWN`
before any oracle code runs, and the POSIX process-group branch is unmeasured),
and silence before `min(--timeout, --first-output-timeout)` is killed as
`first-output-timeout`; cleanup is bounded too, so the ceiling is
`max_trials * (--timeout + 5 s)`.
`report.json` is atomically replaced every run (`INCOMPLETE` at start) and claims
no result unless the verdict is `MINIMIZED`; the `minimal.txt` / `neighbor.txt`
pair is installed as one unit — each target's previous bytes are read first and
restored if the second write or its verification fails — and archived under
`runs/<run_id>/`, so a failed rerun leaves both files byte-identical instead of
splitting the pair or presenting the earlier result as current. One output
directory takes one writer: a concurrent second run exits `1` with
`output-dir-in-use`.
The reducer is deterministic (stable element order, no clock value in
`report.json`); a non-deterministic oracle invalidates the reduction. This is the
contained-incident lane: a failure that is still live goes to BUG-HUNT, reducer
included, and **this postmortem starts after containment.**

1. **Freeze the failure first.** Write the exact command, the timestamp window and
   the raw instrument output into the receipt before changing anything. A failure
   you cannot replay is a rumour.
2. **Bracket it in time, not by guesswork.** Take the last known-good moment and
   the first known-bad moment from the app log's own timestamps
   (`tmp/vodrip-devall-api.log`, `tmp/vodrip-devall-supervisor.log`). That bracket
   is the search space.
3. **Halve the input, never re-run everything.** N candidate items (URLs, channels,
   requests, files) → run the same instrument on N/2. Existing instruments:
   `tmp/watch-api-restarts.ps1` (identity + latency per probe),
   `tmp/probe-live-post.mjs` (preview POST), `tmp/probe-boot-net.mjs` (page
   network timeline), `tmp/scan-onloop-blocking.py` (static, AST). One variable per
   run, both numbers recorded.
4. **Stop at the smallest failing input, and keep the passing neighbour.** The pair
   `minimal.txt` / `neighbor.txt` from a report whose verdict is `MINIMIZED` *is*
   the finding; the original case is only the symptom. A minimal case with no
   passing control is not minimized, it is just smaller.
5. **Replay.** Same input, two paths (old code vs new, proxy vs direct, cold vs
   warm) in one sitting, or you cannot say which variable moved.
6. **Write down what you did not try.** Bounded probes end; the receipt says where.

## 3. Convert learning into work

Each action needs all five of these, or it is not an action:

1. **one owner**
2. a **concrete artifact or code path**
3. a **measurable acceptance check** — re-executable, and it must be able to fail
4. a **falsifier / negative control** — the observation that would prove the action
   did not work
5. a **rollback path**

Prefer changes that make recurrence **observable or impossible by construction**.
Three kinds, and a good postmortem has at least one *contain* and one *detect*:

- **contain** — stop the bleeding now (may be temporary; say so)
- **correct** — remove the cause
- **detect** — make the next occurrence loud in minutes instead of hours. *This is
  the one everyone skips.*

Closure is the repo's own citation form, the one `I:\!manager\tools\closure-gate.mjs`
re-executes:

```
evidence: `<re-executable command>` -> <substring the output must contain>
status: closed
```

For anything that could **silently return**, the closure is a **law**, not a test:
a checker under `scripts/laws/`, a red input in `scripts/laws/red/*.json`
(`file`, `find`, `put`, `expect`), one entry in `scripts/laws/laws.vodrip.json`.
A law that passes both arms has told you nothing — the runner says so (`MISMATCH`
= unfalsifiable). See `docs/laws.md`.

Link actions to the tracker this project already has (`runs/TC-*`, `runs/DIAG-*`,
plus the session's own native goal). **Do not create a competing backlog**, and do
not import another repo's schema.

## 4. Close honestly

- Reproduce or **replay the original failure** when feasible; verify through the
  **production-relevant invoker**, not a helper that resembles it.
- Use a **focused mutation or reverted change** to show the guard detects the
  defect class — where feasible, and only when the shared performance gate is
  green. A green check proves only its stated predicate.
- **Record what was not verified and why**, and keep unresolved causes as open
  work. "Skipped" is not "passed".

The report is complete when an independent reader can follow impact → mechanism →
owned action, and can tell which claims are **measured**, which are **inferred**,
and which are still **unknown**.

## Repo traps: check these before believing your own receipt

Each of these has already produced a wrong conclusion here.

- **A cached green.** `CACHED GREEN` is a statement about mtime, not about code.
- **`VODRIP_NO_DAEMONS=1`.** Never measure latency, boot time or stability with it
  set — dead listener, live process.
- **`installed: true` ≠ cookies exist.** `platforms: {}` is the field that answers
  the question.
- **The orphan `archive.db`.** Only `H:\VOD.RIP-data\archive.db` is live;
  `videos.platform` is lowercase, so a 0-row result is a broken filter, not a
  finding.
- **A backend-only number quoted as a user number.** The Vite proxy, the browser
  connection pool and the startup warm sit between the backend and the owner.
- **"It works after a restart."** `run.py` has no auto-reload; an un-restarted
  process is running the old code.
- **Silence read as evidence.** Before concluding "nothing crashed", confirm the
  recorder was on (faulthandler to a file, event log enabled, log file actually
  appended).
- **A stale machine reading.** Capacity, commit pressure and disk-latency numbers
  change minute to minute; re-run the command and date the result instead of
  quoting an older one.

## Receipt

`runs/PM-YYYYMMDD-<slug>.md` (same directory and date convention as `runs/TC-*`
and `runs/DIAG-*`; `runs/` is gitignored — the receipt is for the next agent).

```markdown
# PM-YYYYMMDD — <one-line title, user-visible>

**Status:** contained | resolved | near miss
**Detected:** <when, by what>   **Resolved:** <when, by what>
**Severity:** <owner-visible effect, quantified>

## Impact (measured | inferred | unknown)
| what | number | instrument | when |
|---|---|---|---|

## Timeline (observed)
| time | event | evidence |
|---|---|---|

## Minimized case
<smallest failing input + the neighbour that does NOT fail>

## Mechanism
<trigger -> failed invariant/control -> impact>
**System gap:** <the discoverable property that was missing>
**Class:** <reusable name>

## Why it escaped
<the exact missing predicate, or the green that could not go red>

## Actions
| # | kind | action | owner | artifact | acceptance check | falsifier | rollback |
|---|---|---|---|---|---|---|---|

## Not verified
<what this postmortem could NOT establish, and why>

## What went well
<the thing that made this recoverable — it is load-bearing, keep it>
```
