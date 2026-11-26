/**
 * Single source of truth for panel resize/position geometry.
 *
 * The docked layout and the floating explore/search popups used to keep
 * separate copies of this math, and their `viewportContentBox` implementations
 * had already drifted. Everything here is pure except for reading viewport
 * dimensions at call time.
 */
import type { ResizeEdge } from './explorePopupUtils';
import type { PanelPos, PanelSize } from './types';

const VIEWPORT_EDGE_LOCK = 40;
const CARD_BORDER_PX = 2;
/**
 * Minimum width for urlAside/main panels. 240 keeps every panel's text on one
 * line (channel rows, VOD rows, trim UI, action bars all fit with truncation);
 * below it the fixed-content flex rows collapse their text children to 0.
 */
const PANEL_MIN: PanelSize = { w: 240, h: 180 };

export { VIEWPORT_EDGE_LOCK, PANEL_MIN, CARD_BORDER_PX };

/** Border + compact/standard padding the resize strips must clear. */
export function panelResizeHandleInset(compact: boolean): number {
  return CARD_BORDER_PX + (compact ? 4 : 6);
}

/** Clear space between panel chrome (incl. shadow) and viewport edges, plus
 *  the width left for the docked row after both insets. */
export function layoutRowEdgeInsets(shadowPad = panelResizeHandleInset(false)): {
  left: number;
  right: number;
  usableWidth: number;
} {
  const left = VIEWPORT_EDGE_LOCK + shadowPad;
  const right = VIEWPORT_EDGE_LOCK + shadowPad;
  const usableWidth = Math.max(PANEL_MIN.w, window.innerWidth - left - right);
  return { left, right, usableWidth };
}

export function viewportContentBox(shadowPad = panelResizeHandleInset(false)): { maxW: number; maxH: number } {
  const { usableWidth } = layoutRowEdgeInsets(shadowPad);
  return {
    maxW: Math.max(PANEL_MIN.w, usableWidth),
    maxH: Math.max(PANEL_MIN.h, window.innerHeight - VIEWPORT_EDGE_LOCK * 2 - shadowPad),
  };
}

/** Visible gutter (px) a viewport-clamped popup keeps at each edge. 8px on
 *  every normal screen; a quarter of the shorter side on a degenerate one, so
 *  the clamp never asks for more gutter than the viewport has to give. */
export function popupViewportPad(vw: number, vh: number): number {
  return Math.min(8, Math.floor(Math.min(vw, vh) / 4));
}

/** Widest a popup may paint at this viewport: the window minus both gutters. */
export function popupViewportMaxWidth(view: { w: number; h: number }): number {
  return Math.max(0, view.w - popupViewportPad(view.w, view.h) * 2);
}

/** A popup width, capped so the element and its position agree: a window laid
 *  out at `vw - 2*pad` can always be clamped fully on-screen. Widths that
 *  already fit (every normal viewport) pass through untouched. */
export function clampPopupWidthToViewport(width: number, view: { w: number; h: number }): number {
  return Math.min(width, popupViewportMaxWidth(view));
}

/**
 * Pull a floating window's top-left back inside the viewport.
 *
 * Pure, and the single place the rule lives: the position writes
 * (`applyExplorePopupWindowPosition`) and the layout (`layoutExplorePopupWindow`)
 * both go through it, so a computed off-screen x cannot survive either path.
 * Measured at HEAD (2026-11-26, real Chrome, 294x900): a VOD preview popup
 * landed at x = -360 because the position was computed for a 608 px container
 * while the popup painted 240 px — every control left of the viewport.
 *
 * Rules: `pad = min(8, floor(min(vw, vh) / 4))`; `x = clamp(x, pad, max(pad,
 * vw - pad - w))`; same for y. `left`/`top` are therefore never negative, and a
 * window wider/taller than the viewport starts at the gutter instead of off it.
 */
export function clampPopupToViewport(
  pos: PanelPos,
  size: { w: number; h: number },
  view: { w: number; h: number },
): PanelPos {
  const pad = popupViewportPad(view.w, view.h);
  return {
    x: Math.max(pad, Math.min(pos.x, Math.max(pad, view.w - pad - size.w))),
    y: Math.max(pad, Math.min(pos.y, Math.max(pad, view.h - pad - size.h))),
  };
}

/**
 * Write a floating window's fixed position, clamped to the viewport. Returns
 * the position actually written so callers can store the clamped value in their
 * ref instead of the off-screen input.
 *
 * `size` exists because the drag/resize loops already cached the element's
 * size at gesture start and deliberately do NOT re-read offsetWidth per frame
 * (a read after a style write forces a synchronous layout every frame). The
 * argument is optional so any caller that has not cached a size still gets the
 * real, correct clamp from the element itself.
 */
export function applyExplorePopupWindowPosition(
  el: HTMLElement,
  pos: PanelPos,
  size?: { w: number; h: number },
): PanelPos {
  const p = clampPopupToViewport(
    pos,
    size ?? { w: el.offsetWidth, h: el.offsetHeight },
    { w: window.innerWidth, h: window.innerHeight },
  );
  el.style.position = 'fixed';
  el.style.top = `${p.y}px`;
  el.style.left = `${p.x}px`;
  el.style.right = 'auto';
  el.style.bottom = 'auto';
  return p;
}

export function edgeAffectsWest(edge: ResizeEdge): boolean {
  return edge === 'w' || edge === 'nw' || edge === 'sw';
}

export function edgeAffectsNorth(edge: ResizeEdge): boolean {
  return edge === 'n' || edge === 'ne' || edge === 'nw';
}

export function widthDeltaFromEdge(edge: ResizeEdge, dx: number, dy: number, aspect: number): number {
  switch (edge) {
    case 'e': return dx;
    case 'w': return -dx;
    case 's': return dy * aspect;
    case 'n': return -dy * aspect;
    case 'se': return Math.max(dx, dy * aspect);
    case 'sw': return Math.max(-dx, dy * aspect);
    case 'ne': return Math.max(dx, -dy * aspect);
    case 'nw': return Math.max(-dx, -dy * aspect);
    default: return dx;
  }
}
