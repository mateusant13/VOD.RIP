# PREFLIGHT STOP — vodrip-refuter-r1 — route mismatch, no review performed

- **lane:** `vodrip-refuter-r1`
- **date:** 2026-10-24
- **status:** STOPPED at preflight. No refutation receipt written. No TODO row closed. No closure replay run.
- **disposition basis:** owner instruction ("if attachment or route differs, report it and stop that lane") plus the
  dispatch card's own recorded precedent for this exact combination.

## 1. Measured identity vs declared route

| layer | route string | evidence |
|---|---|---|
| this worker (measured) | `opencode-go-3` / `deepseek-v4.1-flash` | session model header |
| lane TODO header (declared) | `opencode-go-6` / `deepseek-v4.1-flash` | `todo.r0.md:9`, sha256 `b0a0590f…68bc3b` |
| lane dispatch snapshot (declared) | `opencode-go-6` / `deepseek-v4.1-flash` | `dispatch-snapshot.json`, sha256 `2670faf3…20f935` |
| lane brief (declared) | "Only OpenCode Go6 DeepSeek V4.1 Flash" | `brief.md`, sha256 `1c1899fc…c56923` |

Measured **Go3**, declared **Go6**. The model is the same; the provider account is not.

## 2. Independent evidence that the Go3 lane is `r2`, not `r1`

`I:\!manager\state\cards\TC-20261024-cross-project-debug-workflow.md`:

- `:152` `## dispatch-vodrip-review-r1` … `:156` "…route: OpenCode Go6 / DeepSeek V4.1 Flash" (r1 = Go6).
- `:162` `## dispatch-vodrip-refuter-r2` … `:166`, verbatim:
  > "The Go6 request returned usage-limit refusal before a worker started. A Go3 fallback caught a mismatch against
  > the immutable Go6 TODO during preflight and stopped before reviewing source. That attempt is preserved at
  > `vodrip-refuter-r1/attempt-summary.md`. This lane uses Go3, with route bound in both TODO and snapshot; all
  > workers remain DeepSeek V4.1 Flash."

The `vodrip-refuter-r2` lane exists and is Go3-bound in both artifacts:

| artifact | r1 (my attachments) | r2 (the Go3 lane) |
|---|---|---|
| `todo.r0.md` | `b0a0590f…68bc3b` | `d256f18c…22d367` |
| `route_model_provider` | `opencode-go-6/deepseek-v4.1-flash` | `opencode-go-3/deepseek-v4.1-flash` |
| `dispatch_snapshot_ref` | `#dispatch-vodrip-refuter-r1` | `#dispatch-vodrip-refuter-r2` |
| `brief.md` | `1c1899fc…c56923` | `c81247bb…2c97b12` |

The only line-level differences between the r1 and r2 TODOs are `lane_id`, `route_model_provider`, the four
lane paths, and `dispatch_snapshot_ref`. The mission and worklist are identical.

## 3. What was verified before stopping (all hash-matched, read-only)

- Target content manifest: **5/5 MATCH** against `target-manifest.json`
  (`delta_minimize.py`, `test_delta_minimize.py`, both skill adapters, `AGENTS.md`).
- `target_head` = `a83554fde6dffcb85b0193a8fdd269a208bc82bb`, matching `target_revision`.
- Lane `brief.md` on disk is **verbatim** the attached brief; its digest equals the snapshot's `brief_sha256`.
- `todo.r0.md` and `todo.md` were byte-identical (`b0a0590f…`) before any action.
- Required skill `I:\!manager\skills\subagent-worklist\SKILL.md` = `c22ba76f…9f79a4cd`, identical to the
  `.agents\skills` copy and equal to the declared `required_skill_sha256` (v1.1.3).
- `worklist-replay.py --validate-header` on the r1 TODO: `VERDICT: PASS code=PASS mode=header paths=4`, rc=0 —
  so the TODO itself is dispatch-valid; the defect is the route binding, not the worklist.
- Target sha256 **unchanged before and after** (`target_files_changed=0`); `git status` on the five files is
  identical to its pre-read state (`M AGENTS.md`, four `??`).

## 4. What was NOT done

- No `receipt.md` written. No F-01..F-12 verdict published. No token of analysis is offered as the lane's result.
- No edit to `todo.md` — every row stays `open`, so the official closure replay must (correctly) refuse to close.
- No closure replay was run with `--require-receipt-digests` (there is no receipt digest to bind).
- No VOD target file edited; no author receipt, author narrative, or credentials read.
- `attempt-summary.md` (577 bytes, preserved by the earlier Go3 attempt) was **not** read and **not** modified.

## 5. Disclosure — one deviation from the recorded precedent

The card says the earlier Go3 fallback "stopped before reviewing source". **This attempt did not.** The turn
instructed me to run the refutation and named Go3 as the permitted route, so I completed the hash preflight and
read the five frozen target files and the first-pass receipt before the lane's Go6 binding became the deciding
fact. Consequences, stated plainly:

- The lane directory is no longer a clean "stopped before reading the target" attempt; a later attempt must not
  claim that it is.
- No verdict was derived into an artifact, so nothing here constrains a properly bound second pass.
- Blindness was not breached: the first-pass receipt is a declared `review_input` for this role, not withheld
  material.

## 6. The decision this leaves to the orchestrator

1. **Preferred:** dispatch `vodrip-refuter-r2` with **r2's** artifacts — brief `c81247bb…2c97b12`,
   `todo.r0.md` `d256f18c…22d367`, anchor `#dispatch-vodrip-refuter-r2`. That lane is Go3-bound in both TODO and
   snapshot, so a Go3 worker closes it with no waiver.
2. **Alternative:** re-dispatch `vodrip-refuter-r1` on an `opencode-go-6` account.
3. Either way: a Go3 worker must not close `r1`, and this file is not a substitute for the refutation.

## 7. Incidental observation — explicitly NOT a verdict, NOT usable for closure

The first-pass receipt's **F-12** claims the dispatch anchor does not resolve. The card now carries
`## dispatch-vodrip-review-r1` at `:144`, and at `:148` records:

> "Late metadata correction: the original TODO named this anchor before the heading existed; the reviewer
> correctly reported it dangling at dispatch. The lane-local snapshot was present and independently
> digest-checked. This heading supplies a stable reference for the record; it does not retroactively change the
> original preflight result."

So F-12 was **correct at dispatch** and is **un-reproducible against today's card**. A refutation pass that tests
F-12 against the amended file would "refute" a finding that was true when it was made. It must be classified
against the card revision in force at dispatch — `NARROWED` (true then, superseded by a late metadata correction),
not `REFUTED`. Offered as a constraint on the next pass, not as its result.

## 8. Preflight record for this write

- [x] Where — cwd `I:\!manager`; write targets the VOD lane dir
- [x] Whose project — `vodrip-refuter-r1`, inside the TODO's declared `owned_paths`
- [x] Branch/worktree — no branch or ref mutation; target hashes unchanged
- [x] Identity — measured `opencode-go-3/deepseek-v4.1-flash` vs declared `opencode-go-6`
- [x] Owned paths — new file `preflight-stop.md` only; `attempt-summary.md`, `todo.r0.md`, `brief.md`,
      `target-manifest.json` untouched
- [x] Instructions complete — brief/todo/manifest digests verified against the snapshot
- [x] Unknowns — whether the orchestrator intended r2; named, not guessed
- [x] Proof + revert — proof: this file exists and hashes; revert: `Remove-Item preflight-stop.md` (no prior
      bytes existed at this path, so removal restores the lane exactly)

## 9. Friction

The lane's route binding lived only in a **mutable governance card** that the lane's `read_paths` never named,
while the TODO and brief both self-described their route as authoritative. Two artifacts called themselves "the
declared route" and disagreed with the worker. A preflight that checks only TODO-brief-snapshot agreement cannot
detect this; it took reading a file outside the lane's declared read set. Fix: the snapshot should carry the
*measured* worker identity at spawn, so the comparison is declaration-vs-measurement rather than
declaration-vs-declaration.
