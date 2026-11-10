// Self-check for the reload deferral budget (owner rule: one assert-based check
// per non-trivial change; `node --test scripts/lib/` runs it, no dependencies).
//
// WHY IT EXISTS: the cap was DEAD CODE in its first version. dev-all re-enters
// `reloadApi` when a deferred reload fires, and it cleared the chain clock on
// entry, so every attempt restamped `startedMs` and this function read `waitedMs
// = 0` forever — the deferral then protected a failure loop indefinitely, which
// is the whole defect the cap was written for (review finding 1, 2026-11-10).
// The property below is what a caller must not break: THE CLOCK IS THE
// CALLER'S, and feeding back what this function returns keeps the wait growing.
import test from "node:test";
import assert from "node:assert/strict";
import { deferralBudget } from "./download_activity.mjs";

const T0 = 1_700_000_000_000;
const CAP = 60_000;

test("first call starts the chain at now and defers", () => {
  const b = deferralBudget(null, T0, CAP);
  assert.equal(b.startedMs, T0);
  assert.equal(b.waitedMs, 0);
  assert.equal(b.defer, true);
});

test("feeding the returned clock back keeps the wait GROWING (the bug: a reset reads 0 s)", () => {
  let started = null;
  const waits = [];
  for (const elapsed of [0, 15_000, 30_000, 59_999]) {
    const b = deferralBudget(started, T0 + elapsed, CAP);
    started = b.startedMs;
    waits.push(b.waitedMs);
  }
  assert.deepEqual(waits, [0, 15_000, 30_000, 59_999]);
  assert.equal(started, T0, "the chain clock is stamped once, not per attempt");
});

test("the cap releases the deferral, and never releases it early", () => {
  assert.equal(deferralBudget(T0, T0 + CAP - 1, CAP).defer, true);
  const atCap = deferralBudget(T0, T0 + CAP, CAP);
  assert.equal(atCap.defer, false);
  assert.equal(atCap.waitedMs, CAP);
  assert.equal(deferralBudget(T0, T0 + 5 * CAP, CAP).defer, false);
});
