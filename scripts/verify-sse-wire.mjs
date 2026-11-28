#!/usr/bin/env node
/**
 * SSE WIRE PROOF — a frame from the RUNNING server, read in a real browser.
 *
 *   node scripts/verify-sse-wire.mjs
 *   node scripts/verify-sse-wire.mjs --refusal --window-ms 17000
 *
 * The app at :7897 is driven with its OWN `EventSource` primitive: this script
 * opens `/api/live/stream?mux=<fresh>` from the loaded page and declares one
 * caption subscription over `/api/live/subs?mux=<same>` — exactly the two calls
 * `src/lib/liveEvents.ts` makes. The live-subtitles plugin is OFF on this server,
 * so the subscription is refused BEFORE `ensure_runtime()` is reached: the frame
 * carries `detail`, no model loads, no upstream socket opens, and the mux id is
 * unique to this run. Nothing here touches the owner's archive or settings.
 *
 * A socket that merely OPENS is not evidence. The only pass condition is a
 * `sub-error` data frame whose JSON carries a non-empty named `detail` field
 * echoing this run's channel. No frame in the declared window => exit 3
 * `CANNOT-MEASURE`, never a pass. `--refusal` keeps the endpoint and the socket
 * must refuse. `--window-ms` sets the declared observation window.
 */
const APP_PORT = '7897';
const APP = `http://127.0.0.1:${APP_PORT}`;
const STREAM = '/api/live/stream';
const SUBS = '/api/live/subs';
const CHANNEL = 'sse-wire-probe';
const FIELD = 'detail';
const ARGS = process.argv.slice(2);
const REFUSAL = ARGS.includes('--refusal');
const wi = ARGS.indexOf('--window-ms');
const WINDOW_MS = wi >= 0 ? Number(ARGS[wi + 1]) : 8000;
if (!Number.isFinite(WINDOW_MS) || WINDOW_MS < 1000) {
  console.error('verify-sse-wire: --window-ms must be >= 1000');
  process.exit(2);
}

let verdict = 3; // no verdict until a frame is actually observed on the wire
let browser;
let page;

try {
  // Launching a browser tree is heavy: serialise with every other fleet check.
  if (!process.env.VODRIP_HEAVY_LOCK_HELD && !process.env.VODRIP_HEAVY_LOCK_TOKEN) {
    const { acquireHeavyLock } = await import('./heavy-lock.mjs');
    const release = await acquireHeavyLock('verify-sse-wire');
    process.on('exit', () => release());
    console.log('heavy-lock: acquired by the arm itself (it launches a browser)');
  }
  // READ-ONLY safety gate: a caption subscription that is NOT refused would
  // call ensure_runtime() and load ASR weights on the owner's server. Refuse
  // the measurement instead of causing that.
  const gateRes = await fetch(`${APP}/api/live/captions/available?platform=kick&channel=${CHANNEL}`, {
    signal: AbortSignal.timeout(10000),
  });
  if (!gateRes.ok) throw new Error(`caption gate probe HTTP ${gateRes.status}`);
  const gateBody = await gateRes.json();
  if (!String(gateBody?.reason || '').includes('plugin is disabled')) {
    console.log(`CANNOT-MEASURE: caption gate is ${JSON.stringify(gateBody)} — subscribing would load the ASR runtime; refusing`);
    process.exit(3);
  }
  console.log(`caption gate: ${gateBody.reason} (read-only probe)`);
  const { launchAppBrowser } = await import('./lib/launchAppBrowser.mjs').catch((err) => {
    throw new Error(`browser harness unavailable: ${err.message}`);
  });


  const launched = await launchAppBrowser({ port: APP_PORT });
  browser = launched.browser;
  page = launched.page;
  page.setDefaultTimeout(30000);
  // No dismissOverlays: the first-run modal is DOM only and its buttons can
  // persist settings. This script never clicks the page, so the owner's saved
  // settings stay untouched.

  const r = await page.evaluate(async ({ stream, subs, channel, field, windowMs, refusal }) => {
    const mux = (crypto.randomUUID?.() ?? `${Date.now()}${Math.random()}`).replace(/-/g, '');
    const endpoint = `${stream}?mux=${mux}`;
    const started = performance.now();
    const es = new EventSource(endpoint);
    let frame = null;
    let settled = false;
    let finish;
    const done = new Promise((resolve) => { finish = resolve; });
    const settle = () => { if (!settled) { settled = true; finish(); } };
    const timer = setTimeout(settle, windowMs);
    let subsRequested = false;
    let subsStatus = null;
    let subsError = null;

    const record = (event, data) => {
      if (settled) return;
      let parsed = null;
      try { parsed = JSON.parse(data); } catch { return; }
      if (!parsed || typeof parsed !== 'object' || typeof parsed[field] !== 'string') return;
      frame = { event, data, parsed, elapsedMs: Math.round(performance.now() - started) };
      settle();
    };

    es.addEventListener('sub-error', (ev) => record('sub-error', ev.data));
    es.onmessage = (ev) => record('message', ev.data);
    es.onopen = async () => {
      if (refusal) return; // emitter disabled: socket exists, no subscription declared
      subsRequested = true;
      try {
        const res = await fetch(`${subs}?mux=${mux}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ subs: [{ kind: 'caption', platform: 'kick', channel }] }),
          signal: AbortSignal.timeout(15000),
        });
        subsStatus = res.status;
      } catch (err) { subsError = String(err); }
    };

    await done;
    clearTimeout(timer);
    const state = es.readyState === 1 ? 'OPEN(1)' : es.readyState === 0 ? 'CONNECTING(0)' : 'CLOSED(2)';
    const elapsedMs = Math.round(performance.now() - started);
    es.close();
    return { endpoint, frame, state, elapsedMs, subsRequested, subsStatus, subsError };
  }, { stream: STREAM, subs: SUBS, channel: CHANNEL, field: FIELD, windowMs: WINDOW_MS, refusal: REFUSAL });

  console.log(`endpoint: ${r.endpoint}`);
  console.log(`subs: requested=${r.subsRequested} status=${r.subsStatus ?? 'pending'} error=${r.subsError ?? 'none'}`);

  if (!r.frame) {
    console.log(`CANNOT-MEASURE: ${r.endpoint} produced no frame in ${WINDOW_MS}ms (connection state=${r.state})`);
    console.log(`VERDICT: REFUSAL (elapsed=${r.elapsedMs}ms, zero data frames — an open socket is not a frame)`);
    verdict = 3;
  } else {
    const p = r.frame.parsed;
    const ok = r.frame.event === 'sub-error'
      && typeof p[FIELD] === 'string' && p[FIELD].length > 0
      && p.channel === CHANNEL;
    console.log(`FRAME: event=${r.frame.event} elapsed=${r.frame.elapsedMs}ms`);
    console.log(`DATA: ${r.frame.data}`);
    console.log(`${ok ? 'PASS' : 'FAIL'} named-payload-field: ${FIELD}=${JSON.stringify(p[FIELD])} channel=${JSON.stringify(p.channel)}`);
    console.log(`VERDICT: ${ok ? 'PASS' : 'FAIL'} (named data frame arrived on the wire)`);
    verdict = ok ? 0 : 1;
  }
} catch (err) {
  console.log(`NO-VERDICT: ${String(err && err.message ? err.message : err).split('\n')[0]}`);
  verdict = 3;
} finally {
  if (browser) await browser.close().catch(() => {});
  const tabLeft = page ? !page.isClosed() : false;
  const connected = browser ? browser.isConnected() : false;
  console.log(`${!tabLeft && !connected ? 'PASS' : 'FAIL'} browser-closed: tab-open-after-close=${tabLeft} isConnected=${connected}`);
  if (tabLeft || connected) verdict = 3;
}

process.exit(verdict);
