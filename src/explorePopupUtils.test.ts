import { describe, expect, it } from 'vitest';
import {
  EXPLORE_PANEL_BOX_MIN_H,
  EXPLORE_PANEL_BOX_MIN_W,
  clampExplorePanelBox,
  clampPopupToViewport,
  clampPopupWidthToViewport,
  panelResizeCornerSize,
} from './explorePopupUtils';

const MIN = { w: EXPLORE_PANEL_BOX_MIN_W, h: EXPLORE_PANEL_BOX_MIN_H };

describe('clampExplorePanelBox', () => {
  const viewport = { w: 1280, h: 800 };

  it('passes in-range sizes through unchanged', () => {
    expect(clampExplorePanelBox({ w: 600, h: 500 }, viewport, MIN)).toEqual({ w: 600, h: 500 });
  });

  it('clamps below-min sizes up to the minimum, per dimension', () => {
    expect(clampExplorePanelBox({ w: 100, h: 400 }, viewport, MIN)).toEqual({
      w: EXPLORE_PANEL_BOX_MIN_W,
      h: 400,
    });
    expect(clampExplorePanelBox({ w: 400, h: 40 }, viewport, MIN)).toEqual({
      w: 400,
      h: EXPLORE_PANEL_BOX_MIN_H,
    });
    expect(clampExplorePanelBox({ w: 10, h: 10 }, viewport, MIN)).toEqual(MIN);
  });

  it('clamps above-viewport sizes down to the viewport, per dimension', () => {
    expect(clampExplorePanelBox({ w: 5000, h: 500 }, viewport, MIN)).toEqual({
      w: 1280,
      h: 500,
    });
    expect(clampExplorePanelBox({ w: 500, h: 4000 }, viewport, MIN)).toEqual({
      w: 500,
      h: 800,
    });
    expect(clampExplorePanelBox({ w: 9000, h: 9000 }, viewport, MIN)).toEqual({ w: 1280, h: 800 });
  });

  it('keeps the minimum when the viewport is smaller than the minimum', () => {
    // Degenerate viewport: min wins so the panel stays usable.
    expect(clampExplorePanelBox({ w: 500, h: 400 }, { w: 200, h: 200 }, MIN)).toEqual(MIN);
  });
});

describe('panelResizeCornerSize', () => {
  it('clamps a clipped host corner to its tightest padding edge', () => {
    // The archive search popup is `overflow: hidden` (p-3 = 12px padding). A
    // corner block anchored at the padding-box edge must stay within that 12px
    // gutter: larger, and it overlaps the content box where the footer's
    // Cancel button sits. The pre-fix size for its shadow-2xl band was 52px.
    expect(panelResizeCornerSize(true, 50, 12)).toBe(12);
    expect(panelResizeCornerSize(true, 0, 12)).toBe(12);
    // The clamp is authoritative over the standard size: a hypothetical host
    // with one tight edge (pt-1 = 4px among larger paddings — the measurement
    // takes min of all four paddings, so gutter=4) gets a 4px corner, not 12
    // nor 16 — never swallowing the tighter edge's content beats grip size.
    expect(panelResizeCornerSize(true, 6, 4)).toBe(4);
    // Degenerate zero gutter: 0px is honest (a host with no padding has no
    // safe gutter to paint in); real handle hosts all declare p-3 or more.
    expect(panelResizeCornerSize(true, 6, 0)).toBe(0);
    // Cap still holds for absurd measurements.
    expect(panelResizeCornerSize(true, 0, 999)).toBe(16);
  });

  it('keeps a non-clipped corner covering the real opaque band', () => {
    // Hosts that paint outside straddle border + band: 4/6/8px bands get a 16px
    // block, the 18px multi-platform stack gets 20 — unchanged from before.
    expect(panelResizeCornerSize(false, 4, 16)).toBe(16);
    expect(panelResizeCornerSize(false, 6, 16)).toBe(16);
    expect(panelResizeCornerSize(false, 8, 16)).toBe(16);
    expect(panelResizeCornerSize(false, 18, 16)).toBe(20);
    // The inner gutter is irrelevant for non-clipped hosts (the block sits
    // outside the border, never over content).
    expect(panelResizeCornerSize(false, 0, 0)).toBe(16);
  });
});

describe('clampPopupToViewport', () => {
  const narrow = { w: 294, h: 900 };
  const normal = { w: 1280, h: 800 };

  it('pulls the measured 294px off-screen popup fully back inside', () => {
    // HEAD defect (2026-11-26, real Chrome, 294x900): the VOD preview popup was
    // positioned for a 608px container while painting 240px, so it landed at
    // x = -360..-120 — fully left of the viewport, close button included.
    const out = clampPopupToViewport({ x: -360, y: 40 }, { w: 240, h: 300 }, narrow);
    expect(out.x).toBeGreaterThanOrEqual(0);
    expect(out.x + 240).toBeLessThanOrEqual(294);
    expect(out.x).toBe(8);
    expect(out.y).toBe(40);
  });

  it('never produces a negative gutter position', () => {
    for (const pos of [{ x: -9999, y: -9999 }, { x: 0, y: 0 }, { x: 1e6, y: 1e6 }]) {
      const out = clampPopupToViewport(pos, { w: 200, h: 200 }, narrow);
      expect(out.x).toBeGreaterThanOrEqual(0);
      expect(out.y).toBeGreaterThanOrEqual(0);
      expect(out.x + 200).toBeLessThanOrEqual(294);
      expect(out.y + 200).toBeLessThanOrEqual(900);
    }
  });

  it('degrades the gutter, not the clamp, on a degenerate viewport', () => {
    // pad = min(8, floor(6/4)) = 1
    const tiny = { w: 6, h: 6 };
    const out = clampPopupToViewport({ x: 500, y: 500 }, { w: 4, h: 4 }, tiny);
    expect(out).toEqual({ x: 1, y: 1 });
  });

  it('a popup larger than the viewport starts at the gutter, not off it', () => {
    const out = clampPopupToViewport({ x: 100, y: 100 }, { w: 2000, h: 2000 }, narrow);
    expect(out).toEqual({ x: 8, y: 8 });
  });

  it('leaves a normal-viewport position untouched', () => {
    const pos = { x: 640, y: 200 };
    expect(clampPopupToViewport(pos, { w: 288, h: 300 }, normal)).toEqual(pos);
  });
});

describe('clampPopupWidthToViewport', () => {
  const narrow = { w: 294, h: 900 };
  const normal = { w: 1280, h: 800 };

  it('caps the 608px container to the 294px viewport minus both gutters', () => {
    // 294 - 8*2 = 278; the position clamp then keeps right = 278 + 8 = 286 <= 294.
    expect(clampPopupWidthToViewport(608, narrow)).toBe(278);
    expect(clampPopupWidthToViewport(288, narrow)).toBe(278);
    expect(clampPopupWidthToViewport(100, narrow)).toBe(100);
  });

  it('does not change a normal viewport (288 and 608 both fit)', () => {
    expect(clampPopupWidthToViewport(288, normal)).toBe(288);
    expect(clampPopupWidthToViewport(608, normal)).toBe(608);
  });
});
