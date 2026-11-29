'use strict';
// Deterministic test clock shared by the kick-overlay harnesses. Pure Node
// stdlib: virtual timers advance by `await clock.advance(ms)` instead of
// sleeping on the wall clock. KO_REAL_CLOCK=1 keeps the old wall-clock
// timeline so an arm can be re-measured against real time.
const RealDate = Date;
const realSetTimeout = global.setTimeout.bind(global);
const realSetInterval = global.setInterval.bind(global);
const realClearTimeout = global.clearTimeout.bind(global);
const realClearInterval = global.clearInterval.bind(global);

const real = process.env.KO_REAL_CLOCK === '1';
const epoch = RealDate.now();
let nowMs = epoch;
let skewMs = 0;
let nextId = 1;
const pending = new Map();

const now = () => nowMs + skewMs;

class VirtualDate extends RealDate {
  constructor(...args) {
    super(...(args.length ? args : [now()]));
  }
  static now() { return now(); }
}

function schedule(fn, delay, interval, args) {
  const id = nextId++;
  const ms = Math.max(0, Number(delay) || 0);
  pending.set(id, { id, at: now() + ms, interval, fn, args });
  return id;
}

function virtualSetTimeout(fn, delay, ...args) { return schedule(fn, delay, null, args); }
function virtualSetInterval(fn, delay, ...args) {
  const id = nextId++;
  const ms = Math.max(1, Number(delay) || 0);
  pending.set(id, { id, at: now() + ms, interval: ms, fn, args });
  return id;
}
function cancel(id) { pending.delete(id); }

async function advance(ms) {
  if (real) {
    await new Promise((resolve) => realSetTimeout(resolve, Math.max(0, Number(ms) || 0)));
    return;
  }
  const target = now() + Math.max(0, Number(ms) || 0);
  let guard = 0;
  for (;;) {
    let due = null;
    for (const timer of pending.values()) {
      if (timer.at > target) continue;
      if (!due || timer.at < due.at || (timer.at === due.at && timer.id < due.id)) due = timer;
    }
    if (!due) break;
    if (++guard > 100000) throw new Error('test-clock: runaway virtual timer loop');
    nowMs = due.at - skewMs;
    if (due.interval === null) {
      pending.delete(due.id);
    } else {
      due.at += due.interval;
      if (due.at <= now()) due.at = now() + due.interval;
    }
    // Product callbacks arm follow-up work in microtasks: let those turns run
    // before the next timer so the order matches the browser's event loop.
    await Promise.resolve();
    due.fn(...due.args);
    await Promise.resolve();
  }
  nowMs = target - skewMs;
}

module.exports = {
  real,
  now,
  advance,
  setSkew(ms) { skewMs = Number(ms) || 0; },
  setTimeout: real ? realSetTimeout : virtualSetTimeout,
  clearTimeout: real ? realClearTimeout : cancel,
  setInterval: real ? realSetInterval : virtualSetInterval,
  clearInterval: real ? realClearInterval : cancel,
  Date: real ? RealDate : VirtualDate,
  performance: real
    ? { now: () => global.performance.now() }
    : { now: () => now() - epoch },
};
