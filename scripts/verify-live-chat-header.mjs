#!/usr/bin/env node
/**
 * Real-browser proof for the icon-only live chat toggle in the live player's
 * top header row. Runs against the PRIVATE vite dev server on :5199 (this
 * worktree's source, /api proxied to the seat on :7897) — NOT the stale built
 * bundle. Verdicts are from the rendered DOM, never from source.
 *
 *   cmd /c node scripts/verify-live-chat-header.mjs
 *   VODRIP_UI=http://127.0.0.1:5199/  (default)
 */
import { chromium } from 'playwright';
import { mkdirSync, writeFileSync } from 'node:fs';

const APP = process.env.VODRIP_UI || 'http://127.0.0.1:5199/';
const OUT = 'runs/ui-20261126';
mkdirSync(OUT, { recursive: true });

const log = [];
const say = (line) => { log.push(line); console.log(line); };
const fail = (msg) => { say(`FAIL ${msg}`); process.exitCode = 2; };

let browser;
try {
  browser = await chromium.launch({ headless: true, channel: 'chrome' });
} catch (err) {
  say(`CANNOT-MEASURE chromium channel:chrome unavailable: ${err.message.split('\n')[0]}`);
  process.exit(3);
}

try {
  const context = await browser.newContext({ viewport: { width: 1400, height: 900 }, deviceScaleFactor: 2 });
  const page = await context.newPage();
  page.setDefaultTimeout(10_000);
  page.setDefaultNavigationTimeout(25_000);
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message.split('\n')[0]));

  await page.goto(APP, { waitUntil: 'domcontentloaded', timeout: 25_000 });
  // Wait for the actual LIVE NOW strip to paint — the first attempt checked
  // too early and reported "no live channel" while six tiles were loading.
  await page.waitForFunction(() => document.querySelectorAll('button[title="Open live chat"]').length > 0, null, { timeout: 25_000 });
  say(`surface=${APP} title=${await page.title()}`);

  // Dismiss the first-run wizard if it mounted (it swallows later clicks).
  const overlay = page.locator('div.fixed.inset-0.bg-black\\/70').first();
  for (let i = 0; i < 3 && await overlay.isVisible().catch(() => false); i += 1) {
    const essential = page.locator('div.fixed.inset-0 button', { hasText: /s[óo] o essencial/i }).first();
    if (await essential.count()) await essential.click({ timeout: 8000 }).catch(() => {});
    await page.waitForTimeout(600);
  }

  // Click the first live tile's THUMBNAIL (not its CHAT button) so the popup
  // opens with the player armed — the header toggle needs `armed` to render.
  const tiles = page.locator('section button:has(img[alt=""])');
  const tileCount = await tiles.count();
  say(`live tiles=${tileCount} chat buttons=${await page.locator('button[title="Open live chat"]').count()}`);
  if (!tileCount) throw new Error('no LIVE NOW tile thumbnail found');
  await tiles.first().click({ timeout: 10_000 });
  say('opened via LIVE NOW strip thumbnail');


  const popup = page.locator('[data-live-popup]').first();
  await popup.waitFor({ state: 'visible', timeout: 20_000 });
  const header = popup.locator('[data-live-header]');
  const toggle = popup.locator('[data-live-chat-toggle]');
  await toggle.waitFor({ state: 'visible', timeout: 20_000 });

  const before = await page.evaluate(() => ({
    chatPanels: document.querySelectorAll('[data-live-chat-panel]').length,
    visibleChatPanels: [...document.querySelectorAll('[data-live-chat-panel]')].filter((e) => e.getClientRects().length > 0).length,
    video: (() => { const v = document.querySelector('[data-live-popup] video'); if (!v) return null; window.__video = v; return { src: v.currentSrc, readyState: v.readyState }; })(),
    pressed: document.querySelector('[data-live-chat-toggle]')?.getAttribute('aria-pressed'),
    toggleText: document.querySelector('[data-live-chat-toggle]')?.textContent || '',
    glyphPaths: [...(document.querySelector('[data-live-chat-toggle] svg')?.querySelectorAll('path') || [])].map((p) => p.getAttribute('d')),
  }));
  say(`BEFORE ${JSON.stringify(before)}`);
  if (before.pressed !== 'false') throw new Error(`expected aria-pressed=false before click, got ${before.pressed}`);
  if (before.toggleText !== '') throw new Error(`chat button has visible text: ${JSON.stringify(before.toggleText)}`);
  if (!before.glyphPaths.some((d) => /^M\d+ \d+h\d+$/.test(d || ''))) throw new Error(`chat glyph has no interior line: ${JSON.stringify(before.glyphPaths)}`);

  // 2x screenshot cropped to the header icon cluster: the chat bubble's
  // interior line must be legible at the same stroke weight as its neighbours.
  const iconClip = await page.evaluate(() => {
    const nodes = [
      document.querySelector('[data-live-chat-toggle]'),
      ...document.querySelectorAll('[data-live-header] button svg'),
    ].filter(Boolean);
    const boxes = nodes.map((n) => n.getBoundingClientRect());
    const x = Math.min(...boxes.map((b) => b.left)) - 8;
    const y = Math.min(...boxes.map((b) => b.top)) - 8;
    const right = Math.max(...boxes.map((b) => b.right)) + 8;
    const bottom = Math.max(...boxes.map((b) => b.bottom)) + 8;
    return { x: Math.max(0, x), y: Math.max(0, y), width: right - x, height: bottom - y };
  });
  await page.screenshot({ path: `${OUT}/chat-header-closed.png`, clip: iconClip });
  say(`iconClip=${JSON.stringify(iconClip)}`);

  await toggle.click();
  await page.waitForFunction(() => document.querySelector('[data-live-chat-toggle]')?.getAttribute('aria-pressed') === 'true', null, { timeout: 10_000 });
  await page.waitForTimeout(400);

  const after = await page.evaluate(() => ({
    chatPanels: document.querySelectorAll('[data-live-chat-panel]').length,
    visibleChatPanels: [...document.querySelectorAll('[data-live-chat-panel]')].filter((e) => e.getClientRects().length > 0).length,
    sameVideo: document.querySelector('[data-live-popup] video') === window.__video,
    pressed: document.querySelector('[data-live-chat-toggle]')?.getAttribute('aria-pressed'),
    title: document.querySelector('[data-live-chat-toggle]')?.getAttribute('title'),
    chatWrapHidden: document.querySelector('[data-live-chat-panel]')?.parentElement?.getAttribute('aria-hidden'),
  }));
  say(`AFTER ${JSON.stringify(after)}`);
  if (after.pressed !== 'true') throw new Error('click did not flip aria-pressed to true');
  if (after.sameVideo !== true) throw new Error('player <video> was re-mounted on chat toggle');
  if (after.visibleChatPanels <= before.visibleChatPanels) throw new Error('chat panel did not become visible on click');
  if (after.chatWrapHidden !== 'false') throw new Error('chat wrapper still aria-hidden after click');

  // Recompute the crop: opening chat widens the SEARCH ARCHIVE button, which
  // shifts the chat glyph right. A cached clip would cut it off.
  const openClip = await page.evaluate(() => {
    const nodes = [
      document.querySelector('[data-live-chat-toggle]'),
      ...document.querySelectorAll('[data-live-header] button svg'),
    ].filter(Boolean);
    const boxes = nodes.map((n) => n.getBoundingClientRect());
    const x = Math.min(...boxes.map((b) => b.left)) - 8;
    const y = Math.min(...boxes.map((b) => b.top)) - 8;
    const right = Math.max(...boxes.map((b) => b.right)) + 8;
    const bottom = Math.max(...boxes.map((b) => b.bottom)) + 8;
    return { x: Math.max(0, x), y: Math.max(0, y), width: right - x, height: bottom - y };
  });
  await page.screenshot({ path: `${OUT}/chat-header-open.png`, clip: openClip });
  say(`openClip=${JSON.stringify(openClip)}`);

  // Close again: panel unmounts visually and the same video node survives.
  await toggle.click();
  await page.waitForFunction(() => document.querySelector('[data-live-chat-toggle]')?.getAttribute('aria-pressed') === 'false', null, { timeout: 10_000 });
  const closed = await page.evaluate(() => ({
    visibleChatPanels: [...document.querySelectorAll('[data-live-chat-panel]')].filter((e) => e.getClientRects().length > 0).length,
    sameVideo: document.querySelector('[data-live-popup] video') === window.__video,
  }));
  say(`CLOSED ${JSON.stringify(closed)}`);
  if (closed.visibleChatPanels !== 0) throw new Error('chat panel still visible after second click');
  if (closed.sameVideo !== true) throw new Error('player <video> was re-mounted on chat close');

  say(`pageErrors=${JSON.stringify(errors.slice(0, 5))}`);
  say('VERDICT PASS');
} catch (err) {
  fail(`VERDICT FAIL ${err.message.split('\n')[0]}`);
} finally {
  writeFileSync(`${OUT}/chat-header-proof.json`, JSON.stringify({ surface: APP, log }, null, 2));
  await browser.close();
}
