import { afterAll, describe, expect, it } from 'vitest';
import { fmtDate, fmtDateAndAgo, fmtLocalDateTime, localWallTime } from './formatters';
import { learnedAt } from './channelPark';

/**
 * Owner, 2026-11-24: "a hora mostrada no vodrip, pra qualquer coisa, é
 * equivalente ao horario do meu pc. nesse caso, utc -3."
 *
 * The offset is never written here. TZ is set per assertion and the machine's
 * own IANA zone is what Intl reads. Node re-reads process.env.TZ at each new
 * Intl.DateTimeFormat, so a cached formatter would hide the switch — the
 * helper deliberately builds one per call.
 */

const ORIGINAL_TZ = process.env.TZ;
const INSTANT = '2026-01-15T17:00:00Z'; // 14:00 on a UTC-3 box, 02:00 next day in Tokyo

function withTz<T>(tz: string, read: () => T): T {
  process.env.TZ = tz;
  try {
    return read();
  } finally {
    if (ORIGINAL_TZ === undefined) delete process.env.TZ;
    else process.env.TZ = ORIGINAL_TZ;
  }
}

afterAll(() => {
  if (ORIGINAL_TZ === undefined) delete process.env.TZ;
  else process.env.TZ = ORIGINAL_TZ;
});

describe('human clock rows use the machine zone, never UTC', () => {
  it('renders 17:00Z as 14:00 in America/Sao_Paulo', () => {
    const seen = withTz('America/Sao_Paulo', () => ({
      zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      dateTime: fmtLocalDateTime(INSTANT),
      learned: learnedAt(INSTANT),
      wall: localWallTime(INSTANT),
    }));
    expect(seen.zone).toBe('America/Sao_Paulo');
    expect(seen.dateTime).toBe('2026-01-15 14:00');
    expect(seen.learned).toBe('2026-01-15 14:00');
    expect(seen.wall?.time).toBe('14:00');
  });

  it('renders the same instant in a second, non-UTC-3 zone', () => {
    const seen = withTz('Asia/Tokyo', () => ({
      zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      dateTime: fmtLocalDateTime(INSTANT),
      learned: learnedAt(INSTANT),
    }));
    expect(seen.zone).toBe('Asia/Tokyo');
    expect(seen.dateTime).toBe('2026-01-16 02:00');
    expect(seen.learned).toBe('2026-01-16 02:00');
  });

  it('moves the displayed calendar day with the zone, not the UTC day', () => {
    const crossing = '2026-01-15T02:00:00Z'; // Jan 15 UTC, Jan 14 in Sao_Paulo
    expect(withTz('America/Sao_Paulo', () => fmtDate(crossing))).toBe('2026-01-14');
    expect(withTz('UTC', () => fmtDate(crossing))).toBe('2026-01-15');
    // A date-only wire value is a calendar date, not an instant: never shift it.
    expect(withTz('America/Sao_Paulo', () => fmtDate('20260115'))).toBe('2026-01-15');
    expect(withTz('America/Sao_Paulo', () => fmtDate('2026-01-15'))).toBe('2026-01-15');
  });

  it('stamps no UTC suffix on any human clock row', () => {
    const rows = withTz('America/Sao_Paulo', () => [
      learnedAt(INSTANT),
      fmtLocalDateTime(INSTANT) ?? '',
      fmtDateAndAgo(INSTANT),
      fmtDate(INSTANT),
    ]);
    expect(rows.every((row) => !/\bUTC\b|Z$/.test(row))).toBe(true);
  });
});
