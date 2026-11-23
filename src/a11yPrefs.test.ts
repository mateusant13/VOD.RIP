import { describe, expect, it } from 'vitest';
import {
  A11Y_MAX,
  A11Y_MIN,
  DEFAULT_A11Y,
  a11yPercent,
  applyA11y,
  isDefaultA11y,
  normalizeA11y,
} from './a11yPrefs';

/** The picker must survive a hand-edited settings file and an older backend:
 *  a bad number may never park the UI at 7.3× or at 0. */
describe('normalizeA11y', () => {
  it('falls back to defaults for missing or non-object input', () => {
    expect(normalizeA11y(undefined)).toEqual(DEFAULT_A11Y);
    expect(normalizeA11y('high')).toEqual(DEFAULT_A11Y);
    expect(normalizeA11y(null)).toEqual(DEFAULT_A11Y);
  });

  it('clamps and snaps to the 5 % step', () => {
    const p = normalizeA11y({ text: 7.3, chat: 0.1, transcript: 1.234, search: Number.NaN });
    expect(p.text).toBe(A11Y_MAX);
    expect(p.chat).toBe(A11Y_MIN);
    expect(p.transcript).toBe(1.25); // 1.234 -> 1.25 by 5 % snapping
    expect(p.search).toBe(1);
  });

  it('keeps only known contrast presets', () => {
    expect(normalizeA11y({ contrast: 'max' }).contrast).toBe('max');
    expect(normalizeA11y({ contrast: 'HIGH' as never }).contrast).toBe('normal');
  });
});

describe('applyA11y', () => {
  it('writes the four variables and the contrast flag on the given root', () => {
    const root = document.createElement('div');
    applyA11y({ text: 1.2, chat: 1.1, transcript: 1.3, search: 1.4, contrast: 'high' }, root);
    expect(root.style.getPropertyValue('--a11y-text')).toBe('1.2');
    expect(root.style.getPropertyValue('--a11y-chat')).toBe('1.1');
    expect(root.style.getPropertyValue('--a11y-transcript')).toBe('1.3');
    expect(root.style.getPropertyValue('--a11y-search')).toBe('1.4');
    expect(root.dataset.a11yContrast).toBe('high');
  });

  it('defaults to <html> so the whole app follows a live change', () => {
    applyA11y({ ...DEFAULT_A11Y, text: 1.5 });
    expect(document.documentElement.style.getPropertyValue('--a11y-text')).toBe('1.5');
  });
});

describe('helpers', () => {
  it('detects the default set and formats percent labels', () => {
    expect(isDefaultA11y(DEFAULT_A11Y)).toBe(true);
    expect(isDefaultA11y({ ...DEFAULT_A11Y, contrast: 'max' })).toBe(false);
    expect(a11yPercent(1.15)).toBe('115 %');
  });
});
