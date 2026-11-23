/**
 * The channel list's order controls, pinned as arithmetic.
 *
 * Owner order 2026-11-23: "inclua escolher ordem de adição na lista de canais,
 * e ordem alfabetica. clicar duas vezes em cada uma faz ser decrescente ou
 * crescente." The interesting defect the tests guard is not the comparator — it
 * is that `added` must return the STORED order untouched (the list the owner
 * builds by adding and dragging), never a copy sorted by some secondary key.
 */
import { describe, expect, it } from 'vitest';
import { sortChannels } from './ChannelList';

const rows = [
  { displayName: 'Zeta' },
  { displayName: 'alpha' },
  { displayName: 'Mike' },
];

describe('sortChannels — the channel list order', () => {
  it('added = the stored order, and a second click reverses it', () => {
    expect(sortChannels(rows, { key: 'added', dir: 1 }).map((r) => r.displayName)).toEqual([
      'Zeta',
      'alpha',
      'Mike',
    ]);
    expect(sortChannels(rows, { key: 'added', dir: -1 }).map((r) => r.displayName)).toEqual([
      'Mike',
      'alpha',
      'Zeta',
    ]);
  });

  it('alphabetical is case-insensitive and does not mutate the input', () => {
    const before = rows.map((r) => r.displayName);
    expect(sortChannels(rows, { key: 'name', dir: 1 }).map((r) => r.displayName)).toEqual([
      'alpha',
      'Mike',
      'Zeta',
    ]);
    expect(sortChannels(rows, { key: 'name', dir: -1 }).map((r) => r.displayName)).toEqual([
      'Zeta',
      'Mike',
      'alpha',
    ]);
    expect(rows.map((r) => r.displayName)).toEqual(before);
  });

  it('handles a missing display name without throwing', () => {
    const withMissing = [{ displayName: 'b' }, { displayName: null }, {} as { displayName?: string }];
    expect(sortChannels(withMissing, { key: 'name', dir: 1 })).toHaveLength(3);
  });
});
