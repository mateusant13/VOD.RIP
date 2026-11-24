import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import VodHeatmap, { type HeatmapPayload } from './VodHeatmap';
import * as apiClient from '../hooks/useApiClient';

/**
 * ONE surface (owner order 2026-11-24): the chat heat is drawn on the player's
 * own slider and the messages under the cursor ride in a popup that follows
 * the pointer. There is no separate window and no HEATMAP button any more, so
 * an empty payload renders nothing at all instead of advertising itself.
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

const busy = (extra: Partial<HeatmapPayload> = {}): HeatmapPayload => ({
  ...empty({ total_rows: 900, baseline_per_min: 12, backfill: 'done' }),
  ...extra,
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

function stubGet(payload: HeatmapPayload, chat?: () => unknown) {
  return vi.spyOn(apiClient, 'apiGet').mockImplementation((async (url: string) => {
    if (String(url).includes('/chat?')) {
      return chat ? chat() : { messages: [] };
    }
    return payload;
  }) as never);
}

describe('VodHeatmap on the slider', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('paints no bars for a broadcast with no chat rows', async () => {
    stubGet(empty());
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={1813} onSeek={() => {}} />,
    );
    await new Promise((r) => setTimeout(r, 0));
    // The container is the WIDTH PROBE and stays mounted; the map inside it
    // must stay empty, so a slider is never decorated with an empty frame.
    const strip = container.querySelector('[data-vod-heatmap="inline"]');
    expect(strip?.children.length ?? 0).toBe(0);
  });

  it('draws bars scaled to the peak and puts the hovered messages in a logo row', async () => {
    stubGet(busy(), () => ({
      messages: [{ username: 'ze', text: 'que jogada', platform: 'kick', at_sec: 25 }],
    }));
    const { container, rerender } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={60} hover={null} height={14} />,
    );
    const strip = await waitFor(() => {
      const el = container.querySelector('[data-vod-heatmap="inline"]');
      expect(el).toBeTruthy();
      return el as HTMLElement;
    });
    // Only the painted bars: `div > div` also catches the flex wrapper, whose
    // inline height is empty (it matched as 0 and made the quiet-bar floor
    // unassertable).
    const bars = ([...strip.querySelectorAll('div > div')] as HTMLElement[])
      .filter((el) => el.style.height !== '');
    expect(bars.length).toBeGreaterThan(0);
    // Peak-normalised AND full-height (owner, 2026-11-24: *"as waves tem que
    // ser bem faceis de ver/spottar ou serem grandes... como e por total ou
    // porcentagem, mesmo que a QUANTIDADE de chat seja baixa"*): the busiest
    // bucket paints the WHOLE strip, a quiet one still keeps an eighth of it,
    // and the hot bucket wears the warning colour so it spots at a glance.
    const heights = bars.map((b) => parseFloat(b.style.height || '0'));
    const stripH = 14;
    expect(Math.max(...heights)).toBeCloseTo(stripH, 5);
    // 5 of 90 messages → 5.5 % share, floored at 12 % = 1.68 px (was 1 px flat).
    expect(Math.min(...heights)).toBeGreaterThanOrEqual(stripH * 0.12 - 0.01);
    expect(Math.min(...heights)).toBeGreaterThan(1);
    const peakBar = bars[heights.indexOf(Math.max(...heights))];
    expect(peakBar.style.background).toContain('warning');

    rerender(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={60} hover={{ x: 120, sec: 25 }} height={14} />,
    );
    expect(await screen.findByText(/que jogada/)).toBeTruthy();
    // OWNER ORDER 2026-11-24: the row must carry the platform LOGO — the old
    // one printed the word "Twitch". The icon names itself for assistive tech.
    const popup = container.querySelector('[data-heatmap-popup]') as HTMLElement;
    expect(popup.querySelector('svg[aria-label="Kick"]')).toBeTruthy();
    expect(popup.textContent || '').not.toMatch(/twitch|kick|youtube/i);
    expect(
      (apiClient.apiGet as unknown as { mock: { calls: [string][] } }).mock.calls.some(
        ([url]) => String(url).includes('/chat?') && String(url).includes('at=30'),
      ),
    ).toBe(true);
  });

  it('never asks for more bars than the strip has pixels', async () => {
    // MEASURED 2026-11-24 on the explore popup: the host row was 114 px while
    // the viewport was 1 349, so a viewport-based downsample produced 182 bars
    // in 114 px, every one measured 0 px wide and the waves never painted.
    stubGet(busy({ curve: Array.from({ length: 1820 }, (_, i) => i % 97) }));
    let observed: (() => void) | null = null;
    vi.stubGlobal('ResizeObserver', class {
      constructor(cb: () => void) { observed = cb; }
      observe() {}
      unobserve() {}
      disconnect() {}
    });
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={1813} height={14} />,
    );
    const strip = await waitFor(() => {
      const el = container.querySelector('[data-vod-heatmap="inline"]');
      expect(el).toBeTruthy();
      return el as HTMLElement;
    });
    // The probe reports a 120 px host; each bar owns at least one pixel.
    strip.getBoundingClientRect = () => ({ width: 120, height: 14 }) as DOMRect;
    (observed as unknown as () => void)();
    await waitFor(() => {
      const bars = strip.firstElementChild ? [...strip.firstElementChild.children] : [];
      expect(bars.length).toBeGreaterThan(0);
      expect(bars.length).toBeLessThanOrEqual(120);
    });
  });
});
