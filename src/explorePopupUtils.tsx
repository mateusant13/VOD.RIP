import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import type { CSSProperties, Dispatch, MutableRefObject, PointerEvent as ReactPointerEvent, SetStateAction } from 'react';
import {
  CARD_BORDER_PX,
  panelResizeHandleInset,
  popupViewportMaxWidth,
  VIEWPORT_EDGE_LOCK,
  viewportContentBox,
  applyExplorePopupWindowPosition,
  edgeAffectsWest,
  edgeAffectsNorth,
  widthDeltaFromEdge,
} from './panelGeometry';
export {
  VIEWPORT_EDGE_LOCK,
  applyExplorePopupWindowPosition,
  clampPopupToViewport,
  clampPopupWidthToViewport,
} from './panelGeometry';

export type PanelPos = { x: number; y: number };

export const EXPLORE_PANEL_DEFAULT_W = 288;
export const EXPLORE_PANEL_MIN_W = 100;
export const EXPLORE_PANEL_MAX_W = 960;
export const EXPLORE_PANEL_CHROME_H_EST = 156;
export const EXPLORE_PANEL_PAD_V = 24;
export const EXPLORE_PANEL_PAD_H = 24;
export const EXPLORE_VIDEO_ASPECT_DEFAULT = 16 / 9;
/** Free-form (non-aspect-locked) panel bounds — search popup window chrome. */
export const EXPLORE_PANEL_BOX_MIN_W = 320;
export const EXPLORE_PANEL_BOX_MIN_H = 280;
/** Standard diagonal grab block (px) — also the hard cap for clipped hosts.
 *  For hosts whose handles can paint OUTSIDE their border (overflow
 *  visible/clip-with-margin), the block is anchored at the band's outer edge,
 *  so only `max(0, size - (2 + band))` of it (≤8px at 12–16px paddings) ever
 *  sits over panel content; a real opaque band grows it (18px multi-platform
 *  stack → 20px block, 0px intrusion). For hosts that CLIP their handles
 *  (`overflow: hidden` — the archive search popup) the block hugs the padding
 *  box and its ENTIRE size sits over content, so it is clamped to the host's
 *  tightest padding edge — the nw/ne/sw corner hugging the top is just as
 *  exposed as sw hugging the bottom. The clamp is authoritative: a 4px-gutter
 *  host gets a 4px corner, never the standard 16px — swallowing a footer
 *  button is worse than a small grip. `p-3` = 12px on the search popups → the
 *  usual clipped size, still within the 12–16px grip-target range. A clipped
 *  host with zero padding yields a 0px corner: no safe gutter exists for it,
 *  and every handle host in the repo pads its panel ≥4px. */
const RESIZE_CORNER_PX = 16;

/** Corner grab block size (px) — the only handle dimension that can bite into
 *  a host's content box (the e/s edge strips stop at the padding box).
 *  `clipsOverflow`: handles hug the padding box → clamp to `gutterPx`, the
 *  host's tightest padding edge, so the block provably stops at the content
 *  box. Otherwise: standard size, growing with a real opaque band so the
 *  diagonal cursor spans it (intrusion ≤ size - (2 + band) ≤ 8px at typical
 *  12–16px paddings; the 18px multi-platform stack → 20px → 0px). */
export function panelResizeCornerSize(
  clipsOverflow: boolean,
  bandPx: number,
  gutterPx: number,
): number {
  if (!clipsOverflow) return Math.max(RESIZE_CORNER_PX, bandPx + CARD_BORDER_PX);
  return Math.min(RESIZE_CORNER_PX, Math.max(0, gutterPx));
}

export type ResizeEdge = 'n' | 's' | 'e' | 'w' | 'ne' | 'nw' | 'se' | 'sw';

const RESIZE_EDGE_CURSORS: Record<ResizeEdge, string> = {
  n: 'ns-resize',
  s: 'ns-resize',
  e: 'ew-resize',
  w: 'ew-resize',
  ne: 'nesw-resize',
  nw: 'nwse-resize',
  se: 'nwse-resize',
  sw: 'nesw-resize',
};

/** Widest OPAQUE band (px) in a computed box-shadow list — the colored ring the
 *  resize strips must reach so hovering any of its pixels shows the resize
 *  cursor: platformCardShadow uses 4px compact / 6px non-compact per platform,
 *  up to 8/18px for the multi-platform default stack; the live player uses a
 *  6px dark shadow.
 *
 *  Only `0px`-blur layers count. A blurred drop shadow (Tailwind `shadow-2xl` =
 *  `0 25px 50px -12px`) is a soft falloff, not a band you can aim at — and its
 *  blur/offset numbers are huge, so taking the widest px token anywhere in the
 *  string used to report 50px here. That inflated the corner blocks of every
 *  `shadow-2xl` host (the archive search popup) and pushed them over the
 *  popup's own footer controls. A blurred layer therefore contributes 0.
 *
 *  Layers are split on top-level commas (color functions contain commas) and
 *  their px tokens read positionally: [offset-x, offset-y, blur, spread]. */
export function maxBoxShadowBandPx(boxShadow: string): number {
  // Input contract: getComputedStyle(...).boxShadow serializations only —
  // every length px-suffixed, colors may carry commas. Author-style unitless
  // lengths are NOT parsed; browsers always serialize computed lengths with
  // units, and the unitless shape then harmlessly yields 0.
  let max = 0;
  let depth = 0;
  let layer = '';
  const layers: string[] = [];
  for (const ch of boxShadow) {
    if (ch === '(') depth++;
    else if (ch === ')') depth--;
    if (ch === ',' && depth === 0) {
      layers.push(layer);
      layer = '';
    } else {
      layer += ch;
    }
  }
  layers.push(layer);
  for (const l of layers) {
    if (!/\d/.test(l)) continue;
    const nums: number[] = [];
    const re = /(-?\d*\.?\d+)px/g;
    let m: RegExpExecArray | null;
    while ((m = re.exec(l)) !== null) nums.push(parseFloat(m[1]));
    // A shadow with any blur is a soft falloff, not a grabbable band.
    if (nums.length >= 3 && nums[2] !== 0) continue;
    if (/inset/.test(l)) continue;
    // Positional lengths past the blur slot: [x, y, blur, spread?].
    const extents = [Math.abs(nums[0] ?? 0), Math.abs(nums[1] ?? 0)];
    if (nums.length >= 4) extents.push(Math.abs(nums[3]));
    for (const v of extents) if (v > max) max = v;
  }
  return max;
}

function exploreViewportBox(): { maxW: number; maxH: number } {
  const shadowPad = panelResizeHandleInset(true);
  const box = viewportContentBox(shadowPad);
  return {
    maxW: Math.max(EXPLORE_PANEL_MIN_W, box.maxW),
    maxH: Math.max(140, box.maxH),
  };
}

function maxExplorePanelWidth(chromeH: number, aspect: number): number {
  const { maxW, maxH } = exploreViewportBox();
  const capW = Math.min(EXPLORE_PANEL_MAX_W, maxW);
  const videoMaxW = capW - EXPLORE_PANEL_PAD_H;
  const videoMaxH = Math.max(80, maxH - chromeH - EXPLORE_PANEL_PAD_V);
  const videoMaxWFromH = videoMaxH * aspect;
  return Math.floor(Math.min(videoMaxW, videoMaxWFromH) + EXPLORE_PANEL_PAD_H);
}

export function clampExplorePanelWidth(width: number, chromeH: number, aspect: number): number {
  const maxW = maxExplorePanelWidth(chromeH, aspect);
  return Math.min(maxW, Math.max(EXPLORE_PANEL_MIN_W, width));
}

/** Clamp a free-form panel size to [min, viewport] — width and height independently.
 *  When the viewport is smaller than the minimum, the minimum wins (panel may
 *  overflow a degenerate viewport rather than become unusable). */
export function clampExplorePanelBox(
  size: { w: number; h: number },
  viewport: { w: number; h: number },
  min: { w: number; h: number },
): { w: number; h: number } {
  return {
    w: Math.min(Math.max(min.w, size.w), Math.max(min.w, viewport.w)),
    h: Math.min(Math.max(min.h, size.h), Math.max(min.h, viewport.h)),
  };
}

export function defaultExplorePopupPosition(panelW: number, panelH: number, stackIndex = 0): PanelPos {
  const shadowPad = panelResizeHandleInset(true);
  const stagger = stackIndex * 28;
  return {
    x: window.innerWidth - VIEWPORT_EDGE_LOCK - panelW - shadowPad - stagger,
    y: window.innerHeight - VIEWPORT_EDGE_LOCK - panelH - shadowPad - stagger,
  };
}

export function applyExplorePopupFullscreenPosition(el: HTMLElement) {
  el.style.position = 'fixed';
  el.style.top = '0';
  el.style.left = '0';
  el.style.right = '0';
  el.style.bottom = '0';
}

export function layoutExplorePopupWindow(
  el: HTMLElement,
  width: number,
  posRef: MutableRefObject<PanelPos | null>,
  stackIndex: number,
): PanelPos {
  // The width written and the position clamped must describe the SAME box, or
  // the clamp is computing against a size the element does not paint (the
  // measured 2026-11-26 defect: caller passed video+chat 608 px, popup painted
  // its own 240 px, x came out at -360). So cap the written width to the
  // viewport pass-through: at every normal viewport `popupViewportMaxWidth` is
  // ≥ the requested width and this is a no-op.
  const view = { w: window.innerWidth, h: window.innerHeight };
  // Cap only, never a floor: the cap already guarantees the element and its
  // clamped position agree, and a floor above the cap would spill past the
  // viewport (a 100px minimum does not fit a 40px window). Widths already
  // inside the cap — every normal viewport — pass through untouched.
  const width2 = Math.max(1, Math.min(width, popupViewportMaxWidth(view)));
  el.style.width = `${width2}px`;
  el.style.height = '';
  if (!posRef.current) {
    posRef.current = defaultExplorePopupPosition(el.offsetWidth, el.offsetHeight, stackIndex);
  }
  posRef.current = applyExplorePopupWindowPosition(el, posRef.current);
  return posRef.current;
}

/** rAF-coalesced move loop shared by every drag/resize helper: pointermove
 *  only records the latest coordinates and one requestAnimationFrame flush
 *  applies them per display frame. A high-polling mouse (240Hz+) delivers far
 *  more pointermove events than frames; without coalescing each event does a
 *  style write (+ layout read) — the lag the user reported.
 *  `flushSync()` applies the pending coordinates immediately (pointerup path)
 *  so the final value never drops the last event's delta. */
export function makeRafMoveLoop(apply: (lastX: number, lastY: number) => void): {
  onMove: (x: number, y: number) => void;
  flushSync: () => void;
} {
  let rafId = 0;
  let pending = false;
  let lastX = 0;
  let lastY = 0;
  const flush = () => {
    rafId = 0;
    pending = false;
    apply(lastX, lastY);
  };
  return {
    onMove(x: number, y: number) {
      lastX = x;
      lastY = y;
      pending = true;
      if (!rafId) rafId = requestAnimationFrame(flush);
    },
    flushSync() {
      if (rafId) cancelAnimationFrame(rafId);
      rafId = 0;
      if (pending) {
        pending = false;
        apply(lastX, lastY);
      }
    },
  };
}

/** Disable CSS transitions on the dragged element for the drag duration —
 *  a `transition: width 0.3s` on a resize target makes it chase the cursor
 *  (every event restarts the ease). Returns the previous value for restore. */
export function suspendPanelTransitions(el: HTMLElement | null): string | null {
  if (!el) return null;
  const prev = el.style.transition;
  el.style.transition = 'none';
  return prev;
}

export function restorePanelTransitions(el: HTMLElement | null, prev: string | null): void {
  if (!el) return;
  el.style.transition = prev ?? '';
}

export function PanelResizeHandles({
  onPointerDown,
}: {
  onPointerDown: (e: ReactPointerEvent<HTMLDivElement>, edge: ResizeEdge) => void;
}) {
  // Hosts with overflow hidden/clip can't paint handles outside their padding
  // box — detect that and hug the inner edge instead of straddling the border.
  // The containing block (offsetParent) is the panel the handles are positioned
  // against — the DOM parent may be an inner scroll container. It is read into
  // STATE through a STABLE callback ref rather than left in a plain ref: an
  // effect can only re-run on something it declares, and a ref mutation is not
  // a render. An unstable callback ref would re-attach every render, re-set the
  // host, re-run the effect — the very loop this shape removes.
  const [host, setHost] = useState<HTMLElement | null>(null);
  const attachHost = useCallback((el: HTMLDivElement | null) => {
    setHost((el ? (el.offsetParent as HTMLElement | null) : null) ?? null);
  }, []);
  const [clipsOverflow, setClipsOverflow] = useState(false);
  // The colored band is the host's box-shadow offset — measure the REAL
  // rendered shadow (platformCardShadow: 4/6px per platform, up to 8/18px for
  // the multi-platform default stack; the live player uses a 6px dark shadow)
  // so the strips always reach the band's outer edge, not just the 2px border.
  const [bandPx, setBandPx] = useState(0);
  // Smallest padding on any edge: corner blocks hug the padding box on all
  // four corners (nw/ne the top edge, ne/se the right…), so the tightest edge
  // is the one that constrains them.
  const [gutterPx, setGutterPx] = useState(RESIZE_CORNER_PX);
  // Last measurement actually committed. Two properties make this effect safe:
  //
  //  1. It depends on [host], so it runs once per containing block instead of
  //     after every render. It previously had NO dependency array at all.
  //  2. A measurement that did not change commits nothing.
  //
  // Together they are what stops the loop that crashed the app. This file
  // ships a transition system (disablePanelTransitions/restorePanelTransitions),
  // and `getComputedStyle` on a TRANSITIONED box-shadow returns a different
  // interpolated value on every frame. Measure-then-setState, unconditionally,
  // after every render, against a value that changes every frame, is unbounded:
  // React reports "Maximum update depth exceeded" and unmounts the tree, which
  // is exactly what ChannelExplorePopup did.
  const measuredRef = useRef<{ clips: boolean; band: number; gutter: number } | null>(null);
  useLayoutEffect(() => {
    if (!host) return;
    // overflow: clip hosts can still paint outside their padding box as long
    // as the clip margin covers the strip overhang; anything less clips.
    const cs = getComputedStyle(host);
    const margin = parseFloat(cs.overflowClipMargin) || 0;
    const next = {
      clips: cs.overflow === 'hidden' || (cs.overflow === 'clip' && margin < CARD_BORDER_PX),
      band: maxBoxShadowBandPx(cs.boxShadow),
      gutter: Math.min(
        parseFloat(cs.paddingTop) || 0,
        parseFloat(cs.paddingRight) || 0,
        parseFloat(cs.paddingBottom) || 0,
        parseFloat(cs.paddingLeft) || 0,
      ),
    };
    const prev = measuredRef.current;
    if (prev && prev.clips === next.clips && prev.band === next.band && prev.gutter === next.gutter) {
      return;
    }
    measuredRef.current = next;
    setClipsOverflow(next.clips);
    setBandPx(next.band);
    setGutterPx(next.gutter);
  }, [host]);

  // Cursor is applied directly per edge (not group-hover): the handle is always
  // inside its own panel, so no .group ancestor is required — fixes main panel.
  const hit = 'absolute z-50 pointer-events-auto select-none touch-none';
  const edgePad = 12;
  // North/west strips straddle the host's border (2px out, 2px border, 2px in)
  // so the resize cursor appears at the visible edge — no colored band on the
  // top/left edges. Clipped hosts can't paint outside: the strip hugs the
  // padding-box edge (still fully inside the padding box).
  const edgeOff = clipsOverflow ? 0 : CARD_BORDER_PX + 2;
  // East/south strips and corners: outer edge reaches the band's outer edge
  // (width = 2px border-overhang + band). The e/s strips run the full panel
  // length so the band is covered corner to corner — the corners come later
  // in the DOM, so they paint on top and keep the diagonal cursors on the
  // corner blocks. Clipped hosts can't paint outside: everything hugs the
  // padding-box edge (still fully inside the padding box).
  const bandOff = clipsOverflow ? 0 : CARD_BORDER_PX + bandPx;
  const bandW = Math.max(bandOff, 6);
  const cornerOff = bandOff;
  // Clipped hosts hug the padding box, so the block's ENTIRE area covers panel
  // content: clamp to the host's tightest padding edge (12px for a p-3 popup)
  // — it provably stops at the content-box edge instead of swallowing the
  // footer's Cancel button. Non-clipped hosts keep the band-following size.
  const cornerSize = panelResizeCornerSize(clipsOverflow, bandPx, gutterPx);

  const edgeProps = (edge: ResizeEdge, style: CSSProperties, hoverCursorClass: string) => ({
    'data-panel-resize': true as const,
    'aria-hidden': true as const,
    onPointerDown: (e: ReactPointerEvent<HTMLDivElement>) => onPointerDown(e, edge),
    style: { ...style, touchAction: 'none' },
    className: `${hit} ${hoverCursorClass}`.trim(),
  });

  return (
    <div ref={attachHost} className="absolute inset-0 z-50 pointer-events-none" aria-hidden="true">
      <div {...edgeProps('n', { top: -edgeOff, left: edgePad, right: edgePad, height: 6 }, 'cursor-ns-resize')} />
      <div {...edgeProps('s', { bottom: -bandOff, left: -bandOff, right: -bandOff, height: bandW }, 'cursor-ns-resize')} />
      <div {...edgeProps('e', { right: -bandOff, top: -bandOff, bottom: -bandOff, width: bandW }, 'cursor-ew-resize')} />
      <div {...edgeProps('w', { left: -edgeOff, top: edgePad, bottom: edgePad, width: 6 }, 'cursor-ew-resize')} />
      <div {...edgeProps('nw', { top: -cornerOff, left: -cornerOff, width: cornerSize, height: cornerSize }, 'cursor-nwse-resize')} />
      <div {...edgeProps('ne', { top: -cornerOff, right: -cornerOff, width: cornerSize, height: cornerSize }, 'cursor-nesw-resize')} />
      <div {...edgeProps('sw', { bottom: -cornerOff, left: -cornerOff, width: cornerSize, height: cornerSize }, 'cursor-nesw-resize')} />
      <div {...edgeProps('se', { bottom: -cornerOff, right: -cornerOff, width: cornerSize, height: cornerSize }, 'cursor-nwse-resize')} />
    </div>
  );
}

export function startExplorePanelWidthResize(
  e: ReactPointerEvent<HTMLDivElement>,
  edge: ResizeEdge,
  widthRef: MutableRefObject<number>,
  setWidth: Dispatch<SetStateAction<number>>,
  opts: {
    panelEl: HTMLElement | null;
    clampWidth: (w: number) => number;
    aspect: number;
    posRef?: MutableRefObject<PanelPos | null>;
    setPos?: Dispatch<SetStateAction<PanelPos | null>>;
    onResizeMove?: (w: number) => void;
  },
) {
  e.preventDefault();
  e.stopPropagation();
  const handle = e.currentTarget;
  handle.setPointerCapture(e.pointerId);

  const startX = e.clientX;
  const startY = e.clientY;
  const startW = widthRef.current;
  const startPos = opts.posRef?.current ? { ...opts.posRef.current } : null;
  const panelEl = opts.panelEl;
  const clamp = opts.clampWidth;
  // Geometry reads hoisted to drag start (before any writes): reading
  // offsetHeight between width writes forces a synchronous layout per event
  // (read-after-write thrash). Viewport dims are cached too — they cannot
  // change during a pointer drag.
  const startPanelH = panelEl ? panelEl.offsetHeight || 1 : 1;
  const viewport = { w: window.innerWidth, h: window.innerHeight };
  const prevTransition = suspendPanelTransitions(panelEl);

  if (panelEl) {
    panelEl.style.willChange = 'width';
  }
  const prevUserSelect = document.body.style.userSelect;
  const prevCursor = document.body.style.cursor;
  document.body.style.userSelect = 'none';
  document.body.style.cursor = RESIZE_EDGE_CURSORS[edge];

  const applyWidthAndPos = (rawNextW: number) => {
    let nextW = clamp(rawNextW);
    if (panelEl) {
      panelEl.style.width = `${nextW}px`;
      panelEl.style.height = '';
    }
    if (startPos && opts.posRef && panelEl) {
      const inset = panelResizeHandleInset(true);
      const margin = VIEWPORT_EDGE_LOCK + inset;
      let x = startPos.x;
      let y = startPos.y;
      if (edgeAffectsWest(edge)) {
        x = startPos.x + startW - nextW;
      }
      if (edgeAffectsNorth(edge)) {
        y = startPos.y - (nextW - startW) / opts.aspect;
      }

      const minX = margin;
      const maxX = viewport.w - margin - nextW;
      if (edgeAffectsWest(edge)) {
        if (x < minX) {
          x = minX;
          nextW = clamp(startPos.x + startW - x);
          x = startPos.x + startW - nextW;
        }
      } else {
        x = Math.max(minX, Math.min(x, maxX));
        const rightBound = viewport.w - margin;
        if (x + nextW > rightBound) {
          nextW = clamp(rightBound - x);
        }
      }

      const panelH = startPanelH;
      const minY = margin;
      const maxY = viewport.h - margin - panelH;
      if (edgeAffectsNorth(edge) && y < minY) {
        y = minY;
      } else {
        y = Math.max(minY, Math.min(y, maxY));
      }

      widthRef.current = nextW;
      if (panelEl) {
        panelEl.style.width = `${nextW}px`;
      }
      // Clamp with the size we just wrote (no reflow read), and store what was
      // actually written — an off-screen input must not live in the ref.
      opts.posRef.current = applyExplorePopupWindowPosition(panelEl, { x, y }, { w: nextW, h: startPanelH });
    } else {
      widthRef.current = nextW;
    }
    opts.onResizeMove?.(nextW);
  };

  const loop = makeRafMoveLoop((x, y) => {
    const delta = widthDeltaFromEdge(edge, x - startX, y - startY, opts.aspect);
    applyWidthAndPos(clamp(startW + delta));
  });

  const onMove = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return;
    loop.onMove(ev.clientX, ev.clientY);
  };

  const onUp = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return;
    loop.flushSync();
    handle.releasePointerCapture(e.pointerId);
    handle.removeEventListener('pointermove', onMove);
    handle.removeEventListener('pointerup', onUp);
    handle.removeEventListener('pointercancel', onUp);
    document.body.style.userSelect = prevUserSelect;
    document.body.style.cursor = prevCursor;
    restorePanelTransitions(panelEl, prevTransition);
    if (panelEl) {
      panelEl.style.willChange = '';
    }
    const finalW = clamp(widthRef.current);
    applyWidthAndPos(finalW);
    setWidth(finalW);
    if (opts.setPos && opts.posRef?.current) {
      opts.setPos({ ...opts.posRef.current });
    }
  };

  handle.addEventListener('pointermove', onMove);
  handle.addEventListener('pointerup', onUp);
  handle.addEventListener('pointercancel', onUp);
}

/** Free-form panel resize: width AND height move independently (no aspect
 *  lock). West/north edges shift the panel so the opposite edge stays put.
 *  Size clamps to [min, viewport-margins]; west/north over-drags shrink the
 *  panel back inside the viewport instead of pushing it off-screen. */
export function startExplorePanelBoxResize(
  e: ReactPointerEvent<HTMLDivElement>,
  edge: ResizeEdge,
  sizeRef: MutableRefObject<{ w: number; h: number }>,
  setSize: (next: { w: number; h: number }) => void,
  opts: {
    panelEl: HTMLElement | null;
    min?: { w: number; h: number };
    posRef?: MutableRefObject<PanelPos | null>;
    setPos?: Dispatch<SetStateAction<PanelPos | null>>;
  },
) {
  e.preventDefault();
  e.stopPropagation();
  const handle = e.currentTarget;
  handle.setPointerCapture(e.pointerId);

  const startX = e.clientX;
  const startY = e.clientY;
  const start = { ...sizeRef.current };
  const min = opts.min ?? { w: EXPLORE_PANEL_BOX_MIN_W, h: EXPLORE_PANEL_BOX_MIN_H };
  const startPos = opts.posRef?.current ? { ...opts.posRef.current } : null;
  const panelEl = opts.panelEl;
  const prevTransition = suspendPanelTransitions(panelEl);

  if (panelEl) {
    panelEl.style.willChange = 'width, height';
  }
  const prevUserSelect = document.body.style.userSelect;
  const prevCursor = document.body.style.cursor;
  document.body.style.userSelect = 'none';
  document.body.style.cursor = RESIZE_EDGE_CURSORS[edge];

  // Viewport + margins cached at drag start — they cannot change mid-drag.
  const margin = VIEWPORT_EDGE_LOCK + panelResizeHandleInset(true);
  const viewportBox = (): { w: number; h: number } => ({
    w: Math.max(min.w, window.innerWidth - margin * 2),
    h: Math.max(min.h, window.innerHeight - margin * 2),
  });
  const viewport = viewportBox();

  const applySizeAndPos = (rawNext: { w: number; h: number }) => {
    let next = clampExplorePanelBox(rawNext, viewport, min);
    if (panelEl) {
      panelEl.style.width = `${next.w}px`;
      panelEl.style.height = `${next.h}px`;
    }
    if (startPos && opts.posRef && panelEl) {
      let x = startPos.x;
      let y = startPos.y;
      if (edgeAffectsWest(edge)) x = startPos.x + start.w - next.w;
      if (edgeAffectsNorth(edge)) y = startPos.y + start.h - next.h;

      const minX = margin;
      const minY = margin;
      if (edgeAffectsWest(edge)) {
        if (x < minX) {
          x = minX;
          next = clampExplorePanelBox(
            { w: startPos.x + start.w - x, h: next.h },
            viewport,
            min,
          );
          x = startPos.x + start.w - next.w;
        }
      } else {
        x = Math.max(minX, Math.min(x, viewport.w + margin - next.w));
        if (x + next.w > viewport.w + margin) {
          next = clampExplorePanelBox(
            { w: viewport.w + margin - x, h: next.h },
            viewport,
            min,
          );
        }
      }
      if (edgeAffectsNorth(edge)) {
        if (y < minY) {
          y = minY;
          next = clampExplorePanelBox(
            { w: next.w, h: startPos.y + start.h - y },
            viewport,
            min,
          );
          y = startPos.y + start.h - next.h;
        }
      } else {
        y = Math.max(minY, Math.min(y, viewport.h + margin - next.h));
        if (y + next.h > viewport.h + margin) {
          next = clampExplorePanelBox(
            { w: next.w, h: viewport.h + margin - y },
            viewport,
            min,
          );
        }
      }

      sizeRef.current = { ...next };
      if (panelEl) {
        panelEl.style.width = `${next.w}px`;
        panelEl.style.height = `${next.h}px`;
      }
      opts.posRef.current = applyExplorePopupWindowPosition(panelEl, { x, y }, next);
    } else {
      sizeRef.current = { ...next };
    }
  };

  const loop = makeRafMoveLoop((x, y) => {
    const dx = x - startX;
    const dy = y - startY;
    const dw = edge === 'e' || edge === 'ne' || edge === 'se' ? dx
      : edge === 'w' || edge === 'nw' || edge === 'sw' ? -dx : 0;
    const dh = edge === 's' || edge === 'se' || edge === 'sw' ? dy
      : edge === 'n' || edge === 'ne' || edge === 'nw' ? -dy : 0;
    applySizeAndPos({ w: start.w + dw, h: start.h + dh });
  });

  const onMove = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return;
    loop.onMove(ev.clientX, ev.clientY);
  };

  const onUp = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return;
    loop.flushSync();
    handle.releasePointerCapture(e.pointerId);
    handle.removeEventListener('pointermove', onMove);
    handle.removeEventListener('pointerup', onUp);
    handle.removeEventListener('pointercancel', onUp);
    document.body.style.userSelect = prevUserSelect;
    document.body.style.cursor = prevCursor;
    restorePanelTransitions(panelEl, prevTransition);
    if (panelEl) {
      panelEl.style.willChange = '';
    }
    const finalSize = clampExplorePanelBox(sizeRef.current, viewport, min);
    applySizeAndPos(finalSize);
    setSize({ ...finalSize });
    if (opts.setPos && opts.posRef?.current) {
      opts.setPos({ ...opts.posRef.current });
    }
  };

  handle.addEventListener('pointermove', onMove);
  handle.addEventListener('pointerup', onUp);
  handle.addEventListener('pointercancel', onUp);
}

export function startFloatingPanelDrag(
  e: ReactPointerEvent<HTMLElement>,
  posRef: MutableRefObject<PanelPos | null>,
  setPos: (pos: PanelPos | null) => void,
  panelEl: HTMLElement | null,
  opts?: {
    /**
     * Edge lock in px. Defaults to VIEWPORT_EDGE_LOCK + resize inset. A
     * window that can be snapped into a frame cell needs a SMALLER lock: the
     * grid's outer padding is only FRAME_GRID_PADDING (8px), so the default
     * ~46px lock teleports a just-unsnapped cell-0 window 38px right on the
     * first pointermove — the "it jumped when I grabbed it" complaint.
     */
    margin?: number;
  },
) {
  if ((e.target as HTMLElement).closest('button, input, select, textarea, a, [role="slider"]')) return;
  e.preventDefault();
  e.stopPropagation();
  const handle = e.currentTarget;
  handle.setPointerCapture(e.pointerId);

  const startX = e.clientX;
  const startY = e.clientY;
  const startPos = { ...(posRef.current ?? { x: 0, y: 0 }) };
  const prevTransition = suspendPanelTransitions(panelEl);

  if (panelEl) {
    panelEl.style.willChange = 'top, left';
  }
  const prevUserSelect = document.body.style.userSelect;
  const prevCursor = document.body.style.cursor;
  document.body.style.userSelect = 'none';
  document.body.style.cursor = 'grabbing';

  // Size + viewport read once at drag start — the panel does not resize while
  // being dragged, so per-move offsetWidth/offsetHeight reads would only force
  // extra layout passes.
  const startW = panelEl?.offsetWidth ?? 0;
  const startH = panelEl?.offsetHeight ?? 0;
  const inset = panelResizeHandleInset(true);
  const margin = opts?.margin ?? (VIEWPORT_EDGE_LOCK + inset);

  const clampFloatingPos = (next: PanelPos): PanelPos => {
    const minX = margin;
    const minY = margin;
    const maxX = window.innerWidth - margin - startW;
    const maxY = window.innerHeight - margin - startH;
    return {
      x: Math.max(minX, Math.min(next.x, maxX)),
      y: Math.max(minY, Math.min(next.y, maxY)),
    };
  };

  const loop = makeRafMoveLoop((x, y) => {
    const next = clampFloatingPos({
      x: startPos.x + x - startX,
      y: startPos.y + y - startY,
    });
    if (panelEl) {
      // Cached size, no per-frame reflow read; the viewport clamp runs on top
      // of the gesture clamp so a margin larger than the viewport can never
      // park the window off-screen.
      posRef.current = applyExplorePopupWindowPosition(panelEl, next, { w: startW, h: startH });
    } else {
      posRef.current = next;
    }
  });

  const onMove = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return;
    loop.onMove(ev.clientX, ev.clientY);
  };

  const onUp = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return;
    loop.flushSync();
    handle.releasePointerCapture(e.pointerId);
    handle.removeEventListener('pointermove', onMove);
    handle.removeEventListener('pointerup', onUp);
    handle.removeEventListener('pointercancel', onUp);
    document.body.style.userSelect = prevUserSelect;
    document.body.style.cursor = prevCursor;
    restorePanelTransitions(panelEl, prevTransition);
    if (panelEl) {
      panelEl.style.willChange = '';
    }
    setPos(posRef.current ? { ...posRef.current } : null);
  };

  handle.addEventListener('pointermove', onMove);
  handle.addEventListener('pointerup', onUp);
  handle.addEventListener('pointercancel', onUp);
}
