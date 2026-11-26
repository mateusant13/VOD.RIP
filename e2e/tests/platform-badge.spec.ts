/**
 * E2E: a platform badge click switches BOTH the channel's rows and its photo.
 *
 * The contract this pins (owner, 2026-11-26): clicking a platform chip must make
 * that platform the ONLY one on screen — its VOD rows AND the channel's photo.
 * Shipped wiring:
 *   src/panels/SelectedChannelPanel.tsx:224  renders <ChannelAvatar
 *     platform={selectedPlatform}> whose `channel` prop is the platform's own
 *     slug (:214-221), so the photo is keyed per platform, never by the
 *     composite display name;
 *   :267-284                                 [data-platform-chip=<key>] with a
 *     plain click calling onSelectPlatform(platformKey);
 *   src/App.tsx:1168-1172                    selectChannelPlatform turns exactly
 *     one global platform on, which drives `focusedPlatform` (:1160) and the
 *     filtered rows `visibleChannelVideos` (:1230, rendered with
 *     data-vod-row/data-vod-platform at :593).
 *
 * The regression arm is the photo: a `src` that does not change when the badge
 * changes fails here (the old bug class — one slug's picture pinned for every
 * platform of a multi-platform channel).
 *
 * Run: npx playwright test --config=e2e/playwright.config.ts e2e/tests/platform-badge.spec.ts
 */
import { test, expect, type Page } from '@playwright/test';

// The playwright config exports UI_URL to the webServer's port; fall back to the
// conventional dev port so a lone-file run still works.
const UI_URL = process.env.UI_URL || 'http://localhost:5173';

const CHANNEL_ID = 'ch_e2e_badge';
const KICK_SLUG = 'e2e-badge-kick';
const TWITCH_SLUG = 'e2e-badge-twitch';

// Two VALID, DISTINCT 1x1 RGBA PNGs (CRC-checked). A data: URL always decodes,
// so `onError` cannot swap the photo for initials mid-test and the src compare
// is the real thing. An external URL would hit that fallback and the assertion
// would then read initials instead of the photo.
const AVATAR_KICK =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==';
const AVATAR_TWITCH =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';

/**
 * The channel list the app actually reads. `/api/settings` EXCLUDES
 * `saved_channels` (backend/routers/settings.py:81 `response_model_exclude`),
 * so identity comes from `vodrip_saved_channels` in localStorage and from
 * GET /api/settings/saved-channels — the same channel twice, so the API can
 * never inject a real archive row over the fixture.
 */
const CHANNEL = {
  id: CHANNEL_ID,
  displayName: 'e2ebadge',
  kickSlug: KICK_SLUG,
  twitchSlug: TWITCH_SLUG,
  youtubeSlug: '',
  updatedAt: new Date().toISOString(),
  vodVideos: [
    {
      id: 'kick-e2e-1',
      platform: 'Kick',
      title: 'Kick VOD under the badge test',
      duration: 300,
      duration_string: '5:00',
      created_at: new Date(Date.now() - 3_600_000).toISOString(),
      views: 1000,
      thumbnail_url: null,
      url: `https://kick.com/${KICK_SLUG}/videos/kick-e2e-1`,
      channel: KICK_SLUG,
      content_kind: 'vod',
    },
    {
      id: 'twitch-e2e-1',
      platform: 'Twitch',
      title: 'Twitch VOD under the badge test',
      duration: 300,
      duration_string: '5:00',
      created_at: new Date(Date.now() - 7_200_000).toISOString(),
      views: 2000,
      thumbnail_url: null,
      url: `https://www.twitch.tv/videos/twitch-e2e-1`,
      channel: TWITCH_SLUG,
      content_kind: 'vod',
    },
  ],
  clipVideos: [],
  vodPlatformsFetched: { Kick: true, Twitch: true },
};

const CHANNEL_LIVE = { channel_id: CHANNEL_ID, live: [] };

/** Boot settings: platform flags ON for both slugs. No saved_channels here. */
async function mockSettings(page: Page) {
  await page.route('**/api/settings', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        ui_language: 'en',
        download_folder: '/tmp',
        download_folder_confirmed: true,
        download_threads: 4,
        quality: '1080p',
        channel_kick_enabled: true,
        channel_twitch_enabled: true,
        channel_youtube_enabled: true,
        // Second belt for the click-interception class below: with the flag set
        // the popup returns before it even asks (`DiskWarningPopup.tsx` bails on
        // `hidden`), so no overlay can exist regardless of the backend answer.
        disk_warning_hidden: true,
      }),
    }),
  );
  await page.route('**/api/settings/saved-channels', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify([CHANNEL]),
    }),
  );
}

/**
 * Photos keyed by the platform's OWN slug — exactly the keys
 * `channelAvatarKey(kickSlug|twitchSlug)` produces ('e2e-badge-kick' /
 * 'e2e-badge-twitch': lowercase, no '@', no ' / ' to split).
 */
async function mockAvatars(page: Page) {
  await page.route('**/api/archive/channel-avatars*', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        items: [
          { channel: KICK_SLUG, avatars: { kick: AVATAR_KICK } },
          { channel: TWITCH_SLUG, avatars: { twitch: AVATAR_TWITCH } },
        ],
      }),
    }),
  );
}

/** Keep the run hermetic: no live poll, no VOD refetch, no warm dances. */
async function mockQuietBackend(page: Page) {
  await page.route(`**/api/channels/${CHANNEL_ID}/live`, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(CHANNEL_LIVE),
    }),
  );
  await page.route('**/api/channels/live-status', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ statuses: {} }),
    }),
  );
  // Empty payloads: mergeVodLists keeps the seeded cache when incoming is
  // empty, so the fixture rows stay and no real backend row can appear.
  for (const pattern of ['**/api/channel/videos*', '**/api/channel/clips*']) {
    await page.route(pattern, (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          videos: [],
          clips: [],
          has_more: false,
          refreshing: false,
          page: 1,
        }),
      }),
    );
  }
  await page.route('**/api/preview/warm/vod', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ warmed: false }),
    }),
  );
  // An `active: true` disk-burden answer mounts a full-screen
  // `role="alertdialog"` (DiskWarningPopup.tsx) that intercepts every pointer
  // event — a click on a chip then lands on the modal. Without this route the
  // REAL backend decides whether this spec can click at all, so on a low-disk
  // machine the click arms fail for a reason that has nothing to do with the
  // badge. `active: false` is the honest mock: the popup must not be up here.
  await page.route('**/api/system/disk-burden', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ active: false, warming: false, drives: [] }),
    }),
  );
}

async function seedLocalState(page: Page) {
  await page.addInitScript(({ channel }) => {
    localStorage.setItem('vodrip_saved_channels', JSON.stringify([channel]));
    localStorage.setItem('vodrip.onboardingDone', '1');
    localStorage.setItem('vodrip.firstTime.cookieInstall', '1');
    // A leftover live-status map would paint badges for ids this run does not own.
    localStorage.removeItem('vodrip_channel_live_status');
  }, { channel: CHANNEL });
}

/**
 * Open the CHANNELS tab without depending on the UI language.
 *
 * The initial `/api/settings` load runs off `requestIdleCallback` and RE-APPLIES
 * `channel_kick_enabled` / `channel_twitch_enabled` (useSettingsSync.ts:87-98).
 * A badge click that lands before it settles would be undone: `selectChannelPlatform`
 * turns the other platforms OFF, and the late settings commit turns them back ON.
 * So the response is observed (a listener survives navigation, a
 * `waitForResponse` promise does not) and the click is held until it arrived.
 */
async function openChannelsTab(page: Page) {
  let settingsAnswered = false;
  page.on('response', (res) => {
    if (res.request().method() === 'GET' && res.url().replace(/\?.*$/, '').endsWith('/api/settings')) {
      settingsAnswered = true;
    }
  });
  // A cold vite dev server re-optimizes its deps on the first document request
  // and aborts that load (`net::ERR_ABORTED`); the second navigation hits the
  // server that has just finished optimizing. Anything else is a real failure
  // and must surface.
  try {
    await page.goto(UI_URL);
  } catch (err) {
    if (!String(err).includes('ERR_ABORTED')) throw err;
    await page.goto(UI_URL);
  }
  await expect(page.locator('.vod-app-shell')).toBeVisible({ timeout: 60_000 });
  await expect.poll(() => settingsAnswered, { timeout: 30_000 }).toBe(true);
  await page.evaluate(() => {
    const b = [...document.querySelectorAll('button')].find((x) =>
      /^(channels|canais|canales)$/i.test((x.textContent || '').trim()),
    );
    b?.click();
  });
  await expect(page.locator('[data-channel-row]').first()).toBeVisible({ timeout: 15_000 });
}

test.describe('Platform badge switches rows and photo', () => {
  test.beforeEach(async ({ page }) => {
    await mockSettings(page);
    await mockAvatars(page);
    await mockQuietBackend(page);
    await seedLocalState(page);
  });

  test('kick badge shows Kick rows + Kick photo, twitch badge swaps both', async ({ page }) => {
    // Self-check on the fixture: identical URLs would make the photo compare
    // unfalsifiable.
    expect(AVATAR_KICK).not.toBe(AVATAR_TWITCH);

    // The DETAIL PANE photo — the 18 px `<ChannelAvatar platform={selectedPlatform}>`
    // that is a DIRECT child of the chip row (SelectedChannelPanel.tsx:224).
    // Every chip also draws its own 12 px avatar two levels down
    // (`row > div.group > div[data-platform-chip] > span > img`), so a bare
    // `img[data-channel-avatar-platform]` matches three elements. The chip row
    // is `div:has(> div > [data-platform-chip])`, and only the pane avatar is
    // its direct `img` child — that is the photo the badge click must switch.
    const panePhoto = (platform: 'kick' | 'twitch') =>
      page.locator(
        `div:has(> div > [data-platform-chip]) > img[data-channel-avatar-platform="${platform}"]`,
      );

    await openChannelsTab(page);

    // Select the seeded channel: the detail pane (chips) renders under its row.
    await page.locator('[data-channel-row] div[role="button"]').first().click();
    await expect(page.locator(`[data-platform-chip="kick"]`)).toBeVisible({ timeout: 15_000 });
    await expect(page.locator(`[data-platform-chip="twitch"]`)).toBeVisible({ timeout: 15_000 });

    // From here on, an uncaught exception is the click's fault.
    const clickErrors: string[] = [];
    page.on('pageerror', (e) => clickErrors.push('pageerror: ' + e.message));

    // ── Kick badge ────────────────────────────────────────────────────────
    await page.locator('[data-platform-chip="kick"]').click();
    await expect(page.locator('[data-platform-chip="kick"]')).toHaveAttribute('aria-pressed', 'true');
    await expect(page.locator('[data-platform-chip="twitch"]')).toHaveAttribute('aria-pressed', 'false');

    const kickRow = page.locator('[data-vod-row][data-vod-platform="kick"]');
    await expect(kickRow).toBeVisible({ timeout: 15_000 });
    await expect(page.locator('[data-vod-row][data-vod-platform="twitch"]')).toHaveCount(0);

    const kickPhoto = panePhoto('kick');
    await expect(kickPhoto).toBeVisible({ timeout: 15_000 });
    // Keyed by the KICK slug — asserts the mock key matches channelAvatarKey.
    await expect(kickPhoto).toHaveAttribute('src', AVATAR_KICK);
    await kickPhoto.scrollIntoViewIfNeeded();
    // A real decode, not a src string: data: PNGs load synchronously once mounted.
    await expect
      .poll(async () => kickPhoto.evaluate((el) => (el as HTMLImageElement).naturalWidth), {
        timeout: 10_000,
      })
      .toBe(1);
    const srcA = await kickPhoto.getAttribute('src');
    expect(srcA).toBe(AVATAR_KICK);

    // ── Twitch badge ──────────────────────────────────────────────────────
    await page.locator('[data-platform-chip="twitch"]').click();
    await expect(page.locator('[data-platform-chip="twitch"]')).toHaveAttribute('aria-pressed', 'true');
    await expect(page.locator('[data-platform-chip="kick"]')).toHaveAttribute('aria-pressed', 'false');

    const twitchPhoto = panePhoto('twitch');
    await expect(twitchPhoto).toBeVisible({ timeout: 15_000 });
    await twitchPhoto.scrollIntoViewIfNeeded();
    await expect
      .poll(async () => twitchPhoto.evaluate((el) => (el as HTMLImageElement).naturalWidth), {
        timeout: 10_000,
      })
      .toBe(1);
    const srcB = await twitchPhoto.getAttribute('src');
    // THE REGRESSION ARM: a photo that does not follow the badge fails here.
    expect(srcB, `photo did not follow the badge: kick=${srcA} twitch=${srcB}`).not.toBe(srcA);
    expect(srcB).toBe(AVATAR_TWITCH);

    // Content follows too: Twitch rows appear, Kick rows are gone.
    await expect(page.locator('[data-vod-row][data-vod-platform="twitch"]')).toBeVisible({
      timeout: 15_000,
    });
    await expect(page.locator('[data-vod-row][data-vod-platform="kick"]')).toHaveCount(0);

    expect(clickErrors, 'badge clicks raised client errors: ' + clickErrors.join(' | ')).toEqual([]);
  });
});
