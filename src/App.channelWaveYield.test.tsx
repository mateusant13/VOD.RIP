/**
 * The channel wave must not touch `/api/channel/*` while the owner waits on a
 * preview.
 *
 * The defect this pins is measured on the wire (2026-11-26): a live click took
 * 26 481 ms to its first painted frame, and the app put 118 `/api/channel/videos`
 * requests in one minute on the origin. The old yield had two owners (an effect
 * on `previewOpen` and a 1 500 ms timer from `pointerdown`) and the timer won
 * while the popup was still binding, so the wave resumed 1.5 s into a 4-26 s
 * open. `lib/channelWave.ts` now owns the rate and reads the preview's OWN
 * lifecycle (`previewPriorityActive()`, opened by the create and released on the
 * first painted frame), so the hold cannot expire before the frame.
 *
 * This arm runs the real `<App />` and the real scheduler: it mounts, starts the
 * wave, fires the gesture and the create's priority claim, advances 5 s of wall
 * clock and counts wave dispatches. Zero is the requirement; the control arm
 * (same page, `waveYield: false`) proves the count is not zero for free.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render } from '@testing-library/react';
import App from './App';
import { beginPreviewPriorityWindow, releasePreviewPriority, PRIORITY_WINDOW_MS } from './lib/backgroundBudget';
import { PREVIEW_INTENT_EVENT } from './previewPlayerUtils';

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

/** Counts wave dispatches; every answer is an empty, valid payload. */
function installWaveTap() {
  const tap = { starts: 0 };
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(typeof input === 'string' ? input : (input as URL).href ?? input);
    if (url.includes('/api/channel/')) {
      tap.starts += 1;
      return new Response(JSON.stringify({ videos: [], clips: [], has_more: false, content: 'vods' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    return new Response(JSON.stringify({}), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }));
  return tap;
}

async function flush() {
  await act(async () => { await Promise.resolve(); });
}

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem('vodrip_saved_channels', JSON.stringify(CHANNELS));
  // The strip reads the plugin catalog from this key (see lib/plugins.tsx).
  localStorage.setItem('vodrip.plugins', JSON.stringify({ 'live-preview': true }));
  (window as unknown as { __VODRIP_BG_LIMITS__?: { waveYield?: boolean } }).__VODRIP_BG_LIMITS__ = { waveYield: true };
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  delete (window as unknown as { __VODRIP_BG_LIMITS__?: unknown }).__VODRIP_BG_LIMITS__;
});

/** Mount, let the wave start (20 s startup delay + slack), and return the tap. */
async function mountWithRunningWave() {
  const tap = installWaveTap();
  render(<App />);
  await flush();
  // CHANNEL_STARTUP_SYNC_DELAY_MS (src/App.tsx) is 20 000 ms.
  await act(async () => { vi.advanceTimersByTime(21_000); });
  await flush();
  return tap;
}

describe('channel wave: the hold spans the real preview lifetime', () => {
  it('dispatches nothing for 5 s after pointerdown, and resumes once the frame paints', async () => {
    vi.useFakeTimers();
    const tap = await mountWithRunningWave();
    expect(tap.starts).toBeGreaterThan(0);

    const before = tap.starts;
    // `pointerdown` fires PREVIEW_INTENT_EVENT before `click`; the click's own
    // create then claims the sockets until the player paints (the exact calls
    // `startEarlyPreviewSession` / `createPreviewSessionWithRetry` make).
    act(() => { window.dispatchEvent(new Event(PREVIEW_INTENT_EVENT)); });
    act(() => { beginPreviewPriorityWindow(PRIORITY_WINDOW_MS, { holdUntilReady: true }); });

    await act(async () => { vi.advanceTimersByTime(5_000); });
    await flush();
    expect(tap.starts).toBe(before);

    // First painted frame: `attachPreviewBufferingListeners`' onFirstFrame.
    act(() => { releasePreviewPriority(); });
    await act(async () => { vi.advanceTimersByTime(2_000); });
    await flush();
    expect(tap.starts).toBeGreaterThan(before);
  });

  it('control arm: with waveYield disabled the same 5 s does dispatch', async () => {
    vi.useFakeTimers();
    (window as unknown as { __VODRIP_BG_LIMITS__?: { waveYield?: boolean } }).__VODRIP_BG_LIMITS__ = { waveYield: false };
    const tap = await mountWithRunningWave();
    const before = tap.starts;

    act(() => { window.dispatchEvent(new Event(PREVIEW_INTENT_EVENT)); });
    act(() => { beginPreviewPriorityWindow(PRIORITY_WINDOW_MS, { holdUntilReady: true }); });
    await act(async () => { vi.advanceTimersByTime(5_000); });
    await flush();

    // ~6 starts at 750 ms spacing; the exact number is the scheduler's rate.
    expect(tap.starts).toBeGreaterThanOrEqual(before + 3);
    act(() => { releasePreviewPriority(); });
  });
});
