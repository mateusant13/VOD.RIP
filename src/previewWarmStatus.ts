/**
 * The ONE place the client asks `GET /api/preview/warm/status`.
 *
 * MEASURED 2026-11-26: a `POST /api/preview/session` opened at 17:16:11.468 was
 * answered 200 at 17:18:52.385 — 60.9 s after the browser had already aborted
 * at 60.008 s (`state/preview-timing.jsonl`, `start_timeout:session`) — while
 * the API's event loop produced zero output for 160.9 s. The client had been
 * asking this one route without any bound: the caller (`fetchWarmPreviewSession`
 * in `previewPlayerUtils`) is a bare `fetch` with no in-flight dedupe, no
 * cache, and no ceiling, so every pointer event that re-ran a caller minted a
 * fresh request. A route that reads the disk on the event loop must not be
 * callable faster than the disk can answer.
 *
 * So the transport is guarded here, once, and both lanes (hover prefetch and
 * the pointerdown probe) go through it:
 *
 * - ONE request in flight per `url|height`. Overlapping callers join the open
 *   request instead of opening a second socket.
 * - A delivered answer with no session is reused for `WARM_STATUS_MISS_TTL_MS`:
 *   a cold row must be re-probed quickly, or a click that arrives after the
 *   warm landed would pay the POST it no longer needs. A hit is not cached as
 *   an answer — its session is single-use (see below).
 * - A hard ceiling: `WARM_STATUS_MAX_POLLS` requests per key per
 *   `WARM_STATUS_WINDOW_MS` rolling window. Past it the last answer (usually
 *   `null`) is returned and NO request is made until the window rolls.
 * - A failure backs off exponentially with jitter (`BASE * 2^n`, ±25 %, capped)
 *   instead of being retried on the next event.
 *
 * A LIVE SERVER SESSION IS SINGLE-USE. `session=1` mints a real session that
 * the caller either claims (the popup, `takeEarlyPreviewSession`) or deletes
 * after the orphan window. Handing the same body to a second caller would give
 * two owners one session and the prefetch's orphan timer would then delete the
 * session the player is holding. So only the caller that OPENED the request
 * receives `session`; a joiner gets the same answer with `session: null` and
 * falls back to its own POST, which is the lane it already had.
 */
import type { PreviewSessionResponse } from './types';

/** What the route answers that the client reads; the rest passes through. */
export type WarmStatusAnswer = {
  ready?: boolean;
  session_available?: boolean;
  session?: PreviewSessionResponse | null;
  session_error?: string;
  head_mode?: string;
  playlist_cached?: boolean;
  [key: string]: unknown;
};

/** Declared ceiling: requests per `url|height` per `WARM_STATUS_WINDOW_MS`. */
export const WARM_STATUS_MAX_POLLS = 8;
/** The ceiling's rolling window. */
export const WARM_STATUS_WINDOW_MS = 60_000;
/** A miss (or a non-session answer) is re-asked this soon — the click needs it. */
export const WARM_STATUS_MISS_TTL_MS = 2_000;
/** First failure backoff; doubles per consecutive failure, with jitter. */
export const WARM_STATUS_RETRY_BASE_MS = 250;
export const WARM_STATUS_RETRY_MAX_MS = 4_000;

type Entry = {
  /** Start of the current ceiling window. */
  windowStart: number;
  /** Requests actually made inside that window. */
  requests: number;
  /** Consecutive failures; reset by any answered request. */
  failures: number;
  /** Earliest time the next request may be made (failure backoff). */
  retryAt: number;
  /** When the last answer landed (0 = never). */
  answeredAt: number;
  /** The last answer, with any session already stripped (single-use). */
  answer: WarmStatusAnswer | null;
  /** Whether that answer's row could serve a session from disk. */
  hasBody: boolean;
};

const _entries = new Map<string, Entry>();
const _inflight = new Map<string, Promise<WarmStatusAnswer | null>>();

function _key(url: string, preferHeight: number): string {
  return `${url}|${Math.round(preferHeight) || 0}`;
}

function _backoffMs(failures: number): number {
  const raw = Math.min(
    WARM_STATUS_RETRY_BASE_MS * 2 ** Math.max(0, failures - 1),
    WARM_STATUS_RETRY_MAX_MS,
  );
  // ±25 %: a rail of rows that failed together must not retry together.
  return Math.round(raw * (0.75 + Math.random() * 0.5));
}

function _entryFor(key: string, now: number): Entry {
  let entry = _entries.get(key);
  if (!entry) {
    if (_entries.size >= 512) {
      // Bounded like every other hint map here: drop the ones whose window
      // has already rolled, then start over rather than grow without limit.
      for (const [k, e] of _entries) {
        if (now - e.windowStart >= WARM_STATUS_WINDOW_MS) _entries.delete(k);
      }
      if (_entries.size >= 512) _entries.clear();
    }
    entry = {
      windowStart: now,
      requests: 0,
      failures: 0,
      retryAt: 0,
      answeredAt: 0,
      answer: null,
      hasBody: false,
    };
    _entries.set(key, entry);
    return entry;
  }
  if (now - entry.windowStart >= WARM_STATUS_WINDOW_MS) {
    entry.windowStart = now;
    entry.requests = 0;
    entry.failures = 0;
    entry.retryAt = 0;
  }
  return entry;
}

/**
 * The cached answer while it is still fresh, else `undefined`.
 *
 * A MISS is reusable for `WARM_STATUS_MISS_TTL_MS`: the answer is complete (the
 * row has nothing to serve) and re-asking it is pure cost. A row that DID have a
 * body is never answered from cache — its session went to the caller that
 * opened the request, so a later ask must make a real one (still ceiling-bounded)
 * or a warm click would fall back to the POST that the disk lane exists to skip.
 */
function _fresh(entry: Entry, now: number): WarmStatusAnswer | null | undefined {
  if (!entry.answeredAt || entry.hasBody) return undefined;
  return now - entry.answeredAt < WARM_STATUS_MISS_TTL_MS ? entry.answer : undefined;
}

async function _fetchOnce(url: string, preferHeight: number): Promise<WarmStatusAnswer | null> {
  try {
    const res = await fetch(
      `/api/preview/warm/status?url=${encodeURIComponent(url)}&session=1`
      + `&prefer_height=${Math.round(preferHeight) || 0}`,
    );
    if (!res.ok) return null;
    const body = (await res.json()) as WarmStatusAnswer | null;
    return body && typeof body === 'object' ? body : null;
  } catch {
    return null;
  }
}

/**
 * Ask whether `url`'s warm head can serve a session right now.
 *
 * Never throws. `null` means "no answer, take your fallback lane" — a miss, a
 * failure, the ceiling, or an answer whose row has no servable session. Only
 * the caller that opened the request can receive `session`; joiners get it
 * stripped (see the module comment).
 */
export async function requestWarmStatus(
  url: string,
  preferHeight = 0,
): Promise<WarmStatusAnswer | null> {
  const trimmed = url.trim();
  if (!trimmed) return null;
  const key = _key(trimmed, preferHeight);

  const pending = _inflight.get(key);
  // JOIN, DO NOT OPEN: the answer is shared, the session is not.
  if (pending) return pending.then((ans) => (ans ? { ...ans, session: null } : ans));

  const now = Date.now();
  const entry = _entryFor(key, now);

  const cached = _fresh(entry, now);
  if (cached !== undefined) return cached;

  if (now < entry.retryAt) return entry.answer;
  if (entry.requests >= WARM_STATUS_MAX_POLLS) return entry.answer;

  entry.requests += 1;
  const promise = _fetchOnce(trimmed, preferHeight).then((body) => {
    const at = Date.now();
    if (!body) {
      entry.failures += 1;
      entry.retryAt = at + _backoffMs(entry.failures);
      entry.answer = null;
      entry.hasBody = false;
      return null;
    }
    const session =
      body.session && body.session.session_id && body.session.master_url ? body.session : null;
    entry.failures = 0;
    entry.retryAt = 0;
    entry.answeredAt = at;
    entry.hasBody = session !== null;
    // The session goes to THIS caller only; the cache keeps the session-less
    // answer so a later call cannot resurrect a batch that already has an owner.
    entry.answer = session ? { ...body, session: null } : body;
    return body;
  });
  _inflight.set(key, promise);
  try {
    return await promise;
  } finally {
    if (_inflight.get(key) === promise) _inflight.delete(key);
  }
}

/** Test seam: forget every cached answer, ceiling and backoff state. */
export function __resetWarmStatusGuard(): void {
  _entries.clear();
  _inflight.clear();
  _batchInflight.clear();
  _batchAnswers.clear();
}

const _batchInflight = new Map<string, Promise<Map<string, WarmStatusAnswer>>>();
/**
 * A batch's answers are a disk fact (`session_available`), not a single-use
 * session, so they may be reused briefly. The channel effect re-runs on every
 * list render; without this each re-run re-paid the probe a *warm* list did not
 * need. Short on purpose: a row warmed after the probe must not look cold long.
 */
const WARM_STATUS_BATCH_TTL_MS = 5_000;
/** Number of channel rows covered by each status wave. */
export const CHANNEL_WARM_STATUS_BATCH_SIZE = 8;
const _batchAnswers = new Map<string, { at: number; answers: Map<string, WarmStatusAnswer> }>();

/**
 * ONE `warm/status` answer for many rows: `POST /api/preview/warm/status/batch`.
 *
 * The channel wave warms up to 8 rows at once; asking each of them with a GET
 * is the per-row pattern that produced the 2026-11-26 storm. This is the
 * batched probe the wave uses, and it MINTS NOTHING (the route passes
 * `session=0`), so its answers seed the click's "can this row serve from disk"
 * hint without costing a session.
 *
 * Returns an empty map on any failure — a hint is optional.
 */
export async function prefetchWarmStatusBatch(
  urls: readonly string[],
  preferHeight = 0,
): Promise<Map<string, WarmStatusAnswer>> {
  const unique = [...new Set(urls.map((u) => u.trim()).filter(Boolean))].slice(0, 64);
  if (unique.length === 0) return new Map();
  // ONE in-flight batch per (rows, height): the channel effect re-runs on every
  // list render, and a second connection asking the same question is the same
  // defect at the batch lane.
  const key = `${Math.round(preferHeight) || 0}|${[...unique].sort().join(',')}`;
  const pending = _batchInflight.get(key);
  if (pending) return pending;
  const cached = _batchAnswers.get(key);
  if (cached && Date.now() - cached.at < WARM_STATUS_BATCH_TTL_MS) return cached.answers;
  const promise = _fetchWarmStatusBatch(unique, preferHeight).then((answers) => {
    if (answers.size) {
      if (_batchAnswers.size >= 32) _batchAnswers.clear();
      _batchAnswers.set(key, { at: Date.now(), answers });
    }
    return answers;
  });
  _batchInflight.set(key, promise);
  try {
    return await promise;
  } finally {
    if (_batchInflight.get(key) === promise) _batchInflight.delete(key);
  }
}

async function _fetchWarmStatusBatch(
  unique: string[],
  preferHeight: number,
): Promise<Map<string, WarmStatusAnswer>> {
  const out = new Map<string, WarmStatusAnswer>();
  try {
    const res = await fetch('/api/preview/warm/status/batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ urls: unique, prefer_height: Math.round(preferHeight) || 0 }),
    });
    if (!res.ok) return out;
    const body = (await res.json()) as { rows?: Array<{ url?: string; status?: WarmStatusAnswer }> } | null;
    for (const row of body?.rows ?? []) {
      if (row?.url && row.status && typeof row.status === 'object') out.set(row.url, row.status);
    }
  } catch {
    /* a hint we could not read is not a warm failure */
  }
  return out;
}
