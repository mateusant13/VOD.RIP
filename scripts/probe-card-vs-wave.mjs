// CAN A CLICK WIN WHILE THE APP IS REFRESHING ITSELF?
//
// The falsifier measures the card on whatever the box happens to be doing. That
// is why the same YouTube-live arm answered `NO MEDIA` and 4 923 ms on a VOD
// click in one run (2026-11-07, three `/api/channel/*` requests from that page
// still outstanding at 10 469 / 12 624 / 30 001 ms) and 2 156 ms / 2 209 ms on a
// quiet box minutes later. A number without the box's own state is a stopwatch.
//
// This probe FORCES the condition, then measures the click inside it:
//   1. open the app with `__VODRIP_BG_LIMITS__ = { sync: <N> }` (the existing
//      measurement seam) so the startup wave runs at N in flight,
//   2. wait until at least `WAVE_MIN_INFLIGHT` `/api/channel/` requests are open,
//   3. press the URL card with the pinned URL and time the first frame,
//   4. repeat with `waveYield: false` — the pre-fix behaviour, where the wave
//      keeps launching tasks while the player is attaching.
//
// Both arms run in the SAME process, back to back, on the same server.
//
// Usage:
//   node scripts/probe-card-vs-wave.mjs "https://www.youtube.com/watch?v=..."
//   VODRIP_UI=http://localhost:5173/  VODRIP_WAVE_INFLIGHT=6  node ...
// Exit 0 when the yield arm renders inside the limit and the no-yield arm is
// slower than it (the difference is the thing being claimed), else 2.
import { chromium } from 'playwright';

const BASE = process.env.VODRIP_UI || 'http://localhost:5173/';
const URL_PIN = (process.argv[2] || process.env.VODRIP_URL_PIN || '').trim();
const LIMIT_MS = Number(process.env.VODRIP_PREVIEW_LIMIT_MS || 3000);
const WAVE_INFLIGHT = Number(process.env.VODRIP_WAVE_INFLIGHT || 6);
const WAVE_MIN_OPEN = Number(process.env.VODRIP_WAVE_MIN_OPEN || 4);
const WAVE_MIN_STARTED = Number(process.env.VODRIP_WAVE_MIN_STARTED || 0);
const WAVE_WAIT_MS = Number(process.env.VODRIP_WAVE_WAIT_MS || 45000);

if (!URL_PIN) {
  console.error('probe-card-vs-wave: pass a URL (or VODRIP_URL_PIN) — nothing to measure');
  process.exit(4);
}

const line = (k, msg) => console.log(`${k.padEnd(22)} ${msg}`);

async function armOnce(browser, { waveYield }) {
  const ctx = await browser.newContext({ viewport: { width: 1600, height: 950 } });
  await ctx.addInitScript(
    ({ sync, waveYield: wy }) => {
      try {
        localStorage.setItem('vodrip.onboardingDone', '1');
      } catch { /* storage disabled */ }
      window.__VODRIP_BG_LIMITS__ = { sync, waveYield: wy };
      window.__wave = { open: 0, max: 0, started: 0, done: 0 };
      window.__firstFrame = null;
      // `window.fetch` is an OWN property of window, not on a prototype: patching
      // `Window.prototype.fetch` (the first version of this probe) counted zero
      // requests while the wave was demonstrably running.
      const origFetch = window.fetch;
      if (typeof origFetch === 'function') {
        window.fetch = function (input, init) {
          const u = typeof input === 'string' ? input : input && input.url;
          if (!u || !/\/api\/channel\//.test(u)) return origFetch.call(this, input, init);
          const w = window.__wave;
          w.open += 1;
          w.started += 1;
          w.max = Math.max(w.max, w.open);
          const done = () => { w.open -= 1; w.done += 1; };
          return origFetch.call(this, input, init).then((r) => { done(); return r; }, (e) => { done(); throw e; });
        };
      }
      // In-page first-frame stamp: a HAVE_CURRENT_DATA <video> that is really
      // painted. Playwright polling would bill the harness to the app. The loop
      // must KEEP RUNNING (not return after stamping) because the press resets
      // `__firstFrame` to null — a ticker that had already exited would never
      // stamp the click's own frame.
      setInterval(() => {
        if (window.__firstFrame !== null) return;
        for (const v of document.querySelectorAll('video')) {
          if (v.readyState >= 2 && v.videoWidth > 0) {
            window.__firstFrame = performance.now();
            return;
          }
        }
      }, 40);
    },
    { sync: WAVE_INFLIGHT, waveYield },
  );
  const page = await ctx.newPage();
  await page.goto(BASE, { waitUntil: 'domcontentloaded' });

  // Wait for the wave to be genuinely in flight (not merely scheduled).
  const waveReady = await page
    .waitForFunction(
      ({ minOpen, minStarted }) => window.__wave && window.__wave.open >= minOpen && window.__wave.started >= minStarted,
      { minOpen: WAVE_MIN_OPEN, minStarted: WAVE_MIN_STARTED },
      { timeout: WAVE_WAIT_MS },
    )
    .then(() => true)
    .catch(() => false);
  const waveAt = await page.evaluate(() => ({ open: window.__wave.open, max: window.__wave.max, started: window.__wave.started }));

  const t0 = await page.evaluate(() => performance.now());
  // The card: the same selector the falsifier uses.
  const input = page.locator('input[placeholder*="LINK" i], input[placeholder*="VOD" i]').first();
  await input.fill(URL_PIN);
  // A <video> that became readable BEFORE the press is not this click's frame.
  // Without the reset, a preview the app opened on its own during the wave wait
  // makes the arm resolve instantly with a NEGATIVE ms, which passes `< limit`.
  await page.evaluate(() => {
    window.__pressAt = performance.now();
    window.__firstFrame = null;
  });
  await input.press('Enter');

  let ms = null;
  let why = '';
  try {
    await page.waitForFunction(() => window.__firstFrame !== null, null, { timeout: LIMIT_MS + 7000 });
    const at = await page.evaluate(() => window.__firstFrame);
    ms = Math.round(at - t0);
  } catch {
    ms = null;
    why = await page.evaluate(() => {
      const stage = document.querySelector('[data-testid="preview-stage"]') ? 'stage' : 'no-stage';
      const videos = document.querySelectorAll('video').length;
      const inputs = document.querySelectorAll('input').length;
      return `${stage} videos=${videos} inputs=${inputs}`;
    });
  }
  const waveMid = await page.evaluate(() => ({ open: window.__wave.open, max: window.__wave.max, started: window.__wave.started }));
  await ctx.close();
  return { ms, why, waveReady, waveAt, waveMid, waveYield };
}

const browser = await chromium.launch({ args: ['--autoplay-policy=no-user-gesture-required'] });
let code = 2;
try {
  const withYield = await armOnce(browser, { waveYield: true });
  const without = await armOnce(browser, { waveYield: false });
  for (const r of [withYield, without]) {
    const tag = r.waveYield ? 'yield' : 'no-yield';
    line(
      `card:${tag}`,
      r.ms === null
        ? `NO FRAME (${r.why}) | wave open=${r.waveMid.open} max=${r.waveMid.max} started=${r.waveMid.started}`
        : `${r.ms} ms | wave open=${r.waveMid.open} max=${r.waveMid.max} started=${r.waveMid.started} | in-flight-at-press=${r.waveAt.open}`,
    );
  }
  const ok =
    withYield.waveReady &&
    without.waveReady &&
    withYield.ms !== null &&
    withYield.ms < LIMIT_MS;
  const slowerWithout = without.ms === null || without.ms > withYield.ms;
  if (!withYield.waveReady || !without.waveReady) {
    line('verdict', 'INVALID (the wave was never forced in at least one arm — the comparison measured nothing)');
    code = 4;
  } else {
    line('verdict', ok ? (slowerWithout ? `PASS (yield ${withYield.ms} ms < limit, no-yield ${without.ms ?? 'NO FRAME'})` : `FAIL (yield ${withYield.ms} ms but no-yield was not slower: ${without.ms} ms)`) : 'FAIL (yield arm did not render inside the limit)');
    if (ok) code = 0;
  }
} finally {
  await browser.close();
}
process.exit(code);
