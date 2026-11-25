import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import {
  layoutRowWidthBudget,
  layoutMaxPanelWidthAtSiblingMins,
  resizeLayoutGivingWidthTo,
  shrinkLayoutPanelsToFit,
  clampPanelSizeForLayout,
  clampAllLayoutPanels,
  effectiveLayoutFromPreferred,
  previewContainerHeight,
  previewPlayerColumnWidth,
  panelPosAfterResize,
  healSqueezedPanelLayout,
  repairInconsistentPanelLayout,
  loadPanelLayout,
  defaultPanelLayout,
  aspectHeightForWidth,
  ownedPanelHeightSeed,
  rowPanelHeightFromPreview,
  sanitizeStoredPanelSize,
  PANEL_LAYOUT_STORAGE_KEY,
  PREVIEW_PANEL_MIN_W,
  LIVE_PANEL_MIN_W,
  URL_ASIDE_PANEL_DEFAULT,
  URL_ASIDE_TRIM_MIN_H,
  MAIN_PANEL_DEFAULT,
  EXPLORE_POPUP_Z,
  SEARCH_POPUP_Z,
  LIVE_POPUP_ACTIVE_Z,
  MODAL_Z,
  MAX_EXPLORE_POPUPS,
} from './layoutUtils';
import type { LayoutPanelBoundsInput } from './types';
import { PANEL_MIN } from './panelGeometry';

const tripleLayout = (): LayoutPanelBoundsInput => ({
  previewOpen: true,
  urlPanelAside: true,
  preview: { w: 640, h: 0 },
  urlAside: { w: 288, h: 414 },
  main: { w: 448, h: 448 },
});

describe('layoutUtils resize budget', () => {
  const innerWidth = 1600;

  beforeEach(() => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: innerWidth });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 });
  });

  afterEach(() => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1024 });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 768 });
  });

  it('lets preview grow to viewport budget by shrinking siblings', () => {
    const layout = tripleLayout();
    const budget = layoutRowWidthBudget(layout);
    const previewMax = layoutMaxPanelWidthAtSiblingMins('preview', layout);
    expect(previewMax).toBe(budget - PANEL_MIN.w - PANEL_MIN.w);

    const fitted = resizeLayoutGivingWidthTo(layout, 'preview', previewMax);
    const total = fitted.preview.w + fitted.urlAside.w + fitted.main.w;
    expect(total).toBeLessThanOrEqual(budget);
    expect(fitted.preview.w).toBe(previewMax);
    expect(fitted.urlAside.w).toBe(PANEL_MIN.w);
    expect(fitted.main.w).toBe(PANEL_MIN.w);
  });

  it('keeps the row within budget after proportional shrink', () => {
    const layout = tripleLayout();
    const budget = layoutRowWidthBudget(layout);
    const blown = {
      ...layout,
      preview: { w: 1200, h: 0 },
      urlAside: { w: 500, h: 414 },
      main: { w: 500, h: 448 },
    };
    const fitted = shrinkLayoutPanelsToFit(blown);
    const total = fitted.preview.w + fitted.urlAside.w + fitted.main.w;
    expect(total).toBeLessThanOrEqual(budget);
    expect(fitted.preview.w).toBeGreaterThanOrEqual(PREVIEW_PANEL_MIN_W);
  });

  it('accounts for triple-panel gaps in the budget', () => {
    const layout = tripleLayout();
    const budget = layoutRowWidthBudget(layout);
    const previewMax = layoutMaxPanelWidthAtSiblingMins('preview', layout);
    expect(previewMax + PANEL_MIN.w + PANEL_MIN.w).toBe(budget);
  });

  it('restores sibling widths when the drag reverses (preferred widths)', () => {
    const layout = tripleLayout();
    const budget = layoutRowWidthBudget(layout);
    const preferred = { urlAside: layout.urlAside.w, main: layout.main.w };
    const startW = layout.preview.w;

    // Drag preview wider: siblings shrink below their start widths.
    const grown = resizeLayoutGivingWidthTo(layout, 'preview', startW + 400, preferred);
    expect(grown.preview.w).toBeGreaterThan(startW);
    expect(grown.urlAside.w + grown.main.w).toBeLessThan(layout.urlAside.w + layout.main.w);
    expect(grown.preview.w + grown.urlAside.w + grown.main.w).toBeLessThanOrEqual(budget);

    // Drag back to the start width: siblings return to their exact start widths.
    // Chained from `grown` — a restore computed from the fresh fixture would
    // pass even without the `preferred` logic (old code: no-op early return).
    // resizeLayoutGivingWidthTo drops the visibility flags in its return, so
    // re-add them (production handlers pass the drag-start snapshot instead).
    const chained = { ...grown, previewOpen: true, urlPanelAside: true };
    const restored = resizeLayoutGivingWidthTo(chained, 'preview', startW, preferred);
    expect(restored.preview.w).toBe(startW);
    expect(restored.urlAside.w).toBe(layout.urlAside.w);
    expect(restored.main.w).toBe(layout.main.w);

    // Drag narrower than start: siblings stay at preferred (never exceed start).
    const shrunk = resizeLayoutGivingWidthTo(chained, 'preview', startW - 120, preferred);
    expect(shrunk.urlAside.w).toBe(layout.urlAside.w);
    expect(shrunk.main.w).toBe(layout.main.w);
  });

  it('still clamps siblings to mins when the target takes the whole budget', () => {
    const layout = tripleLayout();
    const budget = layoutRowWidthBudget(layout);
    const preferred = { urlAside: layout.urlAside.w, main: layout.main.w };
    const previewMax = layoutMaxPanelWidthAtSiblingMins('preview', layout);
    const fitted = resizeLayoutGivingWidthTo(layout, 'preview', previewMax + 500, preferred);
    // Exact values: the target clamps to max-at-mins and both siblings hit min.
    // Inequality assertions pass on the old ratchet code too ({996, 214, 269}).
    expect(fitted.preview.w).toBe(previewMax);
    expect(fitted.urlAside.w).toBe(PANEL_MIN.w);
    expect(fitted.main.w).toBe(PANEL_MIN.w);
    expect(fitted.preview.w + fitted.urlAside.w + fitted.main.w).toBeLessThanOrEqual(budget);
  });

  it('clamps live panel width to min 320 / default 480 at sibling mins', () => {
    const layout: LayoutPanelBoundsInput = {
      ...tripleLayout(),
      previewOpen: true,
      liveOpen: true,
      preview: { w: 480, h: 0 },
      live: { w: 480, h: 0 },
    };
    const budget = layoutRowWidthBudget(layout);

    const liveMax = layoutMaxPanelWidthAtSiblingMins('live', layout);
    expect(liveMax).toBe(budget - PANEL_MIN.w - PANEL_MIN.w);

    // Too narrow → clamped up to 320.
    const tiny = resizeLayoutGivingWidthTo(layout, 'live', 100);
    expect(tiny.live?.w).toBe(320);
    // Too wide → clamped down to max at sibling mins, row stays in budget.
    const wide = resizeLayoutGivingWidthTo(layout, 'live', 10_000);
    const total = wide.live!.w + wide.urlAside.w + wide.main.w;
    expect(total).toBeLessThanOrEqual(budget);
    expect(wide.live?.w).toBe(liveMax);
    expect(wide.urlAside.w).toBe(PANEL_MIN.w);
    expect(wide.main.w).toBe(PANEL_MIN.w);
  });

  it('restores live width after a drag without letting preview mirror drift', () => {
    const layout: LayoutPanelBoundsInput = {
      ...tripleLayout(),
      previewOpen: true,
      liveOpen: true,
      preview: { w: 480, h: 0 },
      live: { w: 480, h: 0 },
    };
    const budget = layoutRowWidthBudget(layout);

    // Drag the live panel toward the urlAside edge.
    const fitted = resizeLayoutGivingWidthTo(layout, 'live', 560);
    expect(fitted.live?.w).toBe(560);
    expect(fitted.preview.w).toBe(560); // preview mirrors the live slot
    const total = fitted.live!.w + fitted.urlAside.w + fitted.main.w;
    expect(total).toBeLessThanOrEqual(budget);

    // Shrink the main panel afterwards still fits the row.
    const afterMain = resizeLayoutGivingWidthTo(
      { ...layout, preview: { w: fitted.live!.w, h: 0 }, live: { w: fitted.live!.w, h: 0 } },
      'main',
      700,
    );
    const total2 = afterMain.live!.w + afterMain.urlAside.w + afterMain.main.w;
    expect(total2).toBeLessThanOrEqual(budget);
  });

  it('heals min-parked panels from the pre-owned resize bug (visual + owned)', () => {
    // Legacy polluted layout: urlAside parked at min while the row has slack.
    const polluted = {
      previewPanelWidth: 680,
      urlAside: { w: PANEL_MIN.w, h: 620 },
      main: { w: 468, h: 620 },
    };
    const healed = healSqueezedPanelLayout(polluted);
    // Owned resets to the default shape so a reverse drag restores it.
    expect(healed.owned.urlAside).toBeGreaterThan(PANEL_MIN.w);
    // Visual grows back now because the row has slack.
    expect(healed.urlAside.w).toBeGreaterThan(PANEL_MIN.w);
    // Total still fits the budget.
    const budget = layoutRowWidthBudget({
      previewOpen: true,
      urlPanelAside: true,
      preview: { w: healed.previewPanelWidth, h: 0 },
      urlAside: healed.urlAside,
      main: healed.main,
    });
    expect(healed.previewPanelWidth + healed.urlAside.w + healed.main.w).toBeLessThanOrEqual(budget);
  });

  it('does not heal deliberate narrow panels above min', () => {
    const layout = {
      previewPanelWidth: 640,
      urlAside: { w: 250, h: 414 }, // narrow but above min — user's own choice
      main: { w: 448, h: 448 },
      owned: { preview: 640, urlAside: 250, main: 448 },
    };
    const healed = healSqueezedPanelLayout(layout);
    expect(healed.owned.urlAside).toBe(250);
    expect(healed.urlAside.w).toBe(250);
  });

  it('keeps a genuinely full row squeezed visually but resets the owned restore target', () => {
    // Preview maxed at sibling mins: row has zero slack — the squeeze is real.
    const layout = {
      previewPanelWidth: 1000, // budget(1480) - 240 - 240 at the new mins
      urlAside: { w: PANEL_MIN.w, h: 620 },
      main: { w: PANEL_MIN.w, h: 620 },
    };
    const healed = healSqueezedPanelLayout(layout);
    // Visual stays squeezed (no slack), owned resets so a reverse drag restores.
    expect(healed.urlAside.w).toBe(PANEL_MIN.w);
    expect(healed.main.w).toBe(PANEL_MIN.w);
    expect(healed.owned.urlAside).toBeGreaterThan(PANEL_MIN.w);
    expect(healed.owned.main).toBeGreaterThan(PANEL_MIN.w);
  });

  it('preserves deliberate exact-min drags when owned exists', () => {
    // New-code data: the user dragged the preview to its minimum on purpose —
    // drag-end wrote owned == min. The heal must NOT reset it on reload.
    const layout = {
      previewPanelWidth: PREVIEW_PANEL_MIN_W,
      urlAside: { w: PANEL_MIN.w, h: 437 },
      main: { w: PANEL_MIN.w, h: 437 },
      owned: { preview: PREVIEW_PANEL_MIN_W, urlAside: PANEL_MIN.w, main: PANEL_MIN.w },
    };
    const healed = healSqueezedPanelLayout(layout);
    expect(healed.previewPanelWidth).toBe(PREVIEW_PANEL_MIN_W);
    expect(healed.urlAside.w).toBe(PANEL_MIN.w);
    expect(healed.owned.preview).toBe(PREVIEW_PANEL_MIN_W);
    expect(healed.owned.main).toBe(PANEL_MIN.w);
  });

  it('enforces raised minimum widths on every clamp path', () => {
    // The whole point of the panel-min feature: urlAside/main never below 240,
    // preview never below 280, live never below 320. These exact values are
    // mirrored by e2e/repro-resize-full.mjs (main agent updates it on merge).
    expect(PANEL_MIN.w).toBe(240);
    expect(PREVIEW_PANEL_MIN_W).toBe(280);
    expect(LIVE_PANEL_MIN_W).toBe(320);
    // Triple layout at 1600x900: 280 + 240 + 240 fits the row budget easily.
    expect(PREVIEW_PANEL_MIN_W + PANEL_MIN.w + PANEL_MIN.w).toBeLessThanOrEqual(layoutRowWidthBudget(tripleLayout()));
  });

  it('never lets urlAside/main drop below the min during a drag', () => {
    const layout = tripleLayout();
    expect(resizeLayoutGivingWidthTo(layout, 'main', 1).main.w).toBe(PANEL_MIN.w);
    expect(resizeLayoutGivingWidthTo(layout, 'main', 1).urlAside.w).toBeGreaterThanOrEqual(PANEL_MIN.w);
    expect(resizeLayoutGivingWidthTo(layout, 'urlAside', 1).urlAside.w).toBe(PANEL_MIN.w);
    expect(resizeLayoutGivingWidthTo(layout, 'preview', 1).preview.w).toBe(PREVIEW_PANEL_MIN_W);
    // Drag the target past the pointer (desiredW huge) still floors siblings at min.
    const maxed = resizeLayoutGivingWidthTo(layout, 'main', 10_000);
    expect(maxed.main.w).toBe(layoutMaxPanelWidthAtSiblingMins('main', layout));
    expect(maxed.urlAside.w).toBe(PANEL_MIN.w);
    expect(maxed.preview.w).toBe(PREVIEW_PANEL_MIN_W);
  });

  it('shrinkLayoutPanelsToFit never renders a panel below its min', () => {
    // A row blown way past the budget floors every panel at its own min.
    const blown = {
      ...tripleLayout(),
      preview: { w: 4000, h: 0 },
      urlAside: { w: 4000, h: 414 },
      main: { w: 4000, h: 448 },
    };
    const fitted = shrinkLayoutPanelsToFit(blown);
    expect(fitted.preview.w).toBeGreaterThanOrEqual(PREVIEW_PANEL_MIN_W);
    expect(fitted.urlAside.w).toBeGreaterThanOrEqual(PANEL_MIN.w);
    expect(fitted.main.w).toBeGreaterThanOrEqual(PANEL_MIN.w);
    expect(fitted.preview.w + fitted.urlAside.w + fitted.main.w).toBeLessThanOrEqual(layoutRowWidthBudget(blown));
  });

  it('clampPanelSizeForLayout floors width at the panel min', () => {
    const layout = tripleLayout();
    const main = clampPanelSizeForLayout('main', { w: 30, h: 40 }, layout);
    expect(main.w).toBe(PANEL_MIN.w);
    expect(main.h).toBe(PANEL_MIN.h);
    const urlAside = clampPanelSizeForLayout('urlAside', { w: 0, h: 0 }, layout);
    expect(urlAside.w).toBe(PANEL_MIN.w);
    expect(urlAside.h).toBe(URL_ASIDE_TRIM_MIN_H);
  });

  it('grows urlAside back toward its aspect target when the squeeze releases', () => {
    const layout = tripleLayout();
    const preferred = { urlAside: layout.urlAside.w, main: layout.main.w };
    const previewMax = layoutMaxPanelWidthAtSiblingMins('preview', layout);
    // Squeeze: the preview drag grows to max-at-sibling-mins; urlAside (and
    // main) park at their minimums.
    const squeezed = resizeLayoutGivingWidthTo(layout, 'preview', previewMax, preferred);
    expect(squeezed.urlAside.w).toBe(PANEL_MIN.w);
    expect(squeezed.main.w).toBe(PANEL_MIN.w);
    // Release: the preview drag returns to its start width; urlAside grows
    // back toward its aspect-consistent (default) width instead of staying
    // thin — even when its owned width was parked at the minimum.
    const released = resizeLayoutGivingWidthTo(
      { ...squeezed, previewOpen: true, urlPanelAside: true },
      'preview',
      layout.preview.w,
      preferred,
    );
    expect(released.urlAside.w).toBe(URL_ASIDE_PANEL_DEFAULT.w);
    expect(released.main.w).toBe(MAIN_PANEL_DEFAULT.w);
    expect(released.preview.w + released.urlAside.w + released.main.w).toBeLessThanOrEqual(
      layoutRowWidthBudget(layout),
    );

    // Same release with urlAside's OWNED width parked thin (a previous drag
    // wrote owned == min): the slack-grow still heals it back to the aspect
    // target — the "permanently-thin" case from the diagnosis.
    const thinOwned = resizeLayoutGivingWidthTo(
      { ...squeezed, previewOpen: true, urlPanelAside: true },
      'preview',
      layout.preview.w,
      { urlAside: PANEL_MIN.w, main: layout.main.w },
    );
    expect(thinOwned.urlAside.w).toBe(URL_ASIDE_PANEL_DEFAULT.w);
  });

  it('does not slack-grow the panel the user is actively dragging', () => {
    const layout = tripleLayout();
    const preferred = { urlAside: layout.urlAside.w, main: layout.main.w };
    // A deliberate narrow drag of urlAside itself sticks at the min even
    // though the row has slack — the slack-grow only heals squeezed SIBLINGS.
    const narrow = resizeLayoutGivingWidthTo(layout, 'urlAside', PANEL_MIN.w, preferred);
    expect(narrow.urlAside.w).toBe(PANEL_MIN.w);
    expect(narrow.main.w).toBe(MAIN_PANEL_DEFAULT.w);
  });

  it('returns urlAside height toward its aspect target when the preview shrinks (two-way sync)', () => {
    // The owned height seeds from the stored (default) shape and is NOT
    // rewritten when a sibling squeeze parks the panel at min width.
    const ownedH = ownedPanelHeightSeed(
      'urlAside',
      URL_ASIDE_PANEL_DEFAULT.w,
      URL_ASIDE_PANEL_DEFAULT.h,
    );
    expect(ownedH).toBe(URL_ASIDE_PANEL_DEFAULT.h);
    // Squeeze: preview wide (1200px → 675 tall at 16:9) — the panel follows.
    const grown = rowPanelHeightFromPreview(ownedH, 675, 9999, PANEL_MIN.h);
    expect(grown).toBe(675);
    // Release: preview back to 533px (300 tall) — the panel falls back toward
    // its aspect target (414 = the 288:414 ratio height) instead of staying
    // tall at the ratcheted value.
    const released = rowPanelHeightFromPreview(ownedH, 300, 9999, PANEL_MIN.h);
    expect(released).toBeLessThan(grown);
    expect(released).toBe(aspectHeightForWidth('urlAside', URL_ASIDE_PANEL_DEFAULT.w));
    // A deliberate tall S-edge drag keeps its height (owned wins over preview).
    expect(rowPanelHeightFromPreview(600, 300, 9999, PANEL_MIN.h)).toBe(600);
    // The min clamp still holds when both preview and owned height are tiny.
    expect(rowPanelHeightFromPreview(PANEL_MIN.h, 50, 9999, PANEL_MIN.h)).toBe(PANEL_MIN.h);
  });

  it('seeds owned heights capped at the aspect target so ratcheted loads heal', () => {
    // Pre-fix one-way sync persisted a tall ratcheted height (620) at min width.
    expect(ownedPanelHeightSeed('urlAside', PANEL_MIN.w, 620)).toBe(
      aspectHeightForWidth('urlAside', PANEL_MIN.w),
    );
    // Main heals toward its square default.
    expect(ownedPanelHeightSeed('main', MAIN_PANEL_DEFAULT.w, 675)).toBe(MAIN_PANEL_DEFAULT.h);
    // Deliberate short heights are preserved (never grown by the seed).
    expect(ownedPanelHeightSeed('main', MAIN_PANEL_DEFAULT.w, 300)).toBe(300);
  });

  it('effective layout never renders a panel below its min width', () => {
    const preferred = {
      previewPanelWidth: 100,
      urlAside: { w: 50, h: 100 },
      main: { w: 60, h: 100 },
      livePanelWidth: 480,
    };
    const effective = effectiveLayoutFromPreferred(
      preferred,
      { previewOpen: true, urlPanelAside: true },
    );
    expect(effective.preview.w).toBeGreaterThanOrEqual(PREVIEW_PANEL_MIN_W);
    expect(effective.urlAside.w).toBeGreaterThanOrEqual(PANEL_MIN.w);
    expect(effective.main.w).toBeGreaterThanOrEqual(PANEL_MIN.w);
    // Preferred inputs stay untouched (persistence contract).
    expect(preferred.urlAside.w).toBe(50);
  });

  it('distributes triple-panel overflow proportionally (no 240/240 sibling collapse)', () => {
    // Reproduced on-enter collapse: saved widths 867/428/504 on a 1365px
    // window rendered 765/240/240 — both siblings floored at PANEL_MIN.w
    // because the greedy per-panel clamps ran before the fit. The overflow
    // must scale EVERY panel by budget/total instead.
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1365 });
    const layout: LayoutPanelBoundsInput = {
      previewOpen: true,
      urlPanelAside: true,
      preview: { w: 867, h: 0 },
      urlAside: { w: 428, h: 414 },
      main: { w: 504, h: 448 },
    };
    const budget = layoutRowWidthBudget(layout);
    const scale = budget / (867 + 428 + 504);
    const fitted = clampAllLayoutPanels(layout);
    // Exactly the proportional floor for every panel (the old greedy code
    // produced 765/240/240 — urlAside/main parked at PANEL_MIN.w).
    expect(fitted.preview.w).toBe(Math.floor(867 * scale));
    expect(fitted.urlAside.w).toBe(Math.floor(428 * scale));
    expect(fitted.main.w).toBe(Math.floor(504 * scale));
    // NO panel lands at its minimum while a sibling sits far above it.
    expect(fitted.urlAside.w).toBeGreaterThan(PANEL_MIN.w);
    expect(fitted.main.w).toBeGreaterThan(PANEL_MIN.w);
    expect(fitted.preview.w).toBeGreaterThan(PREVIEW_PANEL_MIN_W);
    expect(fitted.preview.w + fitted.urlAside.w + fitted.main.w).toBeLessThanOrEqual(budget);
  });

  it('renders a narrow triple row proportionally through the effective path', () => {
    // tripleLayout (640/288/448) on a viewport too narrow for the desired row:
    // every panel scales by budget/total, none collapses to its minimum.
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1365 });
    const layout = tripleLayout();
    const budget = layoutRowWidthBudget(layout);
    const scale = budget / (layout.preview.w + layout.urlAside.w + layout.main.w);
    const effective = effectiveLayoutFromPreferred(
      {
        previewPanelWidth: layout.preview.w,
        urlAside: layout.urlAside,
        main: layout.main,
      },
      { previewOpen: true, urlPanelAside: true },
    );
    expect(effective.preview.w).toBe(Math.floor(layout.preview.w * scale));
    expect(effective.urlAside.w).toBe(Math.floor(layout.urlAside.w * scale));
    expect(effective.main.w).toBe(Math.floor(layout.main.w * scale));
    expect(effective.urlAside.w).toBeGreaterThan(PANEL_MIN.w);
    expect(effective.main.w).toBeGreaterThan(PANEL_MIN.w);
    expect(effective.preview.w).toBeGreaterThan(PREVIEW_PANEL_MIN_W);
    expect(effective.preview.w + effective.urlAside.w + effective.main.w).toBeLessThanOrEqual(budget);
  });

  it('keeps preview-only rows collapse-free (no urlAside sibling)', () => {
    // Single-panel regression guard: with the URL panel absent, the preview is
    // bounded by the row cap (budget minus main's minimum) and main never
    // collapses to a PANEL_MIN.w strip.
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1365 });
    const layout: LayoutPanelBoundsInput = {
      previewOpen: true,
      urlPanelAside: false,
      preview: { w: 867, h: 0 },
      urlAside: { w: 288, h: 414 },
      main: { w: 504, h: 448 },
    };
    const fitted = clampAllLayoutPanels(layout);
    const budget = layoutRowWidthBudget(layout);
    expect(fitted.preview.w).toBeGreaterThanOrEqual(PREVIEW_PANEL_MIN_W);
    expect(fitted.preview.w).toBeLessThanOrEqual(
      layoutMaxPanelWidthAtSiblingMins('preview', layout),
    );
    expect(fitted.main.w).toBeGreaterThan(PANEL_MIN.w);
    expect(fitted.preview.w + fitted.main.w).toBeLessThanOrEqual(budget);
  });
});

describe('panelPosAfterResize (live popup west/north edges)', () => {
  const viewport = { w: 1920, h: 1080 };

  it('keeps the west edge fixed when growing to the east', () => {
    const p = panelPosAfterResize('e', { x: 100, y: 50 }, { w: 480, h: 320 }, { w: 640, h: 320 }, viewport);
    expect(p).toEqual({ x: 100, y: 50 });
  });

  it('moves the popup left when growing from the west edge (west edge fixed)', () => {
    const p = panelPosAfterResize('w', { x: 400, y: 50 }, { w: 480, h: 320 }, { w: 640, h: 320 }, viewport);
    expect(p).toEqual({ x: 240, y: 50 }); // 400 + (480-640): right edge stays at 880
  });

  it('moves the popup up when growing from the north edge (north edge fixed)', () => {
    const p = panelPosAfterResize('n', { x: 100, y: 300 }, { w: 480, h: 320 }, { w: 480, h: 420 }, viewport);
    expect(p).toEqual({ x: 100, y: 200 }); // 300 + (320-420): bottom edge stays at 620
  });

  it('moves the popup right when shrinking from the west edge (right edge fixed)', () => {
    const p = panelPosAfterResize('w', { x: 8, y: 50 }, { w: 480, h: 320 }, { w: 320, h: 320 }, viewport);
    expect(p.x).toBe(168); // 8 + (480-320): right edge stays at 488
  });

  it('clamps when growing from the west edge past the on-screen margin', () => {
    const p = panelPosAfterResize('w', { x: 8, y: 50 }, { w: 480, h: 320 }, { w: 640, h: 320 }, viewport);
    expect(p.x).toBe(8); // -60 would leave the screen; stays at the margin
  });

  it('clamps x when the viewport is too small to fit the size at the start pos', () => {
    const p = panelPosAfterResize('e', { x: 1900, y: 50 }, { w: 480, h: 320 }, { w: 480, h: 320 }, viewport);
    expect(p.x).toBe(1920 - 480 - 8);
  });
});

describe('floating-window z-ladder contract', () => {
  it('every floating window shares ONE ladder base (players + search popups)', () => {
    // EXPLORE_POPUP_Z and SEARCH_POPUP_Z are the same base on purpose: a
    // popup spawned or clicked later always gets a higher rank than the
    // search panel, so it paints above it (root-cause guard for the
    // "spawned window behind the file-search panel" bug).
    expect(SEARCH_POPUP_Z).toBe(EXPLORE_POPUP_Z);
  });

  it('unranked constants sit above the ladder and modals above everything', () => {
    // Ladder ranks = EXPLORE_POPUP_Z + rank (rank >= 0).
    expect(LIVE_POPUP_ACTIVE_Z).toBe(EXPLORE_POPUP_Z + MAX_EXPLORE_POPUPS + 1);
    expect(LIVE_POPUP_ACTIVE_Z).toBeGreaterThan(SEARCH_POPUP_Z);
    // Modals spawn above the ladder and the needle glance.
    expect(MODAL_Z).toBeGreaterThan(LIVE_POPUP_ACTIVE_Z);
    expect(MODAL_Z).toBeGreaterThan(SEARCH_POPUP_Z);
  });
});

describe('previewContainerHeight aspect constraint', () => {
  it('caps a stale tall frozen height so a 16:9 panel stays landscape', () => {
    // Frozen height left over from a shorts/wide session can exceed what the
    // current width can hold → capped at width minus chrome.
    expect(previewContainerHeight(604, 500, 16 / 9, 120)).toBe(380);
    expect(previewContainerHeight(604, 640, 16 / 9, 120)).toBe(520);
    // A picked height that already fits the width is preserved unchanged.
    expect(previewContainerHeight(360, 640, 16 / 9, 120)).toBe(360);
  });

  it('uses the video-fit height when nothing is frozen yet', () => {
    expect(previewContainerHeight(0, 640, 16 / 9, 120)).toBe(360);
    expect(previewContainerHeight(0, 280, 16 / 9, 120)).toBe(158);
  });

  it('never lets a landscape card exceed its width (16:9 or wider)', () => {
    for (const w of [280, 320, 480, 640, 960]) {
      for (const aspect of [16 / 9, 21 / 9]) {
        const h = previewContainerHeight(w * 2, w, aspect, 120);
        expect(h).toBeLessThanOrEqual(w); // container
        expect(h + 120).toBeLessThanOrEqual(w); // whole card incl. chrome
      }
    }
  });

  it('preserves the tall panel for portrait shorts media', () => {
    // 9:16 shorts: height > width is correct and the picked height wins.
    expect(previewContainerHeight(500, 280, 9 / 16, 120)).toBe(500);
    expect(previewContainerHeight(0, 280, 9 / 16, 120)).toBe(498);
    // Never collapse below the video-fit height.
    expect(previewContainerHeight(300, 280, 9 / 16, 120)).toBe(498);
  });
});

describe('repairInconsistentPanelLayout — persistent squeezed-layout recovery', () => {
  const ROOMY_W = 1600;
  const ROOMY_H = 900;

  const setViewport = (w: number, h: number) => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: w });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: h });
  };

  afterEach(() => {
    // Restore the file-wide default so sibling describes never inherit a test viewport.
    setViewport(1024, 768);
  });

  const squeezedAllMin = () => ({
    previewPanelWidth: PREVIEW_PANEL_MIN_W,
    urlAside: { w: PANEL_MIN.w, h: 480 },
    main: { w: PANEL_MIN.w, h: 448 },
    owned: { preview: PREVIEW_PANEL_MIN_W, urlAside: PANEL_MIN.w, main: PANEL_MIN.w },
  });

  it('repairs an all-min owned row to the defaults on a roomy viewport', () => {
    setViewport(ROOMY_W, ROOMY_H);
    const defaults = defaultPanelLayout();
    // Sanity: the roomy viewport actually fits the default row (guard precondition).
    expect(
      defaults.previewPanelWidth + defaults.urlAside.w + defaults.main.w,
    ).toBeLessThanOrEqual(layoutRowWidthBudget({ previewOpen: true, urlPanelAside: true, preview: { w: defaults.previewPanelWidth, h: 0 }, urlAside: defaults.urlAside, main: defaults.main }));

    const repaired = repairInconsistentPanelLayout(squeezedAllMin());
    expect(repaired.previewPanelWidth).toBe(defaults.previewPanelWidth);
    expect(repaired.urlAside).toEqual(defaults.urlAside);
    expect(repaired.main).toEqual(defaults.main);
    expect(repaired.owned).toEqual(defaults.owned);
    expect(repaired.previewPanelWidth).toBeGreaterThan(PREVIEW_PANEL_MIN_W);
    expect(repaired.urlAside.w).toBeGreaterThan(PANEL_MIN.w);
    expect(repaired.main.w).toBeGreaterThan(PANEL_MIN.w);
  });

  it('repairs an owned sum below 60% of the row budget on a roomy viewport', () => {
    setViewport(ROOMY_W, ROOMY_H);
    // Not all-min (preview 350 > 281, main 260 > 241) but the owned sum
    // (850) is under 0.6 * budget(1480) = 888 — a squeeze artifact.
    const layout = {
      previewPanelWidth: 350,
      urlAside: { w: 240, h: 480 },
      main: { w: 260, h: 448 },
      owned: { preview: 350, urlAside: 240, main: 260 },
    };
    const budget = layoutRowWidthBudget({ previewOpen: true, urlPanelAside: true, preview: { w: layout.previewPanelWidth, h: 0 }, urlAside: layout.urlAside, main: layout.main });
    expect(layout.owned.preview + layout.owned.urlAside + layout.owned.main).toBeLessThan(0.6 * budget);

    const defaults = defaultPanelLayout();
    const repaired = repairInconsistentPanelLayout(layout);
    expect(repaired.previewPanelWidth).toBe(defaults.previewPanelWidth);
    expect(repaired.urlAside.w).toBe(defaults.urlAside.w);
    expect(repaired.main.w).toBe(defaults.main.w);
    expect(repaired.owned).toEqual(defaults.owned);
  });

  it('leaves a healthy custom layout untouched', () => {
    setViewport(ROOMY_W, ROOMY_H);
    const layout = {
      previewPanelWidth: 500,
      urlAside: { w: 350, h: 480 },
      main: { w: 600, h: 448 },
      owned: { preview: 500, urlAside: 350, main: 600 },
    };
    expect(repairInconsistentPanelLayout(layout)).toBe(layout);
  });

  it('leaves a single min-parked panel untouched when the row is otherwise healthy', () => {
    setViewport(ROOMY_W, ROOMY_H);
    const layout = {
      previewPanelWidth: 640,
      urlAside: { w: PANEL_MIN.w, h: 480 },
      main: { w: 600, h: 448 },
      owned: { preview: 640, urlAside: PANEL_MIN.w, main: 600 },
    };
    expect(repairInconsistentPanelLayout(layout)).toBe(layout);
  });

  it('never repairs on a small viewport that cannot fit the defaults', () => {
    setViewport(1024, 768);
    const allMin = squeezedAllMin();
    const budget = layoutRowWidthBudget({ previewOpen: true, urlPanelAside: true, preview: { w: allMin.previewPanelWidth, h: 0 }, urlAside: allMin.urlAside, main: allMin.main });
    const defaults = defaultPanelLayout();
    // Sanity: the small viewport genuinely cannot fit the default row.
    expect(defaults.previewPanelWidth + defaults.urlAside.w + defaults.main.w).toBeGreaterThan(budget);

    const layout = squeezedAllMin();
    expect(repairInconsistentPanelLayout(layout)).toBe(layout);
  });

  it('keeps a sane livePanelWidth across the repair (live popup is not part of the row)', () => {
    setViewport(ROOMY_W, ROOMY_H);
    const repaired = repairInconsistentPanelLayout({
      ...squeezedAllMin(),
      livePanelWidth: 800,
    });
    expect(repaired.livePanelWidth).toBe(800);
  });

  it('loadPanelLayout repairs a squeezed persisted layout at boot', () => {
    setViewport(ROOMY_W, ROOMY_H);
    localStorage.clear();
    localStorage.setItem(PANEL_LAYOUT_STORAGE_KEY, JSON.stringify(squeezedAllMin()));
    try {
      const loaded = loadPanelLayout();
      const defaults = defaultPanelLayout();
      expect(loaded.previewPanelWidth).toBe(defaults.previewPanelWidth);
      expect(loaded.urlAside.w).toBe(defaults.urlAside.w);
      expect(loaded.main.w).toBe(defaults.main.w);
      expect(loaded.owned).toEqual(defaults.owned);
    } finally {
      localStorage.clear();
    }
  });
});

describe('previewPlayerColumnWidth — chat attached to the player row', () => {
  // Card = p-4 (16/side) + border-2 (2/side) + row gap-2 (8) = 44 fixed.
  it('reserves the card chrome and the attached chat footprint', () => {
    // No chat (collapsed strip 28): 640 - 44 - 28.
    expect(previewPlayerColumnWidth(640, 28)).toBe(568);
    // Chat open at its rendered width: 640 - 44 - 316.
    expect(previewPlayerColumnWidth(640, 316)).toBe(280);
  });

  it('never goes negative when the chat overfills the card', () => {
    expect(previewPlayerColumnWidth(280, 320)).toBe(0);
  });

  it('keeps a landscape player landscape while the chat is attached', () => {
    // 640px card with the chat open at its max cap (640 - 280 - 8 - 36 = 316):
    // the container height derived from the REMAINING column width (280) must
    // stay <= the column width — never the portrait box the card-width math
    // produced (previewContainerHeight(frozen, 640, ...) = 360 > 280).
    const colW = previewPlayerColumnWidth(640, 316);
    const h = previewContainerHeight(0, colW, 16 / 9, 120);
    expect(h).toBe(158);
    expect(h).toBeLessThanOrEqual(colW);
    expect(h + 120).toBeLessThanOrEqual(640); // whole card stays landscape
  });

  it('grows the player back when the chat collapses', () => {
    const colOpen = previewPlayerColumnWidth(640, 316);
    const colClosed = previewPlayerColumnWidth(640, 28);
    expect(previewContainerHeight(0, colOpen, 16 / 9, 120)).toBeLessThan(
      previewContainerHeight(0, colClosed, 16 / 9, 120),
    );
    expect(previewContainerHeight(0, colClosed, 16 / 9, 120)).toBe(320);
  });
});

describe('sanitizeStoredPanelSize heals a floor-parked height', () => {
  it('raises a 180 px main card to the default shape and leaves a deliberate height alone', () => {
    // One session in a short window clamped every card to PANEL_MIN.h and
    // persisted it; the next boot rendered a slab whose flex-1 content was
    // 0 px tall (measured 2026-11-24: URL tab body vanished at main.h 180).
    const healed = sanitizeStoredPanelSize({ w: 722, h: 180 }, MAIN_PANEL_DEFAULT, 'main');
    expect(healed.h).toBeGreaterThan(PANEL_MIN.h);
    expect(healed.h).toBeLessThanOrEqual(MAIN_PANEL_DEFAULT.h);
    expect(sanitizeStoredPanelSize({ w: 722, h: 360 }, MAIN_PANEL_DEFAULT, 'main').h).toBe(360);
  });
});
