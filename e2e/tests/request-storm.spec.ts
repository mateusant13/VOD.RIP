/**
 * Frontend request-storm instrument (one browser, one worker, bounded window).
 *
 * Ceiling declared for every run of this file: 1 headless chromium context,
 * 1 Playwright worker, 20 s boot window + <= 12 s interaction window, API and
 * Vite already started by the operator on spare ports (7898 / 5174 here),
 * no model load, no full suite.  The spec only READS the network: the routes
 * below are deterministic fixtures so the before/after arms are comparable.
 *
 *   PORT=7898 UI_PORT=5174 npx playwright test \
 *     --config=e2e/playwright.instrument.config.ts e2e/tests/request-storm.spec.ts
 *
 * The JSON evidence is appended to `runs/request-storm-<arm>.json` by the
 * REQUEST_STORM_ARM environment variable (default `before`).
 */
import { writeFile } from 'node:fs/promises';
import { test, expect, type Page } from '@playwright/test';

const UI_URL = process.env.UI_URL || 'http://localhost:5174';
const ARM = process.env.REQUEST_STORM_ARM || 'before';
const CHANNEL_ID = 'e2e-storm-channel';
const VOD_URL = 'https://kick.com/stormstreamer/videos/123456';
const VOD_ROW = {
  id: '123456', platform: 'Kick', title: 'Storm VOD',
  url: VOD_URL, duration: 600, duration_string: '10:00',
  created_at: new Date(Date.now() - 3_600_000).toISOString(),
  views: 1, thumbnail_url: '', channel: 'StormStreamer', content_kind: 'vod',
};
const CHANNEL = {
  id: CHANNEL_ID,
  displayName: 'StormStreamer',
  kickSlug: 'stormstreamer',
  twitchSlug: '',
  youtubeSlug: '',
  vodVideos: [VOD_ROW],
  clipVideos: [],
  updatedAt: new Date().toISOString(),
};

type Hit = { pattern: string; method: string; bytes: number; ms: number; startedAt: number };
type SummaryRow = {
  pattern: string;
  count: number;
  bytes: number;
  ms: number;
  urls: number;
};

/** Collapse volatile query VALUES but keep the answer-changing query KEYS. */
function patternOf(url: string): string {
  const u = new URL(url);
  const keys = [...u.searchParams.keys()].sort();
  return keys.length ? `${u.pathname}?${keys.join(',')}` : u.pathname;
}

function summarise(hits: Hit[]): SummaryRow[] {
  const rows = new Map<string, SummaryRow>();
  for (const h of hits) {
    const key = `${h.method} ${h.pattern}`;
    const row = rows.get(key) ?? { pattern: key, count: 0, bytes: 0, ms: 0, urls: 0 };
    row.count++;
    row.bytes += h.bytes;
    row.ms += h.ms;
    rows.set(key, row);
  }
  const distinct = new Map<string, Set<string>>();
  for (const h of hits) {
    const key = `${h.method} ${h.pattern}`;
    const set = distinct.get(key) ?? new Set<string>();
    set.add(String(h.startedAt));
    distinct.set(key, set);
  }
  return [...rows.values()]
    .map((r) => ({ ...r, urls: distinct.get(r.pattern)?.size ?? 0 }))
    .sort((a, b) => b.count - a.count || b.ms - a.ms);
}

function printTable(title: string, hits: Hit[]) {
  const rows = summarise(hits);
  const pad = (s: string, n: number) => s.length >= n ? s : s + ' '.repeat(n - s.length);
  console.log(`\n=== ${title} (${hits.length} requests) ===`);
  console.log(`${pad('URL pattern', 58)} ${pad('count', 6)} ${pad('bytes', 10)} ${pad('total ms', 10)}`);
  for (const r of rows) {
    console.log(`${pad(r.pattern.slice(0, 58), 58)} ${pad(String(r.count), 6)} ${pad(String(r.bytes), 10)} ${pad(String(Math.round(r.ms)), 10)}`);
  }
  const duplicates = rows.filter((r) => r.count > 1);
  console.log(`DUPLICATES: ${duplicates.map((r) => `${r.pattern} x${r.count}`).join(' | ') || 'none'}`);
  return rows;
}

async function recorder(page: Page) {
  const hits: Hit[] = [];
  const starts = new WeakMap<object, number>();
  page.on('request', (req) => {
    starts.set(req as unknown as object, Date.now());
  });
  page.on('response', (res) => {
    const req = res.request();
    const started = starts.get(req as unknown as object) ?? Date.now();
    const len = Number(res.headers()['content-length']);
    const post = req.postData()?.length ?? 0;
    hits.push({
      pattern: patternOf(req.url()),
      method: req.method(),
      bytes: (Number.isFinite(len) ? len : 0) + post,
      ms: Date.now() - started,
      startedAt: started,
    });
  });
  return hits;
}

// Keep the fixture body a plain object: Playwright does not await a Promise
// handed to route.fulfill(), which silently answered `/api/settings` with an
// invalid body and triggered the app's 2.5 s retry storm.
function json(body: unknown, _delayMs = 0) {
  return {
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(body),
  };
}

async function fixtures(page: Page) {
  await page.addInitScript(({ channel }) => {
    localStorage.setItem('vodrip_saved_channels', JSON.stringify([channel]));
    localStorage.removeItem('vodrip_channel_live_status');
    localStorage.removeItem('vodrip_channel_video_cache');
    localStorage.setItem('vodrip.onboardingDone', '1');
    localStorage.setItem('vodrip.firstTime.cookieInstall', '1');
  }, { channel: CHANNEL });

  await page.route('**/api/settings', (route) => route.fulfill(json({
    ui_language: 'en',
    download_folder: 'C:/Temp',
    download_folder_confirmed: true,
    download_threads: 4,
    quality: '1080p',
    saved_channels: [],
  }, 40)));
  await page.route('**/api/settings/saved-channels', (route) => route.fulfill(json([], 40)));
  await page.route('**/api/session/cookies/status', (route) => route.fulfill(json({
    paired: true,
    youtube_gate_active: false,
    youtube_gate_remaining_sec: 0,
    platforms: { kick: { count: 1 }, twitch: { count: 0 } },
  }, 40)));
  await page.route('**/api/session/cookies/token', (route) => route.fulfill(json({ token: '' }, 40)));
  await page.route('**/api/session/cookies/extension/source', (route) => route.fulfill(json({ source: '' }, 40)));
  await page.route('**/api/channels/live-status', (route) => route.fulfill(json({
    statuses: {
      [CHANNEL_ID]: {
        channel_id: CHANNEL_ID,
        live: [{
          platform: 'kick', is_live: true, title: 'Storm stream',
          url: 'https://kick.com/stormstreamer', headers: {}, type: 'hls',
        }],
        blocked: [], errors: {},
      },
    },
  }, 40)));
  await page.route('**/api/channels/*/live', (route) => route.fulfill(json({
    channel_id: CHANNEL_ID, live: [], blocked: [], errors: {},
  }, 40)));
  await page.route('**/api/channel/videos?**', (route) => route.fulfill(json({
    content: 'videos',
    videos: [{
      id: '123456', platform: 'Kick', title: 'Storm VOD',
      url: VOD_URL, duration: 600,
      duration_string: '10:00', created_at: '2026-11-26T12:00:00.000Z',
      views: 1, thumbnail_url: '', channel: 'StormStreamer', content_kind: 'vod',
    }],
    has_more: false, page: 1, per_platform_errors: {},
  }, 40)));
  await page.route('**/api/channel/clips?**', (route) => route.fulfill(json({
    content: 'clips', clips: [], has_more: false, page: 1, per_platform_errors: {},
  }, 40)));
  await page.route('**/api/info/video?**', (route) => route.fulfill(json({
    title: 'Storm VOD', duration: 600, platform: 'kick',
    thumbnail: '', url: VOD_URL,
  }, 40)));
  await page.route('**/api/preview/session', (route) => route.fulfill(json({
    session_id: 'storm-vod-session', kind: 'vod', master_url: '', ready: false,
  }, 40)));
  await page.route('**/api/preview/session/**', (route) => route.fulfill(json({
    session_id: 'storm-vod-session', kind: 'vod', ready: false,
  }, 40)));
  await page.route('**/api/preview/invalidate', (route) => route.fulfill(json({ ok: true })));
  await page.route('**/api/presence', (route) => route.fulfill(json({ ok: true })));
  await page.route('**/api/previews/status', (route) => route.fulfill(json({ previews: [] })));
}

test('network inventory: boot 20s + one channel and one VOD', async ({ page }) => {
  test.setTimeout(90_000);
  await fixtures(page);
  page.on('console', (msg) => {
    if (msg.type() === 'warning' || msg.type() === 'error') {
      console.log(`CONSOLE ${msg.type()}: ${msg.text().slice(0, 220)}`);
    }
  });
  page.on('requestfailed', (req) => {
    console.log(`FAILED ${req.method()} ${req.url().slice(0, 120)} ${req.failure()?.errorText}`);
  });

  const bootHits = await recorder(page);
  await page.goto(UI_URL, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.vod-app-shell')).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(20_000);
  const boot = printTable('BOOT 20s', bootHits);

  const actionHits = await recorder(page);
  await page.getByRole('button', { name: /CHANNELS|CANAIS|CANALES/i }).click();
  await expect(page.locator('[data-channel-row]')).toBeVisible({ timeout: 15_000 });
  await page.locator('[data-channel-row] [role="button"]').first().click();
  const vod = page.locator('[data-vod-row]').first();
  await expect(vod).toBeVisible({ timeout: 15_000 });
  await vod.click();
  await page.waitForTimeout(3_000);
  const action = printTable('CHANNEL + VOD', actionHits);

  await writeFile(`runs/request-storm-${ARM}.json`, JSON.stringify({
    boot, action, bootHits, actionHits,
  }, null, 2));

  // Both phases must actually exercise the product, not an empty shell.
  expect(boot.some((r) => r.pattern.includes('/api/channels/live-status'))).toBe(true);
  expect(action.some((r) => r.pattern.includes('/api/preview/session'))).toBe(true);
});
