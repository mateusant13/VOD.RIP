/**
 * A preview POPUP must never spend the origin's sockets on captions.
 *
 * MEASURED 2026-11-22 12:10-12:19 (state/preview-timing.jsonl, explore surface,
 * five popups open at once):
 *   kick   open→playable=11864ms  trace=+4550ms http [404 .../subtitles/kick/clip_...]
 *   kick   open→playable= 7796ms  trace=+ 40ms fetch_fail [AbortError after 41552ms
 *                                 try=0 /api/preview/subtitles/kick/a0359377-...]
 *   twitch open→playable= 6167ms  trace=+ 401ms buffering_clear ... +5437ms
 *                                 buffering_clear [after=2214ms waits=3]
 * The popups stay open for the whole sweep, so `subsAbort.abort()` in the effect
 * cleanup never runs and ONE caption decode kept a socket for 41.5 s. Five
 * popups = five sockets of the origin's six, while the media range request that
 * decides "first playable" queues behind them.
 *
 * The panel payload already shares `_panelLane`. The subtitles fetch did NOT:
 * it called `apiGet` directly, on every popup, at once. Captions are a NICE-TO-
 * HAVE; the video is the thing the owner clicked. One caption socket, ever.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, waitFor } from '@testing-library/react';
import { PreviewChatPanel, __setSubsLaneForTests } from './PreviewChatPanel';
import { createConcurrencyLane } from '../lib/backgroundBudget';

/** Counts how many caption decodes the REAL lane allows to overlap. */
function overlapLane() {
  const lane = createConcurrencyLane(1);
  let live = 0;
  let peak = 0;
  const wrapped = {
    limit: lane.limit,
    inFlight: () => live,
    peakInFlight: () => peak,
    resetPeak: () => { peak = live; },
    run: <T,>(task: () => Promise<T>): Promise<T> =>
      lane.run(async () => {
        live += 1;
        peak = Math.max(peak, live);
        try { return await task(); } finally { live -= 1; }
      }),
  };
  return { lane: wrapped, peak: () => peak };
}

describe('preview captions are rationed to one socket', () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockClear();
    vi.stubGlobal('fetch', fetchMock);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('the subtitles request is routed through the captions lane', async () => {
    const seen: string[] = [];
    const lane: any = {
      limit: 1,
      inFlight: () => 0,
      peakInFlight: () => 1,
      resetPeak: () => {},
      run: <T,>(task: () => Promise<T>): Promise<T> => {
        seen.push('ran');
        return task();
      },
    };
    __setSubsLaneForTests(lane);
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ has_subtitles: false, rows: [] }),
    });

    render(
      <PreviewChatPanel
        platform="kick"
        videoId="clip_abc"
        currentTime={0}
        channel="someone"
        defaultOpen
      />,
    );

    await waitFor(() => expect(seen.length).toBeGreaterThan(0), { timeout: 4000 });
    expect(
      fetchMock.mock.calls.some((c) => String(c[0]).includes('/api/preview/subtitles/')),
      'the caption fetch must have gone out',
    ).toBe(true);
  });

  it('five open popups never overlap two caption decodes', async () => {
    const gate = overlapLane();
    __setSubsLaneForTests(gate.lane);
    let open = 0;
    // Each caption answers only after the test releases it, so an overlapped
    // pair is observable instead of racing to completion.
    const pending: Array<() => void> = [];
    const ok = (body: unknown) => ({ ok: true, json: async () => body });
    fetchMock.mockImplementation((url: unknown) => {
      // The PANEL payload must land, or the caption gate never opens.
      if (!String(url).includes('/api/preview/subtitles/')) {
        return Promise.resolve(ok({ has_transcript: false, has_chat: false, chat: [], transcript: [], events: [] }));
      }
      return new Promise((resolve) => {
        open += 1;
        pending.push(() => {
          open -= 1;
          resolve(ok({ has_subtitles: false, rows: [] }));
        });
      });
    });

    const popups = [0, 1, 2, 3, 4].map((i) => (
      <PreviewChatPanel
        key={i}
        platform="kick"
        videoId={`clip_${i}`}
        currentTime={0}
        channel={`ch${i}`}
        defaultOpen
      />
    ));
    render(<>{popups}</>);

    const subsCalls = () =>
      fetchMock.mock.calls.filter((c) => String(c[0]).includes('/api/preview/subtitles/')).length;
    await waitFor(() => expect(subsCalls()).toBeGreaterThan(0), { timeout: 8000 });
    // The gate is per-popup and the lane is shared: exactly one may be live.
    await waitFor(() => expect(subsCalls()).toBe(1), { timeout: 4000 });
    // Give the other four every chance to jump the queue.
    await new Promise((r) => setTimeout(r, 300));
    expect(
      subsCalls(),
      'a second popup started its caption decode while the first was still running',
    ).toBe(1);
    expect(gate.peak()).toBe(1);
    // Drain so unmount does not leave dangling promises.
    while (pending.length) {
      const f = pending.shift();
      f?.();
      await new Promise((r) => setTimeout(r, 20));
    }
  });
});
