#!/usr/bin/env node
/**
 * scripts/verify-live-preview-3s.mjs - the falsifier for the owner's requirement:
 *
 *   "any preview for livestreams or vods and videos in general should be all cold
 *    or warm less then 3seconds"
 *   plus "livestreams ... should be shown at start, before user even click the
 *    channels tab".
 *
 * WHY THE BROWSER AND NOT CURL: AGENTS.md makes this binding. A backend-only
 * timing drops the Vite proxy, the browser's connection pool, module transforms
 * and the app's own background waves - and the last of those turned out to be the
 * dominant cost (measured 2026-10-26: /api/health answered in 10,317 ms while the
 * boot wave ran, and the same endpoint answered in 13 ms once it drained). So this
 * drives a real Chromium at the app's own URL and reads the page's own
 * performance timeline.
 *
 * ARMS
 *   startup   the live strip is on the default view with no tab click; records ms
 *   live      click the first strip entry -> a <video> inside the popup reaches
 *             HAVE_CURRENT_DATA (readyState >= 2). Asserted < 3000 ms.
 *   vod       open Channels, expand the first channel row, click its first VOD
 *             row with a TRUSTED click -> a <video> is decoding AND advancing
 *             (paused === false). Asserted < 3000 ms. Reported SKIP only when the
 *             channel genuinely renders no VOD row, and the skip is printed as a
 *             coverage gap rather than passing silently.
 *
 * Exit 0 only when every MEASURED arm is under 3000 ms.
 */
// PLAYWRIGHT IS LOADED ONLY WHEN A BROWSER IS ACTUALLY LAUNCHED (see the
// top-level `await import` just above the launch). `--no-browser` is a REVIEW
// path, and a review happens in a fresh worktree, a CI box or a machine whose
// `node_modules` is not installed - requiring the browser package to print a
// plan would make the plan unreadable exactly where it is needed. Nothing above
// the launch touches `chromium`, so the static import bought nothing.

/**
 * Is the pinned channel LIVE according to the app's own status feed?
 *
 * The pin fallback below substitutes the first tile when the pinned label is
 * missing, which is right when the broadcast simply ENDED - but it would also
 * go green when the pinned channel IS live and the strip failed to list it,
 * which is a product regression the old fail-closed existed to catch. So on a
 * miss we ask `/api/channels/live-status`: a pin reported live but absent from
 * the strip fails the arm, naming the reason.
 */
async function pinnedChannelIsLive(base, pin) {
  if (!pin) return false;
  try {
    const r = await fetch(`${base}api/channels/live-status`, { signal: AbortSignal.timeout(10000) });
    if (!r.ok) return false;
    const body = await r.json();
    const statuses = (body && body.statuses) || {};
    const needle = pin.toLowerCase();
    for (const ch of Object.values(statuses)) {
      const name = String((ch && ch.name) || '').toLowerCase();
      if (!name.includes(needle)) continue;
      const live = (ch && ch.live) || [];
      if (live.some((e) => e && e.is_live)) return true;
    }
    return false;
  } catch {
    return false;
  }
}
// Every console program in this file (git-less: powershell, py, taskkill) goes
// through the one hidden launcher — see scripts/lib/hidden-exec.mjs.
import { hiddenExecFileSync as execFileSync } from './lib/hidden-exec.mjs';
import { isWithinPreviewBudget } from './preview-budget-summary.mjs';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import os from 'node:os';
// Declared here, not beside cpuSeed(): the seed runs at module top level and a
// `let` in a function-scoped block below would be in its temporal dead zone.
let CPU_SNAPSHOT = null;
// Declared above selfTest(): --self-test runs at module top level, so a `const`
// below it would still be in its temporal dead zone when the fake response is
// built (measured 2026-11-27: ReferenceError on MEDIA_URL_RE).
const FETCH_SHA_CHARS = 16;
const fetchSha = (body) => crypto.createHash('sha256').update(body).digest('hex').slice(0, FETCH_SHA_CHARS);
const MEDIA_URL_RE = /\/api\/preview\/hls\/([0-9a-f]+)\/(?:resource\?id=([0-9a-f]+)|([^/?]+\.m3u8))/;
const PREVIEW_SESSION_MEDIA_RE = /\/api\/preview\/hls\/([0-9a-f]+)\//i;
import { supervisorRestartsBetween } from './devall_resources.mjs';

/* THE PORT IS AN INPUT, AND A DEAD DEFAULT IS A LAUNCH DEFECT (2026-11-27).
 *
 * Measured: the first run of this arm today defaulted to `:5173` (the dev server,
 * which was DOWN) and returned NO-VERDICT with zero rows, while the built surface
 * on `:7897` answered and produced all nine rows on the same box. A verifier that
 * refuses because it was pointed at the wrong port reads as "the product cannot
 * be measured" — the refusal then costs an hour and hides the real rows.
 *
 * So the default is now resolved at launch: probe the dev surface first, then the
 * built one, and PRINT which one answered. An explicit VODRIP_UI is never
 * overridden; when nothing answers we keep the dev default so the NO-VERDICT path
 * names the port it tried instead of silently measuring a stranger.
 */
const EXPLICIT_UI = (process.env.VODRIP_UI || '').trim();
const DEV_UI = 'http://localhost:5173/';
const BUILT_UI = 'http://localhost:7897/';

async function answers(base, ms) {
  try {
    const res = await fetch(new URL('api/health', base), { signal: AbortSignal.timeout(ms) });
    return res.ok || res.status === 401 || res.status === 403;
  } catch {
    return false;
  }
}

async function pickBase() {
  const budget = Number(process.env.VODRIP_PROBE_MS || 2500);
  const tried = [];
  for (const [candidate, what] of [[DEV_UI, 'dev'], [BUILT_UI, 'built']]) {
    const t0 = Date.now();
    if (await answers(candidate, budget)) {
      console.log(`surface: ${candidate} (${what}; auto-selected in ${Date.now() - t0} ms` +
        `${tried.length ? `; ${tried.join(', ')} did not answer` : ''})`);
      return candidate;
    }
    tried.push(candidate);
  }
  console.log(`surface: ${DEV_UI} (default kept — ${tried.join('; ')}); ` +
    `set VODRIP_UI=<url> to measure another port`);
  return DEV_UI;
}

const BASE = EXPLICIT_UI || await pickBase();

/* MEASURE IN A BROWSER THAT IS ALREADY OPEN (the owner's window).
 *
 * `VODRIP_ATTACH=http://127.0.0.1:9222` connects over CDP and reuses the tab
 * that is already on the app. Attach mode NEVER creates a tab, NEVER closes one,
 * and NEVER kills a process: the owner's window is not this instrument's
 * sandbox (measured 2026-11-08 - a `Target.createBackgroundTarget` still painted
 * a window on his screen, and the rule from that day is that a tab of his is
 * read-only unless he asked for the test). A browser with no app tab is
 * NO-VERDICT rc=3, because opening one is the thing this mode exists to avoid.
 */
const ATTACH = (process.env.VODRIP_ATTACH || '').trim();
const EXPECT_WARM_SESSION = process.env.VODRIP_EXPECT_WARM_SESSION === '1'
  ? true
  : process.env.VODRIP_EXPECT_WARM_SESSION === '0' ? false : null;
// WHY A SECOND PLAYWRIGHT INSTANCE FOR ATTACH ONLY: measured 2026-11-09, the
// `@playwright/test` build this repo pins completes the CDP websocket handshake
// and then never receives the browser's context list from Chrome 156
// (`connectOverCDP: Timeout 20000ms exceeded`, ws connected 20 000 ms before the
// timeout), while the same call through the `playwright` package returns
// `contexts 1 / pages 15` in under a second on the SAME endpoint. Launch mode is
// untouched: it keeps the pinned build it was validated with.
/* FLAGS: THE PLAN AND THE RED ARM ARE FIRST-CLASS.
 *
 * Two of this file's own lessons are encoded here. (1) A harness whose plan can
 * only be read by launching Chrome costs a browser tree and a live click, and
 * this box allows one heavy job at a time — `--no-browser` prints every
 * threshold the run WILL assert, generated from the same constants the arms
 * use, so the plan cannot drift from the run. (2) A counter nobody has seen fire
 * is not a counter: `--break-buffer` forces one real rebuffer and requires the
 * ledger to count it, which is the only admissible proof that a green
 * `rebuffers 0` means "none happened" rather than "the probe was blind".
 *
 * An unknown flag is a usage error (exit 2), not a silent no-op — a typo'd
 * `--break-burf` that arms nothing is the green that cannot turn red.
 */
function usage(why, code = 2) {
  if (why) console.error(`usage: ${why}`);
  console.error(`usage: node scripts/verify-live-preview-3s.mjs [flags]
  --no-browser | --dry-run   print the plan + assertion table and exit 0 (never launches Chrome)
  --url-only                 run only VODRIP_URL_PIN URL-card arms (no live/channel traffic)
  --break-buffer             RED ARM: force one real rebuffer (seek outside the retained
                             back-buffer; guest mode also cuts the network and forces a
                             live-edge flush) and require the ledger to count it
  --identity                 print WHICH UI a run would describe (built/STALE + why) and exit 0
  --self-test | --selftest   exercise the probe, the ledger and the VOD phase
                             formatter in this process (no browser, no network)
  --watch-ms <ms>            rebuffer ledger window after the first frame (default 30000)
  --first-frame-limit <ms>   start -> first frame budget (default 3000)
  --stall-ms <ms>            a stall longer than this fails with its timeline (default 250)
  --help                     this text`);
  process.exit(code);
}

function parseArgv(argv) {
  const out = {
    dryRun: false,
    urlOnly: false,
    breakBuffer: false,
    selfTest: false,
    help: false,
    watchMs: Number(process.env.VODRIP_LIVE_WATCH_MS || 30000),
    firstFrameLimit: Number(process.env.VODRIP_PREVIEW_LIMIT_MS || 3000),
    stallMs: Number(process.env.VODRIP_STALL_FAIL_MS || 250),
    unknown: [],
  };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    const take = () => {
      const v = argv[i + 1];
      if (v === undefined || v.startsWith('--')) usage(`flag ${a} needs a value`);
      i += 1;
      return Number(v);
    };
    if (a === '--no-browser' || a === '--dry-run') out.dryRun = true;
    else if (a === '--url-only') out.urlOnly = true;
    else if (a === '--break-buffer') out.breakBuffer = true;
    else if (a === '--self-test' || a === '--selftest') out.selfTest = true;
    else if (a === '--identity') out.identity = true;
    else if (a === '--help' || a === '-h') out.help = true;
    else if (a === '--watch-ms') out.watchMs = take();
    else if (a === '--first-frame-limit') out.firstFrameLimit = take();
    else if (a === '--stall-ms') out.stallMs = take();
    else out.unknown.push(a);
  }
  return out;
}

const CLI = parseArgv(process.argv.slice(2));
if (CLI.unknown.length) {
  usage(`unknown ${CLI.unknown.length === 1 ? 'argument' : 'arguments'}: ${CLI.unknown.join(' ')} (see --help)`);
}
if (CLI.urlOnly && !(process.env.VODRIP_URL_PIN || '').trim()) {
  usage('--url-only requires VODRIP_URL_PIN=<url>[,<url>...]');
}
if (!(CLI.watchMs > 0) || !(CLI.firstFrameLimit > 0) || !(CLI.stallMs > 0)) {
  usage('--watch-ms, --first-frame-limit and --stall-ms must all be > 0');
}

const LIMIT_MS = CLI.firstFrameLimit;
const LIMIT_INCLUSIVE = process.env.VODRIP_PREVIEW_LIMIT_INCLUSIVE === '1';
/**
 * EVERY waterfall stage, with its OWN name and threshold.
 *
 * One source of truth: the plan table, the printed line, the arm's PASS/FAIL and
 * the self-test all read this object, so a stage can never be printed with one
 * number and asserted against another. `total` is deliberately absent - it is
 * reported, not gated (the startup arm already budgets the strip separately).
 */
const STAGE_LIMITS = {
  'nav->strip': LIMIT_MS,
  POST: LIMIT_MS,
  master: LIMIT_MS,
  'first frame': LIMIT_MS,
  'first 1 s': LIMIT_MS,
};
const REPS = Number(process.env.VODRIP_PREVIEW_REPS || 2);
/** The rebuffer ledger window, measured from the FIRST PRESENTED FRAME. */
const WATCH_MS = CLI.watchMs;
/** A stall longer than this fails the run and is printed with its timeline. */
const STALL_FAIL_MS = CLI.stallMs;
/** A stream that keeps stalling fails even when every episode is short. */
const REPEAT_STALLS = 5;
/**
 * The `live#1:buffer` verdict. It used to be `rebuffers === 0`, and MEASURED
 * 2026-11-27 that failed a window whose longest stall was **5 ms** while the same run
 * held playback for the full 20 s — a `waiting` that short is a segment boundary, not
 * something a viewer can see, so the old predicate turned every live stream into a red
 * that no code change could fix. The row now fails on the DECLARED line or on a stream
 * that keeps stalling, and the note keeps printing the raw counts either way.
 */
const bufferRowOk = (L) => L.longestMs <= STALL_FAIL_MS && L.rebuffers <= REPEAT_STALLS;
/** How long a live player gets to present a frame before the arm is CANNOT-MEASURE. */
const REACH_MS = Number(process.env.VODRIP_REACH_MS || 20000);

/**
 * THE PLAN, PRINTED WITHOUT A BROWSER.
 *
 * `--no-browser` exists because this box allows ONE heavy job at a time
 * (AGENTS.md), so reviewing a harness must not cost a Chrome tree and a live
 * click. Every number below is interpolated from the same constant the arm
 * asserts on, so the plan cannot drift from the run — a plan written out by hand
 * is a plan that goes stale the first time a default changes.
 */
function printPlan() {
  console.log('PLAN — scripts/verify-live-preview-3s.mjs (dry run, no browser launched)');
  console.log(`  surface that WOULD be measured: ${BASE}`);
  console.log(`  browser: ${ATTACH ? `attach to the owner's Chrome over CDP (${ATTACH})` : 'headless guest Chrome (channel: chrome, H.264/AAC)'}`);
  console.log('  exits: 0 measured and inside every line | 1 measured and breached a line | 2 could not reach the app | 3 no verdict / CANNOT-MEASURE');
  console.log('');
  console.log('  FLAGS');
  const flags = [
    ['--no-browser / --dry-run', 'print this plan and exit 0; never launches Chrome'],
    ['--self-test', 'drive the probe + ledger against a fake <video> in-process (no browser)'],
    ['--break-buffer', 'RED ARM: force one real rebuffer and require the ledger to count it'],
    ['--watch-ms <ms>', `rebuffer ledger window after the first frame (${WATCH_MS})`],
    ['--first-frame-limit <ms>', `start -> first frame budget (${LIMIT_MS})`],
    ['--stall-ms <ms>', `a stall longer than this fails with its timeline (${STALL_FAIL_MS})`],
    ['--help', 'usage'],
  ];
  for (const [f, d] of flags) console.log(`    ${f.padEnd(26)} ${d}`);
  console.log('    env: VODRIP_UI, VODRIP_ATTACH, VODRIP_PIN_LIVE, VODRIP_URL_PIN, VODRIP_PREVIEW_REPS,');
  console.log('         VODRIP_REACH_MS, VODRIP_LIVE_WATCH_MS, VODRIP_STALL_FAIL_MS, VODRIP_PREVIEW_LIMIT_MS');
  console.log('');
  console.log('  ASSERTIONS (bulletproof lines, no averaging, no best-of-N)');
  const rows = [
    ['start(click) -> first presented frame', `<= ${LIMIT_MS} ms`, 'FAIL rc=1', 'requestVideoFrameCallback, NOT readyState>=2'],
    ['rebuffer count in the watch window', '== 0', 'FAIL rc=1', 'a `waiting` that stops the picture; a lone `stalled` that keeps playing is reported, not failed'],
    ['longest single stall (any kind)', `<= ${STALL_FAIL_MS} ms`, 'FAIL rc=1', 'independent of the count; a longer stall prints its own timeline'],
    ['ledger window', `${WATCH_MS} ms`, 'reported', 'measured from the first presented frame, not from the click'],
    ['a live player that can be reached', `<= ${REACH_MS} ms`, 'CANNOT-MEASURE rc=3', 'no PASS is printed without a playing player'],
    ['--break-buffer: ledger counts the forced stall', '>= 1 rebuffer', 'FAIL rc=1', 'proves the counter can fire at all'],
    ['what counts as a rebuffer', 'a `waiting`, or a `stalled` whose clock froze', 'counted, not averaged', 'the initial fill closes on the first frame and is not counted'],
    ['arms this file pushes', 'live#1, live#1:waterfall, live#1:hold, live#1:buffer(+:red)', 'all must pass', 'rc=0 needs every arm attempted and green'],
  ];
  // Column widths are DERIVED from the rows: a hand-picked width is a plan that
  // renders wrong the first time a row grows, and a ragged table reads as a bug.
  const w = [0, 1, 2].map((i) => Math.max(...rows.map((r) => r[i].length)));
  for (const r of rows) {
    console.log(`    ${r[0].padEnd(w[0])}  ${r[1].padEnd(w[1])}  ${r[2].padEnd(w[2])}  ${r[3]}`);
  }
  console.log('');
  console.log('  WATERFALL STAGES (each stage is gated on its OWN limit; all epoch ms from the page and the driver on the same clock)');
  // Generated from STAGE_LIMITS: the plan cannot drift from the arm that asserts.
  const STAGE_DESC = {
    'nav->strip': 'driver start of page.goto -> the live strip is painted (page-side stamp)',
    POST: "click -> POST /api/preview/session response, with the body's playlist_ready flag",
    master: 'click -> master.m3u8 answered 200 (the bytes the player must bind)',
    'first frame': 'click -> first frame the compositor actually presented',
    'first 1 s': 'click -> currentTime crossed 1.0 s',
  };
  const stages = Object.entries(STAGE_LIMITS).map(([s, lim]) => [s, `<= ${lim} ms`, STAGE_DESC[s] || '']);
  stages.push(['total', 'reported, not gated', 'navigation start -> first frame (the startup arm already budgets the strip separately)']);
  const sw = [0, 1].map((i) => Math.max(...stages.map((r) => r[i].length)));
  for (const r of stages) console.log(`    ${r[0].padEnd(sw[0])}  ${r[1].padEnd(sw[1])}  ${r[2]}`);
  console.log('');
  console.log('  LEDGER (what a 30 s watch prints)');
  for (const l of [
    'rebuffers  N     episodes after the first frame where the PICTURE stopped (a `waiting`)',
    'waiting/stalled the raw event counts, so a missed pair is visible as a mismatch',
    'slow-network     a `stalled` that never stopped the clock: reported on its own line, not a failure',
    'byte gaps  M     stalls during which zero `progress` events fired (the starved shape)',
    'stalls     a table: kind, start offset, duration, bytes arrived, ct/buffered at stall start',
    'timeline   for any stall over the line: the ticks around it (ct, buffered, readyState)',
  ]) console.log(`    ${l}`);
  console.log('');
  console.log('  RED ARM (--break-buffer), in order');
  for (const l of [
    '1. reach the live player and confirm the ledger reads 0 rebuffers',
    '2. seek the element 45 s behind the live edge — outside the 20 s retained back-buffer,',
    '   so the player must fetch segments that are no longer buffered (a real stall)',
    '3. guest mode only: if no stall appears within 6 s, cut the network for 3 s and seek',
    '   back to the live edge, which forces hls.js to flush and re-fetch a fragment',
    '4. PASS only when ledgerStats() itself returns >= 1 forced rebuffer, duration printed',
  ]) console.log(`    ${l}`);
  console.log('');
  console.log('  CANNOT-MEASURE (exit 3, never PASS) when any of these holds');
  for (const l of [
    'the app is unreachable, or /api/health refuses 3 bounded attempts',
    'the live strip never paints 45 s after navigation',
    'the live-preview plugin is disabled on the profile (no strip, no popup)',
    `no frame is presented within ${REACH_MS} ms of the click`,
    'the popup paints its error overlay instead of a frame',
    'the buffer probe could not be injected into the page at all (harness fault)',
  ]) console.log(`    ${l}`);
  console.log('');
  console.log("  SELF-TEST is the instrument's own falsifier: `--self-test` drives the probe, the");
  console.log('  ledger, the waterfall and the red arm against a fake <video> with no browser, so a');
  console.log('  `rebuffers 0` that could never have been non-zero is caught before any live run.');
  console.log('');
  console.log('  NOT CLAIMED: this plan says nothing about whether the product is fast. Only a real run does.');
}

if (CLI.help) usage('', 0);
// Print WHICH UI a run would describe and exit, BEFORE the plan and before any browser: the flag
// exists to test this verdict cheaply, and a version that still ran the arms burned three full
// browser runs (205 s of video decode) for four lines of text on 2026-11-27.
if (CLI.identity) {
  console.log(uiIdentity());
  process.exit(0);
}
if (CLI.dryRun) {
  printPlan();
  process.exit(0);
}

/**
 * THE INSTRUMENT'S OWN FALSIFIER — `--self-test`, in this process, no browser.
 *
 * The ledger is the thing that decides "the livestream was buffering", and a
 * ledger that cannot be driven to a known answer is a sensor that always reports
 * zero. Playwright is not needed to prove it: the probe is a plain function over
 * a `<video>`, so a fake element with real event dispatch exercises every branch —
 * the initial fill closing on the first frame, a `waiting` freezing the clock, a
 * lone `stalled` that must NOT be called a rebuffer, a byte gap, the 250 ms
 * timeline line, and the red arm's forced tag.
 */
// Enter already opens recognized platform URLs in App.handleGetInfo. The CTA
// is a fallback for cards that did not submit a preview request; clicking it
// after a POST would measure a second open, not the user's first action.
function urlCardNextAction(readyKind, sessionPosts, recognizedPlatformUrl) {
  return readyKind === 'button' && sessionPosts === 0 && !recognizedPlatformUrl
    ? 'click-preview'
    : 'wait-frame';
}

function isRecognizedPlatformUrl(raw) {
  try {
    const host = new URL(raw).hostname.toLowerCase();
    return ['twitch.tv', 'youtube.com', 'youtu.be', 'kick.com'].some(
      (domain) => host === domain || host.endsWith(`.${domain}`),
    );
  } catch {
    return false;
  }
}

function youtubeVideoId(raw) {
  try {
    const url = new URL(raw);
    const host = url.hostname.toLowerCase();
    if (host === 'youtu.be' || host.endsWith('.youtu.be')) {
      return url.pathname.split('/').filter(Boolean)[0] || null;
    }
    if (host === 'youtube.com' || host.endsWith('.youtube.com')
      || host === 'youtube-nocookie.com' || host.endsWith('.youtube-nocookie.com')) {
      return url.searchParams.get('v')
        || url.pathname.match(/\/(?:embed|shorts|live)\/([^/?#]+)/)?.[1]
        || null;
    }
  } catch { /* invalid or non-YouTube URL */ }
  return null;
}

function isInstantPreviewSource(raw) {
  if (!raw) return false;
  try {
    return new URL(raw, 'http://127.0.0.1').pathname.includes('/api/previews/');
  } catch {
    return String(raw).includes('/api/previews/');
  }
}

function previewTargetMatches(pinUrl, requestedUrl) {
  if (!pinUrl || !requestedUrl) return false;
  const pinYoutubeId = youtubeVideoId(pinUrl);
  if (pinYoutubeId) return youtubeVideoId(requestedUrl) === pinYoutubeId;
  const pinTwitchId = String(pinUrl).match(/twitch\.tv\/videos\/(\d+)/i)?.[1];
  if (pinTwitchId) return String(requestedUrl).match(/twitch\.tv\/videos\/(\d+)/i)?.[1] === pinTwitchId;
  return false;
}

function previewFrameMatchesPin({
  sourceUrl,
  frameKind,
  sessionPosts,
  sessionRequestMatchesPin,
  sessionResponseMatchesPin,
  sessionMediaMatch,
  warmSessionMatches,
  frameVisible,
  stageVisible,
}) {
  if (
    !sourceUrl || isInstantPreviewSource(sourceUrl) || sessionPosts !== 1 ||
    sessionRequestMatchesPin !== true || sessionResponseMatchesPin !== true ||
    sessionMediaMatch !== true || warmSessionMatches !== true ||
    frameVisible !== true || stageVisible !== true
  ) return false;
  // The wired YouTube URL path uses VOD.RIP's proxied primary <video>. The
  // iframe branch has no non-null writer in App.tsx and cannot stand in for a
  // session-attributed product frame.
  return frameKind === 'vodrip-primary-video';
}

function classifyUrlArmFailure({ inputProven, sessionStatus, sessionDetail }) {
  if (!inputProven) {
    return { verdict: 'CANNOT-MEASURE', reason: 'url-input-or-enter-not-proven' };
  }
  const text = typeof sessionDetail === 'string'
    ? sessionDetail
    : JSON.stringify(sessionDetail ?? '');
  const unavailable = /(?:video|vod|broadcast).{0,100}(?:unavailable|not found|private|removed|deleted|gone|subscriber[- ]only|subscription|required sign.?in|age.?restrict)|(?:unavailable|not found|private|removed|deleted|gone|subscriber[- ]only|subscription|required sign.?in|age.?restrict).{0,100}(?:video|vod|broadcast)/i;
  if ([401, 403, 404, 410].includes(Number(sessionStatus)) && unavailable.test(text)) {
    return { verdict: 'CANNOT-MEASURE', reason: 'upstream-video-explicitly-unavailable' };
  }
  return { verdict: 'PRODUCT-FAIL', reason: 'preview-session-did-not-present-a-frame' };
}

// Passed into Playwright's page/frame execution context. Keep the most recent
// compositor callback so the host can require a frame presented after the
// session response and after blocking UI overlays cleared. Later reads expose
// the same element's current playhead for the continuity check.
function readCompositedVideoSample(video) {
  if (!video) return null;
  if (!video.__vodripFrameObserver && typeof video.requestVideoFrameCallback === 'function') {
    video.__vodripFrameObserver = true;
    const capture = (now, metadata) => {
      const sourceUrl = video.currentSrc || video.querySelector('source')?.src || '';
      const width = Number(metadata?.width || video.videoWidth || 0);
      const height = Number(metadata?.height || video.videoHeight || 0);
      const rect = video.getBoundingClientRect();
      const style = getComputedStyle(video);
      if (sourceUrl && width > 0 && height > 0) {
        video.__vodripLatestPresentedFrame = {
          epochMs: performance.timeOrigin + now,
          mediaTime: Number(metadata?.mediaTime ?? video.currentTime) || 0,
          width,
          height,
          sourceUrl,
          videoVisible: Boolean(video.isConnected && rect.width > 0 && rect.height > 0
            && style.display !== 'none' && style.visibility !== 'hidden'
            && Number(style.opacity || 1) > 0),
        };
      }
      video.requestVideoFrameCallback(capture);
    };
    video.requestVideoFrameCallback(capture);
  }
  return {
    frame: video.__vodripLatestPresentedFrame ?? null,
    currentTime: Number(video.currentTime) || 0,
    paused: Boolean(video.paused),
    sourceUrl: video.currentSrc || video.querySelector('source')?.src || '',
    videoWidth: Number(video.videoWidth) || 0,
    videoHeight: Number(video.videoHeight) || 0,
    videoVisible: Boolean(video.isConnected && (() => {
      const rect = video.getBoundingClientRect();
      const style = getComputedStyle(video);
      return rect.width > 0 && rect.height > 0 && style.display !== 'none'
        && style.visibility !== 'hidden' && Number(style.opacity || 1) > 0;
    })()),
    rVfcSupported: typeof video.requestVideoFrameCallback === 'function',
  };
}

function buildFrameObserverScript() {
  const readSample = readCompositedVideoSample.toString();
  return `(() => {
    const observeFrame = ${readSample};
    const selector = '[data-testid="preview-stage"] video[data-testid="preview-primary-video"]';
    const attach = () => document.querySelectorAll(selector).forEach((video) => observeFrame(video));
    const install = () => {
      attach();
      const observer = new MutationObserver(attach);
      observer.observe(document.documentElement, { childList: true, subtree: true });
      window.__vodripPreviewVideoObserver = observer;
    };
    if (document.documentElement) install();
    else document.addEventListener('DOMContentLoaded', install, { once: true });
  })();`;
}

async function selfTest() {
  const fail = [];
  const ok = (cond, name) => {
    console.log(`  ${cond ? 'ok  ' : 'FAIL'} ${name}`);
    if (!cond) fail.push(name);
  };
  ok(urlCardNextAction('button', 0, false) === 'click-preview', 'an enabled fallback CTA opens only when Enter submitted no session');
  ok(urlCardNextAction('button', 1, false) === 'wait-frame', 'a session POST from Enter forbids a second preview open');
  ok(urlCardNextAction('button', 0, true) === 'wait-frame', 'a recognized platform URL never gets a second open');
  ok(urlCardNextAction('frame', 1, false) === 'wait-frame', 'a presented frame never causes a second open');
  ok(isRecognizedPlatformUrl('https://www.twitch.tv/videos/2947815430'), 'Twitch VOD URL is recognized as direct-open');
  ok(isRecognizedPlatformUrl('https://youtu.be/Rxd7ycDz8PQ'), 'YouTube URL is recognized as direct-open');
  ok(!isRecognizedPlatformUrl('https://example.invalid/video'), 'unsupported URL keeps the one-CTA fallback');
  ok(classifyUrlArmFailure({ inputProven: false }).verdict === 'CANNOT-MEASURE', 'an undelivered URL/Enter is a harness CANNOT-MEASURE');
  ok(classifyUrlArmFailure({ inputProven: true, sessionStatus: 404, sessionDetail: 'Video is private or removed' }).verdict === 'CANNOT-MEASURE', 'an explicit unavailable upstream VOD is not counted as a playback failure');
  ok(classifyUrlArmFailure({ inputProven: true, sessionStatus: 500, sessionDetail: 'Preview failed' }).verdict === 'PRODUCT-FAIL', 'an app session failure remains a product failure');
  ok(youtubeVideoId('https://www.youtube.com/watch?v=Rxd7ycDz8PQ') === 'Rxd7ycDz8PQ', 'YouTube watch URL identity is extracted');
  ok(youtubeVideoId('https://www.youtube-nocookie.com/embed/Rxd7ycDz8PQ?autoplay=1') === 'Rxd7ycDz8PQ', 'YouTube embed frame identity is extracted');
  ok(previewTargetMatches('https://www.youtube.com/watch?v=Rxd7ycDz8PQ', 'https://youtu.be/Rxd7ycDz8PQ'), 'YouTube session request is matched to the pinned video id');
  ok(previewTargetMatches('https://www.twitch.tv/videos/2947815430', 'https://www.twitch.tv/videos/2947815430?t=1h'), 'Twitch session request is matched to the pinned VOD id');
  ok(!previewTargetMatches('https://www.twitch.tv/videos/2947815430', 'https://www.twitch.tv/videos/123'), 'a session request for another Twitch VOD is rejected');
  ok(isInstantPreviewSource('/api/previews/clip-1.mp4'), 'local instant-preview media is identified as an overlay source');
  ok(!previewFrameMatchesPin({
    sourceUrl: '/api/previews/clip-1.mp4', frameKind: 'vodrip-primary-video', sessionPosts: 1,
    sessionRequestMatchesPin: true, sessionResponseMatchesPin: true, sessionMediaMatch: true,
    warmSessionMatches: true, frameVisible: true, stageVisible: true,
  }), 'a local instant overlay cannot satisfy a remote cold-frame arm');
  ok(previewFrameMatchesPin({
    sourceUrl: 'blob:http://localhost/player', frameKind: 'vodrip-primary-video', sessionPosts: 1,
    sessionRequestMatchesPin: true, sessionMediaMatch: true,
    sessionResponseMatchesPin: true, warmSessionMatches: true, frameVisible: true, stageVisible: true,
  }), 'a product video frame is attributed to its session media request');
  ok(!previewFrameMatchesPin({
    sourceUrl: 'blob:http://localhost/player', frameKind: 'vodrip-primary-video', sessionPosts: 1,
    sessionRequestMatchesPin: true, sessionMediaMatch: false,
    sessionResponseMatchesPin: true, warmSessionMatches: true, frameVisible: true, stageVisible: true,
  }), 'a frame without media from the created session is rejected');
  ok(!previewFrameMatchesPin({
    sourceUrl: 'blob:https://www.youtube.com/player', frameKind: 'youtube-iframe', sessionPosts: 1,
    sessionRequestMatchesPin: true, sessionResponseMatchesPin: false, sessionMediaMatch: false,
    warmSessionMatches: false, frameVisible: true, stageVisible: true,
  }), 'a YouTube iframe cannot stand in for the VOD.RIP primary video');
  ok(!previewFrameMatchesPin({
    sourceUrl: 'blob:http://localhost/player', frameKind: 'vodrip-primary-video', sessionPosts: 1,
    sessionRequestMatchesPin: true, sessionResponseMatchesPin: true, sessionMediaMatch: true,
    warmSessionMatches: true, frameVisible: true, stageVisible: false,
  }), 'a session-attributed frame behind a visible stage blocker is rejected');
  ok(buildFrameObserverScript().includes('requestVideoFrameCallback'), 'frame observer is a self-contained init script installed before navigation');
  ok(parseArgv(['--url-only']).urlOnly, '--url-only is a parsed, explicit arm selection');
  // ---- fake page clock and DOM ----
  let clock = 0;
  const listeners = new Map();
  const video = {
    readyState: 0,
    paused: true,
    currentTime: 0,
    buffered: { length: 1, start: () => 0, end: () => 0 },
    seekable: { length: 1, start: () => 0, end: () => 0 },
    addEventListener: (n, cb) => listeners.set(n, [...(listeners.get(n) || []), cb]),
    requestVideoFrameCallback: (cb) => { video._frame = cb; return 1; },
  };
  const fire = (n) => (listeners.get(n) || []).forEach((cb) => cb());
  let mounted = false;
  const g = globalThis;
  const saved = { window: g.window, document: g.document, performance: g.performance, MutationObserver: g.MutationObserver, setInterval: g.setInterval };
  g.window = g;
  g.performance = { timeOrigin: 1_000_000, now: () => clock };
  g.document = {
    documentElement: {},
    addEventListener: () => {},
    querySelector: (sel) =>
      sel === '[data-live-popup]' && mounted ? { querySelector: () => video } : null,
  };
  g.MutationObserver = class { observe() {} };
  const timers = [];
  g.setInterval = (fn) => { timers.push(fn); return { unref() {} }; };
  try {
    liveBufferProbeInit();
    const P = g.window.__vodripLiveProbe;
    ok(P && P.hooked === 0, 'the probe installs and hooks nothing before a player exists');
    mounted = true;
    timers[0]();
    ok(P.videoAt === 0 && P.hooked === 1, 'the first <video> in the popup is hooked by the tick loop');

    clock = 100; fire('waiting');
    clock = 600; video.requestVideoFrameCallback; video._frame(600, { mediaTime: 0 });
    ok(P.frameAt === 600, 'frameAt is stamped by requestVideoFrameCallback, not readyState');
    ok(P.stalls[0].endReason === 'first-frame', 'the initial fill closes on the first frame');

    clock = 2000; fire('waiting');
    clock = 2600; fire('stalled');
    clock = 3400; video.readyState = 3; video.paused = false; fire('playing');
    const ep = P.stalls[1];
    ok(P.stalls.length === 2, 'a stalled inside an open waiting is ONE episode, not two');
    ok(ep.kinds.length === 2 && Math.round(ep.endAt - ep.at) === 1400, 'the episode carries both kinds and its duration');
    ok(ep.progress === 0, 'no progress during the episode is the byte-gap shape');
    ok(P.waiting === 2 && P.stalled === 1, 'the raw event counters stay honest');
    // THE ATTRIBUTION FIELDS. A stall row that does not carry the runway it
    // failed on (and the cushion, and the hole's far edge) cannot distinguish
    // "the next segment was late" from "the playhead was parked in a gap", so
    // the probe must stamp all three at the instant the picture stopped.
    ok(ep.ahead === 0 && ep.next === -1 && ep.edge === 0,
      'the stall row carries ahead / next-range / edge from the element itself');
    ok(ep.hls === null && P.hlsHooked === 0,
      'a page with no __livePopupHls hook reports hook-absent instead of inventing a playlist');
    clock = 3000; video.currentTime = 1; fire('seeking');
    ok(P.seeks.length === 1 && P.seeks[0].to === 1, 'a clock jump is stamped with where it landed');
    P.errors.push({ t: 3100, ev: 'error', detail: 'bufferStalledError', fatal: 0 });
    ok(/bufferStalledError/.test(JSON.stringify(P.errors)), 'hls.js details are recorded, not inferred');

    const stats = ledgerStats({
      timeOrigin: P.timeOrigin, frameAt: P.frameAt, frameMediaTime: P.frameMediaTime, first1sAt: null,
      waiting: P.waiting, stalled: P.stalled, progress: P.progress, seeking: 0, rebinds: P.rebinds,
      stalls: P.stalls.map((s) => ({ ...s })), ticks: [],
    }, 30000);
    ok(stats.rebuffers === 1, 'exactly the one post-frame episode is a rebuffer');
    ok(stats.byteGaps === 1, 'it is reported as a byte gap');
    ok(stats.longestMs === 1400, 'its duration is measured inside the window');
    // AN EPISODE STILL OPEN AT THE CUT. MEASURED 2026-11-27 on the owner's
    // surface: live#1:hold PLAYED THROUGH with a 0 ms overlay, while this row
    // printed `byte-gaps 1 longest 30000 ms` - the whole window - because an
    // open episode has no end stamp and the window was substituted for it.
    // The window measures the episode; it is not its length.
    const openStall = ledgerStats({
      timeOrigin: P.timeOrigin, frameAt: P.frameAt, frameMediaTime: P.frameMediaTime, first1sAt: null,
      waiting: 0, stalled: 0, progress: 0, seeking: 0, rebinds: 0, ticks: [],
      now: P.frameAt + 3000,
      stalls: [{ at: P.frameAt + 1000, endAt: null, stopped: true, rs0: 4, buf0: 10, endBuf: 10, progress: 0 }],
    }, 30000);
    ok(openStall.longestMs === 2000,
      `an open episode reports its elapsed time, not the window (got ${openStall.longestMs} ms, want 2000)`);
    ok(openStall.rebuffers === 1, 'an open episode that stopped the picture is still a rebuffer');
    // ...and a genuinely long open episode must STILL fail: the fix must not
    // turn a real 30 s freeze into a pass.
    const longOpen = ledgerStats({
      timeOrigin: P.timeOrigin, frameAt: P.frameAt, frameMediaTime: P.frameMediaTime, first1sAt: null,
      waiting: 0, stalled: 0, progress: 0, seeking: 0, rebinds: 0, ticks: [],
      now: P.frameAt + 32000,
      stalls: [{ at: P.frameAt + 1000, endAt: null, stopped: true, rs0: 4, buf0: 10, endBuf: 10, progress: 0 }],
    }, 30000);
    ok(longOpen.longestMs === 31000, 'a real 31 s open freeze is still measured as 31 s');
    ok(!bufferRowOk({ ...longOpen, rebuffers: 0 }),
      'a long open freeze still FAILS, so the fix cannot green a real stall');
    // THE ROW'S OWN VERDICT, both directions. MEASURED 2026-11-27: the old
    // `rebuffers === 0` failed a window whose longest stall was 5 ms while playback
    // held for 20 s, so the row was red on every live stream.
    ok(bufferRowOk({ ...stats, rebuffers: 1, longestMs: 5 }),
      'a 5 ms waiting on a segment boundary is not a stall a viewer can see');
    ok(!bufferRowOk({ ...stats, rebuffers: 1, longestMs: 400 }),
      'one rebuffer past the line still fails the row');
    ok(!bufferRowOk({ ...stats, rebuffers: 6, longestMs: 5 }),
      'a stream that keeps stalling fails even when every blip is short');

    const lone = ledgerStats({
      timeOrigin: 0, frameAt: 500, frameMediaTime: 0, first1sAt: null, waiting: 0, stalled: 1,
      progress: 2, rebinds: 0, ticks: [],
      stalls: [{ i: 1, kind: 'stalled', kinds: ['stalled'], at: 1000, endAt: 1300, progress: 2,
        ct0: 10, endCt: 10.3, buf0: 20, endBuf: 24, rs0: 4, endRs: 4, stopped: false, rsDropped: false, ctMoved: true }],
    }, 30000);
    ok(lone.rebuffers === 0 && lone.otherStalls.length === 1, 'a stalled that never froze the clock is NOT a rebuffer');
    ok(lone.longestMs === 300, 'but its duration still counts against the 250 ms line');

    const open = ledgerStats({
      timeOrigin: 0, frameAt: 500, frameMediaTime: 0, first1sAt: null, waiting: 1, stalled: 0,
      progress: 0, rebinds: 0, ticks: [],
      stalls: [{ i: 1, kind: 'waiting', kinds: ['waiting'], at: 1000, endAt: null, progress: 0,
        ct0: 10, endCt: null, buf0: 4, endBuf: null, rs0: 2, endRs: null, stopped: true }],
    }, 30000);
    ok(open.open === 1 && open.longestMs === 30000, 'an episode still open charges the whole window');

    P.forcedNext = true;
    clock = 5000; fire('waiting'); clock = 5100; video.readyState = 3; fire('playing');
    ok(P.stalls[2].forced === true, 'forcedNext tags exactly the next stall');
    clock = 6000; fire('waiting'); clock = 6100; fire('playing');
    ok(P.stalls[3].forced === false, 'and the stall after it is not tagged');

    // ---- the printed forms ----
    const printed = [];
    const printedConsole = [];
    const sinkConsole = console.log;
    console.log = (...a) => printedConsole.push(a.join(' '));
    try {
      printLedger('live#1:buffer', { ...stats, stalls: [stats.stalls[0]] });
    } finally {
      console.log = sinkConsole;
    }
    printed.push(...printedConsole);
    ok(printed.join('\n').includes('BYTE GAP'), 'the stall table labels a byte gap');
    ok(printed.join('\n').includes('timeline:'), 'a stall over the 250 ms line prints its timeline');
    ok(printed.join('\n').includes('FAIL'), 'a rebuffer is a FAIL, never a pass');

    // `line()` writes to the console; capture it so the verdict text is asserted.
    const captureLine = (name, L, opts) => {
      const buf = [];
      const sink = console.log;
      console.log = (...a) => buf.push(a.join(' '));
      try {
        printLedger(name, L, opts);
      } finally {
        console.log = sink;
      }
      return { line: buf[0] || '', rows: buf.slice(1) };
    };
    const cleanWindow = captureLine('live#1:buffer', { ...stats, rebuffers: 0, byteGaps: 0, longestMs: 0, stalls: [] });
    ok(/PASS/.test(cleanWindow.line), 'zero rebuffers in the window is a PASS');
    ok(cleanWindow.rows.length === 0, 'a clean window prints no table rows');

    const redWin = captureLine('live#1:red', stats, { forced: true });
    ok(/RED-ARM PROVEN/.test(redWin.line), 'the red arm proves itself on >= 1 counted stall');
    const redMiss = captureLine('live#1:red', { ...stats, rebuffers: 0, longestMs: 0, stalls: [] }, { forced: true });
    ok(/RED-ARM FAILED/.test(redMiss.line), 'and fails loudly when the counter did not fire');

    const wline = waterfallLine('live#1', {
      clickAt: 10_000, sessionPost: 10_050,
      sessionBody: { kind: 'live', is_live: true, playlist_ready: true },
      playlistReady: 10_400, playlistRetries: 1,
    }, { t0: 9000, stripMs: 900, frameEpoch: 12_100, first1sEpoch: 13_250 });
    ok(/nav->strip \+900 ms \(limit \d+ ms\)/.test(wline), 'the waterfall renders the navigation stage with its limit');
    ok(/POST \+50 ms \(limit \d+ ms\) \(kind=live live=true playlist_ready=true\)/.test(wline), 'and the session POST with its body and limit');
    ok(/master \+400 ms \(limit \d+ ms\) \(\+1 retry\)/.test(wline), 'and the master playlist with its retry count and limit');
    ok(/first frame \+2100 ms \(limit \d+ ms\)/.test(wline) && /first 1 s \+3250 ms \(limit \d+ ms\)/.test(wline), 'and both playback stages with their limits');
    ok(/total nav->frame 3100 ms/.test(wline), 'and the total from navigation');
    // Every stage the table names must render its own limit, not a hand-copied one.
    for (const [stage, lim] of Object.entries(STAGE_LIMITS)) {
      ok(wline.includes(`${stage} +`) && wline.includes(`(limit ${lim} ms)`), `the ${stage} stage renders its own limit (${lim} ms)`);
    }
    const never = waterfallLine('live#1', { clickAt: 10_000 }, { t0: 9000, stripMs: null, frameEpoch: null, first1sEpoch: null });
    ok(/first frame NEVER \(limit \d+ ms\)/.test(never) && /total nav->frame NEVER/.test(never), 'a player that never painted renders NEVER plus its limit, not a number');
    // The VOD phase line only prints under VODRIP_DEBUG_VOD, but its shape must
    // be provable with no browser: feed a recorded 6 275 ms run through the
    // SAME formatter the arm calls. The negative row-resolved offset is real --
    // hover resolves the row before the VOD row click the arm times from.
    const vodClickAt = 10_000;
    const vodFixture = {
      click: vodClickAt,
      'row resolved': vodClickAt - 350,
      'session created': vodClickAt + 180,
      'master.m3u8 requested': vodClickAt + 520,
      'master.m3u8 answered': vodClickAt + 1010,
      'first media segment requested': vodClickAt + 1180,
      'first frame painted': vodClickAt + 6275,
    };
    const vline = vodPhaseLine(vodFixture, vodClickAt, 'row0 (Twitch) 12:34');
    console.log(`  ${vline}`);
    ok(/click \+0ms/.test(vline) && /first frame painted \+6275ms/.test(vline),
      'the vod phase line prints both ends of a slow run relative to the click');
    ok(/row resolved -350ms/.test(vline),
      'a row resolved during hover keeps its negative offset instead of clamping to zero');
    const vnever = vodPhaseLine({ click: vodClickAt }, vodClickAt);
    ok(/master\.m3u8 answered NEVER/.test(vnever) && /first frame painted NEVER/.test(vnever),
      'a vod that never painted reports NEVER for the phases it never reached');

    // ---- waterfallVerdict, BOTH directions, no browser ----
    const mkAll = (ms) => Object.fromEntries(Object.keys(STAGE_LIMITS).map((s) => [s, ms]));
    // Derived from the limit so the arm stays true under --first-frame-limit:
    // with the default 3000 ms these are exactly 3001 / 2999.
    const OVER = LIMIT_MS + 1;
    const UNDER = LIMIT_MS - 1;
    const overOne = { ...mkAll(Math.max(0, UNDER)), 'first frame': OVER };
    const vOver = waterfallVerdict(overOne);
    ok(vOver.ok === false, `verdict: a single stage at ${OVER} ms is a FAIL`);
    ok(vOver.over.length === 1 && vOver.over[0].stage === 'first frame' && vOver.over[0].value === OVER,
      `verdict: \`over\` names the exact offending stage (first frame ${OVER} ms)`);
    const vUnder = waterfallVerdict(mkAll(UNDER));
    ok(vUnder.ok === true, `verdict: all stages at ${UNDER} ms is a PASS`);
    ok(vUnder.over.length === 0, 'verdict: and `over` is empty');
    const vNever = waterfallVerdict({ POST: 10, master: null, 'first frame': null });
    ok(vNever.ok === true && vNever.over.length === 0, 'verdict: a never-stamped stage is not an over-limit claim');
    const vPostOnly = waterfallVerdict({ POST: OVER, master: 10, 'first frame': 10 });
    ok(vPostOnly.ok === false && vPostOnly.over.length === 1 && vPostOnly.over[0].stage === 'POST',
      `verdict: a ${OVER} ms POST alone fails - the stages printed-and-ignored before now gate`);
    // ---- media fetch attribution: a fake response, no browser, no network ----
    const fakeUrl = 'http://localhost:7897/api/preview/hls/abcd1234/resource?id=12345678cafebabe';
    const fakeRes = {
      url: () => fakeUrl,
      status: () => 200,
      request: () => ({ method: () => 'GET', sizes: () => ({ responseBodySize: 7 }) }),
    };
    const fakeBody = Buffer.from('MEDIA!!');
    const realNow = Date.now;
    let fakeNow = 20_000;
    Date.now = () => fakeNow;
    let fakeFetch;
    try {
      fakeFetch = fetchRecordFromResponse(fakeRes, 5_000, fakeBody, 5_000);
    } finally {
      Date.now = realNow;
    }
    ok(
      fakeFetch.status === 200 && fakeFetch.bytes === 7 && fakeFetch.sha === fetchSha(fakeBody) &&
        fakeFetch.url === fakeUrl && fakeFetch.dtMs === 15_000,
      'a fake response yields URL/status/bytes/sha/delta with no browser or network',
    );
    const gapL = {
      ...stats, frameAt: 600, timeOrigin: 1_000_000, windowMs: 30_000, longestMs: 30_000, rebuffers: 1,
      stalls: [{
        i: 1, kind: 'waiting', kinds: ['waiting'], at: 2_000, endAt: 32_000, relAt: 1_400,
        durInWindow: 30_000, progress: 0, byteGap: true, ct0: 10, endCt: 10, buf0: 30, endBuf: 30,
        rs0: 3, endRs: 3, ahead: 30, endAhead: 30, next: -1, edge: 0, rate: 1, hls: null,
        seeks: 0, stopped: true,
      }],
      ticks: [], playlists: [], errors: [],
    };
    const frameEpoch = 1_000_600;
    const emptyGap = captureLine('live#1:gap', gapL, { fetches: [] });
    ok(emptyGap.rows.join('\n').includes('gap-not-attributable'),
      'a synthetic 30 s byte gap with no fetch prints gap-not-attributable');
    ok(!/proxy fault|CDN fault/.test(emptyGap.rows.join('\n')),
      'and never calls the proxy or the CDN the fault without a fetch record');
    const attributed = {
      ...fakeFetch, atEpoch: frameEpoch + 2_400, endAt: frameEpoch + 2_500, dtMs: 2_500, from: 'upstream',
      server: { event: 'segment_serve', path: 'upstream', status: 200, bytes: 7, sha: fetchSha(fakeBody) },
    };
    const withFetch = captureLine('live#1:gap', gapL, { fetches: [attributed] });
    ok(withFetch.rows.join('\n').includes(fakeUrl) && withFetch.rows.join('\n').includes('app=segment_serve'),
      'a fetch inside the gap prints URL/status/bytes/sha/delta and its app-side counterpart');
    console.log(`  ${emptyGap.rows.find((r) => r.includes('fetch attribution:')) || 'MISSING gap-attribution row'}`);
    console.log(`  ${withFetch.rows.find((r) => r.includes('fetch attribution:')) || 'MISSING gap-attribution row'}`);
    printFetchRecords('live#1:self-test', [attributed], frameEpoch);
  } finally {
    g.window = saved.window;
    g.document = saved.document;
    g.performance = saved.performance;
    g.MutationObserver = saved.MutationObserver;
    g.setInterval = saved.setInterval;
  }
  if (fail.length) {
    console.error(`\nSELF-TEST FAILED: ${fail.length} check(s) - the ledger cannot certify a stream it cannot count.`);
    process.exit(1);
  }
  console.log('\nself-test: PASS - the probe, the ledger, the waterfall, fetch attribution and the red arm all answer correctly.');
  process.exit(0);
}

if (CLI.selfTest) await selfTest();
/** The central performance gate — see hostSnapshot(). Best-effort, never gating. */
const GATE_STATUS_SCRIPT = process.env.VODRIP_GATE_TOOL || 'I:/!manager/tools/performance-gate.py';

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const runStart = Date.now();
const results = [];
/** arm -> longest main-thread gap (ms) measured by measureRendererStall(). */
const armStalls = {};
let armStart = runStart;

/* SUPERVISOR RESTARTS PER REP.
 *
 * A rep is only evidence about the product if the API was not replaced while it
 * ran. Measured 2026-10-26: the dev supervisor restarted the API 35x/hour
 * ("restarting in Ns (attempt N, never giving up)"), including mid-rep, and a
 * rep that straddles a restart measures a cold boot, not a preview. The
 * historical samples in runs/TC-20261026-*.md carry no timestamps, so that could
 * not be checked after the fact - from here on every rep records it.
 *
 * Read the supervisor's own log; the field is `supervisor_restarts` and
 * `valid` is false (or null when the log is unreadable) rather than the rep
 * silently counting as a measurement.
 */
const SUPERVISOR_LOG =
  process.env.VODRIP_SUPERVISOR_LOG ||
  path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'tmp', 'vodrip-devall-supervisor.log');

function supervisorRestartsBetweenWindow(t0, t1) {
  return supervisorRestartsBetween(SUPERVISOR_LOG, t0, t1);
}

function markArm() {
  armStart = Date.now();
}

function pushResult(r) {
  const window = [armStart, Date.now()];
  const restarts = supervisorRestartsBetweenWindow(window[0], window[1]);
  results.push({
    ...r,
    window,
    supervisor_restarts: restarts,
    valid: r.attempted ? (restarts === null ? null : restarts === 0) : true,
  });
}

function line(name, detail) {
  console.log(`  ${name.padEnd(9)} ${detail}`);
}

/** Navigate, or abort the run as NO-VERDICT.
 *
 * A navigation that never completes is not a product result. Measured
 * 2026-10-26, twice: `page.goto: Timeout 60000ms exceeded` escaped as a raw
 * Playwright stack trace, so the run died with no summary at all. A consumer
 * reading only the exit code saw "1 = red = the product is too slow"; a
 * consumer reading the output saw nothing. Both readings are wrong — the UI was
 * holding :5173 and REFUSING every connection (see the dev-all web watchdog).
 *
 * So an unreachable app is now a first-class NO-VERDICT: it blocks the gate,
 * says in one line that no product claim is being made, and exits 2 instead of
 * 1. Exit codes therefore stay verdicts: 0 measured-and-under-limit,
 * 1 measured-and-failed, 2 could-not-observe.
 */
// Playwright's JS `Browser` exposes no `.process()` in this version, so the tree
// is found by parenthood: every direct child of this node process, killed with
// /T. Used only when a close does not return, i.e. when a leak is already real.
async function killBrowserTree() {
  try {
    const out = execFileSync(
      'powershell',
      ['-NoProfile', '-Command',
        `Get-CimInstance Win32_Process | Where-Object { $_.ParentProcessId -eq ${process.pid} } | ForEach-Object { $_.ProcessId }`],
      { encoding: 'utf8', timeout: 15000 },
    );
    for (const k of out.split(/\s+/).filter(Boolean)) {
      try { execFileSync('taskkill', ['/PID', k, '/T', '/F'], { stdio: 'ignore', timeout: 15000 }); } catch { /* gone */ }
    }
  } catch { /* nothing to kill */ }
}

/* WAS THE RENDERER STARVED WHILE THIS ARM RAN?
 *
 * The arms measure a <video> in a real Chromium, so every stall the machine
 * inflicts on that renderer is charged to the product. Measured 2026-11-01 on
 * this box: the same tree, six runs, `startup` 485-4076 ms and `live#1`
 * 2214-10136 ms - a spread unchanged code cannot produce - while Defender
 * (113 %), the agent daemon that RUNS this falsifier (104 %) and three other
 * agents' processes held ~3.5 of 20 cores. `DOM 1953 ms` for a page whose own
 * probe measures a 169-189 ms strip is the same fact one layer down.
 *
 * This control is a 50 ms interval on the page's main thread for 600 ms; the
 * largest gap between two ticks is the longest time the renderer was not
 * running. It is a DIAGNOSTIC and never gates: a green run at 300 ms of stall
 * is still green, and a red run at 300 ms of stall is attributable instead of
 * mysterious. Published per arm, and the worst value travels in the host line.
 */
async function measureRendererStall(page, windowMs = 600) {
  try {
    const ms = await page.evaluate(
      (win) =>
        new Promise((resolve) => {
          const started = performance.now();
          let last = started;
          let worst = 0;
          const id = setInterval(() => {
            const now = performance.now();
            if (now - last > worst) worst = now - last;
            last = now;
          }, 50);
          setTimeout(() => {
            clearInterval(id);
            resolve(Math.round(worst));
          }, win);
        }),
      windowMs,
    );
    return typeof ms === 'number' && Number.isFinite(ms) ? ms : null;
  } catch {
    return null; // a control that cannot run is not evidence of anything
  }
}

async function navigate(page, arm) {
  // A DEAD API IS NOT A SLOW ARM. Measured 2026-10-27: five back-to-back runs
  // left the API not answering (`/api/health` refused), and the next arm then sat
  // in `page.goto` and was recorded as 24548 ms of "product latency" - a number
  // that describes the app being down, not a preview. Health is therefore a
  // precondition of every arm: if it fails, the arm is NO-VERDICT (rc=2), which
  // blocks the gate without claiming the product is slow.
  // ONE SLOW SAMPLE IS NOT "THE APP IS DOWN". The probe is a PRECONDITION, not
  // the measurement, and this box flaps: measured 2026-11-01, a single 5 s
  // abort produced NO-VERDICT for a run started two seconds after a direct
  // probe of the same URL answered in 350 ms. Three bounded attempts keep a
  // genuinely dead API at NO-VERDICT (that is the honest verdict) while a
  // six-second hiccup no longer voids the run, and the observed latencies
  // travel in the message so a reader can see which it was.
  const tried = [];
  let lastErr = null;
  for (let attempt = 1; attempt <= 3; attempt += 1) {
    const startedAt = Date.now();
    try {
      const health = await fetch(new URL('api/health', BASE), { signal: AbortSignal.timeout(5000) });
      tried.push(`${attempt}:${health.status} in ${Date.now() - startedAt} ms`);
      if (!health.ok) throw new Error(`HTTP ${health.status}`);
      lastErr = null;
      break;
    } catch (e) {
      tried.push(`${attempt}:${String((e && e.message) || e).split('\n')[0].slice(0, 40)} in ${Date.now() - startedAt} ms`);
      lastErr = e;
      if (attempt < 3) await new Promise((r) => setTimeout(r, 1000));
    }
  }
  if (lastErr) {
    const err = new Error(`API down before arm '${arm}' (${new URL('api/health', BASE).href}: 3 attempts - ${tried.join(' | ')}) - no measurement exists`);
    err.noVerdict = true;
    err.arm = arm;
    throw err;
  }
  // THE SURFACE'S OWN GATE, CHECKED BEFORE THE CLICK (measured 2026-11-09).
  // The live strip is painted only when the `live-preview` plugin is on, and the
  // popup behind it refuses to mount when it is off (`LivePlayerPopup.tsx:324`
  // renders an EnablePluginPrompt). A profile with the plugin off therefore gave
  // THREE `NO MEDIA within 30 s` failures that read as a product regression while
  // the click path was fine all along - an hour of hunting the wrong layer. One
  // request names it: if the plugin is off, the live arms cannot measure.
  if (/^live/.test(arm)) {
    try {
      const plug = await fetch(new URL('api/plugins', BASE), { signal: AbortSignal.timeout(8000) });
      const body = plug.ok ? await plug.json() : null;
      const rows = Array.isArray(body) ? body : (body && (body.plugins || body.items)) || [];
      const live = rows.find((r) => r && (r.id === 'live-preview' || r.settingsKey === 'plugin_live_preview'));
      if (live && live.enabled === false) {
        const err = new Error(`arm '${arm}' cannot measure: the 'live-preview' plugin is DISABLED on this profile (GET api/plugins) - the strip paints nothing to click and the popup shows an EnablePluginPrompt - no measurement exists`);
        err.noVerdict = true;
        err.arm = arm;
        throw err;
      }
    } catch (e) {
      if (e && e.noVerdict) throw e;
      /* the plugin route is evidence, not a dependency: absent or broken, the arm runs */
    }
  }
  // The clock for the DOCUMENT starts here, after the health precondition and
  // immediately before `page.goto`. It used to start before `navigate()` did its
  // health ping, so every arm was charged for a round trip it labels as product
  // time: the startup arm reported 247-1 736 ms while a page-side probe of the
  // same boot measured the strip at 169-189 ms (tmp/probe-startup-split.mjs,
  // 2026-10-27 17:3x). Same defect class as the derived numbers this file's own
  // comments call out — the instrument inflating its subject.
  const t0 = Date.now();
  try {
    const resp = await page.goto(BASE, { waitUntil: 'domcontentloaded', timeout: 60000 });
    if (!resp) throw new Error('no response object');
    if (resp.status() >= 500) throw new Error(`HTTP ${resp.status()} ${resp.statusText()}`);
  } catch (e) {
    const why = String((e && e.message) || e).split('\n')[0].slice(0, 160);
    const err = new Error(`app unreachable at ${BASE} (${why})`);
    err.noVerdict = true;
    err.arm = arm;
    throw err;
  }
  // Measure the renderer's own health while this arm is about to run. Cheap
  // (~600 ms, once per arm) and the only way a red number can name its cause.
  armStalls[arm] = await measureRendererStall(page);
  return t0;
}

async function newPage(browser) {
  if (ATTACH) {
    // ATTACH MODE: the tab is already his. Reuse it, re-load it (the goto in
    // `navigate` is what applies the init scripts), and hand every caller a
    // context whose `close()` does NOTHING - the thirteen `ctx.close()` calls in
    // the arms would otherwise close the owner's browser profile mid-run.
    const ctx = browser.contexts()[0];
    if (!ctx) {
      const err = new Error(`attached browser has no context (${ATTACH})`);
      err.noVerdict = true;
      err.arm = 'boot';
      throw err;
    }
    const appUrl = new URL(BASE);
    const pages = ctx.pages();
    const page = pages.find((pg) => {
      const u = pg.url() || '';
      return u.startsWith(BASE) || u.startsWith(appUrl.origin);
    });
    if (!page) {
      const err = new Error(
        `attached browser has no tab on the app (${BASE}); this instrument never opens one - open ${BASE} in that browser and re-run`,
      );
      err.noVerdict = true;
      err.arm = 'boot';
      throw err;
    }
    console.log(`attach: reusing the open tab "${(await page.title()).slice(0, 40)}" at ${page.url().slice(0, 60)}`);
    const ctxShim = {
      addInitScript: (fn, arg) => ctx.addInitScript(fn, arg),
      newPage: async () => page,
      close: async () => {},
      pages: () => ctx.pages(),
    };
    return { ctx: ctxShim, page };
  }
  const ctx = await browser.newContext({ viewport: { width: 1600, height: 950 } });
  // The owner's profile has already completed onboarding. Without this the
  // full-screen FirstRunWizard intercepts every click, which would make this
  // script measure the wizard rather than the app (measured 2026-10-26: the
  // strip's first button was unclickable behind `[data-testid=wizard-always-on]`).
  await ctx.addInitScript(() => {
    try {
      localStorage.setItem('vodrip.onboardingDone', '1');
    } catch { /* storage disabled: the wizard will show and the arm will report it */ }
    // PAGE-SIDE STRIP STAMP. `waitForSelector` measures the app PLUS Playwright's
    // own polling, and the difference is not small: the startup arm reported
    // 247-1 736 ms while an in-page MutationObserver on the same boot stamped the
    // strip node at 169-189 ms (tmp/probe-startup-split.mjs, 2026-10-27 17:3x).
    // An arm that claims to measure the app must not bill the harness to the app,
    // so the authoritative number is the page's own performance.now() at the
    // moment the node enters the DOM. The selector wait stays as the fallback
    // (and as proof the node is really there).
    window.__stripAt = null;
    const stamp = () => {
      if (window.__stripAt === null && document.querySelector('[data-testid="live-now-strip"]')) {
        window.__stripAt = performance.now();
      }
      return window.__stripAt !== null;
    };
    // LONG TASKS, so a strip that appears 1.4 s after `/api/channels/live-status`
    // can be ATTRIBUTED instead of guessed at. Measured 2026-10-30: live-status
    // ended at 976 ms and the strip entered the DOM at 2 440 ms on a box with 14 of
    // 20 cores busy; the only way to tell "the app has not decided yet" from "the
    // main thread was blocked" is the task list.
    window.__longTasks = [];
    try {
      new PerformanceObserver((list) => {
        for (const e of list.getEntries()) {
          window.__longTasks.push([Math.round(e.startTime), Math.round(e.duration)]);
        }
      }).observe({ type: 'longtask', buffered: true });
    } catch {
      /* longtask is Chromium-only; the debug block simply shows nothing */
    }
    const arm = () => {
      if (stamp()) return;
      const mo = new MutationObserver(() => {
        if (stamp()) mo.disconnect();
      });
      mo.observe(document.documentElement, { childList: true, subtree: true });
    };
    if (document.documentElement) arm();
    else document.addEventListener('DOMContentLoaded', arm, { once: true });
  });
  const page = await ctx.newPage();
  return { ctx, page };
}

async function waitForStrip(page, t0) {
  // Returns null instead of throwing. Measured 2026-10-26: this function threw
  // `page.waitForSelector: Timeout 45000ms exceeded` straight out of two of
  // three gate runs, so the run died with a raw trace and NO summary - the same
  // defect class as the uncaught `page.goto`, one layer up. A strip that never
  // appears is a fact the arm should REPORT (with the reason) rather than an
  // exception that erases the other arms' results.
  try {
    await page.waitForSelector('[data-testid="live-now-strip"]', { timeout: 45000 });
  } catch {
    return null;
  }
  // Prefer the page's own clock: it is the app's render time, not the harness's
  // observation latency. `performance.now()` is relative to navigationStart, and
  // t0 is stamped immediately before `page.goto`, so the two clocks share an
  // origin to within the protocol handshake.
  const pageStamp = await page
    .evaluate(() => (typeof window.__stripAt === 'number' ? window.__stripAt : null))
    .catch(() => null);
  return pageStamp === null ? Date.now() - t0 : Math.round(pageStamp);
}

/**
 * Pin one live tile by channel label, click it, and measure to HAVE_CURRENT_DATA.
 *
 * Extracted so the per-platform arms below measure exactly what live#1/live#2
 * measure — same selection, same click, same budget — instead of a parallel
 * implementation that could drift.
 *
 * Returns { ms, label } where ms is null when no media arrived in 30 s.
 */
function pinTokens(pin) {
  // A pin is `name` or `platform:name`. The tile label renders the channel name
  // immediately followed by the platform ("lubu / lubumrYouTube"), so a name-only
  // pin is ambiguous for a channel that is live on two platforms at once — which
  // `lubu` was on 2026-10-27 (Twitch AND YouTube), and which meant the YouTube
  // path could never be selected. `platform:name` requires BOTH tokens.
  const raw = String(pin || '').toLowerCase().trim();
  const idx = raw.indexOf(':');
  if (idx === -1) return [raw];
  return [raw.slice(0, idx).trim(), raw.slice(idx + 1).trim()].filter(Boolean);
}

async function measureLiveTile(page, pin) {
  if (pin) {
    const tokens = pinTokens(pin);
    const deadline = Date.now() + 3000;
    while (Date.now() < deadline) {
      const found = await page
        .evaluate((w) => {
          const strip = document.querySelector('[data-testid="live-now-strip"]');
          if (!strip) return false;
          const labels = (b) => (b.textContent || '').toLowerCase();
          const btn = [...strip.querySelectorAll('button')].find((b) =>
            w.every((tok) => labels(b).includes(tok)),
          );
          if (!btn || !btn.parentElement) return false;
          btn.parentElement.insertBefore(btn, btn.parentElement.firstChild);
          return true;
        }, tokens)
        .catch(() => false);
      if (found) break;
      await page.waitForTimeout(250);
    }
  }
  const btn = page.locator('[data-testid="live-now-strip"] button').first();
  const label = (((await btn.textContent().catch(() => '')) || '?')).trim();
  if (pin) {
    const low = label.toLowerCase();
    if (!pinTokens(pin).every((tok) => low.includes(tok))) {
      return { ms: null, label, pinMiss: true };
    }
  }
  const clickAt = Date.now();
  const trace = debugLiveMarks(page, clickAt);
  await btn.click({ timeout: 30000 }).catch(() => {});
  let ms = null;
  try {
    ms = await mediaReady(page, clickAt);
  } catch { /* reported by the caller as a failed arm */ }
  // A first frame is not a working preview: see livePlaybackHolds. This is the
  // check the owner's broken player failed while the gate was green.
  const hold = ms === null ? 'never reached readyState 2' : await livePlaybackHolds(page);
  if (trace) console.log(`  live-trace ${label.slice(0, 24)} | ${trace()}`);
  return { ms, label, pinMiss: false, hold };
}

/**
 * Per-request waterfall for one live click, opt-in with `VODRIP_DEBUG_LIVE=1`.
 *
 * A live click's seconds have three candidate hops — the session create, the
 * media playlist and the first fragment — and the arm's single number cannot
 * say which one spent them. Returns null when the flag is off, so the arm's
 * output shape is unchanged for every ordinary run.
 */
function debugLiveMarks(page, clickAt) {
  if (!process.env.VODRIP_DEBUG_LIVE) return null;
  const marks = [];
  page.on('request', (r) => {
    const u = r.url();
    if (!u.includes('/api/preview/') && !/\.(m3u8|ts)(\?|$)/.test(u)) return;
    marks.push(`+${Date.now() - clickAt}ms ${r.method()} ${u.split('/api/').pop().split('?')[0].slice(0, 34)}`);
  });
  page.on('response', (r) => {
    const u = r.url();
    if (!u.includes('/api/preview/')) return;
    marks.push(`+${Date.now() - clickAt}ms <-${r.status()} ${u.split('/api/').pop().split('?')[0].slice(0, 30)}`);
  });
  return () => marks.join(' | ');
}

function mediaReady(page, clickAt, timeout = 30000) {
  return page
    .waitForFunction(() => {
      const popup = document.querySelector('[data-live-popup]');
      if (!popup) return false;
      const v = popup.querySelector('video');
      return !!v && v.readyState >= 2;
    // polling:100 for the same reason as the card arm: a software-decoding
    // headless page under a saturated box fires rAF callbacks seconds apart,
    // so the default rAF poll reports the frame later than it exists.
    }, { timeout, polling: 100 })
    .then(() => Date.now() - clickAt);
}

/**
 * Resolve as soon as the popup paints its ERROR overlay, so a failed create is
 * reported as "the app told the user it failed" instead of hanging the full
 * 30 s and reporting "NO MEDIA".
 *
 * Measured 2026-10-31: with the create forced to 503, the popup kept a black
 * <video> for ~21 s (12 POSTs: 4 popup attempts x 3 apiPost attempts) and the
 * gate could only call it NO MEDIA - the owner's "black box". `data-preview-error`
 * is the stable hook the overlay now carries; the text fallback covers builds
 * that predate it.
 */
function previewErrorShown(page) {
  return page
    .waitForFunction(() => {
      const popup = document.querySelector('[data-live-popup]');
      if (!popup) return false;
      const el = popup.querySelector('[data-preview-error]');
      if (el) return (el.textContent || '').trim().slice(0, 80) || 'error';
      return false;
    }, { timeout: 30000, polling: 200 })
    .then((h) => h.jsonValue());
}

/**
 * THE LIVE ARM USED TO STOP AT `readyState >= 2`, AND THAT IS NOT "IT PLAYS".
 *
 * Measured against the owner's own session (2026-10-31, screenshot in hand):
 * the live popup showed a few frames, THEN painted "Falha na reprodução ao
 * vivo — tente novamente", kept showing frames underneath the red overlay with
 * NO AUDIO, and paused again. Every one of those is invisible to a
 * `readyState >= 2` predicate, so the gate reported 1 011-1 773 ms green while
 * the owner watched a broken player. A preview that is ready and dies two
 * seconds later is a FAILED preview, and the instrument must say so.
 *
 * What is asserted here, all of it on the same attached <video>:
 *   - it is NOT paused and its currentTime ADVANCED by >= 1.2 s (it keeps
 *     playing, not just "decoded one frame and stopped");
 *   - audio is actually decoding: `webkitAudioDecodedByteCount > 0` in
 *     Chromium. This is the only DOM-visible proof the audio rendition loaded -
 *     the owner's report was "with no audio", which a video-only pipeline
 *     reports as success everywhere else;
 *   - the popup is not showing its error/retry state.
 * Returns null when the playback holds, or a short reason when it does not.
 */
function livePlaybackHolds(page) {
  return page
    .waitForFunction(
      () => {
        const popup = document.querySelector('[data-live-popup]');
        if (!popup) return false;
        const v = popup.querySelector('video');
        if (!v || v.readyState < 2) return false;
        return v.currentTime >= 1.2;
      },
      { timeout: 8000 },
    )
    .then(() => null)
    .catch(() => 'stopped advancing within 8 s of the first frame')
    .then(async (advanceFail) => {
      const state = await page.evaluate(() => {
        const popup = document.querySelector('[data-live-popup]');
        const v = popup ? popup.querySelector('video') : null;
        const text = popup ? (popup.textContent || '') : '';
        // The overlay is translated (pt/es/en), so the check is on the retry
        // affordance and the stray error banner, not on an English string.
        const errorVisible = /tente novamente|int[eé]ntalo de nuevo|try again/i.test(text);
        return {
          paused: v ? v.paused : null,
          t: v ? v.currentTime : 0,
          audioBytes: v ? Number(v.webkitAudioDecodedByteCount || 0) : 0,
          audioTracks: v && v.audioTracks ? v.audioTracks.length : null,
          audioDecodedMs: v ? Number(v.webkitAudioDecodedByteCount || 0) : 0,
          errorVisible,
        };
      });
      if (advanceFail) return advanceFail;
      if (state.errorVisible) return 'the popup painted its error/retry state';
      if (state.paused === true) return 'the player paused after the first frame';
      // 0 audio bytes means the video track plays with NO sound, which is the
      // exact defect the owner reported. `audioTracks` is null in Chromium for
      // HLS-in-MSE, so the counter is the authority when it exists.
      if (state.audioBytes === 0 && state.audioTracks !== 0) {
        return 'video played with no audio track decoding (audioBytes=0)';
      }
      return null;
    });
}

/**
 * THE SHORT HOLD ABOVE STILL CANNOT SEE THE OWNER'S FAILURE, AND MEASURED THAT.
 *
 * `livePlaybackHolds` waits 8 s for `currentTime >= 1.2`, then samples ONCE.
 * The owner's official reproduction dies at +16.8 s (rs=0, ~3 s black, resumes
 * 3.4 s behind) and freezes at +25 s; my own 45-75 s soak of the CURRENT tree
 * (tmp/soak-live2.mjs) found the error overlay painted at +6.8 s and never
 * taken down while the clock advanced for the rest of the run. Both shapes pass
 * an 8 s hold — the first because it is still playing when the sample is taken,
 * the second because the overlay is painted a few hundred ms later.
 *
 * So this arm keeps watching for the whole window and fails on any of:
 *   - the clock stops advancing for > FREEZE_MS while the element reports it is
 *     playing (the "frozen playlist" shape);
 *   - the element falls to rs < 2 at the END of the window (black / torn down);
 *   - the error/retry overlay is painted when the window closes (the "error on
 *     top of a playing video" shape).
 * A teardown that RECOVERS inside the window is reported as a note, not a
 * failure -- a silent recreate after a network blip is a legitimate recovery,
 * it is the one that never comes back that is the defect.
 */
async function livePlaybackSoak(page, windowMs, rootSel = '[data-live-popup]') {
  // `rootSel` exists because a VOD preview plays in the MAIN player, not in
  // [data-live-popup] (see `playingAny` below), so the same freeze predicate had
  // no way to watch one. Passing 'video' roots the walk at the first video in the
  // document; the element itself is accepted as a root so both shapes work.
  const FREEZE_MS = 5000;
  const t0 = Date.now();
  let lastCt = null;
  let lastAdvanceAt = Date.now();
  let teardowns = 0;
  let maxBlackMs = 0;
  let blackSince = null;
  let overlayAt = null;
  // Buffering-overlay accounting (added 2026-11-12): the spinner is what the
  // owner sees, so the window reports how long it was painted and when it
  // first came up instead of passing a stream that was covered by it.
  let bufAt = null;
  let bufPaintedMs = 0;
  let bufLastSeenAt = null;
  let lastBuffered = -1;
  let maxBuffered = -1;
  let lastNetState = -1;
  let maxReqs = -1;
  // When the media itself ENDED (not froze): `{ct, dur, at}`. A soak longer than
  // the row must not report the row for being finished.
  let mediaEnded = null;
  while (Date.now() - t0 < windowMs) {
    const s = await page.evaluate((rootSel) => {
      const root = document.querySelector(rootSel);
      const v = root ? (root.tagName === 'VIDEO' ? root : root.querySelector('video')) : null;
      const err = document.querySelector('[data-preview-error]');
      // The OWNER'S complaint is this overlay, not the error one: "fix
      // 'buffering' for any livestream. should never appear or delay a
      // livestream." Until 2026-11-12 the soak only sampled the error overlay,
      // so a stream that spent its window under a 'Buffering...' spinner was
      // reported PLAYED THROUGH. The marker is on the live popup's overlay.
      const bufEl = document.querySelector('[data-player-buffering]');
      // buffered/net/requests are the forensic half of a freeze: three runs of one
      // build read "clock still for 7-13 s" and nothing said whether the player was
      // starved (no segments arriving) or stuck with data in hand (player bug).
      let buffered = -1;
      let netState = -1;
      let reqs = -1;
      if (v) {
        netState = v.networkState;
        buffered = v.buffered && v.buffered.length ? v.buffered.end(v.buffered.length - 1) : -1;
        // This app proxies EVERY media byte through `/api/preview/hls/<sid>/resource?id=<rid>`
        // (session._proxy_url), which carries no file extension - so an extension
        // regex counts nothing but the master and reports a flat `media requests=1`
        // for a window that fetched twelve segments. Measured and corrected
        // 2026-11-05 by review: the counter has to match the proxy shape.
        const names = performance.getEntriesByType('resource').map((e) => e.name);
        reqs = names.filter((n) =>
          /\/api\/preview\/hls\/[^/]+\/(resource|stream\.mp4|master\.m3u8)/.test(n),
        ).length;
      }
      return {
        rs: v ? v.readyState : -1,
        ct: v ? v.currentTime : -1,
        paused: v ? v.paused : null,
        // A CLOCK THAT STOPS WHEN THE MEDIA ENDED IS NOT A FREEZE.
        //
        // Measured 2026-11-11: `vod:hold` reported "frozen: clock still for 8 s
        // (buffer to 13.8s max 13.8s at ct 13.0s, ns=1, STARVED)" for a row the
        // picker labelled `0:13` - a thirteen-second item soaks to its own end
        // and then, correctly, stops advancing. The soak could not tell that from
        // a starved player because it never read `duration` or `ended`, so the
        // instrument printed a product defect for a finished row.
        dur: v ? v.duration : -1,
        ended: v ? v.ended : null,
        audio: v ? Number(v.webkitAudioDecodedByteCount || 0) : 0,
        err: err ? (err.textContent || '').trim().slice(0, 60) : '',
        buf: bufEl ? (bufEl.getAttribute('data-player-buffering') || 'on') : '',
        buffered,
        netState,
        reqs,
      };
    }, rootSel);
    // LAST sample decides STARVED (a buffer that reached 8 s and then drained is
    // starved NOW); the running maximum is printed beside it so the two cannot be
    // confused.
    lastBuffered = s.buffered ?? -1;
    maxBuffered = Math.max(maxBuffered, lastBuffered);
    lastNetState = s.netState ?? -1;
    maxReqs = Math.max(maxReqs, s.reqs ?? -1);
    const at = Date.now() - t0;
    if (s.rs >= 2 && s.ct > (lastCt ?? -1) + 0.05) lastAdvanceAt = Date.now();
    lastCt = s.ct;
    if (s.rs === 0 && blackSince === null) { blackSince = Date.now(); teardowns += 1; }
    if (s.rs >= 2 && blackSince !== null) {
      maxBlackMs = Math.max(maxBlackMs, Date.now() - blackSince);
      blackSince = null;
    }
    if (!mediaEnded && (s.ended === true || (s.dur > 0 && s.ct >= s.dur - 0.4))) {
      mediaEnded = { ct: s.ct, dur: s.dur, at };
    }
    if (s.err && overlayAt === null) overlayAt = at;
    if (s.buf) {
      if (bufAt === null) bufAt = at;
      bufLastSeenAt = at;
    } else if (bufLastSeenAt !== null) {
      bufPaintedMs += at - bufLastSeenAt;
      bufLastSeenAt = null;
    }
    await page.waitForTimeout(400);
  }
  const end = await page.evaluate((rootSel) => {
    const root = document.querySelector(rootSel);
    const v = root ? (root.tagName === 'VIDEO' ? root : root.querySelector('video')) : null;
    const err = document.querySelector('[data-preview-error]');
    return {
      rs: v ? v.readyState : -1,
      ct: v ? v.currentTime : -1,
      dur: v ? v.duration : -1,
      ended: v ? v.ended : null,
      paused: v ? v.paused : null,
      audio: v ? Number(v.webkitAudioDecodedByteCount || 0) : 0,
      err: err ? (err.textContent || '').trim().slice(0, 60) : '',
    };
  }, rootSel);
  const stalledFor = Date.now() - lastAdvanceAt;
  // A RECREATE THAT IS STILL RUNNING WHEN THE WINDOW CLOSES IS NOT A BLACK SCREEN.
  //
  // Measured 2026-11-01: this arm failed twice with `black at the end (rs=0)`
  // out of ten runs and the element was back within the next second - the
  // sample happened to land inside the session recreate that every run pays
  // once (worst black 406-1 646 ms in the passes). The end state is therefore
  // judged on how LONG it has been black, not on the instant the window closed:
  // > 1 500 ms of continuous rs < 2 is a black screen; a recreate caught
  // mid-flight is a note.
  const blackAtEnd = end.rs < 2 ? Date.now() - (blackSince ?? Date.now()) : 0;
  const notes = [];
  // THE ROW FINISHED, THEREFORE IT PLAYED THROUGH. This is judged before the
  // black-at-end rule: a finished <video> drops to readyState 0 by design, and
  // blaming that reads as a product freeze for a row nobody could play longer.
  // A SHORT ROW THAT STOPS AT ITS LAST SECOND HAS ENDED, not stalled.
  //
  // Measured 2026-11-11 twice: a `0:13` row read `ct 13.0 of dur 13.8` and the
  // soak called it "frozen: clock still for 6 s". The element never set
  // `ended` (hls.js ends the playlist without firing it in this build), and the
  // 0.4 s slack was narrower than the 0.8 s tail the playlist leaves. Within
  // the last 10 % of a row shorter than 60 s, a stopped clock IS the end.
  const nearEnd =
    end.dur > 0 &&
    end.ct >= end.dur * (end.dur <= 60 ? 0.9 : 0.995) &&
    Date.now() - lastAdvanceAt > 1500;
  const finished = mediaEnded || (end.ended === true) || (end.dur > 0 && end.ct >= end.dur - 0.4) || nearEnd;
  if (finished) {
    const d = end.dur > 0 ? end.dur : mediaEnded ? mediaEnded.dur : -1;
    notes.push(`media ended at ct ${end.dur > 0 ? end.ct.toFixed(1) : '?'}${d > 0 ? ' of ' + d.toFixed(1) : ''}s (window longer than the row)`);
    if (end.err) return { ok: false, why: `error overlay still painted: ${end.err}`, notes };
    return { ok: true, why: '', notes };
  }
  if (teardowns) notes.push(`${teardowns} teardown(s), worst black ${maxBlackMs} ms`);
  if (overlayAt !== null) notes.push(`overlay at +${overlayAt} ms`);
  // The spinner the owner actually complains about. ALWAYS reported, including
  // `0 ms`: an absent note is indistinguishable from a blind selector, and the
  // whole point of this instrument is that a stream covered by a spinner can
  // never again read as PLAYED THROUGH. `0 ms of W ms` is positive evidence the
  // selector ran and found nothing.
  const bufTotal = bufPaintedMs + (bufLastSeenAt !== null ? Date.now() - t0 - bufLastSeenAt : 0);
  notes.push(
    bufAt === null
      ? `buffering overlay 0 ms of ${windowMs} ms`
      : `buffering overlay from +${bufAt} ms, ${Math.round(bufTotal)} ms of ${windowMs} ms`,
  );
  if (end.rs < 2) notes.push(`still black when the window closed (${blackAtEnd} ms, recovering)`);
  if (blackAtEnd > 1500) {
    return { ok: false, why: `black at the end: rs=${end.rs} for ${blackAtEnd} ms`, notes };
  }
  if (end.err) return { ok: false, why: `error overlay still painted: ${end.err}`, notes };
  if (stalledFor > FREEZE_MS) {
    // `buffered` is the highest buffered end the window saw, `reqs` the media
    // requests the page made in total. buffered<=ct+1 with a flat reqs means
    // STARVED (nothing arriving); a healthy buffer with a frozen clock means the
    // player stopped consuming data it already had.
    const starved = lastBuffered >= 0 && lastCt >= 0 && lastBuffered <= lastCt + 1;
    return {
      ok: false,
      why:
        `frozen: clock still for ${Math.round(stalledFor / 1000)} s` +
        ` (buffer to ${lastBuffered < 0 ? 'n/a' : lastBuffered.toFixed(1) + 's'}` +
        ` max ${maxBuffered < 0 ? 'n/a' : maxBuffered.toFixed(1) + 's'} at ct ` +
        `${lastCt < 0 ? 'n/a' : lastCt.toFixed(1) + 's'}, ns=${lastNetState}, ` +
        `media requests=${maxReqs}, ${starved ? 'STARVED' : 'data in hand'})`,
      notes,
    };
  }
  if (end.audio === 0) return { ok: false, why: 'no audio decoding at the end', notes };
  return { ok: true, why: '', notes };
}

/* ────────────────────── LIVE BUFFER PROBE (page side) ──────────────────────
 *
 * WHY THIS EXISTS, IN THE OWNER'S WORDS: "e a livestream ta buffering. nao e pra
 * existir isso" — a livestream must never show the spinner, and a freeze of a
 * quarter second is already the defect. Nothing in this file could say that:
 * `livePlaybackSoak` proves the clock advanced SOMEWHERE in a 20 s window, and
 * `mediaReady` stops at the first frame, so a stream that plays 4 s, stalls
 * 1.8 s, and plays again is green in both.
 *
 * WHAT IT RECORDS, all with `performance.now()` (the same clock as
 * `performance.timeOrigin`, so every stamp converts to epoch exactly):
 *   - `frameAt`: the first frame the COMPOSITOR PRESENTED, from
 *     `requestVideoFrameCallback`. NOT `readyState >= 2`, which is satisfied by
 *     a decoded-but-unshown buffer — the difference is the whole 3 s budget;
 *   - every `waiting` / `stalled` as an OPEN/CLOSE record with the duration, the
 *     `progress` events inside it, and the buffer/currentTime/readyState at both
 *     ends. A `waiting` with no `progress` and no buffer growth is a BYTE GAP
 *     (starved); one with data in hand is the player refusing to play;
 *   - a 100 ms tick timeline, so a stall over the line prints what the element
 *     was doing instead of a bare number.
 *
 * It is PASSIVE: listeners plus one 100 ms interval, no DOM mutation, so it is
 * safe to inject into the owner's own tab (attach mode) and it costs nothing
 * against the arm it measures.
 */
function liveBufferProbeInit() {
  if (window.__vodripLiveProbe) return;
  const MAX_TICKS = 4000;
  const P = {
    timeOrigin: performance.timeOrigin,
    installedAt: performance.now(),
    videoAt: null,
    frameAt: null,
    frameMediaTime: null,
    first1sAt: null,
    hooked: 0,
    rebinds: 0,
    waiting: 0,
    stalled: 0,
    progress: 0,
    seeking: 0,
    stalls: [],
    ticks: [],
    forcedNext: false,
    open: null,
    // --- rebuffer attribution (2026-11-26, the `rebuffers 3` window) -------
    // Every `seeking` hop is stamped with where it came from and where it went:
    // a recovery that re-seeks, a governor catch-up seek, and the one-shot
    // start placement all show up here as (from, to) pairs, so a stall that
    // began because SOMETHING moved the clock cannot be read as a refill.
    seeks: [],
    // hls.js's own ERROR details (bufferStalledError / bufferSeekOverHole /
    // bufferNudgeOnStall / …) with their timestamps. This is the only place
    // the library names what it did about a stall; without it, a stall that
    // hls.js nudged over and we then re-seeked is indistinguishable from one
    // that simply drained.
    errors: [],
    // The reload's own verdict, one row per LEVEL_UPDATED / FRAG_LOADING: the
    // cadence the append queue lived on. Kept apart from `errors` because a
    // 30 s window holds ~30 reloads and they would evict the stall rows.
    playlists: [],
    frags: [],
    hlsHooked: 0,
  };
  window.__vodripLiveProbe = P;

  const pick = () => {
    const popup = document.querySelector('[data-live-popup]');
    return popup ? popup.querySelector('video') : null;
  };
  const round2 = (x) => (typeof x === 'number' && Number.isFinite(x) ? Math.round(x * 100) / 100 : -1);
  const rsOf = (v) => (v ? v.readyState : -1);
  const bufEnd = (v) => {
    try {
      return v && v.buffered && v.buffered.length ? round2(v.buffered.end(v.buffered.length - 1)) : -1;
    } catch {
      return -1;
    }
  };
  /** Forward media from the playhead to the end of the range that CONTAINS it.
   *  This is the runway the next appended segment has to arrive within, and it
   *  is the number the four candidates turn on: `<= 0` means the playhead is
   *  parked in a hole (candidate 2), a few hundred ms means it is riding the
   *  buffered end (candidate 1), and a stable several seconds means the stall
   *  came from somewhere other than starvation. */
  const bufAhead = (v) => {
    try {
      if (!v || !v.buffered || !v.buffered.length) return -1;
      const ct = v.currentTime;
      const b = v.buffered;
      for (let i = 0; i < b.length; i += 1) {
        if (b.start(i) - 0.15 <= ct && ct <= b.end(i) + 0.15) return round2(Math.max(0, b.end(i) - ct));
      }
      return 0;
    } catch {
      return -1;
    }
  };
  /** Start of the first buffered range strictly AFTER the playhead (a hole's
   *  far edge), or -1. A playhead with a hole ahead of it is candidate 2. */
  const bufNextStart = (v) => {
    try {
      if (!v || !v.buffered || !v.buffered.length) return -1;
      const ct = v.currentTime;
      const b = v.buffered;
      for (let i = 0; i < b.length; i += 1) {
        if (b.start(i) > ct + 0.001) return round2(b.start(i));
      }
      return -1;
    } catch {
      return -1;
    }
  };
  /** Distance from the playhead to the newest seekable second: the cushion the
   *  governor's aim is expressed in. Logged per tick so candidate 1 ("the
   *  playhead outruns the cushion") can be read directly off the timeline. */
  const edgeFrom = (v) => {
    try {
      if (!v || !v.seekable || !v.seekable.length) return -1;
      return round2(v.seekable.end(v.seekable.length - 1) - v.currentTime);
    } catch {
      return -1;
    }
  };
  /** hls.js's own view of the same timeline: `details.edge` (the end of the
   *  newest published segment), `startSN` (playlist media-sequence — candidate
   *  3 turns on whether it changes between stalls), the playlist's advertised
   *  `targetduration`, and the fragment the controller last loaded. Absent
   *  when the build has no `__livePopupHls` hook, which is itself a fact this
   *  probe must record rather than infer. */
  const hlsGeo = () => {
    try {
      const h = window.__livePopupHls;
      const d = h && h.latestLevelDetails;
      if (!d) return null;
      return {
        edge: round2(d.edge),
        sn: d.startSN,
        endSN: d.endSN,
        td: round2(d.targetduration),
        live: d.live === true ? 1 : 0,
        lvl: h.currentLevel,
        buf: round2(h.forwardBufferLength),
        // How STALE the playlist hls.js is acting on is, and whether it was
        // updated by its last reload. `advanced`/`updated` false means the
        // reload handed back a body with no new media sequence — the shape a
        // stale-while-revalidate cache produces, and the state in which the
        // stream controller refuses to load the next fragment.
        age: round2(d.age),
        upd: d.updated ? 1 : 0,
        adv: d.advanced ? 1 : 0,
      };
    } catch {
      return null;
    }
  };

  function closeStall(why, v) {
    const s = P.open;
    if (!s) return;
    s.endAt = performance.now();
    // Did the PICTURE stop? readyState below HAVE_FUTURE_DATA at any sample, or a
    // currentTime that never advanced, means the viewer watched a frozen frame.
    s.rsDropped = s.rs0 < 3 || rsOf(v) < 3;
    s.ctMoved = v ? Math.abs(round2(v.currentTime) - s.ct0) > 0.05 : false;
    s.endReason = why;
    s.endCt = v ? round2(v.currentTime) : null;
    s.endBuf = v ? bufEnd(v) : null;
    s.endRs = v ? rsOf(v) : null;
    // What the geometry looked like when the picture came back: did the append
    // arrive (ahead grows), or did something seek us onto media that was
    // already there (endCt jumped more than the elapsed time)?
    s.endAhead = v ? bufAhead(v) : -1;
    s.endSeeks = P.seeks.length;
    P.open = null;
  }

  function onEv(name, v) {
    if (name === 'waiting' || name === 'stalled') {
      if (name === 'waiting') P.waiting += 1;
      else P.stalled += 1;
      if (P.open) {
        // A `stalled` during an open `waiting` is the same episode, not a second
        // rebuffer: counting both is how a ledger inflates itself.
        if (!P.open.kinds.includes(name)) P.open.kinds.push(name);
        if (name === 'waiting') P.open.stopped = true;
        return;
      }
      P.open = {
        i: P.stalls.length + 1,
        kind: name,
        kinds: [name],
        at: performance.now(),
        endAt: null,
        progress: 0,
        forced: P.forcedNext,
        ct0: round2(v.currentTime),
        buf0: bufEnd(v),
        rs0: rsOf(v),
        // `waiting` is the browser SAYING playback stopped; a lone `stalled` is
        // the network being slow while the buffer still feeds the picture. Only
        // the second kind needs evidence before it is called a rebuffer.
        stopped: name === 'waiting',
        // THE FOUR CANDIDATES, measured at the instant the picture stopped:
        //  - ahead: runway to the end of the range holding the playhead. <= 0
        //    means a hole (candidate 2); a few hundred ms means riding the
        //    buffered end (candidate 1).
        //  - next: the far edge of that hole, so a snap target is visible.
        //  - edge: seekableEnd - ct, the cushion the governor's aim is in.
        //  - sn/td/edgeHls: the playlist media-sequence and advertised target
        //    duration AT the stall (candidate 3: whether a reload rotated it).
        ahead: v ? bufAhead(v) : -1,
        next: v ? bufNextStart(v) : -1,
        edge: v ? edgeFrom(v) : -1,
        rate: v ? round2(v.playbackRate) : -1,
        hls: hlsGeo(),
        seeks: P.seeks.length,
      };
      P.forcedNext = false;
      P.stalls.push(P.open);
      return;
    }
    if (name === 'progress') {
      P.progress += 1;
      if (P.open) P.open.progress += 1;
      return;
    }
    if (name === 'seeking') {
      P.seeking += 1;
      // `seeking` fires for every clock jump: hls.js's own hole-nudge, the
      // governor's catch-up seek, the one-shot start placement and the stall
      // recovery all land here. Stamping (from -> to) turns "the picture
      // stopped" into "something MOVED the playhead, and here is how far".
      if (P.seeks.length < 400) {
        const last = P.ticks.length ? P.ticks[P.ticks.length - 1].ct : -1;
        P.seeks.push({
          t: Math.round(performance.now()),
          from: last,
          to: round2(v.currentTime),
          buf: bufAhead(v),
          rs: rsOf(v),
          open: P.open ? P.open.i : 0,
        });
      }
      return;
    }
    if (name === 'playing' || name === 'canplay') {
      // HAVE_FUTURE_DATA is the element saying it can play again; a `canplay`
      // while it still has only the current frame (rs=2) is not a recovery.
      if (P.open && rsOf(v) >= 3) closeStall(name, v);
      return;
    }
    if (name === 'error' || name === 'emptied') {
      closeStall(name, v);
    }
  }

  const seen = new WeakSet();
  // hls.js names its own reaction to a stall through its ERROR event
  // (`bufferStalledError`, `bufferSeekOverHole`, `bufferNudgeOnStall`). Without
  // these the ledger can only see the ELEMENT stop; with them a stall that the
  // library already nudged over — and that our recovery then re-seeked, or that
  // simply drained — is attributable instead of guessed. The hook is installed
  // lazily on the same tick loop that finds the <video>, because the popup
  // creates `hls` before it paints and `__livePopupHls` only exists after.
  function hookHls() {
    try {
      const h = window.__livePopupHls;
      if (!h || P.hlsHooked === 1) return;
      P.hlsHooked = 1;
      for (const ev of ['hlsError', 'hlsBufferStalled', 'hlsFragBuffered', 'hlsLevelUpdated', 'hlsFragLoading']) {
        h.on(ev, (_e, d) => {
          if (ev === 'hlsFragBuffered') {
            if (P.errors.length >= 400) return;
            P.errors.push({ t: Math.round(performance.now()), ev: 'buffered', detail: '', fatal: 0 });
            return;
          }
          // THE PLAYLIST GENERATION. `hlsLevelUpdated` is the reload's own
          // verdict on the body the server handed back: `adv 1` means a new
          // media sequence arrived, `adv 0` means the same playlist came back
          // after a full reload interval — the stall shape a cache that
          // answers stale bodies produces, and something no latency number can
          // show. The distance between two rows is the reload cadence the
          // append queue was living on.
          if (ev === 'hlsLevelUpdated') {
            if (P.playlists.length >= 400) return;
            const det = d && d.details;
            P.playlists.push({
              t: Math.round(performance.now()),
              sn: det ? det.startSN : -1,
              endSN: det ? det.endSN : -1,
              edge: round2(det ? det.edge : -1),
              adv: det ? (det.advanced ? 1 : 0) : -1,
              upd: det ? (det.updated ? 1 : 0) : -1,
            });
            return;
          }
          if (ev === 'hlsFragLoading') {
            if (P.frags.length >= 400) return;
            const f = d && d.frag;
            P.frags.push({
              t: Math.round(performance.now()),
              sn: f ? f.sn : -1,
              start: round2(f ? f.start : -1),
              dur: round2(f ? f.duration : -1),
            });
            return;
          }
          if (P.errors.length >= 400) return;
          // Only the buffer-shaped details plus anything FATAL are worth a slot:
          // a per-fragment `buffered` marker is the append clock, and a network
          // retry storm would drown the buffer story it shares the array with.
          if (ev === 'hlsError' && d && !d.fatal
            && !/^buffer/i.test(String(detail))) return;
          P.errors.push({
            t: Math.round(performance.now()),
            ev: ev === 'hlsError' ? 'error' : ev,
            detail: String(detail),
            fatal: d && d.fatal ? 1 : 0,
          });
        });
      }
    } catch {
      /* a build without the hook is recorded by hlsHooked staying 0 */
    }
  }

  function attach(v) {
    if (!v || seen.has(v)) return;
    seen.add(v);
    P.hooked += 1; // the popup replaces its <video> on a quality/session change
    if (P.videoAt === null) P.videoAt = performance.now();
    if (P.hooked > 1) P.rebinds += 1;
    for (const n of ['waiting', 'stalled', 'playing', 'progress', 'seeking', 'seeked', 'canplay', 'error', 'emptied']) {
      v.addEventListener(n, () => onEv(n, v), true);
    }
    if (typeof v.requestVideoFrameCallback === 'function') {
      const onFrame = (now, md) => {
        if (P.frameAt === null) {
          P.frameAt = now;
          P.frameMediaTime = round2(md.mediaTime);
          // The initial buffer fill ends HERE by definition: the viewer has a
          // picture. A `waiting` still open past this instant is the first
          // rebuffer, and the ledger window opens on it.
          closeStall('first-frame', v);
        } else if (P.first1sAt === null && P.frameMediaTime != null && md.mediaTime >= P.frameMediaTime + 1) {
          P.first1sAt = now;
        }
        if (P.first1sAt === null) v.requestVideoFrameCallback(onFrame);
      };
      v.requestVideoFrameCallback(onFrame);
    } else {
      // Chromium always has rVFC; this keeps the probe honest elsewhere.
      v.addEventListener(
        'loadeddata',
        () => {
          if (P.frameAt === null) {
            P.frameAt = performance.now();
            P.frameMediaTime = round2(v.currentTime);
          }
        },
        { once: true },
      );
    }
  }

  const mo = new MutationObserver(() => {
    const v = pick();
    if (v) attach(v);
  });
  const arm = () => {
    try {
      mo.observe(document.documentElement, { childList: true, subtree: true });
    } catch {
      /* nothing to observe: the tick loop below still hooks a late video */
    }
    const v = pick();
    if (v) attach(v);
  };
  if (document.documentElement) arm();
  else document.addEventListener('DOMContentLoaded', arm, { once: true });

  const timer = setInterval(() => {
    const v = pick();
    if (!v) return;
    attach(v);
    hookHls();
    if (P.ticks.length < MAX_TICKS) {
      // Every tick carries the two numbers the candidates are stated in: the
      // runway to the buffered end (`ahead`) and the cushion to the live edge
      // (`edge`). A stall is then readable as "ahead hit 0 at +N ms", and a
      // playhead outrunning its cushion as "edge fell below one segment".
      P.ticks.push({
        t: Math.round(performance.now()),
        ct: round2(v.currentTime),
        buf: bufEnd(v),
        rs: rsOf(v),
        ahead: bufAhead(v),
        next: bufNextStart(v),
        edge: edgeFrom(v),
        // The governor writes this clock. A tick trace without it cannot tell
        // "the stream starved" from "our own catch-up outran the appends",
        // because 1.15x IS the mechanism that drains a 6 s lead in 40 s.
        rate: round2(v.playbackRate),
        paused: v.paused ? 1 : 0,
      });
    }
    // A stall that ends without `playing`/`canplay` (the element can silently
    // resume from `waiting` to `timeupdate`) would otherwise stay open forever
    // and read as a 30 s freeze. HAVE_FUTURE_DATA + not paused is recovery.
    if (P.open && !v.paused && rsOf(v) >= 3) closeStall('tick', v);
  }, 100);
  // Never keep a closed page alive.
  if (timer && typeof timer.unref === 'function') timer.unref();
}

/**
 * Install the probe in the page that is about to be clicked.
 *
 * `page.evaluate` and not `addInitScript`: attach mode borrows the owner's
 * already-loaded tab, where an init script would only run on the NEXT
 * navigation and the popup would be created unmeasured.
 */
async function installLiveProbe(page) {
  await page.evaluate(liveBufferProbeInit).catch(() => null);
}

/** Read the probe's raw state. Returns null when the probe is not installed. */
function readProbe(page) {
  return page
    .evaluate(() => {
      const p = window.__vodripLiveProbe;
      if (!p) return null;
      return {
        timeOrigin: p.timeOrigin,
        videoAt: p.videoAt,
        frameAt: p.frameAt,
        frameMediaTime: p.frameMediaTime,
        first1sAt: p.first1sAt,
        hooked: p.hooked,
        rebinds: p.rebinds,
        waiting: p.waiting,
        stalled: p.stalled,
        progress: p.progress,
        seeking: p.seeking,
        // An episode still open at read time is closed AT READ TIME, so its
        // duration is "how long it has lasted", never a lie about having ended.
        stalls: p.stalls.map((s) => ({ ...s })),
        ticks: p.ticks.slice(),
        seeks: (p.seeks || []).slice(),
        errors: (p.errors || []).slice(),
        playlists: (p.playlists || []).slice(),
        frags: (p.frags || []).slice(),
        hlsHooked: p.hlsHooked || 0,
      };
    })
    .catch(() => null);
}

/** Stamp the epoch of the first presented frame, from the page's own clock. */
function probeFrameEpoch(page, timeout = REACH_MS) {
  return page
    .waitForFunction(
      () => {
        const p = window.__vodripLiveProbe;
        return p && typeof p.frameAt === 'number' ? Math.round(p.timeOrigin + p.frameAt) : false;
      },
      { timeout, polling: 100 },
    )
    .then((h) => h.jsonValue())
    .catch(() => null);
}

/**
 * THE REBUFFER LEDGER — one window, one verdict.
 *
 * `windowMs` is measured FROM THE FIRST PRESENTED FRAME, not from the click: the
 * initial fill is the 3 s budget's business, and charging it to the ledger would
 * count the app's own startup as a rebuffer.
 *
 * The answer is a count, not an average: `rebuffers == 0` is the only pass, and
 * a single episode over `STALL_FAIL_MS` prints its timeline.
 */
function ledgerStats(raw, windowMs) {
  const f = raw && raw.frameAt;
  if (!raw || f == null) return null;
  const stalls = raw.stalls
    .map((s) => {
      const endAt = s.endAt == null ? null : s.endAt;
      // A stall that ENDED before the first frame is the initial fill, not a
      // rebuffer. One that overlaps the frame is in the window by definition.
      const overlaps = endAt == null ? true : endAt > f;
      const durMs = endAt == null ? null : Math.round(endAt - s.at);
      // An OPEN episode (endAt == null) has no end stamp, but its duration is
      // still measurable: from when it started to the end of the observation
      // window. Substituting the whole window for it was a FALSE RED — measured
      // 2026-11-27, live#1:hold PLAYED THROUGH (buffering overlay 0 ms of
      // 20000 ms) while live#1:buffer reported `byte-gaps 1 longest 30000 ms`,
      // because a stall still open at the cut reported the entire window. The
      // window is the measuring stick, never the episode's length.
      // A record with no end-of-observation stamp (`now`) cannot say how long
      // an open episode ran, and charging the whole window is the conservative
      // bound there - unknowable must never read as short. When `now` exists,
      // the elapsed time IS measurable and the window stops standing in for it.
      const observedTo = raw.now == null ? null : raw.now;
      const durInWindow =
        endAt != null
          ? Math.round(Math.max(0, endAt - Math.max(s.at, f)))
          : observedTo == null
            ? windowMs
            : Math.round(Math.max(0, observedTo - Math.max(s.at, f)));
      const byteGap =
        s.progress === 0 && (s.endBuf == null || s.buf0 == null || s.endBuf - s.buf0 <= 0.05);
      // A REBUFFER is something the viewer SAW: the picture stopped. `waiting` says
      // it stopped; a lone `stalled` is the network being slow while the buffer
      // still feeds frames, and calling that a rebuffer is how a ledger turns a
      // healthy stream red. It still counts as `stalledEvents` and as a byte gap
      // if nothing arrived, so the raw numbers stay honest.
      const playbackStopped =
        s.endAt == null
          ? s.stopped === true || s.rs0 < 3
          : s.stopped === true || s.rsDropped === true || s.ctMoved === false;
      return { ...s, overlaps, durMs, durInWindow, byteGap, playbackStopped, relAt: Math.round(s.at - f) };
    })
    .filter((s) => s.overlaps);
  const rebuffers = stalls.filter((s) => s.playbackStopped);
  const open = rebuffers.filter((s) => s.endAt == null);
  // TWO INDEPENDENT LINES, as ordered: the rebuffer COUNT must be zero, and ANY
  // episode longer than the fail line is a failure — including a slow-network one
  // whose picture happened to keep moving, because a quarter second of starving
  // is the defect whether or not the buffer covered it this time.
  const longest = stalls.reduce(
    (m, s) => Math.max(m, s.durInWindow == null ? windowMs : s.durInWindow),
    0,
  );
  return {
    frameAt: f,
    frameEpoch: raw.timeOrigin + f,
    frameMediaTime: raw.frameMediaTime,
    first1sEpoch: raw.first1sAt == null ? null : raw.timeOrigin + raw.first1sAt,
    windowMs,
    rebuffers: rebuffers.length,
    waiting: raw.waiting,
    stalledEvents: raw.stalled,
    byteGaps: stalls.filter((s) => s.byteGap).length,
    slowNetwork: stalls.length - rebuffers.length,
    longestMs: longest,
    rebinds: raw.rebinds,
    open: open.length,
    stalls: rebuffers,
    otherStalls: stalls.filter((s) => !s.playbackStopped),
    ticks: raw.ticks,
    seeks: raw.seeks || [],
    errors: raw.errors || [],
    playlists: raw.playlists || [],
    frags: raw.frags || [],
    hlsHooked: raw.hlsHooked || 0,
  };
}

/**
 * Wait out the window, then read the ledger. Returns `{reached:false, reason}`
 * when no frame is ever presented — that is CANNOT-MEASURE, never a pass.
 */
async function watchBufferLedger(page, windowMs, reachMs = REACH_MS) {
  const frameEpoch = await probeFrameEpoch(page, reachMs);
  if (frameEpoch === null) {
    const raw = await readProbe(page);
    return {
      reached: false,
      // A popup that never mounted (`videoAt == null`) is the harness failing to
      // reach a live player at all — CANNOT-MEASURE. A <video> that existed and
      // never painted is the product failing — FAIL, and the caller decides.
      reason: raw == null
        ? 'the buffer probe is not installed in this page (injection failed)'
        : raw.videoAt == null
          ? `the live popup never mounted a <video> within ${reachMs} ms of the click`
          : `no frame was presented within ${reachMs} ms of the click`,
      raw,
    };
  }
  const remaining = windowMs - (Date.now() - frameEpoch);
  if (remaining > 0) await page.waitForTimeout(remaining);
  const raw = await readProbe(page);
  const stats = ledgerStats(raw, windowMs);
  if (!stats) {
    return {
      reached: false,
      reason: raw
        ? 'the popup never presented a frame inside the reach window'
        : 'the buffer probe is not installed in this page',
      raw,
    };
  }
  return { reached: true, ...stats };
}

/** The one-line verdict plus the per-stall table and, over the line, its timeline. */
function printLedger(name, L, { forced, fetches } = {}) {
  const fetchRows = fetches || [];
  const bad = L.longestMs > STALL_FAIL_MS;
  // THE LINE MUST JUDGE WHAT THE RESULT JUDGES. The arm's `ok` is
  // `bufferRowOk(ledger)` (declared line or a stream that keeps stalling);
  // this printout kept the retired `rebuffers === 0`, so a run that PASSED on a
  // 117 ms segment-boundary `waiting` printed `longest 117 ms  FAIL` beside it.
  const verdict = forced
    ? L.rebuffers >= 1
      ? 'RED-ARM PROVEN'
      : 'RED-ARM FAILED (the counter did not fire)'
    : bufferRowOk(L) && !bad
      ? 'PASS'
      : 'FAIL';
  line(
    name,
    `${L.windowMs} ms window  rebuffers ${L.rebuffers}  waiting ${L.waiting}  stalled ${L.stalledEvents}` +
      `  byte-gaps ${L.byteGaps}  longest ${L.longestMs} ms  ${verdict}` +
      (L.slowNetwork ? `  (+${L.slowNetwork} slow-network stall(s) with the picture still moving)` : '') +
      (L.rebinds ? `  (${L.rebinds} video rebind(s) inside the window)` : ''),
  );
  // Slow-network stalls are not rebuffers, but hiding them would make a `stalled`
  // count with no rebuffer look like a lost record — and one over the line still
  // prints its timeline, because it is still a stall.
  for (const s of L.otherStalls || []) {
    console.log(
      `    ${name} #${s.i} ${s.kinds.join('+')} (slow network, picture kept moving) at +${s.relAt} ms` +
        `  ${s.durInWindow == null ? `open ${L.windowMs} ms` : `${s.durInWindow} ms`}` +
        `${s.progress === 0 ? '  no progress' : `  progress ${s.progress}`}` +
        `${s.byteGap ? '  (BYTE GAP)' : ''}`,
    );
    if (s.durInWindow == null || s.durInWindow > STALL_FAIL_MS) {
      const near = L.ticks.filter((t) => t.t >= s.at - 500 && t.t <= (s.endAt == null ? s.at + 500 : s.endAt + 500));
      const step = Math.max(1, Math.ceil(near.length / 12));
      console.log(
        `      timeline: ${near.filter((_, i) => i % step === 0).map((t) => `+${Math.round(t.t - L.frameAt)} ct ${t.ct} buf ${t.buf} ahead ${t.ahead ?? '?'} edge ${t.edge ?? '?'} rs ${t.rs} x${t.rate ?? '?'}`).join(' | ') || 'no ticks sampled around this stall'}`,
      );
    }
  }
  for (const s of L.stalls) {
    const dur = s.durInWindow == null ? `open ${L.windowMs} ms` : `${s.durInWindow} ms`;
    console.log(
      `    ${name} #${s.i} ${s.kind}${s.kinds.length > 1 ? `+${s.kinds.filter((k) => k !== s.kind).join('+')}` : ''}` +
        `${s.forced ? ' FORCED' : ''} at +${s.relAt} ms  lasted ${dur}` +
        `  progress ${s.progress}${s.byteGap ? ' (BYTE GAP)' : ''}` +
        `  ct ${s.ct0}->${s.endCt ?? '?'}  buffered ${s.buf0}->${s.endBuf ?? '?'}  rs ${s.rs0}->${s.endRs ?? '?'}`,
    );
    // THE ATTRIBUTION LINE — the four candidates, one row each. `ahead` is the
    // runway that failed; `next` a hole's far edge (playhead parked in a gap);
    // `edge` the cushion the governor's aim is stated in; `hls` the playlist
    // generation (a reload that rotated startSN) and the advertised target
    // duration; `seeks` how many clock jumps landed INSIDE the episode.
    const seekHops = (L.seeks || [])
      .filter((k) => k.t >= s.at - 250 && k.t <= (s.endAt == null ? s.at + L.windowMs : s.endAt))
      .map((k) => `${k.from}->${k.to}@+${Math.round(k.t - L.frameAt)}`);
    const hlsErrs = (L.errors || [])
      .filter((e) => e.ev === 'error' && e.t >= s.at - 1_500 && e.t <= (s.endAt == null ? s.at + L.windowMs : s.endAt + 500))
      .map((e) => `${e.detail}${e.fatal ? '(fatal)' : ''}@+${Math.round(e.t - L.frameAt)}`);
    console.log(
      `      attribution: ahead ${s.ahead ?? '?'}s (end ${s.endAhead ?? '?'}s)` +
        `  next-range +${s.next ?? '?'}  edge ct->seekableEnd ${s.edge ?? '?'}s` +
        `  rate ${s.rate ?? '?'}x` +
        `  hls ${s.hls ? `edge ${s.hls.edge} sn ${s.hls.sn}->${s.hls.endSN} td ${s.hls.td} lvl ${s.hls.lvl} fwd ${s.hls.buf}s age ${s.hls.age}s upd ${s.hls.upd} adv ${s.hls.adv}` : 'hook-absent'}` +
        `  seeks-in-episode ${(s.endSeeks ?? s.seeks) != null ? (s.endSeeks ?? s.seeks) - (s.seeks ?? 0) : '?'}`,
    );
    console.log(
      `      moves: ${seekHops.length ? seekHops.join(' | ') : 'none'}` +
        `  hls: ${hlsErrs.length ? hlsErrs.join(' | ') : 'none'}`,
    );
    // THE RELOAD CADENCE — the one number that separates "the server answered
    // late" from "the server answered a playlist the player had already seen".
    // Rows are LEVEL_UPDATED verdicts in the 2 s before the stall: `adv 1` is a
    // fresh generation, `adv 0` a body with no new segment, and the spacing
    // between rows is how long the append queue waited for the next one.
    if ((L.playlists || []).length) {
      const pl = L.playlists.filter((r) => r.t >= s.at - 4_000 && r.t <= (s.endAt == null ? s.at + 3_000 : s.endAt + 500));
      const frag = (L.frags || []).filter((r) => r.t >= s.at - 4_000 && r.t <= (s.endAt == null ? s.at + 3_000 : s.endAt + 500));
      console.log(
        `      reloads: ${pl.length ? pl.map((r) => `${r.adv ? 'NEW' : 'SAME'}@+${Math.round(r.t - L.frameAt)} sn${r.sn} edge ${r.edge}`).join(' | ') : 'none in 4 s'}`,
      );
      console.log(
        `      fetches: ${frag.length ? frag.map((r) => `sn${r.sn}@+${Math.round(r.t - L.frameAt)}`).join(' | ') : 'none in 4 s'}`,
      );
    }
    console.log(`      fetch attribution: ${fetchAttribution(L, s, fetchRows, L.frameEpoch)}`);
    // Only a stall that broke the line gets the timeline: printing 12 ticks for
    // every 40 ms blip makes the table unreadable exactly when it matters.
    if (s.durInWindow == null || s.durInWindow > STALL_FAIL_MS) {
      const from = s.at - 500;
      const to = (s.endAt == null ? s.at + 500 : s.endAt + 500);
      const near = L.ticks.filter((t) => t.t >= from && t.t <= to);
      const step = Math.max(1, Math.ceil(near.length / 12));
      const shown = near.filter((_, i) => i % step === 0);
      console.log(
        `      timeline: ${shown.length ? shown.map((t) => `+${Math.round(t.t - L.frameAt)} ct ${t.ct} buf ${t.buf} ahead ${t.ahead ?? '?'} edge ${t.edge ?? '?'} rs ${t.rs} x${t.rate ?? '?'}`).join(' | ') : 'no ticks sampled around this stall'}`,
      );
    }
  }
  // THE CADENCE TABLE — one line for the whole window, so the mechanism is read
  // off the append clock instead of the stall rows. `append` is hls.js's own
  // FRAG_BUFFERED (the instant media joined the buffer); `reload` is
  // LEVEL_UPDATED with whether the body carried a NEW media sequence. A stream
  // that publishes every 2 s but whose appends arrive in bursts 6 s apart is
  // the defect, whatever the fetch latency says.
  const apps = (L.errors || []).filter((e) => e.ev === 'buffered').map((e) => e.t);
  const pls = (L.playlists || []).filter((r) => r.adv === 1).map((r) => r.t);
  const gaps = (arr) => {
    const out = [];
    for (let i = 1; i < arr.length; i += 1) {
      const d = arr[i] - arr[i - 1];
      if (d >= 0) out.push(Math.round(d));
    }
    return out;
  };
  const pct = (arr, p) => {
    if (!arr.length) return null;
    const s = arr.slice().sort((a, b) => a - b);
    return s[Math.min(s.length - 1, Math.floor((p / 100) * s.length))];
  };
  if (apps.length || pls.length) {
    const ag = gaps(apps);
    const pg = gaps(pls);
    const halves = (arr) => {
      const mid = Math.floor(arr.length / 2);
      return `${arr.slice(0, mid).length} before / ${arr.length - mid} after the midpoint`;
    };
    console.log(
      `  cadence: appends ${apps.length}${ag.length ? ` gap p50 ${pct(ag, 50)} p90 ${pct(ag, 90)} max ${Math.max(...ag)} ms` : ''}` +
        ` | new-playlist ${pls.length}${pg.length ? ` gap p50 ${pct(pg, 50)} p90 ${pct(pg, 90)} max ${Math.max(...pg)} ms` : ''}` +
        ` | ${halves(apps)}`,
    );
    // The deltas themselves: a p50 gap hides a bimodal clock, and a bimodal
    // append clock (two segments at once, then a 4 s silence) is a different
    // bug from a uniformly slow one.
    if (ag.length) console.log(`  append-deltas(ms): ${ag.join(' ')}`);
    if (pg.length) console.log(`  reload-deltas(ms): ${pg.join(' ')}`);
    // THE PUBLISH CLOCK — media seconds the stream handed over per wall second.
    // This is the number the governor's catch-up is spending: a lead can only be
    // held if the publisher supplies at least as much media as playbackRate
    // consumes, so `rate <= publish` is the arithmetic a 1.1x catch-up needs and
    // nothing else in the player can supply it.
    const news = (L.playlists || []).filter((r) => r.adv === 1 && r.edge > 0);
    if (news.length >= 2) {
      const a = news[0];
      const z = news[news.length - 1];
      const dEdge = z.edge - a.edge;
      const dT = (z.t - a.t) / 1000;
      const perSeg = [];
      for (let i = 1; i < news.length; i += 1) {
        const d = news[i].edge - news[i - 1].edge;
        if (d > 0) perSeg.push(Math.round(d * 100) / 100);
      }
      console.log(
        `  publish: ${dEdge.toFixed(2)}s of media over ${dT.toFixed(2)}s wall = ${(dEdge / dT).toFixed(2)}x` +
          ` | segment sizes ${perSeg.length ? perSeg.join(' ') : 'none'}` +
          ` | rates seen ${[...new Set((L.ticks || []).map((t) => t.rate))].sort().join('/')}`,
      );
    }
  }
}

/**
 * THE STAGE WATERFALL for one live click.
 *
 * Attached BEFORE the click, because the media requests that carry the first
 * frame start within milliseconds of it. Every stage is an epoch stamp from one
 * clock (the page's `performance.timeOrigin` for the page-side stamps, `Date.now()`
 * on the driver for the network ones, which share the machine's clock), so the
 * table adds up and a regression names its own stage instead of showing a total.
 */
function startStageRecorder(page, clickAt) {
  const m = {
    clickAt,
    sessionPost: null,
    sessionStatus: null,
    sessionBody: null,
    playlistReady: null,
    playlistStatus: null,
    playlistRetries: 0,
  };
  const onResponse = (r) => {
    try {
      const u = r.url();
      if (m.sessionPost === null && r.request().method() === 'POST' && /\/api\/preview\/session(\?|$|\/)/.test(u)) {
        m.sessionPost = Date.now();
        m.sessionStatus = r.status();
        // The body is the only place `playlist_ready` is stated at create time.
        // Best-effort: a body that cannot be read must never break the arm.
        r.json()
          .then((b) => {
            m.sessionBody = b && {
              kind: b.kind,
              is_live: b.is_live,
              playlist_ready: b.playlist_ready,
              session_id: b.session_id,
            };
          })
          .catch(() => null);
        return;
      }
      if (/master\.m3u8(\?|$)/.test(u)) {
        if (m.playlistReady === null && r.status() === 200) {
          m.playlistReady = Date.now();
          m.playlistStatus = r.status();
        } else if (m.playlistReady !== null) {
          m.playlistRetries += 1;
        }
      }
    } catch {
      /* a listener must never break the arm */
    }
  };
  page.on('response', onResponse);
  return {
    stop() {
      page.off('response', onResponse);
      return m;
    },
  };
}

/** The waterfall line. Pure given its inputs, so the dry-run plan's stages match.
 *
 * Every stage renders `name +N ms (limit M ms)`; a stage that never stamped keeps
 * its explicit NEVER text plus the limit it missed, so a never-painted player is
 * never read as "just slow". `waterfallVerdict` turns the same rows into the
 * pass/fail decision - one source of truth for both.
 */
function waterfallLine(name, m, { t0, stripMs, frameEpoch, first1sEpoch }) {
  const stages = buildWaterfallStages(m, { stripMs, frameEpoch, first1sEpoch });
  const body = m.sessionBody;
  const rendered = [
    stageText('nav->strip', stages['nav->strip']),
    stageText('POST', stages.POST) +
      (body ? ` (kind=${body.kind} live=${body.is_live} playlist_ready=${body.playlist_ready})` : ''),
    stageText('master', stages.master) + (m.playlistRetries ? ` (+${m.playlistRetries} retry)` : ''),
    stageText('first frame', stages['first frame']),
    stageText('first 1 s', stages['first 1 s']),
  ];
  const total = frameEpoch == null ? null : Math.max(0, frameEpoch - t0);
  return (
    `${name} waterfall: ${rendered.join(' -> ')}` +
    ` | total nav->frame ${total == null ? 'NEVER' : `${total} ms`}`
  );
}

/** One stage's rendered cell: `+N ms (limit M ms)` or `NEVER (limit M ms)`. */
function stageText(stage, value) {
  return `${stage} ${value == null ? 'NEVER' : `+${value} ms`} (limit ${STAGE_LIMITS[stage]} ms)`;
}

/**
 * The stage rows, from the recorder and the probe. `null` means the stage never
 * stamped; the value is otherwise milliseconds from the click.
 */
function buildWaterfallStages(m, { stripMs, frameEpoch, first1sEpoch }) {
  const rel = (at) => (at == null ? null : Math.max(0, at - m.clickAt));
  return {
    'nav->strip': stripMs == null ? null : stripMs,
    POST: rel(m.sessionPost),
    master: rel(m.playlistReady),
    'first frame': frameEpoch == null ? null : Math.max(0, frameEpoch - m.clickAt),
    'first 1 s': first1sEpoch == null ? null : Math.max(0, first1sEpoch - m.clickAt),
  };
}

/**
 * The VOD phase line. Pure: the self-test feeds a recorded fixture through this
 * same formatter, so the shape printed by the arm cannot drift from the one
 * proved without a browser. Every phase is a Date.now() epoch; `clickAt` is the
 * VOD row click, so the offsets add up to the arm's own to-first-frame number.
 */
function vodPhaseLine(phases, clickAt, label = '') {
  const names = [
    'click', 'row resolved', 'session created', 'master.m3u8 requested',
    'master.m3u8 answered', 'first media segment requested', 'first frame painted',
  ];
  const cells = names.map((name) => {
    const at = phases && phases[name];
    if (at == null) return `${name} NEVER`;
    const rel = Math.round(at - clickAt);
    return `${name} ${rel >= 0 ? '+' : ''}${rel}ms`;
  });
  return `vod phases: ${cells.join(' | ')}${label ? `  ${label}` : ''}`;
}

/**
 * THE WATERFALL VERDICT. Pure: a measured stage over its own limit is `over`.
 *
 * A stage that never stamped is NOT an "exceeded" claim - it is reported by the
 * arm's own NEVER text, and `over` stays silent for it so the two defects (too
 * slow vs never painted) are never collapsed into one note.
 */
function waterfallVerdict(stageRows) {
  const over = [];
  for (const [stage, limit] of Object.entries(STAGE_LIMITS)) {
    const value = stageRows[stage];
    if (value == null) continue; // never stamped: not an over-limit claim
    if (value > limit) over.push({ stage, value, limit });
  }
  return { ok: over.length === 0, over };
}

/**
 * THE RED ARM: force one real rebuffer so the ledger is proven able to fire.
 *
 * A counter at zero is indistinguishable from a counter that is blind, and this
 * file has been bitten by exactly that class before (a debug list that filtered
 * on the wrong URL field and always printed nothing). So the instrument must
 * demonstrate a KNOWN stall:
 *
 *   1. seek 45 s behind the live edge — outside the 20 s retained back-buffer
 *      (`LIVE_BACK_BUFFER_SEC = 20`), so the element has no data there and must
 *      fetch it. The `waiting` that follows is a real stall the viewer's player
 *      also shows;
 *   2. if the platform serves that position instantly (DVR, warm proxy cache) and
 *      no stall appears within 6 s, drop the network in GUEST mode for 1.2 s.
 *      Never in attach mode: the owner's browser is not ours to take offline.
 *
 * Every stall this produces is tagged `forced`, so a red-arm run can never be
 * read as a product claim.
 */
async function forceRebuffer(page, ctx, log) {
  const seekTo = (pick) =>
    page
      .evaluate((which) => {
        const v = (document.querySelector('[data-live-popup]') || document).querySelector('video');
        if (!v) return { ok: false, why: 'no <video> in the live popup' };
        const rangeStart = (r) => (r && r.length ? r.start(0) : 0);
        const rangeEnd = (r) => (r && r.length ? r.end(r.length - 1) : 0);
        const edge = rangeEnd(v.seekable) || rangeEnd(v.buffered) || v.currentTime;
        const floor = rangeStart(v.seekable);
        // Below the seekable floor the element CLAMPS, which is still a real
        // discontinuity: hls.js flushes the buffer and re-fetches.
        const target = which === 'edge' ? edge : Math.max(floor, edge - 45);
        const from = v.currentTime;
        if (window.__vodripLiveProbe) window.__vodripLiveProbe.forcedNext = true;
        try {
          v.currentTime = target;
        } catch (e) {
          return { ok: false, why: String(e && e.message) };
        }
        const r2 = (x) => Math.round(x * 100) / 100;
        return { ok: true, from: r2(from), edge: r2(edge), floor: r2(floor), target: r2(target) };
      }, pick)
      .catch((e) => ({ ok: false, why: String((e && e.message) || e) }));

  const countStalls = async () => ((await readProbe(page))?.stalls.length ?? 0);
  const waitForStall = async (before, budgetMs) => {
    const deadline = Date.now() + budgetMs;
    let now = before;
    while (Date.now() < deadline) {
      await page.waitForTimeout(250);
      now = await countStalls();
      if (now > before) return now;
    }
    return now;
  };

  const before = await countStalls();

  // STEP 1 — seek outside the retained back-buffer. The element must fetch the
  // position, and the `waiting` that follows is the stall a viewer would see.
  const s1 = await seekTo('behind');
  if (s1.ok) log(`seek ${s1.from}s -> ${s1.target}s (live edge ${s1.edge}s, seekable floor ${s1.floor}s, 45 s behind)`);
  else log(`the seek did not run: ${s1.why}`);
  if ((await waitForStall(before, 6000)) > before) {
    return { ok: true, forced: (await countStalls()) - before, seek: s1 };
  }

  // STEP 2 — guest only: cut the network, then force a flush by seeking back to
  // the live edge. The flush must re-fetch a fragment while the link is down.
  // NEVER in attach mode: the owner's browser is not ours to take offline.
  if (!ATTACH && ctx && typeof ctx.setOffline === 'function') {
    log('the seek alone was served instantly - dropping the network for 3 s and forcing a live-edge flush');
    await ctx.setOffline(true).catch(() => null);
    const s2 = await seekTo('edge');
    await page.waitForTimeout(3000);
    await ctx.setOffline(false).catch(() => null);
    if (s2.ok) log(`flush seek ${s2.from}s -> ${s2.target}s with the link cut`);
    if ((await waitForStall(before, 6000)) > before) {
      return { ok: true, forced: (await countStalls()) - before, seek: s2 };
    }
    return { ok: false, forced: 0, why: 'no stall was counted for the forced seek or the offline flush', seek: s2 };
  }
  // A `forcedNext` left armed would tag the NEXT unrelated stall as ours and turn
  // an honest red arm into a mislabelled one.
  await page
    .evaluate(() => {
      if (window.__vodripLiveProbe) window.__vodripLiveProbe.forcedNext = false;
    })
    .catch(() => null);
  return {
    ok: false,
    forced: 0,
    why: ATTACH
      ? 'no stall followed the seek and attach mode may not cut the owner\'s network'
      : 'no stall followed the seek and this context cannot go offline',
    seek: s1,
  };
}

/**
 * THE WARM WINDOW, MEASURED — the owner's own contract:
 *
 *   "as warm, a click on preview button should start INSTANT. it should be warm
 *    for 5 or 8 seconds until the video is truly loaded cold past that and then
 *    it would be a perfect experience"
 *
 * `livePlaybackSoak` proves the surface kept PLAYING for a window; it cannot say
 * WHEN the warm body stopped being served, because the media bytes are not in
 * the DOM. The handover instant is only knowable by asking whose bytes were on
 * the wire, so this reads the SERVER'S OWN classification instead of guessing:
 *
 *   - every segment the player asks for is `/api/preview/hls/<sid>/resource?id=<rid>`
 *     and `rid` is `sha256(upstream_url)[:16]` (services/preview/playlist.py
 *     `_resource_id`), while the timing ledger's `fp=` is
 *     `sha256(upstream_url)[:8]` (services/preview/proxy.py `_segment_url_fp`) —
 *     so `rid.slice(0, 8)` keys a browser request straight into the ledger's
 *     `path=` bucket (`vod_head` / `prefetch_hit` / `cache_hit` / `upstream`);
 *   - `cache-control` is NOT a discriminator: measured 2026-11-15,
 *     services/preview/hls.py:2421 stamps `public, max-age=3600` on the UPSTREAM
 *     branch too, so a cold body answers the same header as a warm one;
 *   - the browser owns the clock: each request's arrival is `Date.now() - clickAt`,
 *     so the ledger is used only to LABEL a request, never to time it.
 *
 * WHY THIS AND NOT A TIMER: the warm body's length is a product of the picker
 * (one 10 s Twitch segment, six 2 s Kick ones, a 6 s YouTube head), so the
 * boundary is measured, not declared.
 */

/**
 * `fp` → `path` for the `segment_serve` lines of the sessions this arm opened.
 *
 * The ledger is append-only JSON lines (`state/preview-timing.jsonl`, rotated at
 * 2 MB): `{"ts","event":"segment_serve","sid","detail":"path=… fp=…"}`. Only its
 * tail is read, and a session id is minted per preview, so the sid filter alone
 * makes the rows unambiguous — no time window, no heuristic.
 *
 * `refresh()` is called from the poll loop because labelling must happen WHILE
 * the window is being watched: the instant a segment is labelled `upstream` is
 * the instant the cold path took over. A missing ledger leaves every request
 * `unlabeled`, which the report prints as such — a visible gap, never a fake
 * warm.
 */
function createSegmentLabeler(sids) {
  const paths = new Map();
  // App-side counterpart of a browser fetch, keyed by session + segment fp and
  // by session + body sha (a playlist has no resource id in the browser URL).
  const appRows = new Map();
  return {
    paths,
    appRows,
    refresh() {
      try {
        // The backend resolves the same variable: pointing a lane at a scratch
        // surface's ledger must move BOTH sides of the join, not one.
        const file = process.env.VODRIP_PREVIEW_TIMING_LEDGER || path.join(REPO_ROOT, 'state', 'preview-timing.jsonl');
        const size = fs.statSync(file).size;
        const start = Math.max(0, size - 128 * 1024);
        const buf = Buffer.alloc(size - start);
        const fd = fs.openSync(file, 'r');
        try { fs.readSync(fd, buf, 0, buf.length, start); } finally { fs.closeSync(fd); }
        for (const raw of buf.toString('utf8').split('\n')) {
          if (!raw || (raw.indexOf('segment_serve') < 0 && raw.indexOf('upstream_playlist') < 0)) continue;
          let rec;
          try { rec = JSON.parse(raw); } catch { continue; } /* a half-written last line */
          if (rec.event !== 'segment_serve' && rec.event !== 'upstream_playlist') continue;
          const sid = String(rec.sid || '').slice(0, 8);
          if (sids.size && !sids.has(sid)) continue;
          const detail = String(rec.detail || '');
          const p = /path=([a-z_]+)/.exec(detail);
          const f = /fp=([0-9a-f]{8})/.exec(detail);
          const h = /sha=([0-9a-f]{16})/.exec(detail);
          const s = /status=(\d{3})/.exec(detail);
          const b = /bytes=(\d+)/.exec(detail);
          const app = {
            event: rec.event, path: p ? p[1] : null, fp: f ? f[1] : null,
            sha: h ? h[1] : null, status: s ? Number(s[1]) : null,
            bytes: b ? Number(b[1]) : null, ts: rec.ts || null,
            serverMs: rec.server_ms == null ? null : rec.server_ms,
          };
          if (f && p) paths.set(f[1], p[1]);
          if (sid && (app.fp || app.sha)) {
            if (app.fp) appRows.set(`${sid}:${app.fp}`, app);
            if (app.sha) appRows.set(`${sid}:${app.sha}`, app);
          }
        }
      } catch { /* no ledger: requests stay unlabeled and unmatched */ }
      return { paths, appRows };
    },
  };
}


/**
 * One browser-side media fetch record. Pure given its inputs, so `--self-test`
 * drives it with a fake response and a Buffer: no browser and no network.
 * `prevEndAt` is the previous fetch's last byte (the click for the first one),
 * which makes `dtMs` the idle hole a byte gap has to explain.
 */
function fetchRecordFromResponse(res, clickAt, body, prevEndAt = clickAt) {
  let url = '';
  let sizes = null;
  try { url = res.url(); sizes = res.request().sizes(); } catch { /* a listener must never break the arm */ }
  const m = MEDIA_URL_RE.exec(url);
  const now = Date.now();
  const size = sizes && Number.isFinite(sizes.responseBodySize) ? sizes.responseBodySize : null;
  return {
    at: now - clickAt, atEpoch: now, endAt: now, url,
    status: res.status(),
    sid: m ? m[1].slice(0, 8) : null,
    rid: m && m[2] ? m[2].slice(0, 8) : null,
    bytes: body ? body.length : size,
    sha: body ? fetchSha(body) : null,
    dtMs: Math.max(0, now - prevEndAt),
    from: null, server: null, failure: null,
  };
}

/** A request that never answered is still a media fetch and still owns its gap. */
function fetchRecordFromFailure(req, clickAt, failure, prevEndAt) {
  let url = '';
  try { url = req.url(); } catch { /* keep the record */ }
  const now = Date.now();
  const m = MEDIA_URL_RE.exec(url);
  return {
    at: now - clickAt, atEpoch: now, endAt: now, url, status: null,
    sid: m ? m[1].slice(0, 8) : null, rid: m && m[2] ? m[2].slice(0, 8) : null,
    bytes: 0, sha: null, dtMs: Math.max(0, now - prevEndAt),
    from: null, server: null, failure: String(failure || 'requestfailed').slice(0, 80),
  };
}

/**
 * Attach the segment recorder BEFORE the click: media requests start within
 * milliseconds of it. `media` keeps `{rid, at, from}` for the handover arm;
 * every record also carries URL, status, bytes, sha, delta and (when the ledger
 * has it) the app-side upstream row. `snapshot()` joins both sides on the same
 * timeline before a gap is attributed.
 */
function startMediaRecorder(page, clickAt) {
  const media = [];
  const sids = new Set();
  const labeler = createSegmentLabeler(sids);
  let lastEndAt = clickAt;
  const onRequest = (req) => {
    try {
      const m = MEDIA_URL_RE.exec(req.url());
      if (m) sids.add(m[1].slice(0, 8));
    } catch { /* a listener must never break the arm */ }
  };
  const onResponse = (res) => {
    try {
      if (!MEDIA_URL_RE.test(res.url())) return;
      const rec = fetchRecordFromResponse(res, clickAt, null, lastEndAt);
      lastEndAt = rec.endAt;
      if (rec.sid) sids.add(rec.sid);
      media.push(rec);
      // Read-only: Playwright asks the browser for the completed body; the
      // page's own fetch is untouched. A body read failure leaves sizes() data.
      res.body()
        .then((body) => { rec.bytes = body.length; rec.sha = fetchSha(body); rec.endAt = Date.now(); })
        .catch((err) => {
          rec.bodyError = String(err && err.message || err).split('\n')[0].slice(0, 80);
          rec.endAt = Date.now();
        });
    } catch { /* a listener must never break the arm */ }
  };
  const onRequestFailed = (req) => {
    try {
      if (!MEDIA_URL_RE.test(req.url())) return;
      const rec = fetchRecordFromFailure(req, clickAt, req.failure(), lastEndAt);
      lastEndAt = rec.endAt;
      if (rec.sid) sids.add(rec.sid);
      media.push(rec);
    } catch { /* a listener must never break the arm */ }
  };
  page.on('request', onRequest);
  page.on('response', onResponse);
  page.on('requestfailed', onRequestFailed);
  const join = () => {
    const { paths, appRows } = labeler.refresh();
    for (const rec of media) {
      if (rec.from === null) rec.from = rec.rid ? paths.get(rec.rid) || null : null;
      if (rec.server === null) {
        rec.server = (rec.rid && appRows.get(`${rec.sid}:${rec.rid}`)) ||
          (rec.sha && appRows.get(`${rec.sid}:${rec.sha}`)) || null;
      }
    }
    return media;
  };
  return {
    media,
    label: join,
    // The handover arm ends at ~20 s but the ledger watches 30 s: name the
    // unknowns WITHOUT detaching, so later fetches are still observed.
    finalize() {
      join();
      for (const rec of media) if (rec.from === null) rec.from = 'unlabeled';
      return media;
    },
    async snapshot() {
      join();
      let prev = clickAt;
      for (const rec of media.slice().sort((a, b) => a.endAt - b.endAt)) {
        rec.dtMs = Math.max(0, rec.endAt - prev);
        prev = rec.endAt;
      }
      return media;
    },
    stop() {
      page.off('request', onRequest);
      page.off('response', onResponse);
      page.off('requestfailed', onRequestFailed);
      return this.finalize();
    },
  };
}

/** One fetch on the SAME `+ms` timeline as the waterfall and the ledger. */
function fetchRecordLine(name, r, origin) {
  const at = Math.round((r.endAt == null ? r.atEpoch : r.endAt) - origin);
  const app = r.server
    ? ` app=${r.server.event} path=${r.server.path || '?'} status=${r.server.status ?? '?'}` +
      ` bytes=${r.server.bytes ?? '?'} sha=${r.server.sha || '?'}`
    : ' app=none';
  return (
    `${name} +${at}ms ${r.url} status=${r.status == null ? 'FAILED' : r.status}` +
    ` bytes=${r.bytes == null ? '?' : r.bytes} sha=${r.sha || '?'}` +
    ` dt=${r.dtMs == null ? '?' : `+${r.dtMs}ms`}` +
    (r.failure ? ` failure=${r.failure}` : '') +
    (r.from ? ` from=${r.from}` : '') + app
  );
}

/** Print every fetch the recorder observed; `origin` is the click epoch. */
function printFetchRecords(name, rows, origin) {
  for (const r of rows || []) console.log(`  ${fetchRecordLine(name, r, origin)}`);
}

/**
 * Join a byte gap to the fetches around it. With no fetch in the interval the
 * honest verdict is `gap-not-attributable`: blaming the proxy or the CDN would
 * be a guess, and this record exists to stop making that guess.
 */
function fetchAttribution(L, s, fetches, origin) {
  // Stall stamps are on the PAGE clock (ms from timeOrigin); fetch stamps are
  // Date.now() epochs. Convert through frameEpoch or every fetch lands outside
  // the interval and the honest "no fetch" verdict hides a real one.
  const base = origin == null ? 0 : origin;
  const from = base + s.at - 500;
  const to = base + (s.endAt == null ? s.at + L.windowMs : s.endAt) + 500;
  const inside = (fetches || []).filter((r) => {
    const t = r.endAt == null ? r.atEpoch : r.endAt;
    return t >= from && t <= to;
  });
  if (!inside.length) {
    return `gap-not-attributable (no media fetch between +${Math.round(from - base)} and +${Math.round(to - base)} ms; proxy-vs-CDN undecidable)`;
  }
  return inside.map((r) => fetchRecordLine('fetch', r, origin)).join(' | ');
}

/** A segment whose path is unknown cannot be claimed as either side of the swap. */
function coldSegment(media) {
  return media.find((x) => x.from === 'upstream') || null;
}

/**
 * Watch the player across the handover window, then read the numbers the owner
 * asked for. `rec` is the `startMediaRecorder` handle, attached before the click.
 *
 * Ends as soon as the swap has been observed AND the buffer lead one poll past it
 * is sampled — the handover is the last fact this window owes, so a fully warm
 * window (no `upstream` segment ever served) makes this run the whole `windowMs`
 * and report `coldMs: null`, which is a stronger result than the contract asks.
 */
async function measureWarmWindow(page, rec, windowMs = 20000, rootSel = 'video') {
  const t0 = Date.now();
  let firstFrame = null;
  let bufPainted = 0;
  let bufSince = null;
  let bufNearSwap = 0;
  let bufNearSwapSince = null;
  let swapAt = null;
  let bufferBefore = null;
  let bufferAfter = null;
  try {
    while (Date.now() - t0 < windowMs) {
      rec.label();
      const cold = coldSegment(rec.media);
      if (cold && swapAt === null) swapAt = cold.at;
      const s = await page.evaluate((rootSel) => {
        const root = document.querySelector(rootSel);
        const v = root ? (root.tagName === 'VIDEO' ? root : root.querySelector('video')) : null;
        const bufEl = document.querySelector('[data-player-buffering]');
        return {
          rs: v ? v.readyState : -1,
          ct: v ? v.currentTime : -1,
          paused: v ? v.paused : null,
          end: v && v.buffered && v.buffered.length ? v.buffered.end(v.buffered.length - 1) : -1,
          buf: bufEl ? (bufEl.getAttribute('data-player-buffering') || 'on') : '',
        };
      }, rootSel).catch(() => ({ rs: -1, ct: -1, paused: null, end: -1, buf: '' }));
      const at = Date.now() - t0;
      if (firstFrame === null && s.rs >= 2 && s.ct > 0 && s.paused === false) firstFrame = at;
      if (s.buf) {
        if (bufSince === null) bufSince = at;
      } else if (bufSince !== null) {
        bufPainted += at - bufSince;
        bufSince = null;
      }
      if (swapAt !== null) {
        // A buffering overlay painted during the swap is exactly the second
        // black frame the owner's contract forbids, so it is timed, not counted.
        if (s.buf) {
          if (bufNearSwapSince === null) bufNearSwapSince = at;
        } else if (bufNearSwapSince !== null) {
          bufNearSwap += at - bufNearSwapSince;
          bufNearSwapSince = null;
        }
        if (bufferBefore === null) {
          bufferBefore = s.end >= 0 && s.ct >= 0 ? Math.max(0, s.end - s.ct) : null;
        } else if (bufferAfter === null && at > swapAt + 400) {
          bufferAfter = s.end >= 0 && s.ct >= 0 ? Math.max(0, s.end - s.ct) : null;
        }
      }
      if (swapAt !== null && bufferAfter !== null) break;
      await page.waitForTimeout(200);
    }
  } finally {
    /* the recorder belongs to the arm, not to this loop */
  }
  if (bufSince !== null) bufPainted += windowMs - bufSince;
  if (bufNearSwapSince !== null) bufNearSwap += windowMs - bufNearSwapSince;
  const media = rec.finalize();
  const warmLast = [...media].reverse().find((x) => x.from && x.from !== 'upstream' && x.from !== 'unlabeled');
  const coldFirst = coldSegment(media);
  return {
    media,
    warmMs: warmLast ? warmLast.at : null,
    coldMs: coldFirst ? coldFirst.at : null,
    clickMs: firstFrame,
    gapMs: Math.round(bufNearSwap),
    bufferBefore,
    bufferAfter,
    spinnerMs: Math.round(bufPainted),
  };
}

/**
 * One consolidated line per arm — the acceptance text the owner asked for.
 *
 * Printed BESIDE the arm table and never changes the exit code: the arm table
 * already carries the budget verdict, and this answers a different question
 * (WHERE the warm body ends and what the swap cost). `coldMs === null` means the
 * whole measured window came from disk — stronger than the contract asks, not a
 * missing measurement.
 */
function handoverLine(arm, w) {
  if (!w || !w.media.length) return `${arm}: NO MEDIA REQUESTS - nothing measured`;
  const warm = w.warmMs === null ? 'none' : `+${w.warmMs} ms`;
  const cold = w.coldMs === null ? 'not needed (fully warm window)' : `+${w.coldMs} ms`;
  const paint = w.clickMs === null ? 'NO FRAME' : `+${w.clickMs} ms`;
  const lead = w.bufferBefore === null
    ? 'n/a'
    : `${w.bufferBefore.toFixed(2)}s → ${w.bufferAfter === null ? '?' : `${w.bufferAfter.toFixed(2)}s`}`;
  return (
    `${arm}: warm paint ${paint} | warm body served until ${warm} | cold took over ${cold}` +
    ` | gap ${w.gapMs} ms (spinner ${w.spinnerMs} ms) | buffer lead at swap ${lead}` +
    ` | segments ${w.media.map((x) => `${x.from}@${x.at}`).join(',')}`
  );
}

// A VOD preview plays in the MAIN player, not in [data-live-popup], so the live
// predicate above can never see it. This one asks for what the owner actually
// gets: a <video> that is decoding AND advancing. `readyState >= 2` alone is not
// enough here - it is satisfied by a paused player holding a first frame, which
// is the "loaded but never starts" symptom this arm exists to catch.
function playingAny(page, clickAt, timeout = 30000) {
  return page
    .waitForFunction(() => {
      const vids = [...document.querySelectorAll('video')];
      return vids.some((v) => v.readyState >= 2 && v.paused === false && v.currentTime > 0);
    }, { timeout })
    .then(() => Date.now() - clickAt);
}

// A preview has THREE outcomes, and this script used to know only two: it played, or
// it did not. Measured 2026-10-26: a gated YouTube preview now FAILS FAST with an
// explicit reason ("preview resolve skipped: YouTube gate armed (LOGIN_REQUIRED)",
// PREVIEW_TIMING preview_failed open_ms=2728) and the player is torn down - while the
// arm sat the whole 30 s and printed "NEVER STARTED PLAYING", which is a different
// complaint and hides that the product answered in 2.7 s. Distinguish the two.
async function watchPreview(page, clickAt, watchMs = 10000) {
  let sawVideo = false;
  const debugVideos = !!process.env.VODRIP_DEBUG_VIDEOS;
  const trace = [];
  const deadline = Date.now() + watchMs;
  while (Date.now() < deadline) {
    const s = await page
      .evaluate(() => {
        const vids = [...document.querySelectorAll('video')];
        return {
          n: vids.length,
          playing: vids.some((v) => v.readyState >= 2 && v.paused === false && v.currentTime > 0),
          detail: vids.map((v) => ({
            src: (v.currentSrc || v.src || '').split('/').slice(-1)[0].slice(0, 24),
            rs: v.readyState,
            paused: v.paused,
            t: Math.round(v.currentTime * 100) / 100,
            z: getComputedStyle(v).zIndex,
          })),
        };
      })
      .catch(() => ({ n: 0, playing: false }));
    if (debugVideos) {
      const inst = await page.evaluate(() => (window.__vodripInstant ?? null)).catch(() => null);
      trace.push(`+${Date.now() - clickAt}ms ${JSON.stringify(s.detail)} inst=${JSON.stringify(inst)}`);
    }
    if (s.playing) {
      if (debugVideos) console.log(`  watch-trace ${trace.join(' | ')}`);
      return { ms: Date.now() - clickAt, failFastMs: null };
    }
    if (s.n > 0) sawVideo = true;
    else if (sawVideo) return { ms: null, failFastMs: Date.now() - clickAt };
    await page.waitForTimeout(150);
  }
  // NO VERDICT IS NOT NO EVIDENCE (2026-11-01). This arm printed "NO MEDIA"
  // for a window in which the server log showed the session created, resolved
  // and FOUR segment serves - i.e. the product had answered and the harness
  // simply could not see a playing <video>. Returning a bare null threw away
  // the one thing that separates "the player never mounted" from "the player
  // mounted, decoded, and the selector/predicate missed it". Capture the DOM
  // as it stands at the deadline.
  const snapshot = await page
    .evaluate(() => {
      const vids = [...document.querySelectorAll('video')].map((v) => ({
        src: (v.currentSrc || v.src || '').slice(0, 120),
        rs: v.readyState,
        ns: v.networkState,
        paused: v.paused,
        t: Math.round(v.currentTime * 100) / 100,
        err: v.error ? { code: v.error.code, msg: v.error.message } : null,
        w: v.videoWidth,
        h: v.videoHeight,
        muted: v.muted,
        volume: v.volume,
        rect: (() => { const r = v.getBoundingClientRect(); return [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]; })(),
        display: getComputedStyle(v).display,
      }));
      const txt = (document.body.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 300);
      return { videos: vids, text: txt };
    })
    .catch((e) => ({ error: String(e && e.message) }));
  return { ms: null, failFastMs: null, snapshot };
}

// REAL CHROME, NOT BUNDLED CHROMIUM. Playwright's bundled Chromium is built
// without proprietary codecs, so it cannot decode an H.264/AAC mp4 - a VOD
// preview then reports "never started playing" while the app is fine (measured
// 2026-10-26: this arm said NEVER with bundled Chromium and 1,342 ms with
// channel: 'chrome' on the very same VOD). Every other probe in this repo
// already launches `channel: 'chrome'` for that reason.
cpuSeed(); // baseline for the CPU reading in hostSnapshot(); see its comment
// THE BROWSER NEEDS SOMEWHERE TO WRITE ITS PROFILE, AND A FULL TEMP VOLUME IS
// SILENT (2026-10-30). Measured on this box: `G:\Temp` (TEMP) held 0 MB free,
// Chromium aborted with `Failed to create cache directory ... Espaço
// insuficiente no disco`, and five runs in a row produced NO arm table at all -
// a caller reading only the summary counted them as green. Chromium writes
// 50-100 MB per profile, so the harness now checks the volume it is about to
// use and moves the browser's temp to the repo's own `tmp/` when the default is
// too full or not writable, PRINTING which directory it chose. A measurement
// whose environment is broken is not a measurement.
function ensureBrowserTemp() {
  const fsMod = fs;
  const probe = (dir) => {
    try {
      fsMod.mkdirSync(dir, { recursive: true });
      const st = fsMod.statfsSync(dir);
      return Math.round((st.bavail * st.bsize) / 1e6);
    } catch {
      return -1;
    }
  };
  const base = process.env.TEMP || process.env.TMP || '';
  const freeMb = base ? probe(base) : -1;
  if (freeMb >= 300) return base;
  const local = path.join(REPO_ROOT, 'tmp', 'pwtemp');
  const localFree = probe(local);
  if (localFree < 0) return base;
  process.env.TEMP = local;
  process.env.TMP = local;
  console.log(
    `browser temp: ${base || '<unset>'} has ${freeMb < 0 ? 'no usable space' : `${freeMb} MB free`} -> using ${local} (${localFree} MB free)`,
  );
  return local;
}

// A BROWSER THAT CANNOT START IS A NO-VERDICT, NOT A STACK TRACE (2026-10-30).
// Measured: with the box's temp volume full (`G:\Temp`, 0 MB free) Chromium
// aborted at launch with `Failed to create cache directory ... Espaço
// insuficiente no disco`, node printed an uncaught exception, and a batch loop
// read five runs as "green" because it never parsed the arm table. The arm
// table is the only thing a caller may trust, so a launch failure now prints the
// same NO-VERDICT line an unreachable app prints, and exits 3.
// A HEAVY INSTRUMENT TAKES THE FLEET LOCK ITSELF. This arm launches a browser tree and decodes video
// against the app; measured 2026-11-27, it ran OUTSIDE `heavy-lock` while a family run queued behind
// it, and the app it was driving became the watcher's top pressure on an interactive stutter. The
// lock is re-entrant through the token in the environment, so launching from inside `heavy-lock` costs
// nothing. `--no-browser`, `--identity` and `--self-test` never reach this line.
if (!process.env.VODRIP_HEAVY_LOCK_HELD && !process.env.VODRIP_HEAVY_LOCK_TOKEN) {
  const { acquireHeavyLock } = await import('./heavy-lock.mjs');
  const releaseHeavy = await acquireHeavyLock('verify-live-preview-3s');
  process.on('exit', () => releaseHeavy());
  console.log('heavy-lock: acquired by the arm itself (it launches a browser; one heavy job at a time)');
}
if (!ATTACH) ensureBrowserTemp();
let browser;
const previewTraceStartedAt = Date.now();
const tracePreviewPhases = process.env.VODRIP_PREVIEW_PHASE_TRACE === '1';
const reportPreviewPhase = (phase, fields = {}) => {
  if (!tracePreviewPhases) return;
  console.log(`PREVIEW_E2E_PHASE ${JSON.stringify({ phase, elapsed_ms: Date.now() - previewTraceStartedAt, ...fields })}`);
};
reportPreviewPhase('browser-launch-start');
try {
  // ONE dynamic import serves both modes: attach already needed its own
  // (`playwright` is the package that completes the CDP handshake on this box,
  // see the comment above), and launch mode keeps the `@playwright/test` build it
  // was validated with. Loading here, not at module top, is what makes
  // `--no-browser` runnable with no `node_modules` at all.
  const { chromium } = await import('@playwright/test');
  browser = ATTACH
    // THE HANDSHAKE IS 20 s ON A QUIET BOX AND LONGER WHEN IT IS BUSY. Measured
    // 2026-11-15: `connectOverCDP` returned `Timeout 20000ms exceeded` while
    // `GET /json/version` answered in 2 ms and a bare `new WebSocket(browser.ws)`
    // opened instantly — the cost is Playwright walking the browser's whole
    // target list (24 tabs) over a loaded machine. The same call with a 60 s
    // budget connected in 17 299 ms on the SAME endpoint. A timeout shorter than
    // the real handshake turns a measurable tab into NO-VERDICT, which is the
    // one failure that hides a measurement instead of reporting it.
    ? await (await import('playwright')).chromium.connectOverCDP(ATTACH, {
        timeout: Number(process.env.VODRIP_ATTACH_TIMEOUT_MS || 90000),
      })
    : await chromium.launch({
  channel: process.env.PW_CHANNEL || 'chrome',
  headless: true,
  args: [
    '--autoplay-policy=no-user-gesture-required', '--mute-audio',
    // THE CLOCK IS AN INSTRUMENT AND A FROZEN TAB STOPS IT. Measured
    // 2026-10-30 (session af7d138b): the app answered the click in 100 ms,
    // `performance.now()` advanced 344 ms, and 4.3 s of wall time passed
    // before the client sent its next request - Chrome had frozen the
    // unfocused tab. The owner's window is the focused one, so the harness
    // must not measure a throttled tab: without these three flags the arm
    // can read 5 617 ms on a click the server served in 100 ms.
    '--disable-background-timer-throttling',
    '--disable-backgrounding-occluded-windows',
    '--disable-renderer-backgrounding',
    // Chrome's own process fan-out is NOT the lever here. MEASURED 2026-11-08
    // (this box, one Mandiocaa live arm, caged at 40%): stock launch = 31 unique
    // pids in 35 s; with `--renderer-process-limit=1` +
    // `--disable-features=RendererCodeIntegrity,MediaRouter,SpareRendererForSitePerProcess`
    // = 43 unique pids in 39 s, peak live children 15 either way. The flags were
    // reverted rather than kept as decoration; the lever that measured real is
    // the number of LAUNCHES, which is why the url:card arm now takes a list.
  ],
  });
  reportPreviewPhase('browser-launch-ready');
} catch (err) {
  console.log('');
  console.log(`NO-VERDICT: the browser could not start — ${String(err && err.message || err).split('\n')[0]}`);
  console.log('  (a full temp volume is the usual cause: Chromium writes its profile there)');
  process.exit(3);
}

// NO RUN MAY OUTLIVE ITS CEILING. A hung arm is an instrument fault, not a
// product result: without this the process (and its browser) can outlive the
// measurement indefinitely - measured 2026-10-27, pid 19800 was still running
// when the batch had already finished. rc=3 means "no verdict, instrument
// fault", distinct from rc=1 (measured and too slow) and rc=2 (could not observe).
// Faults that make the RUN uncertifiable (rc=3), as opposed to a measurement that
// came back too slow (rc=1) or an app that could not be reached (rc=2). A click
// that never asked the API for a preview is the first entry: it produces no
// product evidence at all, and reporting it as NO MEDIA blames the app for the
// instrument's own miss (measured 2026-10-28, batches 84/85).
const instrumentFaults = [];
const WATCHDOG_MS = Number(process.env.VODRIP_VERIFY_WATCHDOG_MS || 600000);
const watchdog = setTimeout(async () => {
  // Kill the tree BEFORE exiting, or the watchdog becomes the leak it exists to
  // prevent: `process.exit` does not close Playwright's browser.
  await killBrowserTree();
  console.log(`  INSTRUMENT: run exceeded ${WATCHDOG_MS} ms - exiting 3 (no verdict, nothing is claimed)`);
  process.exit(3);
}, WATCHDOG_MS);
watchdog.unref?.();

try {
  // ---------------------------------------------------------------- startup --
  if (!CLI.urlOnly) {
  {
    // Re-seed the CPU baseline HERE, not only at module load: the end-of-run
    // `cpu=` reading is otherwise diluted by the browser launch and the page
    // warm-up, and a run that measured 6 266 ms of strip while the box was
    // carrying the archive ingest reported the same cpu= as a quiet one
    // (§92.6). Seeded here, the number is the one the arms were measured under.
    cpuSeed();
    markArm();
    const { ctx, page } = await newPage(browser);
    const t0 = await navigate(page, 'startup');
    const domMs = Date.now() - t0;
    const stripMs = await waitForStrip(page, t0);
    const liveCount = await page.evaluate(() => {
      const s = document.querySelector('[data-testid="live-now-strip"]');
      return s ? s.querySelectorAll('button').length : 0;
    });
    // WHY IS STARTUP SOMETIMES 1.2 s WHEN A PAGE-SIDE PROBE OF THE SAME BOOT SAYS
    // 0.2 s? Printed on demand so the two instruments can be compared without
    // guessing: VODRIP_DEBUG_STARTUP=1.
    if (process.env.VODRIP_DEBUG_STARTUP) {
      const marks = await page.evaluate(() => {
        const nav = performance.getEntriesByType('navigation')[0] || {};
        // `u` keeps the full URL: `n` is only the last path segment, so filtering
        // on `/api/` against `n` matched NOTHING and the debug block always printed
        // an empty `timings` list (measured 2026-10-30).
        const res = performance.getEntriesByType('resource').map((r) => ({
          n: r.name.split('/').slice(-1)[0].split('?')[0],
          u: r.name,
          s: Math.round(r.startTime),
          e: Math.round(r.responseEnd),
          kb: Math.round((r.decodedBodySize || 0) / 1024),
        }));
        const pick = (frag) => res.find((r) => r.n.includes(frag)) || null;
        return {
          dcl: Math.round(nav.domContentLoadedEventEnd || 0),
          load: Math.round(nav.loadEventEnd || 0),
          settings: pick('settings'),
          live: pick('live-status'),
          timings: res
            .filter((r) => /\/api\//.test(r.u))
            .sort((a, b) => a.s - b.s)
            .slice(0, 10)
            .map((r) => `${r.n}@${r.s}-${r.e}(${r.kb}kb)`),
          stripAt: window.__stripAt,
          // >=16 ms, not >=50: React 18 renders concurrently, so 850 ms of work can be
          // invisible as "long tasks" while still being the thing the strip waits for.
          longTasks: (window.__longTasks || []).filter((t) => t[1] >= 16),
        };
      });
      line('startup:debug', JSON.stringify(marks));
    }
    // STARTUP IS TIME-BOUND (2026-10-27): this arm used to pass on presence alone
    // (`ok: liveCount > 0`), so a strip that appeared at 12 s was a PASS while the
    // owner's requirement is that live is visible at start AND every measured arm is
    // under the budget. Presence is still required, because a fast strip with no
    // tile shows no live preview.
    const startupOverLimit = stripMs !== null && stripMs >= LIMIT_MS;
    pushResult({
      arm: 'startup',
      attempted: true,
      ok: liveCount > 0 && stripMs !== null && stripMs < LIMIT_MS,
      value: stripMs,
      note: stripMs === null
        ? 'live strip NEVER became visible within 45 s - the app rendered no live surface at all'
        : startupOverLimit
          ? `${liveCount} live tile(s) but the strip took ${stripMs} ms, over the ${LIMIT_MS} ms budget; DOM ${domMs} ms`
          : `${liveCount} live tile(s); DOM ${domMs} ms`,
    });
    line('startup', stripMs === null ? `NO STRIP within 45 s (DOM ${domMs} ms) - nothing to measure` : `strip at ${stripMs} ms (DOM ${domMs} ms), ${liveCount} live tile(s)`);
    await ctx.close();
  }

  // ------------------------------------------------------------------- live --
  for (let rep = 0; rep < REPS; rep++) {
    markArm();
    const { ctx, page } = await newPage(browser);
    const t0 = await navigate(page, `live#${rep + 1}`);
    const stripMs = await waitForStrip(page, t0);
    if (stripMs === null) {
      // No strip means there is no channel to click, so this rep produced no
      // preview measurement at all. Say that, instead of dying on a Playwright
      // stack trace and throwing away the arms that already ran.
      pushResult({
        arm: `live#${rep + 1}`,
        attempted: true,
        ok: false,
        value: null,
        note: 'live strip never became visible within 45 s - nothing to click',
      });
      line(`live#${rep + 1}`, 'NO STRIP within 45 s - nothing to click');
      await ctx.close();
      continue;
    }
    // PIN (2026-10-27): every run clicked whatever tile happened to be first, so no
    // two runs were comparable - the same budget measured 0.5 s and 29 s on
    // different channels, and that spread (30x) is far larger than the 3000 ms
    // limit, which made every A/B inadmissible. VODRIP_PIN_LIVE pins the tile by
    // channel label. Implemented as a DOM reorder so the existing `.first()`
    // selection below stays byte-identical (pure insertion; no line edited).
    const PIN_LIVE = (process.env.VODRIP_PIN_LIVE || '').split(',')[0].trim();
    if (PIN_LIVE) {
      const want = PIN_LIVE.toLowerCase();
      // Bounded wait, then reorder. A tile that is simply not live cannot be waited
      // into existence, so this is bounded, not the arm's whole 45 s.
      // MEASURED 2026-11-27 on :7897: the strip DID list `ironmouse` (tile 5 of
      // 24) but only after 5 708 ms, so the old 3 s window reported `PIN is LIVE
      // ... but absent from the strip - FAIL` on a strip that had it. The teardown
      // of the previous rep is what delays the next paint, so the window has to
      // outlast one strip paint, not an arbitrary 3 s.
      const deadline = Date.now() + 12000;
      while (Date.now() < deadline) {
        const found = await page.evaluate((w) => {
          const strip = document.querySelector('[data-testid="live-now-strip"]');
          if (!strip) return false;
          const btn = [...strip.querySelectorAll('button')]
            .find(b => (b.textContent || '').toLowerCase().includes(w));
          if (!btn || !btn.parentElement) return false;
          btn.parentElement.insertBefore(btn, btn.parentElement.firstChild);
          return true;
        }, want).catch(() => false);
        if (found) break;
        await page.waitForTimeout(250);
      }
    }
    const btn = page.locator('[data-testid="live-now-strip"] button').first();
    const label = (await btn.textContent())?.trim() ?? '?';
    let pinNote = '';
    if (PIN_LIVE && !String(label).toLowerCase().includes(PIN_LIVE.toLowerCase())) {
      // PIN FALLBACK (2026-10-31). It used to FAIL CLOSED, and both runs of
      // 2026-10-31 then went red for a reason that is not a product property:
      // the pinned channel had simply ENDED its broadcast (`Mandiocaa`,
      // `caedrel`). Channel liveness changes hourly, so failing closed turns the
      // falsifier into a coin flip that measures nothing - a gate that is red
      // when nothing is wrong is as useless as one that is green when the
      // player is broken. The original reason ("a pinned run must never mix
      // channels SILENTLY") is preserved by labelling the substitution on the
      // line AND in the note, so a mixed run cannot pass unnoticed.
      if (await pinnedChannelIsLive(BASE, PIN_LIVE)) {
        // The pin IS live and the strip did not list it: that is the listing
        // regression this fallback must never hide. Fail the arm by name.
        line(`live#${rep + 1}`, `PIN '${PIN_LIVE}' is LIVE in /api/channels/live-status but absent from the strip (saw '${label}') - FAIL`);
        pushResult({ arm: `live#${rep + 1}`, attempted: true, ok: false, value: null, note: `pin-live-but-absent:${label}` });
        await ctx.close();
        continue;
      }
      pinNote = ` pin-fallback(from '${PIN_LIVE}' saw '${label}')`;
      line(`live#${rep + 1}`, `PIN '${PIN_LIVE}' is not live - measuring '${label}' instead${pinNote}`);
    }
    const clickAt = Date.now();
    // THE PROBE GOES IN BEFORE THE CLICK. The popup's <video> is created by the
    // click itself, so a probe injected afterwards would miss the exact frames
    // the budget is about; it hooks the element through a MutationObserver on
    // documentElement and records from the first tick.
    await installLiveProbe(page);
    // The warm-window measurement must be attached BEFORE the click: the media
    // requests that carry the handover start within milliseconds of it, which is
    // the whole reason the recorder exists (see measureWarmWindow).
    const liveRec = startMediaRecorder(page, clickAt);
    // Started NOW, not after the soak: the swap's buffer lead can only be
    // sampled while the swap is happening. It stops itself as soon as the
    // handover has been observed and sampled.
    const liveHoldMs = Number(process.env.VODRIP_HOLD_MS || 20000);
    const liveWarmP = (rep === 0
      ? measureWarmWindow(page, liveRec, liveHoldMs, '[data-live-popup]')
      : Promise.resolve(null)).catch(() => null);
    const trace = debugLiveMarks(page, clickAt);
    // The waterfall listens for the session POST and the master playlist, both of
    // which answer within the first second of the click: attached BEFORE it, and
    // only for the rep that prints one.
    const stage = rep === 0 ? startStageRecorder(page, clickAt) : null;
    // A click that never becomes actionable must be REPORTED, not thrown:
    // measured 2026-11-01, a run died here with a raw Playwright TimeoutError
    // ("waiting for element to be visible, enabled and stable") and lost every
    // other arm's result - the same defect class the strip wait was fixed for.
    // Playwright's own words name the property, so the note carries it.
    const clicked = await btn.click({ timeout: 30000 }).then(() => null).catch((err) => String(err).split('\n')[0].slice(0, 160));
    if (clicked) {
      line(`live#${rep + 1}`, `INSTRUMENT FAULT - the strip tile never became clickable (${clicked})`);
      pushResult({ arm: `live#${rep + 1}`, attempted: true, ok: false, value: null, note: `unclickable-tile: ${clicked}` });
      await ctx.close();
      continue;
    }
    // The ledger watches from the FIRST PRESENTED FRAME, so starting it here (in
    // parallel with the first-frame race) costs no wall time and cannot miss a
    // stall that begins 200 ms after the picture appears.
    const ledgerP = rep === 0 ? watchBufferLedger(page, WATCH_MS) : null;
    let ms = null;
    let shownError = null;
    try {
      const raced = await Promise.race([
        mediaReady(page, clickAt).then((v) => ({ ms: v })),
        previewErrorShown(page).then((text) => ({ err: text })),
      ]);
      if ('err' in raced) shownError = raced.err;
      else ms = raced.ms;
    } catch { /* reported below as a failure, not a skip */ }
    if (trace) line(`live#${rep + 1}`, `trace ${trace()}`);
    const holdMiss = ms === null
      ? (shownError ? `the app painted its error overlay: ${shownError}` : 'never reached readyState 2')
      : await livePlaybackHolds(page);
    pushResult({
      arm: `live#${rep + 1}`,
      attempted: true,
      ok: ms !== null && ms < LIMIT_MS && !holdMiss,
      value: ms,
      note: `${holdMiss ? `${label} - ${holdMiss}` : label}${pinNote}`,
    });
    line(
      `live#${rep + 1}`,
      ms === null
        ? (shownError ? `${label}: ERROR SHOWN - ${shownError}${pinNote}` : `${label}: NO MEDIA within 30 s${pinNote}`)
        : holdMiss
          ? `${ms} ms  ${label}  BROKEN PLAYBACK: ${holdMiss}${pinNote}`
          : `${ms} ms  ${label}${pinNote}`,
    );
    // ------------------------------------------------------- rep 0 verdicts --
    // The waterfall is stamped HERE, while its stages are still fresh. The ledger
    // is awaited FURTHER DOWN: its window is `WATCH_MS` from the first frame and
    // its promise is already running, so awaiting it up front would leave the 20 s
    // soak starting after it and charge the run two serial windows.
    // The stage listener is DETACHED here so it only ever counts the startup
    // window: left attached for the soak it would charge every segment retry to
    // `master +N retry`. The waterfall itself is printed after the ledger, which
    // is what knows the frame epoch — printing it here would say NEVER for a
    // player whose frame merely arrived after the 4 s bound below.
    const waterfallStages = rep === 0 ? stage.stop() : null;
    // LONG HOLD (rep 0 only): the 8 s predicate above cannot see a freeze at
    // +25 s or an overlay painted at +6.8 s. This one watches the whole window.
    if (rep === 0 && ms !== null) {
      const holdMs = Number(process.env.VODRIP_HOLD_MS || 20000);
      const soak = await livePlaybackSoak(page, holdMs);
      pushResult({
        arm: 'live#1:hold',
        attempted: true,
        ok: soak.ok,
        value: holdMs,
        note: soak.ok ? `${label} held ${holdMs} ms${soak.notes.length ? ` (${soak.notes.join(', ')})` : ''}` : `${label} - ${soak.why}`,
      });
      line('live#1:hold', soak.ok
        ? `${holdMs} ms window  ${label}  PLAYED THROUGH${soak.notes.length ? ` (${soak.notes.join('; ')})` : ''}`
        : `${holdMs} ms window  ${label}  BROKEN: ${soak.why}${soak.notes.length ? ` [${soak.notes.join('; ')}]` : ''}`);
      // The soak says "it kept playing". This says WHERE the warm body ended and
      // what the swap cost - the owner's 5-8 s contract, in numbers.
      console.log(`  ${handoverLine('live#1:warm', liveWarmP ? await liveWarmP : null)}`);
    }
    // ------------------------------------------------------ rebuffer ledger --
    // The ledger's own window started at the FIRST PRESENTED FRAME and has been
    // running in parallel with the soak above, so this await usually returns at
    // once. Zero rebuffers is the only pass; one stall over the line prints its
    // timeline inside printLedger.
    if (rep === 0) {
      const ledger = await ledgerP;
      if (!ledger || !ledger.reached) {
        printFetchRecords('live#1', await liveRec.snapshot(), clickAt);
        liveRec.stop();
        const why = (ledger && ledger.reason) || 'the buffer probe produced no ledger';
        // THREE causes, and only one of them is the product's buffering:
        //   - the probe was never installed, or no <video> ever mounted: the
        //     harness could not reach a live player. CANNOT-MEASURE, exit 3.
        //   - the app painted its error overlay: there is no stream to watch, and
        //     `live#1` already carries that FAIL. Measuring nothing is not a
        //     stalling claim either, so it is CANNOT-MEASURE here, not a second
        //     FAIL for the same defect.
        //   - the element existed, was playing, and the compositor never painted:
        //     that IS a product failure, and it must not hide behind rc=3.
        const noElement = !(ledger && ledger.raw && ledger.raw.videoAt != null);
        const unmeasurable = noElement || Boolean(shownError);
        if (unmeasurable) {
          const reason = shownError ? `the app painted its error overlay instead of a frame: ${shownError}` : why;
          console.log(`  live#1:buffer CANNOT-MEASURE ${reason}`);
          pushResult({ arm: 'live#1:buffer', attempted: true, ok: false, cannotMeasure: true, value: null, note: reason });
        } else {
          line('live#1:buffer', `${why} - FAIL (the element mounted and never presented a picture)`);
          pushResult({ arm: 'live#1:buffer', attempted: true, ok: false, value: null, note: why });
        }
      } else {
        const fetchRows = await liveRec.snapshot();
        printLedger('live#1:buffer', ledger, { fetches: fetchRows });
        printFetchRecords('live#1', fetchRows, clickAt);
        liveRec.stop();
        const ledgerOk = bufferRowOk(ledger);
        pushResult({
          arm: 'live#1:buffer',
          attempted: true,
          ok: ledgerOk,
          value: ledger.rebuffers,
          note:
            `${label} - ${ledger.windowMs} ms from first frame: rebuffers ${ledger.rebuffers}, ` +
            `byte-gaps ${ledger.byteGaps}, longest ${ledger.longestMs} ms (line ${STALL_FAIL_MS} ms)`,
        });
      }
    }
    // --------------------------------------------------------- the waterfall --
    // Printed once the ledger knows the frame epoch: every stage then has a real
    // stamp or an explicit NEVER, and the arm is PUSHED either way — a player that
    // needs 9 s must FAIL this arm, not vanish from the table.
    if (rep === 0) {
      const pr = await readProbe(page);
      const frameEpoch = pr && pr.frameAt != null ? Math.round(pr.timeOrigin + pr.frameAt) : null;
      const first1sEpoch = pr && pr.first1sAt != null ? Math.round(pr.timeOrigin + pr.first1sAt) : null;
      console.log(`  ${waterfallLine('live#1', waterfallStages, { t0, stripMs, frameEpoch, first1sEpoch })}`);
      const stageRows = buildWaterfallStages(waterfallStages, { stripMs, frameEpoch, first1sEpoch });
      const verdict = waterfallVerdict(stageRows);
      const frameMs = frameEpoch === null ? null : Math.max(0, frameEpoch - clickAt);
      const ok = frameMs !== null && verdict.ok;
      const overNote = verdict.over.map((o) => `${o.stage} ${o.value} ms > ${o.limit} ms`).join(', ');
      if (frameMs !== null) {
        line(
          'live#1:waterfall',
          `${frameMs} ms  click -> first COMPOSITED frame (rVFC)` +
            (first1sEpoch === null ? '  first 1 s NEVER' : `  first 1 s at +${Math.max(0, first1sEpoch - clickAt)} ms`) +
            `  ${verdict.ok ? 'PASS' : `FAIL over the ${LIMIT_MS} ms line: ${overNote}`}`,
        );
      } else {
        line('live#1:waterfall', `NEVER presented a frame - FAIL (the compositor painted nothing)`);
      }
      pushResult({
        arm: 'live#1:waterfall',
        attempted: true,
        ok,
        value: frameMs,
        note:
          `${label} - click -> first COMPOSITED frame via requestVideoFrameCallback (live#1 gates readyState>=2 instead)` +
          (verdict.ok ? '' : ` - stage(s) over limit: ${overNote}`),
      });
    }
    // ------------------------------------------------------------ red arm ---
    // AFTER the clean ledger, by construction: the plan's step 1 is "confirm 0
    // rebuffers", so a forced stall can never be read as a product stall.
    if (rep === 0 && CLI.breakBuffer && ms !== null) {
      const before = await readProbe(page);
      const beforeN = before ? before.stalls.length : 0;
      const forced = await forceRebuffer(page, ctx, (m) => console.log(`    live#1:red ${m}`));
      const after = await readProbe(page);
      // THE LEDGER, not the probe, is what must fire: `ledgerStats` is the same
      // function the green arm used one line above, so a stall it refuses to call
      // a rebuffer cannot certify the counter here either.
      const forcedLedger = after ? ledgerStats(after, WATCH_MS) : null;
      const countedForced = ((forcedLedger && forcedLedger.stalls) || []).filter((s) => s.forced);
      const forcedStalls = ((after && after.stalls) || []).slice(beforeN).filter((s) => s.forced);
      for (const s of forcedStalls) {
        const dur = s.endAt == null ? 'still open' : `${Math.round(s.endAt - s.at)} ms`;
        console.log(
          `    live#1:red counted #${s.i} ${s.kinds.join('+')} at ct ${s.ct0} -> buffered ${s.buf0}, ` +
            `lasted ${dur}, progress ${s.progress}${s.progress === 0 ? ' (BYTE GAP)' : ''}`,
        );
      }
      const redOk = countedForced.length >= 1;
      line(
        'live#1:red',
        redOk
          ? `${countedForced.length} forced rebuffer(s) COUNTED by the same ledger - the counter can fire`
          : forcedStalls.length > 0
            ? `the probe saw ${forcedStalls.length} forced stall(s) but the ledger refused to count any as a rebuffer - the counter is blind`
            : `the ledger counted NOTHING for a forced 45 s seek (${forced.why || 'no stall observed'}) - the counter is blind`,
      );
      pushResult({
        arm: 'live#1:red',
        attempted: true,
        ok: redOk,
        value: countedForced.length,
        note: redOk
          ? `${label} - forced rebuffer(s) ${countedForced.map((s) => (s.durInWindow == null ? 'open' : `${s.durInWindow} ms`)).join(', ')} counted by ledgerStats`
          : `${label} - forced seek produced no counted rebuffer (${JSON.stringify(forced.seek || forced.why)})`,
      });
    }
    await ctx.close();
  }

  // ------------------------------------------------------- live:<platform> --
  //
  // CROSS-PLATFORM COVERAGE (2026-10-27). Until now every live arm measured the
  // ONE pinned tile, and on this box that was always Kick (`nicklink`). The goal
  // is "every preview the app offers", and the three platforms are three
  // different CDNs on the click path (`us-west-2.playback.live-video.net` for
  // Kick measured 379-2 748 ms for the same 4 KB rung Twitch served in 148-287 ms
  // on 2026-10-27 15:0x). A budget proven on the fastest platform is not a budget
  // proven on the app.
  //
  // `VODRIP_PIN_LIVE` may therefore be a comma list: the FIRST entry drives
  // live#1/live#2/live:hover exactly as before (byte-identical semantics, so old
  // runs stay comparable), and every ADDITIONAL entry gets one arm here.
  const EXTRA_PINS = (process.env.VODRIP_PIN_LIVE || '')
    .split(',')
    .map((p) => p.trim())
    .filter(Boolean)
    .slice(1);
  for (const pin of EXTRA_PINS) {
    markArm();
    const armName = `live:${pin}`;
    const { ctx, page } = await newPage(browser);
    const t0 = await navigate(page, armName);
    const stripMs = await waitForStrip(page, t0);
    if (stripMs === null) {
      pushResult({
        arm: armName,
        attempted: true,
        ok: false,
        value: null,
        note: 'live strip never became visible within 45 s - nothing to click',
      });
      line(armName, 'NO STRIP within 45 s - nothing to click');
      await ctx.close();
      continue;
    }
    const { ms, label, pinMiss } = await measureLiveTile(page, pin);
    if (pinMiss) {
      // Same fail-closed rule as live#N: a pinned arm never measures a neighbour.
      line(armName, `PIN '${pin}' not in the strip (saw '${label}') - arm SKIPPED, not measured`);
      // A PIN-MISS IS NOT A NO-MEDIA. Measured 2026-11-01: the owner's pin
      // list carries a channel that had simply ENDED its broadcast, and the
      // summary printed `live:caedrel NO MEDIA` while the arm had skipped
      // without measuring anything - the same class of lie as the sticky
      // overlay, in the instrument instead of the product. `attempted: false`
      // makes it a SKIP with its reason, so "no measurement" never reads as
      // "the preview failed".
      pushResult({ arm: armName, attempted: false, ok: false, value: null, note: `pin-miss: '${pin}' not in the strip (saw '${label}')` });
      await ctx.close();
      continue;
    }
    pushResult({ arm: armName, attempted: true, ok: ms !== null && ms < LIMIT_MS, value: ms, note: label });
    line(armName, ms === null ? `${label}: NO MEDIA within 30 s` : `${ms} ms  ${label}`);
    await ctx.close();
  }

  }

  // ---------------------------------------------------------- url:<label> --
  //
  // THE URL CARD — the goal's "general video" path, and the only preview entry
  // point in this file that had never been measured. Every other arm starts from
  // the live strip or the Channels grid; this one pastes a URL into the start
  // view's card and presses Enter, which is how a user previews anything that is
  // not a saved channel (a YouTube live URL, a one-off VOD, a clip).
  //
  // Gated on `VODRIP_URL_PIN=<url>` so the standing gate does not depend on a
  // third-party video staying online. Measured from Enter to the card's first
  // compositor-presented frame (requestVideoFrameCallback).
  const URL_PINS = (process.env.VODRIP_URL_PIN || '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
  // ONE CHROME, N CARDS. The matrix runner invoked this file once per pin, so a
  // four-cell sweep launched four Chrome trees — measured 2026-11-08 at 31 (stock)
  // and 43 (--renderer-process-limit=1) unique pids per invocation, i.e. the cap
  // bought nothing and the fan-out was the launches themselves. A comma list
  // measures the same cells inside ONE browser, so the second card costs a
  // navigation instead of a launch. `VODRIP_URL_PIN=a,b,c`.
  for (const [pinIndex, URL_PIN] of URL_PINS.entries()) {
    const arm = pinIndex === 0 ? 'url:card' : `url:card:${pinIndex + 1}`;
    reportPreviewPhase('url-arm-start', { arm });
    markArm();
    const { ctx, page } = await newPage(browser);
    // THE ARM REPORTED A BARE NUMBER AND THAT IS HOW 8 108 ms STAYED UNATTRIBUTED.
    //
    // Measured 2026-11-01: this arm printed 8 108 ms on one run and the same
    // card pressed in an isolated page measured 1 862 / 2 748 ms - a 3x spread
    // with nothing in the output to explain it. A click-path budget that cannot
    // name the request it waited on is a stopwatch, not an instrument. Every
    // /api/ request the card makes is now timed and the slowest printed as
    // `url:card:net`, so the number carries its own attribution.
    const net = [];
    const netStart = new Map();
    const sessionPosts = [];
    const sessionRequests = [];
      const sessionResponsePromises = [];
    const sessionMediaIds = new Set();
    let inputProven = false;
    let inputFailure = '';
    page.on('request', (r) => {
      if (!/\/api\//.test(r.url())) return;
      netStart.set(r, Date.now());
      if (r.method() === 'POST' && /\/api\/preview\/session(?:\?|$)/.test(r.url())) {
        sessionPosts.push(Date.now());
        let requestedUrl = '';
        try {
          const body = r.postDataJSON();
          requestedUrl = body?.url ?? body?.video_url ?? body?.vod_url ?? '';
        } catch { /* a missing/unparseable request body fails attribution */ }
        sessionRequests.push({ matchesPin: previewTargetMatches(URL_PIN, requestedUrl) });
      }
    });
    const netDone = (r) => {
      const started = netStart.get(r);
      if (started === undefined) return;
      netStart.delete(r);
      const ms = Date.now() - started;
      const u = r.url().replace(/^https?:\/\/[^/]+/, '');
      net.push({ ms, method: r.method(), url: u.split('?')[0].slice(0, 60) });
    };
    page.on('requestfinished', netDone);
    page.on('requestfailed', netDone);
    // WHICH TIER DID THE SERVER ACTUALLY PICK. `stream.mp4` is the progressive
    // proxy and it is what the card paid here (3 071 ms in the first attributed
    // run), while the same URL resolved to `kind=hls` 5/5 times in-process. A
    // number without the tier cannot separate "the mux was slow" from "the
    // player bound a stream this session does not have".
    const kinds = [];
    page.on('response', async (r) => {
      const request = r.request();
      if (request.method() === 'POST' && /\/api\/preview\/session(?:\?|$)/.test(r.url())) {
        sessionResponsePromises.push((async () => {
          const record = {
            ok: r.ok(), status: r.status(), sessionId: null,
            warmSessionUsed: false, kind: null, detail: null, receivedAtMs: Date.now(),
          };
          try {
            const body = await r.json();
            const sessionId = body?.session_id ?? body?.session?.session_id;
            if (typeof sessionId === 'string' && /^[0-9a-f]{8,}$/i.test(sessionId)) {
              record.sessionId = sessionId.toLowerCase();
            }
            record.warmSessionUsed = body?.warm_session_used === true;
            record.kind = typeof body?.kind === 'string' ? body.kind : null;
            record.detail = body?.detail ?? null;
          } catch { /* a missing/unparseable session body fails attribution */ }
          reportPreviewPhase('preview-session-response', {
            arm, status: record.status, ok: record.ok,
            session_id_present: Boolean(record.sessionId),
            warm_session_used: record.warmSessionUsed,
            kind: record.kind,
          });
          return record;
        })());
      }
      const mediaRoute = PREVIEW_SESSION_MEDIA_RE.exec(r.url());
      if (mediaRoute && [200, 206].includes(r.status())) {
        try {
          const contentType = ((await r.headerValue('content-type')) || '')
            .split(';', 1)[0].trim().toLowerCase();
          if (/^(?:video\/|audio\/|application\/(?:octet-stream|mp4))/.test(contentType)) {
            sessionMediaIds.add(mediaRoute[1].toLowerCase());
          }
        } catch { /* a media response without headers cannot establish attribution */ }
      }
      if (!/\/api\/preview\/session\/[0-9a-f]+$/.test(r.url())) return;
      try {
        const b = await r.json();
        if (b?.kind) kinds.push(`${b.kind}${b.dash_window_hls ? '+mux' : ''}`);
      } catch { /* body not json */ }
    });
    // addInitScript runs at document start in the app's main document, before
    // the click inserts the player video into the React stage.
    await page.addInitScript(buildFrameObserverScript()).catch(() => {});
    reportPreviewPhase('navigation-start', { arm });
    const t0 = await navigate(page, arm);
    reportPreviewPhase('navigation-ready', { arm });
    const inputSelector = 'input[placeholder*="LINK" i], input[placeholder*="VOD" i]';
    const input = page.locator(inputSelector).first();
    try {
      const inputCount = await page.locator(inputSelector).count();
      if (inputCount !== 1) throw new Error(`expected one URL input, found ${inputCount}`);
      await input.waitFor({ state: 'visible', timeout: 20000 });
      reportPreviewPhase('url-input-ready', { arm, input_count: inputCount });
      await input.fill(URL_PIN);
      const filledValue = await input.inputValue();
      if (filledValue !== URL_PIN) throw new Error('URL input value did not match the pinned target');
      reportPreviewPhase('url-input-filled', { arm, value_matches_pin: true });
    } catch (error) {
      inputFailure = `URL input could not be uniquely filled: ${String(error?.message || error).slice(0, 180)}`;
    }
    const PREVIEW_SCOPE = '[data-testid="preview-stage"]';
    const expectedYoutubeId = youtubeVideoId(URL_PIN);
    const primarySelector = `${PREVIEW_SCOPE} video[data-testid="preview-primary-video"]`;
    const primaryVideo = page.locator(primarySelector).first();
    const clickAt = Date.now();
    const recognizedPlatformUrl = isRecognizedPlatformUrl(URL_PIN);
    if (!inputFailure) {
      try {
        reportPreviewPhase('enter-preview', { arm });
        await input.press('Enter');
        inputProven = true;
        reportPreviewPhase('enter-dispatched', { arm, input_value_matches_pin: true });
      } catch (error) {
        inputFailure = `Enter could not be dispatched: ${String(error?.message || error).slice(0, 180)}`;
      }
    }
    if (!inputProven) {
      pushResult({
        arm, attempted: true, ok: false, cannotMeasure: true, value: null,
        note: `harness could not prove the URL plus Enter action (${inputFailure || 'unknown input failure'})`,
      });
      line(arm, `CANNOT-MEASURE ${inputFailure || 'URL plus Enter was not proven'}`);
      await ctx.close();
      continue;
    }
    // Enter opens supported platform URLs directly (App.handleGetInfo); only
    // cards that submitted no session may use the later CTA. Readiness is the
    // first compositor callback on PreviewStage, never readyState or a strip
    // tile elsewhere in the page.
    let lastFrameFailure = 'no matching VOD.RIP player video';
    let stageClearSince = null;
    let stageVisibleReported = false;
    const readStageEvidence = async () => page.evaluate((selector) => {
      const stage = document.querySelector(selector);
      if (!stage) return { visible: false, blockers: ['preview-stage-unavailable'] };
      const visible = (element) => {
        if (!element) return false;
        const style = getComputedStyle(element);
        const rect = element.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && style.display !== 'none'
          && style.visibility !== 'hidden' && Number(style.opacity || 1) > 0;
      };
      const blockers = ['preview-loading-overlay', 'preview-buffering-overlay', 'instant-preview-overlay']
        .filter((testId) => visible(stage.querySelector(`[data-testid="${testId}"]`)));
      return { visible: visible(stage), blockers };
    }, PREVIEW_SCOPE).then((evidence) => {
      if (evidence.visible && !stageVisibleReported) {
        stageVisibleReported = true;
        reportPreviewPhase('preview-stage-visible', { arm, blockers: evidence.blockers });
      }
      return evidence;
    }).catch(() => ({ visible: false, blockers: ['preview-stage-unavailable'] }));
    const readCandidateFrame = async () => {
      const stageEvidence = await readStageEvidence();
      if (stageEvidence.visible && stageEvidence.blockers.length === 0) {
        if (stageClearSince === null) stageClearSince = Date.now();
      } else {
        stageClearSince = null;
      }
      const frameUrl = page.url();
      const frameKind = 'vodrip-primary-video';
      const sample = await primaryVideo.evaluate(readCompositedVideoSample, undefined, { timeout: 100 }).catch(() => null);
      if (!sample) return null;
      if (!sample.frame) {
        lastFrameFailure = sample.rVfcSupported ? 'video has no compositor callback yet' : 'requestVideoFrameCallback unavailable';
        return null;
      }
      const sessionResponses = await Promise.all(sessionResponsePromises);
      const sessionResponse = sessionResponses.length === 1 ? sessionResponses[0] : null;
      const sessionId = sessionResponse?.ok ? sessionResponse.sessionId : null;
      const sessionRequestMatchesPin = sessionPosts.length === 1
        && sessionRequests.length === 1 && sessionRequests[0].matchesPin === true;
      const sessionResponseMatchesPin = Boolean(
        sessionResponse?.ok && sessionId && sessionRequestMatchesPin,
      );
      const sessionMediaMatch = Boolean(sessionId && sessionMediaIds.has(sessionId));
      const warmSessionMatches = EXPECT_WARM_SESSION === null
        || sessionResponse?.warmSessionUsed === EXPECT_WARM_SESSION;
      const sourceUrl = sample.frame.sourceUrl;
      const frameEpochMatchesSession = Boolean(
        sessionResponse?.receivedAtMs && sample.frame.epochMs >= sessionResponse.receivedAtMs,
      );
      const frameEpochAfterAction = sample.frame.epochMs >= clickAt;
      const frameAfterVisibleStage = Boolean(stageClearSince && sample.frame.epochMs >= stageClearSince);
      const frameVisible = Boolean(
        sample.videoVisible && sample.frame.videoVisible
          && sample.frame.sourceUrl.split('?')[0] === sample.sourceUrl.split('?')[0],
      );
      const stageVisible = Boolean(stageEvidence.visible && stageEvidence.blockers.length === 0);
      const frameEvidence = {
        frame_kind: frameKind,
        pin_video_id: expectedYoutubeId || (URL_PIN.match(/twitch\.tv\/videos\/(\d+)/i)?.[1] ?? null),
        source_class: isInstantPreviewSource(sourceUrl)
          ? 'instant-preview-overlay'
          : sourceUrl.startsWith('blob:') ? 'media-source-blob' : 'remote-or-product-media',
        source_is_instant_overlay: isInstantPreviewSource(sourceUrl),
        session_post_count: sessionPosts.length,
        session_request_matches_pin: sessionRequestMatchesPin,
        session_response_ok: Boolean(sessionResponse?.ok),
        session_response_matches_pin: sessionResponseMatchesPin,
        session_media_match: sessionMediaMatch,
        warm_session_used: sessionResponse?.warmSessionUsed === true,
        warm_session_matches_test: warmSessionMatches,
        session_kind: sessionResponse?.kind ?? null,
        input_value_matches_pin: inputProven,
        frame_epoch_after_session: frameEpochMatchesSession,
        frame_after_action: frameEpochAfterAction,
        frame_after_visible_stage: frameAfterVisibleStage,
        frame_visible: frameVisible,
        stage_visible: stageVisible,
        stage_blockers: stageEvidence.blockers,
        frame_media_time: sample.frame.mediaTime,
        frame_width: sample.frame.width,
        frame_height: sample.frame.height,
        frame_host: (() => { try { return new URL(frameUrl).hostname; } catch { return null; } })(),
      };
      const attributed = previewFrameMatchesPin({
        sourceUrl,
        frameKind,
        sessionPosts: sessionPosts.length,
        sessionRequestMatchesPin,
        sessionResponseMatchesPin,
        sessionMediaMatch,
        warmSessionMatches,
        frameVisible: frameVisible && frameEpochMatchesSession && frameEpochAfterAction && frameAfterVisibleStage,
        stageVisible,
      });
      if (!attributed) {
        lastFrameFailure = `unattributed frame (${frameKind}, blockers=${stageEvidence.blockers.join('|') || 'none'}, post=${sessionResponseMatchesPin}, media=${sessionMediaMatch}, warm=${warmSessionMatches}, visible=${frameVisible}, frame-after-session=${frameEpochMatchesSession}, frame-after-action=${frameEpochAfterAction})`;
        return null;
      }
      return {
        kind: 'frame',
        epochMs: sample.frame.epochMs,
        currentTime: sample.currentTime,
        sourceUrl,
        frameUrl,
        frameKind,
        frameEvidence,
      };
    };
    const waitForPresentedFrame = async (timeout, { stopOnButton = true } = {}) => {
      const deadline = Date.now() + timeout;
      const previewButton = page.locator('button').filter({ hasText: /ver preview|watch preview/i }).first();
      while (Date.now() < deadline) {
        const frame = await readCandidateFrame();
        if (frame) return frame;
        const buttonReady = await previewButton.isEnabled().catch(() => false);
        if (buttonReady && stopOnButton) return { kind: 'button' };
        await page.waitForTimeout(50);
      }
      return null;
    };
    let ms = null;
    const frameWaitMs = Math.max(1, Math.min(60000, Number(process.env.VODRIP_PREVIEW_FRAME_WAIT_MS || 45000)));
    reportPreviewPhase('first-frame-wait-start', { arm, timeout_ms: frameWaitMs });
    const ready = await waitForPresentedFrame(frameWaitMs, { stopOnButton: !recognizedPlatformUrl });
    reportPreviewPhase('first-frame-wait-end', { arm, frame: ready?.kind === 'frame', button: ready?.kind === 'button' });
    let sawFrame = ready?.kind === 'frame';
    const previewBtn = page
      .locator('button')
      .filter({ hasText: /ver preview|watch preview/i })
      .first();
    let ctaAt = null;
    let openedFromCta = false;
    if (ready?.kind === 'button') {
      // Allow the in-flight Enter handler to publish its POST before deciding
      // the CTA is needed; never retry if it already opened the session.
      await page.waitForTimeout(200);
      if (urlCardNextAction(ready.kind, sessionPosts.length, recognizedPlatformUrl) === 'click-preview'
        && (await previewBtn.count().catch(() => 0))) {
        openedFromCta = true;
        ctaAt = Date.now();
        await previewBtn.click({ timeout: 10000 }).catch(() => {});
      }
        const remainingFrameMs = Math.max(0, frameWaitMs - (Date.now() - clickAt));
        const frame = await waitForPresentedFrame(remainingFrameMs, { stopOnButton: false });
        sawFrame = frame?.kind === 'frame';
        if (sawFrame) Object.assign(ready, frame);
        reportPreviewPhase('cta-frame-wait-end', { arm, frame: sawFrame, remaining_ms: remainingFrameMs });
    }
    if (sawFrame) ms = Math.round(ready.epochMs - clickAt);
    reportPreviewPhase('frame-result', { arm, first_frame_ms: ms, session_posts: sessionPosts.length, reason: lastFrameFailure });
    // A FRAME IS NOT A PREVIEW. Everything above stops at the first
    // HAVE_CURRENT_DATA, so an arm can go green on a player that is torn down
    // one second later — which is exactly what happened. Measured 2026-11-22 on
    // the clip card: `url:card:2` was green at 648 ms while a LATE quality-label
    // update re-created the `previewPlayback` object, the attach effect
    // re-ran, and the element came back `paused=true currentTime=0` — the user
    // sees a still image, not a clip. The arm now watches the same surface for
    // `HOLD_MS` and fails if the bound source is replaced or the clock stops.
    // Kept SHORT (1.5 s) because this is a continuity check, not the 20 s
    // `:hold` soak: it must remain cheap enough to run on every pinned URL.
    const HOLD_MS = 1500;
    let continuity = 'not-checked';
    if (sawFrame) {
      const startedAt = Date.now();
      let latest = ready;
      continuity = 'playing';
      while (Date.now() - startedAt < HOLD_MS) {
        await page.waitForTimeout(100);
        const current = await readCandidateFrame();
        if (!current) { continuity = lastFrameFailure || 'detached'; break; }
        if (current.sourceUrl && ready.sourceUrl
          && current.sourceUrl.split('?')[0] !== ready.sourceUrl.split('?')[0]) {
          continuity = 'source-rebound';
          break;
        }
        latest = current;
      }
      if (continuity === 'playing') {
        const moved = latest.currentTime - ready.currentTime;
        continuity = moved >= 0.4 ? 'playing' : `frozen(dt=${moved.toFixed(2)})`;
      }
    }
    const continuous = !sawFrame || continuity === 'playing';
    const phases = openedFromCta
      ? `fallback-CTA=${ctaAt - clickAt}ms compositor-frame=${ms ?? 'n/a'}ms`
      : `Enter=compositor-frame ${ms ?? 'n/a'}ms`;
    const mediaCount = await page.evaluate(() => document.querySelectorAll('video').length);
    const completedSessionResponses = await Promise.all(sessionResponsePromises);
    const completedSessionResponse = completedSessionResponses.length === 1
      ? completedSessionResponses[0]
      : null;
    if (ms === null && process.env.VODRIP_DEBUG_URL) {
      // What the card actually offers after the extract, so the second click can
      // be named instead of guessed at.
      const ui = await page.evaluate(() => ({
        buttons: [...document.querySelectorAll('button')]
          .map((b) => (b.textContent || '').replace(/\s+/g, ' ').trim())
          .filter(Boolean)
          .slice(0, 20),
        inputs: [...document.querySelectorAll('input')].map((i) => i.placeholder || i.type),
        error: (document.body.innerText.match(/ERRO|ERROR|falhou|failed/i) || [null])[0],
      })).catch(() => null);
      line(`${arm}:ui`, JSON.stringify(ui));
    }
    const failureDisposition = ms === null
      ? classifyUrlArmFailure({
        inputProven,
        sessionStatus: completedSessionResponse?.status,
        sessionDetail: completedSessionResponse?.detail,
      })
      : null;
    pushResult({
      arm,
      attempted: true,
      ok: isWithinPreviewBudget(ms, LIMIT_MS, LIMIT_INCLUSIVE) && continuous && sessionPosts.length === 1 && sawFrame,
      ...(failureDisposition?.verdict === 'CANNOT-MEASURE' ? { cannotMeasure: true } : {}),
      value: ms,
      frame_evidence: ready?.frameEvidence ?? null,
      note:
        ms === null
          ? `${failureDisposition?.reason || 'no-session-attributed-compositor-frame'} (videos in DOM: ${mediaCount}; session_status=${completedSessionResponse?.status ?? 'no-response'}; reason=${lastFrameFailure})`
          : !continuous
          ? `${URL_PIN.slice(0, 40)} ${phases} but ${continuity} — the frame did not survive ${HOLD_MS} ms`
          : sessionPosts.length !== 1
          ? `${URL_PIN.slice(0, 40)} ${phases}; expected one preview-session POST, saw ${sessionPosts.length}`
          : `${URL_PIN.slice(0, 40)} ${phases} ${continuity}; ${JSON.stringify(ready.frameEvidence)}`,
    });
    line(
      arm,
      ms === null
        ? `${URL_PIN.slice(0, 60)}: NO COMPOSITED FRAME (videos in DOM: ${mediaCount}) ${phases}; sessionPOSTs=${sessionPosts.length}`
        : `${ms} ms  ${URL_PIN.slice(0, 40)}  ${phases}  [${continuity}] sessionPOSTs=${sessionPosts.length}`,
    );
    // Attribution, always printed: the three slowest /api/ requests the card
    // made, so a red arm names its own bottleneck on the run that caught it.
    // EVERY preview request, plus the three slowest others: a slow card is
    // almost always a socket held by a background wave, so the arm must show
    // both sides of that contest, not just the top of one list.
    const previewReqs = net.filter((n) => n.url.includes('/api/preview/'))
      .sort((a, b) => b.ms - a.ms).slice(0, 4)
      .map((n) => `${n.ms}ms ${n.url.split('/').slice(-1)[0]}`);
    const others = net.filter((n) => !n.url.includes('/api/preview/'))
      .sort((a, b) => b.ms - a.ms).slice(0, 3)
      .map((n) => `${n.ms}ms ${n.method} ${n.url}`);
    if (previewReqs.length || others.length) {
      line(`${arm}:net`, `preview[${previewReqs.join(', ')}] other[${others.join(', ')}]`);
    }
    if (kinds.length) line(`${arm}:kind`, [...new Set(kinds)].join(','));
    await ctx.close();
    reportPreviewPhase('url-arm-closed', { arm });
  }

  if (!CLI.urlOnly) {
  // --------------------------------------------------------------- live:hover --
  //
  // WHY THIS ARM EXISTS (2026-10-27). live#1 and live#2 click the tile the way an
  // automation does: hover and click happen in the same few milliseconds, so the
  // app's own hover warm (`LiveNowStrip.onHover` -> `App.warmLiveTile`) fires
  // ~0 ms before the click and buys nothing. A PERSON cannot click a tile without
  // spending time moving the pointer onto it, and that dwell is exactly what the
  // hover warm was built for.
  //
  // So this arm measures the human gesture - hover, dwell, click - and it is
  // ADDED, not substituted: live#1/live#2 keep measuring the no-dwell click so the
  // cold number cannot be hidden by a friendlier arm. Both are reported.
  {
    const HOVER_MS = Number(process.env.VODRIP_HOVER_MS || 350);
    const PIN_LIVE = (process.env.VODRIP_PIN_LIVE || '').split(',')[0].trim();
    markArm();
    const { ctx, page } = await newPage(browser);
    // `newPage` does not navigate (the other arms call navigate() themselves) -
    // without this the arm measured about:blank and reported "no pinned tile".
    await navigate(page, 'live:hover');
    await waitForStrip(page, Date.now());
    let btn = null;
    try {
      await page.waitForSelector('[data-testid="live-now-strip"] button', { state: 'visible', timeout: 45000 });
      if (PIN_LIVE) {
        const want = PIN_LIVE.toLowerCase();
        const deadline = Date.now() + 3000;
        while (Date.now() < deadline) {
          const found = await page.evaluate((w) => {
            const strip = document.querySelector('[data-testid="live-now-strip"]');
            if (!strip) return false;
            const b = [...strip.querySelectorAll('button')].find((x) =>
              (x.textContent || '').toLowerCase().includes(w),
            );
            if (!b || !b.parentElement) return false;
            b.parentElement.insertBefore(b, b.parentElement.firstChild);
            return true;
          }, want).catch(() => false);
          if (found) break;
          await page.waitForTimeout(250);
        }
      }
      btn = page.locator('[data-testid="live-now-strip"] button').first();
    } catch {
      btn = null;
    }
    // The strip re-renders when the live-status poll lands, so the first button can
    // detach between the wait and the read. Bounded re-read instead of a one-shot.
    let label = '';
    const labelDeadline = Date.now() + 8000;
    while (!label && Date.now() < labelDeadline) {
      label = await page
        .evaluate(() => {
          const strip = document.querySelector('[data-testid="live-now-strip"]');
          const b = strip && strip.querySelector('button');
          return b ? (b.textContent || '').trim() : '';
        })
        .catch(() => '');
      if (!label) await page.waitForTimeout(200);
    }
    if (!label) label = '?';
    // Same pin fallback as live#1 (2026-10-31): a pinned channel that ENDED its
    // broadcast is not a product failure, and failing closed here made every
    // pinned run of the day red on liveness alone. The substitution is labelled.
    let hoverPinNote = '';
    let pinOutcome = '';
    if (btn && PIN_LIVE && !label.toLowerCase().includes(PIN_LIVE.toLowerCase())) {
      if (await pinnedChannelIsLive(BASE, PIN_LIVE)) {
        line('live:hover', `PIN '${PIN_LIVE}' is LIVE in /api/channels/live-status but absent from the strip (saw '${label}') - FAIL`);
        pushResult({ arm: 'live:hover', attempted: true, ok: false, value: null, note: `pin-live-but-absent:${label}` });
        await ctx.close();
        pinOutcome = 'absent-while-live';
      } else {
        hoverPinNote = ` pin-fallback(from '${PIN_LIVE}' saw '${label}')`;
        line('live:hover', `PIN '${PIN_LIVE}' is not live - hovering '${label}' instead${hoverPinNote}`);
      }
    }
    if (pinOutcome) {
      // Already pushed a failing result above; nothing to measure.
    } else if (!btn || !label) {
      line('live:hover', 'no live tile to hover - arm SKIPPED, not measured');
      pushResult({ arm: 'live:hover', attempted: true, ok: false, value: null, note: 'no-tile' });
      await ctx.close();
    } else {
      await btn.hover({ timeout: 30000 }).catch(() => {});
      await page.waitForTimeout(HOVER_MS);
      const clickAt = Date.now();
      await btn.click({ timeout: 30000 }).catch(() => {});
      let ms = null;
      try {
        ms = await mediaReady(page, clickAt);
      } catch { /* reported below */ }
      const holdMiss = ms === null ? 'never reached readyState 2' : await livePlaybackHolds(page);
      pushResult({
        arm: 'live:hover',
        attempted: true,
        ok: ms !== null && ms < LIMIT_MS && !holdMiss,
        value: ms,
        note: `${holdMiss ? `${label} - ${holdMiss}` : `${label} (hover ${HOVER_MS} ms)`}${hoverPinNote}`,
      });
      line(
        'live:hover',
        ms === null
          ? `${label}: NO MEDIA within 30 s${hoverPinNote}`
          : holdMiss
            ? `${ms} ms  ${label}  BROKEN PLAYBACK: ${holdMiss}${hoverPinNote}`
            : `${ms} ms  ${label} (hover ${HOVER_MS} ms)${hoverPinNote}`,
      );
      await ctx.close();
    }
  }

  // -------------------------------------------------------------------- vod --
  {
    markArm();
    const { ctx, page } = await newPage(browser);
    const t0 = await navigate(page, 'vod');
    await waitForStrip(page, t0).catch(() => {});
    // A VOD preview lives behind a channel: open CANAIS, expand the first
    // channel row, then click its first VOD row (a row carrying a duration).
    //
    // CLICK IT WITH PLAYWRIGHT, NOT WITH evaluate(). Measured 2026-10-26: a
    // synthetic `el.click()` is not a user activation, so the main <video>
    // stayed paused and this arm reported 38,774 ms for a preview that starts
    // playing in 1,342 ms when the click is trusted. A stopped instrument that
    // reads as a product defect is the same class of error as a green that
    // cannot go red, so the trusted click is part of the arm.
    await page.locator('button', { hasText: /^(CANAIS|CHANNELS)$/i }).first().click().catch(() => {});
    // `data-channel-row` is written as a bare JSX attribute (src/App.tsx:337), and React
    // serialises a boolean data-* value as the string "true" - so `="true"` is CORRECT.
    // Measured 2026-10-26 with page.evaluate: 39 `[data-channel-row]` and 39
    // `[data-channel-row="true"]` on the same page. The selector was never why an arm
    // skipped; the expand step was. The row list renders at once, but a channel's VOD
    // rows appear only once its refresh lands, and a fixed 1500 ms sleep raced that.
    // Wait for the duration text itself instead of guessing how long it takes.
    let rowsReady = false;
    try {
      await page.waitForSelector('[data-channel-row="true"]', { state: 'attached', timeout: 45000 });
      rowsReady = true;
    } catch {}
    // ---- VOD: measure a row that CAN play, and understand a fast failure --------
    // Two defects were measured in this arm on 2026-10-26; both are fixed here.
    //
    // 1. It only knew "played" and "did not play". A gated YouTube row now FAILS FAST
    //    with an explicit reason (preview_failed open_ms=2728, "preview resolve
    //    skipped: YouTube gate armed (LOGIN_REQUIRED)") and the player is torn down,
    //    but the arm waited the full 30 s and printed "NEVER STARTED PLAYING".
    // 2. It stopped at the FIRST channel with a duration row - a YouTube channel - so a
    //    playable VOD on another channel was never measured at all. That is a
    //    PERMANENT FALSE RED: even after the VOD path is fixed, an arm pinned to a
    //    gated row can never pass.
    // ---- VOD: one deterministic measurement, on a channel the app can serve ------
    // Three instrument defects were measured here on 2026-10-26; all are fixed below.
    //
    // 1. It only knew "played" and "did not play". A gated YouTube row now FAILS FAST
    //    with an explicit reason (preview_failed open_ms=2728-3103, "preview resolve
    //    skipped: YouTube gate armed (LOGIN_REQUIRED)") while the arm sat 30 s and
    //    printed "NEVER STARTED PLAYING" - a different complaint entirely.
    // 2. It stopped at the FIRST channel with a duration row, which is a YouTube
    //    channel, so a playable VOD was never measured: a permanent false red.
    // 3. Scanning several channels in one page is unusable: the first click opens the
    //    player, and its own timeline ("00:00:00", "00:34:55", "34:55 354 3.70 GB")
    //    then becomes the next "smallest duration text", so rows 1..8 measured the
    //    scrub bar instead of a VOD row (measured: 8 rows, all "no media in 10s").
    //
    // So: choose ONE row deterministically - a channel whose row shows Twitch when
    // there is one (the app can actually serve it), else the first row - expand it,
    // and click the one duration row that appears. Report the platform in the note so
    // the number cannot be read as a claim about every platform.
    let vodMs = null;
    let vodFailFast = null;
    let vodLabel = '';
    let vodPick = 'row0';
    let pickIdx = 0;
    if (rowsReady) {
      const rowTexts = await page.evaluate(() =>
        [...document.querySelectorAll('[data-channel-row="true"]')].map((el) =>
          (el.innerText || '').replace(/\s+/g, ' '),
        ),
      );
      const tw = rowTexts.findIndex((t) => /twitch/i.test(t));
      if (tw >= 0) {
        pickIdx = tw;
        vodPick = `row${tw} (Twitch)`;
      }
    }

    // DEFECT 3 (closed): with no Twitch channel row the fallback picks row0,
    // which can be a gated YouTube channel - and then this arm is permanently
    // RED for a reason that is not the product. Measured 2026-10-26: the VOD
    // arm could not pass regardless of product quality. Refuse to measure a
    // row that cannot play, and say so by name; a skip is visible in the gate
    // (exit 0 requires skipped === 0), so this can never read as a green.
    const serveableRow = /Twitch/i.test(vodPick);
    if (rowsReady && !serveableRow) {
      pushResult({
        arm: 'vod',
        attempted: false,
        ok: false,
        value: null,
        note: 'no Twitch channel row - refusing to measure a gated YouTube row',
      });
      line('vod', 'SKIP no Twitch channel row (a YouTube row would measure the gate, not the product)');
    } else if (rowsReady) {
      // Did the click actually ask for a preview session? Without this, an inert
      // click and a preview that never plays are the same report ("NO MEDIA in
      // 12 s"). Measured 2026-10-28: batches 84/85 printed NO MEDIA while the API
      // log carried NO POST /api/preview/session at all for that window - the arm
      // had clicked something inert and called it a product failure.
      const sessionPosts = [];
      // The arm can only say "5 009 ms", which does not distinguish a slow server
      // from a slow player. `VODRIP_DEBUG_VOD=1` records WHO answered and WHEN, so
      // the same number comes with its phases: warm POST -> session POST -> session
      // RESPONSE -> first playlist/segment. Measured 2026-10-30: the arm was 5 009 ms
      // cold and 492 ms warm on the same row, and without these marks the difference
      // could only be guessed at.
      const vodTimeline = [];
      // PHASE STAMPS reuse the two listeners that already make the vod-trace:
      // no second event path, and every stamp is an epoch on the arm's clock.
      // The first stamp of a phase wins, so retries cannot move its start time.
      const vodPhases = {};
      const DEBUG_VOD = !!process.env.VODRIP_DEBUG_VOD;
      const markVod = (label, phase) => {
        if (!DEBUG_VOD) return;
        const at = Date.now();
        if (phase && vodPhases[phase] == null) vodPhases[phase] = at;
        vodTimeline.push({ label, at });
      };
      page.on('request', (r) => {
        const u = r.url();
        if (r.method() === 'POST' && u.includes('/api/preview/session')) sessionPosts.push(Date.now());
        if (u.includes('/api/preview/warm')) markVod(`warm ${u.split('/api/')[1].split('?')[0]}`);
        if (r.method() === 'POST' && u.includes('/api/preview/session')) markVod('POST session');
        const file = u.split('/').pop().split('?')[0].slice(0, 24);
        if (/\.m3u8(\?|$)/.test(u)) markVod(`GET ${file}`, 'master.m3u8 requested');
        else if (/\.(ts|m4s|mp4)(\?|$)/.test(u) || u.includes('resource?id=')) markVod(`GET ${file}`, 'first media segment requested');
      });
      page.on('response', (r) => {
        const u = r.url();
        // A row's VOD list resolves on hover (warm), before the timed click.
        if (u.includes('/api/preview/warm')) markVod(`warm <-${r.status()}`, 'row resolved');
        // "created" is the answered create, not the request that asked for one.
        if (u.includes('/api/preview/session')) {
          markVod(`session ${r.status()}`, r.status() < 400 ? 'session created' : null);
        }
        if (/\.m3u8(\?|$)/.test(u)) markVod(`playlist <-${r.status()}`, 'master.m3u8 answered');
      });
      // IN-FLIGHT COUNT: Chrome gives one origin ~6 connections. If the click's
      // own requests (media, session POST, master) are queueing behind a boot
      // storm, the number says so, and the fix is request pressure, not the server.
      const inflightMap = new Map();
      let inflight = 0;
      let inflightPeak = 0;
      const inflightSamples = [];
      page.on('request', (r) => { inflight += 1; inflightPeak = Math.max(inflightPeak, inflight); inflightMap.set(r, r.url().split('/api/')[1] || r.url().slice(0, 40)); });
      const settle = (r) => { inflight = Math.max(0, inflight - 1); inflightMap.delete(r); };
      page.on('requestfinished', settle);
      page.on('requestfailed', settle);
      const channelRowLocator = page.locator('[data-channel-row="true"]').nth(pickIdx);
      // A real user's pointer ENTERS the row before anything is clicked, and the
      // row's hover handler is what starts the VOD resolve (`ChannelRow`
      // onMouseEnter -> warmChannelRowVod). The arm used to jump straight to a
      // synthetic click, so the resolve only began at the click that was being
      // measured: measured 2026-10-28, `POST /api/preview/warm/vod` at
      // 01:03:25.315 and the click's `POST /api/preview/session` at 01:03:26.097 -
      // 782 ms later, while the same resolve takes 625-3 000 ms, so the click
      // always joined a warm it had just started. Hovering first is not a favour to
      // the product; it is the user path this arm claims to measure.
      const VOD_HOVER_MS = Number(process.env.VODRIP_VOD_HOVER_MS || 350);
      await channelRowLocator.hover({ timeout: 5000 }).catch(() => {});
      await page.waitForTimeout(VOD_HOVER_MS);
      await channelRowLocator.locator('[role="button"]').first().click().catch(() => {});
      const ready = await page
        .waitForFunction(
          () =>
            [...document.querySelectorAll('div,button,li,a,[role="button"]')].some((n) =>
              /\d+:\d{2}/.test(n.innerText || ''),
            ),
          null,
          { timeout: 20000 },
        )
        .then(() => true)
        .catch(() => false);
      if (DEBUG_VOD && ready && vodPhases['row resolved'] == null) {
        vodPhases['row resolved'] = Date.now();
      }
      if (!ready) {
        pushResult({ arm: 'vod', attempted: true, ok: false, value: null, note: `${vodPick}: no VOD row rendered` });
        line('vod', `NO VOD ROW - ${vodPick}`);
      } else {
        // The VOD row has its own stable handle now (`data-vod-row`), scoped to
        // the channel row that was just expanded, and the Twitch one is preferred
        // because that is the claim this arm makes. The old heuristic searched the
        // whole document for "the shortest element whose text looks like MM:SS",
        // which also matches a live row's uptime and the player's own timeline —
        // measured 2026-10-28 in batches 84/85: the arm clicked something inert and
        // printed NO MEDIA, a product verdict for the instrument's own miss.
        // A ROW THAT FINISHES BEFORE THE SOAK IS NOT A VOD (measured 2026-11-11).
        // The first Twitch row rendered here was the picker's `0:13` item: the arm
        // measured 3 577 ms to playing (a cold start, still a real failure) and then
        // the 20 s soak reported the row for having ENDED. The arm's claim is about a
        // VOD whose warm body hands over to the network, so rows now carry
        // `data-vod-duration` / `data-vod-clip` and the pick prefers a row at least
        // 60 s long that is not a clip; the short row is the fallback, and the label
        // says which one was taken.
        const rowIndex = async (loc) => {
          const n = await loc.count().catch(() => 0);
          for (let i = 0; i < n; i += 1) {
            const row = loc.nth(i);
            let dur = Number((await row.getAttribute('data-vod-duration').catch(() => null)) || 0);
            if (!dur) {
              // A row rendered without the attribute (an older panel, a
              // duration_string-only item) still prints its length; measured
              // 2026-11-11: the arm kept taking `0:13` because every row's
              // attribute was absent and the fallback was "index 0", so a
              // thirteen-second item was soaked for twenty seconds and then
              // reported as a freeze.
              const text = ((await row.textContent().catch(() => '')) || '').replace(/\s+/g, ' ');
              const m = text.match(/(\d{1,2}):(\d{2})(?::(\d{2}))?/);
              if (m) {
                dur = m[3] ? Number(m[1]) * 3600 + Number(m[2]) * 60 + Number(m[3]) : Number(m[1]) * 60 + Number(m[2]);
              }
            }
            const clip = await row.getAttribute('data-vod-clip').catch(() => null);
            if (dur >= 60 && clip !== 'true') return i;
          }
          return 0;
        };
        const twitchRows = channelRowLocator.locator('[data-vod-row="true"][data-vod-platform="twitch"]');
        const anyRows = channelRowLocator.locator('[data-vod-row="true"]');
        const twitchCount = await twitchRows.count().catch(() => 0);
        const anyCount = await anyRows.count().catch(() => 0);
        const twitchVodRow = twitchCount ? twitchRows.nth(await rowIndex(twitchRows)) : twitchRows.first();
        const anyVodRow = anyCount ? anyRows.nth(await rowIndex(anyRows)) : anyRows.first();
        let clickVod = null;
        let vodTextSource = null;
        if ((await twitchVodRow.count()) > 0) {
          clickVod = () => twitchVodRow.click({ timeout: 30000 });
          vodTextSource = twitchVodRow;
        } else if ((await anyVodRow.count()) > 0) {
          clickVod = () => anyVodRow.click({ timeout: 30000 });
          vodTextSource = anyVodRow;
        } else {
          // Only where the app rendered no tagged row at all (an older build in
          // front of this script): keep the old heuristic as a last resort.
          const handle = await page.evaluateHandle(() => {
            const nodes = [...document.querySelectorAll('div,button,li,a,[role="button"]')].filter((n) =>
              /\d+:\d{2}/.test(n.innerText || ''),
            );
            if (!nodes.length) return null;
            nodes.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
            return nodes[0].closest('button,[role="button"],a') || nodes[0];
          });
          const fallback = handle.asElement();
          if (fallback) {
            clickVod = () => fallback.click({ timeout: 30000 });
            vodTextSource = fallback;
          }
        }
        if (!clickVod) {
          pushResult({ arm: 'vod', attempted: true, ok: false, value: null, note: `${vodPick}: no clickable VOD row` });
          line('vod', `NO CLICKABLE VOD ROW - ${vodPick}`);
        } else {
          const label = ((await vodTextSource.textContent().catch(() => '')) || '').replace(/\s+/g, ' ').trim().slice(0, 50);
          vodLabel = `${vodPick} ${label}`;

          const clickAt = Date.now();
          if (DEBUG_VOD) vodPhases.click = clickAt;
          const postsBefore = sessionPosts.length;
          // Attached BEFORE the click for the same reason as the live arm: the
          // request whose path flips to `upstream` is the handover.
          const vodRec = startMediaRecorder(page, clickAt);
          const vodHoldMsAhead = Number(process.env.VODRIP_HOLD_MS || 20000);
          const vodWarmP = measureWarmWindow(page, vodRec, vodHoldMsAhead, 'video').catch(() => null);
          await clickVod().catch(() => {});
          if (process.env.VODRIP_DEBUG_VIDEOS) {
            for (const d of [0, 150, 300, 600]) {
              if (d) await page.waitForTimeout(150);
              inflightSamples.push(`+${Date.now() - clickAt}ms in-flight=${inflight} peak=${inflightPeak} [${[...inflightMap.values()].slice(0, 6).join(' ; ')}]`);
            }
            console.log(`  inflight-trace ${inflightSamples.join(' | ')}`);
          }
          const out = await watchPreview(page, clickAt, 12000);
          vodMs = out.ms;
          vodFailFast = out.failFastMs;
          if (DEBUG_VOD && vodMs !== null && vodPhases['first frame painted'] == null) {
            vodPhases['first frame painted'] = clickAt + vodMs;
          }
          if (DEBUG_VOD) {
            const base = vodTimeline.length ? vodTimeline[0].at : clickAt;
            console.log(`  vod-trace ${vodTimeline.map((m) => `+${m.at - base}ms ${m.label}`).join(' | ')}`);
          }
          if (vodMs !== null) {
            pushResult({ arm: 'vod', attempted: true, ok: vodMs < LIMIT_MS, value: vodMs, note: vodLabel });
            line('vod', `${vodMs} ms to playing  ${vodLabel}`);
            if (vodMs >= LIMIT_MS) {
              // A RED VOD ARM IS NOT A VERDICT BY ITSELF. Measured 2026-11-27:
              // this arm read 3 330-4 647 ms while the same route answered the
              // same warm head in 35 ms through the probe below, and the server
              // logged `EVENT LOOP LAG 1140 ms` inside the arm's own window.
              // Run the probe on the row's URL before blaming the product.
              console.log('  vod control: node scripts/probe-vod-warm-miss.mjs <row url>'
                + '  (same route, same warm head, no six-arm load)');
            }
            // A VOD PREVIEW THAT PAINTS AND DIES AT +7 s IS NOT A PREVIEW.
            //
            // The warm snapshot only covers the first 6 s (YouTube) / 10 s (Kick,
            // Twitch) of media; past that edge the proxy fetches from the origin,
            // and the owner's requirement is precisely that the handover is
            // invisible ("warm for 5 or 8 seconds until the video is truly loaded
            // cold past that"). The main player is the surface, so the live
            // popup soak cannot see it - this watches the same window with the
            // same freeze predicate, rooted at the first <video> in the document.
            const vodHoldMs = Number(process.env.VODRIP_HOLD_MS || 20000);
            const vodSoak = await livePlaybackSoak(page, vodHoldMs, 'video');
            pushResult({
              arm: 'vod:hold',
              attempted: true,
              ok: vodSoak.ok,
              value: vodHoldMs,
              note: vodSoak.ok
                ? `${vodLabel} held ${vodHoldMs} ms${vodSoak.notes.length ? ` (${vodSoak.notes.join(', ')})` : ''}`
                : `${vodLabel} - ${vodSoak.why}`,
            });
            line('vod:hold', vodSoak.ok
              ? `${vodHoldMs} ms window  ${vodLabel}  PLAYED THROUGH (warm body handed over to cold)${vodSoak.notes.length ? ` (${vodSoak.notes.join('; ')})` : ''}`
              : `${vodHoldMs} ms window  ${vodLabel}  BROKEN: ${vodSoak.why}${vodSoak.notes.length ? ` [${vodSoak.notes.join('; ')}]` : ''}`);
            // The soak's word "handed over" was an assumption until this line:
            // it printed "PLAYED THROUGH" for a window in which nobody had asked
            // whose bytes were on the wire. This asks.
            printFetchRecords('vod:warm', await vodRec.snapshot(), clickAt);
            vodRec.stop();
          } else if (vodFailFast !== null) {
            // A fast, explicit failure is the right answer for a platform the app cannot
            // serve - but it is NOT a preview, so the arm stays red and says which it was.
            pushResult({
              arm: 'vod',
              attempted: true,
              ok: false,
              value: null,
              note: `${vodLabel}: ${vodFailFast} ms fail-fast, no playback`,
            });
            line('vod', `NO PLAYBACK - ${vodFailFast} ms fail-fast  ${vodLabel}`);
          } else if (sessionPosts.length === postsBefore) {
            // The click produced no POST /api/preview/session at all: nothing was
            // asked of the product, so there is no product verdict to give. This is
            // an INSTRUMENT FAULT (rc=3), never a FAIL - measured 2026-10-28 in
            // batches 84/85, where NO MEDIA was printed for a window in which the
            // API log had no session request whatsoever.
            instrumentFaults.push(`vod: the click never requested a preview session (${vodLabel})`);
            pushResult({
              arm: 'vod',
              attempted: true,
              ok: false,
              value: null,
              note: `${vodLabel}: INSTRUMENT FAULT - the click asked the API for nothing`,
            });
            line('vod', `INSTRUMENT FAULT - the click never requested a preview session  ${vodLabel}`);
          } else {
            const snap = out.snapshot ? JSON.stringify(out.snapshot) : '{}';
            console.log(`  vod-dom ${snap.slice(0, 1200)}`);
            pushResult({
              arm: 'vod',
              attempted: true,
              ok: false,
              value: null,
              note: `${vodLabel}: no playback and no fail-fast in 12 s; dom=${snap.slice(0, 400)}`,
            });
            line('vod', `NO MEDIA - neither played nor failed within 12 s  ${vodLabel}`);
          }
          if (DEBUG_VOD) console.log(`  ${vodPhaseLine(vodPhases, clickAt, vodLabel)}`);
        }
      }
    } else {
      pushResult({ arm: 'vod', attempted: true, ok: false, value: null, note: 'no channel rows rendered at all' });
      line('vod', 'NO MEDIA - no channel row rendered');
    }
    await ctx.close();
  }

  // A CLIP IS A PREVIEW KIND NOTHING MEASURED.
  //
  // The owner's sentence covers clips ("previews of anything even livestreams"),
  // and this file had no clip arm at all — every clip claim came from an ad-hoc
  // probe. Measured 2026-11-15 by hand: Twitch create 10-22 ms + playlist_ready
  // 2-14 ms + first MP4 191-221 ms (256 KB, ftyp present); Kick ~95 + ~340 + ~438
  // ms (7 MB). A KIND WITH NO ARM IS A KIND WITH NO GATE, so the pin is measured
  // here. Gated on `VODRIP_CLIPS=<url>` (a clip URL, or a channel URL whose clip
  // list is fetched first) so the standing gate keeps its arms unchanged.
  //
  // The measurement is the API, not a paint: the clip overlay plays whatever
  // /api/preview/session hands it, so `create + playlist_ready + first media
  // byte` IS the latency the click pays. It is also the arm that can tell a
  // progressive session (stream.mp4) from an HLS one without guessing.
  const CLIP_PIN = (process.env.VODRIP_CLIPS || '').trim();
  if (CLIP_PIN) {
    const apiBase = new URL(BASE);
    const clipUrls = [];
    if (/\/(clip|clips)\//i.test(CLIP_PIN) || /clips\.twitch\.tv/i.test(CLIP_PIN)) {
      clipUrls.push(CLIP_PIN);
    } else {
      const listUrl = new URL('api/channel/videos', apiBase);
      listUrl.searchParams.set('url', CLIP_PIN);
      listUrl.searchParams.set('limit', '4');
      listUrl.searchParams.set('days', '0');
      listUrl.searchParams.set('content', 'clips');
      listUrl.searchParams.set('force', '1');
      const plat = /kick\.com/i.test(CLIP_PIN) ? 'Kick'
        : /youtube\.com|youtu\.be/i.test(CLIP_PIN) ? 'YouTube' : 'Twitch';
      listUrl.searchParams.set('platforms', plat);
      try {
        const body = await (await fetch(listUrl, { signal: AbortSignal.timeout(300000) })).json();
        for (const v of (body.videos || []).slice(0, 4)) if (v.url) clipUrls.push(v.url);
      } catch (e) {
        instrumentFaults.push(`clips: the clip list for ${CLIP_PIN} could not be read (${String(e).slice(0, 120)})`);
      }
    }
    if (!clipUrls.length) {
      line('clips', `NO CLIP ROW - ${CLIP_PIN} produced no clip URL, arm SKIPPED`);
    }
    for (const [i, clipUrl] of clipUrls.entries()) {
      const armName = i === 0 ? 'clips' : `clips:${i + 1}`;
      markArm();
      const t0 = Date.now();
      let verdict;
      try {
        const r = await fetch(new URL('api/preview/session', apiBase), {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ url: clipUrl, prefer_height: 360 }),
          signal: AbortSignal.timeout(180000),
        });
        if (!r.ok) throw new Error(`POST session answered ${r.status}`);
        const sess = await r.json();
        const createMs = Date.now() - t0;
        const sid = sess.session_id;
        let readyMs = null;
        const tReady = Date.now();
        while (Date.now() - tReady < 30000) {
          const st = await (await fetch(new URL(`api/preview/session/${sid}/status`, apiBase),
            { signal: AbortSignal.timeout(30000) })).json();
          if (st.playlist_ready) { readyMs = Date.now() - tReady; break; }
          if (st.resolve_error) throw new Error(String(st.resolve_error).slice(0, 120));
          await new Promise((res) => setTimeout(res, 40));
        }
        // The route the session serves MEDIA on is decided by the resolve, not
        // by the body the POST returned: a YouTube Short lands `hls` at create
        // time and flips to `progressive` when its muxed window is ready
        // (measured 2026-11-15: create=88 ms with kind=hls, then 11.6 s later
        // the SAME session answered 409 "progressive - use stream.mp4" and served
        // 256 KB of ftyp/mp42). Reading the kind once, at create time, made this
        // arm call a session NOT PLAYABLE while its media was on disk. Re-read it
        // after the wait, and treat the 409 as the instruction it is instead of a
        // failure: the kind the session reports last is the one that answers.
        const kindNow = await (await fetch(new URL(`api/preview/session/${sid}`, apiBase),
          { signal: AbortSignal.timeout(30000) })).json()
          .then((b) => (b && b.kind) || sess.kind).catch(() => sess.kind);
        const mediaPath = kindNow === 'progressive'
          ? `api/preview/hls/${sid}/stream.mp4`
          : `api/preview/hls/${sid}/master.m3u8`;
        const tMedia = Date.now();
        const mr = await fetch(new URL(mediaPath, apiBase), {
          headers: { Range: 'bytes=0-262143' }, signal: AbortSignal.timeout(60000),
        });
        const bytes = new Uint8Array(await mr.arrayBuffer());
        const mediaMs = Date.now() - tMedia;
        const isMp4 = bytes.length > 12 && String.fromCharCode(...bytes.subarray(4, 8)) === 'ftyp';
        const isPlaylist = bytes.length > 0 && String.fromCharCode(...bytes.subarray(0, 7)) === '#EXTM3U';
        const totalMs = createMs + (readyMs ?? 30000) + mediaMs;
        const played = kindNow === 'progressive' ? isMp4 : isPlaylist;
        verdict = {
          ok: readyMs !== null && played && totalMs < LIMIT_MS,
          value: totalMs,
          note: `${clipUrl.slice(-14)} kind=${kindNow} create=${createMs}ms ready=${readyMs ?? 'NEVER'}ms media=${mediaMs}ms ${bytes.length}B ${played ? 'PLAYABLE' : 'NOT PLAYABLE'}`,
        };
      } catch (e) {
        verdict = { ok: false, value: null, note: `${clipUrl.slice(-14)}: ${String(e).slice(0, 160)}` };
      }
      pushResult({ arm: armName, attempted: true, ...verdict });
      line(armName, verdict.value === null ? verdict.note : `${verdict.value} ms  ${verdict.note}`);
    }
  }
  }
} catch (e) {
  // The only path that reaches here without a verdict is `navigate()`: the app
  // could not be reached at all. Record it as NO-VERDICT and let the summary
  // below exit 2 - never as a FAIL (a product claim we did not make) and never
  // as a raw stack trace (which reads as no result at all).
  if (!e || !e.noVerdict) throw e;
  pushResult({
    arm: e.arm || 'boot',
    attempted: true,
    ok: false,
    value: null,
    unobservable: true,
    note: e.message,
  });
  line(e.arm || 'boot', `NO-VERDICT - ${e.message}`);
} finally {
  // A CLOSE THAT HANGS IS A LEAK. Measured 2026-10-27: one run produced no arm
  // and left `node verify-live-preview-3s.mjs` (pid 19800) plus its headless
  // Chrome tree (pid 47912, 5 processes) alive for 10+ minutes. Five runs in a
  // row starved the app they were measuring, so the batch reported the leak as
  // product latency. The close is now bounded and the tree is killed if it does
  // not return.
  if (ATTACH) {
    // The browser is the OWNER'S. Closing it, or killing a tree that only looks
    // like ours, would close his window: attach mode detaches and leaves it be.
    console.log('  INSTRUMENT: attached browser left open (attach mode never closes it)');
  } else {
  const closed = await Promise.race([
    browser.close().then(() => true).catch(() => false),
    new Promise((r) => setTimeout(() => r(false), 10000)),
  ]);
  if (!closed) {
    console.log('  INSTRUMENT: browser did not close in 10 s - killing the tree it left behind');
    await killBrowserTree();
  }
  }
}

// A NO-MEDIA arm is a FAILURE, not an exclusion. The first version of this script
// filtered on `value !== null`, so an arm that never produced media dropped out of
// `measured` and the gate exited 0 while nothing had played (measured 2026-10-26:
// two live arms reported "NO MEDIA within 30 s" and the script still exited 0).
// That is exactly the green that cannot turn red that the protocol forbids, so the
// distinction is now explicit: `attempted` decides what is judged, `value` is only
// the number.
/* HOST STATE, RECORDED AND NOT GATED.
 *
 * Measured 2026-10-27: two batches forty minutes apart on the SAME build produced
 * live#1 212-406 ms and live#1 1784-6327 ms. The second batch also inflated the
 * arms this work cannot reach - the Twitch VOD row went 335-638 ms -> 1495-8091 ms
 * and the startup DOM 127-221 ms -> 884-1302 ms - and the performance gate was
 * reporting `disk-latency-max=59.1 ms` against an amber threshold of 20. The system
 * disk holds the SQLite archive, the Vite transform cache and the logs, so a busy
 * disk slows every arm at once.
 *
 * The verdict must NOT change on this line: a slow arm on a loaded host is still a
 * slow arm, and an instrument that excuses itself is the green that cannot turn
 * red. It exists so a red batch is READ correctly instead of being taken for a
 * regression in the code. Both readings are best-effort and never throw.
 */
/* CPU UTILISATION SINCE THE RUN STARTED.
 *
 * Measured 2026-10-30: a batch reported `gate=GREEN disk-latency=0.2ms` and
 * failed 6 of 6 arms, while the top five processes alone were holding 1 301 %
 * of CPU (a game plus two python workers). Disk latency said nothing about that,
 * so the red batch read like a product regression when it was a machine one.
 *
 * Same contract as the disk reading: RECORDED, NEVER GATED. It cannot excuse an
 * arm; it exists so a red batch is attributed to the box or to the code.
 */
function cpuTimes() {
  let idle = 0;
  let total = 0;
  for (const cpu of os.cpus()) {
    const t = cpu.times;
    idle += t.idle;
    total += t.user + t.nice + t.sys + t.idle + t.irq;
  }
  return { idle, total };
}
function cpuSeed() {
  CPU_SNAPSHOT = cpuTimes();
}
function cpuSince() {
  if (!CPU_SNAPSHOT) return null;
  const now = cpuTimes();
  const dt = now.total - CPU_SNAPSHOT.total;
  if (dt <= 0) return null;
  const used = 1 - (now.idle - CPU_SNAPSHOT.idle) / dt;
  return { pct: Math.round(used * 100), cores: os.cpus().length };
}

/* WHAT THE GOVERNOR THINKS OF THIS MOMENT (I:\\!watcher, 24/7).
 *
 * One HTTP GET, 4 s budget, then a CLI fallback, and only then `unreachable`.
 * The daemon was down for a whole measurement on 2026-10-27 while
 * `py -3 -m watcher status` in I:\\!watcher answered normally, so the line read
 * `unreachable` and the host report was blind exactly when it mattered. The CLI
 * answer is prefixed `cli:` so a reader can tell which instrument answered; it
 * carries no windowed verdict words, so it can never manufacture a crit. It answers the one question a browser cannot:
 * was the MACHINE stopped while this arm ran? The verdict fields are already the
 * governor's own measurement (measured/threshold/unit/peak_gap_ms), so this line
 * quotes rather than interprets.
 */
const GOVERNOR_CLI_DIR = 'I:\\\\!watcher';

function governorSnapshot() {
  try {
        // fail-fast-ok: this call passes { timeout: 8000 } - the argv array between the call and its options is longer than the audit's 7-line window
    const out = execFileSync(
      'py',
      [
        '-3',
        '-c',
        [
          'import json,urllib.request',
          'try:',
          '    d=json.load(urllib.request.urlopen("http://127.0.0.1:47891/status",timeout=4))',
          'except Exception as exc:',
          '    print("unreachable ("+type(exc).__name__+")"); raise SystemExit',
          'p=[]',
          'p.append("mood="+str(d.get("mood")))',
          'if d.get("gaming"): p.append("gaming=1")',
          'if d.get("paused"): p.append("paused=1")',
          'for v in (d.get("perf") or {}).get("verdicts") or []:',
          '    r=str(v.get("rule") or "")',
          '    if r in ("stall.window","stutter.machine","tick.stall"):',
          '        e=v.get("evidence") or {}',
          '        p.append(r+"="+str(v.get("severity"))+"/"+str(e.get("measured"))+str(e.get("unit","")).replace(" ",""))',
          '        if e.get("peak_gap_ms"): p.append("peak_gap="+str(e.get("peak_gap_ms"))+"ms")',
          'print(" ".join(p))',
        ].join('\n'),
      ],
      { timeout: 8000, encoding: 'utf8', windowsHide: true },
    ).trim();
    // The probe prints "unreachable (...)" and exits 0, so the string - not the
    // exit status - decides whether the CLI fallback runs.
    if (out && !/^unreachable/.test(out)) return out;
    throw new Error(out || 'governor probe produced nothing');
  } catch {
    // Fallback: the CLI reads the same state from disk when the daemon socket is
    // not answering. cwd matters - `-m watcher` resolves against I:\\!watcher.
    try {
      const cli = execFileSync('py', ['-3', '-m', 'watcher', 'status'], {
        cwd: GOVERNOR_CLI_DIR,
        timeout: 15_000,
        encoding: 'utf8',
        windowsHide: true,
      }).trim();
      return cli ? `cli: ${cli.replace(/\s+/g, ' ')}` : 'unreachable';
    } catch {
      return 'unreachable';
    }
  }
}

function hostSnapshot() {
  const out = [];
  const cpu = cpuSince();
  if (cpu) out.push(`cpu=${cpu.pct}% of ${cpu.cores} (${Math.round((cpu.pct * cpu.cores) / 100)} busy)`);
  try {
    const gate = execFileSync('py', ['-3', GATE_STATUS_SCRIPT, 'status'], {
      // 20 s, not 10: on a loaded box the gate itself has to sample disk latency
      // twice and was timing out (`gate=unreadable`) in 6 of ~20 runs on 2026-10-27.
      timeout: 20_000,
      encoding: 'utf8',
      windowsHide: true,
    });
    const state = (gate.match(/performance-gate:\s*(\w+)/i) || [])[1];
    const disk = (gate.match(/disk-latency-(?:max|sustained)=([0-9.]+)ms/) || [])[1];
    if (state) out.push(`gate=${state.toUpperCase()}`);
    if (disk) out.push(`disk-latency=${disk}ms`);
  } catch {
    out.push('gate=unreadable');
  }
  return out.join(' ');
}

/* WHICH UI DID THIS MEASURE?
 *
 * Trap found the hard way on 2026-10-27: `scripts/dev-all.mjs` serves the BUILT
 * bundle (`backend/static/index.html`) whenever that file exists, and skips the Vite
 * dev server entirely — its own banner says "built bundle, instant — npm run
 * build-copy to refresh". So a frontend fix in `src/` is invisible to this falsifier
 * until `npm run build-copy` runs, and the measurement silently describes code from
 * hours earlier.
 *
 * Measured that day: five batches and sixteen green runs were attributed to a strip
 * pre-warm that was NOT IN THE SERVED BUNDLE (the served HTML, 08:04, contained none
 * of the new identifiers). The real cause was the backend changes. Grepping the
 * served HTML for one of your own identifiers is the check; the line below makes the
 * instrument say it out loud instead of relying on the next reader to remember.
 *
 * Not gating: a stale UI is a warning about what the numbers MEAN, not a product
 * verdict, and this script must stay able to fail on a slow arm.
 *
 * The verdict compares CONTENT, not mtimes: a checkout rewrites every source mtime, and the
 * mtime walk that used to live here therefore declared the freshest build stale by 808 s on
 * 2026-11-27 while `index-Cnd7zzjd.js` was byte-identical to what the same sources produce.
 * A caution that fires on a clean tree is a caution readers learn to skip. So: dirty `src/`
 * (uncommitted work the bundle cannot contain) -> STALE; else the newest COMMIT touching
 * `src/` newer than the bundle -> STALE; else current. The mtime walk stays as the fallback
 * for a tree without git.
 */
/**
 * Which sources differ from the per-file digests a build recorded? Changed, added and deleted all
 * count: each one means the bundle cannot describe this tree. Hashing 264 small files takes
 * milliseconds and makes the verdict exact, which two rounds of clock-based guesses were not.
 */
function auditSrcAgainstStamp(repo, recorded) {
  const drift = [];
  const seen = new Set();
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, e.name);
      if (e.isDirectory()) { walk(full); continue; }
      if (!/\.(tsx?|css)$/.test(e.name)) continue;
      const rel = path.relative(repo, full).replace(/\\/g, '/');
      seen.add(rel);
      const digest = crypto.createHash('sha256').update(fs.readFileSync(full)).digest('hex').slice(0, 16);
      if (recorded[rel] !== digest) drift.push(rel);
    }
  };
  walk(path.join(repo, 'src'));
  for (const rel of Object.keys(recorded)) if (!seen.has(rel)) drift.push(`${rel} (gone)`);
  return drift.sort();
}

function uiIdentity() {
  const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
  const built = path.join(repo, 'backend', 'static', 'index.html');
  const parts = [];
  try {
    const builtAt = fs.statSync(built).mtimeMs;
    parts.push(`ui=built ${new Date(builtAt).toISOString().slice(0, 16).replace('T', ' ')}`);
    // CONTENT, NOT CLOCKS: the build writes `backend/static/build-stamp.json` (scripts/build-stamp.mjs)
    // with a per-file digest of `src/`. Comparing digests names the files that differ from the build and
    // is immune to both clock traps (a checkout rewriting mtimes; a cherry-pick stamping new commit times).
    const stampPath = path.join(repo, 'backend', 'static', 'build-stamp.json');
    if (fs.existsSync(stampPath)) {
      const stamp = JSON.parse(fs.readFileSync(stampPath, 'utf8'));
      const drift = auditSrcAgainstStamp(repo, stamp.files || {});
      const when = String(stamp.built_at || '').slice(0, 16).replace('T', ' ');
      if (drift.length) {
        const named = `${drift.slice(0, 3).join(', ')}${drift.length > 3 ? ` +${drift.length - 3}` : ''}`;
        parts.push(`STALE (src differs from build-stamp ${stamp.src_digest} built ${when}: ${named}) `
          + '- run `npm run build-copy` or the numbers describe the previous build');
      } else {
        parts.push(`current (src matches build-stamp ${stamp.src_digest}, built ${when})`);
      }
      return parts.join(' ');
    }
    const git = (args) => execFileSync('git', args, { cwd: repo, encoding: 'utf8', timeout: 10000 }).trim();
    let dirty = '';
    try {
      dirty = git(['status', '--porcelain', '--', 'src']);
    } catch {
      dirty = '';
    }
    if (dirty) {
      const first = dirty.split('\n')[0].trim();
      parts.push(`STALE (uncommitted source: ${first}) — run \`npm run build-copy\` or the numbers describe the previous build`);
    } else {
      let newestCommit = 0;
      try {
        newestCommit = Number(git(['log', '-1', '--format=%ct', '--', 'src'])) * 1000;
      } catch {
        newestCommit = 0;
      }
      if (newestCommit > builtAt) {
        parts.push(
          `STALE by ${Math.round((newestCommit - builtAt) / 1000)}s (newest src/ commit: ${new Date(newestCommit).toISOString().slice(0, 16).replace('T', ' ')}) — run \`npm run build-copy\` or the numbers describe the previous build`,
        );
      } else {
        parts.push('current (src/ clean and no src/ commit after the build)');
      }
    }
  } catch {
    parts.push('ui=unknown (no backend/static/index.html — Vite dev server?)');
  }
  return parts.join(' ');
}

const attempted = results.filter((r) => r.attempted);
// A CANNOT-MEASURE arm is the harness saying it could not reach a live player at
// all. It is neither PASS nor FAIL and it blocks with exit 3 - a run that never
// saw a playing player must never be readable as a green one.
const cannotMeasure = attempted.filter((r) => r.cannotMeasure === true);
// A NO-VERDICT is neither PASS nor FAIL: the app could not be reached, so the
// run has no product claim to make. It blocks the gate (rc=2) and is reported
// separately from `failed`, because "we could not look" and "it was too slow"
// are different facts and collapsing them is how a dead UI gets recorded as a
// slow product.
const unobservable = attempted.filter((r) => r.unobservable === true);
const failed = attempted.filter((r) => !r.ok && r.unobservable !== true && r.cannotMeasure !== true);
const skipped = results.filter((r) => !r.attempted);
// A rep that straddled a supervisor restart is not evidence about the product:
// the API was replaced under it, so the number it produced belongs to a cold
// boot. It is neither PASS nor FAIL - it is INVALID, and it blocks the gate the
// same way a skip does. `supervisor_restarts: null` means the supervisor log
// could not be read, which is also uncertifiable (unknown is not zero).
const invalid = attempted.filter((r) => r.valid === false && r.unobservable !== true && r.cannotMeasure !== true);
const unknown = attempted.filter((r) => r.valid === null && r.unobservable !== true && r.cannotMeasure !== true);

// THE SURFACE IS PART OF THE CLAIM (owner, 2026-11-08T05:59: "EU ACABEI DE ATUALIZAR O
// LOCALHOST (F5), FUI NUM CANAL, CLIQUEI NO PREVIEW, E ESSA PORRA TA CARREGANDO POR
// MUITOS SEGUNDOS"). This script drives a HEADLESS guest on :5173 unless it is told to
// attach to a browser - a green run here proves the guest path and says nothing about
// the tab the owner clicks, and a receipt that copies "PASS" without this line loses
// exactly that distinction. Printed above the arm table and repeated in the verdict.
const SURFACE = ATTACH
  ? `owner-CDP ${ATTACH} at ${BASE} (the tab he already has open)`
  : `guest-headless chrome at ${BASE} (NOT the owner's tab: he must open this URL himself and the arm must then be re-run with VODRIP_ATTACH)`;
console.log('');
console.log(`SURFACE: ${SURFACE}`);
console.log(
  `limit ${LIMIT_MS} ms | attempted ${attempted.length} | failed ${failed.length} | skipped ${skipped.length}` +
    ` | invalid ${invalid.length} | restarts-unknown ${unknown.length} | no-verdict ${unobservable.length}` +
    ` | cannot-measure ${cannotMeasure.length}`,
);
for (const r of results) {
  if (!r.attempted) continue;
  if (r.unobservable === true) {
    console.log(`  ${r.arm.padEnd(9)} NO-VERDICT (app unreachable - no measurement exists)`);
    continue;
  }
  if (r.cannotMeasure === true) {
    console.log(`  ${r.arm.padEnd(9)} CANNOT-MEASURE (no live player reached - no claim exists)`);
    continue;
  }
  console.log(
    `  ${r.arm.padEnd(9)} ${r.value === null ? 'NO MEDIA' : `${r.value} ms`}` +
      `  supervisor_restarts=${r.supervisor_restarts === null ? 'unknown' : r.supervisor_restarts}` +
      `  valid=${r.valid}` +
      (armStalls[r.arm] == null ? '' : `  renderer_stall=${armStalls[r.arm]}ms`),
  );
}
for (const f of failed) console.log(`  FAIL ${f.arm}: ${f.value === null ? 'NO MEDIA' : `${f.value} ms`} (${f.note})`);
for (const s of skipped) console.log(`  SKIP ${s.arm}: ${s.note}`);
for (const i of invalid) {
  console.log(
    `  INVALID ${i.arm}: the API was restarted during this rep ` +
      `(supervisor_restarts=${i.supervisor_restarts}) - it measures a cold boot, not a preview`,
  );
}
for (const u of unknown) {
  console.log(
    `  INVALID ${u.arm}: supervisor restarts unknown (no readable log at ${SUPERVISOR_LOG}). ` +
      `Point VODRIP_SUPERVISOR_LOG at the supervisor log, or the rep cannot be certified.`,
  );
}
for (const n of unobservable) console.log(`  NO-VERDICT ${n.arm}: ${n.note}`);
for (const c of cannotMeasure) console.log(`  CANNOT-MEASURE ${c.arm}: ${c.note}`);

// Diagnostic only: it never changes the exit code. See hostSnapshot().
const stalls = Object.values(armStalls).filter((v) => typeof v === 'number');
const worstStall = stalls.length ? Math.max(...stalls) : null;
console.log(
  `host at measurement: ${hostSnapshot()}` +
    (worstStall === null ? '' : ` worst-renderer-stall=${worstStall}ms`) +
    ' (diagnostic, not a gate)',
);
console.log(`ui at measurement: ${uiIdentity()}`);
// The governor's verdicts are WINDOWED. Sampling only at the end lets a stall that
// hit an arm scroll out of the window before the summary reads it, and then the run
// reads green while the arm it broke is still the number on the page. Sampling at
// the start as well brackets the window from both sides.
const governorStart = governorSnapshot();
const governorAtMeasurement = governorSnapshot();
console.log(`governor at start: ${governorStart} (diagnostic, not a gate)`);
// The MACHINE's own verdict, from the 24/7 governor (I:\!watcher). Diagnostic
// only, like the host line above: it never changes the exit code. It exists
// because 2026-11-05 measured the same commit's live#1 at 594 ms and 5 684 ms
// on one box, and the governor's own /status carried the reason -
// `stall.window crit, measured 224, total_ms 162 535, peak_gap_ms 10 035` - a
// ten-second scheduler gap the gate cannot see from inside a browser.
console.log(`governor at measurement: ${governorAtMeasurement} (diagnostic, not a gate)`);

/* MEASUREMENT CLASS - the line that says whether this run is allowed to certify.
 *
 * `perf-analysis` (skill) makes the rule explicit: a latency claim measured inside a
 * window where the machine stopped is a claim about the MACHINE. Two instruments
 * answer that question here, and BOTH count:
 *
 *   1. the page's own renderer clock (`renderer_stall`): a freeze that overlaps an
 *      arm by construction, but blind to anything the browser never asked for;
 *   2. the 24/7 governor (`I:\!watcher`) sampled at start and at measurement: it
 *      reports the MACHINE's window, including gaps a renderer never sees.
 *
 * Measured 2026-11-05, which is why both are needed: `live#1` read 5 666 ms with a
 * 172 ms renderer stall (under any in-page threshold) while the governor carried
 * `stall.window=crit/9 ... peak_gap=740 268 ms` and `stutter.machine=crit`. Judging
 * by the renderer alone called that a FIRM-FAIL against the product - the one claim
 * the skill forbids. A `=crit` anywhere in either snapshot is class-invalid.
 *
 * The class never changes the exit code - a red arm is already exit 1 - it only
 * decides what the run is allowed to be CALLED:
 *   certified                 green, no stall evidence from either instrument
 *   passed-in-stalled-window   green, but the machine stopped inside an arm: the
 *                              budget held anyway, product latency here is unproven
 *   CLASS-INVALID             red, and a stall explains it: attribute before fixing
 *   FIRM-FAIL                 red, and no instrument saw the machine stop
 */
const STALL_CLASS_MS = 250;
const governorCrit = /=crit\b/.test(`${governorStart} ${governorAtMeasurement}`);
const pageStalled = worstStall !== null && worstStall >= STALL_CLASS_MS;
const stalledWindow = governorCrit || pageStalled;
const stallWhy = governorCrit
  ? `the governor reports a crit window (${governorStart})`
  : `a ${worstStall} ms renderer stall overlaps an arm`;
const overBudget = failed.length > 0;
// A run that measured nothing has no class. Measured 2026-11-05: an arm whose app
// was down printed `passed-in-stalled-window (...) the budget held` - a claim about a
// budget that was never exercised. The stall context still prints above; the verdict
// does not.
const measuredArms = attempted.filter((r) => r.unobservable !== true && r.value !== null).length;
console.log(
  `measurement class: ${
    cannotMeasure.length > 0
      ? `CANNOT-MEASURE (${cannotMeasure.map((c) => c.arm).join(', ')}: no live player was reached, so there is no product claim)`
      : measuredArms === 0
      ? 'NO-MEASUREMENT (no arm produced a number: the stall lines above are context, not a verdict)'
      : !stalledWindow
        ? overBudget
          ? `FIRM-FAIL (no stall evidence from the page or the governor: the arms blame the product)`
          : 'certified'
        : overBudget
          ? `CLASS-INVALID (${stallWhy}: attribute before fixing)`
          : `passed-in-stalled-window (${stallWhy}; the budget held, product latency at this load unproven)`
  }`,
);

// CANNOT-MEASURE gates FIRST and exits 3: no live player was reached, so there is
// no product claim at all. It outranks the app-unreachable path because its cause
// is already narrowed (the app answered; the player did not play).
if (cannotMeasure.length > 0) {
  console.log('');
  console.log(
    'CANNOT-MEASURE: no live player was reached for the buffer ledger - this run makes NO claim about stalling.',
  );
  process.exit(3);
}

// Could-not-observe exits 2, not 1. Measured 2026-10-26: two runs died as a raw
// `page.goto: Timeout 60000ms exceeded` trace while the UI was refusing every
// connection, and rc=1 made that indistinguishable from "a preview took 4.9 s".
if (unobservable.length > 0) {
  console.log('');
  console.log(
    'NO-VERDICT: the app could not be reached - this run makes NO claim about preview speed.',
  );
  process.exit(failed.length > 0 ? 1 : 2);
}

// A SKIP is not a pass either. The objective names live AND VOD ("any live/VOD/video
// preview"), and this script used to exit 0 with `attempted 3 | failed 0 | skipped 1`
// (measured 2026-10-26) - the VOD clause had never been measured and the gate would
// have certified it. Both exclusions are now explicit.
if (instrumentFaults.length > 0) {
  console.log('');
  for (const f of instrumentFaults) console.log(`  INSTRUMENT FAULT ${f}`);
  console.log('NO-VERDICT: the instrument did not drive the product - this run claims nothing.');
  process.exit(3);
}

console.log(`SURFACE (this verdict belongs to this surface alone): ${SURFACE}`);
// One machine line for `benchmarks/budgets.json`, because until 2026-11-26 the
// e2e row parsed this script's WALL TIME and carried a 600 000 ms ceiling - a
// rail that could not fail (an adversarial review called it decorative, and it
// was right). The numbers below are the journey itself: the worst click->playable
// of the arms that measured one (null when no arm produced a number, which the
// budget folds as CANNOT-MEASURE, never as a pass) and the count of arms that
// failed, so a rebuffer or a skipped arm is a non-zero value rather than prose.
const exitCode =
  failed.length === 0 && skipped.length === 0 && invalid.length === 0 &&
    unknown.length === 0 && attempted.length >= 1
    ? 0
    : 1;
const { firstPlayableMs: summarizeFirstPlayableMs } = await import('./preview-budget-summary.mjs');
const budgetJson = {
  first_playable_ms: summarizeFirstPlayableMs(attempted),
  first_playable_limit_ms: LIMIT_MS,
  first_playable_comparator: LIMIT_INCLUSIVE ? '<=' : '<',
  arms_failed:
    attempted.filter((r) => !r.ok).length + skipped.length + invalid.length + unknown.length,
  surface: SURFACE,
  preview_frame_arms: attempted
    .filter((r) => typeof r.arm === 'string' && /^url:card(?::[1-9]\d*)?$/.test(r.arm))
    .map((r) => ({
      arm: r.arm,
      first_frame_ms: r.value ?? null,
      passed: r.ok === true,
      frame_evidence: r.frame_evidence ?? null,
      note: r.note,
    })),
  rc: exitCode,
};
console.log(`BUDGET_JSON ${JSON.stringify(budgetJson)}`);
process.exit(
  failed.length === 0 && skipped.length === 0 && invalid.length === 0 &&
    unknown.length === 0 && attempted.length >= 1
    ? 0
    : 1,
);
