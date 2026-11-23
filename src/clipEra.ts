/**
 * Clip era ladder — the Range buttons, the ONE fetch window that answers the
 * month-sized ones, and the age predicate every window uses.
 *
 * Why this module exists (measured 2026-11-19): the tab used to walk the ladder
 * `1 → 7 → 14 → 30 → 180 → 365 → 0` one request at a time, and each step asked
 * the backend to crawl the channel again. A channel with no clips in any
 * window therefore cost SEVEN serial round trips — 36-53 s of spinner to
 * discover "there is nothing" (`kaicenat` 26.1 s, `jynxzi` 24.4 s on this box).
 * Every clip row already carries `created_at`, so the eras inside a month are a
 * local FILTER over one month-wide answer, not a reason to re-crawl.
 *
 * The window semantics are the backend's (`backend/utils.py`
 * `filter_clips_by_age_window`): each era covers `(previous step, selected
 * step]` — inclusive on both edges — e.g. "14d–1mo" is 14-30 days old, and
 * `days === 0` ("All") is no window at all. Undated rows are kept in every
 * window, exactly like the backend (hiding them makes sparse platforms look
 * empty).
 */
import { parseVideoTs } from './formatters';

/** Range buttons in display order. `0` is "All" (no age window). */
export const CLIP_ERA_STEPS = [1, 7, 14, 30, 180, 365, 0] as const;

const DAY_MS = 86_400_000;

/**
 * The widest era that shares ONE backend answer with the narrower ones.
 *
 * 1/7/14/30 all live inside the last month, and the backend's `LAST_MONTH`
 * crawl is date-ordered (unlike `ALL_TIME`, which Twitch returns in popularity
 * order — measured 2026-11-19: a `days=0` answer for `hasanabi` mixed 2023 and
 * 2025 clips). One month-wide fetch is therefore the honest single request the
 * whole month-sized ladder can be answered from.
 */
const CLIP_ERA_WIDE_DAYS = 30;

/** Previous ladder step = the era's newer edge. `0` for the first step and for All. */
export function clipEraMinDays(eraDays: number): number {
  if (eraDays <= 0) return 0;
  const idx = (CLIP_ERA_STEPS as readonly number[]).indexOf(eraDays);
  return idx > 0 ? CLIP_ERA_STEPS[idx - 1] : 0;
}

/**
 * The `(days, min_days)` to actually request for a selected era.
 *
 * Month-sized eras collapse onto one shared request so stepping 1 → 7 → 14 → 30
 * is pure client-side filtering (no refetch, no spinner). Wider eras keep their
 * own window because the backend slices the page AFTER the age filter — asking
 * for `min_days=0` and filtering client-side would return the newest rows and
 * leave the era blank.
 */
export function clipEraFetchWindow(eraDays: number): { days: number; minDays: number } {
  if (eraDays <= 0) return { days: 0, minDays: 0 };
  if (eraDays <= CLIP_ERA_WIDE_DAYS) return { days: CLIP_ERA_WIDE_DAYS, minDays: 0 };
  return { days: eraDays, minDays: clipEraMinDays(eraDays) };
}

/**
 * The age predicate, in days and in one place: `min_days <= age <= days`, where
 * the era's newer edge is its previous ladder step. `days <= 0` is "All".
 *
 * Exported so the boundaries are tested as arithmetic instead of through ISO
 * strings; the visible list, the counts and the buttons all route through it.
 */
export function clipEraAgeWithinDays(ageDays: number, eraDays: number): boolean {
  if (eraDays <= 0) return true;
  return ageDays >= clipEraMinDays(eraDays) && ageDays <= eraDays;
}

/** Does this timestamp fall inside the era window at `nowMs`? */
function clipEraTsWithin(ts: number, eraDays: number, nowMs: number): boolean {
  if (!ts) return true; // undated rows are kept in every window (backend rule)
  return clipEraAgeWithinDays((nowMs - ts) / DAY_MS, eraDays);
}

/**
 * Apply the era window to rows — the ONE predicate the visible list and the
 * per-era counts share. Two copies of this arithmetic is the defect that shows
 * a button with a count next to an empty list.
 */
export function filterClipsByEra<T extends { created_at?: string | null }>(
  rows: readonly T[],
  eraDays: number,
  nowMs: number = Date.now(),
): T[] {
  // All has no window: skip the parse entirely instead of keeping every row.
  if (eraDays <= 0) return [...rows];
  return rows.filter((r) => clipEraTsWithin(parseVideoTs(r.created_at), eraDays, nowMs));
}

export type ClipEraTally = {
  /** Rows each ladder step holds, keyed by step. */
  counts: Record<number, number>;
  /** Is `counts[step]` a CONCLUSION, or just what this page happened to hold? */
  proven: Record<number, boolean>;
};

/**
 * Count the known rows per era and say which of those counts can be believed.
 *
 * A count above zero proves itself: a row is a row. An EMPTY era is only
 * proven when the answer covered the era's whole range — either the crawl ran
 * dry (`complete`), or the page ran past the era's older edge. The backend
 * pages date-descending, so the oldest row served is a floor on how far back
 * the answer reaches.
 *
 * Measured 2026-11-19, `jynxzi`: the month page held 25 rows aged 0.7-6.3 d
 * with `has_more`, while the backend held 21 clips at 7-14 d and 25 at
 * 14-30 d. Trusting that page's zeros grayed out two buttons that had clips
 * behind them — the one thing the owner's rule forbids.
 */
export function tallyClipEras(
  rows: readonly { created_at?: string | null }[],
  opts: { complete: boolean },
  nowMs: number = Date.now(),
): ClipEraTally {
  const counts: Record<number, number> = {};
  const proven: Record<number, boolean> = {};
  for (const step of CLIP_ERA_STEPS) counts[step] = 0;
  let reachDays = -Infinity; // age of the DEEPEST row served = how far back the answer got
  for (const row of rows) {
    const ts = parseVideoTs(row.created_at);
    if (ts) reachDays = Math.max(reachDays, (nowMs - ts) / DAY_MS);
    for (const step of CLIP_ERA_STEPS) {
      if (clipEraTsWithin(ts, step, nowMs)) counts[step] += 1;
    }
  }
  for (const step of CLIP_ERA_STEPS) {
    proven[step] = counts[step] > 0 || opts.complete || reachDays >= step;
  }
  return { counts, proven };
}

/**
 * Advance from `eraDays` to the narrowest era at-or-after it that actually has
 * a clip; the widest era ("All") when none of the known rows land anywhere.
 *
 * This is the owner's order — "se não tem nada, vai pro próximo filtro
 * automaticamente, até ter" — resolved in ONE render instead of one effect
 * pass per step, and it never asks the network for eras the month-wide answer
 * already covers.
 *
 * AN EMPTY LIST IS THE ONE OUTCOME THIS MAY NOT RETURN (owner, 2026-11-23:
 * "when a clip is not found in the selected range, it should not show none. it
 * should auto select the next range that does found something"). The old walk
 * PARKED on the first era whose emptiness was unproven, which is right when
 * nothing else is known — but a truncated page routinely holds rows in ONE era
 * and none in the selected one (measured 2026-11-19, jynxzi: six rows aged
 * 0.7-6.3 d and the walk parked on 7-14 d, a blank list with six clips in
 * hand). So an unproven-empty era is only a FALLBACK: the scan keeps going and
 * takes the first era with rows. Guessing a *populated* era is never a guess —
 * those rows are already in hand.
 */
export function resolveClipEra(eraDays: number, tally: ClipEraTally): number {
  const idx = (CLIP_ERA_STEPS as readonly number[]).indexOf(eraDays);
  const start = idx < 0 ? 0 : idx;
  let unprovenEmpty: number | null = null;
  for (let i = start; i < CLIP_ERA_STEPS.length; i += 1) {
    const step = CLIP_ERA_STEPS[i];
    if ((tally.counts[step] ?? 0) > 0) return step;
    if (!tally.proven[step] && unprovenEmpty === null) unprovenEmpty = step;
  }
  // No known row at or after the selection. The first unproven era is the
  // honest answer: its emptiness was never proven, so it stays selected rather
  // than confessing "no clips" for a window the page could not reach.
  if (unprovenEmpty !== null) return unprovenEmpty;
  // Nothing anywhere: the widest era is the honest answer, and it is also the
  // one that can still turn up clips the month page missed.
  return CLIP_ERA_STEPS[CLIP_ERA_STEPS.length - 1];
}
