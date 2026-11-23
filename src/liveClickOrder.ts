/** Which live tiles the owner actually clicks to watch.
 *
 * Owner order 2026-11-23: *"o 'live now' ... deve mostrar primeiro os canais que
 * eu mais CLICO pra assistir ao vivo, entao faça log disso"*.
 *
 * A count per channel id in localStorage — no server, no session, survives a
 * reload because the click it describes does. Ties keep the incoming (live
 * status) order, so a cold install behaves exactly as before.
 */

const KEY = 'vodrip.liveNow.clicks';
const MAX_ENTRIES = 400;

type Counts = Record<string, number>;

function readCounts(): Counts {
  try {
    const raw = window.localStorage.getItem(KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object') return {};
    const out: Counts = {};
    for (const [id, n] of Object.entries(parsed as Counts)) {
      if (typeof n === 'number' && Number.isFinite(n) && n > 0) out[id] = n;
    }
    return out;
  } catch {
    return {};
  }
}

export function liveClickCounts(): Counts {
  // Read every time: the cache that used to live here went stale whenever
  // another tab (or a test) cleared storage, and a localStorage read of one
  // small key is not worth a correctness bug.
  return readCounts();
}

/** Record one click that STARTED a watch (thumbnail/open), not a chat-only
 *  open: chat buttons are a different intent and must not reorder the strip. */
export function noteLiveTileWatch(channelId: string): void {
  if (!channelId) return;
  const counts = { ...liveClickCounts() };
  counts[channelId] = (counts[channelId] ?? 0) + 1;
  const ids = Object.keys(counts);
  if (ids.length > MAX_ENTRIES) {
    ids
      .sort((a, b) => counts[a] - counts[b])
      .slice(0, ids.length - MAX_ENTRIES)
      .forEach((id) => delete counts[id]);
  }
  try {
    window.localStorage.setItem(KEY, JSON.stringify(counts));
  } catch {
    // Storage full/blocked: the in-memory count still orders this session.
  }
}

/** Stable sort by click count, descending; unchanged order for equal counts. */
export function sortByLiveClicks<T>(rows: T[], idOf: (row: T) => string): T[] {
  const counts = liveClickCounts();
  return rows
    .map((row, index) => ({ row, index, n: counts[idOf(row)] ?? 0 }))
    .sort((a, b) => b.n - a.n || a.index - b.index)
    .map((entry) => entry.row);
}
