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
import { describe, expect, it } from 'vitest';
import { measurePlayerHeightCap, snapPreviewHeight } from './previewPlayerUtils';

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
