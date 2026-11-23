/** Order of a user-built list: the order it was Added, or A–Z / Z–A.
 *
 * Owner rule 2026-11-23 (channels) and applied again to Saved words: two
 * buttons, and clicking the ACTIVE one flips direction —
 * "clicar duas vezes em cada uma faz ser decrescente ou crescente".
 * `added` never re-sorts: the stored array IS the source of truth.
 */

export type ListSortKey = 'added' | 'name';
export interface ListSort {
  key: ListSortKey;
  dir: 1 | -1;
}

export const DEFAULT_LIST_SORT: ListSort = { key: 'added', dir: 1 };

export function loadListSort(storageKey: string): ListSort {
  try {
    const raw = localStorage.getItem(storageKey);
    if (raw) {
      const p = JSON.parse(raw) as Partial<ListSort>;
      if ((p.key === 'added' || p.key === 'name') && (p.dir === 1 || p.dir === -1)) {
        return { key: p.key, dir: p.dir };
      }
    }
  } catch {
    /* a corrupt/absent preference is the default, never a crash */
  }
  return DEFAULT_LIST_SORT;
}

export function saveListSort(storageKey: string, sort: ListSort): void {
  try {
    localStorage.setItem(storageKey, JSON.stringify(sort));
  } catch {
    /* private mode / quota: the order still applies for this session */
  }
}

/** Second click on the active button flips direction; another button resets
 *  to ascending. Shared so both lists behave identically. */
export function nextListSort(current: ListSort, key: ListSortKey): ListSort {
  if (current.key === key) return { key, dir: current.dir === 1 ? -1 : 1 };
  return { key, dir: 1 };
}

export function applyListSort<T>(
  rows: readonly T[],
  sort: ListSort,
  textOf: (row: T) => string,
): T[] {
  if (sort.key === 'added') {
    return sort.dir === 1 ? [...rows] : [...rows].reverse();
  }
  const out = [...rows].sort((a, b) =>
    textOf(a).localeCompare(textOf(b), undefined, { sensitivity: 'base', numeric: true }),
  );
  return sort.dir === 1 ? out : out.reverse();
}
