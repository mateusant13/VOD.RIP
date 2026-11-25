/**
 * Owner requirement (goal, 2026-10-26): **live content shows on VOD.RIP startup
 * before the user opens the Channels tab.**
 *
 * Before this, the only surface that painted a live entry was the Channels grid
 * (`tab === 'channels'`), so a fresh boot showed the URL card and nothing else —
 * the live statuses were already warm in state (the batch poll is deliberately
 * not gated on the tab, see App.livePollConcurrency.test.tsx) but had nowhere to
 * render.
 *
 * This test renders the REAL App at its real default tab and asserts:
 *   1. a live channel is on screen with **no tab interaction of any kind**;
 *   2. the Channels tab was never opened (its capture input is absent);
 *   3. the strip adds **no** per-channel request — the batch shape is unchanged.
 *
 * Negative control (arm 2) is what makes arm 1 evidence: with no live entry in
 * the payload the strip must not render. If it rendered anyway, the assertion in
 * arm 1 would be satisfied by a static element and would prove nothing.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import App from './App';
import LiveNowStrip from './LiveNowStrip';

const CHANNELS = Array.from({ length: 6 }, (_, i) => ({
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

/** Answers the batch live-status call with an optional live entry for chan 0. */
function installLiveTap({ live }: { live: boolean }) {
  const tap = { batch: 0, perChannel: 0 };
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(typeof input === 'string' ? input : (input as URL).href ?? input);
    if (url.includes('/api/channels/live-status')) {
      tap.batch += 1;
      const statuses: Record<string, unknown> = {};
      for (const ch of CHANNELS) {
        statuses[ch.id] = {
          channel_id: ch.id,
          live: live && ch.id === 'ch_0' ? [LIVE_ENTRY] : [],
        };
      }
      return new Response(JSON.stringify({ statuses, stale: 0 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    if (/\/api\/channels\/[^/]+\/live/.test(url)) {
      tap.perChannel += 1;
      return new Response(JSON.stringify({ live: [], channel_id: 'x' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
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
  // PRECONDITION (2026-11-09): the strip is the live-preview plugin's surface,
  // so App renders it only while the plugin is on — exactly like the player,
  // which LivePlayerPopup has gated since 1b98e9d6. Without this the profile
  // resolves `defaultOn: false` and every arm below would be measuring the
  // absence of the surface rather than its content. The negative arm at the
  // bottom pins the other side of that gate.
  localStorage.setItem('vodrip.plugins', JSON.stringify({ 'live-preview': true }));
});
afterEach(() => {
  vi.unstubAllGlobals();
});

function channelsTabIsOpen(): boolean {
  // The Channels tab's add-channel input exists only on that tab.
  return screen.queryByPlaceholderText(/KICK \/ TWITCH \/ YOUTUBE NAME/i) !== null;
}

describe('live content on startup, before the Channels tab', () => {
  it('shows a live channel on the default view with no tab click', async () => {
    const tap = installLiveTap({ live: true });
    render(<App />);

    const strip = await screen.findByTestId('live-now-strip');
    expect(strip).toBeTruthy();
    // The channel that is live, by name, inside the strip.
    expect(within(strip).getByText('chan 0')).toBeTruthy();

    // Arm 2 of the predicate: this must not be the consequence of opening Canais.
    expect(channelsTabIsOpen()).toBe(false);
    expect(tap.batch).toBeGreaterThanOrEqual(1);
    expect(tap.perChannel).toBe(0);
  });

  it('shows the live strip on a boot in a BACKGROUND tab (headless is always hidden)', async () => {
    // Measured 2026-11-01: `document.hidden` at boot skipped the batch request
    // outright, so a page loaded in a background tab never learned anything was
    // live - the strip rendered from whatever the previous session had persisted
    // and a fresh profile rendered NOTHING. Headless Chromium (the 3 s gate) is
    // always hidden, so the gate's startup arm measured that path and reported
    // "no live surface at all" while the server was answering three live
    // channels in 13 ms. Only the steady-state cadence may stay quiet.
    const original = Object.getOwnPropertyDescriptor(Document.prototype, 'hidden');
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
    try {
      const tap = installLiveTap({ live: true });
      render(<App />);
      const strip = await screen.findByTestId('live-now-strip');
      expect(within(strip).getByText('chan 0')).toBeTruthy();
      expect(tap.batch).toBeGreaterThanOrEqual(1);
    } finally {
      Reflect.deleteProperty(document, 'hidden');
      if (original) Object.defineProperty(Document.prototype, 'hidden', original);
    }
  });

  it('paints the platform ICON (not just the platform name) on every live placement', () => {
    const channels = [
      {
        channelId: 'ch_0',
        channelName: 'chan 0',
        entries: [
          { ...LIVE_ENTRY, platform: 'twitch', viewers: 224 },
          { ...LIVE_ENTRY, platform: 'kick', viewers: 16800 },
          { ...LIVE_ENTRY, platform: 'youtube', viewers: 1200 },
        ],
      },
    ];
    const { container } = render(<LiveNowStrip channels={channels} onOpen={vi.fn()} />);
    for (const platform of ['Twitch', 'Kick', 'YouTube']) {
      expect(container.querySelector(`svg[aria-label="${platform}"]`)).toBeTruthy();
    }
    // The counts still identify the platform's audience after the text label
    // was replaced by the icon.
    expect(container.textContent).toContain('16.8K');
  });

  it('the strip is a real entry point: clicking a channel hands its live entry to onOpen', async () => {
    // Why this is asserted on the component and not through <App />: App's live
    // popup is created through a portal and needs a session before it paints, so in
    // jsdom the click changed state but produced no DOM node (measured 2026-10-26:
    // popup count stayed 0). Asserting the portal would have been a claim about the
    // harness, not about the strip. The strip's own contract - one click, one
    // (channel, entry) pair - is observable and can fail.
    const onOpen = vi.fn();
    const channels = [
      {
        channelId: 'ch_0',
        channelName: 'chan 0',
        entries: [LIVE_ENTRY],
      },
    ];
    render(<LiveNowStrip channels={channels} onOpen={onOpen} />);
    const button = screen.getByRole('button');

    fireEvent.click(button);

    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(onOpen.mock.calls[0][0].channelId).toBe('ch_0');
    expect(onOpen.mock.calls[0][1].url).toBe(LIVE_ENTRY.url);
  });

  it('does NOT pre-warm tiles on paint', async () => {
    // This asserted the opposite for an afternoon on 2026-10-27, and the build
    // that shipped it was measured and reverted: warming every tile starved the
    // click (live#1 3084 -> 26808 ms, then NO MEDIA in 30 s, while the vod arm
    // stayed at 332-644 ms), and warming exactly one tile once per load still cost
    // two runs in six (23750/8124 ms). Sixteen consecutive green runs came from the
    // backend fixes with NO strip warm at all, so the warm is gone and this test
    // pins its absence - a future "let's warm the strip" needs a measurement that
    // survives the click, not an intuition.
    const created: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(typeof input === 'string' ? input : (input as URL).href ?? input);
      if (url.includes('/api/channels/live-status')) {
        return new Response(
          JSON.stringify({ statuses: { ch_0: { channel_id: 'ch_0', live: [LIVE_ENTRY] } }, stale: 0 }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/preview/live') && (init?.method || 'GET').toUpperCase() === 'POST') {
        created.push(String((init?.body as string) || ''));
        return new Response(JSON.stringify({ session_id: 'sid0', master_url: '/api/preview/hls/sid0/master.m3u8' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<App />);
    await screen.findByTestId('live-now-strip');
    await act(async () => {
      await new Promise((r) => setTimeout(r, 120));
    });

    expect(created).toEqual([]);
  });

  it('a hovered tile pre-warms THAT tile, without opening anything', async () => {
    const onOpen = vi.fn();
    const onHover = vi.fn();
    const channels = [
      { channelId: 'ch_0', channelName: 'chan 0', entries: [LIVE_ENTRY] },
      {
        channelId: 'ch_1',
        channelName: 'chan 1',
        entries: [{ ...LIVE_ENTRY, platform: 'kick', url: 'https://kick.com/chan1' }],
      },
    ];
    render(<LiveNowStrip channels={channels} onOpen={onOpen} onHover={onHover} />);

    fireEvent.mouseEnter(screen.getAllByRole('button')[1]);

    expect(onHover).toHaveBeenCalledTimes(1);
    expect(onHover.mock.calls[0][1].url).toBe('https://kick.com/chan1');
    expect(onOpen).not.toHaveBeenCalled();
  });

  it('NEGATIVE CONTROL: no live entry means no strip at all', async () => {
    const tap = installLiveTap({ live: false });
    render(<App />);

    // Let the batch poll land and the app settle.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 80));
    });
    expect(tap.batch).toBeGreaterThanOrEqual(1);
    // If this element existed regardless of state, the positive arm would be
    // meaningless. It must be absent when nothing is live.
    expect(screen.queryByTestId('live-now-strip')).toBeNull();
  });

  it('NEGATIVE CONTROL: live-preview OFF means no strip at all', async () => {
    // The defect this pins, measured 2026-11-09 on the real app: the profile had
    // `plugin_live_preview: false` and the strip still painted three LIVE tiles.
    // Every click opened EnablePluginPrompt, so no <video> ever entered the DOM
    // (`tmp/probe_live_flag.mjs` -> `first_frame_ms null`; falsifier live arms
    // `NO MEDIA`). A tile whose click cannot produce a player is the greyed-out
    // button the plugin model forbids, so the surface must be absent instead.
    localStorage.setItem('vodrip.plugins', JSON.stringify({ 'live-preview': false }));
    const tap = installLiveTap({ live: true });
    render(<App />);

    await act(async () => {
      await new Promise((r) => setTimeout(r, 80));
    });
    // The statuses DID land — the absence below is the plugin gate, not a poll
    // that never ran (otherwise this arm would pass for the wrong reason).
    expect(tap.batch).toBeGreaterThanOrEqual(1);
    expect(screen.queryByTestId('live-now-strip')).toBeNull();
  });
});
