#!/usr/bin/env node
/**
 * HEATMAP WAVE GATE — the chat "waves" painted on the preview rail, and the
 * message count their tooltip prints, measured on the BUILT bundle the owner
 * clicks.
 *
 *   node scripts/verify-heatmap-waves.mjs
 *   VODRIP_UI=http://127.0.0.1:7897/ node scripts/verify-heatmap-waves.mjs
 *   node scripts/verify-heatmap-waves.mjs --fixture=youtube/<id>   (pin a VOD)
 *   node scripts/verify-heatmap-waves.mjs --expect-bias=1000       (can-fail)
 *
 * WHY THIS REPLACES THE D3 ARMS of verify-preview-ui-defects.mjs: those arms
 * hovered whatever VOD the channel grid happened to open, so a VOD whose chat
 * lives in one bucket made "waves must vary" and "tooltip must not say 0"
 * fail on DATA, not on RENDERING — the gate was non-deterministic because the
 * fixture was. This gate PINS the fixture from the archive first (read-only),
 * proves it has chat in every 30 s window of the broadcast, then measures:
 *
 *   1. waves-visible     bars > 0, every bar has real width, tallest >= 6 px,
 *                        and the archive's busiest bucket is not empty
 *   2. tooltip-wide      hovering the busiest bucket reports exactly the rows
 *                        the archive holds in that 30 s window (SQL, not the
 *                        API payload — an independent path)
 *   3. tooltip-narrow    the same hover at a 294 px panel (the owner's narrow
 *                        report), plus wave heights still >= 6 px there
 *
 * Verdicts are PASS / FAIL / CANNOT-MEASURE. Exit 2 on FAIL, 3 when nothing
 * could be measured — never a green for an unmeasured arm. The archive is
 * opened read-only and never written.
 */
import { existsSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { chromium } from 'playwright';

const APP = (process.env.VODRIP_UI || 'http://127.0.0.1:7897/').replace(/\/?$/, '/');
const OUT = 'runs/heatmap-waves-20261126';

/** Bucket size the component asks the API for (`bucket_sec: '10'`). */
const BUCKET_SEC = 10;
/** The tooltip's local window: `bucketSec * 3` (VodHeatmap `hoverLocalWindowSec`). */
const HOVER_WINDOW_SEC = 30;
/** Owner's narrow panel width. Preview panel min is 280, so this is reachable. */
const TARGET_PANEL_W = 294;
/** A wave you cannot spot is the reported defect. */
const MIN_WAVE_PX = 6;
/** The rail must render the 30 s tooltip window in at least this many px; below
 *  it one bar carries minutes of chat and the waves flatten into a block. */
const MIN_WINDOW_PX = 3;
/** At the panel's own supported width the heatmap must get a real share of the
 *  row. MEASURED 2026-11-26 on the pre-fix bundle: a 294 px panel gave the rail
 *  9.25 px (3 %) because three fixed-width siblings (Clip label 60.6, trim
 *  buttons 104.4, clip length 60.6) never shrink and the rail is \`flex-1\`;
 *  after wrapping them, the same panel gives the rail 196.33 px (67 %). */
const MIN_RAIL_SHARE = 0.4;
/** Bounded per-candidate count stops at this + 1, so a candidate is "dense
 *  enough" without a full COUNT over an 11 h VOD. */
const DENSE_CAP = 2000;
/** Every 30 s window of the chosen broadcast must hold at least this many
 *  rows, so a tooltip reading 0 is never the archive's honest answer. */
const MIN_WINDOW_ROWS = 5;

const argv = process.argv.slice(2);
const argValue = (name, dflt) => {
  const flag = `--${name}`;
  const eq = argv.find((a) => a.startsWith(`${flag}=`));
  if (eq !== undefined) return eq.slice(flag.length + 1);
  const i = argv.indexOf(flag);
  return i >= 0 && argv[i + 1] !== undefined ? argv[i + 1] : dflt;
};
/** Pin a specific fixture (`platform/video_id`), else the gate picks one. */
const FORCED_FIXTURE = String(argValue('fixture', '')).trim();
/** Falsification knob: add N to every known answer. Must turn the gate red. */
const EXPECT_BIAS = Number(argValue('expect-bias', '0')) || 0;

const rows = [];
const ellipsis = (s, n = 200) => String(s ?? '').replace(/\s+/g, ' ').trim().slice(0, n);
const record = (arm, expected, observed, verdict) => {
  const r = { arm, expected, observed: ellipsis(observed), verdict };
  rows.push(r);
  console.log(`[${verdict}] ${arm}: expected=${expected} | observed=${r.observed}`);
};
const cannot = (arm, why) => record(arm, 'measurable', why, 'CANNOT-MEASURE');

const ARMS = ['waves-visible', 'tooltip-wide', 'tooltip-narrow'];

// ── archive (read-only) ─────────────────────────────────────────────────────
/** Same resolution order as scripts/facts.mjs; VODRIP_ARCHIVE_DB wins. */
const ARCHIVE_CANDIDATES = [
  process.env.VODRIP_ARCHIVE_DB,
  'H:\\VOD.RIP-data\\archive.db',
  `${process.env.APPDATA || ''}\\VOD.RIP\\archive.db`,
  'G:\\VOD.RIP-data\\archive.db',
].filter(Boolean);
const ARCHIVE = ARCHIVE_CANDIDATES.find((p) => existsSync(p)) || null;

let db = null;
function openArchive() {
  if (!ARCHIVE) throw new Error(`no archive.db at ${JSON.stringify(ARCHIVE_CANDIDATES)}`);
  // readOnly: this gate must never be able to write the 19 GB archive.
  db = new DatabaseSync(ARCHIVE, { readOnly: true });
}

/** Rows per bucket for one (platform, video_id) — the archive's own answer. */
function bucketMap(platform, videoId) {
  const found = db
    .prepare(
      `SELECT CAST(offset_sec / ? AS INTEGER) AS b, COUNT(*) AS n
         FROM messages WHERE platform = ? AND video_id = ? GROUP BY b`,
    )
    .all(BUCKET_SEC, platform, videoId);
  return new Map(found.map((r) => [Number(r.b), Number(r.n)]));
}

/**
 * `hoverWindowCount` from src/components/VodHeatmap.tsx, verbatim rule: a
 * bucket counts when its SPAN [t, t+step) intersects [sec-w/2, sec+w/2).
 * Re-implemented here on purpose — the known answer must not come from the
 * same payload the component drew from.
 */
function windowRows(buckets, sec, windowSec = HOVER_WINDOW_SEC) {
  const from = sec - windowSec / 2;
  const to = sec + windowSec / 2;
  let sum = 0;
  for (const [b, n] of buckets) {
    const t = b * BUCKET_SEC;
    if (t < to && t + BUCKET_SEC > from) sum += n;
  }
  return sum;
}

/** Smallest 30 s window anywhere in the broadcast — 0 means "no messages
 *  right here" can be honest, which is exactly the fixture defect. */
function minWindowRows(buckets, durationSec) {
  let min = Infinity;
  const last = Math.floor(durationSec);
  for (let sec = 0; sec <= last; sec += 1) {
    const n = windowRows(buckets, sec + 0.5);
    if (n < min) min = n;
  }
  return min === Infinity ? 0 : min;
}

/**
 * Pin the fixture. A global GROUP BY over 39 M rows measured 112.87 s on this
 * box, so the pool is bounded first (indexed ORDER BY + a 2 000-row probe per
 * candidate, measured 445 ms for 80 candidates) and the expensive per-video
 * aggregate runs only for the handful that survive.
 */
async function pinFixture() {
  if (FORCED_FIXTURE) {
    const [platform, videoId] = FORCED_FIXTURE.split('/');
    if (!platform || !videoId) throw new Error(`--fixture must be platform/video_id, got ${FORCED_FIXTURE}`);
    return verifyFixture(platform, videoId, 'forced by --fixture');
  }
  const pool = db
    .prepare(
      `SELECT v.platform, v.video_id, v.duration_sec
         FROM videos v
        WHERE v.canonical_key IS NULL
          AND v.video_id NOT LIKE '%-live-%'
          AND v.duration_sec BETWEEN 900 AND 3600
          AND EXISTS (SELECT 1 FROM messages m
                       WHERE m.platform = v.platform AND m.video_id = v.video_id LIMIT 1)
        ORDER BY v.duration_sec ASC, v.platform, v.video_id
        LIMIT 80`,
    )
    .all();
  if (!pool.length) throw new Error('archive has no non-live VOD between 15 and 60 min with chat');
  const probe = db.prepare(
    `SELECT COUNT(*) AS c FROM (SELECT 1 FROM messages WHERE platform = ? AND video_id = ? LIMIT ${DENSE_CAP + 1})`,
  );
  const dense = [];
  for (const c of pool) {
    const n = Number(probe.get(c.platform, c.video_id).c);
    if (n > DENSE_CAP) dense.push({ ...c, n });
  }
  // Shortest broadcast first: fewer seconds per rail pixel, so a 30 s hover
  // window is a resolvable pointer position on a wide rail.
  dense.sort((a, b) => a.duration_sec - b.duration_sec || b.n - a.n);
  const rejected = [];
  for (const c of dense) {
    try {
      return await verifyFixture(c.platform, c.video_id, `${c.n}+ own rows, ${Math.round(c.duration_sec)} s`);
    } catch (err) {
      rejected.push(`${c.platform}/${c.video_id}: ${err.message.split('\n')[0]}`);
    }
  }
  throw new Error(`no candidate survived the fixture checks (${rejected.length} tried): ${rejected.slice(0, 4).join(' | ')}`);
}

/** Prove the fixture can carry the arms: one chat source, chat in EVERY 30 s
 *  window, a duration, and a heatmap the API actually serves. */
async function verifyFixture(platform, videoId, why) {
  const duration = db
    .prepare(
      `SELECT MAX(offset_sec) AS m FROM messages WHERE platform = ? AND video_id = ?`,
    )
    .get(platform, videoId);
  const buckets = bucketMap(platform, videoId);
  const total = [...buckets.values()].reduce((a, b) => a + b, 0);
  if (total === 0) throw new Error('zero chat rows (a tooltip reading 0 would be honest here)');

  const api = await fetch(`${APP}api/preview/heatmap/${platform}/${encodeURIComponent(videoId)}?bucket_sec=${BUCKET_SEC}`, { signal: AbortSignal.timeout(45000) }).then((r) => {
    if (!r.ok) throw new Error(`heatmap API ${r.status}`);
    return r.json();
  });
  if (!(api.total_rows > 0)) throw new Error(`heatmap API total_rows=${api.total_rows}`);
  const sources = Array.isArray(api.sources) ? api.sources : [];
  if (sources.length !== 1) {
    throw new Error(`heatmap API sums ${sources.length} source(s); this gate needs exactly one so the SQL answer is exact`);
  }
  const dur = Number(api.duration_sec) || Number(duration?.m) || 0;
  if (!(dur > 0)) throw new Error(`no duration (api ${api.duration_sec}, archive ${duration?.m})`);

  const minWindow = minWindowRows(buckets, dur);
  if (minWindow < MIN_WINDOW_ROWS) {
    throw new Error(`quiet spot: a 30 s window holds ${minWindow} row(s) < ${MIN_WINDOW_ROWS}`);
  }
  const peak = [...buckets.entries()].reduce((a, b) => (b[1] > a[1] ? b : a));

  // The rail's duration is `videoInfo.duration`; the heatmap's is its own.
  // They must agree or every pointer→second conversion is off.
  const info = await fetch(`${APP}api/info/video?id=${encodeURIComponent(urlFor(platform, videoId))}`, { signal: AbortSignal.timeout(45000) }).then((r) =>
    r.ok ? r.json() : null,
  );
  const infoDur = Number(info?.duration) || 0;
  if (infoDur && Math.abs(infoDur - dur) > 2) {
    throw new Error(`duration disagreement: rail ${infoDur} s vs heatmap ${dur} s`);
  }
  const padded = String(videoId).padStart(2, '0');
  console.log(
    `fixture: ${platform}/${padded} rows=${total} buckets=${buckets.size} peakBucket=${peak[0] * BUCKET_SEC}s(n=${peak[1]}) ` +
      `duration=${dur}s minWindowRows=${minWindow} sources=1 (${why})`,
  );
  return { platform, videoId, buckets, total, dur, peak, minWindow };
}

function urlFor(platform, videoId) {
  return platform === 'youtube'
    ? `https://www.youtube.com/watch?v=${videoId}`
    : platform === 'twitch'
      ? `https://www.twitch.tv/videos/${videoId}`
      : `https://kick.com/video/${videoId}`;
}

// ── browser ────────────────────────────────────────────────────────────────
let browser = null;

/** Geometry of the rail the heatmap is drawn on — every arm reads this. */
const READ_GEOMETRY = () => {
  const panel = document.querySelector('[data-preview-panel]');
  const rail = document.querySelector('.preview-needle-rail');
  const host = document.querySelector('[data-vod-heatmap]');
  const strip = host?.querySelector('.flex.items-end') || host?.querySelector('div[style*="flex"]');
  const bars = strip ? [...strip.children].map((e) => e.getBoundingClientRect()) : [];
  const rr = rail?.getBoundingClientRect();
  const slider = document.querySelector('[role="slider"][aria-valuemax]');
  return {
    panelW: panel ? +panel.getBoundingClientRect().width.toFixed(2) : 0,
    rail: rr && rr.width > 0
      ? { left: +rr.left.toFixed(4), width: +rr.width.toFixed(4), top: +rr.top.toFixed(2), height: +rr.height.toFixed(2) }
      : null,
    hostW: host ? +host.getBoundingClientRect().width.toFixed(3) : 0,
    bars: bars.length,
    barW: +(bars[0]?.width ?? 0).toFixed(3),
    maxH: +Math.max(0, ...bars.map((b) => b.height)).toFixed(2),
    minPositiveH: +(Math.min(...bars.filter((b) => b.height > 0).map((b) => b.height)) || 0).toFixed(2),
    zeroWidthBars: bars.filter((b) => b.width <= 0).length,
    positiveBars: bars.filter((b) => b.height > 0).length,
    duration: Number(slider?.getAttribute('aria-valuemax')) || 0,
  };
};

/** Hover an INTEGER clientX on the rail and read the tooltip back. */
async function hoverRail(page, x, y) {
  await page.mouse.move(Math.round(x), Math.round(y));
  for (let i = 0; i < 12; i += 1) {
    await page.waitForTimeout(300);
    const text = (await page.locator('[data-heatmap-popup]').first().textContent().catch(() => '')) || '';
    if (/\d+\s+(messages|mensagens)/.test(text) || /no messages|nenhuma mensagem/i.test(text)) {
      return ellipsis(text, 220);
    }
  }
  return '';
}

/** `HH:MM:SS · N messages · M/min` → { sec, count } (null when unparseable). */
function parseTooltip(text) {
  const hms = /(\d{2}):(\d{2}):(\d{2})/.exec(text);
  const sec = hms ? Number(hms[1]) * 3600 + Number(hms[2]) * 60 + Number(hms[3]) : null;
  const count = /(\d+)\s+(?:messages|mensagens)/i.exec(text);
  if (count) return { sec, count: Number(count[1]), empty: false };
  if (/no messages|nenhuma mensagem/i.test(text)) return { sec, count: 0, empty: true };
  return { sec, count: null, empty: false };
}

const secToX = (rail, sec, duration) =>
  Math.round(rail.left + (Math.max(0, Math.min(1, sec / Math.max(1, duration))) * rail.width));
const xToSec = (rail, x, duration) =>
  Math.max(0, Math.min(1, (x - rail.left) / rail.width)) * duration;

// ── arms ───────────────────────────────────────────────────────────────────
function armWaves(geo, fixture) {
  const peakN = fixture.peak[1];
  const ok =
    geo.bars > 0 &&
    geo.zeroWidthBars === 0 &&
    geo.positiveBars > 0 &&
    geo.maxH >= MIN_WAVE_PX &&
    peakN > 0;
  return {
    ok,
    observed:
      `rail=${geo.rail ? geo.rail.width.toFixed(2) : 0}px rendered(${geo.hostW}px host) bars=${geo.bars} ` +
      `barW=${geo.barW}px zeroWidthBars=${geo.zeroWidthBars} positive=${geo.positiveBars} ` +
      `tallest=${geo.maxH}px shortestPositive=${geo.minPositiveH}px busiestBucket=${peakN} rows`,
    expected: `bars>0, zeroWidthBars=0, tallest>=${MIN_WAVE_PX}px, archive peak bucket>0`,
  };
}

async function armTooltipWide(page, geo, fixture) {
  const duration = geo.duration || fixture.dur;
  // Busiest buckets first: a raised wave is where a wrong count is loudest.
  const order = [...fixture.buckets.entries()].sort((a, b) => b[1] - a[1] || a[0] - b[0]);
  const tried = [];
  for (const [bucketIndex] of order.slice(0, 40)) {
    // t + 4 s sits inside the bucket with >= 1 s of margin on both sides, so
    // the 3-bucket window set is stable against the pixel→second rounding.
    const target = bucketIndex * BUCKET_SEC + 4;
    if (target + 1 >= duration) continue;
    const x = secToX(geo.rail, target, duration);
    const sec = xToSec(geo.rail, x, duration);
    const expected = windowRows(fixture.buckets, sec);
    const stableLo = windowRows(fixture.buckets, Math.max(0, sec - 1.5));
    const stableHi = windowRows(fixture.buckets, sec + 1.5);
    if (expected === stableLo && expected === stableHi) {
      const text = await hoverRail(page, x, geo.rail.top + geo.rail.height / 2);
      const parsed = parseTooltip(text);
      if (parsed.sec === null) return { status: 'CANNOT-MEASURE', observed: `no tooltip at x=${x}: "${text}"` };
      if (Math.abs(parsed.sec - sec) > Math.ceil(1.5 + duration / geo.rail.width) + 1) {
        tried.push(`tooltip time ${parsed.sec}s vs pointer ${sec.toFixed(1)}s`);
        continue;
      }
      if (parsed.empty && parsed.count === 0) {
        return {
          ok: false,
          expected: `${expected} messages in the 30 s window at ${sec.toFixed(1)}s (archive)`,
          observed: `pointer ${sec.toFixed(1)}s on bucket ${bucketIndex * BUCKET_SEC}s(n=${fixture.buckets.get(bucketIndex)}): "${text}"`,
        };
      }
      const want = expected + EXPECT_BIAS;
      return {
        ok: parsed.count === want,
        expected: `${want} messages in the 30 s window at ${sec.toFixed(1)}s (bucket ${bucketIndex * BUCKET_SEC}s)`,
        observed: `pointer ${sec.toFixed(1)}s tooltip=${parsed.sec}s says ${parsed.count} messages | bar=${geo.maxH}px | "${ellipsis(text, 120)}"`,
      };
    }
    tried.push(`bucket ${bucketIndex * BUCKET_SEC}s unstable (${stableLo}/${expected}/${stableHi})`);
  }
  return { status: 'CANNOT-MEASURE', observed: `no bucket-surviving pointer column: ${tried.slice(0, 3).join(' ; ')}` };
}

async function armTooltipNarrow(page, geo, fixture) {
  const duration = geo.duration || fixture.dur;
  if (!geo.rail) {
    return { status: 'CANNOT-MEASURE', observed: `no rail at ${geo.panelW}px panel — the heatmap host is ${geo.hostW}px` };
  }
  const stepSec = duration / geo.rail.width;
  const tried = [];
  // With ~120 s per pixel the landed second is whatever the pointer column
  // gives; retry across columns until the tooltip's floored second sits clear
  // of a bucket-window edge, then hold the answer to the archive's own sum.
  for (let i = 1; i <= 8; i += 1) {
    const x = Math.round(geo.rail.left + (geo.rail.width * i) / 9);
    const text = await hoverRail(page, x, geo.rail.top + geo.rail.height / 2);
    const parsed = parseTooltip(text);
    if (parsed.sec === null || parsed.count === null) {
      tried.push(`x=${x}: no count in "${ellipsis(text, 60)}"`);
      continue;
    }
    const t = parsed.sec;
    // The tooltip floors to whole seconds, so the true second is in [t, t+1).
    // A bucket-window edge sits at sec = 5 (mod 10); refuse any column where
    // that edge can fall inside the floored second's span.
    if (t % 10 > 3) {
      tried.push(`x=${x}: landed at ${t}s (mod10 ${t % 10}) too close to a window edge`);
      continue;
    }
    const lo = windowRows(fixture.buckets, t + 0.02);
    const hi = windowRows(fixture.buckets, t + 0.98);
    if (lo !== hi) {
      tried.push(`x=${x}: window changes inside [${t},${t + 1}) (${lo}/${hi})`);
      continue;
    }
    const want = lo + EXPECT_BIAS;
    // Height alone cannot catch the defect: at a 9.25 px rail (pre-fix, 294 px
    // panel) one bar carries four minutes of chat yet the tallest bar still
    // fills all 44 px, so the owner's "minuscule waves" reported as PASS.
    // The gate therefore also refuses a rail that is a sliver of its panel.
    const windowPx = (30 / duration) * geo.rail.width;
    const railShare = geo.rail.width / Math.max(1, geo.panelW);
    const resolutionOk = windowPx >= MIN_WINDOW_PX && railShare >= MIN_RAIL_SHARE;
    const wavesOk = geo.bars > 0 && geo.zeroWidthBars === 0 && geo.maxH >= MIN_WAVE_PX;
    return {
      ok: parsed.count === want && wavesOk && resolutionOk,
      expected:
        `${want} messages in the 30 s window at ${t}.x s (archive) and waves >= ${MIN_WAVE_PX}px at ` +
        `${TARGET_PANEL_W}px panel (${stepSec.toFixed(1)} s/px, rail >= ${MIN_RAIL_SHARE * 100}% of panel)`,
      observed:
        `panel=${geo.panelW}px rail=${geo.rail.width.toFixed(2)}px bars=${geo.bars} tallest=${geo.maxH}px ` +
        `shortestPositive=${geo.minPositiveH}px window=${windowPx.toFixed(2)}px railShare=${(railShare*100).toFixed(1)}% ` +
        `tooltip=${parsed.sec}s says ${parsed.count} messages | "${ellipsis(text, 100)}"`,
    };
  }
  return { status: 'CANNOT-MEASURE', observed: `no stable pointer column at ${geo.rail.width.toFixed(2)}px rail: ${tried.join(' ; ')}` };
}

// ── run ────────────────────────────────────────────────────────────────────
let fixture = null;
try {
  const health = await fetch(`${APP}api/health`, { signal: AbortSignal.timeout(5000) }).then((r) => r.status).catch(() => 0);
  if (health !== 200) throw new Error(`app unreachable: ${APP}api/health -> ${health || 'no response'}`);
  openArchive();
  console.log(`archive: ${ARCHIVE} (readOnly)`);
  fixture = await pinFixture();
} catch (err) {
  console.log(`PREFLIGHT FAILED: ${err.message.split('\n')[0]}`);
  for (const a of ARMS) cannot(a, `preflight: ${err.message.split('\n')[0]}`);
}

if (fixture) {
  try {
    browser = await chromium.launch({ headless: true, channel: 'chrome', args: ['--no-proxy-server'] });
  } catch (err) {
    console.log(`LAUNCH FAILED: ${err.message.split('\n')[0]}`);
    for (const a of ARMS) cannot(a, 'chromium channel:chrome unavailable');
  }
}

if (browser) {
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 }, deviceScaleFactor: 1 });
  page.setDefaultTimeout(15000);
  page.setDefaultNavigationTimeout(45000);
  const pageErrors = [];
  page.on('pageerror', (e) => pageErrors.push(e.message.split('\n')[0]));
  page.on('requestfailed', (r) => {
    if (/heatmap/i.test(r.url())) pageErrors.push(`heatmap request failed: ${r.url().slice(0, 110)} ${r.failure()?.errorText}`);
  });

  try {
    await page.goto(APP, { waitUntil: 'commit', timeout: 45000 });
    await page.waitForSelector('#root', { timeout: 45000 });
    // The first-run wizard mounts late and its `fixed inset-0` swallows every
    // click (measured in verify-preview-ui-defects.mjs), so dismiss by text.
    await page.waitForTimeout(2500);
    const overlay = page.locator('div.fixed.inset-0.bg-black\\/70').first();
    for (let attempt = 0; attempt < 3; attempt += 1) {
      if (!(await overlay.count()) || !(await overlay.isVisible().catch(() => false))) break;
      const essential = page.locator('div.fixed.inset-0 button', { hasText: /s[óo] o essencial/i }).first();
      if (await essential.count()) await essential.click({ timeout: 8000 }).catch(() => {});
      const save = page.locator('div.fixed.inset-0 button', { hasText: /salvar e continuar/i }).first();
      if ((await save.count()) && (await save.isVisible().catch(() => false))) await save.click({ timeout: 8000 }).catch(() => {});
      await page.waitForTimeout(700);
    }

    const input = page.locator('input[placeholder*="LINK" i], input[placeholder*="VOD" i]').first();
    if (!(await input.count())) throw new Error('no URL input on the built UI');
    await input.fill(urlFor(fixture.platform, fixture.videoId));
    await input.press('Enter');

    // The heatmap fetch is independent of the <video>, so the strip paints even
    // if the media itself never starts.
    await page.waitForFunction(
      () => (document.querySelector('[data-vod-heatmap] .flex.items-end')?.children.length ?? 0) > 0,
      null,
      { timeout: 90000 },
    );
    await page.waitForTimeout(1200);

    const wide = await page.evaluate(READ_GEOMETRY);
    console.log(`surface: main preview rail, ${wide.panelW}px panel, ${wide.bars} bar(s)`);

    if (!wide.rail) {
      for (const a of ARMS) cannot(a, `the rail never produced a measurable width (panel ${wide.panelW}px)`);
    } else {
      const waves = armWaves(wide, fixture);
      record('waves-visible', waves.expected, waves.observed, waves.ok ? 'PASS' : 'FAIL');

      const wideArm = await armTooltipWide(page, wide, fixture);
      record('tooltip-wide', wideArm.expected ?? 'measurable', wideArm.observed, wideArm.status || (wideArm.ok ? 'PASS' : 'FAIL'));

      // ── narrow panel: drag the real PanelResizer gutter ──────────────────
      // `[data-panel-resize="previewCol"]` is PanelResizer's gutter (cursor
      // col-resize, min 280 px). Arrow keys step 16 px and overshot to 282.91
      // (measured), so this drags the pointer by the measured delta instead and
      // re-measures: `dx = target - current` shrinks (the panel sits left of
      // its gutter); the inverse direction GREW a panel 546.9 => 751.9.
      const panelWidth = () =>
        page.evaluate(() => document.querySelector('[data-preview-panel]')?.getBoundingClientRect().width ?? 0);
      const gutterBox = () =>
        page.evaluate(() => {
          const g = document.querySelector('[data-panel-resize="previewCol"]');
          if (!g) return null;
          const r = g.getBoundingClientRect();
          return { x: r.x + r.width / 2, y: r.y + Math.min(r.height, 300) / 2 };
        });
      // A seeded localStorage width is NOT a lever: healSqueezedPanelLayout /
      // repairInconsistentPanelLayout rewrite it back to the default (measured).
      let resizeMethod = 'none';
      for (let i = 0; i < 6; i += 1) {
        const cur = await panelWidth();
        if (!cur) break;
        if (Math.abs(cur - TARGET_PANEL_W) <= 1) {
          resizeMethod = 'pointer drag on [data-panel-resize="previewCol"]';
          break;
        }
        const box = await gutterBox();
        if (!box) break;
        const dx = TARGET_PANEL_W - cur;
        await page.mouse.move(box.x, box.y);
        await page.mouse.down();
        for (let s = 1; s <= 6; s += 1) await page.mouse.move(box.x + (dx * s) / 6, box.y);
        await page.mouse.up();
        await page.waitForTimeout(250);
      }
      await page.waitForTimeout(900);
      const narrow = await page.evaluate(READ_GEOMETRY);
      console.log(
        `resize: ${resizeMethod} -> panel ${wide.panelW}px => ${narrow.panelW}px, rail ${narrow.rail ? narrow.rail.width.toFixed(2) : 0}px, ` +
          `${narrow.bars} bar(s) (target ${TARGET_PANEL_W}px)`,
      );
      if (Math.abs(narrow.panelW - TARGET_PANEL_W) > 2) {
        cannot('tooltip-narrow', `could not reach ${TARGET_PANEL_W}px panel: stayed at ${narrow.panelW}px (${resizeMethod})`);
      } else {
        const narrowArm = await armTooltipNarrow(page, narrow, fixture);
        record('tooltip-narrow', narrowArm.expected ?? 'measurable', narrowArm.observed, narrowArm.status || (narrowArm.ok ? 'PASS' : 'FAIL'));
      }
      await page.screenshot({ path: `${OUT}-narrow.png` }).catch(() => {});
    }
    if (pageErrors.length) console.log(`PAGE/REQUEST ERRORS ${JSON.stringify(pageErrors.slice(-6))}`);
  } catch (err) {
    console.log(`INSTRUMENT ERROR ${err.name}: ${err.message.split('\n')[0]}`);
    for (const a of ARMS) if (!rows.some((r) => r.arm === a)) cannot(a, `instrument aborted: ${err.message.split('\n')[0]}`);
  }
  await Promise.race([browser.close().catch(() => {}), new Promise((r) => setTimeout(r, 5000))]);
}

if (db) {
  try {
    db.close();
  } catch {
    /* the process is exiting anyway */
  }
}

const fails = rows.filter((r) => r.verdict === 'FAIL');
const unknown = rows.filter((r) => r.verdict.startsWith('CANNOT'));
const code = fails.length ? 2 : unknown.length ? 3 : 0;
console.log('\n=== HEATMAP WAVE GATE ===');
for (const r of rows) console.log(`[${r.verdict}] ${r.arm}\n    expected: ${r.expected}\n    observed: ${r.observed}`);
console.log(
  `\nVERDICT: ${code === 0 ? 'PASS' : code === 2 ? `FAIL (${fails.length} arm(s))` : `CANNOT-MEASURE (${unknown.length} arm(s))`}` +
    (fixture ? ` | fixture ${fixture.platform}/${fixture.videoId} rows=${fixture.total}` : ' | no fixture'),
);
process.exit(code);
