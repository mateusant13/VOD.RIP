---
name: bug-hunt
description: Active-defect lane for VOD.RIP. Use when something here is broken, failing, slow, or silently wrong and the cause is not known yet. Adapter over the shared canonical skill; adds this repo's entry points, evidence paths, reducer and gate. Postmortem only after containment.
license: Proprietary
version: 1.0.0
---

# BUG-HUNT (VOD.RIP adapter)

**Canonical skill, read it in full:**
`I:\!manager\.agents\skills\bug-hunt\SKILL.md` (v1.0.0). This file does not restate
it. It carries the eight gates — reproduce at the real invoker, falsifiable
hypotheses, one variable per probe, Delta Debugging, differential replay, a focused
mutation that turns the guard RED, containment before closure, and the report
shape. Only the VOD.RIP specifics are added below.

## The one rule

A cause you cannot kill with an observation is a story. Every claim is **predicate
+ command + observed output**; everything you did not observe is `UNKNOWN`.
`UNVERIFIED` is publishable, a guess dressed as a result is not.

## Where a hunt lives here

| artifact | path | what it is |
|---|---|---|
| measured diagnosis | `runs/DIAG-*.md` | what was observed, with instruments and dates |
| task record | `runs/TC-*.md` | scope, entry point, controls, rollback, evidence |
| protocols | `docs/instrumentation-protocol.md`, `docs/unified-procedure.md` (E2/E4/E7) | the repo's own vocabulary |
| red-arm machinery | `docs/laws.md`, `scripts/laws/` | a repeatable guard as a *law*, not only a test |

`runs/` is gitignored: the receipt is for the next agent. **One card, one evidence
chain.** Do not create a second tracker, a competing backlog or a parallel defect
ledger; `scripts/closure-admission.sh` stays the only door to `done`.

## Entry points and probes that already exist

Name the production entry point before proposing a cause: the HTTP route, the
scheduled job, the CLI subcommand, the UI action. A helper test that calls an
internal function is a probe, never a reproduction.

Instruments already in the tree (measure whether they are still there before you
cite them — `tmp/` is scratch and may be absent):

- `tmp/watch-api-restarts.ps1` — identity + latency per probe
- `tmp/probe-live-post.mjs` — preview POST, user path
- `tmp/probe-boot-net.mjs` — page network timeline
- `tmp/scan-onloop-blocking.py` — static, AST

Latency and freshness claims are driven the way the owner drives them (browser →
Vite proxy → backend). A backend-only number is labelled backend-only in the same
sentence. The traps that have already produced wrong conclusions — the orphan
`archive.db`, lowercase `videos.platform`, `VODRIP_NO_DAEMONS=1`,
`installed: true` with `platforms: {}` — are in `AGENTS.md`; read them there.

## Minimize with the bounded reducer

```powershell
py -3 tools/delta_minimize.py --input case.txt --out-dir <lane-scratch> `
  --cmd '["py","-3","tmp\repro.py","{case}"]' --timeout 20 --max-trials 200
```

- The oracle is the reproduction itself: `FAIL` needs `--fail-rc` (default `1`,
  must be > 0) and, when given, `--fail-match`. Anything else is `UNKNOWN`.
- Exit codes are verdicts: `0` MINIMIZED, `1` UNKNOWN, `2` NO-REPRO, `3` USAGE.
- Bounded by form — at most `--max-trials` executions, and each is wall-clock
  bounded as a process **tree**, not just the direct child, including the shape
  where the direct child exits first and a descendant keeps stdout open. On
  Windows the job object is created **before** the oracle exists, the child is
  spawned suspended, assigned to the kill-on-close job, and only then resumed, so
  no oracle code — and no descendant it spawns — can run outside the job;
  `taskkill /T` needs a live root and is not used, and if the job cannot be
  created or assigned the trial refuses with `UNKNOWN`
  (`tree-guard-unavailable:...`) before any oracle code runs. The POSIX
  process-group branch is unmeasured. Silence before
  `min(--timeout, --first-output-timeout)` is killed as `first-output-timeout`.
  Kill/drain cleanup is itself bounded, so the ceiling is
  `max_trials * (--timeout + 5 s)`. A hang or a tool error fails closed; it never
  reads as "not reproducing".
- The finding is the **pair**: `minimal.txt` plus the passing `neighbor.txt`, valid
  only for a `report.json` whose verdict is `MINIMIZED`. The report is atomically
  replaced every run (`INCOMPLETE` at start) and is the commit point: it makes no
  result claim unless the verdict is `MINIMIZED`. The pair is installed as one
  unit by a `MINIMIZED` run — each target's previous bytes are read first and
  restored if the second write or its verification fails, so a failed rerun leaves
  both files byte-identical rather than splitting the pair — and archived under
  `runs/<run_id>/`. One output directory takes one writer — a second concurrent
  run exits `1` with `output-dir-in-use` rather than racing it. Symlink/hardlink
  output paths are refused.
- Stop at 1-minimal, state the population (elements in → out) and the oracle, and
  keep the original failing capture — the minimal case is a second artifact.
- Prove the reducer itself still answers: `py -3 tools/delta_minimize.py --selftest`
  must print `DELTA-MINIMIZE-SELFTEST PASS`.

Determinism is a precondition: a flaky oracle invalidates the reduction. If the
failure is intermittent, hunt the flake first (bisect the axis), do not average.

## Gate

The fleet gate in `AGENTS.md` is binding. When it is **AMBER or RED**, a hunt uses
source inspection, code/doc edits, static review and the reducer against a captured
fixture — not a full suite, build, index, benchmark or mutation campaign. A fragile
`CACHED GREEN` is not evidence: re-run the cited command.

## A red suite is three questions, not one

A failing test is not yet a defect. Before touching product code, decide WHICH of
these three it is — each has a different, mechanical fix, and guessing wrong costs a
whole run (measured 2026-11-08: two hours, ~40 red tests, five full-suite runs).

1. **A real defect.** The arm fails alone, and it still fails when run on its own
   file. Fix the code; add the RED/GREEN pair.
2. **A leaked global.** The arm passes alone, fails in company: a process-wide
   object outlives the test that set it. Grep for module-level state, not for the
   failing assertion — the fuse is usually armed in a file three entries away.
   Measured instances on this box, all fixed at the chokepoint in
   `backend/conftest.py` rather than in the callers:
   - a `listener-watchdog` daemon thread whose only action is `os._exit(1)`, started
     by a test that monkeypatched the exit and walked away (`run.py:468`);
   - `kick_gate` / `yt_gate` cooldowns, armed by one test and inherited by every
     later arm that reads platform presence (`_stale_or_gated` force-refreshes a
     gated platform);
   - `cookie_store.get_conn()` answering from the PREVIOUS test's file because the
     cached connection never recorded its path;
   - the interactive latency, so a throttled box turns a 5 s deadline into 29.5 s.
   The fix is an autouse reset (cheapest, one place) or ownership recorded as a FACT
   (a pid marker) instead of guessed from mtime.
3. **The box, not the code.** Timing arms, RAM-clamped plans and CPU-share tests
   read the machine. Do not loosen them: MEASURE the throttle in the test and let it
   report itself skipped with the number (`test_pressure_guard.py::_cpu_share`:
   cpu-seconds per wall second below 0.60 means a capped or loaded box), and pin
   LIVE inputs by DATA (free RAM, CPU count) rather than disabling the function
   under test, so the arm that owns that clamp still wins by patching later.

Two corollaries that were paid for the hard way:

- **Two pytest sessions on one box fight over one temp root.** The end-of-session
  scratch wipe deletes the other session's live dirs (`FileNotFoundError` on a
  `mkdtemp` the test itself made). Serialise sessions with a lock file, or scope the
  wipe to your own nodes; `VODRIP_PYTEST_SUITE_WAIT_S` exists because a wait must
  never become a hung gate.
- **A suite that exits rc=1 with no summary has a fuse, not a segfault.** Find the
  hard exit (`os._exit`, `TerminateProcess`) before re-running: 3 210 tests had
  passed and the report was simply gone.

## Hand off, do not merge lanes

Containment is not a cause, and a hunt that starts writing a postmortem has stopped
hunting. Once the user-visible failure has stopped on the real path — or a
meaningful near miss is understood — close the hunt and move to
`.agents/skills/postmortem/SKILL.md`. That skill's actions land on the existing card
and `runs/`; it does not open a backlog either.

## Report shape

```
DEFECT:       <one sentence, owner-visible>
ENTRY POINT:  <path:line>   REPRO: <fixture> -> <output>, rc=<n>
HYPOTHESES:   H1..Hn, each with the observation that would kill it
KILLED:       <refutations are results>
MINIMAL:      <out-dir>/minimal.txt (<n> in -> <m> out) + neighbor.txt (passes)
DIFFERENTIAL: <the one axis that differs, and the two captures that bracket it>
GUARD:        <gate> RED with mutation (rc=<n>) -> GREEN restored (rc=0)
CAUSE:        <mechanism> | UNKNOWN + the instrument that would settle it
CONTAINED:    <yes/no + evidence>    STATE: <spawned|returned>
```

## When the defect is slowness, not wrongness

A hot spot is not a bug and a bug is not a hot spot — but the two instruments
differ, and using the wrong one wastes the hunt.

- **Symptom is "too slow" / "CPU pegged" / "the box melts"** → load
  `.agents/skills/perf-analysis/SKILL.md`. It owns the profile-first protocol,
  `tools/perf_probe.py` (`spy`/`ab`/`snap`/`report`), and the A/B discipline that
  keeps a plausible fix from being reported as a measured one. Do not open a
  `DIAG-` record for a latency question whose population and budget are unnamed.
- **Symptom is a wrong value, a wrong branch, or a state that should not be
  reachable** → a profile will not answer it; the state will. Two instruments
  exist and both are cheap:
  - a **probe that prints the predicate** (a five-line driver calling the real
    function — this is what found `resp.headers.get` raising inside the anon
    proof's `try`, which silently turned every proof into "unproven");
  - a **DAP debugger** (`xd://debug`, adapter `debugpy`, installed). Use it when
    the answer lives at one specific stop: which branch, which variable, which
    frame raised. Measured limits on this harness: `launch`/`attach`,
    `set_breakpoint` (line, conditional and function), `stack_trace`, `scopes`,
    `evaluate` and `output` all work; **`continue` blocks the bridge until the
    program stops or exits** and kills the calling kernel if the program runs
    long — so place a *conditional* breakpoint that stops on the state you want,
    read it, then `terminate`. Never use the debugger for latency or for
    multi-threaded stalls (breakpoints serialize the threads and change the
    timing you are trying to measure).
