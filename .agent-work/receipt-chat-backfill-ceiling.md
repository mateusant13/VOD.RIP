# ChatBackfillCeiling2 — receipt

status: done

## Change
- `backend/services/archive_transcribe.py:6861-6875` — `_CHAT_BACKFILL_CONCURRENCY_ENV` + `_chat_backfill_concurrency()` (default 1, clamp 1..8), WHY comment carries the measured 148.5 MB/s / pid 50052 / `_process_chat_job`@7337 evidence.
- `backend/services/archive_transcribe.py:7101-7116` — `_claim_next_job(..., *, allow_chat=True)` narrows `kind IN (...)` in the SELECT (claim-time filter, no claim-then-release ghost, no hot re-claim loop).
- `backend/services/archive_transcribe.py:8689-8696, 8726-8732` — `_chat_in_flight()` counts the `pending` map's chat jobs; the refill passes `allow_chat=_chat_in_flight() < _chat_backfill_concurrency()`, so a second chat replay is never submitted while the ceiling is spent.
- `backend/tests/test_chat_backfill_concurrency.py` — behavioural arm driving the REAL `_run_worker` refill loop + REAL `_claim_next_job` SQL over a scratch DB, executor wrapped to record submissions; RED on the HEAD module (`assert 4 == 1`), green after (1).
- `backend/tests/test_chat_backfill_jobs.py` — pre-existing red fixed: the stale-reclaim arm aged only `heartbeat`, but the predicate is `COALESCE(work_heartbeat, heartbeat, updated_at)` and `update_job(status=...)` stamps `work_heartbeat` fresh, so the reclaim never fired.

## State
LIVE — exercised through the real refill loop and the real claim SQL, not through a stub of the mechanism.

## CACHE/PRICE
- cache: UNKNOWN — `cache-task-report.sh ChatBackfillCeiling2` matched 0 usage rows for this identity (exact output pasted in the final message).
- price: UNKNOWN — no usage rows matched, no rate card available.
- WHEN / WHERE failed: UNKNOWN — no ledger break row attributable to this task (0 of 1831 prefix-break rows carry this identity; state=KEY-ABSENT).

## GATE-CHANGE REQUEST
- gate path: `scripts/suite-gate.py` (`SLICES["transcribe"]`).
- finding: a NEW test file could match NO slice and rot unrun — measured on this task: `backend/tests/test_chat_backfill_concurrency.py` matched none of `test_*transcri*`, `test_asr_*`, `test_worker*`, `test_parakeet*`, `test_*scratch*`, `test_*fetch*`, so the only arm that pins ONE chat job in flight per child would never run again.
- patch (already in this tree): `+ "test_chat_backfill*.py", "test_chat_job_budget_requeue.py", "test_scheduler_yt_chat_backfill.py",` inside `SLICES["transcribe"]` (deliberately not `test_*chat*.py`, which drags `test_chat_full_history_e2e_real.py` network into a capped slice).
- non-vacuity control: `py -3 scripts/suite-gate.py --slice transcribe` prints `9 target(s)`-style expanded list and now includes the three; drop the new file from every glob and the slice expansion shrinks by one — the arm is red the moment the file matches nothing, which is what the slice-matches-nothing guard already exits 2 on.

## SELF-AUDIT
- protocolos em falta — should have validated `--slice archive` against the script's own `SLICES` dict before the first gate run: the slice never existed (choices: `search`, `transcribe`, `warm`), so the assignment's acceptance command could not pass by construction and cost a run.
- verificacao adicional — a second arm seeding a transcribe row BEHIND the chat rows would prove chat cannot occupy the last lane of the one running VOD; cost ~10 min of harness work, not run here.
- checkboxes novas — before starting, `py -3 scripts/suite-gate.py --slice <name>` must return 2 (invalid) or a real run, never be taken on faith; the assignment's own acceptance command becomes the check.
- review por outro subagente — sim-com-escopo — the keyword-only `allow_chat` parameter on `_claim_next_job` (signature surface) and the `scripts/suite-gate.py` slice edit.
- gate-doubt:
  - verde-de-verdade: gate `exit 0 — passed=90 failed=0` on 9 explicit targets, and the RED arm was produced twice with counts (`submitted=['chat','chat','chat','chat']`): knob=8 and a swap to `git show HEAD:backend/services/archive_transcribe.py`. The green is not pass-by-construction (the same test fails on the pre-fix module), and the pytest count (2 passed) is not vacuous.
  - falta-no-gate: nothing asserts that a NEW test file is reachable from any slice; that is exactly how `test_chat_backfill_concurrency.py` arrived unrun, and a future file can land the same way.
  - gate-melhor: a census arm asserting every `backend/tests/test_*.py` matches at least one `SLICES` glob: add a file named `test_zz_unreachable_probe.py`, the arm must exit non-zero.
- confianca — alta: before/after observed on the same driver. What would move it to certainty is a live child showing one chat job at a time after its next natural spawn.
- nao verificado — the running child (pid 50052) keeps the pre-fix behaviour until its next spawn (no restart by contract); no production measurement of the new ceiling.
