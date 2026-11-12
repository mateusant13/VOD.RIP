// Self-check for the dev-all health monitor: it must tell BUSY from DEAD.
//
// The distinction is one condition - does the listening socket ACCEPT a TCP
// connection? - and every arm below pins one side of it:
//
//   ok      accepted + 200          -> no trip
//   busy    accepted, no HTTP answer -> NO trip (this is the regression arm:
//           the 2026-10-26 supervisor killed this state every ~79 s)
//   dead    refused                 -> trip
//   wedged  accepted forever         -> trip (anti-hang ceiling, not the split)
//
// Run: node scripts/_health_monitor_test.mjs
// Red arm: PROBE_MODULE=<mutated copy> node scripts/_health_monitor_test.mjs
import http from "node:http";
import assert from "node:assert";
import { startHealthMonitor, probeApi } from "./dev-all.mjs";

const moduleUrl = process.env.PROBE_MODULE
  ? new URL(process.env.PROBE_MODULE, import.meta.url).href
  : "./dev-all.mjs";
const impl = process.env.PROBE_MODULE
  ? await import(moduleUrl)
  : { startHealthMonitor, probeApi };

let respond = true;
let settingsStarved = false;
const probedPaths = [];
const server = http.createServer((req, res) => {
  probedPaths.push(req.url);
  if (settingsStarved && req.url.startsWith("/api/settings")) return;
  if (respond) {
    res.writeHead(200);
    res.end("{}");
  }
  // else: accept but never answer — a live listener under load
});
await new Promise((resolve) => server.listen(0, resolve));
const port = server.address().port;

const trips = [];
const stop = impl.startHealthMonitor({
  port,
  healthIntervalMs: 20,
  maxStrikes: 3,
  healthTimeoutMs: 30,
  busyCeilingMs: 60_000,
  onUnhealthy: (strikes, ms, reason) => trips.push({ strikes, reason }),
});

// --- arm 1: healthy -------------------------------------------------------
await new Promise((r) => setTimeout(r, 150));
assert.strictEqual(trips.length, 0, "healthy server must not trip the monitor");
assert.ok(
  probedPaths.length > 0 && probedPaths.every((p) => p.startsWith("/api/health")),
  `the watchdog must probe /api/health, saw: ${probedPaths.join(", ")}`,
);
assert.ok(
  !probedPaths.some((p) => p.startsWith("/api/settings")),
  "the watchdog must never probe app work (/api/settings)",
);

// --- arm 2: starved app work, healthy liveness ---------------------------
const before = trips.length;
settingsStarved = true;
await new Promise((r) => setTimeout(r, 400));
assert.strictEqual(
  trips.length,
  before,
  "a live API with starved /api/settings must not be killed by the watchdog",
);
settingsStarved = false;

// --- arm 3: BUSY (accepts, never answers) must NOT trip ------------------
// Long enough for the OLD rule to fire several times (3 strikes x 20 ms).
respond = false;
const busyTripsBefore = trips.length;
await new Promise((r) => setTimeout(r, 600));
assert.strictEqual(
  trips.length,
  busyTripsBefore,
  "a BUSY listener (TCP accepted, no HTTP answer) must never trip the monitor",
);

// The classifier itself: the same state must read "busy", not "dead"/"ok".
const busyVerdict = await impl.probeApi(port, 40);
assert.deepStrictEqual(
  { state: busyVerdict.state, accepted: busyVerdict.accepted },
  { state: "busy", accepted: true },
  `accepting-but-silent must classify as busy, got ${JSON.stringify(busyVerdict)}`,
);

// --- arm 4: recovery resets, then DEAD must trip -------------------------
respond = true;
await new Promise((r) => setTimeout(r, 100));
const okVerdict = await impl.probeApi(port, 40);
assert.strictEqual(okVerdict.state, "ok", "answering server must classify as ok");

// DEAD = nothing listening. Close the listener and keep the same port.
await new Promise((resolve) => server.close(resolve));
const deadVerdict = await impl.probeApi(port, 40);
assert.strictEqual(deadVerdict.state, "dead", `refused connect must classify as dead, got ${JSON.stringify(deadVerdict)}`);
await new Promise((r) => setTimeout(r, 400));
assert.strictEqual(trips.length, 1, "a refused port must trip the monitor exactly once");
assert.strictEqual(trips[0].reason, "refused", `dead arm must report 'refused', got ${JSON.stringify(trips[0])}`);

// --- arm 5: WEDGED (accepts beyond the ceiling) must trip ---------------
// A separate monitor with a short ceiling: the anti-hang backstop must still
// fire for a process that accepts forever and never answers.
const silent = http.createServer(() => {
  /* accept, never answer */
});
await new Promise((resolve) => silent.listen(0, resolve));
const silentPort = silent.address().port;
const wedgeTrips = [];
const stopWedge = impl.startHealthMonitor({
  port: silentPort,
  healthIntervalMs: 20,
  maxStrikes: 3,
  healthTimeoutMs: 30,
  busyCeilingMs: 150,
  onUnhealthy: (strikes, ms, reason) => wedgeTrips.push({ strikes, reason }),
});
await new Promise((r) => setTimeout(r, 500));
assert.strictEqual(
  wedgeTrips.length >= 1,
  true,
  "accepted-but-silent past the ceiling must trip (anti-hang)",
);
assert.strictEqual(
  wedgeTrips[0].reason,
  "wedged",
  `wedged arm must report 'wedged', got ${JSON.stringify(wedgeTrips[0])}`,
);

stop();
stopWedge();
silent.close();
console.log(`health monitor self-check OK (trips: ${JSON.stringify(trips)}, wedged: ${JSON.stringify(wedgeTrips)})`);
