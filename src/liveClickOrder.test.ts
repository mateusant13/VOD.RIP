import { beforeEach, describe, expect, it } from 'vitest';
import { liveClickCounts, noteLiveTileWatch, sortByLiveClicks } from './liveClickOrder';

/** Owner order 2026-11-23: the strip lists the channels he clicks to WATCH
 *  most first, and a chat-only open must not move the list. */
describe('sortByLiveClicks', () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it('keeps the incoming order while nothing was clicked', () => {
    const rows = [{ id: 'a' }, { id: 'b' }, { id: 'c' }];
    expect(sortByLiveClicks(rows, (r) => r.id).map((r) => r.id)).toEqual(['a', 'b', 'c']);
  });

  it('puts the most-clicked channel first, ties stable', () => {
    noteLiveTileWatch('c');
    noteLiveTileWatch('c');
    noteLiveTileWatch('b');
    const rows = [{ id: 'a' }, { id: 'b' }, { id: 'c' }];
    expect(sortByLiveClicks(rows, (r) => r.id).map((r) => r.id)).toEqual(['c', 'b', 'a']);
  });

  it('persists the counts so a reload keeps the order', () => {
    noteLiveTileWatch('b');
    expect(liveClickCounts()).toMatchObject({ b: 1 });
    expect(JSON.parse(window.localStorage.getItem('vodrip.liveNow.clicks') ?? '{}')).toEqual({ b: 1 });
  });
});
