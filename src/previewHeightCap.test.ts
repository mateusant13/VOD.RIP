/**
 * The cap the backend is asked for must equal the box hls.js will cap to.
 *
 * Measured 2026-10-28 (`tmp/probe-vod-geom.mjs`, real Chrome against the running
 * app, Twitch VOD 2900774070): the preview POSTed `prefer_height: 720` while the
 * `<video>` element was 636x353 and decoded 640x360. hls.js `capLevelToPlayerSize`
 * therefore opened the 360p rung, the backend had warmed the 720p rung the session
 * asked for, and the player's 360p playlist request was a guaranteed cache miss
 * (same ~430 KB body, different URL key). Aligned, the media playlist costs
 * 0-31 ms instead of 500-937 ms.
 */
import { beforeEach, describe, expect, it } from 'vitest';
import {
  __resetMeasuredPreviewCap,
  awaitPlayerBox,
  measurePlayerHeightCap,
  snapPreviewHeight,
} from './previewPlayerUtils';

type Box = { height: number; width: number };

function fakeEl(rect: Box, opts: { video?: Box } = {}): HTMLElement {
  const videoParent = opts.video
    ? ({ getBoundingClientRect: () => opts.video } as unknown as HTMLElement)
    : null;
  const video = opts.video
    ? ({ parentElement: videoParent } as unknown as HTMLElement)
    : null;
  return {
    getBoundingClientRect: () => rect,
    querySelector: (sel: string) => (sel === 'video' ? video : null),
  } as unknown as HTMLElement;
}

beforeEach(() => __resetMeasuredPreviewCap());

describe('measurePlayerHeightCap', () => {
  it('reads the video box, not the panel that contains it', () => {
    // Panel 1280x720, video 636x353: the player really shows 360p.
    const el = fakeEl({ width: 1280, height: 720 }, { video: { width: 636, height: 353 } });
    expect(measurePlayerHeightCap(el)).toBe(snapPreviewHeight(353));
    expect(measurePlayerHeightCap(el)).toBe(360);
  });

  it('falls back to the panel before any video exists', () => {
    const el = fakeEl({ width: 1280, height: 353 });
    expect(measurePlayerHeightCap(el)).toBe(360);
  });

  it('keeps the width-derived height for a zero-height box', () => {
    const el = fakeEl({ width: 1280, height: 0 });
    expect(measurePlayerHeightCap(el)).toBe(720);
  });

  it('keeps the default when there is no element at all', () => {
    expect(measurePlayerHeightCap(null)).toBe(720);
  });
});

describe('measurePlayerHeightCap: aspect bound', () => {
  it('never asks for a tier taller than the box can render', () => {
    // Measured shape on the running app: a 636-wide panel whose rect was tall
    // enough to snap to 720, with the video rendering 636x353.
    const el = fakeEl({ width: 636, height: 720 });
    expect(measurePlayerHeightCap(el)).toBe(360);
  });

  it('a wide short box still reports what it can show', () => {
    const el = fakeEl({ width: 1280, height: 300 });
    expect(measurePlayerHeightCap(el)).toBe(snapPreviewHeight(300));
  });
});

describe('measurePlayerHeightCap: cold create has no element', () => {
  it('reuses the last measured cap instead of asking the 720 default', () => {
    __resetMeasuredPreviewCap();
    // cold: no element at all, nothing measured yet -> the default is all we have
    expect(measurePlayerHeightCap(null)).toBe(720);
    // a real box was measured meanwhile (the player attached at 636x353)
    expect(measurePlayerHeightCap(fakeEl({ width: 636, height: 353 }))).toBe(360);
    // next cold create: ask for the box we already know, not 720
    expect(measurePlayerHeightCap(null)).toBe(360);
  });

  it('the remembered cap never overrides a live measurement', () => {
    __resetMeasuredPreviewCap();
    measurePlayerHeightCap(fakeEl({ width: 636, height: 353 }));
    expect(measurePlayerHeightCap(fakeEl({ width: 1920, height: 1080 }))).toBe(1080);
  });

  it('reset seam restores the default', () => {
    __resetMeasuredPreviewCap();
    expect(measurePlayerHeightCap(null)).toBe(720);
  });
});

describe('awaitPlayerBox', () => {
  it('answers an already-mounted box without waiting a frame', async () => {
    const box = fakeEl({ width: 636, height: 353 });
    let frames = 0;
    const got = await awaitPlayerBox(() => box, { nextFrame: async () => { frames += 1; } });
    expect(got).toBe(box);
    expect(frames).toBe(0);
  });

  it('waits for the panel React commits after the click', async () => {
    let mounted: HTMLElement | null = null;
    let frames = 0;
    const got = await awaitPlayerBox(() => mounted, {
      nextFrame: async () => { frames += 1; if (frames === 2) mounted = fakeEl({ width: 636, height: 353 }); },
    });
    expect(got).not.toBeNull();
    expect(frames).toBe(2);
  });

  it('gives up after the timeout instead of stalling the request', async () => {
    let clock = 0;
    let frames = 0;
    const got = await awaitPlayerBox(() => null, {
      timeoutMs: 80,
      now: () => clock,
      nextFrame: async () => { frames += 1; clock += 40; },
    });
    expect(got).toBeNull();
    expect(frames).toBeLessThanOrEqual(3);   // 40, 80 => stops at the bound
    expect(clock).toBeGreaterThanOrEqual(80);
  });
});

describe('measurePlayerHeightCap: an unlaid-out box is not a measurement', () => {
  it('a 0x0 rect falls back to the remembered cap, not to the smallest tier', () => {
    __resetMeasuredPreviewCap();
    measurePlayerHeightCap(fakeEl({ width: 636, height: 353 }));   // a real box: 360
    // the attach path can see the element before layout: rect still 0x0
    expect(measurePlayerHeightCap(fakeEl({ width: 0, height: 0 }))).toBe(360);
    expect(measurePlayerHeightCap(fakeEl({ width: 100, height: 20 }))).toBe(360);
  });

  it('a sub-tier box (284x160) is not a usable cap either', () => {
    __resetMeasuredPreviewCap();
    measurePlayerHeightCap(fakeEl({ width: 636, height: 353 }));
    expect(measurePlayerHeightCap(fakeEl({ width: 284, height: 160 }))).toBe(360);
  });

  it('with nothing remembered, an unlaid-out box keeps the 720 default', () => {
    __resetMeasuredPreviewCap();
    expect(measurePlayerHeightCap(fakeEl({ width: 0, height: 0 }))).toBe(720);
  });
});
