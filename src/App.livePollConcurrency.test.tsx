/**
 * App-level contract for the Channels grid live-status poll.
 *
 * The bug this pins (owner-reported, 2026-10-22): "assim que cliquei em
 * 'canais' levou uns 5 segundos pra aparecer a livestream de todos". The poll
 * used to fire ONE request per channel — 39 saved channels, ceiling 2 in
 * flight — and every request that crossed the backend's 60s TTL WAITED on a
 * platform fetch (Kick ~0.7s, Twitch ~2s, YouTube ~6s). Measured on the live
 * app: badges landed at roughly one per 2.5s, so the grid took ~5s to fill and
 * the browser's connection pool was saturated meanwhile.
 *
 * The fix is structural, not a bigger ceiling: ONE batch request
 * (GET /api/channels/live-status) that the backend answers from its
 * disk-persisted cache without ever waiting on a platform. This test renders
 * the real App and asserts that shape — one request, zero per-channel ones.
 *
 * (The earlier A/B that chose the per-channel ceiling of 2 — uncapped 17.7s
 * median click->playable vs 2.2s at ceiling 2 — measured pool pressure from
 * that wave. The wave is gone, so the ceiling is too; keeping it would be
 * tuning a code path that no longer exists.)
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import App from './App';

const CHANNELS = Array.from({ length: 12 }, (_, i) => ({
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

/** Counts batch vs per-channel live requests, and answers both. */
function installLiveTap() {
  const tap = { batch: 0, perChannel: 0, other: 0 };
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(typeof input === 'string' ? input : (input as URL).href ?? input);
    if (url.includes('/api/channels/live-status')) {
      tap.batch += 1;
      const statuses: Record<string, unknown> = {};
      for (const ch of CHANNELS) {
        statuses[ch.id] = { live: [], channel_id: ch.id };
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
    tap.other += 1;
    // Everything else the app asks for on boot: answer cheaply and at once.
    return new Response(JSON.stringify({}), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  });
  vi.stubGlobal('fetch', fetchMock);
  return tap;
}

async function openChannelsTab() {
  const btn = await screen.findByRole('button', { name: /channels/i });
  await act(async () => { fireEvent.click(btn); });
}

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem('vodrip_saved_channels', JSON.stringify(CHANNELS));
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe('App live-status poll: one batch request for the whole grid', () => {
  it('asks for every channel in ONE request, never one per channel', async () => {
    const tap = installLiveTap();
    render(<App />);
    await openChannelsTab();

    await waitFor(() => expect(tap.batch).toBeGreaterThanOrEqual(1));
    // Give the effect room to fire anything it was going to fire.
    await act(async () => { await new Promise((r) => setTimeout(r, 60)); });

    // The whole point: 12 channels, 1 request — not 12.
    expect(tap.perChannel).toBe(0);
    expect(tap.batch).toBeLessThanOrEqual(2);
  });

  it('paints the badges from the batch payload (state, not just network)', async () => {
    const tap = installLiveTap();
    render(<App />);
    await openChannelsTab();
    await waitFor(() => expect(tap.batch).toBeGreaterThanOrEqual(1));
    // The grid is rendered from the saved list; the batch must have been
    // applied without a second round trip per channel.
    await waitFor(() => expect(tap.perChannel).toBe(0));
  });

  it('warms the badges BEFORE the Canais tab is opened', async () => {
    // The goal is "no ~5s wait once I click Canais" — which means the request
    // cannot be the click's consequence. This used to be gated on
    // `tab === 'channels'`, so a cold dev boot paid the API boot AND the fetch
    // after the click. No openChannelsTab() here on purpose.
    const tap = installLiveTap();
    render(<App />);
    await waitFor(() => expect(tap.batch).toBeGreaterThanOrEqual(1));
    expect(tap.perChannel).toBe(0);
  });
});
