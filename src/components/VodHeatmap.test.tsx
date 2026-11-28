import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import VodHeatmap, {
  hoverCountForHover,
  hoverWindowCount,
  waveHeightShare,
  WAVE_FLOOR_SHARE,
  type HeatmapBucket,
  type HeatmapMessage,
  type HeatmapPayload,
  type KeptSpan,
  type MomentSpan,
  type DroppedGap,
  type DroppedReport,
  type DroppedSeed,
} from './VodHeatmap';
import * as apiClient from '../hooks/useApiClient';

/**
 * REAL payload captured 2026-11-24 from the running server on :7905:
 *   curl -s 'http://127.0.0.1:7905/api/preview/heatmap/youtube/X40Q4Ip-WNo?bucket_sec=10'
 * → total_rows 70, duration_sec 19283, baseline_per_min 0.22, curve 1 929
 * values (max 0.81 at index 110), 58 buckets with n > 0. The curve is stored
 * as exact run-length pairs [count, value] (394 runs) so the test carries the
 * whole captured shape without 1 929 repeated zeros. Zero-n buckets carry no
 * heat and cannot change a hover, so only the captured hot ones are listed.
 */
const REAL_CURVE_RUNS: [number, number][] = [
  [1, 0.5], [1, 0.38], [1, 0.25], [1, 0.12], [39, 0.0], [1, 0.12],
  [1, 0.25], [1, 0.38], [1, 0.5], [1, 0.38], [1, 0.25], [1, 0.12],
  [27, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25], [1, 0.19],
  [1, 0.12], [1, 0.06], [10, 0.0], [1, 0.06], [1, 0.12], [1, 0.19],
  [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [5, 0.0], [1, 0.06],
  [1, 0.25], [1, 0.44], [1, 0.69], [1, 0.81], [1, 0.69], [1, 0.56],
  [1, 0.31], [1, 0.12], [1, 0.06], [31, 0.0], [1, 0.12], [1, 0.25],
  [1, 0.38], [1, 0.5], [1, 0.38], [1, 0.25], [1, 0.12], [29, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12],
  [1, 0.06], [3, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [27, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [9, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12],
  [1, 0.06], [22, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [3, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [33, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.25], [3, 0.38], [1, 0.25], [1, 0.12],
  [1, 0.06], [42, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [2, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [7, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [14, 0.0],
  [1, 0.12], [1, 0.25], [1, 0.38], [1, 0.5], [1, 0.38], [1, 0.25],
  [1, 0.12], [36, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [22, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [11, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.19], [4, 0.31], [1, 0.19], [1, 0.12],
  [1, 0.06], [74, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [2, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [7, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12],
  [1, 0.06], [115, 0.0], [1, 0.19], [1, 0.38], [1, 0.56], [1, 0.75],
  [1, 0.56], [1, 0.38], [1, 0.19], [3, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [3, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [3, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [3, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12],
  [1, 0.06], [19, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [1, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [16, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12],
  [1, 0.06], [34, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [110, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [86, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12],
  [1, 0.06], [47, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [8, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [99, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.19], [4, 0.31], [1, 0.19], [1, 0.12],
  [1, 0.06], [151, 0.0], [1, 0.19], [1, 0.38], [1, 0.56], [1, 0.75],
  [1, 0.56], [1, 0.38], [1, 0.19], [76, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [11, 0.0],
  [1, 0.12], [1, 0.25], [1, 0.38], [1, 0.5], [1, 0.38], [1, 0.25],
  [1, 0.12], [61, 0.0], [1, 0.06], [1, 0.19], [1, 0.31], [2, 0.44],
  [1, 0.31], [1, 0.19], [1, 0.06], [16, 0.0], [1, 0.12], [1, 0.25],
  [1, 0.38], [1, 0.5], [1, 0.38], [1, 0.25], [1, 0.12], [2, 0.0],
  [1, 0.12], [1, 0.25], [1, 0.38], [1, 0.5], [1, 0.38], [1, 0.25],
  [1, 0.12], [102, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [84, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [9, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12],
  [1, 0.06], [18, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [1, 0.19], [1, 0.12], [1, 0.06], [17, 0.0], [1, 0.06], [1, 0.12],
  [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12], [1, 0.06], [15, 0.0],
  [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25], [1, 0.19], [1, 0.12],
  [1, 0.06], [9, 0.0], [1, 0.06], [1, 0.12], [1, 0.19], [1, 0.25],
  [2, 0.19], [1, 0.25], [1, 0.31], [2, 0.44],
];
const REAL_HOT_BUCKETS: [number, number, number][] = [
  [0, 2, 1], [460, 2, 2], [800, 1, 1], [970, 1, 1], [1090, 1, 1], [1100, 2, 1],
  [1120, 1, 1], [1500, 2, 1], [1860, 1, 1], [1960, 1, 1], [2300, 1, 1], [2460, 1, 1],
  [2750, 1, 1], [2850, 1, 1], [3250, 1, 1], [3270, 1, 1], [3760, 1, 1], [3830, 1, 1],
  [3970, 1, 1], [4180, 2, 1], [4610, 1, 1], [4900, 1, 1], [5080, 1, 1], [5110, 1, 1],
  [5920, 1, 1], [6010, 1, 1], [6150, 1, 1], [7370, 3, 1], [7470, 1, 1], [7530, 1, 1],
  [7630, 1, 1], [7730, 1, 1], [7990, 1, 1], [8070, 1, 1], [8300, 1, 1], [8710, 1, 1],
  [9880, 1, 1], [10810, 1, 1], [11350, 1, 1], [11500, 1, 1], [12560, 1, 1], [12590, 1, 1],
  [14170, 3, 1], [15000, 1, 1], [15180, 2, 1], [15860, 1, 1], [15870, 1, 1], [16100, 2, 1],
  [16190, 2, 1], [17280, 1, 1], [18190, 1, 1], [18350, 1, 1], [18600, 1, 1], [18840, 1, 1],
  [19060, 1, 1], [19220, 1, 1], [19270, 1, 1], [19280, 1, 1],
];
const realCurve = REAL_CURVE_RUNS.flatMap(([count, value]) =>
  Array.from({ length: count }, () => value),
);
const realPayload = (): HeatmapPayload => ({
  platform: 'youtube',
  video_id: 'X40Q4Ip-WNo',
  bucket_sec: 10,
  total_rows: 70,
  duration_sec: 19283,
  baseline_per_min: 0.22,
  curve: realCurve,
  buckets: REAL_HOT_BUCKETS.map(([t, n, u]) => ({ t, n, u })),
  moments: [],
  sources: [{ platform: 'youtube', video_id: 'X40Q4Ip-WNo' }],
  backfill: 'idle',
  backfill_progress: 1,
});
/** REAL row from :7905 /chat?at=1100&window=30&limit=8 (offset_sec 1096). */
const REAL_CHAT: HeatmapMessage = {
  platform: 'youtube',
  username: '@aranha182_12',
  text: 'pegou sim meu titiko',
  at_sec: 1096,
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

/** Records every empty line that React ADDS, even if a later commit removes it. */
function watchEmpty(container: HTMLElement) {
  const phrase = 'no messages right here';
  let seen = 0;
  const observer = new MutationObserver((records) => {
    for (const rec of records) {
      for (const node of rec.addedNodes) {
        if ((node.textContent || '').includes(phrase)) seen++;
      }
    }
  });
  observer.observe(container, { childList: true, subtree: true, characterData: true });
  return {
    // MO callbacks are microtasks; drain them before counting.
    count: async () => {
      await new Promise((done) => setTimeout(done, 0));
      return seen;
    },
    reset: () => { seen = 0; },
    stop: () => observer.disconnect(),
  };
}

describe('wave amplitude', () => {
  it('lifts a low bucket above the floor while keeping zero flat', () => {
    const low = waveHeightShare(3, 60);
    expect(low).toBeGreaterThan(WAVE_FLOOR_SHARE);
    expect(low).toBeGreaterThan(0);
    expect(waveHeightShare(15, 60)).toBeGreaterThan(low);
    expect(waveHeightShare(60, 60)).toBe(1);
    expect(waveHeightShare(0, 60)).toBe(0);
    expect(waveHeightShare(1, 0)).toBe(0);
  });
});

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

function stubGet(payload: HeatmapPayload, chat?: (url: string) => unknown) {
  return vi.spyOn(apiClient, 'apiGet').mockImplementation((async (url: string) => {
    if (String(url).includes('/chat?')) {
      return chat ? chat(String(url)) : { messages: [] };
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
    // The map must EXIST and be empty. The old `?? 0` fallback turned a
    // component that never rendered the strip at all into a false green.
    expect(strip).not.toBeNull();
    expect(strip!.children.length).toBe(0);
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
    // Peak-normalised AND full-height (owner, 2026-11-24 → 2026-11-26): the
    // busiest bucket paints the WHOLE strip, a quiet one stays well above the
    // 25 % floor, and the hot bucket wears the warning colour.
    const heights = bars.map((b) => parseFloat(b.style.height || '0'));
    const stripH = 14;
    expect(Math.max(...heights)).toBeCloseTo(stripH, 5);
    // 5 of 90 messages → log(6)/log(91) = 39.7 % of the strip (floor 25 %).
    expect(Math.min(...heights)).toBeGreaterThan(stripH * WAVE_FLOOR_SHARE);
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
    // The server buckets with CAST(offset/step AS INTEGER), so hover second
    // 25 belongs to bucket 20 — not the rounded bucket 30.
    expect(
      vi.mocked(apiClient.apiGet).mock.calls.some(
        ([url]) => String(url).includes('/chat?') && String(url).includes('at=20'),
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

  it('paints the REAL 1 929-point curve as host-width waves, never a flat line', async () => {
    stubGet(realPayload());
    let notify: (() => void) | null = null;
    vi.stubGlobal('ResizeObserver', class {
      constructor(cb: () => void) { notify = cb; }
      observe() {}
      unobserve() {}
      disconnect() {}
    });
    const { container } = render(
      <VodHeatmap platform="youtube" videoId="X40Q4Ip-WNo" durationSec={19283} height={14} />,
    );
    const strip = await waitFor(() => {
      const el = container.querySelector('[data-vod-heatmap="inline"]') as HTMLElement | null;
      expect(el?.firstElementChild).toBeTruthy();
      return el as HTMLElement;
    });
    const barsOf = () => [...(strip.firstElementChild?.children ?? [])] as HTMLElement[];
    // The measured popup host was 120 px while the viewport was 1 349 px.
    strip.getBoundingClientRect = () => ({ width: 120, height: 24 }) as DOMRect;
    (notify as unknown as () => void)();
    await waitFor(() => expect(barsOf().length).toBeLessThanOrEqual(120));
    const bars = barsOf();
    const n = realCurve.length;
    const per = Math.ceil(n / Math.min(n, 120)); // 17 captured points per pixel
    const expected = Math.ceil(n / per); // 114 bars, from the HOST's 120 px
    expect(n).toBe(1929);
    expect(Math.max(...realCurve)).toBeCloseTo(0.81, 5);
    expect(bars.length).toBe(expected);
    expect(bars.length).toBeLessThanOrEqual(120);
    expect(bars.length).toBeLessThan(Math.ceil(n / Math.ceil(n / 1349))); // not 965
    const heights = bars.map((b) => parseFloat(b.style.height));
    expect(strip.style.height).toBe('14px'); // prop height — the bars use the host's 24
    expect(Math.max(...heights)).toBeCloseTo(24, 5); // tallest wave = whole strip
    // Positive buckets clear the 25 % floor; buckets with NO chat are flat,
    // so an empty second can never wear a wave (new rule, 2026-11-26).
    expect(heights.filter((h) => h > 0).every((h) => h >= 24 * WAVE_FLOOR_SHARE - 0.01)).toBe(true);
    expect(heights.some((h) => h === 0)).toBe(true); // captured curve has zeros
    expect(heights.some((h) => h > 24 * WAVE_FLOOR_SHARE)).toBe(true); // shape survives
    const peak = bars[Math.floor(realCurve.indexOf(0.81) / per)];
    expect(parseFloat(peak.style.height)).toBeCloseTo(24, 5);
    expect(peak.style.background).toContain('warning'); // busiest bucket stands out
  });

  it('shows the empty line only for a resolved-empty bucket, never while loading or after rows land', async () => {
    const pending120 = deferred<{ messages: HeatmapMessage[] }>();
    const pending110 = deferred<{ messages: HeatmapMessage[] }>();
    stubGet(realPayload(), (url) => {
      if (String(url).includes('at=1200&')) return pending120.promise;
      if (String(url).includes('at=1100&')) return pending110.promise;
      return { messages: [] };
    });
    const view = (sec: number | null) => (
      <VodHeatmap
        platform="youtube"
        videoId="X40Q4Ip-WNo"
        height={14}
        hover={sec == null ? null : { x: 60, sec }}
      />
    );
    const { container, rerender } = render(view(null));
    const watched = watchEmpty(container);
    // Bucket 120 has n = 0; its rows are still in flight.
    rerender(view(1200));
    expect(await screen.findByText('loading messages…')).toBeTruthy();
    expect(container.textContent).not.toContain('no messages right here');
    expect(await watched.count()).toBe(0);
    pending120.resolve({ messages: [] });
    expect(await screen.findByText('no messages right here')).toBeTruthy();
    expect(await watched.count()).toBeGreaterThan(0); // the resolved-empty bucket earns it
    watched.reset(); // drain bucket 120's mutation before gating bucket 110
    // Move to a DIFFERENT bucket whose rows have not arrived: the previous
    // bucket's resolved-empty answer must not follow the pointer.
    rerender(view(1100));
    await waitFor(() => expect(container.textContent).not.toContain('no messages right here'));
    expect(screen.getByText('loading messages…')).toBeTruthy();
    pending110.resolve({ messages: [REAL_CHAT] });
    expect(await screen.findByText('pegou sim meu titiko')).toBeTruthy();
    expect(container.textContent).not.toContain('no messages right here');
    expect(await watched.count()).toBe(0);
    watched.stop();
  });

  it('widens the chat window once for a hot bucket instead of claiming "no messages"', async () => {
    const first = deferred<{ messages: HeatmapMessage[] }>();
    const wide = deferred<{ messages: HeatmapMessage[] }>();
    const urls: string[] = [];
    stubGet(realPayload(), (url) => {
      urls.push(String(url));
      return String(url).includes('window=120') ? wide.promise : first.promise;
    });
    // Captured bucket t = 1090 has n = 1 (heat); REAL_CHAT sits at 1096 s,
    // inside a 120 s window but outside the original 30 s one.
    const { container } = render(
      <VodHeatmap platform="youtube" videoId="X40Q4Ip-WNo" height={14} hover={{ x: 55, sec: 1090 }} />,
    );
    const watched = watchEmpty(container);
    expect(await screen.findByText('loading messages…')).toBeTruthy();
    expect(await watched.count()).toBe(0);
    first.resolve({ messages: [] });
    await waitFor(() => expect(urls.some((u) => u.includes('window=120'))).toBe(true));
    expect(container.textContent).not.toContain('no messages right here');
    expect(await watched.count()).toBe(0);
    wide.resolve({ messages: [REAL_CHAT] });
    expect(await screen.findByText('pegou sim meu titiko')).toBeTruthy();
    expect(await watched.count()).toBe(0);
    const chats = urls.filter((u) => u.includes('/chat?'));
    expect(chats).toHaveLength(2); // exactly one widened retry
    expect(chats[0]).toContain('at=1090');
    expect(chats[0]).toContain('window=30');
    expect(chats[1]).toContain('at=1090');
    expect(chats[1]).toContain('window=120');
    watched.stop();
  });

  it('prints the empty line only after BOTH the 30 s and 120 s windows are empty', async () => {
    const urls: string[] = [];
    stubGet(realPayload(), (url) => {
      urls.push(String(url));
      return { messages: [] };
    });
    render(
      <VodHeatmap platform="youtube" videoId="X40Q4Ip-WNo" height={14} hover={{ x: 60, sec: 1200 }} />,
    );
    expect(await screen.findByText('no messages right here')).toBeTruthy();
    const chats = urls.filter((u) => u.includes('/chat?'));
    expect(chats).toHaveLength(2);
    expect(chats[0]).toContain('at=1200');
    expect(chats[0]).toContain('window=30');
    expect(chats[1]).toContain('at=1200');
    expect(chats[1]).toContain('window=120');
  });

  it('shows words from the wide window even when the hovered bucket has NO heat', async () => {
    // Owner, 2026-11-26: "says 0 messages while chat is exploding". The 60 s
    // smoothing can leave the hovered bucket's curve at 0 while real rows sit
    // 30-60 s away: gating the retry on `hasHeat` printed a false empty.
    const urls: string[] = [];
    stubGet(realPayload(), (url) => {
      urls.push(String(url));
      return String(url).includes('window=120')
        ? { messages: [REAL_CHAT] }
        : { messages: [] };
    });
    const { container } = render(
      <VodHeatmap platform="youtube" videoId="X40Q4Ip-WNo" height={14} hover={{ x: 60, sec: 1200 }} />,
    );
    expect(await screen.findByText('pegou sim meu titiko')).toBeTruthy();
    expect(container.textContent).not.toContain('no messages right here');
    const chats = urls.filter((u) => u.includes('/chat?'));
    expect(chats).toHaveLength(2);
    expect(chats[0]).toContain('window=30');
    expect(chats[1]).toContain('window=120');
  });

  it('sums every bucket in the 30 s hover window, never "no messages" for a busy window', async () => {
    // REAL shape from GET /api/preview/heatmap/twitch/2929536072?bucket_sec=10
    // (200, total_rows 6021 over 1785 buckets): every `t` is a multiple of
    // bucket_sec and ZERO buckets are present too. The counts around 10 760 s
    // are the captured ones; a 30 s window at 10 762 s spans FOUR buckets.
    const step = 10;
    const busyCounts: Record<number, number> = {
      10730: 19, 10740: 25, 10750: 36, 10760: 43, 10770: 28,
      10780: 22, 10790: 19,
    };
    const buckets = Array.from({ length: 30 }, (_, i) => {
      const t = 10650 + i * step;
      return { t, n: busyCounts[t] ?? 0, u: 0 };
    });
    stubGet({
      platform: 'twitch',
      video_id: '2929536072',
      bucket_sec: step,
      total_rows: 192,
      duration_sec: 10800,
      baseline_per_min: 20.24,
      buckets,
      curve: buckets.map((b) => b.n),
      moments: [],
      backfill: 'done',
    }, () => ({ messages: [] }));
    const { container } = render(
      <VodHeatmap
        platform="twitch"
        videoId="2929536072"
        height={14}
        hover={{ x: 60, sec: 10762 }}
      />,
    );
    // [10747, 10777) intersects buckets 10740/10750/10760/10770:
    // 25 + 36 + 43 + 28 = 132 rows. A single bucket or an average over the
    // ±3-bucket neighbourhood cannot produce this number.
    expect(await screen.findByText('132 messages')).toBeTruthy();
    // Both chat queries answer empty, but the heat says otherwise: the empty
    // line is only true when the window's bucket sum is genuinely 0.
    await waitFor(() => {
      expect(
        vi.mocked(apiClient.apiGet).mock.calls.filter(([url]) => String(url).includes('/chat?')),
      ).toHaveLength(2);
    });
    expect(container.textContent).not.toContain('no messages right here');
  });
});

/**
 * HEAT-NO-COUNT (owner, 2026-11-24): *"nao e pra aparecer 'no messages here' se
 * tiver mensagem"*. The backend smooths `curve` with a 60 s triangular kernel
 * over per-bucket `n` (`archive_db.chat_heatmap`: `curve[i]` sums
 * `counts[i-3..i+3]` at 10 s buckets), so the painted wave can be raised while
 * the LOCAL 30 s window sums to 0. The popup must not contradict its own wave.
 */
describe('hover count vs the drawn wave', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('reports the widened kernel-support count when the 30 s window is empty but the wave is raised', async () => {
    const buckets: HeatmapBucket[] = [
      { t: 0, n: 0, u: 0 },
      { t: 10, n: 0, u: 0 },
      { t: 20, n: 0, u: 0 },
      { t: 30, n: 5, u: 4 },
    ];
    // curve[0] > 0 is what paints the wave at second 0 (see archive_db.py:4785-4796).
    const curve = [0.25, 0.38, 0.5, 0.38];

    // Pure: the local 30 s window at second 0 covers buckets 0 and 10 → 0 rows.
    expect(hoverWindowCount(buckets, 10, 0, 30)).toBe(0);
    // The wave is raised, so widen to the kernel's support: 60 + bucketSec = 70 s
    // centred on bucket 0 → [-30, 40) covers t = 0/10/20/30 → 5 rows.
    expect(hoverCountForHover(buckets, curve, 10, 0)).toEqual({ count: 5, windowSec: 70 });

    stubGet({
      platform: 'twitch',
      video_id: 'v1',
      bucket_sec: 10,
      total_rows: 5,
      duration_sec: 40,
      baseline_per_min: 0,
      buckets,
      curve,
      moments: [],
      backfill: 'done',
    }, () => ({ messages: [] }));
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" height={14} hover={{ x: 20, sec: 0 }} />,
    );
    expect(await screen.findByText('5 messages')).toBeTruthy();
    expect(container.textContent).not.toContain('0 messages');
  });

  it('keeps the local 30 s count and its /min window when the hovered window already has rows', async () => {
    const buckets: HeatmapBucket[] = [
      { t: 0, n: 5, u: 4 },
      { t: 10, n: 40, u: 30 },
      { t: 20, n: 90, u: 70 },
      { t: 30, n: 7, u: 6 },
    ];
    // curve[2] > 0 as well: widening is armed, so a local hit must still win.
    const curve = [5, 40, 90, 7];

    // [10, 40) intersects t = 10 / 20 / 30 (bucket spans, not starts) →
    // 40 + 90 + 7 = 137. The widened 70 s band would add t = 0 and count 142,
    // so the number itself proves the local window won.
    expect(hoverWindowCount(buckets, 10, 25, 30)).toBe(137);
    expect(hoverCountForHover(buckets, curve, 10, 25)).toEqual({ count: 137, windowSec: 30 });

    stubGet({
      platform: 'twitch',
      video_id: 'v1',
      bucket_sec: 10,
      total_rows: 142,
      duration_sec: 40,
      baseline_per_min: 60,
      buckets,
      curve,
      moments: [],
      backfill: 'done',
    }, () => ({ messages: [] }));
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" height={14} hover={{ x: 40, sec: 25 }} />,
    );
    expect(await screen.findByText('137 messages')).toBeTruthy();
    // 137 rows over the LOCAL 30 s window → 274/min, not 137 * (60/70).
    expect(container.textContent).toContain('274/min');
  });
});

/** The control panel the owner asked for: every detector span is visible, and
 *  cut/restore is reflected in the selection the host reads out of state.
 *  Payload shapes are the real `/api/preview/moments` envelope (`spans`). */
describe('moment spans on the heatmap', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('renders N spans, exports kept spans, and leaves an empty-reason span visible', async () => {
    const spans: MomentSpan[] = [
      { start_sec: 30, end_sec: 90, duration_sec: 60, score: 4.2, reasons: ['burst', 'shout'], evidence: {}, bridged: [] },
      { start_sec: 120, end_sec: 180, duration_sec: 60, score: 3.1, reasons: [], evidence: {}, bridged: [] },
      { start_sec: 240, end_sec: 320, duration_sec: 80, score: 2.7, reasons: ['rare tokens'], evidence: {}, bridged: [] },
    ];
    const heat = busy();
    vi.spyOn(apiClient, 'apiGet').mockImplementation((async (url: string) => {
      if (String(url).includes('/api/preview/moments/')) return { spans };
      if (String(url).includes('/chat?')) return { messages: [] };
      return heat;
    }) as never);
    const selections: KeptSpan[][] = [];
    const { container } = render(
      <VodHeatmap
        platform="twitch"
        videoId="v1"
        durationSec={400}
        height={14}
        onKeptSpansChange={(kept) => { selections.push(kept); }}
      />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(3));
    // The panel paints before the passive effect reports the selection; wait
    // for the callback too, not only for the DOM (extra state updates make
    // that gap visible under a CPU ceiling).
    await waitFor(() => expect(selections[selections.length - 1]?.map((s) => s.start_sec))
      .toEqual([30, 120, 240]));
    expect(selections[selections.length - 1].map((s) => s.start_sec)).toEqual([30, 120, 240]);
    // An empty reason set is a valid detector result, not a reason to hide it.
    const noReasons = container.querySelector('[data-moment-span][data-start-sec="120"]') as HTMLElement;
    expect(noReasons).toBeTruthy();
    expect(noReasons.textContent).toContain('no reasons');
    await waitFor(() => expect(container.querySelectorAll('[data-moment-marker]')).toHaveLength(3));

    (noReasons.querySelector('button[data-action="cut"]') as HTMLButtonElement).click();
    await waitFor(() => expect(selections[selections.length - 1].map((s) => s.start_sec)).toEqual([30, 240]));
    expect(noReasons.getAttribute('data-kept')).toBe('false');
    expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(3); // restorable
    expect(container.querySelectorAll('[data-moment-marker]')).toHaveLength(2);

    (noReasons.querySelector('button[data-action="restore"]') as HTMLButtonElement).click();
    await waitFor(() => expect(selections[selections.length - 1].map((s) => s.start_sec)).toEqual([30, 120, 240]));
    expect(vi.mocked(apiClient.apiGet).mock.calls.some(
      ([url]) => String(url).includes('/api/preview/moments/twitch/v1'),
    )).toBe(true);
  });

  it('renders the detector title and a chevron only where a span continues', async () => {
    const spans: MomentSpan[] = [
      { start_sec: 30, end_sec: 90, duration_sec: 60, score: 4.2, reasons: ['burst'],
        title: '0:30 baleia', continuity: 1, continues: true },
      { start_sec: 120, end_sec: 180, duration_sec: 60, score: 3.1, reasons: ['caps'],
        title: '2:00 girafa', continuity: 0, continues: false },
      { start_sec: 240, end_sec: 320, duration_sec: 80, score: 2.7, reasons: ['fear'],
        title: '4:00 meteoro', continuity: 0, continues: false },
    ];
    vi.spyOn(apiClient, 'apiGet').mockImplementation((async (url: string) => {
      if (String(url).includes('/api/preview/moments/')) return { spans };
      if (String(url).includes('/chat?')) return { messages: [] };
      return busy();
    }) as never);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(3));
    const rows = [...container.querySelectorAll('[data-moment-span]')];
    expect(rows[0].querySelector('[data-moment-title]')?.textContent).toBe('0:30 baleia');
    expect(rows[2].querySelector('[data-moment-title]')?.textContent).toBe('4:00 meteoro');
    expect(rows[0].querySelector('[data-moment-chevron]')).toBeTruthy();
    expect(rows[1].querySelector('[data-moment-chevron]')).toBeNull();
    expect(rows[2].querySelector('[data-moment-chevron]')).toBeNull();
    // The marker's native tooltip carries the same title as the panel row.
    await waitFor(() => expect(container.querySelectorAll('[data-moment-marker]')).toHaveLength(3));
    expect(container.querySelector('[data-moment-marker]')?.getAttribute('title')).toBe('0:30 baleia');
  });
  /** A host that consumes the selection must be present: the panel alone
   *  cannot decide "act later". Payload shape is the real moments envelope. */
  const stubMoments = (spans: MomentSpan[]) => vi.spyOn(apiClient, 'apiGet').mockImplementation((async (url: string) => {
    if (String(url).includes('/api/preview/moments/')) return { spans };
    if (String(url).includes('/chat?')) return { messages: [] };
    return busy();
  }) as never);

  it('offers an export of the kept count once a span is cut', async () => {
    stubMoments([
      { start_sec: 30, end_sec: 90, duration_sec: 60, score: 4.2, reasons: ['burst'] },
      { start_sec: 120, end_sec: 180, duration_sec: 60, score: 3.1, reasons: ['caps'] },
      { start_sec: 240, end_sec: 320, duration_sec: 80, score: 2.7, reasons: ['fear'] },
    ]);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14}
        onKeptSpansChange={() => {}} />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(3));
    const button = () => container.querySelector('[data-action="export"]') as HTMLButtonElement | null;
    await waitFor(() => expect(button()?.textContent).toBe('exportar seleção (3)'));
    const second = container.querySelector('[data-moment-span][data-start-sec="120"]') as HTMLElement;
    (second.querySelector('button[data-action="cut"]') as HTMLButtonElement).click();
    await waitFor(() => expect(button()?.textContent).toBe('exportar seleção (2)'));
    expect(second.getAttribute('data-kept')).toBe('false');
  });

  it('offers no export when every span is cut', async () => {
    stubMoments([
      { start_sec: 30, end_sec: 90, duration_sec: 60, score: 4.2, reasons: ['burst'] },
      { start_sec: 120, end_sec: 180, duration_sec: 60, score: 3.1, reasons: ['caps'] },
    ]);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14}
        onKeptSpansChange={() => {}} />,
    );
    await waitFor(() => expect(container.querySelector('[data-action="export"]')).toBeTruthy());
    const rows = [...container.querySelectorAll('[data-moment-span]')] as HTMLElement[];
    for (const row of rows) {
      (row.querySelector('button[data-action="cut"]') as HTMLButtonElement).click();
    }
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span][data-kept="false"]')).toHaveLength(2));
    expect(container.querySelector('[data-action="export"]')).toBeNull();
  });

  it('downloads the current selection as JSON through a one-shot object URL', async () => {
    stubMoments([
      { start_sec: 30, end_sec: 90, duration_sec: 60, score: 4.2, reasons: ['burst'] },
      { start_sec: 120, end_sec: 180, duration_sec: 60, score: 3.1, reasons: ['caps'] },
    ]);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14}
        onKeptSpansChange={() => {}} />,
    );
    await waitFor(() => expect(container.querySelector('[data-action="export"]')).toBeTruthy());
    const second = container.querySelector('[data-moment-span][data-start-sec="120"]') as HTMLElement;
    (second.querySelector('button[data-action="cut"]') as HTMLButtonElement).click();
    await waitFor(() => expect(container.querySelector('[data-action="export"]')?.textContent)
      .toBe('exportar seleção (1)'));

    const created = vi.fn((_blob: Blob) => 'blob:moments-selecao');
    const revoked = vi.fn((_url: string) => {});
    const NativeURL = URL;
    const StubURL = Object.assign(class extends NativeURL {}, {
      createObjectURL: created,
      revokeObjectURL: revoked,
    });
    vi.stubGlobal('URL', StubURL);
    let downloadName = '';
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(function (this: HTMLAnchorElement) { downloadName = this.download; });

    (container.querySelector('[data-action="export"]') as HTMLButtonElement).click();

    expect(created).toHaveBeenCalledTimes(1);
    // The revoke is deferred one second ON PURPOSE (a same-tick revoke cancels
    // the download in real Chrome), so the arm waits instead of racing it.
    await waitFor(() => expect(revoked).toHaveBeenCalledTimes(1), { timeout: 3000 });
    expect(revoked).toHaveBeenCalledWith('blob:moments-selecao');
    expect(anchorClick).toHaveBeenCalledTimes(1);
    expect(downloadName).toBe('moments-v1-selecao.json');
    const payload = JSON.parse(await (created.mock.calls[0][0] as Blob).text());
    expect(payload.video_id).toBe('v1');
    expect(payload.platform).toBe('twitch');
    expect(payload.total_sec).toBe(400);
    expect(payload.generated_at).toBeTruthy();
    expect(payload.spans).toHaveLength(1);
    expect(payload.spans[0].start_sec).toBe(30);
  });
});

/** The `/dropped` envelope, reproduced from the payload contract. Its numbers
 *  are deliberately unlike the heatmap's so a test cannot pass on the wrong
 *  response object. */
const droppedGap = (i: number, ratio: number, why: string): DroppedGap => ({
  start_sec: 60 + i * 60,
  end_sec: 120 + i * 60,
  why,
  score_vs_seed_floor: ratio,
  growth_vs_end_floor: 0.1,
  reasons: [],
  evidence: {
    messages: [],
    distinctive_tokens: [`a${i}`, `b${i}`, `c${i}`, `d${i}`],
    rare_token_counts: {},
  },
});

const droppedReport = (overrides: Partial<DroppedReport> = {}): DroppedReport => ({
  platform: 'twitch',
  video_id: 'v1',
  duration_sec: 400,
  counts: { messages: 90, transcripts: 2, audio_events: 1, clips: 0 },
  kept: [],
  refused_seeds: [],
  gaps: [],
  thresholds: { seed_floor: 1, end_floor: 0.5 },
  summary: {
    bins: 8, kept_spans: 2, refused_seeds: 0, gap_regions: 0,
    covered_sec: 320, dropped_sec: 742, covered_pct: 61.5,
  },
  ...overrides,
});

const refusedSeed = (decision: string): DroppedSeed => ({
  start_sec: 30,
  end_sec: 90,
  decision,
  reasons: [],
  score_vs_seed_floor: 0.1,
  evidence: {},
});

const droppedSpans: MomentSpan[] = [
  { start_sec: 30, end_sec: 90, duration_sec: 60, score: 4.2, reasons: ['burst'] },
  { start_sec: 120, end_sec: 180, duration_sec: 60, score: 3.1, reasons: ['caps'] },
];

/** `report: null` means the dropped request fails, without touching the
 *  moments request — the two arms must stay independent. */
function stubDropped(report: DroppedReport | null) {
  return vi.spyOn(apiClient, 'apiGet').mockImplementation((async (url: string) => {
    const path = String(url);
    if (path.includes('/dropped')) {
      if (!report) throw new Error('dropped report unavailable');
      return report;
    }
    if (path.includes('/api/preview/moments/')) return { spans: droppedSpans };
    if (path.includes('/chat?')) return { messages: [] };
    return busy();
  }) as never);
}

describe('deixado de fora report', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('renders the closest gaps first with why, ratio and tokens, capped at 8', async () => {
    // Deliberately NOT sorted by the server shape: the panel must show the
    // highest ratios first even when the response order is scrambled.
    const ratios = [0.31, 0.97, 0.62, 0.45, 0.88, 0.2, 0.55, 0.4, 0.1];
    stubDropped(droppedReport({ gaps: ratios.map((r, i) => droppedGap(i, r, `why ${i}`)) }));
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-dropped-gap]')).toHaveLength(8));
    const rows = [...container.querySelectorAll('[data-dropped-gap]')];
    // 0.97, 0.88, 0.62, 0.55, 0.45, 0.40, 0.31, 0.20
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringContaining('why 1'),
      expect.stringContaining('why 4'),
      expect.stringContaining('why 2'),
      expect.stringContaining('why 6'),
      expect.stringContaining('why 3'),
      expect.stringContaining('why 7'),
      expect.stringContaining('why 0'),
      expect.stringContaining('why 5'),
    ]);
    const top = rows[0].textContent ?? '';
    expect(top).toContain('2:00–3:00');
    expect(top).toContain('why 1');
    expect(top).toContain('0.97× do piso');
    expect(top).toContain('a1, b1, c1'); // first 3 distinctive tokens only
    expect(top).not.toContain('d1');
    expect(container.querySelector('[data-dropped-overflow]')?.textContent).toBe('+1');
    const summary = container.querySelector('[data-dropped-summary]')?.textContent ?? '';
    expect(summary).toContain('62% coberto');
    expect(summary).toContain('742 s deixado de fora');
  });

  it('keeps the kept spans visible when the dropped request fails', async () => {
    stubDropped(null);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(2));
    expect(container.querySelector('[data-dropped-unavailable]')?.textContent)
      .toBe('deixado de fora: indisponível');
    expect(container.querySelector('[data-moment-panel]')).toBeTruthy();
    expect(container.querySelectorAll('[data-moment-marker]')).toHaveLength(2);
    expect(container.querySelector('[data-dropped-summary]')).toBeNull();
  });

  it('groups refused seeds by decision with counts', async () => {
    const refused_seeds = [
      ...Array.from({ length: 12 }, () => refusedSeed('filler')),
      ...Array.from({ length: 3 }, () => refusedSeed('shorter than min_span_sec')),
      refusedSeed('low score'),
    ];
    stubDropped(droppedReport({ refused_seeds }));
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-dropped-refused]')).toHaveLength(3));
    expect([...container.querySelectorAll('[data-dropped-refused]')].map((n) => n.textContent))
      .toEqual(['filler: 12', 'shorter than min_span_sec: 3', 'low score: 1']);
  });
});

/** Long-range arcs: hour 1 and hour 7 carrying the same thread must be ONE
 *  visible thing, and cutting it must be one click. Measured 2026-11-27: the
 *  routes returned 11 events for the cellbit broadcast and the panel rendered
 *  none of them, so the arc existed only in JSON. */
describe('long-range arcs', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const spans: MomentSpan[] = [
    { start_sec: 60, end_sec: 120, duration_sec: 60, score: 4.0, reasons: ['burst'], evidence: {}, bridged: [] },
    { start_sec: 3700, end_sec: 3760, duration_sec: 60, score: 3.5, reasons: ['caps'], evidence: {}, bridged: [] },
    { start_sec: 7400, end_sec: 7460, duration_sec: 60, score: 3.0, reasons: ['caps'], evidence: {}, bridged: [] },
  ];
  const events = [
    { event_id: 1, start_sec: 60, end_sec: 120, theme: 'burst', reasons: ['burst'], spans: [1] },
    { event_id: 2, start_sec: 3700, end_sec: 7460, theme: 'caps', reasons: ['caps'], spans: [2, 3] },
  ];

  const renderArcs = () => {
    const heat = busy();
    vi.spyOn(apiClient, 'apiGet').mockImplementation((async (url: string) => {
      if (String(url).includes('/api/preview/moments/')) return { spans, events };
      if (String(url).includes('/chat?')) return { messages: [] };
      return heat;
    }) as never);
    const selections: KeptSpan[][] = [];
    const utils = render(
      <VodHeatmap
        platform="twitch"
        videoId="v9"
        durationSec={8000}
        height={14}
        onKeptSpansChange={(kept) => { selections.push(kept); }}
      />,
    );
    return { ...utils, selections };
  };

  it('draws one band and one chip per arc, labelled by its theme', async () => {
    const { container } = renderArcs();
    await waitFor(() => expect(container.querySelectorAll('[data-event-band]')).toHaveLength(2));
    expect(container.querySelectorAll('[data-event-chip]')).toHaveLength(2);
    const chip = container.querySelector('[data-event-chip="2"]') as HTMLElement;
    expect(chip.textContent).toContain('caps');
    // The band spans hour 1 to hour 2 of an 8000 s broadcast, not a sliver.
    const band = container.querySelector('[data-event-band="2"]') as HTMLElement;
    const widthPct = parseFloat(band.style.width);
    expect(widthPct).toBeGreaterThan(40);
  });

  it('cuts an arc in one click and restores it in one more', async () => {
    const { container, selections } = renderArcs();
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(3));
    await waitFor(() => expect(selections[selections.length - 1]?.map((s) => s.start_sec)).toEqual([60, 3700, 7400]));
    (container.querySelector('[data-event-chip="2"]') as HTMLButtonElement).click();
    await waitFor(() => expect(selections[selections.length - 1].map((s) => s.start_sec)).toEqual([60]));
    expect(container.querySelector('[data-event-chip="2"]')?.getAttribute('data-event-kept')).toBe('false');
    (container.querySelector('[data-event-chip="2"]') as HTMLButtonElement).click();
    await waitFor(() => expect(selections[selections.length - 1].map((s) => s.start_sec)).toEqual([60, 3700, 7400]));
  });
});

/**
 * Per-span verdicts — the owner's own label on a kept moment, the signal the
 * tuning loop learns from. Contract (built in parallel): POST
 * /api/preview/moments/{platform}/{video_id}/verdict with
 * {start_sec, end_sec, verdict: 'keep'|'reject'|'unset'}, and GET gains
 * `verdicts: [{start_sec, end_sec, verdict, note}]`.
 *
 * The arm that matters is the FAILURE one: a verdict the server did not store
 * must read `não salvo`, because a label the tuning loop never received is
 * worse than none — it teaches the loop from a write that did not happen.
 */
describe('per-span verdicts', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const verdictSpans: MomentSpan[] = [
    { start_sec: 30, end_sec: 90, duration_sec: 60, score: 4.2, reasons: ['burst'], evidence: {}, bridged: [] },
    { start_sec: 120, end_sec: 180, duration_sec: 60, score: 3.1, reasons: ['caps'], evidence: {}, bridged: [] },
  ];

  const stubVerdictGet = (verdicts: { start_sec: number; end_sec: number; verdict: string }[] = []) =>
    vi.spyOn(apiClient, 'apiGet').mockImplementation((async (url: string) => {
      const path = String(url);
      if (path.includes('/api/preview/moments/')) return { spans: verdictSpans, verdicts };
      if (path.includes('/chat?')) return { messages: [] };
      return busy();
    }) as never);

  const row = (container: HTMLElement, start: number) =>
    container.querySelector(`[data-moment-span][data-start-sec="${start}"]`) as HTMLElement;

  it('POSTs {start_sec, end_sec, verdict:reject} for the clicked span and marks it', async () => {
    stubVerdictGet();
    const post = vi.spyOn(apiClient, 'apiPost').mockImplementation((async () => ({})) as never);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(2));
    (row(container, 30).querySelector('button[data-verdict-action="reject"]') as HTMLButtonElement).click();
    // Named explicitly: the red proof for this arm is a missing POST, and the
    // failure has to say WHICH request never left.
    await waitFor(() => expect(post).toHaveBeenCalledWith(
      '/api/preview/moments/twitch/v1/verdict',
      { start_sec: 30, end_sec: 90, verdict: 'reject' },
    ));
    expect(post.mock.calls).toHaveLength(1);
    expect(post.mock.calls[0][0]).toBe('/api/preview/moments/twitch/v1/verdict');
    expect(post.mock.calls[0][1]).toEqual({ start_sec: 30, end_sec: 90, verdict: 'reject' });
    await waitFor(() => expect(row(container, 30).getAttribute('data-verdict')).toBe('reject'));
    expect(row(container, 30).getAttribute('data-verdict-saved')).toBe('true');
    // The untouched sibling carries no verdict attribute at all.
    expect(row(container, 120).getAttribute('data-verdict')).toBeNull();
  });

  it('POSTs unset on the second click and drops the attribute', async () => {
    stubVerdictGet();
    const post = vi.spyOn(apiClient, 'apiPost').mockImplementation((async () => ({})) as never);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(2));
    (row(container, 30).querySelector('button[data-verdict-action="reject"]') as HTMLButtonElement).click();
    await waitFor(() => expect(row(container, 30).getAttribute('data-verdict')).toBe('reject'));
    (row(container, 30).querySelector('button[data-verdict-action="reject"]') as HTMLButtonElement).click();
    await waitFor(() => expect(post.mock.calls).toHaveLength(2));
    expect(post.mock.calls[1][1]).toEqual({ start_sec: 30, end_sec: 90, verdict: 'unset' });
    await waitFor(() => expect(row(container, 30).getAttribute('data-verdict')).toBeNull());
    expect(row(container, 30).getAttribute('data-verdict-saved')).toBeNull();
  });

  it('labels a failed POST não salvo instead of showing the verdict as stored', async () => {
    stubVerdictGet();
    const post = vi.spyOn(apiClient, 'apiPost')
      .mockImplementation((async () => { throw new Error('route unavailable'); }) as never);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(2));
    (row(container, 30).querySelector('button[data-verdict-action="reject"]') as HTMLButtonElement).click();
    await waitFor(() => expect(post.mock.calls).toHaveLength(1));
    await waitFor(() => expect(row(container, 30).getAttribute('data-verdict-saved')).toBe('false'));
    expect(row(container, 30).getAttribute('data-verdict')).toBe('reject');
    expect(row(container, 30).querySelector('[data-verdict-unsaved]')?.textContent)
      .toBe('descartado (não salvo)');
    expect(container.querySelector('[data-verdict-unsaved-count]')?.textContent).toBe('1 não salvo');
  });

  it('renders the reject count next to the export control', async () => {
    stubVerdictGet();
    vi.spyOn(apiClient, 'apiPost').mockImplementation((async () => ({})) as never);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(2));
    expect(container.querySelector('[data-verdict-count]')?.textContent).toBe('descartados 0');
    (row(container, 30).querySelector('button[data-verdict-action="reject"]') as HTMLButtonElement).click();
    await waitFor(() => expect(container.querySelector('[data-verdict-count]')?.textContent)
      .toBe('descartados 1'));
    (row(container, 120).querySelector('button[data-verdict-action="reject"]') as HTMLButtonElement).click();
    await waitFor(() => expect(container.querySelector('[data-verdict-count]')?.textContent)
      .toBe('descartados 2'));
    // `keep` is not a rejection and must not inflate the count.
    (row(container, 120).querySelector('button[data-verdict-action="keep"]') as HTMLButtonElement).click();
    await waitFor(() => expect(row(container, 120).getAttribute('data-verdict')).toBe('keep'));
    expect(container.querySelector('[data-verdict-count]')?.textContent).toBe('descartados 1');
  });

  it('hydrates stored verdicts from the GET payload', async () => {
    stubVerdictGet([{ start_sec: 120, end_sec: 180, verdict: 'reject' }]);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(row(container, 120)?.getAttribute('data-verdict')).toBe('reject'));
    expect(row(container, 120).getAttribute('data-verdict-saved')).toBe('true');
    expect(container.querySelector('[data-verdict-count]')?.textContent).toBe('descartados 1');
  });

  it('keeps a pending removal visible until the server answers', async () => {
    // The served gate waits on the row's attribute to know the DELETE landed.
    // If the row reads unlabelled the instant the owner clicks, "the delete
    // landed" and "the delete is queued" are the same screen (measured on the
    // live archive, 2026-11-27: the gate then read the route and saw the row).
    stubVerdictGet([{ start_sec: 30, end_sec: 90, verdict: 'reject' }]);
    let release!: () => void;
    const gate = new Promise<void>((r) => { release = r; });
    const post = vi.spyOn(apiClient, 'apiPost').mockImplementation((async () => {
      await gate;
      return {};
    }) as never);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(row(container, 30).getAttribute('data-verdict')).toBe('reject'));
    (row(container, 30).querySelector('button[data-verdict-action="reject"]') as HTMLButtonElement).click();
    await waitFor(() => expect(row(container, 30).getAttribute('data-verdict')).toBe('unset'));
    expect(row(container, 30).getAttribute('data-verdict-saved')).toBe('false');
    // The count stops reading a discard the moment the owner drops it, while
    // the removal itself is still `não salvo`.
    expect(container.querySelector('[data-verdict-count]')?.textContent).toBe('descartados 0');
    expect(container.querySelector('[data-verdict-unsaved-count]')?.textContent).toBe('1 não salvo');
    release();
    await waitFor(() => expect(row(container, 30).getAttribute('data-verdict')).toBeNull());
    expect(post).toHaveBeenCalledWith('/api/preview/moments/twitch/v1/verdict', {
      start_sec: 30, end_sec: 90, verdict: 'unset',
    });
  });

  it('prints the detector stage when the route is degraded instead of an empty panel', async () => {
    // A detector that raised is NOT a broadcast with no moments; the route
    // tags it (`detail.degraded`) and the panel must say so.
    vi.spyOn(apiClient, 'apiGet').mockImplementation((async (path: string) => {
      if (String(path).includes('/dropped')) return { summary: {} } as never;
      const err = new Error('detector failed') as Error & { detail?: unknown };
      err.detail = { degraded: { stage: 'detection', reason: 'bad chat row at 12' } };
      throw err;
    }) as never);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => {
      expect(container.querySelector('[data-moments-degraded]')?.textContent)
        .toContain('detection');
    });
    expect(container.querySelector('[data-moments-degraded]')?.textContent)
      .toContain('bad chat row at 12');
    expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(0);
  });

  it('names the stage on the dropped report too, not just indisponível', async () => {
    // Same 500 body, second consumer. The kept route SUCCEEDS here on purpose:
    // the dropped section lives inside the panel, which only mounts with spans,
    // so this is the reachable shape (kept spans fine, report degraded).
    vi.spyOn(apiClient, 'apiGet').mockImplementation((async (url: string) => {
      const path = String(url);
      if (path.includes('/dropped')) {
        const err = new Error('dropped report failed') as Error & { detail?: unknown };
        err.detail = { degraded: { stage: 'merge', reason: 'overlapping seed windows' } };
        throw err;
      }
      if (path.includes('/api/preview/moments/')) return { spans: verdictSpans, verdicts: [] };
      if (path.includes('/chat?')) return { messages: [] };
      return busy();
    }) as never);
    const { container } = render(
      <VodHeatmap platform="twitch" videoId="v1" durationSec={400} height={14} />,
    );
    await waitFor(() => expect(container.querySelectorAll('[data-moment-span]')).toHaveLength(2));
    await waitFor(() => {
      expect(container.querySelector('[data-dropped-unavailable]')?.textContent)
        .toContain('merge');
    });
    const text = container.querySelector('[data-dropped-unavailable]')?.textContent ?? '';
    expect(text).toContain('overlapping seed windows');
    expect(text).not.toBe('deixado de fora: indisponível');
  });
});

