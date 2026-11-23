/**
 * Legibility preferences — the owner's own order (2026-11-23): a Settings
 * section where he can enlarge "qualquer texto" and improve contrast "de
 * diversos lugares do vodrip", picker-style, with a preview that is faithful
 * to the real surface and updates in REAL TIME.
 *
 * Two rules make that cheap enough to be live:
 *
 * 1. A change writes CSS custom properties. No React subtree re-renders, no
 *    layout measurement loop — the browser repaints in place.
 * 2. Every surface that honours a variable asks for ONE number. The chat rows
 *    and the transcript cues multiply their own fixed row height by it, so a
 *    bigger font never clips inside a virtualized list (that is the bug a
 *    pure `zoom` would have introduced).
 */

export type A11yContrast = 'normal' | 'high' | 'max';

export interface A11yPrefs {
  /** Everything the app renders, in rem steps. */
  text: number;
  /** Chat rows (live + archive preview). */
  chat: number;
  /** Transcript / caption cues. */
  transcript: number;
  /** Archive search hits. */
  search: number;
  contrast: A11yContrast;
}

export const A11Y_MIN = 0.85;
export const A11Y_MAX = 1.6;
/** 5 % steps: fine enough to feel like a picker, coarse enough to be stable. */
export const A11Y_STEP = 0.05;

export const DEFAULT_A11Y: A11yPrefs = {
  text: 1,
  chat: 1,
  transcript: 1,
  search: 1,
  contrast: 'normal',
};

const clamp = (value: number): number => {
  if (!Number.isFinite(value)) return 1;
  const snapped = Math.round(value / A11Y_STEP) * A11Y_STEP;
  return Math.min(A11Y_MAX, Math.max(A11Y_MIN, Math.round(snapped * 100) / 100));
};

/** Tolerant of a missing/older backend: unknown fields fall back to default,
 *  numbers are clamped AND snapped so a hand-edited settings file cannot park
 *  the UI at 7.3×. */
export function normalizeA11y(raw: unknown): A11yPrefs {
  if (!raw || typeof raw !== 'object') return { ...DEFAULT_A11Y };
  const src = raw as Partial<Record<keyof A11yPrefs, unknown>>;
  const contrast: A11yContrast =
    src.contrast === 'high' || src.contrast === 'max' ? src.contrast : 'normal';
  return {
    text: clamp(Number(src.text)),
    chat: clamp(Number(src.chat)),
    transcript: clamp(Number(src.transcript)),
    search: clamp(Number(src.search)),
    contrast,
  };
}

/** True when the prefs differ from the defaults — used to show "reset". */
export function isDefaultA11y(prefs: A11yPrefs): boolean {
  return (
    prefs.text === 1 &&
    prefs.chat === 1 &&
    prefs.transcript === 1 &&
    prefs.search === 1 &&
    prefs.contrast === 'normal'
  );
}

const CSS_VAR: Record<Exclude<keyof A11yPrefs, 'contrast'>, string> = {
  text: '--a11y-text',
  chat: '--a11y-chat',
  transcript: '--a11y-transcript',
  search: '--a11y-search',
};

/** Fired after `applyA11y` writes the variables, so the few surfaces that must
 *  re-layout (virtualized rows multiply their row height) can read the new
 *  number without a global state store. */
export const A11Y_CHANGED_EVENT = 'vodrip:a11y-changed';

/** Apply to any element. `<html>` for the live app; a preview column passes
 *  its own root, which is what makes "now vs after" exact — the preview runs
 *  the SAME variables the real surfaces read. */
export function applyA11y(prefs: A11yPrefs, root: HTMLElement | null = null): void {
  if (typeof document === 'undefined') return;
  const el = root ?? document.documentElement;
  for (const key of Object.keys(CSS_VAR) as Array<keyof typeof CSS_VAR>) {
    el.style.setProperty(CSS_VAR[key], String(prefs[key]));
  }
  el.dataset.a11yContrast = prefs.contrast;
  if (typeof window !== 'undefined' && el === document.documentElement) {
    window.dispatchEvent(new Event(A11Y_CHANGED_EVENT));
  }
}

/** Percent label for the sliders ("115 %"). */
export function a11yPercent(value: number): string {
  return `${Math.round(value * 100)} %`;
}
