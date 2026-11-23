import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import VodHeatmap, { type HeatmapPayload } from './VodHeatmap';

/**
 * An empty heatmap must not claim the broadcast has no chat.
 *
 * MEASURED 2026-11-23 (owner's own VOD twitch/2935500902): the map rendered
 * "No chat recorded for this broadcast yet" while /api/preview/panel answered
 * `backfill: "running"` in the same second — 30 minutes of chat was queued
 * behind a starved chat lane. The route now carries the backfill status, so
 * the two sentences below must differ.
 */
const empty = (extra: Partial<HeatmapPayload> = {}): HeatmapPayload => ({
  platform: 'twitch',
  video_id: 'v1',
  bucket_sec: 10,
  total_rows: 0,
  duration_sec: 1813,
  baseline_per_min: 0,
  buckets: [],
  curve: [],
  moments: [],
  ...extra,
});

function stubFetch(payload: HeatmapPayload) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({ ok: true, json: async () => payload }) as unknown as Response),
  );
}

describe('VodHeatmap empty-state honesty', () => {
  beforeEach(() => {
    vi.useRealTimers();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('says chat is being fetched when a backfill is running', async () => {
    stubFetch(empty({ backfill: 'running', backfill_progress: 0 }));
    render(<VodHeatmap platform="twitch" videoId="v1" durationSec={1813} videoRef={undefined} onSeek={() => {}} />);
    expect(await screen.findByText(/Fetching this broadcast's chat/)).toBeTruthy();
    expect(screen.queryByText(/No chat recorded for this broadcast yet/)).toBeNull();
  });

  it('says the platform has no chat only when a backfill proved it', async () => {
    stubFetch(empty({ backfill: 'done' }));
    render(<VodHeatmap platform="twitch" videoId="v1" durationSec={1813} videoRef={undefined} onSeek={() => {}} />);
    expect(await screen.findByText(/no chat on the platform/)).toBeTruthy();
  });
});

/**
 * Inline strip (owner order 2026-11-23): the same broadcast's chat drawn along
 * the player's slider, peak-normalised, with the hover showing WHAT was being
 * said near that second. Both are the reasons the strip exists, so both are
 * asserted here against a real payload shape.
 */
describe('VodHeatmap inline strip', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const busy = (): HeatmapPayload => ({
    ...empty({ total_rows: 900, baseline_per_min: 12, backfill: 'done' }),
    curve: [5, 40, 90],
    buckets: [
      { t: 0, n: 5, u: 4 },
      { t: 10, n: 40, u: 30 },
      { t: 20, n: 90, u: 70 },
    ],
    sources: [
      { platform: 'twitch', video_id: 'v1' },
      { platform: 'kick', video_id: 'k1' },
    ],
    by_platform: { twitch: 600, kick: 300 },
  });

  it('draws bars scaled to the peak and asks for the messages under the cursor', async () => {
    const mod = await import('../hooks/useApiClient');
    const apiGet = vi.spyOn(mod, 'apiGet').mockImplementation((async (url: string) => {
      if (String(url).includes('/chat?')) {
        return { messages: [{ username: 'ze', text: 'que jogada', platform: 'kick', at_sec: 25 }] };
      }
      return busy();
    }) as never);
    const { container, rerender } = render(
      <VodHeatmap variant="inline" platform="twitch" videoId="v1" durationSec={60} hoverSec={null} height={14} />,
    );
    const strip = await waitFor(() => {
      const el = container.querySelector('[data-vod-heatmap="inline"]');
      expect(el).toBeTruthy();
      return el as HTMLElement;
    });
    const bars = [...strip.querySelectorAll('div > div')] as HTMLElement[];
    expect(bars.length).toBeGreaterThan(0);
    // Peak-normalised: the tallest bar fills the strip, the 5-count one does not.
    const heights = bars.map((b) => parseFloat(b.style.height || '0'));
    expect(Math.max(...heights)).toBeGreaterThanOrEqual(12);
    expect(Math.min(...heights)).toBeLessThan(Math.max(...heights));

    rerender(
      <VodHeatmap variant="inline" platform="twitch" videoId="v1" durationSec={60} hoverSec={25} height={14} />,
    );
    expect(await screen.findByText(/que jogada/)).toBeTruthy();
    expect(apiGet.mock.calls.some(([url]) => String(url).includes('/chat?') && String(url).includes('at=30'))).toBe(true);
  });
});
