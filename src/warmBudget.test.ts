import { describe, expect, it } from 'vitest';
import { selectWarmTargets, WARM_SESSION_BUDGET } from './previewPlayerUtils';

/**
 * The budget exists because three separately-bounded warmers summed past the
 * backend's soft LRU limit (6 + 3 + 8 = 17 against 12). These arms pin the
 * property that matters: the TOTAL is bounded, not each path.
 */
describe('warm session budget', () => {
  it('never returns more than the budget, however many candidates arrive', () => {
    const many = Array.from({ length: 40 }, (_, i) => ({
      key: `u${i}`,
      live: i % 2 === 0,
    }));
    expect(selectWarmTargets(many)).toHaveLength(WARM_SESSION_BUDGET);
    expect(WARM_SESSION_BUDGET).toBeLessThan(12);
  });

  it('puts live ahead of VOD regardless of arrival order', () => {
    const out = selectWarmTargets([
      { key: 'vod-a', live: false },
      { key: 'vod-b', live: false },
      { key: 'live-a', live: true },
    ]);
    expect(out[0]).toBe('live-a');
    expect(out).toHaveLength(3);
  });

  it('NEGATIVE ARM: an already-warm candidate consumes no budget', () => {
    const warm = new Set(['live-a', 'live-b']);
    const out = selectWarmTargets(
      [
        { key: 'live-a', live: true },
        { key: 'live-b', live: true },
        { key: 'live-c', live: true },
        { key: 'vod-a', live: false },
      ],
      (k) => warm.has(k),
      2,
    );
    // Two warm entries skipped, so the budget buys live-c AND vod-a.
    expect(out).toEqual(['live-c', 'vod-a']);
  });

  it('NEGATIVE ARM: a zero or non-finite budget warms nothing', () => {
    const one = [{ key: 'a', live: true }];
    expect(selectWarmTargets(one, () => false, 0)).toEqual([]);
    expect(selectWarmTargets(one, () => false, Number.NaN)).toEqual([]);
    expect(selectWarmTargets(one, () => false, -3)).toEqual([]);
  });

  it('a repeated key is warmed once, not twice', () => {
    expect(
      selectWarmTargets([
        { key: 'same', live: true },
        { key: 'same', live: true },
      ]),
    ).toEqual(['same']);
  });
});
