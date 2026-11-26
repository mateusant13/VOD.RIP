/**
 * E2E: 294 px-wide viewport must have no horizontal overflow and no clipped
 * control — on the channel page and on the player (explore/preview) surface.
 *
 * Regression for the measured HEAD failure (2026-11-26, real Chrome, 294x900):
 * the VOD preview popup `.explore-frame-popup` landed at x = -360 .. right =
 * -120 (painted width 240) — fully left of the viewport, close button at
 * left = -155 — because the position was computed for a 608 px container
 * (video 288 + a chat panel width counted while the chat was closed) while the
 * popup painted its own 240 px, and nothing clamped the written left/top.
 *
 * Two arms, both required:
 *   CHANNEL PAGE   — no horizontal document/shell overflow, every visible
 *                    interactive control fully inside the viewport.
 *   PLAYER SURFACE — `.explore-frame-popup` rect inside the viewport, its
 *                    controls horizontally reachable, its close control
 *                    clickable (Playwright actionability, not a forced click).
 *
 * Run: npx playwright test --config=e2e/playwright.config.ts e2e/tests/narrow-panel.spec.ts
 */
import { test, expect, type Page } from '@playwright/test';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const UI_URL = process.env.UI_URL || 'http://localhost:5173';
const VIEWPORT = { width: 294, height: 900 };

const FAKE_CHANNEL = {
  id: 'ch_e2e_narrow',
  displayName: 'e2enarrow',
  kickSlug: 'e2enarrow',
  twitchSlug: '',
  youtubeSlug: '',
  updatedAt: new Date().toISOString(),
  vodVideos: [
    {
      id: 'kick-e2e-narrow-1',
      platform: 'Kick',
      title: 'E2E narrow viewport VOD',
      duration: 300,
      duration_string: '5:00',
      created_at: new Date(Date.now() - 3_600_000).toISOString(),
      views: 1000,
      thumbnail_url: null,
      url: 'https://kick.com/e2enarrow/videos/kick-e2e-narrow-1',
      channel: 'e2enarrow',
      content_kind: 'vod',
    },
  ],
  clipVideos: [],
  vodPlatformsFetched: { Kick: true },
};

/**
 * Every visible interactive control whose box is not inside the viewport.
 *
 * Elements inside a horizontally SCROLLABLE ancestor are skipped: they are
 * reachable by scrolling that ancestor, and counting them would fail the arm
 * for a legitimate horizontal list. `overflow-x: hidden` is NOT skipped — a
 * control clipped by a hidden overflow is exactly the defect this arm names.
 */
async function offscreenControls(page: Page, view: { width: number; height: number }) {
  return page.evaluate((vp) => {
    const SEL = 'button, a[href], input, select, textarea, [role="button"], [role="slider"], [role="tab"], [role="checkbox"], [role="switch"], [contenteditable="true"]';
    const scrollableX = (el: Element | null): boolean => {
      for (let cur = el; cur && cur !== document.documentElement; cur = cur.parentElement) {
        const cs = getComputedStyle(cur);
        if (cs.overflowX === 'auto' || cs.overflowX === 'scroll') {
          if (cur.scrollWidth > cur.clientWidth + 1) return true;
        }
      }
      return false;
    };
    const out: Array<{ tag: string; label: string; left: number; right: number; width: number }> = [];
    for (const el of document.querySelectorAll<HTMLElement>(SEL)) {
      if (el.closest('[aria-hidden="true"]')) continue;
      const cs = getComputedStyle(el);
      if (cs.visibility === 'hidden' || cs.display === 'none') continue;
      const r = el.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) continue;
      if (r.bottom < 0 || r.top > vp.height) continue;
      if (scrollableX(el)) continue;
      if (r.left >= -1 && r.right <= vp.width + 1) continue;
      out.push({
        tag: el.tagName.toLowerCase(),
        label: (el.getAttribute('aria-label') || el.getAttribute('title') || el.textContent || '').trim().slice(0, 40),
        left: Math.round(r.left),
        right: Math.round(r.right),
        width: Math.round(r.width),
      });
    }
    return out;
  }, view);
}

async function mockCoreRoutes(page: Page) {
  // Inactive disk-burden: the warning modal intercepts pointer events and
  // would make every click below fail for an unrelated reason.
  await page.route('**/api/system/disk-burden', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ active: false, warming: false, drives: [] }),
    }),
  );
  // GET excludes saved_channels (backend/routers/settings.py); the channels
  // come from localStorage, so this list is legitimately empty here.
  await page.route('**/api/settings/saved-channels', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: '[]' }),
  );
  await page.route('**/api/settings', (route) => {
    if (route.request().method() !== 'GET') {
      return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        download_folder: '/tmp',
        download_folder_confirmed: true,
        download_threads: 4,
        quality: '1080p',
        // 'en' keeps the Preview button titled "Preview VOD" (pt-BR renders
        // "Prévia do VOD" and the selector below would miss it).
        ui_language: 'en',
        disk_warning_hidden: true,
        channel_kick_enabled: true,
        channel_twitch_enabled: true,
        channel_youtube_enabled: true,
        channel_content_filter: 'vods',
      }),
    });
  });
  await page.route('**/api/channels/ch_e2e_narrow/live', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ channel_id: 'ch_e2e_narrow', live: [] }),
    }),
  );
  await page.route('**/api/session/cookies/status', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ youtube_bot_gate: false, verified: true, cookie_count: 0 }),
    }),
  );
  // Progressive MP4 preview: real media, no YouTube/Twitch resolve.
  await page.route('**/api/preview/session', (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    const sid = 'e2e-narrow-session';
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        session_id: sid,
        master_url: `/api/preview/hls/${sid}/master.m3u8`,
        playback_url: `/preview-e2e/${sid}/stream.mp4`,
        kind: 'progressive',
        duration_sec: 300,
        variant_heights: [720],
        active_height: 720,
      }),
    });
  });
  await page.route('**/preview-e2e/**', (route) => {
    const file = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../fixtures/sample.mp4');
    return route.fulfill({ status: 200, contentType: 'video/mp4', path: file });
  });
}

async function seedChannel(page: Page) {
  await page.addInitScript(({ channel }) => {
    localStorage.setItem('vodrip_saved_channels', JSON.stringify([channel]));
    localStorage.removeItem('vodrip_channel_live_status');
    localStorage.setItem('vodrip.onboardingDone', '1');
    localStorage.setItem('vodrip.firstTime.cookieInstall', '1');
  }, { channel: FAKE_CHANNEL });
}

async function openChannelsTab(page: Page) {
  await page.goto(UI_URL);
  await expect(page.locator('.vod-app-shell')).toBeVisible({ timeout: 60_000 });
  await page.getByRole('button', { name: /CHANNELS|CANAIS|CANALES/i }).click();
  await expect(page.locator('[data-channel-row]').first()).toBeVisible({ timeout: 15_000 });
}

test.describe('narrow viewport (294px)', () => {
  test.use({ viewport: VIEWPORT });

  test.beforeEach(async ({ page }) => {
    await mockCoreRoutes(page);
    await seedChannel(page);
  });

  test('CHANNEL PAGE: no horizontal overflow and every control reachable', async ({ page }) => {
    await openChannelsTab(page);
    // Select the seeded channel: the detail/VOD surface is where the Preview
    // control lives, and it is part of "the channel page" for reachability.
    await page.locator('[data-channel-row] div[role="button"]').first().click();
    await expect(page.locator('button[title="Preview VOD"]')).toBeVisible({ timeout: 15_000 });

    const metrics = await page.evaluate(() => {
      const de = document.documentElement;
      const shell = document.querySelector<HTMLElement>('.vod-app-shell');
      return {
        docScroll: de.scrollWidth,
        docClient: de.clientWidth,
        shellScroll: shell ? shell.scrollWidth : 0,
        shellClient: shell ? shell.clientWidth : 0,
        inner: window.innerWidth,
      };
    });
    expect(metrics.inner, 'viewport width the arm claims').toBe(294);
    // `.vod-app-shell` is overflow-x:hidden, so a document-level scrollWidth
    // check alone would be a vacuous green — the shell's own scrollWidth is
    // what reports clipped content.
    expect(
      metrics.docScroll,
      `document scrolls horizontally: scrollWidth ${metrics.docScroll} > clientWidth ${metrics.docClient}`,
    ).toBeLessThanOrEqual(metrics.docClient + 1);
    expect(
      metrics.shellScroll,
      `.vod-app-shell clips horizontally: scrollWidth ${metrics.shellScroll} > clientWidth ${metrics.shellClient}`,
    ).toBeLessThanOrEqual(metrics.shellClient + 1);

    const bad = await offscreenControls(page, VIEWPORT);
    expect(
      bad,
      `controls outside the 294px viewport: ${JSON.stringify(bad)}`,
    ).toEqual([]);

    // The Preview control must be clickable through Playwright actionability,
    // not merely present in the DOM.
    await expect(page.locator('button[title="Preview VOD"]')).toBeInViewport();
  });

  test('PLAYER SURFACE: preview popup is fully on-screen with reachable controls', async ({ page }) => {
    await openChannelsTab(page);
    await page.locator('[data-channel-row] div[role="button"]').first().click();
    const previewBtn = page.locator('button[title="Preview VOD"]').first();
    await expect(previewBtn).toBeVisible({ timeout: 15_000 });
    await previewBtn.click();

    const popup = page.locator('.explore-frame-popup');
    await expect(popup).toBeVisible({ timeout: 15_000 });
    await expect(popup).toHaveAttribute('role', 'application');

    // Geometry: the popup's own painted box, not a style attribute. At HEAD
    // this read x = -360 with right = -120.
    const box = await popup.boundingBox();
    expect(box, '.explore-frame-popup has no box').toBeTruthy();
    const b = box!;
    const vp = page.viewportSize()!;
    expect(
      b.x,
      `popup left ${b.x} is off-screen (measured HEAD: -360)`,
    ).toBeGreaterThanOrEqual(0);
    expect(
      b.x + b.width,
      `popup right ${b.x + b.width} exceeds viewport width ${vp.width}`,
    ).toBeLessThanOrEqual(vp.width + 1);
    expect(b.y, `popup top ${b.y} is off-screen`).toBeGreaterThanOrEqual(0);
    expect(b.y + b.height, `popup bottom ${b.y + b.height} exceeds viewport height ${vp.height}`).toBeLessThanOrEqual(vp.height + 1);
    expect(b.width, `popup paints ${b.width}px in a ${vp.width}px viewport`).toBeLessThanOrEqual(vp.width + 1);

    // Every control inside the popup must be horizontally reachable. Non-
    // interactive spans are deliberately not checked: ellipsis-clipped text
    // reports a rect past the edge and is not a control.
    const clipped = await popup.evaluate((el, vpW) => {
      const SEL = 'button, a[href], input, select, textarea, [role="slider"], [role="tab"]';
      const out: Array<{ label: string; left: number; right: number }> = [];
      for (const c of el.querySelectorAll<HTMLElement>(SEL)) {
        const cs = getComputedStyle(c);
        if (cs.visibility === 'hidden' || cs.display === 'none') continue;
        const r = c.getBoundingClientRect();
        if (r.width < 1 || r.height < 1) continue;
        if (r.left >= -1 && r.right <= vpW + 1) continue;
        out.push({
          label: (c.getAttribute('aria-label') || c.getAttribute('title') || c.textContent || '').trim().slice(0, 40),
          left: Math.round(r.left),
          right: Math.round(r.right),
        });
      }
      return out;
    }, vp.width);
    expect(clipped, `popup controls outside the viewport: ${JSON.stringify(clipped)}`).toEqual([]);

    // The close control must be genuinely clickable — a Playwright actionability
    // failure (outside viewport / intercepted) fails this arm, and a forced
    // click is deliberately not used.
    const close = popup.locator('[data-popup-close]');
    await expect(close).toBeVisible();
    await close.click();
    await expect(popup).toHaveCount(0);
  });
});
