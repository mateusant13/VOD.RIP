/**
 * Pure helpers for the archive search UI (ArchiveSearchPopup).
 * No DOM, no network — everything here is unit-testable.
 */

export interface ArchiveSearchHit {
  /** 'title' = local video-title match; 'youtube' = remote channel-search hit. */
  kind: 'transcript' | 'message' | 'title' | 'youtube';
  platform: string;
  /** Every platform where the same canonical VOD exists (dedupe membership),
   *  always including `platform`. Absent on older backend responses —
   *  consumers fall back to [platform] (see hitPlatforms). */
  platforms?: string[];
  video_id: string;
  offset_sec: number;
  text: string;
  /** Chat author (message hits only): displayed name or @handle as stored. */
  author?: string | null;
  score: number;
  /** Extras from the owning videos row (null when no video row exists). */
  channel?: string | null;
  title?: string | null;
  /** WS-4: original (non-auto-translated) title when the API supplied it. */
  originalTitle?: string | null;
  date?: string | null;
  video_kind?: string | null;
  /** Transcript language tag ('pt' | 'en' | other code); null for chat rows. */
  lang?: string | null;
  /** WS-3: detected channel language of the hit's channel (null = unknown). */
  channel_language?: string | null;
  /** Remote hits only. */
  duration_sec?: number | null;
  duration_string?: string | null;
  thumbnail_url?: string | null;
  /** Concept (embedding) hit — true only for the semantic search pass. */
  semantic?: boolean;
  /** True when the hit matched fewer than all query tokens (closest-match). */
  partial?: boolean;
  /** Chat role badges (message hits only), stored as JSON text in the archive DB. */
  badges?: string | null;
}

/**
 * One stretch of a video where several of the query's words land together —
 * the backend's answer to "I remember roughly what was said, not the exact
 * phrase". `hit` is the row to open/seek to (closest to the bucket's middle).
 */
export interface ArchiveSearchMoment {
  platform: string;
  video_id: string;
  /** Bucket bounds in seconds from the start of the video. */
  start_sec: number;
  end_sec: number;
  /** Which query terms actually landed in this bucket (accent-folded). */
  terms: string[];
  /** How many rows matched inside the bucket. */
  hits: number;
  /** The row a UI should open/seek: nearest the middle of the exchange. */
  hit: ArchiveSearchHit;
}

export interface ArchiveVideoRow {
  platform: string;
  video_id: string;
  channel?: string | null;
  title?: string | null;
  /** WS-4: original (non-auto-translated) title when the API supplied it. */
  originalTitle?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  duration_sec?: number | null;
  archive_path?: string | null;
  canonical_key?: string | null;
  status?: string | null;
  kind?: string | null;
  /** Backend-stamped user-facing reason this video's captions are PARKED
   *  behind a YouTube age gate (and what would release it). Reversible: the
   *  park clears on sign-in, so this is never a permanent "no captions".
   *  Absent on older builds and on every non-parked row — treat missing as
   *  "not parked", never as an empty state. */
  captions_parked_reason?: string | null;
}

export const ARCHIVE_PLATFORMS = ['youtube', 'twitch', 'kick'] as const;
export const ARCHIVE_KINDS = ['vod', 'clip', 'short', 'live', 'video'] as const;
export type ArchiveKind = (typeof ARCHIVE_KINDS)[number];

/**
 * Kind values offered as search filter chips — LIVE is hidden so search is
 * VOD-only (kindLabel('live') still renders badges on stored hits).
 */
export const ARCHIVE_FILTER_KINDS = ['vod', 'clip', 'short', 'video'] as const;

/**
 * Content sources offered as multi-select filter chips. 'both' is NOT an
 * option — every source is toggled individually. 'video' is the backend's
 * title-text-only pass (rows come back kind='title'), so its chip is labelled
 * 'title' to keep it apart from the VIDEO *kind* chip. Selected set goes
 * comma-joined; only the complete triple collapses to the omitted param
 * (backend default 'both' = everything — titles included).
 */
export const ARCHIVE_SOURCES = ['transcript', 'chat', 'video'] as const;
export type ArchiveSource = (typeof ARCHIVE_SOURCES)[number];

/** Opening selection: transcripts + chat + title matches ON. Titles are part
 *  of the default search surface — the owner directive is "busca por título
 *  funcionando em kick/twitch/youtube", and a default where titles never
 *  appear without a manual chip click fails it. (All three on the wire is
 *  exactly the backend's 'both', so buildSearchUrl omits the param — the two
 *  are equivalent.) */
export const ARCHIVE_SOURCE_DEFAULTS: readonly ArchiveSource[] = ['transcript', 'chat', 'video'];

/** Transcript language filter values sent to /api/archive/search?lang=… */
export const ARCHIVE_LANGS = ['pt', 'en', 'es'] as const;
export type ArchiveLang = (typeof ARCHIVE_LANGS)[number];

export const ARCHIVE_LANG_LABELS: Record<string, string> = {
  pt: 'PT-BR',
  en: 'EN',
  es: 'ES',
};

export const ARCHIVE_KIND_LABELS: Record<ArchiveKind, string> = {
  vod: 'VOD',
  clip: 'CLIP',
  short: 'SHORT',
  live: 'LIVE',
  video: 'VIDEO',
};

/** i18n keys for the source-filter labels. The query PARAM values stay
 * stable (transcript|chat|video — buildSearchUrl joins the selection
 * comma-joined; ONLY the full triple is omitted, which is the backend's
 * 'both' = everything including titles). 'video' is the token the backend
 * uses for the title pass; the chip reads 'title' because that is what the
 * rows are. */
export const ARCHIVE_SOURCE_LABELS: Record<ArchiveSource, string> = {
  transcript: 'transcription',
  chat: 'chat',
  video: 'title',
};

/** Upper-case label for a kind value; unknown/empty stays as-is. */
export function kindLabel(kind: string | null | undefined): string {
  if (!kind) return '';
  const label = ARCHIVE_KIND_LABELS[kind as ArchiveKind];
  return label ?? String(kind);
}

/**
 * Deep-payload `video_kind` → the kind chips that accept a row of that kind.
 *
 * CONTRACT (backend routers/archive.py, DEEP-SWEEP dicts only): `video_kind`
 * is optional and its value comes from the SEARCH vocabulary 'vod' | 'short'
 * | 'stream'. Within the deep payload the sweep's content_kind 'video' is
 * mapped to 'vod' server-side (same map as the DB seeder), which is why the
 * virtual VIDEO chip reads 'vod' here — the claim "no literal
 * 'video'/'clip'/'live' value is ever emitted" holds for the DEEP-SWEEP rows
 * ONLY. DB CHECK and list hits do emit those literals (the list is filtered
 * server-side by _kind_match_sql instead); this helper is deep-rows-only, so
 * it never sees them. 'live'/'stream' chips both mean a recorded broadcast.
 *
 * A kind outside this table is unclassifiable client-side → treated like an
 * absent kind (see kindChipMatchesRow), never like a mismatch.
 */
const KIND_CHIPS_BY_VIDEO_KIND: Record<string, readonly string[]> = {
  vod: ['vod', 'video'],
  short: ['short'],
  stream: ['live', 'stream'],
};
// 'stream' → ['live','stream'] is deliberately UNSATISFIABLE by the chip
// set: ARCHIVE_FILTER_KINDS has no 'live'/'stream' chips (search is VOD-only
// by design), so no selection can ever include either literal and a stream
// row stays hidden under every filterable chip. This mirrors the virtual-video
// clause in _kind_match_sql (kind NOT IN ('short','clip','live','stream')).
// Keep the entry — without it a stream row would look unclassifiable, take
// the absent/unknown-kind fallback in kindChipMatchesRow, and stay visible.

/**
 * Does a deep-sweep row satisfy the selected kind chips? The list results are
 * filtered server-side by `_kind_match_sql`; the sweep payload is not, so the
 * section re-checks here against the locked vocabulary above.
 *
 * Empty selection = no kind filter = everything. An ABSENT `videoKind` means
 * the payload carries no kind (the key is omitted for unknown), which is NOT
 * a mismatch — hide it and a chip looks like it deleted the section, the
 * exact symptom this filter fixes. Unknown rows therefore stay visible under
 * any selection (forward-compatible with older backends).
 */
export function kindChipMatchesRow(
  kinds: readonly string[],
  videoKind: string | null | undefined,
): boolean {
  if (kinds.length === 0) return true;
  const chips = videoKind ? KIND_CHIPS_BY_VIDEO_KIND[videoKind.toLowerCase()] : undefined;
  if (!chips) return true;
  return chips.some((chip) => kinds.includes(chip));
}

/**
 * Every platform where the hit's canonical VOD exists, PRIMARY platform
 * first. The backend `platforms` field (dedupe membership) is optional and
 * may arrive in dedupe-view order — normalize to primary-first, deduped,
 * lowercase so callers can rely on the order (logo row, tie-breaks).
 */
export function hitPlatforms(hit: Pick<ArchiveSearchHit, 'platform' | 'platforms'>): string[] {
  const list = Array.isArray(hit.platforms) && hit.platforms.length > 0 ? hit.platforms : [hit.platform];
  const ordered: string[] = [];
  for (const p of [(hit.platform || '').toLowerCase(), ...list]) {
    const k = (p || '').toLowerCase();
    if (k && !ordered.includes(k)) ordered.push(k);
  }
  return ordered;
}

/** True for a real calendar date in YYYY-MM-DD (2026-02-30 is invalid). */
export function isValidDateParam(s: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
  const [y, m, d] = s.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d));
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
}

/** Local-timezone YYYY-MM-DD for "today" (the date pickers show local dates). */
export function todayIso(): string {
  const d = new Date();
  const m = `${d.getMonth() + 1}`.padStart(2, '0');
  const day = `${d.getDate()}`.padStart(2, '0');
  return `${d.getFullYear()}-${m}-${day}`;
}

/** Local calendar date of `d` as a UTC-midnight timestamp (day granularity). */
function localDayNumber(d: Date): number {
  return Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
}

/**
 * Relative "X ago" label for an ISO timestamp vs the current local date
 * (same local-timezone discipline as todayIso). Ladder: today → yesterday
 * → 2–13 days → 2–5 weeks → 1–11 months → years. Null/empty/invalid input
 * → null; future dates read as "today" (defensive).
 *
 * `now` is injectable so tests are deterministic; production uses new Date().
 */
export function formatRelativeDate(iso: string | null | undefined, now: Date = new Date()): string | null {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  const days = Math.round((localDayNumber(now) - localDayNumber(d)) / 86_400_000);
  if (days <= 0) return 'today';
  if (days === 1) return 'yesterday';
  if (days <= 13) return `${days} days ago`;
  if (days <= 35) return `${Math.floor(days / 7)} weeks ago`; // 2–5 weeks, always plural
  // Whole calendar months; a day-of-month later than today's means the
  // latest month isn't complete yet (a >35-day gap always spans ≥1 month).
  let months = (now.getFullYear() - d.getFullYear()) * 12 + (now.getMonth() - d.getMonth());
  if (d.getDate() > now.getDate()) months -= 1;
  if (months < 12) return months === 1 ? '1 month ago' : `${months} months ago`;
  const years = Math.floor(months / 12);
  return years === 1 ? '1 year ago' : `${years} years ago`;
}

export interface ArchiveSearchFilterParams {
  query: string;
  /** Empty/omitted = all channels; comma-joined slugs match ANY of them. */
  channel?: string | null;
  /** Empty = all platforms; multiple join as comma-separated. */
  platforms?: readonly string[] | null;
  /** Empty = all kinds; multiple join as comma-separated. */
  kinds?: readonly string[] | null;
  /**
   * Selected content sources (multi-select). Sent comma-joined for any
   * selection that is NOT the complete triple ("transcript,chat" is the UI
   * default and DOES go on the wire — titles off). Empty/null/undefined →
   * all (backend default 'both'); the full triple collapses to the omitted
   * param for the same reason.
   */
  source?: ArchiveSource[] | null;
  /** Scope the search to a single archived video id; omitted when unset. */
  videoId?: string | null;
  /** YYYY-MM-DD inclusive bounds on started_at; empty = unset. */
  dateFrom?: string | null;
  dateTo?: string | null;
  /** Transcript language filter ('pt' | 'en'); omitted when unset. */
  lang?: string | null;
  /** Chat author filter — comma-separate multiple users ("a,b" matches ANY;
   *  '@' tolerated — YouTube stores the @handle, Twitch/Kick the displayed
   *  name). With an empty query the backend returns those authors' whole
   *  history, newest first. Omitted when unset. */
  username?: string | null;
  limit?: number;
  /** Explicitly opt OUT of the backend's auto channel-scope (hint=0). */
  hint?: boolean;
  /** Concept search: embedding pass over transcript segments (semantic=1). */
  semantic?: boolean;
  /** exact (consecutive phrase) | broad | semantic. ALWAYS sent on the
   *  wire — the backend default is 'broad', so omission would silently
   *  turn an exact-phrase search into fuzzy matching. */
  mode?: 'exact' | 'broad' | 'semantic';
}

/** Query-string for GET /api/archive/search — omits unset filters. */
export function buildSearchUrl(p: ArchiveSearchFilterParams): string {
  const params = new URLSearchParams();
  params.set('q', p.query.trim());
  if (p.channel) params.set('channel', p.channel);
  const platforms = (p.platforms ?? []).filter(Boolean);
  if (platforms.length > 0) params.set('platform', platforms.join(','));
  const kinds = (p.kinds ?? []).filter(Boolean);
  if (kinds.length > 0) params.set('kind', kinds.join(','));
  const sources = (p.source ?? []).filter(Boolean);
  // ONLY the complete triple (or an empty selection) collapses to the omitted
  // param — omission is the backend's 'both', which is the same set. Any
  // narrower selection must go on the wire explicitly, or turning a chip off
  // would be a no-op. The opening default is the full triple
  // (ARCHIVE_SOURCE_DEFAULTS: transcript+chat+title), so the first request
  // omits the param. Order is normalised to ARCHIVE_SOURCES so the URL
  // depends on the selected SET, not the click sequence (the backend parses
  // a set).
  const selected = new Set<ArchiveSource>(sources);
  if (selected.size > 0 && ARCHIVE_SOURCES.some((s) => !selected.has(s))) {
    params.set('source', ARCHIVE_SOURCES.filter((s) => selected.has(s)).join(','));
  }
  if (p.videoId) params.set('video_id', p.videoId);
  const dateFrom = p.dateFrom && isValidDateParam(p.dateFrom) ? p.dateFrom : null;
  const dateTo = p.dateTo && isValidDateParam(p.dateTo) ? p.dateTo : null;
  if (dateFrom) params.set('date_from', dateFrom);
  if (dateTo) params.set('date_to', dateTo);
  if (p.lang) params.set('lang', p.lang);
  const username = (p.username ?? '').trim().replace(/^@/, '');
  if (username) params.set('username', username);
  if (p.hint === false) params.set('hint', '0');
  if (p.semantic) params.set('semantic', '1');
  params.set('mode', p.mode ?? 'exact');
  params.set('limit', String(p.limit ?? 30));
  return `/api/archive/search?${params.toString()}`;
}

export interface ArchiveChatMessage {
  platform: string;
  video_id: string;
  offset_sec: number;
  user_id?: string;
  username: string;
  text: string;
  badges?: string | null;
  emotes?: string | null;
  /** Platform chat username color (#RRGGBB); null = palette fallback. */
  color?: string | null;
  ts?: string | null;
  /** Collapsed duplicate run length (1 = a single message, N = N identical). */
  spam_count?: number;
}

/** Background indexing work kicked by a search (backend fires it lazily).
 *  Kind values are the backend's own: 'chat' = Twitch chat backfill,
 *  'transcribe' = whisper transcription job. */
export interface ArchiveEnrichEntry {
  platform: string;
  video_id: string;
  kind: 'chat' | 'transcribe';
  channel?: string;
  title?: string;
}

/** Distinct enrichment kinds with per-kind counts, first-seen order — the
 *  'Indexando' line shows each kind once ('retrocesso de chat (2)') instead
 *  of one label per entry. */
export function enrichKindCounts(
  entries: readonly ArchiveEnrichEntry[],
): Array<{ kind: ArchiveEnrichEntry['kind']; count: number }> {
  const order: ArchiveEnrichEntry['kind'][] = [];
  const counts = new Map<ArchiveEnrichEntry['kind'], number>();
  for (const e of entries) {
    if (!counts.has(e.kind)) order.push(e.kind);
    counts.set(e.kind, (counts.get(e.kind) ?? 0) + 1);
  }
  return order.map((kind) => ({ kind, count: counts.get(kind) ?? 0 }));
}

/** Whether the concept (embedding) pass could answer, and over how much of the
 *  archive. Present on every `mode=semantic` response: `served:false` arrives
 *  as a 503 whose `detail` sentence names the reason, and `served:true` rides
 *  on the 200 so the UI can say how much of the corpus the ranking saw. */
export interface ArchiveSemanticIndex {
  /** Transcript segments carrying a vector. */
  indexed: number;
  /** Transcript rows in the archive (the denominator). */
  transcripts: number;
  /** indexed / transcripts, rounded to 4 decimals by the API. */
  coverage_fraction: number;
  missing?: number;
  head_id?: number;
  table_max_id?: number;
  /** mtime of the persisted vector matrix — when the index last moved. */
  as_of?: string | null;
  matrix?: 'ready' | 'absent';
  /** Why coverage is what it is ("backfill disabled by feature …"). */
  backfill?: { state?: string; detail?: string };
}

export interface ArchiveSemanticStatus {
  served: boolean;
  reason: string | null;
  matches: number;
  model?: string | null;
  model_available?: boolean;
  index?: ArchiveSemanticIndex;
}

export interface ArchiveSearchResponse {
  hits: ArchiveSearchHit[];
  enriching: ArchiveEnrichEntry[];
  /** Set when the first query token auto-scoped the search to a channel. */
  channel_hint?: string;
  /** Set when the search gave up instead of failing (e.g. the request-path
   *  timeout). Hits is then empty — this is a retryable note, NOT "no
   *  results", and the popup renders it as an error banner. Mirrors the
   *  sibling /api/archive/search/remote response. */
  error?: string | null;
  /** Only on `mode=semantic`: what the concept pass actually did. */
  semantic?: ArchiveSemanticStatus;
  /** Stretches where several query words land together — the clue-bag
   *  answer ('I remember roughly what was said'). Absent on single-word
   *  queries and on older backends; treat missing as none. */
  moments?: ArchiveSearchMoment[];
}


/** Seconds → mm:ss (h:mm:ss past an hour). Negative/NaN clamp to 00:00. */
export function formatArchiveOffset(sec: number): string {
  const s = Number.isFinite(sec) ? Math.max(0, Math.floor(sec)) : 0;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  const pad = (n: number) => n.toString().padStart(2, '0');
  return h > 0 ? `${h}:${pad(m)}:${pad(rem)}` : `${pad(m)}:${pad(rem)}`;
}

/** Combining marks, stripped after NFD so 'é' folds to 'e'. */
const COMBINING_MARKS = /\p{M}+/gu;

/**
 * Lowercase + diacritic-folded copy of `text`, plus a map from every folded
 * character index back to the ORIGINAL character index (with a sentinel at
 * the end holding `text.length`).
 *
 * The archive's FTS5 index folds diacritics (unicode61 strips marks: ç→c,
 * é→e), so the backend matches 'cesar' against the stored 'César' and
 * 'transcricao' against 'transcrição'. Measured on the live archive
 * 2026-11-15: `transcripts_fts MATCH '"cesar"'` returns 3 rows whose text
 * reads 'Alexandre César'. A highlighter that only lowercases then finds no
 * span in those rows — the hit list shows the segment with NO highlight and
 * `snippetAroundMatch` falls back to the leading window, i.e. the user sees a
 * snippet that does not contain the word they searched for.
 *
 * Folding per character (not the whole string) keeps the map exact even where
 * casefolding or decomposition changes length (İ, ﬁ, Hangul syllables).
 */
export function foldForMatch(text: string): { folded: string; map: number[] } {
  const parts: string[] = [];
  const map: number[] = [];
  for (let i = 0; i < text.length; i += 1) {
    const folded = text[i]
      .toLowerCase()
      .normalize('NFD')
      .replace(COMBINING_MARKS, '');
    for (let k = 0; k < folded.length; k += 1) {
      parts.push(folded[k]);
      map.push(i);
    }
  }
  map.push(text.length); // sentinel: an exclusive end maps to text.length
  return { folded: parts.join(''), map };
}

/**
 * Case-insensitive, diacritic-insensitive, word-boundary matches of every
 * query word in `text`, returned as `[start, end)` ranges into the ORIGINAL
 * text (merged, sorted). Non-word chars inside a query word (e.g. "part-1")
 * still match literally — boundaries only apply around the whole word, so
 * "chat" never highlights inside "chatter".
 *
 * The boundary class stays ASCII `[a-z0-9]`, and folding is what makes that
 * correct for accented Latin: 'César' folds to 'cesar', so the letters around
 * a match are real word characters. A Unicode class (`\p{L}\p{N}`) was tried
 * and made CJK WORSE — scripts without spaces have a letter on both sides, so
 * '映画' stopped matching inside '映画館' (measured 2026-11-15: ASCII class
 * matched, Unicode class returned []). Leaving CJK as "any substring" is also
 * what a CJK reader expects, since there is no word boundary to respect.
 */
export function highlightQuerySpans(text: string, query: string): Array<{ start: number; end: number }> {
  if (!text) return [];
  const words = (query || '')
    .toLowerCase()
    .split(/\s+/)
    .map((w) => w.normalize('NFD').replace(COMBINING_MARKS, ''))
    .filter((w) => w.length > 0);
  if (words.length === 0) return [];
  const ranges: Array<{ start: number; end: number }> = [];
  const { folded, map } = foldForMatch(text);
  for (const word of words) {
    const esc = word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const re = new RegExp(`(^|[^a-z0-9])(${esc})(?![a-z0-9])`, 'g');
    let m: RegExpExecArray | null;
    while ((m = re.exec(folded)) !== null) {
      // Group 2 start = match index + length of the boundary char (group 1).
      const foldedStart = m.index + m[1].length;
      // Folded indices translate back through `map`; the sentinel makes the
      // exclusive end of a match that runs to the end of the text correct.
      ranges.push({
        start: map[foldedStart],
        end: map[Math.min(foldedStart + word.length, map.length - 1)],
      });
      if (m[0].length === 0) re.lastIndex += 1; // paranoid: never loop forever
    }
  }
  if (ranges.length === 0) return [];
  ranges.sort((a, b) => a.start - b.start);
  const merged: Array<{ start: number; end: number }> = [ranges[0]];
  for (let i = 1; i < ranges.length; i += 1) {
    const prev = merged[merged.length - 1];
    const cur = ranges[i];
    if (cur.start <= prev.end) {
      if (cur.end > prev.end) prev.end = cur.end;
    } else {
      merged.push(cur);
    }
  }
  return merged;
}

/** Offset of the first query match in `text`, or -1. */
export function firstMatchIndex(text: string, query: string): number {
  const spans = highlightQuerySpans(text, query);
  return spans.length > 0 ? spans[0].start : -1;
}

/**
 * Compact snippet around the first match: up to `radius` chars on each side.
 * Elides with '…' when text was cut. No match → leading window of the text.
 *
 * The window covers the whole CONTIGUOUS RUN of matched words starting at the
 * first one, not just the first span and not `query.length` of raw text. A
 * multi-word query ('vale da estranheza') is longer than its first word, so
 * measuring with either the first span's end or the whole query's length
 * clipped the tail of the phrase — measured 2026-11-15 with radius=6: the
 * snippet read 'aaaa vale da estr…' and the word 'estranheza' the backend had
 * matched was outside its own snippet. Words separated by real text (not just
 * whitespace) are a different match, so the run stops there.
 */
export function snippetAroundMatch(text: string, query: string, radius = 48): string {
  if (!text) return '';
  const spans = highlightQuerySpans(text, query);
  if (spans.length === 0) {
    return text.length > radius * 2 ? `${text.slice(0, radius * 2).trimEnd()}…` : text;
  }
  const idx = spans[0].start;
  let matchEnd = spans[0].end;
  for (let i = 1; i < spans.length; i += 1) {
    // Only whitespace between the words → same phrase, keep it in the window.
    if (!/^\s*$/.test(text.slice(matchEnd, spans[i].start))) break;
    matchEnd = spans[i].end;
  }
  const start = Math.max(0, idx - radius);
  const end = Math.min(text.length, matchEnd + radius);
  const prefix = start > 0 ? '…' : '';
  const suffix = end < text.length ? '…' : '';
  return `${prefix}${text.slice(start, end).trim()}${suffix}`;
}

/** Messages strictly before the hit offset vs at/after it (marker line slot). */
export function groupChatWindow(
  messages: ArchiveChatMessage[],
  hitOffsetSec: number,
): { before: ArchiveChatMessage[]; after: ArchiveChatMessage[] } {
  const before: ArchiveChatMessage[] = [];
  const after: ArchiveChatMessage[] = [];
  for (const m of messages) {
    const off = Number.isFinite(m.offset_sec) ? m.offset_sec : 0;
    if (off < hitOffsetSec) before.push(m);
    else after.push(m);
  }
  return { before, after };
}

/**
 * Previewable URL for an archived VOD. Mirrors channelUtils.buildVodUrl for
 * the three archive platforms; the kick URL needs the channel slug, so an
 * unknown channel falls back to the plain /videos/ route.
 *
 * Returns '' for watchdog synthetic ids (youtube-live-<slug>-<epoch-ms>):
 * those rows have no real video on the platform (the URL would 404), so
 * callers skip the preview flow. Type stays string so every existing caller
 * keeps compiling; guards check falsiness.
 */
export function buildArchiveVodUrl(platform: string, videoId: string, channel?: string | null): string {
  const p = (platform || '').toLowerCase();
  const id = videoId.trim();
  if (/^[a-z]+-live-[a-z0-9_]+-\d+$/.test(id)) return '';
  if (p === 'twitch') return `https://www.twitch.tv/videos/${id.replace(/^v/, '')}`;
  if (p === 'youtube') return `https://www.youtube.com/watch?v=${id}`;
  const slug = (channel || '').trim();
  return slug ? `https://kick.com/${slug}/videos/${id}` : `https://kick.com/videos/${id}`;
}

/** One openable platform of a hit's canonical VOD — App picks among these. */
export interface ArchiveOpenTarget {
  platform: string;
  video: ArchiveVideoRow | undefined;
}

/**
 * Resolvable per-platform open targets for a hit, primary first. Sibling
 * platforms (same canonical VOD) resolve their video row via canonical_key
 * from the caller's video map; a sibling with no matching row is skipped
 * (no video_id → no playable URL). The primary target always exists — its
 * video row may be absent, in which case App falls back to hit.video_id.
 */
export function resolveOpenTargets(
  hit: ArchiveSearchHit,
  videos: Record<string, ArchiveVideoRow>,
): ArchiveOpenTarget[] {
  const primary = (hit.platform || '').toLowerCase();
  const primaryVideo = videos[`${primary}:${hit.video_id}`];
  const targets: ArchiveOpenTarget[] = [{ platform: primary, video: primaryVideo }];
  if (!primaryVideo?.canonical_key) return targets;
  const seen = new Set([primary]);
  for (const p of hitPlatforms(hit)) {
    if (seen.has(p)) continue;
    const sibling = Object.values(videos).find(
      (v) => (v.platform || '').toLowerCase() === p
        && v.canonical_key && v.canonical_key === primaryVideo.canonical_key,
    );
    if (sibling) {
      seen.add(p);
      targets.push({ platform: p, video: sibling });
    }
  }
  return targets;
}

/** Least-opened platform target — session playback balancing across the
 *  mirrors of a canonical VOD (the backend balances transcription
 *  extraction; this balances playback). Ties resolve to the earlier
 *  candidate (primary-first order); unknown counts read as 0. */
export function pickLeastOpenedTarget(
  targets: readonly ArchiveOpenTarget[],
  openCounts: Record<string, number>,
): ArchiveOpenTarget {
  return targets.reduce((best, t) =>
    (openCounts[t.platform] ?? 0) < (openCounts[best.platform] ?? 0) ? t : best,
    targets[0],
  );
}

/** One playable window of a context join (built by POST /api/archive/context-join). */
export interface ContextJoinSegment {
  platform: string;
  video_id: string;
  channel?: string | null;
  title: string;
  date?: string | null;
  /** Absolute matching-event time (source start + hit offset), absent without provenance. */
  event_at?: string | null;
  /** Playable platform URL (synthetic live-capture ids never reach here). */
  url: string;
  start_sec: number;
  end_sec: number;
  duration_sec: number;
  hits: number;
  texts: string[];
  text: string;
  score: number;
}

/** Raw joined cut plan: merged search windows, capped to `max_sec`. */
export interface ContextJoinPlan {
  query: string;
  mode: string;
  mode_requested: string;
  note?: string | null;
  source: string;
  hits: number;
  window_sec: number;
  max_sec: number;
  segments: ContextJoinSegment[];
  total_sec: number;
  truncated: boolean;
  skipped_unplayable: number;
  /** Unknown means at least one returned window lacks an absolute event timestamp. */
  chronology: 'chronological' | 'unknown';
  /** Local title hits have no moment offset and cannot become a clip window. */
  skipped_no_moment: number;
  /** Visible remote YouTube title hits are outside the local archived planner. */
  remote_hits_excluded: number;
}
