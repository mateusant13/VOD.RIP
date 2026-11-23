import { describe, expect, it } from 'vitest';
import { applyListSort, nextListSort, type ListSort } from './listSort';

/** Owner rule, reused by the channel list and Saved words: two buttons, and a
 *  second click on the active one flips direction. */
describe('listSort', () => {
  const rows = [{ t: 'Zeta' }, { t: 'alpha' }, { t: 'Mike' }];
  const text = (r: { t: string }) => r.t;

  it('added keeps the stored order and reverses only when asked', () => {
    const asc: ListSort = { key: 'added', dir: 1 };
    const desc: ListSort = { key: 'added', dir: -1 };
    expect(applyListSort(rows, asc, text).map(text)).toEqual(['Zeta', 'alpha', 'Mike']);
    expect(applyListSort(rows, desc, text).map(text)).toEqual(['Mike', 'alpha', 'Zeta']);
  });

  it('name sorts case-insensitively, both ways', () => {
    expect(applyListSort(rows, { key: 'name', dir: 1 }, text).map(text)).toEqual(['alpha', 'Mike', 'Zeta']);
    expect(applyListSort(rows, { key: 'name', dir: -1 }, text).map(text)).toEqual(['Zeta', 'Mike', 'alpha']);
  });

  it('second click on the active key flips; another key starts ascending', () => {
    expect(nextListSort({ key: 'name', dir: 1 }, 'name')).toEqual({ key: 'name', dir: -1 });
    expect(nextListSort({ key: 'name', dir: -1 }, 'added')).toEqual({ key: 'added', dir: 1 });
  });
});
