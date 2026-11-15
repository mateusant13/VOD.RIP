# VOD.RIP corrective r3 — frozen brief

Task: `TC-20261024-cross-project-debug-workflow`; lane `vodrip-corrective-r3`; role `worker`.

## Outcome and boundary

Repair the process cleanup and output publication in `tools/delta_minimize.py` after the independent post-fix review found descendants surviving the reducer, a wall-time overrun, and concurrent writers corrupting one output directory. Add focused regression tests and update only documentation whose measured claim changes. Own only the five frozen target files plus this lane's `.agent-work/.../vodrip-corrective-r3/` artifacts. Do not touch other VOD files, other repositories, OMP, the Git index, branches, commits or pushes. Keep scratch under this lane directory; no `G:\Temp` output.

## Independent evidence to address

The r2 acceptance receipt at `.agent-work/TC-20261024-cross-project-debug-workflow/vodrip-review-r2/receipt.md` is strict-replay closed and records:

- F-01 remains open: with `--timeout 1`, a root process exited while a descendant held stdout and the reducer returned `UNKNOWN` only after 8.19 s; a descendant marker was already written. A descendant that closed stdio returned in 0.38 s, then wrote its marker six seconds later. The current `taskkill /T` path targets the dead root and can leave the descendant alive.
- R-2: a publication error report retained claims (`retained`, `removed`, `elements_out`) even though the output pair was not published.
- R-3: concurrent invocations on one `out_dir` reused the same run id and raced report/archive publication; observed `rc=0/1`, then a later control produced `rc=1/1` and one archive.
- The tree-kill test's previous RED was incidental (`pipe.close()` stall), not a marker-based proof. Add a delayed-marker control and show that its owner test goes RED when the real termination guard is removed.

The receipt hash is `42684e16a7386540236dfc186e3471527d32d72e319230ac88b8f28c12133325`. Re-read the target source and tests yourself; these findings are inputs, not implementation instructions.

## Required evidence and bounds

- Reproduce the relevant process topology with synthetic children only; no live VOD or owner UI.
- Preserve the original and minimized failure evidence. A timeout or child that survives is `UNKNOWN`, never `NO-REPRO`.
- Add tests for root-exits-first/stdout-held descendants, descendant-marker absence after return, same-output concurrent writers, and truthful publish-error reports.
- Mutate the process-tree guard and output-directory guard separately in an isolated copy; the owning regression must go RED. Restore pristine bytes and confirm GREEN.
- Run only `py -3 tests/test_delta_minimize.py` and `py -3 tools/delta_minimize.py --selftest` plus narrowly bounded synthetic probes, at most one run at a time. The owner explicitly authorized those focused checks despite continuation gates; that does not authorize a full suite, build, indexing, benchmark or live VOD. After each control, inspect for surviving child processes before proceeding.
- Update AGENTS/skills only where their claims about tree-kill, bounds, or report publication change. Keep language honest for unmeasured POSIX and cancellation paths.
- Do not commit or push. Finish `receipt-r3.md`, then bind its final SHA-256 in the TODO change log and run strict official replay.

## Falsifier

In an isolated copy, disable the descendant termination guard and require the delayed marker test to fail; disable the same-output exclusion and require concurrent output integrity to fail. If either mutant remains green, the associated guard is not proven.
