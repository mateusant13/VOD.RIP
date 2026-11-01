// Self-check for the WEB watchdog: a Vite that is alive but refusing must be
// restarted, and a Vite that is merely serving must never be touched.
//
// The defect this pins, measured 2026-10-26 06:53-07:05:
//   pid 58208  :5173  state=Listen  cpu=240.4s  + 12 CloseWait
//   GET http://127.0.0.1:5173/  -> refused in 2.0s (x3)
//   two gate runs -> page.goto: Timeout 60000ms exceeded
// Nothing restarted it: `viteHealthy()` was called only at startup/attach, and
// the API monitor probes apiPort, so the web child had no watchdog at all.
//
// Arms (each pins one side of the split):
//   ok    accepted + 200            -> NO trip
//   hang  accepted, never answers   -> trip   <-- the measured dead-but-listening state
//   dead  refused                   -> trip
//
// Run:      node scripts/_web_watchdog_test.mjs
// Red arm:  PROBE_MODULE=<mutated copy of dev-all.mjs> node scripts/_web_watchdog_test.mjs
//           (mutating probeVite's ok-branch to always answer "ok" must make the
//            hang and dead arms fail - otherwise the test cannot go red)
import http from "node:http";
import assert from "node:assert";

const moduleUrl = process.env.PROBE_MODULE
  ? new URL(process.env.PROBE_MODULE, import.meta.url).href
  : "./dev-all.mjs";
const impl = await import(moduleUrl);
const { probeVite, startHealthMonitor } = impl;

assert.strictEqual(typeof probeVite, "function", "probeVite must be exported");
assert.strictEqual(
  typeof startHealthMonitor,
  "function",
  "startHealthMonitor must be exported (the web watchdog reuses it)",
);

const listen = (handler) =>
  new Promise((resolve) => {
    const s = http.createServer(handler);
    s.listen(0, "127.0.0.1", () => resolve({ server: s, port: s.address().port }));
  });

// ---- arm 1: the raw classifier, three states -------------------------------
const ok = await listen((_req, res) => {
  res.writeHead(200, { "content-type": "text/html" });
  res.end("<html>ok</html>");
});
const hang = await listen(() => {
  /* accept, never answer */
});

// IPv6-only, which is how this box's Vite ACTUALLY binds: measured 2026-10-26
// 17:08, `Get-NetTCPConnection -State Listen -LocalPort 5173` -> LocalAddress
// ::1, 127.0.0.1 refused, [::1] connected, process healthy at 2 s CPU. A
// single-family probe calls this dead and restarts a working dev server forever
// - it did exactly that once, 90 s after boot. This arm is the regression.
const v6only = await new Promise((resolve) => {
  const s = http.createServer((_req, res) => {
    res.writeHead(200, { "content-type": "text/html" });
    res.end("<html>v6</html>");
  });
  s.on("error", () => resolve(null)); // no IPv6 on this host: arm skipped, said so
  s.listen(0, "::1", () => resolve({ server: s, port: s.address().port }));
});

const vOk = await probeVite(ok.port, 100);
assert.strictEqual(vOk.state, "ok", `serving Vite must classify ok, got ${vOk.state}`);

if (v6only) {
  const v6 = await probeVite(v6only.port, 100);
  assert.strictEqual(
    v6.state,
    "ok",
    `an IPv6-only Vite must classify ok (this box's real bind), got ${v6.state}`,
  );
}

const vHang = await probeVite(hang.port, 100);
assert.strictEqual(
  vHang.state,
  "busy",
  `accepting-but-silent must classify busy (accepted=${vHang.accepted}), got ${vHang.state}`,
);

// A refused port: bind one, capture it, close it, then probe the freed port.
const dead = await listen(() => {});
const deadPort = dead.port;
await new Promise((r) => dead.server.close(r));
const vDead = await probeVite(deadPort, 100);
assert.strictEqual(vDead.state, "dead", `refused port must classify dead, got ${vDead.state}`);

// ---- arm 2: the watchdog wired the way startWebWatchdog wires it -----------
// busy is folded into dead for Vite (no in-flight work to protect), so both
// non-ok states accumulate strikes.
const asStrikes = async (port, timeoutMs) => {
  const r = await probeVite(port, timeoutMs);
  return { state: r.state === "ok" ? "ok" : "dead", accepted: r.accepted };
};
const watch = (port) => {
  const trips = [];
  const stop = startHealthMonitor({
    port,
    probe: asStrikes,
    healthIntervalMs: 10,
    maxStrikes: 3,
    healthTimeoutMs: 60,
    graceMs: 0,
    onUnhealthy: (_s, ms, reason) => trips.push({ reason, ms }),
  });
  return { trips, stop };
};

const healthyWatch = watch(ok.port);
await new Promise((r) => setTimeout(r, 400));
healthyWatch.stop();
assert.strictEqual(
  healthyWatch.trips.length,
  0,
  `a serving Vite must NEVER trip (got ${JSON.stringify(healthyWatch.trips)})`,
);

const hangWatch = watch(hang.port);
await new Promise((r) => setTimeout(r, 600));
hangWatch.stop();
assert.ok(
  hangWatch.trips.length >= 1,
  "an accepting-but-never-answering Vite MUST trip - this is the measured defect state",
);

const deadWatch = watch(deadPort);
await new Promise((r) => setTimeout(r, 600));
deadWatch.stop();
assert.ok(deadWatch.trips.length >= 1, "a refused Vite MUST trip");

/* THE BUDGET MUST DEGRADE, NOT AMPUTATE.
 *
 * Measured 2026-11-01 12:1x: Vite spent its 3-restart budget (`crashed (code
 * 15)`), the supervisor stopped restarting it, and :5173 then refused EVERY
 * connection on both families for the rest of the episode - the gate had no app
 * to reach (NO-VERDICT on every arm) and the owner had no UI until a manual
 * `npm run dev -- --kill`. The verdict is pure, so the split is pinned here:
 * below the budget  -> allow, not slow
 * budget spent, recent -> REFUSE (the floor still bounds a crash loop)
 * budget spent, window elapsed -> ALLOW again with a fresh budget
 * Red arm: mutate webRestartVerdict to refuse whenever attempts >= max and the
 *          third arm fails - a supervisor that never recovers cannot go green.
 * Run:    PROBE_MODULE=<mutated dev-all.mjs> node scripts/_web_watchdog_test.mjs */
const { webRestartVerdict } = impl;
assert.strictEqual(
  typeof webRestartVerdict,
  "function",
  "webRestartVerdict must be exported (the budget rule is otherwise untestable)",
);
const budgetCase = { max: 3, slowRetryMs: 300000, now: 10_000_000 };
const vUnder = webRestartVerdict({ ...budgetCase, attempts: 1, lastRestartAt: 0 });
assert.deepStrictEqual(
  { allow: vUnder.allow, slow: vUnder.slow },
  { allow: true, slow: false },
  `an attempt below the budget must restart immediately, got ${JSON.stringify(vUnder)}`,
);
const vSpentRecent = webRestartVerdict({ ...budgetCase, attempts: 3, lastRestartAt: budgetCase.now - 1000 });
assert.strictEqual(vSpentRecent.allow, false, "a spent budget must refuse a restart inside the window");
assert.strictEqual(vSpentRecent.slow, true, "a spent budget must be reported as the slow-retry regime");
const vSpentOld = webRestartVerdict({
  ...budgetCase,
  attempts: 3,
  lastRestartAt: budgetCase.now - budgetCase.slowRetryMs - 1,
});
assert.strictEqual(vSpentOld.allow, true, "a spent budget must ALLOW a slow retry once the window has elapsed");
assert.strictEqual(vSpentOld.attempts, 0, "a slow retry must start a fresh budget (otherwise the cap never lifts)");

/* ASK "CAN I BIND", NOT "DID A CONNECT SUCCEED".
 *
 * Measured 2026-11-01: `npm run dev -- --kill` aborted with "Vite :5173 still
 * busy after kill attempts: [51708]" while BOTH loopback families bound the same
 * port in the same second and taskkill said "no running instance of the task".
 * A connect is completed from the LISTEN backlog of a process that no longer
 * exists, so a zombie reads as busy forever and the stack never starts.
 * The two arms below pin the predicate itself: a port with a live listener is not
 * bindable, and the same port is bindable the moment that listener closes.
 * Red arm: make canBindPort always resolve true and the first arm fails. */
const { canBindPort, portIsBindable } = impl;
assert.strictEqual(typeof portIsBindable, "function", "portIsBindable must be exported");
const probePort = ok.server.address().port;
const boundWhileServing = await portIsBindable(probePort);
assert.strictEqual(
  boundWhileServing,
  false,
  `a port with a live listener must not report bindable (got ${boundWhileServing})`,
);
if (v6only) {
  v6only.server.close();
  v6only.server.closeAllConnections?.();
}
ok.server.close();
await new Promise((r) => setTimeout(r, 200));
const boundWhenFree = await portIsBindable(probePort);
assert.strictEqual(
  boundWhenFree,
  true,
  `a closed port must report bindable - a zombie listener would keep the stack from starting (got ${boundWhenFree})`,
);

hang.server.close();
hang.server.closeAllConnections?.();
if (v6only) {
  v6only.server.close();
  v6only.server.closeAllConnections?.();
}
// An open server or socket keeps the event loop alive, so a self-check that
// passes but never exits reads as a hang in every harness that runs it (this
// exact mistake cost a 180 s timeout on 2026-10-26). Exit explicitly - but on a
// tick, because process.exit() truncates stdout that has not been flushed yet
// and a self-check that prints nothing looks like it never ran.
setTimeout(() => process.exit(0), 50).unref();

console.log(
  `web watchdog self-check OK (raw: ok=${vOk.state} hang=${vHang.state} dead=${vDead.state}; ` +
    `trips: healthy=${healthyWatch.trips.length} hang=${hangWatch.trips.length} dead=${deadWatch.trips.length}; ` +
    `budget: under=${vUnder.allow} spent-recent=${vSpentRecent.allow} spent-old=${vSpentOld.allow}/${vSpentOld.attempts})`,
);
