#!/usr/bin/env node
/**
 * WARM-INSTANT GATE — the owner's contract, as a gate.
 *
 * Owner requirement (2026-11-08): warm the LAST 8 VIDEOS of EVERY platform of a
 * channel — the first 5-8 seconds of each, on disk — so the click is INSTANT and
 * the cold remainder joins without a seam:
 *
 *   "Warm = for the LAST 8 VIDEOS of EACH PLATFORM of EACH CHANNEL, download the
 *    FIRST 5-8 SECONDS of each video. Those seconds play INSTANTLY; the rest of
 *    the video loads cold afterwards, after those 5-8 seconds. If joined
 *    correctly it is SMOOTH - the user does not feel it."
 *
 * WHAT IT ASSERTS (every arm, no averaging, no retries):
 *   1. backend warm status: GET /api/preview/warm/status?url=<row url> must
 *      answer {ready: true, seconds: >= 5};
 *   2. first frame: clicking the row's PREVIEW paints a decoded frame
 *      (`video.readyState >= 2 && currentTime > 0.05`) within 400 ms;
 *   3. seamless continuation: for 6 s after that frame there is ZERO stall —
 *      no `waiting` event and no `readyState < 3` run longer than 150 ms.
 *
 * NEGATIVE CONTROL: the 9th newest row per platform (outside the 8-video warm)
 * is measured too. It proves the gate can fail: a cold row must report
 * ready=false (or miss the 400 ms frame budget). Negative control ON by default.
 *
 * OUT-OF-CONTRACT: a row whose warm status carries `head_mode=upstream_unavailable`
 * (Twitch subscriber-only, Kick private, YouTube members-only) cannot be warm for
 * anybody without a paid credential, and production already stores that verdict
 * for 7 d (`services.preview.upstream`). Such an arm is printed with its reason and
 * excluded from the budgets — never counted as a pass. If EVERY arm is
 * out-of-contract the run is RED/exit 3, because then the contract was never
 * exercised (MEASURED 2026-11-11: one channel's 8/8 Twitch arms were all
 * subscriber-only, and the old gate scored them as product misses).
 *
 * It runs in an INVISIBLE browser of its own (scripts/lib/launchAppBrowser.mjs):
 * owner order 2026-11-08 — "tu vai testar ele EM BACKGROUND SEM EU VER".
 * Never `--cdp` into the owner's Chrome.
 *
 * Usage:
 *   node scripts/verify-warm-instant.mjs [--port 5173] [--channel ch_mrafykd6]
 *        [--per-platform 8] [--first-budget 400] [--min-seconds 5]
 *        [--stall-window 6000] [--stall-ready-ms 150]
 *        [--headed] [--no-control]
 *        [--phase]       attribution: per warm arm, print the browser's own
 *                        timeline — session create, master.m3u8 (count + last
 *                        retry), progressive stream.mp4, media playlist, first
 *                        segments, loadedmetadata, canplay, frame — plus the
 *                        warm-status probe immediately before/after the click
 *                        and an ATTRIB naming the most expensive phase.
 *                        Default off, so the plain gate stays readable.
 *        [--no-status]   diagnostic only: skip the status arm. The verdict can
 *                        NEVER be GREEN with it (the warm proof is missing).
 *
 * Exit: 0 GREEN (all arms pass) · 2 RED (an arm missed) · 3 instrument fault
 * (status route missing, channel/rows not reachable, URL capture failed) ·
 * 5 VOID — the box was too busy for the numbers to mean anything (see below).
 *
 * WHY 5 EXISTS (measured 2026-11-09 15:11-15:15): this gate printed 24/24 arms
 * missing with frame times of 3.7-10 s while a sibling audit lane was pulling
 * FLACs on the same box, and 3/24 with 303-360 ms thirty minutes earlier on a
 * quiet tree — same build, same channel, opposite verdicts. A latency budget
 * judged on a loaded machine is not a product statement, so the gate now MEASURES
 * the box before its first arm and refuses to publish a verdict above
 * `--quiet-ceiling` percent CPU (default 25 % of the whole box). `--allow-busy`
 * keeps the old behaviour for a deliberate loaded-box probe.
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { launchAppBrowser, dismissOverlays } from './lib/launchAppBrowser.mjs';
import { supervisorRestartsBetween } from './devall_resources.mjs';

const argv = process.argv.slice(2);
const arg = (name, dflt) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 && argv[i + 1] && !argv[i + 1].startsWith('--') ? argv[i + 1] : dflt;
};
const flag = (name) => argv.includes(`--${name}`);

const PORT = arg('port', '5173');
const CHANNEL = arg('channel', 'ch_mrafykd6');
const PER_PLATFORM = Number(arg('per-platform', '8'));
const FIRST_BUDGET = Number(arg('first-budget', '400'));
// REPEAT, THEN JUDGE THE MEDIAN. Measured 2026-11-09 on this box: the SAME
// build measured 774 ms and 1 133 ms on the SAME warm arm, and 619 -> 1 147 ms
// across two runs - the run-to-run spread is bigger than every lever that was
// left, so a single run can neither credit an improvement nor deny one. With
// `--reps N` each arm is clicked N times and the budget is judged on the
// MEDIAN, with every sample printed beside it.
const REPS = Math.max(1, Number(arg('reps', '1')));
const MIN_SECONDS = Number(arg('min-seconds', '5'));
// Ceiling on how long this gate may keep one invisible Chromium decoding video
// on the owner's box. 0 disables it. Default 300 s: a full-width run needs
// ~253 s, so the default never cuts a run that fits, and it stops one that
// would grow without bound (more rows, slower arms) from becoming the stutter.
const MAX_WALL_SEC = Math.max(0, Number(arg('max-wall', '300')));
const STALL_WINDOW = Number(arg('stall-window', '6000'));
const STALL_READY_MS = Number(arg('stall-ready-ms', '150'));
const HEADED = flag('headed');
const NO_STATUS = flag('no-status');
const PHASE = flag('phase');
const CONTROL = !flag('no-control');
const ALLOW_BUSY = flag('allow-busy');
const QUIET_CEILING = Number(arg('quiet-ceiling', '25'));

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SUPERVISOR_LOG =
  process.env.VODRIP_SUPERVISOR_LOG
  || path.resolve(REPO_ROOT, 'tmp', 'vodrip-devall-supervisor.log');
const RUN_STARTED_AT = Date.now();
const BASE = `http://localhost:${PORT}`;
const log = (m) => console.log(new Date().toISOString().slice(11, 23) + ' ' + m);

let instrumentFault = false;
const fault = (m) => { instrumentFault = true; log(`INSTRUMENT: ${m}`); };

async function fetchWarmStatus(url) {
  const res = await fetch(`${BASE}/api/preview/warm/status?url=${encodeURIComponent(url)}`, {
    signal: AbortSignal.timeout(15000),
  });
  if (res.status === 404) return { missing: true, code: 404, url };
  if (!res.ok) return { code: res.status, error: `HTTP ${res.status}` };
  let body;
  try { body = await res.json(); } catch { return { code: res.status, error: 'non-JSON body' }; }
  return { code: res.status, body };
}

/** Click PREVIEW on one row and measure first frame + 6 s of stalls. */
async function measureArm(row, withPhase) {
  const previewBtn = row.locator('button', { hasText: /preview/i }).first();
  await row.scrollIntoViewIfNeeded({ timeout: 10000 }).catch(() => {});
  // Mark every popup that already exists (the arm's target is the NEW one) and
  // stamp the clock immediately before the click — scroll time is not a click.
  await page.evaluate(() => {
    for (const el of document.querySelectorAll('[role="application"]')) {
      el.setAttribute('data-warm-gate-old', '1');
    }
    // WHAT THE CLICK QUEUES BEHIND. The phase dump already shows the click's
    // own request waiting 240-3 996 ms between `startTime` and `requestStart`
    // (browser queue) while the server answered in 29-159 ms — but it never
    // said WHAT held the six connection slots. Sampled here, before the click,
    // from two sources that need no extra dependency: `document.images` with
    // `complete === false` (the panel's lazy thumbnails) and the fetch/XHR
    // counters patched by `installPhaseListeners`.
    const imgs = [...document.images];
    const pending = imgs.filter((i) => !i.complete);
    const net = window.__warmGateNet || { fetch: 0, xhr: 0, inflight: new Map(), recent: [] };
    const now = performance.now();
    const held = [...(net.inflight || new Map()).values()]
      .map((r) => ({ kind: r.kind, url: r.url, ageMs: Math.round(now - r.t0) }))
      .sort((a, b) => b.ageMs - a.ageMs);
    window.__warmGateInflight = {
      imgs: imgs.length,
      pendingImgs: pending.length,
      fetch: net.fetch,
      xhr: net.xhr,
      // The requests already running when the click landed, oldest first: this
      // is what the click queues behind, by name.
      held: held.slice(0, 8),
      heldCount: held.length,
      sample: pending.slice(0, 3).map((i) => (i.currentSrc || i.src || '').slice(-48)),
    };
    window.__warmGateStart = performance.now();
    window.__warmGatePhase = { events: {}, rvfc: null, rvfcQueued: false, posterSeen: null, posterPainted: null };
  });
  await previewBtn.click({ timeout: 20000 });
  const firstFrame = await page.evaluate(async ({ deadlineMs, withPhase }) => {
    const t0 = window.__warmGateStart;
    const end = performance.now() + deadlineMs;
    while (performance.now() < end) {
      const pops = [...document.querySelectorAll('[role="application"]')]
        .filter((p) => !p.hasAttribute('data-warm-gate-old'));
      const pop = pops[pops.length - 1];
      // The SESSION element, never the instant-preview overlay (see the
      // `isInstantOverlay` note in installPhaseListeners): the budget is about
      // the stream the click asked for, and the overlay is a local file whose
      // 100-200 ms paint would make every arm look green for the wrong reason.
      const vids = pop ? [...pop.querySelectorAll('video')] : [];
      const isOverlay = (v) => (v.getAttribute('src') || '').includes('/api/previews/');
      const v = vids.find((x) => !isOverlay(x)) || null;
      const overlay = vids.find(isOverlay) || null;
      if (overlay && window.__warmGatePhase && window.__warmGatePhase.overlayFrame == null
        && overlay.readyState >= 2 && overlay.currentTime > 0.05) {
        window.__warmGatePhase.overlayFrame = Math.round(performance.now() - window.__warmGateStart);
      }
      // THE POSTER IS THE OWNER'S "INSTANT". A click that paints the row's
      // thumbnail at once and plays 300-1200 ms later feels immediate; without
      // this the number only said when media started, never when the surface
      // stopped being empty. Recorded as attribute-seen and image-decoded.
      if (v && window.__warmGatePhase && !window.__warmGatePhase.posterSeen) {
        const posterSrc = v.getAttribute('poster');
        window.__warmGatePhase.posterSeen = posterSrc ? Math.round(performance.now() - window.__warmGateStart) : -1;
        if (posterSrc) {
          const img = new Image();
          img.onload = () => {
            window.__warmGatePhase.posterPainted = Math.round(performance.now() - window.__warmGateStart);
          };
          img.src = posterSrc;
        }
      }
      if (v && window.__warmGatePhase && !window.__warmGatePhase.rvfcQueued
        && typeof v.requestVideoFrameCallback === 'function') {
        window.__warmGatePhase.rvfcQueued = true;
        v.requestVideoFrameCallback(() => {
          window.__warmGatePhase.rvfc = Math.round(performance.now() - window.__warmGateStart);
        });
      }
      if (v && v.readyState >= 2 && v.currentTime > 0.05) {
        return Math.round(performance.now() - t0);
      }
      await new Promise((r) => setTimeout(r, 20));
    }
    return null;
  }, { deadlineMs: 20000, withPhase });

  if (firstFrame === null) {
    const phase = withPhase ? await collectPhase() : null;
    await closeNewestPopup();
    return { firstFrame: null, stalls: null, note: 'no first frame in 20 s', phase };
  }

  const stalls = await page.evaluate(async ({ windowMs, readyMs }) => {
    const pops = [...document.querySelectorAll('[role="application"]')]
      .filter((p) => !p.hasAttribute('data-warm-gate-old'));
    const pop = pops[pops.length - 1];
    const vids = pop ? [...pop.querySelectorAll('video')] : [];
    const v = vids.find((x) => !(x.getAttribute('src') || '').includes('/api/previews/')) || null;
    if (!v) return { error: 'video vanished after the first frame' };
    let waiting = 0;
    v.addEventListener('waiting', () => { waiting += 1; });
    let lowSince = null;
    let sustained = 0;
    let worstLow = 0;
    const t0 = performance.now();
    while (performance.now() - t0 < windowMs) {
      if (v.readyState < 3) {
        if (lowSince === null) lowSince = performance.now();
      } else if (lowSince !== null) {
        const d = performance.now() - lowSince;
        if (d > readyMs) sustained += 1;
        if (d > worstLow) worstLow = d;
        lowSince = null;
      }
      await new Promise((r) => setTimeout(r, 40));
    }
    if (lowSince !== null) {
      const d = performance.now() - lowSince;
      if (d > readyMs) sustained += 1;
      if (d > worstLow) worstLow = d;
    }
    return {
      waiting,
      sustained,
      total: waiting + sustained,
      worstLow: Math.round(worstLow),
      readyState: v.readyState,
      currentTime: Number(v.currentTime.toFixed(2)),
    };
  }, { windowMs: STALL_WINDOW, readyMs: STALL_READY_MS });

  const phase = withPhase ? await collectPhase() : null;
  // THE PAINTED FRAME IS THE OWNER'S NUMBER. `firstFrame` above is a poll:
  // `readyState>=2 && currentTime>0.05` sampled every 20 ms, so it carries up
  // to 20 ms of quantisation plus the ~50 ms of media that must play before
  // currentTime crosses 0.05 — measured 60-70 ms of instrument on every arm
  // (inspection, 2026-11-09). `requestVideoFrameCallback` fires when the
  // compositor presents a frame, which is the thing the owner sees, so the
  // verdict uses it whenever the element offers it and falls back to the poll.
  const painted = await page.evaluate(() => {
    const p = window.__warmGatePhase || null;
    return p && typeof p.rvfc === 'number' ? p.rvfc : null;
  }).catch(() => null);
  await closeNewestPopup();
  return { firstFrame, painted, stalls, phase };
}

/**
 * PHASE SPLIT — where the time between "segment on disk" and "decoded frame"
 * goes, from the browser's own timers. No new dependency: `performance.now()`
 * is the click, `performance.getEntriesByType('resource')` is every request the
 * player made after it, and the capture-phase media-event listeners are the
 * element's own milestones.
 *
 * `cache` in the dump: `transferSize === 0 && encodedBodySize > 0` means the
 * body came out of the BROWSER's cache. A body the BACKEND served from its disk
 * cache is still a normal HTTP transfer to the browser, so it shows `net` with
 * full byte counts and a SMALL duration — that is why the status probe
 * before/after is printed next to it.
 */
async function collectPhase() {
  return page.evaluate(() => {
    const t0 = window.__warmGateStart;
    const source = (window.__warmGateResources && window.__warmGateResources.length)
      ? window.__warmGateResources
      : performance.getEntriesByType('resource');
    const entries = source
      .filter((e) => e.startTime >= t0 - 1)
      .sort((a, b) => a.startTime - b.startTime);
    // WHERE THE REQUEST TIME WENT. `dur` alone cannot separate "the browser
    // queued it" from "the server took it": on 2026-11-09 one warm kick arm
    // showed `session 10027ms@108ms` and neither the resolve (16-31 ms measured
    // against the same server) nor a proxy hop (45 ms through Vite) can produce
    // that. `q` is time before the request left the browser (connection slot,
    // cache check), `ttfb` is the server's own time to first byte, `xfer` is the
    // body. Same-origin entries expose all three.
    const span = (from, to) => (from > 0 && to >= from ? Math.round(to - from) : null);
    const dump = (e) => ({
      start: Math.round(e.startTime - t0),
      dur: Math.round(e.duration),
      q: span(e.startTime, e.requestStart),
      ttfb: span(e.requestStart, e.responseStart),
      xfer: span(e.responseStart, e.responseEnd),
      status: e.responseStatus ?? null,
      transferSize: e.transferSize ?? null,
      encodedBodySize: e.encodedBodySize ?? null,
      name: (e.name.split('/').pop() || e.name).slice(0, 46),
    });
    // THE CLICK PAYS ONE SESSION REQUEST, AND IT MAY BE EITHER LANE: the disk
    // lane's `GET /api/preview/warm/status?...&session=1`, or the unchanged
    // `POST /api/preview/session` when the row has no servable warm. Matching
    // only the POST made the disk lane invisible in the row line (measured
    // 2026-11-09: the cell read `session —` while the click had paid a GET).
    const isSession = (e) => e.name.includes('/api/preview/session')
      || e.name.includes('/api/preview/warm/status');
    const isProg = (e) => !isSession(e) && /\/stream\.mp4(\?|$)/.test(e.name);
    const isMaster = (e) => !isSession(e) && !isProg(e) && e.name.includes('/master.m3u8');
    const isPlaylist = (e) => !isSession(e) && !isProg(e) && !isMaster(e)
      && (e.name.includes('window-playlist') || e.name.toLowerCase().includes('m3u8') || e.name.includes('playlist'));
    const isSegment = (e) => !isSession(e) && !isProg(e) && !isMaster(e) && !isPlaylist(e) && e.name.includes('/resource');
    const sessions = entries.filter(isSession);
    const progs = entries.filter(isProg);
    const masters = entries.filter(isMaster);
    const playlists = entries.filter(isPlaylist);
    const segments = entries.filter(isSegment);
    const events = {};
    for (const [k, v] of Object.entries(window.__warmGatePhase.events || {})) {
      events[k] = Math.round(v);
    }
    return {
      poster: {
        seen: window.__warmGatePhase.posterSeen,
        painted: window.__warmGatePhase.posterPainted,
      },
      session: sessions.length ? dump(sessions[0]) : null,
      prog: progs.length ? dump(progs[0]) : null,
      master: masters.length ? dump(masters[0]) : null,
      masterCount: masters.length,
      masterLast: masters.length
        ? Math.round(Math.max(...masters.map((e) => e.startTime - t0 + e.duration)))
        : null,
      media: playlists.length ? dump(playlists[0]) : null,
      segments: segments.slice(0, 3).map(dump),
      events,
      rvfc: window.__warmGatePhase.rvfc,
      overlay: window.__warmGatePhase.overlayFrame ?? null,
      resourceCount: entries.length,
      inflight: window.__warmGateInflight || null,
      // WHICH SOURCE IS THE PLAYER ACTUALLY BOUND TO? Measured 2026-11-12 on a
      // clip row: ten 409s on the master and `prog —`, and nothing in the dump
      // said whether the player had switched to `stream.mp4` and failed, or had
      // never switched at all. These three fields answer that in one run.
      // THE 3.2 s GAP, AS THE BROWSER SAW IT. On a clip row the session resolves
      // at ~0.5 s (probe) and the first media request lands at 3.6 s; only the
      // resource timeline can say what occupied the middle.
      timeline: entries.slice(0, 34).map((e) => `${(e.name.split('/').pop() || '').slice(0, 26)}@${Math.round(e.startTime - t0)}`),
      dom: (() => {
        const vids = [...document.querySelectorAll('video')].map((v) => ({
          src: String(v.currentSrc || v.src || '').split('/').slice(-2).join('/').slice(0, 46),
          rs: v.readyState,
          t: Math.round(v.currentTime * 10) / 10,
          paused: v.paused,
          err: v.error ? `${v.error.code}` : null,
        }));
        const err = document.querySelector('[class*="text-rose"], [class*="text-red"]');
        return {
          videos: vids.slice(0, 3),
          videoCount: vids.length,
          panelText: err ? String(err.textContent || '').trim().slice(0, 60) : null,
        };
      })(),
    };
  });
}

/** One `name 120ms@+80ms[status,cache,tx,ebs]` cell for the phase line. */
function phaseCell(part) {
  if (!part) return '—';
  const cache = part.transferSize === 0 && part.encodedBodySize > 0
    ? 'cache'
    : (part.transferSize === 0 && part.encodedBodySize === 0 ? 'opaque' : 'net');
  return `${part.dur}ms@${part.start}ms[q=${part.q ?? '?'},ttfb=${part.ttfb ?? '?'},s=${part.status ?? '?'},${cache},tx=${part.transferSize ?? '?'},ebs=${part.encodedBodySize ?? '?'},${part.name ?? '?'}]`;
}

const msOrDash = (v) => (v == null ? '—' : `${v}ms`);

/**
 * The one phase that cost the most, named with its number — or '' when the
 * warm status was not `ready` before the click (then the cost is the missing
 * warm, not a phase) or when no phase crossed the 200 ms bar.
 *
 * Shared by the per-arm verdict and the detailed row line so the two can never
 * disagree about WHY an arm was slow.
 */
function attribFor(measured, before) {
  const ph = measured?.phase;
  if (!ph || before?.body?.ready !== true) return '';
  const masterCount = ph.masterCount ?? 0;
  const masterSpan = masterCount > 1 ? (ph.masterLast ?? 0) - (ph.master?.start ?? 0) : 0;
  const lane = ph.session?.name?.startsWith('session') ? 'session-create' : 'session-get';
  const phases = [
    [lane, ph.session?.dur ?? 0],
    ['master-retries', masterSpan],
    ['playlist-network', Math.max(ph.master?.dur ?? 0, ph.media?.dur ?? 0)],
  ].sort((a, b) => b[1] - a[1]);
  if (phases[0][1] < 200) return '';
  return ` ATTRIB: ${phases[0][0]}(${phases[0][1]}ms)-despite-ready`;
}

const statusBrief = (s) => (s == null ? '—'
  : s.missing ? 'route-missing'
    : s.error ? `error(${s.error})`
      : `r=${s.body?.ready} s=${s.body?.seconds}`);

/**
 * Media events do not bubble, but they still traverse the capture phase, so a
 * capture listener on `document` sees them on the popup's <video>. Installed
 * once; each arm resets the per-arm record just before its click.
 */
async function installPhaseListeners() {
  await page.evaluate(() => {
    if (window.__warmGatePhaseListeners) return;
    window.__warmGatePhaseListeners = true;
    // The default resource buffer (250) fills up long before the click in this
    // app (channel load + hundreds of thumbnails), and then every NEW entry is
    // dropped — the split would print "master —" for a player that clearly
    // fetched one. Grow the buffer and drain it through an observer.
    performance.setResourceTimingBufferSize(5000);
    window.__warmGateResources = [];
    try {
      new PerformanceObserver((list) => {
        for (const e of list.getEntries()) window.__warmGateResources.push(e);
      }).observe({ type: 'resource', buffered: true });
    } catch {
      /* older engine: collectPhase falls back to getEntriesByType */
    }
    // IN-FLIGHT COUNTERS. Resource timing only publishes an entry when the
    // request FINISHES, so the pending ones are invisible there — and the click
    // is queued behind exactly those. `<img>` is read straight from the DOM
    // (`complete`), fetch/XHR from these wrappers (the app's own calls and
    // hls.js's segment loads both go through them).
    // WHO holds the slots, not just how many. A bare counter says "18 fetches
    // in flight" and leaves the fix to a guess; every request is tracked from
    // its start so the click-time dump can name the ones that were already
    // running when the click landed.
    window.__warmGateNet = { fetch: 0, xhr: 0, inflight: new Map(), recent: [], seq: 0 };
    const net = window.__warmGateNet;
    const track = (kind, url) => {
      const id = (net.seq += 1);
      const rec = { kind, url: String(url || '?').slice(-70), t0: performance.now() };
      net.inflight.set(id, rec);
      return () => {
        if (!net.inflight.has(id)) return;
        rec.ms = Math.round(performance.now() - rec.t0);
        net.inflight.delete(id);
        net.recent.push(rec);
        if (net.recent.length > 40) net.recent.shift();
      };
    };
    const rawFetch = window.fetch;
    window.fetch = function (...args) {
      const a0 = args[0];
      const url = typeof a0 === 'string' ? a0 : (a0 && a0.url) || '?';
      net.fetch += 1;
      const done = track('fetch', url);
      const finish = () => { net.fetch -= 1; done(); };
      try {
        return rawFetch.apply(this, args).finally(finish);
      } catch (err) {
        finish();
        throw err;
      }
    };
    const rawSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.send = function (...args) {
      net.xhr += 1;
      const doneTrack = track('xhr', this.__warmGateUrl || 'xhr');
      let settled = false;
      const done = () => {
        if (settled) return;
        settled = true;
        net.xhr -= 1;
        doneTrack();
      };
      this.addEventListener('loadend', done, { once: true });
      try {
        return rawSend.apply(this, args);
      } catch (err) {
        done();
        throw err;
      }
    };
    const rawOpen = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function (method, url, ...rest) {
      try { this.__warmGateUrl = url; } catch { /* frozen object */ }
      return rawOpen.call(this, method, url, ...rest);
    };
    // THE POPUP HAS TWO <video> ELEMENTS. The main one plays the session; the
    // instant-preview overlay plays a LOCAL 8 s clip while the session boots.
    // The listener used to record the FIRST event of each name from EITHER, so
    // `loadedmetadata`/`canplay` were the overlay's on every arm where the row
    // has a local clip (measured 2026-11-09: Twitch row 4 reported meta=276ms
    // while its master response only STARTED at 456ms — impossible for the
    // session element). The overlay is the one whose `src` is an app preview
    // path; hls.js drives the session element through MSE (blob:/empty src).
    const isInstantOverlay = (v) => {
      const src = v.getAttribute('src') || '';
      return src.includes('/api/previews/');
    };
    window.__warmGateIsInstantOverlay = isInstantOverlay;
    for (const ev of ['loadedmetadata', 'loadeddata', 'canplay', 'playing']) {
      document.addEventListener(ev, (e) => {
        const v = e.target;
        if (!v || v.tagName !== 'VIDEO' || !window.__warmGatePhase) return;
        if (isInstantOverlay(v)) return;
        const pop = v.closest ? v.closest('[role="application"]') : null;
        if (pop && pop.hasAttribute('data-warm-gate-old')) return;
        if (window.__warmGatePhase.events[ev] == null) {
          window.__warmGatePhase.events[ev] = performance.now() - window.__warmGateStart;
        }
      }, true);
    }
  });
}

/** Dismiss the popup this arm opened (title is i18n: en/pt/es). */
async function closeNewestPopup() {
  const closed = await page.evaluate(() => {
    const pops = [...document.querySelectorAll('[role="application"]')]
      .filter((p) => !p.hasAttribute('data-warm-gate-old'));
    const pop = pops[pops.length - 1];
    if (!pop) return true;
    const re = /close player|fechar player|cerrar reproductor/i;
    const btn = [...pop.querySelectorAll('button')].find(
      (b) => re.test(b.getAttribute('title') || '') || re.test(b.getAttribute('aria-label') || ''),
    );
    if (btn) { btn.click(); return true; }
    return false;
  });
  if (!closed) fault('could not close the preview popup (no "Close player" button found)');
  await page.waitForTimeout(250);
}

/** Capture every URL the app hands to window.open. A dev-server reload wipes
 * the page context, so `openChannel()` re-applies this before re-enumerating. */
async function installOpenPatch() {
  await page.evaluate(() => {
    if (window.__warmGateOpenPatched) return;
    window.__warmGateOpenPatched = true;
    window.__warmGateOpened = [];
    window.open = function (u) {
      try { window.__warmGateOpened.push(String(u)); } catch { /* noop */ }
      return null;
    };
  });
}

/**
 * CANAIS -> channel, with every platform chip ON and the recent window lifted
 * so the 8th row (and the 9th control) exist. Called once at start, and again
 * if the Vite dev server reloads the page mid-run (agents edit src/ while this
 * five-minute gate runs; an HMR reload must cost one arm, not the whole run).
 */
async function openChannel() {
  await dismissOverlays(page);
  await installOpenPatch();
  if (PHASE) await installPhaseListeners();

  // MEASURED 2026-11-10 02:08Z: at 97.5 % box busy the SPA had not painted the
  // CANAIS button within the fixed 25 s click timeout, Playwright threw, and the
  // run ended `VERDICT: RED` - a product verdict manufactured by the box load.
  // The timeout now SCALES with the measured load and the step retries once, so
  // a slow first paint costs seconds, never the run; when it still cannot paint,
  // the abort says INSTRUMENT-UI and not RED.
  const loadScale = Math.max(1, Math.min(6, boxBusy / 25));
  const openTimeout = Math.round(25000 * loadScale);
  let opened = false;
  for (let attempt = 1; attempt <= 2 && !opened; attempt++) {
    try {
      const tab = page.locator('button', { hasText: /CANAIS/i }).first();
      await tab.waitFor({ state: 'visible', timeout: openTimeout });
      await tab.click({ timeout: openTimeout });
      opened = true;
    } catch (err) {
      log(`CANAIS not paintable (attempt ${attempt} of 2, timeout ${openTimeout} ms at ${boxBusy.toFixed(1)}% busy): ${String(err).split('\n')[0]}`);
      if (attempt === 1) await page.waitForTimeout(5000);
    }
  }
  if (!opened) throw new Error('INSTRUMENT-UI: the CANAIS tab never painted (SPA too slow at this load) — no product verdict is possible from this run');
  await page.waitForTimeout(1500);
  // The channel is addressed by its SAVED id (`data-channel-id={ch.id}`), which
  // is not the slug a person types: measured 2026-11-10, `--channel xqc` timed
  // out on `[data-channel-id="xqc"]` while the saved row is `idx_xqc`, and the
  // run ended `VERDICT: VOID (instrument)` — a gate that cannot find its own
  // subject is not measuring the product. Try the id, then a display-name match.
  const byId = page.locator(`[data-channel-row][data-channel-id="${CHANNEL}"] >> div[role=button]`).first();
  let channelRow = byId;
  try {
    await byId.waitFor({ state: 'attached', timeout: 5000 });
  } catch {
    // EXACT display name, never `hasText`: that is a case-insensitive
    // SUBSTRING match over the row's whole text, so `--channel xqc` also matches
    // a row whose name merely contains it and the gate then measures a channel
    // it never named (review finding 6, 2026-11-10). The row's own label is
    // compared through the DOM, and a miss is the instrument's own failure.
    const index = await page.evaluate((want) => {
      const rowsEl = [...document.querySelectorAll('[data-channel-row]')];
      const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
      const i = rowsEl.findIndex((el) => {
        const label = el.querySelector('[data-channel-name]')
          ?? [...el.querySelectorAll('*')].find((n) => norm(n.textContent) === norm(want))
          ?? null;
        return label != null && norm(label.textContent) === norm(want);
      });
      return i;
    }, CHANNEL);
    if (index < 0) {
      throw new Error(`INSTRUMENT-UI: no channel row named exactly "${CHANNEL}" (id lookup failed too) — the gate will not measure a different channel`);
    }
    channelRow = page.locator('[data-channel-row]').nth(index).locator('div[role=button]').first();
    await channelRow.waitFor({ state: 'attached', timeout: 10000 });
    log(`channel id "${CHANNEL}" not on the grid; matched by EXACT display name (row ${index})`);
  }
  await channelRow.scrollIntoViewIfNeeded({ timeout: 15000 });
  await channelRow.click({ timeout: 15000 });

  const rows = page.locator('[data-vod-row]');
  for (let i = 0; i < 90; i++) {
    if ((await rows.count()) > 0) break;
    await page.waitForTimeout(400);
  }

  // The owner's contract is EVERY platform of the channel, but the app can have
  // a platform filter OFF (the live settings have Kick off). Turn the missing
  // platform chips ON in this throwaway browser only — the settings write is
  // blocked by the caller, so nothing reaches the owner's saved config.
  for (let pass = 0; pass < 2; pass++) {
    for (const p of ['Kick', 'Twitch', 'YouTube']) {
      const chip = page.locator('div[role="button"]:has(input.vod-cb-sm)')
        .filter({ hasText: new RegExp(`^${p}`, 'i') }).first();
      if ((await chip.count()) === 0) continue;
      const checked = await chip.locator('input.vod-cb-sm').isChecked().catch(() => null);
      if (checked === false) {
        await chip.click({ timeout: 5000 }).catch(() => {});
        await page.waitForTimeout(1200);
      }
    }
  }

  // The panel shows only a "recent" window per platform (measured on
  // ch_mrafykd6: Twitch rendered 5 rows), but the owner's warm covers the
  // newest EIGHT of each platform. "+N more" lifts the recent window and
  // renders up to the cached list, so the 8th (and the 9th control) exist.
  const countPlatforms = async () => rows.evaluateAll((els) => {
    const m = {};
    for (const el of els) {
      const p = el.getAttribute('data-vod-platform') || '';
      if (p) m[p] = (m[p] ?? 0) + 1;
    }
    return m;
  });

  // THE EARLY BREAK WAS THE DEFECT. A per-platform predicate only looks at
  // platforms that ALREADY rendered, so with `counts = {twitch: 10}` it was
  // satisfied and the loop stopped before the window had been lifted far enough
  // to reveal the channel's OTHER platforms — measured 2026-11-10:
  // `platforms: twitch=10` on a channel whose saved rows are 16 Twitch + 16
  // Kick, so every Kick arm went unmeasured and the gate reported a
  // twitch-only contract. It now keeps lifting until there is nothing left to
  // lift, or all three platforms render. Exposed as a function because the
  // panel can COLLAPSE again between the lift and the read (a settings refresh
  // resets the visible window), and the re-lift is this same operation.
  const liftRowWindow = async () => {
    const need = PER_PLATFORM + (CONTROL ? 1 : 0);
    for (let i = 0; i < 6; i++) {
      const counts = await countPlatforms();
      const more = page.locator('button', { hasText: /^\+\d+\s*more$/i }).first();
      if ((await more.count()) === 0) break;
      const present = Object.keys(counts);
      if (present.length >= 3 && present.every((p) => counts[p] >= need)) break;
      await more.click({ timeout: 8000 }).catch(() => {});
      await page.waitForTimeout(1600);
    }
  };
  await liftRowWindow();
  const total = await rows.count();
  // A row with no `data-vod-platform` is invisible to every arm: it cannot be
  // enumerated, so it is silently outside the contract. Say so HERE instead of
  // reporting a smaller platform list as if that were the channel's shape
  // (measured 2026-11-10: 16 rows rendered, `platforms: twitch=10`, and the
  // missing six were the channel's Kick rows, so the gate called it GREEN while
  // one half of the owner's contract had never been looked at).
  const untagged = await rows.evaluateAll((els) => els
    .filter((el) => !(el.getAttribute('data-vod-platform') || '').trim())
    .map((el) => (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60)));
  log(`channel ${CHANNEL}: ${total} PREVIEW row(s) rendered` + (untagged.length
    ? ` — ${untagged.length} WITHOUT data-vod-platform (unmeasurable: ${JSON.stringify(untagged.slice(0, 3))})`
    : ''));
  if (total === 0) throw new Error(`no [data-vod-row] rows for ${CHANNEL} — channel not loaded`);

  // Wait for the list to settle: the expansion above can leave a silent
  // refreshChannel fetch in flight that merges a new payload into the panel
  // (measured: 268 rows, then the merge shrank it mid-enumeration).
  let last = -1;
  let stable = 0;
  for (let i = 0; i < 30 && stable < 2; i++) {
    const c = await rows.count();
    stable = c === last ? stable + 1 : 0;
    last = c;
    await page.waitForTimeout(500);
  }
  return { total: last, liftRowWindow };
}

// ── box load: a latency verdict on a loaded machine is not a verdict ───────
// Busy% over a 1 s window from the kernel's own per-core tick counters. It is
// the cheapest honest number available to Node on Windows (os.loadavg() is
// [0,0,0] there) and it needs no dependency. Printed for EVERY run so a pasted
// log carries what the box was doing, and it decides VOID (exit 5) unless
// `--allow-busy` says the load is the subject of the run.
function cpuBusyPercent(windowMs = 1000) {
  const snap = () => os.cpus().reduce((acc, c) => {
    const t = Object.values(c.times).reduce((a, b) => a + b, 0);
    return { idle: acc.idle + c.times.idle, total: acc.total + t };
  }, { idle: 0, total: 0 });
  const a = snap();
  return new Promise((resolve) => setTimeout(() => {
    const b = snap();
    const dTotal = b.total - a.total;
    const dIdle = b.idle - a.idle;
    resolve(dTotal > 0 ? Math.max(0, Math.min(100, (1 - dIdle / dTotal) * 100)) : 0);
  }, windowMs));
}

const boxBusy = await cpuBusyPercent(1000);
log(`box load: ${boxBusy.toFixed(1)}% CPU busy over 1 s (${os.cpus().length} cores; quiet ceiling ${QUIET_CEILING}%${ALLOW_BUSY ? ', --allow-busy: not enforced' : ''})`);
const boxTooBusy = !ALLOW_BUSY && boxBusy > QUIET_CEILING;
if (boxTooBusy) {
  log('VOID: the box is above the quiet ceiling — frame times measured now would name the neighbour, not the product');
  log('VOID: rerun when the box is idle, or pass --allow-busy to measure a deliberately loaded box');
  console.log('VERDICT: VOID-BUSY');
  process.exit(5);
}

// ── browser: invisible, our own ────────────────────────────────────────────
const { browser, page } = await launchAppBrowser({ headed: HEADED, port: PORT });
// `--console` pipes the APP's own console into this log. Without it a row that
// answers 409 on its master for 19 s reports "no frame in 20 s" and not one word
// about why; with it the player's own `hls_fatal` / session lines are the
// evidence, in the order the app printed them.
if (flag('console')) {
  page.on('console', (m) => {
    const text = m.text().replace(/\s+/g, ' ').slice(0, 220);
    if (text) log(`CONSOLE[${m.type()}] ${text}`);
  });
  page.on('pageerror', (e) => log(`PAGEERROR ${String(e).slice(0, 220)}`));
}
let exitCode = 3;
try {
  // The app auto-POSTs platform toggles to /api/settings 800 ms after a change.
  // This gate must never rewrite the OWNER's persisted settings, so every
  // settings WRITE is blocked in this throwaway browser (reads still work).
  //
  // READS ARE REWRITTEN IN FLIGHT, never on disk: the owner's saved platform
  // filters decide which rows exist in the grid, and he keeps Kick OFF. Clicking
  // the chip was not enough — measured 2026-11-10, the run rendered
  // `platforms: twitch=12` and every Kick arm went unmeasured, because the app
  // re-reads settings mid-run and flips the chip back (the note at :810). So the
  // three channel_*_enabled flags are forced TRUE in the response body only:
  // nothing is POSTed, the server never sees a write, and the owner's file is
  // untouched. If the read cannot be intercepted the gate proceeds unchanged.
  await page.route('**/api/settings', async (route) => {
    const req = route.request();
    if (req.method() !== 'GET') {
      await route.abort();
      return;
    }
    try {
      const resp = await route.fetch({ timeout: 30000 });
      const body = await resp.json();
      let flipped = 0;
      for (const key of ['channel_kick_enabled', 'channel_twitch_enabled', 'channel_youtube_enabled']) {
        if (key in body && body[key] !== true) {
          body[key] = true;
          flipped += 1;
        }
      }
      if (flipped) log(`settings read rewritten for this browser only: ${flipped} platform filter(s) forced ON`);
      await route.fulfill({
        response: resp,
        body: JSON.stringify(body),
        headers: { ...resp.headers(), 'content-type': 'application/json' },
      });
    } catch {
      await route.continue();
    }
  });

  // THE ROUTE MUST BE ARMED BEFORE THE APP'S OWN SETTINGS READ. The launcher's
  // `goto` already fires it, so the first read escapes any later route (measured
  // 2026-11-10: the rewrite logged `1 platform filter(s) forced ON` but the grid
  // had rendered from the un-rewritten read and still showed `twitch=10`). One
  // reload puts every settings read behind the route.
  await page.reload({ waitUntil: 'commit', timeout: 40000 });
  await page.waitForTimeout(9000);

  const opened = await openChannel();
  let channelRows = opened.total;
  const liftRowWindow = opened.liftRowWindow;

  // ── enumerate: newest PER_PLATFORM per platform + one control ─────────────
  // ONE in-page pass: every URL is read from the app itself (window.open is
  // overridden), so no filter/URL logic is re-implemented here, and a DOM
  // re-render can never invalidate a half-finished Playwright loop.
  const CONTROL_DEPTH = 8;
  const enumerateArms = () => page.evaluate(async ({ perPlatform, CONTROL_DEPTH }) => {
    // LIFT THE WINDOW IN THE SAME TASK AS THE READ. The panel resets its
    // visible window (10 rows) on a settings refresh, and a refresh landing
    // between a lift and a separate enumerate is what produced `16 PREVIEW
    // row(s)` followed milliseconds later by `platforms: twitch=10` with
    // nothing recorded as skipped (measured 2026-11-10). Clicking "+N more" and
    // reading the rows inside ONE evaluate keeps the read inside the same task
    // chain, so the six Kick rows cannot vanish between the two.
    for (let i = 0; i < 6; i++) {
      const more = [...document.querySelectorAll('button')]
        .find((b) => /^\+\d+\s*more$/i.test((b.textContent || '').trim()));
      if (!more) break;
      more.click();
      await new Promise((r) => setTimeout(r, 350));
    }
    const out = [];
    const counts = {};
    // A row that renders but has no matching Preview button is INVISIBLE to the
    // contract, and silence about it manufactures a platform list that is not
    // the channel's (measured 2026-11-10: 16 rows, `platforms: twitch=10`).
    // Every skip is recorded with what the row actually offers, so the reason is
    // read from the DOM instead of guessed.
    window.__warmGateSkipped = [];
    const domRows = [...document.querySelectorAll('[data-vod-row]')];
    domRows.forEach((row, domIndex) => {
      const platform = (row.getAttribute('data-vod-platform') || '').trim().toLowerCase();
      if (!platform) return;
      // A CLIP IS MEASURED, IN ITS OWN BUCKET. Measured 2026-11-12: `hasanabi`
      // renders 25/25 clip rows and `titiltei` 50/50 (kick 16 + twitch 34), so a
      // clip-skipping gate enumerates ZERO arms on the channels the owner
      // actually browses — and the owner's requirement covers "anything", clips
      // included. The bucket is separate because the warm wave plans VOD and
      // video rows only: a clip verdict is a result about the clip pipeline, and
      // folding it into `twitch` would hide which of the two is red.
      const isClip = row.getAttribute('data-vod-clip') === 'true';
      const bucket = isClip ? `clip:${platform}` : platform;
      const n = counts[bucket] ?? 0;
      // Scan DEEPER than the warm wave: the control must be a row the warm
      // cannot have reached. Index `perPlatform` (the 9th) turned out to be
      // inside the wave (measured 2026-11-09: all three controls answered
      // ready=true seconds=10), so the scan keeps going and the control is the
      // DEEPEST row read, not the first one after the warm.
      if (n > perPlatform + CONTROL_DEPTH) return;
      const buttons = [...row.querySelectorAll('button')];
      const previewBtn = buttons.find((b) => /preview/i.test(b.textContent || ''));
      if (!previewBtn) {
        window.__warmGateSkipped.push({
          platform,
          buttons: buttons.map((b) => (b.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 24)),
          label: (row.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40),
        });
        return;
      }
      let url = platform === 'youtube' ? row.getAttribute('data-youtube-warm') : null;
      if (!url) {
        const openBtn = buttons[buttons.length - 1];
        if (!openBtn || openBtn.disabled) {
          out.push({ platform: bucket, sourcePlatform: platform, ordinal: n + 1, domIndex, url: null });
          return;
        }
        window.__warmGateOpened = [];
        openBtn.click();
        url = (window.__warmGateOpened || [])[0] || null;
      }
      counts[bucket] = n + 1;
      row.setAttribute('data-warm-gate-arm', `${bucket}#${n + 1}`);
      const label = (row.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60);
      out.push({ platform: bucket, sourcePlatform: platform, ordinal: n + 1, domIndex, url, label });
    });
    return { out, skipped: window.__warmGateSkipped };
  }, { perPlatform: PER_PLATFORM, CONTROL_DEPTH });

  let enumerated = await enumerateArms();
  // A SETTINGS REFRESH CAN COLLAPSE THE WINDOW BETWEEN THE LIFT AND THE READ.
  // Measured 2026-11-10: `16 PREVIEW row(s) rendered` and, milliseconds later,
  // `platforms: twitch=10` with nothing recorded as skipped — the six Kick rows
  // were GONE from the DOM, re-collapsed by the panel's own refresh merge, so the
  // gate reported a twitch-only channel and called it GREEN. One re-open
  // (which re-lifts +more) is enough; a second collapse is reported, not hidden.
  for (let retry = 0; retry < 2; retry++) {
    if (enumerated.out.length + enumerated.skipped.length >= channelRows) break;
    log(`panel collapsed between the lift and the read (${channelRows} rows, ${enumerated.out.length} readable) — re-lifting (${retry + 1}/2)`);
    // RE-LIFT, never re-open: `openChannel()` clicks CANAIS and the channel row
    // again, and measured 2026-11-10 that path comes back with 0 rows while the
    // panel is mid-refresh — `VERDICT: VOID (instrument)` for the gate's own
    // retry. The lift is the operation that was lost, so it is the one repeated.
    enumerated = await enumerateArms();
    channelRows = await page.locator('[data-vod-row]').count();
  }
  if (enumerated.out.length + enumerated.skipped.length < channelRows) {
    log(`INSTRUMENT: the panel keeps collapsing (${channelRows} rows, ${enumerated.out.length} readable) — the platform list below may be incomplete`);
  }

  if (enumerated.skipped.length) {
    const byPlat = {};
    for (const s of enumerated.skipped) byPlat[s.platform] = (byPlat[s.platform] ?? 0) + 1;
    log(`SKIPPED rows (no Preview button, so outside every arm): ${JSON.stringify(byPlat)} — first: ${JSON.stringify(enumerated.skipped.slice(0, 2))}`);
  }

  const byPlatform = new Map();
  for (const item of enumerated.out) {
    const bucket = byPlatform.get(item.platform) ?? [];
    bucket.push(item);
    byPlatform.set(item.platform, bucket);
  }
  for (const [platform, bucket] of byPlatform) {
    for (const item of bucket) {
      if (!item.url) fault(`could not read the URL of ${platform} row ${item.ordinal}`);
    }
  }

  const arms = [];
  const controls = [];
  for (const [platform, bucket] of byPlatform) {
    const warm = bucket.filter((i) => i.url).slice(0, PER_PLATFORM);
    if (warm.length < PER_PLATFORM) fault(`${platform}: only ${warm.length} previewable row(s), expected ${PER_PLATFORM}`);
    for (const arm of warm) arms.push(arm);
    // A NEGATIVE CONTROL THAT SITS INSIDE THE WARM PROVES NOTHING. Index
    // PER_PLATFORM (the 9th row) is the warm wave's own tail: measured
    // 2026-11-09, all three controls answered `ready=true seconds=10`, so the
    // label "EXPECTED-FAIL" was borrowed from the FRAME budget and the gate had
    // never been shown able to fail for coldness. The oldest row of the
    // platform is outside the warm by construction (the warm takes the newest
    // N), and it is the row the owner would actually click into a cold wait.
    const candidates = bucket.filter((i) => i.url);
    const control = candidates.length > PER_PLATFORM ? candidates[candidates.length - 1] : candidates[PER_PLATFORM];
    if (control) log(`${platform}: control is row ${control.ordinal} of ${candidates.length} scanned`);
    if (CONTROL && control) controls.push(control);
  }
  if (arms.length === 0) throw new Error('enumerated zero warm arms');

  // A PLATFORM THE BACKEND SERVES AND THE PANEL DOES NOT RENDER IS OUTSIDE THE
  // CONTRACT, SO IT CANNOT BE A PASS. Measured 2026-11-10: `xqc` holds 16 Twitch
  // + 16 Kick + YouTube rows in settings, `/api/channel/videos` answers 25 rows
  // (twitch 12 / kick 3 / youtube 10) in 195 ms, and the panel's recent window
  // renders 10 rows — all Twitch — then re-collapses to that window after its
  // own refresh, so the lift cannot hold. The gate used to call that GREEN
  // because it only counted arms it managed to enumerate. It now asks the
  // BACKEND which platforms the channel has and refuses to pass a channel it
  // could not look at.
  let instrumentGap = [];
  try {
    const url = `http://127.0.0.1:${PORT}/api/channel/videos?url=${encodeURIComponent(CHANNEL)}&platform=twitch&limit=25&page=1`;
    const resp = await fetch(url, { signal: AbortSignal.timeout(30000) });
    const body = await resp.json();
    const served = body?.platforms ?? null;
    // The route answers `platforms` as a LIST of names today and a count map in
    // an older shape; both are read, because a shape change here silently
    // produced `wanted = []` and the coverage gap vanished (measured 2026-11-10:
    // `backend platforms for xqc: ["Kick","Twitch","YouTube"]` with no
    // INSTRUMENT line, i.e. `Number("Kick") > 0` is false on an array).
    const wanted = Array.isArray(served)
      ? served.map((p) => String(p).toLowerCase()).filter(Boolean)
      : served && typeof served === 'object'
        ? Object.entries(served).filter(([, n]) => Number(n) > 0).map(([p]) => p.toLowerCase())
        : [];
    const measured = new Set(byPlatform.keys());
    instrumentGap = wanted.filter((p) => !measured.has(p));
    log(`backend platforms for ${CHANNEL}: ${JSON.stringify(served)} — measured: ${[...measured].join(',') || 'none'}`);
    if (instrumentGap.length) {
      log(`INSTRUMENT: ${instrumentGap.join(', ')} rows exist and were NOT rendered by the panel, so no arm could measure them — this is a panel render gap, not a warm result`);
    }
  } catch (err) {
    log(`INSTRUMENT: could not read the backend platform list (${String(err).split('\n')[0]}) — coverage unproven`);
    instrumentGap = ['<unknown>'];
  }
  // Self-check: an arm measured against anything but a real URL would make the
  // status arm meaningless (the route would answer for an unknown platform).
  for (const arm of [...arms, ...controls]) {
    assert(/^https?:\/\/\S+/.test(arm.url), `arm url is not a real URL: ${JSON.stringify(arm.url)}`);
  }
  log(`platforms: ${[...byPlatform].map(([p, b]) => `${p}=${b.length}`).join(' ')} (per-platform target ${PER_PLATFORM} + control)`);

  // ── 1. backend warm status ────────────────────────────────────────────────
  if (NO_STATUS) {
    log('status arm SKIPPED (--no-status): the verdict can never be GREEN');
    for (const arm of [...arms, ...controls]) arm.status = { skipped: true };
  } else {
    const probe = await fetchWarmStatus(arms[0].url);
    if (probe.missing) {
      console.log(`RED: status route missing (GET /api/preview/warm/status -> 404 for ${arms[0].url})`);
      exitCode = 3;
      await browser.close();
      process.exit(exitCode);
    }
    for (const arm of [...arms, ...controls]) {
      arm.status = await fetchWarmStatus(arm.url).catch((err) => ({ error: String(err) }));
    }
  }

  // ── 2+3. click PREVIEW per arm: first frame <= budget, zero stalls ────────
  // Rows are found by the marker the enumeration stamped on them; if a React
  // re-render replaced the node, re-scan the panel for the same
  // per-platform ordinal (newest first) and re-mark it.
  const findRow = async (arm) => {
    const marker = `[data-warm-gate-arm="${arm.platform}#${arm.ordinal}"]`;
    const rescan = async () => {
      if ((await page.locator(marker).count()) > 0) return true;
      return page.evaluate(({ platform, ordinal }) => {
        let n = 0;
        for (const row of document.querySelectorAll('[data-vod-row]')) {
          if ((row.getAttribute('data-vod-platform') || '').trim().toLowerCase() !== platform) continue;
          if (![...row.querySelectorAll('button')].some((b) => /preview/i.test(b.textContent || ''))) continue;
          n += 1;
          if (n === ordinal) {
            row.setAttribute('data-warm-gate-arm', `${platform}#${ordinal}`);
            return true;
          }
        }
        return false;
      }, { platform: arm.platform, ordinal: arm.ordinal });
    };
    let found = await rescan();
    // A panel refetch can empty the list for a few seconds and then refill it;
    // a persistent miss is an instrument fault, never a product verdict. The
    // PLATFORM CHIP is re-checked each round: the app re-reads /api/settings on
    // its own timer, and the owner's saved config has Kick OFF — so the chip the
    // gate switched on at open time can flip back mid-run and drop every Kick
    // row (measured: all 8 Kick arms lost while Twitch stayed perfect).
    const chipLabel = { youtube: 'YouTube', kick: 'Kick', twitch: 'Twitch' }[arm.platform] || arm.platform;
    for (let i = 0; !found && i < 8; i++) {
      /* CLOSING THE PLAYER CAN LEAVE THE CHANNEL VIEW ENTIRELY, and no chip or
       * "+N more" click brings it back. MEASURED 2026-11-09 (reps=3 run): after
       * the first arm, EVERY later row reported "row never rendered (panel
       * emptied during rep 1)" - 22 of 24 arms unmeasured, wall cap hit, and the
       * gate printed RED for an instrument that could no longer see the page.
       * With reps=1 the same page measured 6910/768/1624 ms, so the rows were
       * there; the panel was not. Re-open the channel whenever the list is gone.
       */
      const rowCount = await page.evaluate(
        () => document.querySelectorAll('[data-vod-row]').length,
      ).catch(() => -1);
      if (rowCount === 0) {
        await openChannel().catch(() => {});
        await page.waitForTimeout(1200);
      }
      const chip = page.locator('div[role="button"]:has(input.vod-cb-sm)')
        .filter({ hasText: new RegExp(`^${chipLabel}`, 'i') }).first();
      if ((await chip.count()) > 0) {
        const checked = await chip.locator('input.vod-cb-sm').isChecked().catch(() => null);
        if (checked === false) {
          await chip.click({ timeout: 5000 }).catch(() => {});
          await page.waitForTimeout(1200);
        }
      }
      const more = page.locator('button', { hasText: /^\+\d+\s*more$/i }).first();
      if ((await more.count()) > 0) {
        await more.click({ timeout: 8000 }).catch(() => {});
        await page.waitForTimeout(1200);
      } else {
        await page.waitForTimeout(1500);
      }
      found = await rescan();
    }
    return found ? page.locator(marker).first() : null;
  };

  // A Vite dev reload (another agent editing src/) destroys the page context
  // mid-arm. That is a cost of the workspace, not a product failure: reopen the
  // channel and retry the arm ONCE. A second failure still aborts as a fault.
  const measureArmRepeated = async (arm, withPhase) => {
    const samples = [];
    let last = null;
    for (let rep = 1; rep <= REPS; rep += 1) {
      const row = await findRow(arm);
      if (!row) {
        return {
          firstFrame: null, stalls: null, measured: false,
          note: `row never rendered (panel emptied during rep ${rep})`,
        };
      }
      last = await measureArm(row, withPhase);
      samples.push({ rep, firstFrame: last.firstFrame, painted: last.painted, stalls: last.stalls?.total ?? null });
      console.log(`rep ${arm.ordinal}.${rep} | ${arm.platform} | first_frame=${last.firstFrame ?? 'none'} ms painted=${last.painted ?? 'n/a'} ms | stalls=${last.stalls?.total ?? 'n/a'}`);
    }
    const frames = samples.map((r) => r.painted ?? r.firstFrame).filter((n) => typeof n === 'number');
    if (!frames.length) {
      return { ...last, firstFrame: null, measured: false, note: `no frame in ${REPS} reps` };
    }
    const sorted = [...frames].sort((a, b) => a - b);
    const median = sorted.length % 2
      ? sorted[(sorted.length - 1) / 2]
      : Math.round((sorted[sorted.length / 2 - 1] + sorted[sorted.length / 2]) / 2);
    return {
      ...last,
      firstFrame: median,
      stalls: { total: samples.reduce((n, r) => n + (r.stalls ?? 0), 0), ...(last.stalls || {}) },
      measured: true,
      note: `median of ${REPS} reps: ${sorted.join('/')} ms`,
    };
  };

  const measureArmSafe = async (arm, withPhase) => {
    if (REPS > 1) return measureArmRepeated(arm, withPhase);
    const once = async () => {
      const row = await findRow(arm);
      return row
        ? { ...(await measureArm(row, withPhase)), measured: true }
        : { firstFrame: null, stalls: null, measured: false, note: 'row never rendered (panel emptied during the run)' };
    };
    try {
      return await once();
    } catch (err) {
      if (!/destroyed|navigat/i.test(String(err))) throw err;
      log(`${arm.platform}#${arm.ordinal}: page reloaded mid-arm (dev server) — reopening the channel, retrying once`);
      await openChannel();
      return once();
    }
  };

  let red = 0;
  // Rows the PLATFORM says cannot play for anybody without a paid credential
  // (Twitch subscriber-only, Kick private, YouTube members-only). Production
  // already stores that verdict (`services.preview.upstream`, 7 d) and the warm
  // leg already skips them, so a gate that scored them as "cold" was measuring
  // the platform's paywall, not this product. MEASURED 2026-11-11: 8/8 Twitch
  // arms of one channel failed exactly this way and the 20 s "no frame" was
  // Twitch refusing the rendition, not VOD.RIP being slow. They are reported as
  // OUT-OF-CONTRACT — named, counted, and never counted as a pass.
  const outOfContract = [];
  /** budget name -> number of arms that missed it (an arm may miss several). */
  const budgetFailures = new Map();
  // WALL CAP: THIS GATE IS THE BIGGEST THING THIS LANE RUNS ON THE OWNER'S BOX.
  // Measured 2026-11-09 by the box's own watcher during an owner-visible
  // stutter: the tree of the terminal host was the top pressure at 22.5% of the
  // machine (5 procs — ONE invisible Chromium plus its renderer, playing video
  // per arm) with `scheduler=1143ms late>=250`. A full-width run is 24 arms x
  // 6-10 s of live decode = 253 s of sustained load, and nothing stopped a lane
  // from leaving that running while the owner typed.
  //
  // The cap bounds the exposure at the source instead of asking the operator to
  // be careful: past `--max-wall` seconds the remaining arms are NOT measured,
  // the run says INCOMPLETE and exits 3 (instrument fault). A cut run never
  // passes an arm it did not play — the same rule the mux join follows.
  const wallStartedAt = Date.now();
  let wallCut = [];
  for (const [armIdx, arm] of arms.entries()) {
    if (MAX_WALL_SEC > 0 && Date.now() - wallStartedAt > MAX_WALL_SEC * 1000) {
      wallCut = arms.slice(armIdx);
      log(`WALL CAP ${MAX_WALL_SEC}s reached: ${wallCut.length} arm(s) NOT measured`);
      break;
    }
    const statusText = arm.status?.skipped
      ? 'ready=skipped seconds=skipped'
      : arm.status?.missing
        ? 'ready=route-missing seconds=route-missing'
        : arm.status?.error
          ? `ready=error(${arm.status.error}) seconds=?`
          : `ready=${arm.status?.body?.ready} seconds=${arm.status?.body?.seconds}`;
    const statusOk = !arm.status?.skipped && arm.status?.body?.ready === true
      && Number(arm.status?.body?.seconds) >= MIN_SECONDS;

    // PHASE: the disk answer immediately before and after THIS click. The
    // batch snapshot above stays the assertion (one consistent population).
    const before = PHASE ? await fetchWarmStatus(arm.url).catch((err) => ({ error: String(err) })) : null;
    const measured = await measureArmSafe(arm, PHASE);
    const after = PHASE ? await fetchWarmStatus(arm.url).catch((err) => ({ error: String(err) })) : null;

    // THE JUDGED NUMBER IS THE PAINT when the element reports one (see
    // measureArm): the poll's `currentTime>0.05` carries ~60-70 ms of
    // instrument. `first` stays for the printed line so both halves are visible.
    const first = measured.painted ?? measured.firstFrame;
    const stalls = measured.stalls?.total ?? null;
    const timingOk = first !== null && first <= FIRST_BUDGET;
    const stallOk = measured.stalls != null && stalls === 0;
    const measuredArm = measured.measured !== false;

    if (!measuredArm) fault(`${arm.platform}#${arm.ordinal}: ${measured.note}`);

    // WHICH BUDGET, WITH ITS OWN NUMBER. The aggregate line used to name only
    // the count ("24/24 warm arm(s) missed a budget"), so a RED log could not
    // say whether the warm was missing, the frame was late, or the stream
    // stalled — three different owners. Every arm now prints a verdict that
    // names each budget with its measured value and, when it fails, the exact
    // miss; the run ends with a per-budget tally.
    const armTag = `${arm.platform}#${arm.ordinal}`;
    const statusBody = arm.status?.body;
    const secondsVal = Number(statusBody?.seconds);
    const armFailures = [];
    if (!measuredArm) armFailures.push(['instrument', measured.note || 'arm not measured']);
    if (arm.status?.skipped) armFailures.push(['status', 'skipped (--no-status)']);
    else if (arm.status?.missing) armFailures.push(['status', 'route-missing (404)']);
    else if (arm.status?.error) armFailures.push(['status', `error(${arm.status.error})`]);
    else {
      if (statusBody?.ready !== true) armFailures.push(['ready', `ready=${statusBody?.ready}`]);
      if (!(secondsVal >= MIN_SECONDS)) armFailures.push(['seconds', `seconds=${statusBody?.seconds} < ${MIN_SECONDS}`]);
    }
    if (!timingOk) {
      armFailures.push(['first_frame', first === null ? 'no frame in 20 s' : `${first}ms > ${FIRST_BUDGET}ms`]);
    }
    if (!stallOk) {
      armFailures.push(['stalls', `${stalls === null ? 'not measured' : `${stalls} != 0`}`]);
    }
    for (const [budgetName] of armFailures) {
      budgetFailures.set(budgetName, (budgetFailures.get(budgetName) ?? 0) + 1);
    }
    const terminalReason = statusBody?.head_mode === 'upstream_unavailable'
      ? String(statusBody?.unavailable_reason || statusBody?.head_mode)
      : '';
    if (measuredArm && terminalReason) {
      // The platform closed this row to everybody without a credential. Counted
      // and printed, never a pass, never a product miss.
      outOfContract.push({ tag: armTag, reason: terminalReason });
      for (const [budgetName] of armFailures) {
        const n = budgetFailures.get(budgetName) ?? 0;
        if (n > 0) budgetFailures.set(budgetName, n - 1);
      }
      armFailures.length = 0;
    } else if (measuredArm && armFailures.length) red += 1;
    const diskLane = statusBody?.session_available;
    const armAttr = attribFor(measured, before);
    console.log(
      `VERDICT ${armTag} | ${terminalReason ? 'OUT-OF-CONTRACT' : armFailures.length === 0 ? 'PASS' : 'FAIL'}`
      + ` | ready ${statusBody?.ready === true ? 'T' : 'F'} (needs true)`
      + ` | seconds ${Number.isFinite(secondsVal) ? secondsVal : '?'} (needs >=${MIN_SECONDS})`
      + ` | first_frame ${first === null ? 'none' : `${first}ms`} (needs <=${FIRST_BUDGET}ms)`
      + ` | stalls ${stalls === null ? 'n/a' : stalls} (needs 0)`
      + ` | disk_lane ${diskLane === undefined ? 'unknown' : diskLane}`
      + (armFailures.length
        ? ` | FAILED: ${armFailures.map(([b, d]) => `${b} [${d}]`).join('; ')}`
        : '')
      + (armFailures.length && armAttr ? ` |${armAttr}` : '')
    );
    if (terminalReason) {
      console.log(`VERDICT ${armTag} | NOTE: the platform closed this row (${terminalReason.slice(0, 160)}) — excluded from the warm contract by production's own verdict, not scored`);
    }
    if (armFailures.length && !armAttr && diskLane === false) {
      console.log(`VERDICT ${armTag} | NOTE: warm head on disk (ready=${statusBody?.ready}) but the disk lane refuses the row (session_available=false) — the click paid POST /api/preview/session`);
    }
    const detail = measured.note
      ? ` ${measured.note}`
      : ` (waiting=${measured.stalls?.waiting ?? '?'} sustained=${measured.stalls?.sustained ?? '?'} worstLow=${measured.stalls?.worstLow ?? '?'}ms)`;
    if (PHASE) {
      const ph = measured.phase;
      const ev = ph?.events ?? {};
      const segs = (ph?.segments ?? []).map((s, i) => `seg${i} ${phaseCell(s)}`);
      const masterCount = ph?.masterCount ?? 0;
      const masterLast = ph?.masterLast;
      const masterAnnot = masterCount > 1 ? ` x${masterCount}(last=${masterLast}ms)` : '';
      const attr = attribFor(measured, before);
      console.log(
        `row ${arm.ordinal} | ${arm.platform} | ${String(arm.url || '?').replace(/^https?:\/\//, '')} | ready ${statusOk ? 'T' : 'F'}`
        + ` | session ${phaseCell(ph?.session)}`
        + ` | master ${phaseCell(ph?.master)}${masterAnnot}`
        + ` | prog ${phaseCell(ph?.prog)}`
        + ` | media ${phaseCell(ph?.media)}`
        + ` | ${segs.length ? segs.join(' | ') : 'seg0 —'}`
        + ` | meta ${msOrDash(ev.loadedmetadata)} | canplay ${msOrDash(ev.canplay)} | frame ${msOrDash(first)} | rvfc ${msOrDash(ph?.rvfc)}`
        + ` | poster ${ph?.poster?.painted ?? (ph?.poster?.seen === -1 ? 'none' : msOrDash(ph?.poster?.seen))}`
        + ` | overlay ${msOrDash(ph?.overlay)}`
        + ` | before ${statusBrief(before)} after ${statusBrief(after)}`
        + ` | stalls=${stalls === null ? 'n/a' : stalls} | res=${ph?.resourceCount ?? 0}`
        + ` | dom ${JSON.stringify(ph?.dom ?? null).slice(0, 220)}`
        + ` | tl ${(ph?.timeline ?? []).join(' ')}`
        + ` | inflight ${ph?.inflight
          ? `img=${ph.inflight.pendingImgs}/${ph.inflight.imgs} fetch=${ph.inflight.fetch} xhr=${ph.inflight.xhr}${ph.inflight.sample?.length ? ` [${ph.inflight.sample.join(',')}]` : ''}`
          : '—'}`
        // The click queues behind these by name, oldest first.
        + `${ph?.inflight?.held?.length
          ? ` | held ${ph.inflight.heldCount}: ${ph.inflight.held.map((h) => `${h.kind} ${h.url} (${h.ageMs}ms)`).join(' ; ')}`
          : ''}${attr}`
      );
    } else {
      console.log(
        `row ${arm.ordinal} | ${arm.platform} | ${String(arm.url || '?').replace(/^https?:\/\//, '')} | ${statusText} first_frame=${first === null ? 'none' : first + ' ms'} | stalls=${stalls === null ? 'n/a' : stalls}${detail}`
      );
    }
  }

  // ── negative control: the 9th newest row of each platform ─────────────────
  let controlExpectedFailures = 0;
  let controlUnexpectedPasses = 0;
  let controlWarmRows = 0;
  for (const arm of controls) {
    if (wallCut.length > 0) {
      log(`CONTROL row ${arm.ordinal} | ${arm.platform} | NOT measured (wall cap)`);
      continue;
    }
    const statusText = arm.status?.skipped
      ? 'ready=skipped seconds=skipped'
      : arm.status?.error
        ? `ready=error(${arm.status.error}) seconds=?`
        : `ready=${arm.status?.body?.ready} seconds=${arm.status?.body?.seconds}`;
    const statusCold = !arm.status?.skipped && arm.status?.body?.ready !== true;
    const measured = await measureArmSafe(arm, false);
    const coldTiming = measured.measured === false
      || measured.firstFrame === null
      || measured.firstFrame > FIRST_BUDGET;
    const failed = statusCold || coldTiming;
    if (measured.measured !== false) {
      if (failed) controlExpectedFailures += 1; else controlUnexpectedPasses += 1;
    }
    // A control whose STATUS says warm is not proof the gate can fail for
    // coldness: it only proves the FRAME budget can fail. Measured 2026-11-09 —
    // all three controls reported `ready=true seconds=10` (the 9th row is inside
    // the warm wave) and were labelled `EXPECTED-FAIL (gate can fail)`, which
    // read as a coldness control that had never been cold. Split the two, and
    // say so out loud instead of borrowing the stronger claim.
    const label = measured.measured === false
      ? 'NOT-MEASURED (instrument fault)'
      : statusCold
        ? 'EXPECTED-FAIL (cold row: status)'
        : coldTiming
          ? 'EXPECTED-FAIL (NOT cold — status says warm; only the FRAME budget failed)'
          : 'UNEXPECTED-PASS (this row was not cold)';
    if (!statusCold && measured.measured !== false) controlWarmRows += 1;
    if (measured.measured === false) fault(`control ${arm.platform}#${arm.ordinal}: ${measured.note}`);
    console.log(
      `CONTROL row ${arm.ordinal} | ${arm.platform} | ${statusText} first_frame=${measured.firstFrame === null ? 'none' : measured.firstFrame + ' ms'} | stalls=${measured.stalls?.total ?? 'n/a'} -> ${label}`
    );
  }
  if (CONTROL && controls.length === 0) {
    log('CONTROL: no platform has a 9th row — negative control not exercised');
  }

  // ── verdict ───────────────────────────────────────────────────────────────
  // Exit 0 is decided by the WARM ARMS only (status + first frame + stalls).
  // The control is evidence that the instrument can fail, not an assertion of
  // the product: an unwarmed row that still opens instantly means the control
  // was not cold, which is reported as a warning, never a silent pass.
  if (wallCut.length > 0) {
    // A CUT RUN NEVER PASSES. The arms after the cut were not played, and an
    // unplayed arm is not an arm that met its budget.
    log(`INCOMPLETE: ${wallCut.length} arm(s) not measured (--max-wall ${MAX_WALL_SEC}s): ${wallCut.map((a) => `${a.platform}#${a.ordinal}`).join(' ')}`);
    instrumentFault = true;
  }
  let green = red === 0 && !instrumentFault && !NO_STATUS;
  if (outOfContract.length) {
    log(`out-of-contract: ${outOfContract.length}/${arms.length} arm(s) belong to rows the platform closed — ${outOfContract.map((o) => o.tag).join(' ')}`);
    if (outOfContract.length === arms.length) {
      // Every arm closed means the contract was never exercised.
      log('RED: every arm was out-of-contract — this channel proves nothing about the warm path');
      green = false;
      instrumentFault = true;
    }
  }
  if (red > 0) {
    const inContract = arms.length - outOfContract.length;
    const tally = [...budgetFailures.entries()]
      .sort((a, b) => b[1] - a[1])
      .map(([name, n]) => `${name} ${n}/${inContract}`)
      .join(', ');
    log(`RED: ${red}/${inContract} in-contract warm arm(s) missed a budget — per budget: ${tally}`);
  }
  if (instrumentFault) log('RED: instrument fault(s) above');
  if (NO_STATUS) log('RED: status arm skipped — the warm proof is missing');
  if (CONTROL && controls.length > 0) {
    log(`control: ${controlExpectedFailures} cold row(s) failed the budget as expected, ${controlUnexpectedPasses} unexpected pass(es)`);
    if (controlWarmRows > 0) {
      log(`control: ${controlWarmRows}/${controls.length} row(s) were ALREADY WARM (the 9th row is inside the wave) — for those the only thing the control proves is that the frame budget can fail, not that a cold row is slow`);
    }
  }
  log(`arm budgets: ready=true seconds>=${MIN_SECONDS} first_frame<=${FIRST_BUDGET} ms stalls=0 in ${STALL_WINDOW} ms (readyState<3 > ${STALL_READY_MS} ms)`);
  // A CHANNEL THE GATE COULD NOT LOOK AT IS NOT A CHANNEL THAT PASSED. When the
  // backend serves a platform the panel never rendered, the arms below are a
  // PARTIAL measurement and the honest verdict is VOID, not GREEN (measured
  // 2026-11-10: `/api/channel/videos` serves kick 3 + youtube 10 for `xqc`
  // while the panel rendered 10 Twitch rows).
  // A ROW MEASURED ACROSS A BACKEND RESTART IS NOT A MEASUREMENT OF THE ROW.
  // Measured 2026-11-12: a clip arm reported "no frame in 20 s" while a
  // concurrent lane was editing `warm_refresher.py`, so the dev supervisor had
  // restarted the API mid-arm (`ERR_CONNECTION_REFUSED` in the app's own
  // console) and the row was scored against a process that did not exist for
  // part of the window. The gate now reads the supervisor log for its own
  // window and refuses the verdict instead of printing a red the product did
  // not earn.
  const runRestarts = (() => {
    try {
      return supervisorRestartsBetween(SUPERVISOR_LOG, RUN_STARTED_AT, Date.now());
    } catch (e) {
      log(`INSTRUMENT: restart probe threw: ${String(e && e.message || e).slice(0, 160)}`);
      return null;
    }
  })();
  if (runRestarts === null) {
    log(`INSTRUMENT: supervisor log unreadable at ${SUPERVISOR_LOG} — restart count unknown, the verdict stands but the window is unattested`);
  } else if (runRestarts > 0) {
    log(`VERDICT withheld: the API restarted ${runRestarts} time(s) inside this window — a row measured across a restart is not the row`);
    console.log('VERDICT: VOID (backend restarted mid-run)');
    process.exitCode = 6;
  } else if (green && instrumentGap.length) {
    log(`VERDICT withheld: ${instrumentGap.join(', ')} had rows the panel did not render — the arms measured a partial channel`);
    console.log('VERDICT: VOID (instrument coverage)');
    process.exitCode = 6;
  } else {
    console.log(green ? 'VERDICT: GREEN' : 'VERDICT: RED');
  }
  exitCode = green ? 0 : (instrumentFault ? 3 : 2);
} catch (err) {
  fault(`gate aborted: ${err && err.message ? err.message : err}`);
  // An abort is never a product verdict: the gate could not see the surface.
  // Printing RED here once produced a "product is red" reading out of a box at
  // 97.5 % busy (2026-11-10 02:08Z), so the label now names the void.
  const voided = String(err && err.message || '').startsWith('INSTRUMENT-UI');
  console.log(voided ? 'VERDICT: VOID (instrument: the UI never painted — no product verdict)' : 'VERDICT: VOID (instrument)');
  exitCode = 3;
} finally {
  await browser.close().catch(() => {});
}
process.exit(exitCode);
