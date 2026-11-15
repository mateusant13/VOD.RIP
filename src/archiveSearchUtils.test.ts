import { describe, expect, it } from 'vitest';
import {
  ARCHIVE_FILTER_KINDS,
  ARCHIVE_KINDS,
  ARCHIVE_SOURCE_DEFAULTS,
  ARCHIVE_SOURCES,
  buildArchiveVodUrl,
  buildSearchUrl,
  firstMatchIndex,
  formatArchiveOffset,
  formatRelativeDate,
  groupChatWindow,
  highlightQuerySpans,
  hitPlatforms,
  isValidDateParam,
  kindChipMatchesRow,
  kindLabel,
  pickLeastOpenedTarget,
  resolveOpenTargets,
  snippetAroundMatch,
  todayIso,
  type ArchiveChatMessage,
  type ArchiveOpenTarget,
  type ArchiveSearchHit,
  type ArchiveVideoRow,
} from './archiveSearchUtils';

describe('formatArchiveOffset', () => {
  it('formats sub-minute offsets as mm:ss', () => {
    expect(formatArchiveOffset(0)).toBe('00:00');
    expect(formatArchiveOffset(5)).toBe('00:05');
    expect(formatArchiveOffset(65)).toBe('01:05');
    expect(formatArchiveOffset(3599)).toBe('59:59');
  });

  it('expands to h:mm:ss past an hour', () => {
    expect(formatArchiveOffset(3600)).toBe('1:00:00');
    expect(formatArchiveOffset(3725)).toBe('1:02:05');
    expect(formatArchiveOffset(7200 + 61)).toBe('2:01:01');
  });

  it('floors floats and clamps negatives/NaN', () => {
    expect(formatArchiveOffset(90.9)).toBe('01:30');
    expect(formatArchiveOffset(-12)).toBe('00:00');
    expect(formatArchiveOffset(Number.NaN)).toBe('00:00');
  });
});

describe('highlightQuerySpans', () => {
  it('finds case-insensitive word matches', () => {
    expect(highlightQuerySpans('Watch the ShacoMATE play', 'shacomate')).toEqual([
      { start: 10, end: 19 },
    ]);
    expect(highlightQuerySpans('SHACOMATE shacomate Shacomate', 'shacomate')).toEqual([
      { start: 0, end: 9 },
      { start: 10, end: 19 },
      { start: 20, end: 29 },
    ]);
  });

  it('respects word boundaries — no partial-word hits', () => {
    expect(highlightQuerySpans('chatter chats chat', 'chat')).toEqual([{ start: 14, end: 18 }]);
    expect(highlightQuerySpans('gadgetzinho gadgets', 'gadget')).toEqual([]);
  });

  // The backend's FTS5 index folds diacritics (unicode61 strips marks), so
  // `transcripts_fts MATCH '"cesar"'` returns rows whose stored text reads
  // 'Alexandre César' — measured on the live archive 2026-11-15 (3 rows).
  // A highlighter that only lowercases finds no span in those rows, so the
  // result list showed the segment with no highlight at all.
  it('folds diacritics both ways — folded query meets accented text', () => {
    expect(highlightQuerySpans('Alexandre César, né?', 'cesar')).toEqual([{ start: 10, end: 15 }]);
    expect(highlightQuerySpans('ele vendia a transcrição', 'transcricao')).toEqual([
      { start: 13, end: 24 },
    ]);
  });

  it('folds diacritics both ways — accented query meets folded text', () => {
    expect(highlightQuerySpans('ele vendia a transcricao', 'transcrição')).toEqual([
      { start: 13, end: 24 },
    ]);
    expect(highlightQuerySpans('A derrota flexoes da semana', 'flexões')).toEqual([
      { start: 10, end: 17 },
    ]);
  });

  it('keeps spans aligned to the ORIGINAL text when folding changes length', () => {
    // 'É' decomposes to 'E' + a combining mark: the folded index map must
    // still point at the right character of the source string.
    const text = 'É o César aqui';
    expect(highlightQuerySpans(text, 'cesar')).toEqual([{ start: 4, end: 9 }]);
    expect(text.slice(4, 9)).toBe('César');
  });

  // CJK has no spaces, so the ASCII boundary class treats it as one run —
  // which is what a reader of a space-less script expects.
  it('matches CJK substrings inside a run', () => {
    expect(highlightQuerySpans('映画館で映画を見た', '映画')).toEqual([
      { start: 0, end: 2 },
      { start: 4, end: 6 },
    ]);
  });

  it('matches every query word and merges overlapping ranges', () => {
    // Adjacent words keep their gap unhighlighted (two ranges, space between).
    expect(highlightQuerySpans('the red red fox', 'red red')).toEqual([
      { start: 4, end: 7 },
      { start: 8, end: 11 },
    ]);
    // Duplicate matches (case variants of the same word) merge into one range.
    expect(highlightQuerySpans('red red', 'Red red')).toEqual([
      { start: 0, end: 3 },
      { start: 4, end: 7 },
    ]);
    expect(highlightQuerySpans('alpha beta gamma', 'beta gamma')).toEqual([
      { start: 6, end: 10 },
      { start: 11, end: 16 },
    ]);
  });

  it('escapes regex metacharacters in the query', () => {
    expect(highlightQuerySpans('cost is $5.00 today', '$5.00')).toEqual([
      { start: 8, end: 13 },
    ]);
  });

  it('returns [] for empty text, empty query, or no match', () => {
    expect(highlightQuerySpans('', 'x')).toEqual([]);
    expect(highlightQuerySpans('hello world', '')).toEqual([]);
    expect(highlightQuerySpans('hello world', '   ')).toEqual([]);
    expect(highlightQuerySpans('hello world', 'zzz')).toEqual([]);
  });
});

describe('firstMatchIndex', () => {
  it('points at the first match, -1 when absent', () => {
    expect(firstMatchIndex('say shacomate now', 'shacomate')).toBe(4);
    expect(firstMatchIndex('nothing here', 'shacomate')).toBe(-1);
  });
});

describe('snippetAroundMatch', () => {
  it('windows around the first match with ellipses', () => {
    const long = 'aaaa '.repeat(30) + 'shacomate moment ' + 'bbbb '.repeat(30);
    const snip = snippetAroundMatch(long, 'shacomate');
    expect(snip.startsWith('…')).toBe(true);
    expect(snip.endsWith('…')).toBe(true);
    expect(snip).toContain('shacomate moment');
    expect(snip.length).toBeLessThan(long.length);
  });

  it('returns the full short text when it fits', () => {
    expect(snippetAroundMatch('hi shacomate bye', 'shacomate')).toBe('hi shacomate bye');
  });

  it('falls back to a leading window when no match exists', () => {
    const long = 'x'.repeat(200);
    const snip = snippetAroundMatch(long, 'nope');
    expect(snip.endsWith('…')).toBe(true);
    expect(snip.length).toBeLessThan(long.length);
  });

  it('handles empty inputs', () => {
    expect(snippetAroundMatch('', 'x')).toBe('');
    expect(snippetAroundMatch('abc', '')).toBe('abc');
  });

  it('windows on a diacritic-folded match (backend matches these)', () => {
    const long = 'lorem '.repeat(20) + 'Alexandre César falou ' + 'ipsum '.repeat(20);
    const snip = snippetAroundMatch(long, 'cesar');
    expect(snip).toContain('César');
    expect(snip.startsWith('…')).toBe(true);
    // The snippet must contain the word: a leading-window fallback would not.
    expect(highlightQuerySpans(snip, 'cesar')).not.toEqual([]);
  });

  it('keeps the whole matched span inside the window for a multi-word query', () => {
    const long = 'aaaa '.repeat(40) + 'vale da estranheza aqui ' + 'bbbb '.repeat(40);
    const snip = snippetAroundMatch(long, 'vale da estranheza', 6);
    // The window ends after the matched span, not after the first word plus
    // query.length — the old arithmetic clipped the tail of a multi-word hit.
    // The whole phrase, not just its first word, must survive the window.
    expect(snip).toContain('vale da estranheza');
  });
});

describe('groupChatWindow', () => {
  const msg = (offset_sec: number, username = 'u'): ArchiveChatMessage => ({
    platform: 'twitch',
    video_id: 'v1',
    offset_sec,
    username,
    text: `m${offset_sec}`,
  });

  it('splits strictly before vs at/after the hit offset', () => {
    const messages = [msg(1), msg(29.5), msg(30), msg(31), msg(60)];
    expect(groupChatWindow(messages, 30)).toEqual({
      before: [msg(1), msg(29.5)],
      after: [msg(30), msg(31), msg(60)],
    });
  });

  it('keeps input order and handles empty lists', () => {
    expect(groupChatWindow([], 30)).toEqual({ before: [], after: [] });
    const unsorted = [msg(40), msg(10), msg(20)];
    expect(groupChatWindow(unsorted, 30)).toEqual({
      before: [msg(10), msg(20)],
      after: [msg(40)],
    });
  });

  it('treats the exact boundary as after (marker line sits at the hit)', () => {
    expect(groupChatWindow([msg(30)], 30).after).toEqual([msg(30)]);
  });
});

describe('buildSearchUrl', () => {
  it('sends q and the default limit only', () => {
    expect(buildSearchUrl({ query: 'shaco' })).toBe('/api/archive/search?q=shaco&mode=exact&limit=30');
  });

  it('URL-encodes the query and honors a custom limit', () => {
    expect(buildSearchUrl({ query: 'lol classico', limit: 10 })).toBe(
      '/api/archive/search?q=lol+classico&mode=exact&limit=10',
    );
  });

  it('omits unset filters entirely', () => {
    expect(
      buildSearchUrl({ query: 'x', channel: '', platforms: [], kinds: [], dateFrom: '', dateTo: '' }),
    ).toBe('/api/archive/search?q=x&mode=exact&limit=30');
  });

  it('adds channel, comma-joined platforms and kinds, and date bounds', () => {
    const url = buildSearchUrl({
      query: 'bronzinhos',
      channel: 'lubu',
      platforms: ['twitch', 'kick'],
      kinds: ['vod', 'clip'],
      dateFrom: '2026-07-30',
      dateTo: '2026-08-01',
    });
    expect(url).toBe(
      '/api/archive/search?q=bronzinhos&channel=lubu&platform=twitch%2Ckick'
      + '&kind=vod%2Cclip&date_from=2026-07-30&date_to=2026-08-01&mode=exact&limit=30',
    );
  });

  it('drops invalid calendar dates instead of sending them', () => {
    const url = buildSearchUrl({ query: 'x', dateFrom: '2026-02-30', dateTo: 'not-a-date' });
    expect(url).toBe('/api/archive/search?q=x&mode=exact&limit=30');
  });

  it('emits source as CSV subset, omits only the full triple or empty, and videoId when set', () => {
    expect(buildSearchUrl({ query: 'x', source: ['transcript'] })).toBe(
      '/api/archive/search?q=x&source=transcript&mode=exact&limit=30',
    );
    expect(buildSearchUrl({ query: 'x', source: ['chat'] })).toBe(
      '/api/archive/search?q=x&source=chat&mode=exact&limit=30',
    );
    expect(buildSearchUrl({ query: 'x', videoId: 'abc123' })).toBe(
      '/api/archive/search?q=x&video_id=abc123&mode=exact&limit=30',
    );
    // The UI default (transcript+chat+video, titles ON — F7) is the full
    // triple = the backend's 'both', so buildSearchUrl OMITS the param
    // (omission is exactly 'both', which runs the title pass).
    expect(buildSearchUrl({ query: 'x', source: [...ARCHIVE_SOURCE_DEFAULTS] })).toBe(
      '/api/archive/search?q=x&mode=exact&limit=30',
    );
    // Normalised to ARCHIVE_SOURCES order, so the URL depends on the selected
    // set and not on the order the user clicked the chips in.
    expect(buildSearchUrl({ query: 'x', source: ['video', 'chat'] })).toBe(
      '/api/archive/search?q=x&source=chat%2Cvideo&mode=exact&limit=30',
    );
    // ONLY the complete triple = backend default 'both' — param omitted.
    expect(buildSearchUrl({ query: 'x', source: [...ARCHIVE_SOURCES], videoId: 'v1' })).toBe(
      '/api/archive/search?q=x&video_id=v1&mode=exact&limit=30',
    );
    // Empty selection = same default — omitted.
    expect(buildSearchUrl({ query: 'x', source: [], videoId: '' })).toBe(
      '/api/archive/search?q=x&mode=exact&limit=30',
    );
  });

  it('emits lang only when set, after dates', () => {
    expect(buildSearchUrl({ query: 'x', lang: 'pt' })).toBe(
      '/api/archive/search?q=x&lang=pt&mode=exact&limit=30',
    );
    expect(
      buildSearchUrl({ query: 'x', lang: 'en', dateFrom: '2026-07-30' }),
    ).toBe('/api/archive/search?q=x&date_from=2026-07-30&lang=en&mode=exact&limit=30');
    expect(buildSearchUrl({ query: 'x', lang: '' })).toBe(
      '/api/archive/search?q=x&mode=exact&limit=30',
    );
  });

  it('always sends mode — the backend default is broad, not exact', () => {
    expect(buildSearchUrl({ query: 'x', mode: 'broad' })).toBe(
      '/api/archive/search?q=x&mode=broad&limit=30',
    );
    expect(buildSearchUrl({ query: 'x', mode: 'semantic' })).toBe(
      '/api/archive/search?q=x&mode=semantic&limit=30',
    );
    expect(buildSearchUrl({ query: 'x' })).toBe(
      '/api/archive/search?q=x&mode=exact&limit=30',
    );
  });

  it('emits semantic only when enabled', () => {
    expect(buildSearchUrl({ query: 'x', semantic: true })).toBe(
      '/api/archive/search?q=x&semantic=1&mode=exact&limit=30',
    );
    expect(buildSearchUrl({ query: 'x', semantic: false })).toBe(
      '/api/archive/search?q=x&mode=exact&limit=30',
    );
    expect(buildSearchUrl({ query: 'x', semantic: true, lang: 'pt' })).toBe(
      '/api/archive/search?q=x&lang=pt&semantic=1&mode=exact&limit=30',
    );
  });
});

describe('isValidDateParam', () => {
  it('accepts real YYYY-MM-DD dates', () => {
    expect(isValidDateParam('2026-07-30')).toBe(true);
    expect(isValidDateParam('2024-02-29')).toBe(true); // leap year
  });

  it('rejects malformed and impossible dates', () => {
    for (const bad of ['2026-02-30', '2026-13-01', '2026-00-10', '2026-1-1', '30/07/2026', '', '2026-07-30T00:00:00']) {
      expect(isValidDateParam(bad)).toBe(false);
    }
  });
});

describe('kindLabel', () => {
  it('maps the four archive kinds to uppercase labels', () => {
    expect(ARCHIVE_KINDS).toEqual(['vod', 'clip', 'short', 'live', 'video']);
    expect(kindLabel('vod')).toBe('VOD');
    expect(kindLabel('clip')).toBe('CLIP');
    expect(kindLabel('short')).toBe('SHORT');
    expect(kindLabel('live')).toBe('LIVE');
    expect(kindLabel('video')).toBe('VIDEO');
  });

  it('offers only VOD/clip/short as filter chips — LIVE is not filterable', () => {
    expect(ARCHIVE_FILTER_KINDS).toEqual(['vod', 'clip', 'short', 'video']);
    expect(ARCHIVE_FILTER_KINDS).not.toContain('live');
  });

  it('passes unknown/empty values through harmlessly', () => {
    expect(kindLabel('movie')).toBe('movie');
    expect(kindLabel('')).toBe('');
    expect(kindLabel(null)).toBe('');
    expect(kindLabel(undefined)).toBe('');
  });
});

describe('kindChipMatchesRow', () => {
  it('treats an empty selection as "no filter"', () => {
    expect(kindChipMatchesRow([], 'stream')).toBe(true);
  });

  it('maps the deep video_kind=vod under both the VOD and virtual VIDEO chips', () => {
    // The sweep's content_kind 'video' is normalised to 'vod' server-side,
    // so 'vod' is the only value a YouTube-upload row can carry.
    expect(kindChipMatchesRow(['video'], 'vod')).toBe(true);
    expect(kindChipMatchesRow(['vod'], 'vod')).toBe(true);
    expect(kindChipMatchesRow(['clip'], 'vod')).toBe(false);
  });

  it('hides a stream row under every filterable chip', () => {
    // The deep contract emits 'stream', but search deliberately offers no
    // LIVE chip (ARCHIVE_FILTER_KINDS is VOD-only) — so a recorded broadcast
    // must disappear whatever the user picks. This is the leak the VIDEO chip
    // used to have: streams showing under a Videos-tab filter.
    expect(kindChipMatchesRow(['short'], 'short')).toBe(true);
    for (const chip of ARCHIVE_FILTER_KINDS) {
      expect(kindChipMatchesRow([chip], 'stream')).toBe(false);
    }
  });

  it('an absent video_kind is unknown, not a mismatch — the row stays visible', () => {
    // WHY: the backend OMITS the key when the kind is unknown, and a chip
    // that hid those rows would look like it deleted the whole section —
    // indistinguishable from the bug this filter fixes.
    expect(kindChipMatchesRow(['vod'], undefined)).toBe(true);
    expect(kindChipMatchesRow(['vod'], null)).toBe(true);
  });

  it('a kind outside the contract vocabulary stays visible too (forward compat)', () => {
    expect(kindChipMatchesRow(['vod'], 'movie')).toBe(true);
  });

  it('the chip set is a union: any selected chip accepts the row', () => {
    expect(kindChipMatchesRow(['clip', 'video'], 'vod')).toBe(true);
    expect(kindChipMatchesRow(['clip', 'short'], 'stream')).toBe(false);
  });
});

describe('buildArchiveVodUrl', () => {
  it('builds per-platform preview URLs', () => {
    expect(buildArchiveVodUrl('twitch', 'v123456789', 'somechan')).toBe(
      'https://www.twitch.tv/videos/123456789',
    );
    expect(buildArchiveVodUrl('Twitch', '123456789')).toBe(
      'https://www.twitch.tv/videos/123456789',
    );
    expect(buildArchiveVodUrl('youtube', 'dQw4w9WgXcQ')).toBe(
      'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
    );
    expect(buildArchiveVodUrl('kick', 'abc-123', 'xqc')).toBe(
      'https://kick.com/xqc/videos/abc-123',
    );
  });

  it('falls back to the slugless kick route when channel is unknown', () => {
    expect(buildArchiveVodUrl('kick', 'abc-123', '')).toBe('https://kick.com/videos/abc-123');
    expect(buildArchiveVodUrl('kick', 'abc-123', null)).toBe('https://kick.com/videos/abc-123');
  });

  it('returns empty for watchdog synthetic ids (no watchable URL)', () => {
    expect(buildArchiveVodUrl('youtube', 'youtube-live-lubumr-1785714293393', 'lubumr')).toBe('');
    expect(buildArchiveVodUrl('twitch', 'twitch-live-x-1234567890')).toBe('');
    expect(buildArchiveVodUrl('kick', 'youtube-live-someone_else-1', 'someone')).toBe('');
    // real ids must not be mistaken for synthetic ones
    expect(buildArchiveVodUrl('youtube', 'dQw4w9WgXcQ')).toBe(
      'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
    );
    expect(buildArchiveVodUrl('twitch', 'v123456789')).toBe(
      'https://www.twitch.tv/videos/123456789',
    );
  });
});

describe('buildSearchUrl username filter', () => {
  it('omits the username param when unset or empty', () => {
    expect(buildSearchUrl({ query: 'x' })).toBe('/api/archive/search?q=x&mode=exact&limit=30');
    expect(buildSearchUrl({ query: 'x', username: '' })).toBe('/api/archive/search?q=x&mode=exact&limit=30');
    expect(buildSearchUrl({ query: 'x', username: null })).toBe('/api/archive/search?q=x&mode=exact&limit=30');
  });

  it('sends the username param', () => {
    expect(buildSearchUrl({ query: 'x', username: 'scriptingkata' })).toBe(
      '/api/archive/search?q=x&username=scriptingkata&mode=exact&limit=30',
    );
  });

  it('strips a leading @ (YouTube stores the @handle)', () => {
    expect(buildSearchUrl({ query: 'x', username: '@Scriptingkata' })).toBe(
      '/api/archive/search?q=x&username=Scriptingkata&mode=exact&limit=30',
    );
  });

  it('URL-encodes display names with spaces', () => {
    expect(buildSearchUrl({ query: 'x', username: 'Scripting Kata' })).toBe(
      '/api/archive/search?q=x&username=Scripting+Kata&mode=exact&limit=30',
    );
  });

  it('passes comma-separated user lists through unmodified', () => {
    expect(buildSearchUrl({ query: '', username: 'Scriptingkata,AlguemAe' })).toBe(
      '/api/archive/search?q=&username=Scriptingkata%2CAlguemAe&mode=exact&limit=30',
    );
    // A leading @ on the first token is stripped client-side; the backend
    // strips per token too (YouTube stores @handles).
    expect(buildSearchUrl({ query: 'x', username: '@Scriptingkata,@aranha' })).toBe(
      '/api/archive/search?q=x&username=Scriptingkata%2C%40aranha&mode=exact&limit=30',
    );
  });
});

describe('todayIso', () => {
  it('returns a valid local YYYY-MM-DD for today', () => {
    const t = todayIso();
    expect(t).toMatch(/^\d{4}-\d{2}-\d{2}$/);
    expect(isValidDateParam(t)).toBe(true);
    const d = new Date();
    const expectY = `${d.getFullYear()}`;
    const expectM = `${d.getMonth() + 1}`.padStart(2, '0');
    const expectD = `${d.getDate()}`.padStart(2, '0');
    expect(t).toBe(`${expectY}-${expectM}-${expectD}`);
  });
});

describe('formatRelativeDate', () => {
  // Local-noon construction keeps the intended local calendar date stable
  // across timezones (local components → UTC → local components round-trip).
  const iso = (y: number, m: number, d: number) => new Date(y, m - 1, d, 12).toISOString();
  /** 2026-08-05 local noon. */
  const now = new Date(2026, 7, 5, 12);

  it('today / yesterday', () => {
    expect(formatRelativeDate(iso(2026, 8, 5), now)).toBe('today');
    expect(formatRelativeDate(iso(2026, 8, 4), now)).toBe('yesterday');
  });

  it('days with correct pluralization', () => {
    expect(formatRelativeDate(iso(2026, 8, 3), now)).toBe('2 days ago');
    expect(formatRelativeDate(iso(2026, 8, 2), now)).toBe('3 days ago');
    expect(formatRelativeDate(iso(2026, 7, 23), now)).toBe('13 days ago');
  });

  it('weeks from 14 days up to 5 weeks', () => {
    expect(formatRelativeDate(iso(2026, 7, 22), now)).toBe('2 weeks ago'); // 14 days
    expect(formatRelativeDate(iso(2026, 7, 15), now)).toBe('3 weeks ago'); // 21 days
    expect(formatRelativeDate(iso(2026, 7, 8), now)).toBe('4 weeks ago'); // 28 days
    expect(formatRelativeDate(iso(2026, 7, 1), now)).toBe('5 weeks ago'); // 35 days
  });

  it('months (calendar) up to 11, then years', () => {
    expect(formatRelativeDate(iso(2026, 2, 1), new Date(2026, 2, 31, 12))).toBe('1 month ago');
    expect(formatRelativeDate(iso(2026, 6, 5), now)).toBe('2 months ago');
    expect(formatRelativeDate(iso(2025, 9, 5), now)).toBe('11 months ago');
    expect(formatRelativeDate(iso(2025, 8, 5), now)).toBe('1 year ago');
    expect(formatRelativeDate(iso(2023, 8, 5), now)).toBe('3 years ago');
  });

  it('future dates read as today (defensive)', () => {
    expect(formatRelativeDate(iso(2026, 8, 6), now)).toBe('today');
    expect(formatRelativeDate(iso(2027, 1, 1), now)).toBe('today');
  });

  it('null / empty / invalid input returns null', () => {
    expect(formatRelativeDate(null, now)).toBeNull();
    expect(formatRelativeDate(undefined, now)).toBeNull();
    expect(formatRelativeDate('', now)).toBeNull();
    expect(formatRelativeDate('not-a-date', now)).toBeNull();
    expect(formatRelativeDate('2026-13-99T00:00:00Z', now)).toBeNull();
  });

  it('defaults to the current date when no reference is given', () => {
    expect(formatRelativeDate(new Date().toISOString())).toBe('today');
  });
});

describe('hitPlatforms', () => {
  it('falls back to the primary platform when platforms is absent or empty', () => {
    expect(hitPlatforms({ platform: 'twitch' })).toEqual(['twitch']);
    expect(hitPlatforms({ platform: 'twitch', platforms: [] })).toEqual(['twitch']);
  });

  it('normalizes dedupe membership to primary-first, deduped, lowercase', () => {
    expect(hitPlatforms({ platform: 'twitch', platforms: ['youtube', 'twitch'] })).toEqual(['twitch', 'youtube']);
    expect(hitPlatforms({ platform: 'kick', platforms: ['youtube', 'kick', 'youtube'] })).toEqual(['kick', 'youtube']);
    expect(hitPlatforms({ platform: 'Twitch', platforms: ['YouTube'] })).toEqual(['twitch', 'youtube']);
  });
});

describe('resolveOpenTargets', () => {
  const hit = (over: Partial<ArchiveSearchHit> = {}): ArchiveSearchHit => ({
    kind: 'transcript',
    platform: 'twitch',
    video_id: 'v1',
    offset_sec: 0,
    text: 'x',
    score: 1,
    ...over,
  });
  const videos: Record<string, ArchiveVideoRow> = {
    'twitch:v1': { platform: 'twitch', video_id: 'v1', channel: 'srdogg', title: 'VOD A', canonical_key: 'k1' },
    'youtube:yt1': { platform: 'youtube', video_id: 'yt1', channel: 'srdogg', title: 'VOD C', canonical_key: 'k1' },
    'kick:k1': { platform: 'kick', video_id: 'k1', channel: 'srdoglol', title: 'VOD B', canonical_key: 'k1' },
    'twitch:orphan': { platform: 'twitch', video_id: 'orphan', title: 'NO KEY' },
  };

  it('resolves siblings via canonical_key, primary first', () => {
    const targets = resolveOpenTargets(hit({ platforms: ['youtube', 'kick', 'twitch'] }), videos);
    expect(targets.map((t) => t.platform)).toEqual(['twitch', 'youtube', 'kick']);
    expect(targets[1].video?.video_id).toBe('yt1');
    expect(targets[2].video?.video_id).toBe('k1');
  });

  it('keeps only the primary when no video map exists (graceful degradation)', () => {
    expect(resolveOpenTargets(hit({ platforms: ['twitch', 'youtube'] }), {})).toEqual([
      { platform: 'twitch', video: undefined },
    ]);
  });

  it('drops siblings when the primary row lacks canonical_key', () => {
    const targets = resolveOpenTargets(hit({ video_id: 'orphan', platforms: ['twitch', 'youtube'] }), videos);
    expect(targets.map((t) => t.platform)).toEqual(['twitch']);
  });
});

describe('pickLeastOpenedTarget', () => {
  const targets: ArchiveOpenTarget[] = [
    { platform: 'twitch', video: undefined },
    { platform: 'youtube', video: undefined },
    { platform: 'kick', video: undefined },
  ];

  it('picks the least-opened platform; ties resolve primary-first; unknown counts read 0', () => {
    expect(pickLeastOpenedTarget(targets, {}).platform).toBe('twitch');
    expect(pickLeastOpenedTarget(targets, { twitch: 3, youtube: 1, kick: 4 }).platform).toBe('youtube');
    expect(pickLeastOpenedTarget(targets, { twitch: 3, youtube: 3, kick: 1 }).platform).toBe('kick');
    expect(pickLeastOpenedTarget(targets, { twitch: 1, youtube: 3, kick: 1 }).platform).toBe('twitch');
  });
});
