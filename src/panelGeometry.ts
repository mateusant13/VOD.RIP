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

export function applyExplorePopupWindowPosition(el: HTMLElement, pos: PanelPos) {
  el.style.position = 'fixed';
  el.style.top = `${pos.y}px`;
  el.style.left = `${pos.x}px`;
  el.style.right = 'auto';
  el.style.bottom = 'auto';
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
