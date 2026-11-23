// The clip Range buttons are an age window over rows we already have, so the
// boundaries ARE the contract. Each case below is written against the backend's
// own predicate (`backend/utils.py: filter_clips_by_age_window`, inclusive on
// both edges, undated rows kept) so a client-side filter can never disagree
// with the crawl it replaces.
//
// The regression this pins: the tab used to fetch once per ladder step
// (measured 2026-11-19: 24-26 s per channel, 36-53 s on the owner's empty
// ones). A channel whose only clips are 20 days old must land on "14d-1mo"
// from the SINGLE month-wide answer, with no second request.

import { describe, expect, it } from 'vitest';

import {
  CLIP_ERA_STEPS,
  clipEraAgeWithinDays,
  clipEraFetchWindow,
  clipEraMinDays,
  filterClipsByEra,
  resolveClipEra,
  tallyClipEras,
} from './clipEra';

const DAY = 86_400_000;
const NOW = Date.parse('2026-11-19T12:00:00Z');
const at = (daysAgo: number) => new Date(NOW - daysAgo * DAY).toISOString();
const COMPLETE = { complete: true };
const TRUNCATED = { complete: false };

describe('clipEraMinDays', () => {
  it('gives each era its previous step as the newer edge', () => {
    expect(clipEraMinDays(1)).toBe(0);
    expect(clipEraMinDays(7)).toBe(1);
    expect(clipEraMinDays(14)).toBe(7);
    expect(clipEraMinDays(30)).toBe(14);
    expect(clipEraMinDays(180)).toBe(30);
    expect(clipEraMinDays(365)).toBe(180);
    expect(clipEraMinDays(0)).toBe(0);
  });
});

describe('clipEraFetchWindow', () => {
  it('collapses every month-sized era onto ONE month-wide request', () => {
    // Literal 30, not the module's own constant: a test that reads the
    // constant cannot notice it changing.
    for (const days of [1, 7, 14, 30]) {
      expect(clipEraFetchWindow(days)).toEqual({ days: 30, minDays: 0 });
    }
  });

  it('keeps the era window for eras wider than a month', () => {
    expect(clipEraFetchWindow(180)).toEqual({ days: 180, minDays: 30 });
    expect(clipEraFetchWindow(365)).toEqual({ days: 365, minDays: 180 });
    expect(clipEraFetchWindow(0)).toEqual({ days: 0, minDays: 0 });
  });

  it('gives the month-sized eras ONE request key, so stepping them is free', () => {
    // App.tsx keys its fetch effect on `${days}:${minDays}:${sort}`. Equal
    // windows therefore mean the key never changes while the user walks
    // Today/1-7d/7-14d/14d-1mo, and the effect returns before the network —
    // the "ZERO extra network calls" half of the owner scenario.
    const key = (days: number) => {
      const w = clipEraFetchWindow(days);
      return `${w.days}:${w.minDays}:date`;
    };
    expect([1, 7, 14, 30].map(key)).toEqual(['30:0:date', '30:0:date', '30:0:date', '30:0:date']);
    expect(key(180)).not.toBe(key(30));
    expect(key(0)).toBe('0:0:date');
  });
});

describe('clipEraAgeWithinDays — the boundary table', () => {
  // One row per boundary promised in the brief: exactly 1, 7, 14, 30, 365 days,
  // plus days=0. Each edge is inclusive on BOTH sides, so a clip exactly on an
  // edge belongs to the era that ends there AND the era that starts there.
  const boundaries: Array<[number, number[]]> = [
    // [age in days, every era that must contain it]. `0` ("All") holds every
    // row, so it is always in the list.
    [1, [1, 7, 0]], // exactly 1 day: ends Today, starts 1-7d
    [7, [7, 14, 0]], // exactly 7 days
    [14, [14, 30, 0]], // exactly 14 days
    [30, [30, 180, 0]], // exactly 30 days
    [365, [365, 0]], // exactly 365 days
  ];

  it.each(boundaries)('age of exactly %d day(s) sits in %j and nowhere else', (age, expected) => {
    const holds = CLIP_ERA_STEPS.filter((step) => clipEraAgeWithinDays(age, step));
    expect(holds).toEqual(expected);
  });

  it('treats days=0 as no window at all', () => {
    expect(clipEraAgeWithinDays(0, 0)).toBe(true);
    expect(clipEraAgeWithinDays(365, 0)).toBe(true);
    expect(clipEraAgeWithinDays(3000, 0)).toBe(true);
  });

  it('excludes ages strictly past the older edge', () => {
    expect(clipEraAgeWithinDays(365.5, 365)).toBe(false);
    expect(clipEraAgeWithinDays(30.5, 30)).toBe(false);
    expect(clipEraAgeWithinDays(1.5, 1)).toBe(false);
  });

  it('excludes ages strictly newer than the newer edge', () => {
    expect(clipEraAgeWithinDays(0.5, 1)).toBe(true);
    expect(clipEraAgeWithinDays(6.9, 7)).toBe(true);
    expect(clipEraAgeWithinDays(7.1, 7)).toBe(false);
  });
});

describe('filterClipsByEra (backend window semantics over real ISO stamps)', () => {
  // `kept` is the whole contract in one line: which ages survive the window.
  const kept = (ages: (number | null)[], era: number) =>
    ages.filter((a) => {
      const ts = a === null ? null : at(a);
      return filterClipsByEra([{ created_at: ts }], era, NOW).length === 1;
    });

  it('places a clip exactly 1 day old in Today and in 1-7d (inclusive edges)', () => {
    expect(kept([1], 1)).toEqual([1]);
    expect(kept([1], 7)).toEqual([1]);
    expect(kept([1], 14)).toEqual([]);
  });

  it('places a clip exactly 7 days old in 1-7d and in 7-14d, not Today', () => {
    expect(kept([7], 1)).toEqual([]);
    expect(kept([7], 7)).toEqual([7]);
    expect(kept([7], 14)).toEqual([7]);
    expect(kept([7], 30)).toEqual([]);
  });

  it('places a clip exactly 14 days old in 7-14d and in 14d-1mo', () => {
    expect(kept([14], 14)).toEqual([14]);
    expect(kept([14], 30)).toEqual([14]);
    expect(kept([14], 180)).toEqual([]);
  });

  it('places a clip exactly 30 days old in 14d-1mo and in 1-6mo', () => {
    expect(kept([30], 30)).toEqual([30]);
    expect(kept([30], 180)).toEqual([30]);
    expect(kept([30], 365)).toEqual([]);
  });

  it('places a clip exactly 365 days old in 6mo-1y and in All', () => {
    expect(kept([365], 365)).toEqual([365]);
    expect(kept([365], 0)).toEqual([365]);
    expect(kept([365], 180)).toEqual([]);
  });

  it('keeps years-old clips only in All', () => {
    expect(kept([400], 365)).toEqual([]);
    expect(kept([400], 0)).toEqual([400]);
  });

  it('keeps undated rows in every era, exactly like the backend', () => {
    for (const step of CLIP_ERA_STEPS) expect(kept([null], step)).toEqual([null]);
  });

  it('returns every row for All, in one pass', () => {
    const rows = [{ created_at: at(3000) }, { created_at: null }];
    expect(filterClipsByEra(rows, 0, NOW)).toEqual(rows);
  });
});

describe('tallyClipEras', () => {
  it('counts a spread of ages into the eras that hold them', () => {
    const { counts } = tallyClipEras(
      [{ created_at: at(0.5) }, { created_at: at(20) }, { created_at: at(100) }],
      COMPLETE,
      NOW,
    );
    expect(counts[1]).toBe(1); // Today
    expect(counts[30]).toBe(1); // 14d-1mo holds the 20-day-old clip
    expect(counts[180]).toBe(1); // 1-6mo holds the 100-day-old clip
    expect(counts[7]).toBe(0);
    expect(counts[365]).toBe(0);
    expect(counts[0]).toBe(3); // All
  });

  it('proves an empty era only when the answer ran dry', () => {
    const empty = tallyClipEras([{ created_at: at(0.5) }], COMPLETE, NOW);
    expect(empty.proven[30]).toBe(true);
    const truncated = tallyClipEras([{ created_at: at(0.5) }], TRUNCATED, NOW);
    expect(truncated.proven[30]).toBe(false);
  });

  it('proves an empty era once the rows reach past its older edge', () => {
    // A date-descending page that got back as far as 200 days answers 14d-1mo
    // completely even mid-crawl: nothing newer can reappear behind a row that
    // old. It says nothing about 6mo-1y, whose older edge lies beyond it.
    const rows = [{ created_at: at(0.5) }, { created_at: at(200) }];
    const { counts, proven } = tallyClipEras(rows, TRUNCATED, NOW);
    expect(counts[30]).toBe(0);
    expect(proven[30]).toBe(true); // 200 >= 30, the window was crossed
    expect(counts[180]).toBe(0); // the 200-day clip is past 1-6mo
    expect(proven[180]).toBe(true); // 200 >= 180
  });

  it('leaves an era beyond the deepest row unproven', () => {
    const { counts, proven } = tallyClipEras([{ created_at: at(20) }], TRUNCATED, NOW);
    expect(counts[180]).toBe(0); // the 20-day clip sits in 14d-1mo, not 1-6mo
    expect(proven[180]).toBe(false); // 20 < 180: the crawl never reached it
    expect(proven[365]).toBe(false);
  });

  it('never calls a non-empty era unproven', () => {
    const { proven } = tallyClipEras([{ created_at: at(20) }], TRUNCATED, NOW);
    expect(proven[30]).toBe(true);
  });
});

describe('resolveClipEra — the owner scenario', () => {
  it('lands on 14d-1mo when the only clips are 20 days old, in ONE request', () => {
    const tally = tallyClipEras([{ created_at: at(20) }], COMPLETE, NOW);
    expect(resolveClipEra(1, tally)).toBe(30);
    // Every month-sized era maps to the same request, so the walk from Today to
    // 14d-1mo costs ZERO extra network calls.
    for (const days of [1, 7, 14, 30]) {
      expect(clipEraFetchWindow(days)).toEqual(clipEraFetchWindow(30));
    }
  });

  it('stays on Today when today has a clip', () => {
    expect(resolveClipEra(1, tallyClipEras([{ created_at: at(0.25) }], COMPLETE, NOW))).toBe(1);
  });

  it('never walks BACKWARD from the era the user picked', () => {
    const tally = tallyClipEras([{ created_at: at(0.25) }, { created_at: at(20) }], COMPLETE, NOW);
    expect(resolveClipEra(30, tally)).toBe(30);
    expect(resolveClipEra(180, tally)).toBe(0); // nothing at/after 180 -> All
  });

  it('falls back to All when the known rows are older than a year', () => {
    expect(resolveClipEra(1, tallyClipEras([{ created_at: at(400) }], COMPLETE, NOW))).toBe(0);
  });

  it('falls back to All when there are no clips at all (and does not loop)', () => {
    expect(resolveClipEra(1, tallyClipEras([], COMPLETE, NOW))).toBe(0);
    expect(resolveClipEra(0, tallyClipEras([], COMPLETE, NOW))).toBe(0);
  });

  it('never leaves an empty list when a truncated page holds rows elsewhere', () => {
    // Measured 2026-11-19, jynxzi: the month page reached only 6.3 days back
    // while the backend held 21 clips at 7-14 d. The page's floor (6.3 d) does
    // not license calling 7-14 d EMPTY — but parking there showed a blank list
    // with five rows in hand, which is exactly what the owner forbade
    // (2026-11-23: "it should not show none"). The walk still refuses to
    // INVENT a populated era; it moves to the widest era whose rows it holds.
    const page = [0.7, 1.7, 2.6, 4.5, 6.3].map((d) => ({ created_at: at(d) }));
    const tally = tallyClipEras(page, TRUNCATED, NOW);
    expect(tally.counts[14]).toBe(0);
    expect(tally.proven[14]).toBe(false);
    const chosen = resolveClipEra(14, tally);
    expect(chosen).toBe(0);
    expect(tally.counts[chosen]).toBe(page.length);
  });

  it('walks past a proven-empty era to the next one that has clips', () => {
    // The same page, once the crawl ran dry: 7-14d is PROVEN empty, so the walk
    // continues instead of parking on a blank button.
    const page = [0.7, 1.7, 2.6, 4.5, 6.3].map((d) => ({ created_at: at(d) }));
    const tally = tallyClipEras(page, COMPLETE, NOW);
    expect(resolveClipEra(14, tally)).toBe(0);
  });

  it('never auto-selects an era whose own count is zero when a populated one exists', () => {
    // REGRESSION (measured 2026-11-19 in the real UI): App.tsx called
    // `resolveClipEra(days, allChannelVideos)` — a RAW ARRAY where a ClipEraTally
    // was expected — so `tally.counts[step]` was undefined for every step, every
    // era read as empty, and the pane showed "Sem clipes" while 25 cached clips
    // sat in the same page. The walk and the buttons must share ONE tally, and
    // the era it lands on must actually hold rows.
    const page = [400, 200, 100, 45].map((d) => ({ created_at: at(d) })); // all in 30-180d
    const tally = tallyClipEras(page, COMPLETE, NOW);
    const chosen = resolveClipEra(1, tally);
    expect(tally.counts[chosen]).toBeGreaterThan(0);
    expect(chosen).toBe(180);
  });

  it('a raw array is NOT a tally (the bug this guards against)', () => {
    // Passing the rows directly is the defect: it type-errors, and at runtime it
    // reads every era as zero. Keeping this explicit makes the mistake loud.
    const rows = [{ created_at: at(45) }];
    const tally = tallyClipEras(rows, COMPLETE, NOW);
    expect(tally.counts[180]).toBe(1);
    expect((rows as unknown as { counts?: unknown }).counts).toBeUndefined();
  });
});
