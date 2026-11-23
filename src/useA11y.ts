import { useSyncExternalStore } from 'react';
import { A11Y_CHANGED_EVENT } from './a11yPrefs';

const VARIABLE = {
  text: '--a11y-text',
  chat: '--a11y-chat',
  transcript: '--a11y-transcript',
  search: '--a11y-search',
} as const;

function readVar(name: string): number {
  if (typeof window === 'undefined') return 1;
  const raw = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const parsed = parseFloat(raw);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 1;
}

/**
 * The CURRENT scale of one surface, as a number, for the few places that must
 * do arithmetic with it (virtualized chat rows multiply their pixel row height
 * so a bigger font never clips). Everything else reads the CSS variable
 * directly and never re-renders.
 *
 * Subscribes to the single event `applyA11y` fires; the snapshot is the value
 * already in the document, so no module cache can go stale.
 */
export function useA11yScale(surface: keyof typeof VARIABLE): number {
  const name = VARIABLE[surface];
  return useSyncExternalStore(
    (onChange) => {
      window.addEventListener(A11Y_CHANGED_EVENT, onChange);
      return () => window.removeEventListener(A11Y_CHANGED_EVENT, onChange);
    },
    () => readVar(name),
    () => 1,
  );
}
