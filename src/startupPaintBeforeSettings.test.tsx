/**
 * The startup paint must not wait for the 3.3 MB settings parse.
 *
 * Measured 2026-10-27 (§33.2 of runs/TC-20261027-preview-3s.md): `/api/settings`
 * is 3 385 559 bytes, `saved_channels` is 3 518 KB of it (each channel carrying
 * its whole clip/VOD catalog), and `res.json()` parses that on the main thread.
 * The live strip reads none of it — it paints from `/api/channels/live-status`
 * alone — but the falsifier's startup arm reported `strip at 1 205 ms` with
 * `settings 270→746 ms` in the same window, i.e. the strip was queued behind a
 * parse it does not need.
 *
 * The fix is a deferral (requestIdleCallback, setTimeout(0) fallback), so this
 * test pins the DEFERRAL: at mount, before any timer or idle callback has run,
 * `/api/settings` must not have been requested. It also pins the complement —
 * the request MUST happen once the callback runs — because "never fetch it" would
 * satisfy the first assertion and break the app.
 *
 * Mutation check (recorded in the run receipt): replacing the deferral with a
 * direct `loadSettings()` makes the first assertion fail; deleting the call
 * entirely makes the second fail. Neither arm can pass vacuously.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import App from './App';

const CHANNELS = Array.from({ length: 3 }, (_, i) => ({
  id: 'ch_' + i,
  displayName: 'chan ' + i,
  kickSlug: '',
  twitchSlug: '',
  youtubeSlug: 'chan' + i,
  vodVideos: [],
  clipVideos: [],
  vodErrors: {},
  clipErrors: {},
  updatedAt: '',
  loading: false,
}));

const LIVE_ENTRY = {
  platform: 'twitch',
  is_live: true,
  title: 'ranked grind',
  url: 'https://www.twitch.tv/chan0',
  headers: {},
  type: 'live',
  viewer_count: 1234,
};

function installTap() {
  const tap = { settings: 0, liveStatus: 0 };
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(typeof input === 'string' ? input : ((input as URL).href ?? input));
    if (url.includes('/api/channels/live-status')) {
      tap.liveStatus += 1;
      const statuses: Record<string, unknown> = {};
      for (const ch of CHANNELS) {
        statuses[ch.id] = {
          channel_id: ch.id,
          live: ch.id === 'ch_0' ? [LIVE_ENTRY] : [],
        };
      }
      return new Response(JSON.stringify({ statuses, stale: 0 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    // EXACT path, not a prefix: `/api/settings/features` is a small, separate
    // read that other components legitimately fire at mount, and counting it here
    // made the first assertion fail for the wrong reason (measured in this very
    // test's first run: `tap.settings` was 1 before any deferral had run).
    if (url.split('?')[0].endsWith('/api/settings')) {
      tap.settings += 1;
      return new Response(
        JSON.stringify({ saved_channels: CHANNELS, channel_kick_enabled: true }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    }
    return new Response(JSON.stringify({}), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  });
  vi.stubGlobal('fetch', fetchMock);
  return tap;
}

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem('vodrip_saved_channels', JSON.stringify(CHANNELS));
  // The strip is the live-preview plugin's surface (App renders it only while
  // that plugin is on, 2026-11-09) — seed the plugin so this test keeps
  // measuring the deferral instead of the surface's absence.
  localStorage.setItem('vodrip.plugins', JSON.stringify({ 'live-preview': true }));
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('the startup paint does not wait for the settings parse', () => {
  it('defers the initial /api/settings load past the first paint, and still does it', async () => {
    const tap = installTap();
    render(<App />);

    // SYNCHRONOUS, in the same tick as mount: React has already flushed the mount
    // effects (act makes that deterministic in jsdom), so a direct
    // `loadSettings()` would have issued the request by now. With the deferral,
    // nothing has gone out yet — this is the assertion that goes red if the effect
    // is ever changed back to a direct call.
    expect(tap.settings).toBe(0);

    // The strip, which needs no settings, still reaches the screen and still asks
    // for its own data: the deferral must not have serialized the start view.
    expect(await screen.findByTestId('live-now-strip')).toBeTruthy();
    expect(tap.liveStatus).toBeGreaterThanOrEqual(1);

    // And the deferred load MUST happen, or the app would never receive its saved
    // channels — the complement that stops "delete the call" from passing.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(tap.settings).toBeGreaterThanOrEqual(1);
  });
});
