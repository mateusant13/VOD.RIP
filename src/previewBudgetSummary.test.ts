import { describe, expect, it } from 'vitest';
import { firstPlayableMs, isWithinPreviewBudget } from '../scripts/preview-budget-summary.mjs';

describe('firstPlayableMs', () => {
  it('uses the slowest first frame across multiple URL pins, excluding subphases', () => {
    expect(firstPlayableMs([
      { arm: 'url:card', attempted: true, value: 812 },
      { arm: 'url:card:2', attempted: true, value: 1742 },
      { arm: 'vod:hold', attempted: true, value: 30000 },
      { arm: 'live#1:buffer', attempted: true, value: 9000 },
      { arm: 'live:hover', attempted: true, value: 8000 },
      { arm: 'url:card:after-fetch', attempted: true, value: 7000 },
      { arm: 'url:card:3', attempted: false, value: 10 },
    ])).toBe(1742);
  });

  it('keeps bare live and VOD first-frame arms', () => {
    expect(firstPlayableMs([
      { arm: 'live', attempted: true, value: 540 },
      { arm: 'live#1', attempted: true, value: 620 },
      { arm: 'vod', attempted: true, value: 910 },
      { arm: 'vod:hold', attempted: true, value: 5000 },
    ])).toBe(910);
  });
});

describe('isWithinPreviewBudget', () => {
  it('keeps cold budgets strict at exactly three seconds', () => {
    expect(isWithinPreviewBudget(2999.999, 3000)).toBe(true);
    expect(isWithinPreviewBudget(3000, 3000)).toBe(false);
  });

  it('allows the inclusive warm boundary without rounding', () => {
    expect(isWithinPreviewBudget(300, 300, true)).toBe(true);
    expect(isWithinPreviewBudget(300.001, 300, true)).toBe(false);
    expect(isWithinPreviewBudget(300, 300)).toBe(false);
  });

  it('rejects missing and non-finite measurements', () => {
    expect(isWithinPreviewBudget(null, 3000)).toBe(false);
    expect(isWithinPreviewBudget(Number.NaN, 3000)).toBe(false);
    expect(isWithinPreviewBudget(10, Number.POSITIVE_INFINITY)).toBe(false);
  });
});
