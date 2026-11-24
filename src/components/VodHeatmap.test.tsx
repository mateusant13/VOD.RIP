import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import VodHeatmap, { type HeatmapMessage, type HeatmapPayload } from './VodHeatmap';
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
    expect(Math.min(...heights)).toBeGreaterThanOrEqual(24 * 0.12 - 0.01); // 12 % floor
    expect(Math.min(...heights)).toBeGreaterThan(1); // no flat 1 px line
    expect(heights.every((h) => h > 0)).toBe(true); // no 0 px bar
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

  it('still prints the empty line for a no-heat bucket after one 30 s query', async () => {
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
    expect(chats).toHaveLength(1);
    expect(chats[0]).toContain('window=30');
  });
});
