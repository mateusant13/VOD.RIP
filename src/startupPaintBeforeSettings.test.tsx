/**
 * The startup paint must not be held up by settings work.
 *
 * `/api/settings` used to be 3.3 MB because `saved_channels` carried each
 * channel's whole clip/VOD catalog. That list now lives on its own endpoint,
 * fetched only when a channel/video picker opens; boot settings are small.
 * This test pins BOTH halves: the settings read is deferred past the first
 * paint, and the multi-megabyte channel list is NOT read at boot at all.
 *
 * Mutation check: replacing the deferral with a direct `loadSettings()` makes
 * the first assertion fail; deleting the call entirely makes the complement
 * fail. Fetching saved channels on boot makes the new guard fail.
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
  viewers: 1234,
};

function installTap() {
  const tap = { settings: 0, savedChannels: 0, liveStatus: 0 };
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
    // EXACT paths, not prefixes: `/api/settings/saved-channels` is a separate
    // read other surfaces own. (`/api/settings/features` was deleted with the
    // ghost-surface sweep; it was unreachable from any shipped component.)
    const path = url.split('?')[0];
    if (path === '/api/settings/saved-channels') {
      tap.savedChannels += 1;
      return new Response(JSON.stringify(CHANNELS), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }
    if (path === '/api/settings') {
      tap.settings += 1;
      return new Response(JSON.stringify({ channel_kick_enabled: true }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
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
    expect(tap.savedChannels).toBe(0);

    // The strip, which needs no settings, still reaches the screen and still asks
    // for its own data: the deferral must not have serialized the start view.
    expect(await screen.findByTestId('live-now-strip')).toBeTruthy();
    expect(tap.liveStatus).toBeGreaterThanOrEqual(1);

    // The deferred load MUST happen, or the app would never receive its
    // settings values — the complement that stops "delete the call".
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(tap.settings).toBeGreaterThanOrEqual(1);
    expect(tap.savedChannels).toBe(0);  // pickers only, never boot
  });

  it('fetches saved channels when a channel picker opens, never at boot', async () => {
    const tap = installTap();
    render(<App />);
    expect(tap.savedChannels).toBe(0);

    const channelsTab = await screen.findByRole('button', { name: /channels/i });
    await act(async () => {
      channelsTab.click();
    });
    await vi.waitFor(() => expect(tap.savedChannels).toBeGreaterThanOrEqual(1));
  });
});
