import Hls from 'hls.js';
import { ApiError, apiDelete, apiPost } from './hooks/useApiClient';
import { detectUrlPlatform, isClipUrl } from './channelUtils';
import { isShortsVideo } from './channelContentFilter';
import type { PreviewSessionResponse, PreviewSessionStatusResponse } from './types';
import {
  beginPreviewPriorityWindow,
  backgroundSignal,
  releasePreviewPriority,
  PRIORITY_WINDOW_MS,
} from './lib/backgroundBudget';
import { directApiUrl } from './lib/directApi';
import { noteChannelRowVodWarmMiss } from './previewTiming';
import { requestWarmStatus } from './previewWarmStatus';
import { noteDiag } from './previewDiag';

/** Warm response cache — skip recently-warmed URLs to avoid redundant POSTs. */
const _warmCache = new Map<string, number>();

/**
 * The earliest preview gesture, as a window event.
 *
 * `pointerdown` fires before `click`, so the session request can leave before
 * the popup mounts (`startEarlyPreviewSession`). This App-level listener exists
 * for the OTHER thing the click needs: the origin's connection budget. The
 * background channel wave holds up to six sockets to `/api`, and at click time
 * three of them were measured holding requests that had been outstanding for
 * 8-28 s, which is why the click's own request sat `q=292-629 ms` while the
 * server answered in 12-42 ms. The listener holds the channel wave from this
 * gesture until the preview's first painted frame (see `lib/channelWave.ts`);
 * the popup's own mount is too late for that request.
 */
export const PREVIEW_INTENT_EVENT = 'vodrip:preview-intent';
// 10 min (was 2 min): the 120s TTL re-fired the channel-rail warm every
// ~2 min (observed `extract ok` storm), and the backend extract cache
// (now 128 slots) keeps those entries alive — 2-min re-warm was pure churn.
const _WARM_CACHE_TTL_MS = 600_000;

// Rehydrate from localStorage so restarts reuse recent warms.
(function _initWarmCache() {
  try {
    const raw = localStorage.getItem('warmCache');
    if (raw) {
      const obj = JSON.parse(raw);
      const now = Date.now();
      for (const [k, v] of Object.entries(obj)) {
        if (typeof v === 'number' && now - v < _WARM_CACHE_TTL_MS) {
          _warmCache.set(k, v);
        }
      }
    }
  } catch { /* localStorage unavailable or corrupted */ }
})();

// Coalesced: a rail of rows warms in a burst, and each warm used to pay a
// synchronous JSON.stringify of up to 1000 entries plus a localStorage write
// ON THE MAIN THREAD — the exact thread the click's first frame needs
// (audit 2026-11-01). One trailing write per burst; the cache is a hint, so
// losing the last second of it on a hard close costs nothing.
let _persistTimer: number | null = null;
function _persistWarmCache(): void {
  if (_persistTimer != null) return;
  _persistTimer = window.setTimeout(() => {
    _persistTimer = null;
    try {
      const obj: Record<string, number> = {};
      _warmCache.forEach((v, k) => { obj[k] = v; });
      localStorage.setItem('warmCache', JSON.stringify(obj));
    } catch { /* quota exceeded or blocked */ }
  }, 1000);
}

/**
 * Permanent-failure phrases — retrying these can never succeed.
 *
 * Prose is the FALLBACK signal; `ApiError.status` is authoritative. It has to
 * be: the message for a 503 whose body is not JSON falls back to
 * `res.statusText`, which is the literal string "Service Unavailable". The old
 * bare `unavailable` matched that and turned a transient blip into a dead end
 * — the same defect as a backend reporting a timed-out extract as a dead video.
 * Only phrases naming a video-level verdict survive, anchored so that
 * "Service Unavailable" cannot match any of them.
 */
const _PREVIEW_CREATE_FATAL_RE =
  /members-only|membership|this video is unavailable|video unavailable|private video|has been removed|removed by the uploader|does not exist/i;
const _PREVIEW_CREATE_RETRIES = 2;

/** Gone or forbidden for good — a retry would be a lie. */
const _PERMANENT_STATUS = new Set([403, 404, 410]);
/** Throttled or not-ready — a retry is exactly the right move. */
const _TRANSIENT_STATUS = new Set([408, 425, 429]);

/**
 * Would retrying this failure be a lie?
 *
 * Status first, prose only as a fallback for throws that carry no status (a
 * plain Error from a non-HTTP path). This is what keeps a genuine 404 — a
 * video that really is gone — permanent while a 503 timeout stays retryable.
 */
export function isPermanentPreviewFailure(err: unknown): boolean {
  return _isPermanentPreviewFailure(err);
}

function _isPermanentPreviewFailure(err: unknown): boolean {
  if (err instanceof ApiError) {
    if (_PERMANENT_STATUS.has(err.status)) return true;
    if (_TRANSIENT_STATUS.has(err.status) || err.status >= 500) return false;
  }
  const msg = err instanceof Error ? err.message : String(err);
  return _PREVIEW_CREATE_FATAL_RE.test(msg);
}

/**
 * POST /api/preview/session with bounded retries. A click that hits a cold
 * extract under load can 500 once while the server-side chain would succeed
 * a second later (inflight dedupe makes the retry cheap). Permanent failures
 * (404/403/410, or a members-only/removed verdict in the text) throw
 * immediately; a 5xx or a throttle is retried.
 */
export async function createPreviewSessionWithRetry(
  body: {
    url: string;
    crop_start: number;
    crop_end: number;
    prefer_height: number;
  },
  signal?: AbortSignal,
): Promise<PreviewSessionResponse> {
  // In-flight dedup: concurrent calls with the same body share one POST.
  // Handles React StrictMode double-invoke and user double-clicks.
  const key = JSON.stringify(body);
  // Make room before asking for a socket, not after. The create is the first
  // of three requests the player needs (create, manifest, first segment), and
  // the browser queues FIFO - if the background waves own the sockets when this
  // starts, this request waits behind them no matter how fast the server is.
  // The window is self-closing, so it cannot silence the lanes permanently -
  // but it must survive until the FIRST FRAME, not for a fixed 2.5 s. The
  // create runs under `_dedupInflight`, so exactly one of the deduped callers
  // opens the hold and the same one releases it on success (a failed create
  // must not hold the sockets, so the failure path releases too).
  beginPreviewPriorityWindow(PRIORITY_WINDOW_MS, { holdUntilReady: true });
  return _dedupInflight(_sessionCreateInflight, key, async (): Promise<PreviewSessionResponse> => {
    let lastErr: unknown;
    for (let attempt = 0; attempt <= _PREVIEW_CREATE_RETRIES; attempt++) {
      try {
        const created = await apiPost<PreviewSessionResponse>(
          '/api/preview/session',
          body,
          signal ? { signal } : undefined,
        );
        // The HOLD STAYS until the player paints: the attach effect calls
        // `releasePreviewPriority()` on `canplay`, so the socket this create
        // won is still the player's while the manifest and first segment are
        // fetched. (Before this, the window expired at 2 500 ms and the
        // segment queued behind the background waves: measured 2 945-10 693 ms
        // client-side against 16-125 ms server-side, 2026-11-22.)
        return created;
      } catch (err: unknown) {
        lastErr = err;
        // Caller-initiated cancellation (start-phase timeout) is not retried —
        // mirrors apiFetch, which never retries an intentional abort. Without
        // this the 20s timeout would add two dead 1.2s/2.4s backoff sleeps
        // before the error surfaces.
        if (err instanceof DOMException && err.name === 'AbortError') throw err;
        if (_isPermanentPreviewFailure(err)) throw err;
        if (attempt < _PREVIEW_CREATE_RETRIES) {
          // same executor form as useApiClient — tsconfig lib predates ES2024 Promise.withResolvers
          await new Promise<void>((resolve) => { window.setTimeout(resolve, 1200 * (attempt + 1)); });
        }
      }
    }
    // Nothing will paint for this click: give the sockets back now instead of
    // waiting for the 20 s backstop.
    releasePreviewPriority();
    throw lastErr;
  });
}

const _sessionCreateInflight = new Map<string, Promise<PreviewSessionResponse>>();

/**
 * The create body, spelled ONCE.
 *
 * The early (pointerdown) request and the popup's own fallback must ask for the
 * same thing, or the dedupe in `createPreviewSessionWithRetry` never fires and
 * the click pays two sessions. `crop_end=0` is "no trim yet" — the backend falls
 * back to the extract's duration.
 */
export function previewSessionCreateBody(
  url: string,
  durationSec: number,
  preferHeight: number,
): { url: string; crop_start: number; crop_end: number; prefer_height: number } {
  return {
    url,
    crop_start: 0,
    crop_end: durationSec > 0 ? durationSec : 0,
    prefer_height: preferHeight,
  };
}

/**
 * The warm row's player body, straight from disk.
 *
 * `GET /api/preview/warm/status?session=1` answers the SAME shape as
 * `POST /api/preview/session` when the row's warm shell can serve a master with
 * no resolve (today: a YouTube row whose snapshot is on disk). Every other row —
 * cold, a Twitch/Kick warm head, a live/clip URL, or an older backend that does
 * not know the flag — answers without a `session` key, and the caller keeps the
 * unchanged POST path. Never throws: a miss is a fallback, not a failure.
 */
async function fetchWarmPreviewSession(
  url: string,
  preferHeight: number,
): Promise<PreviewSessionResponse | null> {
  // ONE guarded transport for this route (`previewWarmStatus`): a single
  // in-flight request per row, a declared ceiling, and a backoff — a bare
  // `fetch` here let pointer events mint sockets faster than the disk could
  // answer, and the disk read runs on the API's own event loop.
  const body = await requestWarmStatus(url, preferHeight);
  const session = body?.session;
  return session && session.session_id && session.master_url ? session : null;
}

/**
 * Fetch and cache a warm row's session body in the background (hover).
 *
 * Never throws and never deletes on failure: a miss leaves the click on its
 * existing probe/post lane. The cached session IS a live server session, so an
 * unclaimed one is deleted after `EARLY_PREVIEW_SESSION_ORPHAN_MS`, the same
 * window the pointerdown lane holds one for.
 */
export async function prefetchWarmSessionBody(url: string, preferHeight = 0): Promise<PreviewSessionResponse | null> {
  const trimmed = url.trim();
  if (!trimmed) return null;
  const fresh = cachedWarmPreviewSession(trimmed);
  if (fresh) return fresh;
  const body = await fetchWarmPreviewSession(trimmed, preferHeight);
  if (!body) return null;
  _warmSessionBody.set(trimmed, { at: Date.now(), body });
  window.setTimeout(() => {
    const still = _warmSessionBody.get(trimmed);
    if (!still || still.body !== body) return; // claimed (or replaced) — not ours to free
    _warmSessionBody.delete(trimmed);
    if (body.session_id) void apiDelete(`/api/preview/session/${body.session_id}`).catch(() => {});
  }, 20_000);
  return body;
}

/** How long a pointer that never became a click may leave its session open. */
const EARLY_PREVIEW_SESSION_ORPHAN_MS = 20_000;
const _earlySessions = new Map<string, Promise<PreviewSessionResponse>>();

/**
 * Start a warm row's session at the EARLIEST user intent — `pointerdown`, which
 * Windows fires before `click`, and `focus` for the keyboard.
 *
 * MEASURED 2026-11-09 (`verify-warm-instant.mjs --phase`, 8 rows/platform): the
 * first request of a warm click left the browser at **94-483 ms** after the
 * click, because it waited for the popup to mount — React state update, render,
 * commit, then a `useEffect`, then a layout measurement — before it could start
 * a session the backend already had on disk. The same run's best arms were
 * 322-330 ms total, so that wait was the largest removable chunk of the click.
 *
 * Starting here means the request is already answered when the popup mounts; the
 * popup CLAIMS this promise instead of asking again (`takeEarlyPreviewSession`),
 * so exactly one session exists per click. An unconsumed one (a pointer that
 * lands and drags away) is deleted after 20 s rather than held for the TTL.
 *
 * ONE REQUEST, NOT TWO. The disk lane costs a `warm/status` GET before the POST,
 * and that GET is pure loss on a row whose snapshot cannot serve a session.
 * Measured 2026-11-09 (main seat, `warm-gate-after-clicklane.log`): paying it
 * blindly moved warm sessions from 48-80 ms to 84-320 ms. `sessionAvailable`
 * comes from the hover warm the row already paid for, so `false` (or unknown —
 * no hover, an older server) goes STRAIGHT to the POST, and only a row the
 * backend confirmed can serve from disk pays the probe.
 */
export function startEarlyPreviewSession(opts: {
  url: string;
  durationSec: number;
  preferHeight: number;
  sessionAvailable?: boolean;
}): void {
  const url = opts.url.trim();
  if (!url || _earlySessions.has(url)) return;
  // THE CLICK'S CHEAPEST LANE: the hover already fetched the body. MEASURED
  // 2026-11-10: the probe GET cost 219-256 ms on 3 of 6 warm arms even though
  // the row answered `ready` — the request itself was the cost.
  const cachedBody = takeCachedWarmPreviewSession(url);
  if (cachedBody) {
    try { performance.mark('preview-early-session'); } catch { /* diagnostics */ }
    const hit = Promise.resolve(cachedBody);
    _recordEarlySessionGap(url, 'cache');
    _earlySessions.set(url, hit);
    return;
  }
  const known = opts.sessionAvailable ?? _warmSessionAvailable.get(url);
  // WHICH LANE, AND WHY `unknown` PROBES.
  //
  // The disk lane now serves EVERY platform (a YouTube snapshot, or a
  // Twitch/Kick warm head — one predicate in `services.preview.session`), so
  // the probe is the cheap request on any row: the GET answers a whole session
  // from disk in 8-15 ms and the POST costs 48-80 ms even warm. Measured
  // 2026-11-09 (gate `--phase`, 76.6% box load): the SERVER answered that POST
  // in 29-159 ms while the BROWSER queued it for 240-3 996 ms behind the page's
  // other requests — a request the click should not need, and the one it can
  // skip when the disk can serve the row.
  //
  // `false` is the hover warm's own answer ("this row has no servable warm"), so
  // it goes STRAIGHT to the POST and pays ONE request. Unknown (no hover, a row
  // never warmed, an older server) probes: a miss costs one cheap GET before the
  // unchanged POST, a hit removes the create from the click entirely.
  const probe = known !== false;
  const body = previewSessionCreateBody(url, opts.durationSec, opts.preferHeight);
  // The gap probe: `preview-early-session` is stamped HERE (the gesture's own
  // task) and compared with the first `/api/preview/` request's `startTime` once
  // it lands. It answers "does the pointerdown lane actually leave the browser
  // before the popup mounts", which no gate cell reports.
  const lane = probe ? 'probe' : 'post';
  try { performance.mark('preview-early-session'); } catch { /* diagnostics */ }
  // Free the origin's sockets BEFORE this request joins the queue: the channel
  // wave's fetches can be 8-28 s old at this instant (see PREVIEW_INTENT_EVENT).
  try { window.dispatchEvent(new Event(PREVIEW_INTENT_EVENT)); } catch { /* no window */ }
  const promise = (probe
    ? fetchWarmPreviewSession(url, opts.preferHeight)
      .then((warm) => warm ?? createPreviewSessionWithRetry(body))
      .catch(() => createPreviewSessionWithRetry(body))
    : createPreviewSessionWithRetry(body));
  _recordEarlySessionGap(url, lane);
  _earlySessions.set(url, promise);
  promise.then(
    (res) => {
      window.setTimeout(() => {
        if (_earlySessions.get(url) !== promise) return; // the popup claimed it
        _earlySessions.delete(url);
        if (res?.session_id) void apiDelete(`/api/preview/session/${res.session_id}`).catch(() => {});
      }, EARLY_PREVIEW_SESSION_ORPHAN_MS);
    },
    () => { if (_earlySessions.get(url) === promise) _earlySessions.delete(url); },
  );
}

/** The pointerdown→first-request stamp a probe reads off the page. */
export type EarlySessionTiming = {
  url: string;
  lane: 'cache' | 'probe' | 'post';
  mark: number;
  firstRequest: number;
  gap: number;
  name: string;
};

declare global {
  interface Window {
    __previewEarlyTiming?: EarlySessionTiming;
  }
}

/**
 * Stamp the pointerdown→first-request gap on the page, for a probe to read.
 *
 * `window.__previewEarlyTiming` = `{url, lane, mark, firstRequest, gap, name}`.
 * `gap` is the honest number the gate cannot show: the gate stamps its clock
 * before Playwright's own click dispatch (scroll, actionability, hit test, mouse
 * move), so its `@Nms` is not the app's chain.
 */
function _recordEarlySessionGap(url: string, lane: 'cache' | 'probe' | 'post'): void {
  const read = () => {
    try {
      const marks = performance.getEntriesByName('preview-early-session');
      const mark = marks[marks.length - 1];
      const first = performance.getEntriesByType('resource')
        .find((e) => (e as PerformanceResourceTiming).name.includes('/api/preview/')
          && e.startTime >= (mark?.startTime ?? 0));
      if (!mark || !first) return;
      window.__previewEarlyTiming = {
        url,
        lane,
        mark: Math.round(mark.startTime),
        firstRequest: Math.round(first.startTime),
        gap: Math.round(first.startTime - mark.startTime),
        name: first.name.replace(window.location.origin, ''),
      };
    } catch { /* diagnostics only */ }
  };
  // The request's timing entry appears only once the response is dispatched, so
  // poll for up to 3 s instead of guessing two timeouts (measured 2026-11-09:
  // the two-shot version left `__previewEarlyTiming` null on a real click).
  let tries = 0;
  const poll = () => {
    read();
    if (window.__previewEarlyTiming || ++tries >= 30) return;
    window.setTimeout(poll, 100);
  };
  window.setTimeout(poll, 0);
}

/** Claim the session started by `startEarlyPreviewSession` (one owner: the popup). */
export function takeEarlyPreviewSession(url: string): Promise<PreviewSessionResponse> | null {
  const key = url.trim();
  const promise = _earlySessions.get(key);
  if (!promise) return null;
  _earlySessions.delete(key);
  return promise;
}

/** Run `fn` once per `key` while in flight; concurrent callers share the promise. */
function _dedupInflight<K, T>(map: Map<K, Promise<T>>, key: K, fn: () => Promise<T>): Promise<T> {
  const inflight = map.get(key);
  if (inflight) return inflight;
  const promise = fn();
  map.set(key, promise);
  // Cleanup must not open a second rejection branch. `promise.finally(cb)`
  // returns a DERIVED promise that rejects exactly like the original, and
  // dropping it made every failed preview an unhandled rejection in the
  // browser console (measured: one per failing test). `then(onOk, onErr)`
  // with a non-throwing onErr always fulfils, so nothing is left unhandled
  // while the original promise still carries the rejection to the caller.
  // Identity-checked: if a future refactor ever replaces an entry before the
  // older promise settles, this cleanup must not delete the NEWER one.
  const cleanup = () => { if (map.get(key) === promise) map.delete(key); };
  promise.then(cleanup, cleanup);
  return promise;
}

const _warmInflight = new Set<string>();
const _warmTimers = new Map<string, number>();
/**
 * URL → can the DISK lane serve a session right now?
 *
 * Filled by the hover warm's answer (`POST /api/preview/warm` carries
 * `session_available`, computed from the snapshot store with no network). The
 * click needs it BEFORE it pays a request: measured 2026-11-09 (main seat,
 * `warm-gate-after-clicklane.log`), asking `warm/status?...&session=1` on every
 * click cost the status GET (50-130 ms) on top of the unchanged POST for rows
 * with no servable snapshot, and warm sessions went 48-80 ms → 84-320 ms.
 * `undefined` (never warmed, or an old server) reads as "no disk lane".
 */
const _warmSessionAvailable = new Map<string, boolean>();

/** The disk-lane fact the hover warm already paid for, or undefined. */
export function warmSessionAvailable(url: string): boolean | undefined {
  return _warmSessionAvailable.get(url.trim());
}

/**
 * Record the disk-lane answers from ONE batched probe for a whole channel.
 *
 * The per-row probe (`startEarlyPreviewSession`) is only free when the hint is
 * already known; unknown rows pay a GET at pointerdown. The channel wave now
 * asks `POST /api/preview/warm/status/batch` once for the rows it rendered and
 * seeds every answer here, so those clicks read the hint instead of probing.
 * Only a boolean is stored — a row the batch did not answer stays unknown.
 */
export function seedWarmSessionAvailable(answers: ReadonlyMap<string, { session_available?: boolean }>): void {
  answers.forEach((status, url) => {
    const trimmed = url.trim();
    if (!trimmed || typeof status?.session_available !== 'boolean') return;
    if (_warmSessionAvailable.size >= 2000 && !_warmSessionAvailable.has(trimmed)) {
      _warmSessionAvailable.clear();
    }
    _warmSessionAvailable.set(trimmed, status.session_available);
  });
}

/**
 * The warm row's WHOLE session body, fetched at HOVER so the click needs no
 * request at all.
 *
 * MEASURED 2026-11-10 (`verify-warm-instant.mjs --phase`, box at 26 %): the
 * click's first network event was `GET /api/preview/warm/status?session=1`
 * starting 24 ms after the click and answering 219-256 ms later
 * (`ATTRIB: session-get(223ms)-despite-ready` on 3 of 6 arms) — the row was
 * already warm, and the click still paid a round-trip to ask. The hover warm
 * already proves the row can serve from disk (`session_available`), so that
 * same hover asks for the body while the pointer is still moving and the click
 * finds it here. The body is a real server session, so an unclaimed one is
 * DELETED after the early-session orphan window, exactly like the pointerdown
 * lane's.
 */
const _warmSessionBody = new Map<string, { at: number; body: PreviewSessionResponse }>();
/** A body older than this is re-asked; the session TTL and the warm window are both shorter. */
const WARM_SESSION_BODY_TTL_MS = 20_000;

/** The cached warm body for `url`, or null when there is none fresh. */
export function cachedWarmPreviewSession(url: string): PreviewSessionResponse | null {
  const hit = _warmSessionBody.get(url.trim());
  if (!hit) return null;
  if (Date.now() - hit.at > WARM_SESSION_BODY_TTL_MS) {
    _warmSessionBody.delete(url.trim());
    return null;
  }
  return hit.body;
}

/** Drop a cached body without deleting it (the popup claimed it). */
export function takeCachedWarmPreviewSession(url: string): PreviewSessionResponse | null {
  const hit = cachedWarmPreviewSession(url);
  if (hit) _warmSessionBody.delete(url.trim());
  return hit;
}

/** YouTube watch URL → 11-char video id. */
export function youtubeVideoIdFromUrl(url: string): string | null {
  const m = url.trim().match(/(?:[?&]v=|youtu\.be\/|\/shorts\/|\/live\/|\/embed\/)([a-zA-Z0-9_-]{11})/);
  return m?.[1] ?? null;
}

/** Debounced fire-and-forget InnerTube cache warm (hover, URL paste, preview intent). */
export function warmYoutubePreview(url: string, delayMs = 0): void {
  const trimmed = url.trim();
  if (!trimmed || detectUrlPlatform(trimmed) !== 'youtube' || isClipUrl(trimmed)) return;
  if (_warmInflight.has(trimmed)) return;

  const existing = _warmTimers.get(trimmed);
  if (existing != null) window.clearTimeout(existing);

  const run = () => {
    _warmTimers.delete(trimmed);
    if (_warmInflight.has(trimmed)) return;
    _warmInflight.add(trimmed);
    void apiPost<{ warmed?: boolean; session_available?: boolean }>('/api/preview/warm', { url: trimmed }, { signal: backgroundSignal() })
      .then((res) => {
        _warmCache.set(trimmed, Date.now());
        _persistWarmCache();
        if (typeof res?.session_available === 'boolean') {
          _warmSessionAvailable.set(trimmed, res.session_available);
        }
        // The body too, while the pointer is still on the row: one GET now is
        // what removes the GET from the click (see _warmSessionBody).
        if (res?.session_available === true) void prefetchWarmSessionBody(trimmed);
      })
      .catch(() => {})
      .finally(() => { _warmInflight.delete(trimmed); });
  };

  if (delayMs <= 0) run();
  else _warmTimers.set(trimmed, window.setTimeout(run, delayMs));
}

/**
 * Hover warm for a Twitch VOD's resolve.
 *
 * A YouTube row warms InnerTube and a live tile warms its own session, but a
 * Twitch VOD row used to warm nothing — so the click paid the whole GQL resolve
 * (measured 409-1 069 ms in `POST /api/preview/session`, §48.2) before it could
 * ask for a playlist. Short delay so a mouse swept across a grid does not fire,
 * and the backend coalesces repeats inside its 90 s window.
 */
const _warmVodInflight = new Set<string>();
const _warmVodTimers = new Map<string, number>();
// A COMPLETED warm is not repeated. The backend coalesces inside 90 s, but the
// request still costs a socket, and Chrome gives this origin ~6: measured
// 2026-10-30 with an in-flight counter on a row click, two `preview/warm/vod`
// POSTs were open at click+234 ms next to the session POST, the instant clip's
// media and `settings`. Same 90 s window as `_warm_coalesce` on the server.
const _warmVodDone = new Map<string, number>();
const WARM_VOD_DONE_TTL_MS = 90_000;

/**
 * Hover/render warm for a Twitch or Kick CLIP's resolve.
 *
 * A clip's click IS its resolve: measured 2026-11-12 against the live API, a cold
 * clip answered `create 166 ms` and then blocked 3 281 ms on the resolve
 * (`503` from the master route, then `409 use stream.mp4` once it landed), and the
 * gate's browser arm recorded `playing 4 852 ms` for it. The SAME clip clicked
 * again — GQL cache warm — answered `create 15 ms` and served its first 64 KB in
 * `154 ms`. Clips are immutable, so one warm buys every later click; the backend
 * caches the resolve by slug (`twclip:<slug>:<height>`).
 */
const _warmClipInflight = new Set<string>();
const _warmClipDone = new Map<string, number>();

export function warmClipPreview(url: string, delayMs = 0): void {
  const trimmed = url.trim();
  if (!trimmed || !isClipUrl(trimmed)) return;
  const platform = detectUrlPlatform(trimmed);
  if (platform !== 'twitch' && platform !== 'kick') return;
  const doneAt = _warmClipDone.get(trimmed);
  if (doneAt !== undefined && Date.now() - doneAt < WARM_VOD_DONE_TTL_MS) return;
  if (_warmClipInflight.has(trimmed)) return;
  const run = () => {
    if (_warmClipInflight.has(trimmed)) return;
    _warmClipInflight.add(trimmed);
    void apiPost<{ warmed?: boolean }>('/api/preview/warm', { url: trimmed }, { signal: backgroundSignal() })
      .then(() => { _warmClipDone.set(trimmed, Date.now()); })
      .catch(() => {})
      .finally(() => { _warmClipInflight.delete(trimmed); });
  };
  if (delayMs <= 0) run();
  else window.setTimeout(run, delayMs);
}

/** The first CLIP url of a channel's rows — the clip twin of `pickChannelRowVodToWarm`. */
export function pickChannelRowClipToWarm(ch: {
  vodVideos?: ReadonlyArray<{ platform?: string; url?: string; content_kind?: string }>;
  clipVideos?: ReadonlyArray<{ platform?: string; url?: string; content_kind?: string }>;
}): string | null {
  for (const v of [...(ch.vodVideos ?? []), ...(ch.clipVideos ?? [])]) {
    if (v.content_kind !== 'clip') continue;
    if (!isTwitchPlatform(v.platform) && v.platform !== 'Kick' && v.platform !== 'kick') continue;
    if (v.url) return v.url;
  }
  return null;
}

export function warmTwitchVodPreview(url: string, delayMs = 90): void {
  const trimmed = url.trim();
  if (!trimmed || isClipUrl(trimmed)) return;
  const platform = detectUrlPlatform(trimmed);
  if (platform !== 'twitch' && platform !== 'kick') return;
  const now = Date.now();
  const doneAt = _warmVodDone.get(trimmed);
  if (doneAt !== undefined) {
    if (now - doneAt < WARM_VOD_DONE_TTL_MS) return;
    _warmVodDone.delete(trimmed); // TTL-only entry: drop it now that it is dead
  }
  if (_warmVodInflight.has(trimmed)) return;
  const existing = _warmVodTimers.get(trimmed);
  if (existing != null) window.clearTimeout(existing);

  const run = () => {
    _warmVodTimers.delete(trimmed);
    if (_warmVodInflight.has(trimmed)) return;
    _warmVodInflight.add(trimmed);
    // ABORTABLE like every other background request (§97's sibling): a warm the
    // click is not waiting on must give its socket back the moment a preview
    // opens. Measured 2026-10-30 — the visible-row warm (two rows per expand) was
    // unabortable, so the first vod arm after a restart measured 4 312 ms while
    // the next three measured 727-942 ms.
    void apiPost<{ warmed?: boolean }>('/api/preview/warm/vod', {
      url: trimmed,
      platform,
    }, { signal: backgroundSignal() })
      .then(() => {
        // Bounded like every other hint map here: one entry per warmed VOD for
        // the session lifetime was only TTL-checked on read (audit 2026-11-01).
        if (_warmVodDone.size >= 500) {
          const cutoff = Date.now() - WARM_VOD_DONE_TTL_MS;
          _warmVodDone.forEach((at, k) => { if (at < cutoff) _warmVodDone.delete(k); });
          if (_warmVodDone.size >= 500) _warmVodDone.clear();
        }
        _warmVodDone.set(trimmed, Date.now());
        // The disk lane serves TWITCH/KICK warm heads too (one predicate in
        // `services.preview.session`), so the same hover that warmed the resolve
        // also caches the session body the click would otherwise ask for.
        void prefetchWarmSessionBody(trimmed);
      })
      .catch(() => {})
      .finally(() => { _warmVodInflight.delete(trimmed); });
  };

  if (delayMs <= 0) run();
  else _warmVodTimers.set(trimmed, window.setTimeout(run, delayMs));
}

/**
 * Warm the newest Twitch VOD of a channel as soon as the user points at the row.
 *
 * The measured cost of the `vod` arm is dominated by the Twitch resolve, not by
 * the playlist: `POST /api/preview/session` 458 ms plus the resolve re-read 238-472
 * ms (2026-10-28, page timeline, `tmp/probe-vod.mjs`). Pointing at the ROW happens
 * before the click that expands it, and the row already carries the VOD list from
 * the boot payload, so one coalesced resolve can start for the row the click is
 * about to reveal. The 90 s coalescer (`_warm_coalesce`) makes a repeated hover
 * free, and Kick is refused by the endpoint itself (its preview is a capture).
 *
 * Bounded on purpose: ONE url per hover, the newest Twitch VOD, never a clip.
 */
/** The one row a channel hover may warm: the newest Twitch VOD, never a clip. */
/**
 * The platform on a channel item is the UI LABEL, not a slug.
 *
 * Measured on the wire 2026-10-28 (`backend/routers/channels.py:703` emits
 * `"platform": "Twitch"`; every other reader in `src/` compares `'Twitch'` —
 * `channelUtils.ts:421`, `App.tsx:1271`). This picker alone compared the
 * lowercase `'twitch'`, so it matched NOTHING and silently returned null for
 * every real row: the expand/hover VOD warm (§52, §58) never fired once, and
 * every VOD click paid the cold resolve.
 *
 * It stayed invisible because the unit fixtures were lowercase — a test that
 * agreed with the code instead of with the wire (§60.2). The `vod_warm_miss`
 * counter (§58.3) exposed it on the first live population: 14 of 16 expands
 * reported a miss while the row carried 144-377 VOD entries.
 *
 * Accepts either spelling: the label is what the API sends today, and a slug
 * must not be able to break the warm if that ever changes.
 */
function isTwitchPlatform(platform: string | undefined): boolean {
  return (platform ?? '').trim().toLowerCase() === 'twitch';
}

export function pickChannelRowVodToWarm(ch: {
  vodVideos?: ReadonlyArray<{ platform?: string; url?: string; content_kind?: string }>;
}): string | null {
  for (const v of ch.vodVideos ?? []) {
    if (!isTwitchPlatform(v.platform)) continue;
    if (v.content_kind === 'clip') continue;
    if (!v.url) continue;
    return v.url;
  }
  return null;
}

/**
 * What a mouse over a channel VOD row should warm — as a DECISION, not as three
 * copies of a comparison.
 *
 * Both call sites (the row body and its Preview button) tested
 * `v.platform === 'youtube'` against a label that is always `'YouTube'`, so the
 * YouTube branch was dead and the `else` branch called the Twitch warm, which
 * refuses a YouTube URL by design (`warmTwitchVodPreview` returns early for any
 * non-Twitch/Kick URL). Net effect: a YouTube VOD row warmed nothing at all, and
 * the click paid the whole cold resolve. Found 2026-10-28 while reviewing the
 * acceptance harness's `data-vod-platform`, which lowercases the label.
 *
 * `'youtube'`: warm the light preview, then the full mux after a rest (~1 s).
 * `'vod'`:     Twitch/Kick - one coalesced resolve, no session.
 * `'none'`:    a clip, or a members-only row: nothing is warmable.
 *
 * SHORTS ARE `'youtube'`, MEASURED 2026-11-15: `POST /api/preview/session` for
 * a Short answered in p50 17 625 ms cold and ~100 ms once a head was on disk,
 * and the same id as `/watch?v=` cost the same 20 726 ms cold — the Short is
 * not a different animal, it was simply the one row this function refused to
 * warm. `short` stays in the flags because callers pass it; it no longer
 * refuses.
 */
export type ChannelRowWarmKind = 'youtube' | 'vod' | 'none';

export function channelRowWarmKind(
  platform: string | undefined,
  flags: { membersOnly?: boolean; clip?: boolean; short?: boolean } = {},
): ChannelRowWarmKind {
  if (flags.membersOnly) return 'none';
  const p = (platform ?? '').trim().toLowerCase();
  if (p === 'youtube') {
    // A YouTube row is warmed the same way whether it is a video or a Short;
    // the clip flag is what a Short used to be confused with.
    return flags.clip && !flags.short ? 'none' : 'youtube';
  }
  if (p === 'twitch' || p === 'kick') return flags.clip ? 'none' : 'vod';
  return 'none';
}

/**
 * The row indices of a visible channel VOD grid that a click can reach.
 *
 * The click is on any rendered `[data-vod-row]` and resolves THAT row's own
 * URL (`SelectedChannelPanel.tsx`); the verifier picks the 9th row. Warming
 * only the first VODs left the row the owner clicks cold while rows he never
 * touches were warm (open finding, revival/live-preview-20261127.md:69).
 * One pass over the rendered rows, so the set is O(visible rows) and cannot
 * fan out past a row that exists in the DOM. The row under the pointer is a
 * member of this set — hover may start its warm sooner, but can never add a
 * row a click could not reach.
 *
 * `canClick` is supplied by the caller: it owns the platform, clip,
 * members-only and content-filter predicates that decide whether the row has
 * a preview affordance at all.
 */
export function pickClickableVodRowIndices<T>(
  rows: ReadonlyArray<T>,
  canClick: (row: T) => boolean,
): number[] {
  const picked: number[] = [];
  for (let i = 0; i < rows.length; i += 1) {
    if (canClick(rows[i]!)) picked.push(i);
  }
  return picked;
}

export function warmChannelRowVod(ch: {
  id?: string;
  vodVideos?: ReadonlyArray<{ platform?: string; url?: string; content_kind?: string }>;
}): void {
  const url = pickChannelRowVodToWarm(ch);
  if (url) {
    warmTwitchVodPreview(url, 0);
    return;
  }
  // A MISS is the interesting case, and until now it was invisible: the expand
  // fired, no warm went out, and the only evidence was `session_created` coming
  // back at 313-328 ms instead of ~200 ms (§58.3) - a number that could equally
  // mean "the warm was slow". One line per gesture makes "the row had no VOD
  // list loaded yet" a measurement instead of an inference. Never throws: a
  // warm is best-effort and must not break the expand it rides on.
  try {
    warmChannelRowVodMisses += 1;
    console.info(
      'vod warm skipped: row has no warmable vod entry',
      { channel: ch.id ?? '?', vodVideos: ch.vodVideos?.length ?? 0 },
    );
    // ...and the same fact on the wire: a counter in a module variable is
    // readable only by a probe that already knows to look for it, which is how
    // §58.3 stayed UNVERIFIED. The backend aggregates this into `/api/health`
    // (`vod_warm_misses`), so "how often does the expanded row have no vod list
    // yet" is a number anyone can read on demand.
    noteChannelRowVodWarmMiss(ch.id ?? '', ch.vodVideos?.length ?? 0);
  } catch {
    /* logging must never be the failure */
  }
}

/** Test/probe surface: how many expands found nothing worth warming (§58.3). */
export let warmChannelRowVodMisses = 0;
export function __resetWarmChannelRowVodMisses(value = 0): void {
  warmChannelRowVodMisses = value;
}

/**
 * Hover-triggered full-VOD mux warm. Heavier than `warmYoutubePreview` —
 * fires a backend job that downloads and muxes the entire VOD at the chosen
 * quality into the persistent cache. By the time the user clicks, the cache
 * is hopefully ready and the preview serves from local MP4 (instant).
 *
 * Capped at one per URL at a time. Respects the same dedupe set as the
 * lightweight warm so they don't fire together.
 */
const _warmFullInflight = new Set<string>();
const _warmFullTimers = new Map<string, number>();

export function warmYoutubePreviewFull(url: string, delayMs = 600, preferHeight = PREVIEW_FAST_START_HEIGHT): void {
  const trimmed = url.trim();
  if (!trimmed || detectUrlPlatform(trimmed) !== 'youtube' || isClipUrl(trimmed)) return;
  if (_warmFullInflight.has(trimmed)) return;
  const existing = _warmFullTimers.get(trimmed);
  if (existing != null) window.clearTimeout(existing);

  const run = () => {
    _warmFullTimers.delete(trimmed);
    if (_warmFullInflight.has(trimmed)) return;
    _warmFullInflight.add(trimmed);
    void apiPost<{ warmed?: boolean }>('/api/preview/warm', {
      url: trimmed,
      full_mux: true,
      prefer_height: preferHeight,
    })
      .catch(() => {})
      .finally(() => { _warmFullInflight.delete(trimmed); });
  };

  if (delayMs <= 0) run();
  else _warmFullTimers.set(trimmed, window.setTimeout(run, delayMs));
}

export function cancelWarmYoutubePreviewFull(url: string): void {
  const trimmed = url.trim();
  const t = _warmFullTimers.get(trimmed);
  if (t != null) {
    window.clearTimeout(t);
    _warmFullTimers.delete(trimmed);
  }
}

/** Stagger warm for first N YouTube URLs (channel list load / filter change).
 *  cap at 3 to avoid stampeding INFO_EXECUTOR when many YouTube rows
 *  are visible — the actual preview create needs the executor for its own
 *  yt-dlp probe and would otherwise queue behind the warm jobs. */
export function warmYoutubePreviewBatch(urls: string[], max = 6, staggerMs = 0): void {
  const now = Date.now();
  urls = urls.filter(u => !_warmCache.has(u) || now - _warmCache.get(u)! > _WARM_CACHE_TTL_MS);
  if (urls.length === 0) return;

  // Send all uncached URLs as one batch POST (fewer connections, backend handles concurrency)
  const batch = urls.slice(0, max);
  const trimmed: string[] = [];
  for (const raw of batch) {
    const t = raw.trim();
    if (t && detectUrlPlatform(t) === 'youtube' && !isClipUrl(t)) trimmed.push(t);
  }
  if (trimmed.length === 0) return;

  const body = JSON.stringify({ urls: trimmed, prefer_height: PREVIEW_FAST_START_HEIGHT ?? 360 });
  const doFetch = () => {
    fetch('/api/preview/warm/batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body,
    }).catch(() => {});
    trimmed.forEach(u => _warmCache.set(u, Date.now()));
    _persistWarmCache();
  };

  if (staggerMs > 0) {
    setTimeout(doFetch, staggerMs);
  } else {
    doFetch();
  }
  // if cache exceeds 1000 entries, clear entirely (worst case: a few redundant POSTs)
  if (_warmCache.size > 1000) { _warmCache.clear(); _persistWarmCache(); }
}

/** Warm YouTube rows as they scroll into the channel list viewport. */
export function bindYoutubeChannelScrollWarm(
  scrollRoot: Element | null,
  rowNodes: HTMLElement[],
): () => void {
  if (!scrollRoot || typeof IntersectionObserver === 'undefined') return () => {};
  const observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const url = (entry.target as HTMLElement).dataset.youtubeWarm;
        if (url) warmYoutubePreview(url);
      }
    },
    { root: scrollRoot, rootMargin: '240px 0px', threshold: 0.01 },
  );
  for (const el of rowNodes) observer.observe(el);
  return () => observer.disconnect();
}

export const PREVIEW_MAIN_DEFAULT_HEIGHT = 720;
export const PREVIEW_EXPLORE_DEFAULT_HEIGHT = 720;
export const PREVIEW_CLIP_DEFAULT_HEIGHT = 360;
/** Default YouTube preview tier — user can raise in preview quality menu. */
export const PREVIEW_YOUTUBE_DEFAULT_HEIGHT = 720;
/** Fast-start preview tier. 360p starts instantly; quality menu can bump later. */
export const PREVIEW_FAST_START_HEIGHT = 360;
/** Ugly-fast scrubbing tier — smallest Twitch ladder step. */
export const PREVIEW_SCRUB_HEIGHT = 160;
/** Max prefer_height when variant list unknown. */
export const PREVIEW_YOUTUBE_PREFER_HEIGHT = 1080;
/**
 * Engaged-tier ceiling. The preview opens small (instant) and must reach this
 * the moment it is enlarged or made fullscreen - served from the SAME
 * multi-variant master, so the jump is a level change, not a re-mux.
 * Matches WINDOW_HLS_HD_TARGET_HEIGHT in services/preview/session.py.
 */
export const PREVIEW_ENGAGED_HEIGHT = 1080;
/** Debounce resize-driven POST /api/preview/session/.../quality (viewport cap changes). */
export const VIEWPORT_PREVIEW_QUALITY_DEBOUNCE_MS = 450;
export const VIEWPORT_PREVIEW_FULLSCREEN_DEBOUNCE_MS = 120;

// ─── Warm scope: the LAST 8 videos of EACH PLATFORM of EACH CHANNEL ──────
//
// The owner's order, restated on every review: for each channel and each of
// its platforms, warm the newest 8 videos — not the first rows of the merged
// list. Those are different lists: `vodVideos` is one newest-first array across
// all platforms, so `slice(0, 5)` lets a channel whose newest rows are all
// Kick warm ZERO Twitch VODs, and the Twitch resolve is exactly the 1.5 s the
// first frame waits on. This planner splits by platform FIRST, then takes the
// newest 8 of each, then collapses the same stream re-published on several
// platforms onto one URL.

/** Newest N videos warmed per platform per channel (the owner's number). */
export const WARM_PER_PLATFORM_LIMIT = 8;
/** Mirrors the backend coalescer (`_WARM_REPEAT_WINDOW_SEC`, preview.py). */
export const WARM_REPEAT_WINDOW_MS = 90_000;
/** Batch POSTs allowed on the wire at once (backend pool is 2). */
export const WARM_BATCH_CONCURRENCY = 2;
/** URLs per POST — one platform tail fits in one batch. */
export const WARM_BATCH_SIZE = 8;
/**
 * Rest between background batches, as a DUTY CYCLE of the batch's own cost.
 *
 * It used to be a flat `400` ms, which is the shape AGENTS.md forbids
 * ("otimizar de forma extrema ... do que simplesmente fazer um hard cap pra
 * recurso"): a fixed delay that bounds nothing, because the cost it is meant
 * to yield to follows the box. MEASURED 2026-11-15 against this app's own
 * route: an 8-URL batch answers in **15 ms**, so a 40-row wave paid
 * `5 x 400 = 2000 ms` of pure sleep for `5 x 15 = 75 ms` of actual work — and
 * the batch route is not what a click waits on either (a click never acquires
 * `WARM_WORK_SEMAPHORE`; `deps.py` says so and `session.py` never takes it).
 * The slot an empty row needs is already granted by the backend's ORDERED
 * admission (`_kick_wave_admit`: a channel-open block goes to the FRONT of the
 * lane), so the sleep was not the thing protecting it.
 *
 * A real duty cycle: wait `ratio x` what the batch just cost, clamped, so a
 * slow box still yields generously and a fast one does not idle. Measured form
 * of the same rule in AGENTS.md root ("each batch times itself and sleeps a
 * declared multiple of the time it just spent working").
 */
export const WARM_BATCH_GAP_RATIO = 4;
/** Floor/ceiling of the computed gap: never spin, never stall a wave. */
export const WARM_BATCH_GAP_MIN_MS = 0;
export const WARM_BATCH_GAP_MAX_MS = 400;

/**
 * How long to rest after a batch that cost `elapsedMs`.
 *
 * The old flat 400 ms is now the CEILING, not the constant: a batch that cost
 * 15 ms rests 60 ms, and only a batch that genuinely took ~100 ms rests the
 * full 400 ms. Bounded at both ends so an instrument glitch cannot spin or
 * stall the wave.
 */
export function warmBatchGapMs(elapsedMs: number): number {
  if (!Number.isFinite(elapsedMs) || elapsedMs < 0) return WARM_BATCH_GAP_MAX_MS;
  const want = elapsedMs * WARM_BATCH_GAP_RATIO;
  return Math.min(WARM_BATCH_GAP_MAX_MS, Math.max(WARM_BATCH_GAP_MIN_MS, Math.round(want)));
}
/**
 * Same-stream duplicates arrive from three APIs whose clocks disagree. A title
 * match alone is not enough (a channel can stream "Ranked" every day), so the
 * row's own duration and start time must also agree. Both are measured on the
 * ROW objects: this never re-fetches anything.
 */
const WARM_DEDUPE_DURATION_TOL_SEC = 120;
/** A duration equal to the second is a fingerprint on its own — two different
 *  broadcasts do not run to the same second. */
const WARM_DEDUPE_DURATION_FINGERPRINT_SEC = 5;
/**
 * One platform can date an archive by its END. Measured on a real channel
 * (titiltei, saved channels probe): the same 6.4 h stream carries
 * `created_at` 2026-10-09T19:21 on YouTube and 12:43 on Kick. So the start
 * window is the longer DURATION plus this slack — the two rows must describe
 * overlapping broadcasts, not the same instant.
 */
const WARM_DEDUPE_START_SLACK_MS = 60 * 60_000;

export type WarmPlanRow = {
  platform?: string | null;
  url?: string | null;
  title?: string | null;
  duration?: number | null;
  created_at?: string | null;
  content_kind?: string | null;
  availability?: string | null;
  id?: string | null;
};

export type WarmPlatformSlug = 'youtube' | 'twitch' | 'kick' | 'other';

/** Platform label ('YouTube') or slug ('youtube') → one canonical slug. */
export function warmPlatformSlug(platform: string | null | undefined): WarmPlatformSlug {
  const p = (platform ?? '').trim().toLowerCase();
  if (p === 'youtube') return 'youtube';
  if (p === 'twitch') return 'twitch';
  if (p === 'kick') return 'kick';
  return 'other';
}

/** Easiest fetch wins: YouTube resolves from the InnerTube cache, Twitch from
 *  GQL, Kick only through the capture path the batch endpoint cannot serve.
 *  This order is also the dedupe order — the first platform to claim a stream
 *  keeps it and the later copies are dropped. */
const WARM_PLATFORM_ORDER: WarmPlatformSlug[] = ['youtube', 'twitch', 'kick', 'other'];

/** Accent/case/punctuation-insensitive title, so "Café — Day 3!" == "cafe day 3". */
function warmTitleKey(title: string | null | undefined): string {
  return (title ?? '')
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, ' ')
    .trim();
}

/** Do two rows describe the same published stream? Title + duration + start. */
function sameWarmVod(a: WarmPlanRow, b: WarmPlanRow): boolean {
  const title = warmTitleKey(a.title);
  if (!title || title !== warmTitleKey(b.title)) return false;
  const da = a.duration;
  const db = b.duration;
  if (typeof da !== 'number' || typeof db !== 'number' || da <= 0 || db <= 0) return false;
  const durationDelta = Math.abs(da - db);
  if (durationDelta > WARM_DEDUPE_DURATION_TOL_SEC) return false;
  const sa = Date.parse(a.created_at ?? '');
  const sb = Date.parse(b.created_at ?? '');
  if (!Number.isFinite(sa) || !Number.isFinite(sb)) return false;
  // Same title and the same length to the second: the same stream, even when
  // the two APIs date the archive hours apart (Kick 12:43 vs YouTube 19:21 for
  // one 6.4 h stream, measured).
  if (durationDelta <= WARM_DEDUPE_DURATION_FINGERPRINT_SEC) return true;
  // Otherwise the broadcasts must at least overlap: a row dated at the END of
  // the stream is still the same stream as one dated at its start.
  const spanMs = Math.max(da, db) * 1000 + WARM_DEDUPE_START_SLACK_MS;
  return Math.abs(sa - sb) <= spanMs;
}

/** Rows worth a warm slot: everything whose click would otherwise pay a cold
 *  resolve. Members-only rows stay out; CLIPS AND SHORTS ARE IN.
 *
 *  Clips, measured 2026-11-15 — a cold clip row took 3407 ms to playing media on
 *  the owner's tab (create=88, ready=3126, media=193) while the same clip warm
 *  answered in 15 ms. The old rule called clips "cheap on click" and excluded
 *  them, which is exactly why the one clip that missed the head warm was the
 *  only FAIL arm.
 *
 *  Shorts, measured 2026-11-15 on the same tab (`tmp/probe_shorts_vs_watch.py`,
 *  5 runs per shape): `POST /api/preview/session` for
 *  `youtube.com/shorts/<id>` reached a usable body in p50 17 625 ms cold, the
 *  SAME id as `/watch?v=` in 20 726 ms cold, and both in ~100 ms with a head on
 *  disk. So the URL shape costs nothing and being cold costs everything — and
 *  this predicate answering `false` for a Short was the reason the one tab the
 *  owner browses was the one tab guaranteed cold. */
function isWarmablePlanRow(v: WarmPlanRow): boolean {
  const url = (v.url ?? '').trim();
  if (!url) return false;
  if (v.availability === 'subscriber_only') return false;
  return true;
}

export type WarmPlatformPlan = {
  platform: WarmPlatformSlug;
  /** Newest-N warmable rows of this platform (pre-dedupe). */
  rows: WarmPlanRow[];
  /** URLs kept for this platform after cross-platform dedupe. */
  urls: string[];
};

export type ChannelWarmPlan = {
  perPlatform: WarmPlatformPlan[];
  /** Every URL to POST, deduped, in platform preference order. */
  urls: string[];
  /** Rows dropped because a preferred platform already carries that stream. */
  deduped: number;
  /** Rows rejected outright (clip/short/members-only/no URL). */
  skipped: number;
  /** Kept rows whose URL the batch endpoint cannot warm (Kick). */
  unsupported: number;
};

/** The newest `limit` rows of ONE platform, with Shorts admitted but never able
 *  to starve the long-form rows.
 *
 *  Shorts arrive through `clipVideos` (the payload that carries them), so a
 *  shorts-heavy channel — `whindersson` holds 932 in one channel — would fill
 *  every slot with shorts and leave its videos cold, which is the trade the
 *  backend already refused for clips (`CLIP_WARM_PER_CHANNEL`, "a separate
 *  budget per kind keeps both promises"). Same rule here: at most half the
 *  slots go to Shorts, and any Shorts slots the channel does not use fall back
 *  to long-form. MEASURED 2026-11-15: a cold Short reached a usable session in
 *  p50 17 625 ms against 20 726 ms for the same id as `/watch?v=` — equal cost
 *  per row, so the split is a fairness rule, not a price rule.
 *
 *  `ordered` MUST be newest-first. */
function pickNewestWithShorts(ordered: WarmPlanRow[], limit: number): WarmPlanRow[] {
  if (limit <= 0) return [];
  const shorts: WarmPlanRow[] = [];
  const longForm: WarmPlanRow[] = [];
  for (const row of ordered) {
    if (isShortsVideo(row)) shorts.push(row);
    else longForm.push(row);
  }
  if (!shorts.length) return longForm.slice(0, limit);
  const shortSlots = Math.min(shorts.length, Math.floor(limit / 2));
  const keptShorts = shorts.slice(0, shortSlots);
  const keptLong = longForm.slice(0, limit - keptShorts.length);
  // Long-form first: the plan's cap (`limit`) is applied by the caller's order,
  // and the rows with the larger cold cost must never be the ones a truncation
  // takes. Both lists are newest-first, so each group stays in recency order.
  return [...keptLong, ...keptShorts];
}

/**
 * Per-channel warm plan: newest `limit` warmable rows of EACH platform,
 * cross-platform duplicates collapsed (YouTube > Twitch > Kick).
 *
 * The population is BOTH lists: long-form rows live in `vodVideos` and Shorts
 * (plus Twitch/Kick clips) in `clipVideos`, and reading only the first is why
 * a Short was never planned — the Shorts tab is exactly the rows this function
 * was not looking at.
 */
export function planChannelWarmUrls(
  ch: {
    id?: string;
    vodVideos?: ReadonlyArray<WarmPlanRow>;
    clipVideos?: ReadonlyArray<WarmPlanRow>;
  },
  { limit = WARM_PER_PLATFORM_LIMIT }: { limit?: number } = {},
): ChannelWarmPlan {
  const byPlatform = new Map<WarmPlatformSlug, WarmPlanRow[]>();
  let skipped = 0;
  const rows = [
    ...(ch.vodVideos ?? []),
    // Clips keep the backend's own budget (`CLIP_WARM_PER_CHANNEL`), so only
    // the Shorts are lifted out of this list.
    ...(ch.clipVideos ?? []).filter((v) => isShortsVideo(v)),
  ];
  for (const row of rows) {
    if (!isWarmablePlanRow(row)) {
      skipped += 1;
      continue;
    }
    const slug = warmPlatformSlug(row.platform);
    const list = byPlatform.get(slug);
    if (list) list.push(row);
    else byPlatform.set(slug, [row]);
  }

  // `mergeVodLists` sorts newest-first, but a channel persisted by an older
  // build can carry an unsorted list — and "the LAST 8" is the whole point,
  // so sort a copy rather than trusting the wire. Missing dates sink.
  const startOf = (v: WarmPlanRow): number => {
    const t = Date.parse(v.created_at ?? '');
    return Number.isFinite(t) ? t : Number.NEGATIVE_INFINITY;
  };

  const accepted: WarmPlanRow[] = [];
  const perPlatform: WarmPlatformPlan[] = [];
  let deduped = 0;
  let unsupported = 0;
  const kept: string[] = [];

  for (const slug of WARM_PLATFORM_ORDER) {
    const list = byPlatform.get(slug);
    if (!list || !list.length) continue;
    const newest = pickNewestWithShorts(
      [...list].sort((a, b) => startOf(b) - startOf(a)),
      limit,
    );
    const urls: string[] = [];
    for (const row of newest) {
      // SAME-PLATFORM PAIRS ARE NEVER THE SAME OBJECT (measured 2026-11-10):
      // `gaules` re-runs one broadcast, so 2921302210 / 2917403174 / 2915577131
      // read 172799 / 172798 / 172796 s with one identical title and the 5 s
      // fingerprint collapsed three CLICKABLE rows into one warmed URL. Two rows
      // of one platform are two different videos by construction.
      if (
        accepted.some(
          (a) =>
            warmPlatformSlug(a.platform) !== slug && sameWarmVod(a, row),
        )
      ) {
        deduped += 1;
        continue;
      }
      accepted.push(row);
      // The PLATFORM GATE IS THE BACKEND'S, not this file's: the batch endpoint
      // keeps growing branches (YouTube extract, Twitch GQL resolve, Kick head
      // cache) and a client allowlist is how a second convention gets born. All
      // we require is that the URL names one of the three sites; whether the
      // endpoint can warm it is reported back (`skippedByBackend`).
      const url = (row.url ?? '').trim();
      if (detectUrlPlatform(url) !== null) {
        urls.push(url);
        kept.push(url);
      } else {
        unsupported += 1;
      }
    }
    perPlatform.push({ platform: slug, rows: newest, urls });
  }

  // Invariant, enforced where the plan is BUILT so it cannot drift: every row
  // of every newest-N list is a duplicate, a URL, or an unsupported URL.
  const planned = perPlatform.reduce((n, p) => n + p.rows.length, 0);
  console.assert(
    deduped + unsupported + kept.length === planned,
    'warm scope invariant: deduped + unsupported + urls must account for every planned row',
  );

  // `kept` is already accumulated in platform preference order: the loop above
  // walks WARM_PLATFORM_ORDER, so YouTube tails precede Twitch, then Kick.
  return { perPlatform, urls: kept, deduped, skipped, unsupported };
}

export type WarmScopeSample = { channel: string; platform: WarmPlatformSlug; urls: string[] };

export type WarmScopeReport = {
  channels: number;
  /** Rows in all per-platform newest-8 lists (before dedupe). */
  plannedPerPlatform: number;
  dedupedCrossPlatform: number;
  /** Rows whose URL names no known platform — the only client-side refusal.
   *  Platform support itself is the backend's answer (`skippedByBackend`). */
  unsupportedPlatform: number;
  /** Unique URLs handed to the batch scheduler. */
  queuedUrls: number;
  /** URLs actually POSTed (after the 90 s window drops repeats). */
  sentUrls: number;
  skippedRecent: number;
  /** URLs the endpoint itself refused for the platform it no longer serves. */
  skippedByBackend: number;
  batches: number;
  failedBatches: number;
  /** First few channel×platform lists, for the acceptance console marker. */
  sample: WarmScopeSample[];
  updatedAt: number;
};

const _SAMPLE_LIMIT = 6;

const _warmScope: WarmScopeReport = {
  channels: 0,
  plannedPerPlatform: 0,
  dedupedCrossPlatform: 0,
  unsupportedPlatform: 0,
  queuedUrls: 0,
  sentUrls: 0,
  skippedRecent: 0,
  skippedByBackend: 0,
  batches: 0,
  failedBatches: 0,
  sample: [],
  updatedAt: 0,
};

export function warmScopeReport(): WarmScopeReport {
  return { ..._warmScope, sample: _warmScope.sample.slice() };
}

/** Test/probe surface: reset the module counters between runs. */
export function __resetWarmScope(): void {
  Object.assign(_warmScope, {
    channels: 0,
    plannedPerPlatform: 0,
    dedupedCrossPlatform: 0,
    unsupportedPlatform: 0,
    queuedUrls: 0,
    sentUrls: 0,
    skippedRecent: 0,
    skippedByBackend: 0,
    batches: 0,
    failedBatches: 0,
    sample: [],
    updatedAt: 0,
  } satisfies WarmScopeReport);
}

/** Named boundary type for the console marker a probe reads off `window`. */
type WarmScopeGlobal = typeof globalThis & { __vodripWarmScope?: WarmScopeReport };

/**
 * One console line + `globalThis.__vodripWarmScope` so the acceptance gate can
 * read the numbers without guessing at module internals.
 */
export function publishWarmScope(): WarmScopeReport {
  _warmScope.updatedAt = Date.now();
  const report = warmScopeReport();
  try {
    console.info('[warm-scope] last-8 per platform per channel', report);
    const scopeGlobal = globalThis as WarmScopeGlobal;
    scopeGlobal.__vodripWarmScope = report;
  } catch {
    /* a marker must never be the failure */
  }
  return report;
}

/** Plan every saved channel and record the scope numbers on the module report. */
export function planChannelsWarmUrls(
  channels: ReadonlyArray<{ id?: string; displayName?: string; vodVideos?: ReadonlyArray<WarmPlanRow> }>,
  { limit = WARM_PER_PLATFORM_LIMIT }: { limit?: number } = {},
): { urls: string[]; report: WarmScopeReport } {
  const urls: string[] = [];
  const seen = new Set<string>();
  const sample: WarmScopeSample[] = [];
  let plannedPerPlatform = 0;
  let dedupedCrossPlatform = 0;
  let unsupportedPlatform = 0;

  for (const ch of channels) {
    const plan = planChannelWarmUrls(ch, { limit });
    const name = ch.displayName || ch.id || '?';
    for (const p of plan.perPlatform) {
      plannedPerPlatform += p.rows.length;
      if (p.rows.length && sample.length < _SAMPLE_LIMIT) {
        sample.push({ channel: name, platform: p.platform, urls: p.urls });
      }
    }
    dedupedCrossPlatform += plan.deduped;
    unsupportedPlatform += plan.unsupported;
    for (const u of plan.urls) {
      if (seen.has(u)) continue;
      seen.add(u);
      urls.push(u);
    }
  }

  _warmScope.channels = channels.length;
  _warmScope.plannedPerPlatform = plannedPerPlatform;
  _warmScope.dedupedCrossPlatform = dedupedCrossPlatform;
  _warmScope.unsupportedPlatform = unsupportedPlatform;
  _warmScope.queuedUrls = urls.length;
  _warmScope.sample = sample;
  _warmScope.updatedAt = Date.now();
  return { urls, report: warmScopeReport() };
}

/** Last dispatch per URL — the client's own copy of the backend's 90 s window. */
const _warmPostedAt = new Map<string, number>();

export function isWarmPostedRecently(url: string, nowMs = Date.now()): boolean {
  const at = _warmPostedAt.get(url.trim());
  return at != null && nowMs - at < WARM_REPEAT_WINDOW_MS;
}

let _warmBatchesInFlight = 0;
const _warmSlotWaiters: Array<() => void> = [];

function _acquireWarmSlot(): Promise<void> {
  if (_warmBatchesInFlight < WARM_BATCH_CONCURRENCY) {
    _warmBatchesInFlight += 1;
    return Promise.resolve();
  }
  // executor form — tsconfig lib predates ES2024 Promise.withResolvers
  return new Promise<void>((resolve) => {
    _warmSlotWaiters.push(() => {
      _warmBatchesInFlight += 1;
      resolve();
    });
  });
}

function _releaseWarmSlot(): void {
  _warmBatchesInFlight -= 1;
  const next = _warmSlotWaiters.shift();
  if (next) next();
}

/**
 * POST one bounded warm batch, at most `WARM_BATCH_CONCURRENCY` in flight, and
 * never re-post a URL inside `WARM_REPEAT_WINDOW_MS` — the backend coalesces,
 * but a client that keeps offering the same URL is still a socket per window.
 * `shouldSend` is asked again AFTER the slot is acquired, so a preview that
 * opens while a batch waits in the queue cancels it.
 *
 * `wave` marks the batch that carries the channel the person just OPENED. The
 * server prices Kick by intent (`routers/preview.py _kick_wave_admit`): those
 * rows jump the lane the background sweep is filling, and this one flag is the
 * only thing that tells the two apart.
 */
export async function postWarmBatch(
  urls: readonly string[],
  {
    preferHeight = PREVIEW_FAST_START_HEIGHT,
    shouldSend = () => true,
    signal,
    wave = false,
  }: {
    preferHeight?: number;
    shouldSend?: () => boolean;
    signal?: AbortSignal;
    wave?: boolean;
  } = {},
): Promise<{ sent: number; skippedRecent: number; skipped: string[] }> {
  const now = Date.now();
  const fresh: string[] = [];
  let skippedRecent = 0;
  for (const raw of urls) {
    const u = raw.trim();
    if (!u) continue;
    if (fresh.includes(u) || isWarmPostedRecently(u, now)) {
      skippedRecent += 1;
      continue;
    }
    fresh.push(u);
  }
  _warmScope.skippedRecent += skippedRecent;
  if (!fresh.length || !shouldSend()) return { sent: 0, skippedRecent, skipped: [] };

  await _acquireWarmSlot();
  let stamp = 0;
  try {
    if (!shouldSend()) return { sent: 0, skippedRecent, skipped: [] };
    // Reserve before the await: a second planner must not double-post a URL
    // whose request is still open.
    stamp = Date.now();
    for (const u of fresh) _warmPostedAt.set(u, stamp);
    if (_warmPostedAt.size > 512) {
      for (const [k, at] of _warmPostedAt) {
        if (stamp - at >= WARM_REPEAT_WINDOW_MS) _warmPostedAt.delete(k);
      }
    }
    _warmScope.batches += 1;
    const res = await fetch('/api/preview/warm/batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ urls: fresh, prefer_height: preferHeight, wave }),
      signal,
    });
    if (!res.ok) {
      // Not warmed: release the window so a later run can retry.
      for (const u of fresh) if (_warmPostedAt.get(u) === stamp) _warmPostedAt.delete(u);
      _warmScope.failedBatches += 1;
      return { sent: 0, skippedRecent, skipped: [] };
    }
    // The endpoint may report what it refused (`{skipped: [...]}`). Read it
    // instead of guessing platform support in the client: the day Kick lands
    // a branch, the only number that moves is this one. The list is RETURNED
    // too, so the caller does not write a refused row off as warmed — a
    // second platform's tail past an intake cap must be offered again, not
    // remembered as done.
    let skipped: string[] = [];
    try {
      const payload: unknown = await res.json();
      if (
        payload &&
        typeof payload === 'object' &&
        'skipped' in payload &&
        Array.isArray(payload.skipped)
      ) {
        skipped = (payload.skipped as unknown[]).filter((u): u is string => typeof u === 'string');
        _warmScope.skippedByBackend += skipped.length;
      }
    } catch {
      /* a body we cannot read is not a warm failure */
    }
    _warmScope.sentUrls += fresh.length - skipped.length;
    return { sent: fresh.length, skippedRecent, skipped };
  } catch {
    for (const u of fresh) if (_warmPostedAt.get(u) === stamp) _warmPostedAt.delete(u);
    _warmScope.failedBatches += 1;
    return { sent: 0, skippedRecent, skipped: [] };
  } finally {
    _releaseWarmSlot();
  }
}

/** YouTube window-HLS segment duration (seconds) — matches backend mux cadence. */
export const WINDOW_HLS_SEGMENT_SEC = 4;

export function isYouTubePreviewPlatform(platform: string | null | undefined): boolean {
  return (platform || '').toLowerCase() === 'youtube';
}

/** Pin an hls.js instance to its lowest variant. Scrubbing stays ugly and fast. */
export function pinHlsToLowestLevel(hls: { startLevel?: number; currentLevel?: number; nextLevel?: number; loadLevel?: number } | null | undefined): void {
  if (!hls) return;
  try {
    hls.startLevel = 0;
    hls.currentLevel = 0;
    hls.nextLevel = 0;
    hls.loadLevel = 0;
  } catch {
    /* ignore */
  }
}

/** YouTube preview tiers allowed under the quality policy.
 *
 *  The preview is deliberately TWO tiers, not a ladder:
 *    480  - the instant head tier (what opens; the small panel never needs more)
 *    1080 - the engaged tier (enlarged / fullscreen)
 *  Both come from ONE multi-variant master, so moving between them is a local
 *  hls.js level change instead of a re-mux (see the engaged-tier mux in
 *  services/preview/session.py).
 *
 *  An anonymous session (no user cookies) is capped at 360: without auth
 *  YouTube serves a single 360 rung, so offering more would be a menu that
 *  lies. Live sessions with auth keep the 360/720/1080 set.
 */
export function youtubePreviewAllowHeights(opts: {
  isLive: boolean;
  anonymous: boolean;
}): number[] {
  if (opts.anonymous) return [360];
  return opts.isLive ? [360, 720, 1080] : [480, 1080];
}

/** Filter a sorted height list to the policy-allowed set (union semantics
 *  removed: allowHeights now CAPS the menu). Falls back to the lowest tier
 *  when nothing matches so the menu never lies with an empty list — the
 *  backend clamp still caps the served stream. */
export function applyPolicyHeights(
  heights: number[],
  allowHeights: number[] | undefined,
): number[] {
  if (!allowHeights?.length) return heights;
  const allowed = new Set(allowHeights);
  const kept = heights.filter((h) => allowed.has(h));
  return kept.length ? kept : heights.slice(0, 1);
}

/** Validate URL protocol — only https, http, blob:, and relative proxy paths are allowed. */
export function isValidPreviewUrl(u: string): boolean {
  if (u.startsWith('/')) return true;
  try {
    const parsed = new URL(u);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:' || parsed.protocol === 'blob:';
  } catch { return false; }
}

/** Extract hostname from a URL, falling back to the raw string on parse failure. */
export function hostnameFromUrl(u: string): string {
  try { return new URL(u).hostname; } catch { return u; }
}

export function isClipPreviewUrl(u: string): boolean {
  const host = hostnameFromUrl(u);
  const lower = u.toLowerCase();
  if (host === 'clips.twitch.tv') return true;
  if ((host === 'www.twitch.tv' || host === 'twitch.tv' || host.endsWith('.twitch.tv')) && lower.includes('/clip/')) return true;
  if ((host === 'kick.com' || host === 'www.kick.com') && lower.includes('/clips/')) return true;
  return false;
}

/** Normalize preview session response — the session body's `kind` wins.
 *
 * A clip URL is NOT a promise of a progressive MP4. Twitch clips resolve to
 * `kind: "progressive"`, but a KICK clip resolves to `kind: "hls"` (its
 * `master_url` is an m3u8 playlist). Trusting the URL shape over the body
 * bound the native <video> straight to that manifest, and Chromium has no
 * native HLS: measured 2026-11-09 on the URL card, `readyState` stayed 0
 * forever with `video.error === null` while master.m3u8 and the first fragment
 * both answered 200. The clip heuristic stays as the fallback for a body that
 * carries no kind at all.
 */
export function resolvePreviewPlayback(
  pageUrl: string,
  session: { playback_url?: string; master_url: string; kind?: string },
): { url: string; kind: 'hls' | 'progressive' } {
  const kind = session.kind === 'hls' || session.kind === 'progressive'
    ? session.kind
    : (isClipPreviewUrl(pageUrl) ? 'progressive' : 'hls');
  // Single funnel for App, ChannelExplorePopup, TwitchClipPopup and the preview
  // utils: in dev this sends the master (and therefore every variant/segment
  // resolved against it) straight to the API instead of through the Vite proxy.
  const url = directApiUrl(session.playback_url || session.master_url);
  return { url, kind };
}

export type PreviewSessionRefreshPayload = {
  kind?: string;
  playback_url?: string;
  master_url: string;
  trim_timeline?: boolean;
  variant_heights?: number[];
  quality_labels?: string[];
  active_height?: number;
  window_hls_mux_start?: number;
  window_hls_mux_end?: number;
  extract_source?: string;
  cached_progressive?: boolean;
};

export type PreviewSessionHandoffRefs = {
  trimTimelineRef: { current: boolean };
  windowHlsMuxStartRef: { current: number };
  windowHlsMuxEndRef: { current: number };
  extractSourceRef: { current: string };
  pendingSeekSecRef: { current: number | null };
  cachedProgressiveRef: { current: boolean };
  sessionMetaRef: {
    current: {
      variantHeights: number[];
      qualityLabels?: string[];
      activeHeight: number;
    } | null;
  };
};

/** Switch explore/main preview from progressive → HLS when /refresh re-resolves URLs. */
export function previewSessionRefreshHandoff(
  pageUrl: string,
  res: PreviewSessionRefreshPayload,
  refs: PreviewSessionHandoffRefs,
  setPlayback: (p: {
    url: string;
    kind: 'hls' | 'progressive';
    variantHeights?: number[];
    qualityLabels?: string[];
    activeHeight?: number;
  }) => void,
  getResumeSec: () => number,
): boolean {
  if (!res.kind || res.kind === 'progressive') return false;
  refs.trimTimelineRef.current = res.trim_timeline === true;
  refs.windowHlsMuxStartRef.current = res.window_hls_mux_start ?? 0;
  refs.windowHlsMuxEndRef.current = res.window_hls_mux_end ?? 0;
  refs.cachedProgressiveRef.current = res.cached_progressive === true;
  if (res.extract_source) refs.extractSourceRef.current = res.extract_source;
  const resolved = resolvePreviewPlayback(pageUrl, res);
  const resume = refs.pendingSeekSecRef.current ?? getResumeSec();
  if (resume > 0) refs.pendingSeekSecRef.current = resume;
  const prev = refs.sessionMetaRef.current;
  const meta = {
    variantHeights: res.variant_heights ?? prev?.variantHeights ?? [],
    qualityLabels: res.quality_labels?.length ? res.quality_labels : prev?.qualityLabels,
    activeHeight: res.active_height ?? prev?.activeHeight ?? 720,
  };
  refs.sessionMetaRef.current = meta;
  setPlayback({
    ...resolved,
    variantHeights: meta.variantHeights,
    qualityLabels: meta.qualityLabels,
    activeHeight: meta.activeHeight,
  });
  return true;
}

/** True when the timeline UI can jump to the target immediately.
 *  Optimistic seeks are safe for HLS, window-HLS, and any progressive source
 *  (including YouTube's low-res muxed preview) because the video element will
 *  catch up via timeupdate. Without this, a controlled slider dragged on a
 *  YouTube progressive VOD snaps back until the seek completes.
 */
export function previewSeekOptimisticUi(
  youtube: boolean,
  trimTimeline: boolean,
  playbackKind: 'hls' | 'progressive',
): boolean {
  return trimTimeline || playbackKind === 'hls' || playbackKind === 'progressive' || !youtube;
}

export type PreviewMuxPollSignal = { gen: number; current: number };

/**
 * True when the attached media cannot reach *localTimeSec* on its own.
 *
 * A progressive preview is ONE HTTP resource: `<video>` seeks a byte range
 * natively, anywhere inside the element's own `seekable` span, in one round
 * trip. A far seek only needs the SERVER to hand back another window when the
 * attached resource is a windowed encode — its `seekable` span ends before the
 * target.
 *
 * Measured 2026-11-08 (`PQAsERaqRs4`, 4399 s full-file progressive): the seek
 * branch asked `/refresh` on every seek past 60 s, `/refresh` re-resolved for
 * seconds, and the ledger kept `seek_start` with no `seek_playable` at all —
 * while the element had already landed the frame natively. The refresh bought
 * nothing the element could not do itself.
 */
export function previewSeekNeedsServerWindow(
  seekable: Pick<TimeRanges, 'length'> & {
    start(index: number): number;
    end(index: number): number;
  },
  localTimeSec: number,
): boolean {
  const target = Math.max(0, localTimeSec);
  for (let i = 0; i < seekable.length; i++) {
    if (seekable.start(i) - 0.5 <= target && target <= seekable.end(i) + 0.5) return false;
  }
  return true;
}

/** Scale mux poll timeout with trim length (full-file mux is proportional to duration). */
export function previewMuxPollMaxMs(cropStart: number, cropEnd: number): number {
  const sec = Math.max(1, cropEnd - cropStart);
  return Math.min(15 * 60 * 1000, Math.max(45_000, sec * 2000));
}

/** Window-HLS: playlist becomes safe to attach within a few seconds — cap wait short. */
export function previewPlaylistPollMaxMs(): number {
  return 15_000;
}

/** YouTube window-HLS — wait for first chunk seg0, not full trim-length mux. */
export function youtubePreviewMuxPollMaxMs(
  _playbackKind: 'hls' | 'progressive',
  trimTimeline: boolean,
): number {
  if (trimTimeline) return 8_000;
  return previewPlaylistPollMaxMs();
}

/** Map absolute VOD seconds → local HLS timeline for window-HLS chunks. */
export function windowHlsVideoTimeSec(vodSec: number, muxStartSec: number): number {
  return Math.max(0, vodSec - Math.max(0, muxStartSec));
}

/**
 * The position to hand hls.js as `startPosition`.
 *
 * THE ELEMENT CLOCK IS NOT ALWAYS THE VOD CLOCK. On the YouTube mux window the
 * element's timeline is chunk-local (0 = the chunk's first second), so an
 * absolute VOD second handed to `startPosition` is CLAMPED to the chunk's edge
 * and the player is then yanked by the first-frame correction - the "seek
 * glitch / jumps somewhere else" shape. Every other kind of preview plays on a
 * timeline that IS the VOD's seconds, where the absolute value is correct.
 *
 * `-1` is hls.js's own "start at the live edge" for a live stream.
 */
export function previewAttachStartPosition(
  vodSec: number,
  muxTimeline: boolean,
  muxStartSec: number,
  live = false,
): number {
  if (live) return -1;
  const sec = Number.isFinite(vodSec) ? Math.max(0, vodSec) : 0;
  return muxTimeline ? windowHlsVideoTimeSec(sec, muxStartSec) : sec;
}

/** True when explore/main uses ffmpeg window-HLS (mux bounds on session). */
export function isYoutubeWindowHlsPreview(
  youtube: boolean,
  playbackKind: 'hls' | 'progressive',
  muxEndSec: number,
): boolean {
  return youtube && playbackKind === 'hls' && muxEndSec > 0;
}

export function windowHlsVodTimeSec(videoTimeSec: number, muxStartSec: number): number {
  return Math.max(0, muxStartSec) + Math.max(0, videoTimeSec);
}

/** True when *vodSec* is inside the active mux window (margin matches backend).
 *  The margin is capped to a fraction of the window so short initial chunks
 *  (e.g. 3 s) are still considered "in window".
 */
export function isPositionInWindowHlsMux(
  vodSec: number,
  muxStartSec: number,
  muxEndSec: number,
  marginSec = 4,
): boolean {
  if (muxEndSec <= muxStartSec) return false;
  const pos = Math.max(0, vodSec);
  const span = muxEndSec - muxStartSec;
  const margin = Math.min(marginSec, Math.max(0.5, span * 0.25));
  return pos >= muxStartSec - margin && pos < muxEndSec - margin;
}

export type LongVodLevelDetails = {
  live?: boolean;
  startSN?: number;
  totalduration?: number;
  fragments?: Array<{ duration?: number; start?: number; setStart?: (value: number) => void }>;
  /** The playlist body hls.js parsed — the server tag lives here. */
  m3u8?: string;
  /**
   * Set by `slideLongVodWindowHls` once this window's fragments were placed on
   * the recording's own timeline: the VOD second of fragment 0. With it the
   * element clock IS the VOD clock (`offsetSec` 0), which is why it is stored
   * rather than recomputed — `#EXT-X-MEDIA-SEQUENCE` is an index, not a time.
   */
  vodripWindowStartSec?: number;
};

export type LongVodWindowState = {
  /** Global VOD second of the window's first segment. */
  startSec: number;
  /** Media the window covers. */
  spanSec: number;
  /** Seconds to ADD to `video.currentTime` to get the global VOD second. */
  offsetSec: number;
  /** Element-timeline second of the window's first segment. */
  timelineStartSec: number;
};

/**
 * Long-VOD window: the backend serves a ~60 s slice of a media playlist that is
 * thousands of entries long (`services/preview/long_vod_window.py`), so a level's
 * playlist IS a window. Its first segment starts at `#EXT-X-MEDIA-SEQUENCE`
 * segments into the recording, i.e. at index x segment length in VOD seconds.
 *
 * `offsetSec` is what the UI has to add to `video.currentTime`, and it is NOT
 * always 0: hls.js keeps the element timeline of a VOD parse starting at 0 on
 * the FIRST attach (window 0..62.5 is local), but a later playlist reload with a
 * higher MEDIA-SEQUENCE is aligned by sequence number, so the same window then
 * occupies its absolute seconds on the element timeline (measured 2026-11-08 in
 * headless Chrome: after a slide to ~600 s the element reported `duration=648`
 * and `currentTime=636`, not 48 and 36). `fragments[0].start` says which case
 * this parse is in, so one subtraction covers both.
 */
export function longVodWindowState(
  details: LongVodLevelDetails | null | undefined,
): LongVodWindowState | null {
  const frags = details?.fragments;
  if (!frags || frags.length === 0) return null;
  const spanSec = Number(details?.totalduration) || 0;
  const segSec = Number(frags[0]?.duration) || 0;
  const seq = Number(details?.startSN) || 0;
  const timelineStartSec = Number(frags[0]?.start) || 0;
  if (!(spanSec > 0) || !(segSec > 0)) return null;
  // ponytail: uniform durations (Kick 12.5 s, Twitch 10 s measured 2026-11-08)
  // make `seq * segSec` exact; a drifting playlist lands within one segment. The
  // exact start needs the EXTINFs of the segments the window dropped, which no
  // client ever receives — `slideLongVodWindowHls` replaces it with the server's
  // `#EXT-X-VODRIP-WINDOW-START` (`vodripWindowStartSec`).
  const tagged = Number(details?.vodripWindowStartSec);
  const startSec = Number.isFinite(tagged)
    ? Math.max(0, tagged)
    : Math.max(0, seq * segSec);
  return {
    startSec,
    spanSec,
    offsetSec: Math.max(0, startSec - timelineStartSec),
    timelineStartSec,
  };
}

/**
 * True when a parsed level is a window of a much longer VOD, i.e. the served
 * playlist covers a small slice of the session's trim span. A growing archive
 * (no ENDLIST) is never one: the live edge owns that playlist.
 */
export function isLongVodWindowPlaylist(
  details: LongVodLevelDetails | null | undefined,
  vodSpanSec: number,
): boolean {
  if (details?.live === true) return false;
  const st = longVodWindowState(details);
  if (!st) return false;
  return vodSpanSec > st.spanSec * 2 + 120;
}

/**
 * Does a session's timeline follow the VOD rather than the served window?
 *
 * Measured 2026-11-11 on the 8 h Twitch VOD `2918670556`: `POST /api/preview/
 * session` answers `duration_sec=28940.48`, hls.js reports `video.duration=62`,
 * and the media playlist holds one ~60 s window. The MAIN player rails 0-28 940
 * (its trim timeline knows the window) while the explore popup railed 0-62, so a
 * drag in the popup could only reach the first minute — and the seek branch that
 * slides the window could never fire, because its own guard compares the SESSION
 * span against the window span.
 *
 * The slack is `isLongVodWindowPlaylist`'s: a VOD that is not at least twice the
 * window (plus two segments) is a short video, and a short video's timeline IS its
 * media duration.
 */
export function longVodWindowOwnsTimeline(vodSpanSec: number, windowSpanSec: number): boolean {
  if (!(windowSpanSec > 0) || !(vodSpanSec > 0)) return false;
  return vodSpanSec > windowSpanSec * 2 + 120;
}

/**
 * Media-playlist URL that asks the server for the window containing
 * *positionSec*. The position rides the SAME resource id (`<rid>@<sec>`), so the
 * request hls.js makes to refresh this level IS the seek: one round trip, no
 * /seek POST, no session re-create (see `proxy.resolve_upstream`).
 */
export function longVodWindowPlaylistUrl(currentUrl: string, positionSec: number): string {
  const base = typeof window === 'undefined' ? 'http://local' : window.location.origin;
  const u = new URL(currentUrl || '/', base);
  const rid = (u.searchParams.get('id') || '').split('@')[0];
  const pos = Math.max(0, Number(positionSec) || 0);
  u.searchParams.set('id', `${rid}@${pos.toFixed(3)}`);
  u.searchParams.set('t', String(Date.now()));
  return `${u.pathname}${u.search}`;
}

/**
 * Exact VOD second of the first segment in a windowed media playlist.
 *
 * The server stamps `#EXT-X-VODRIP-WINDOW-START` with the cumulative duration of
 * the entries the window dropped. That tag is the only exact anchor: the media
 * sequence is an index and the segments are not uniform, so hls.js's own
 * alignment of the reloaded level (measured 2026-11-08 on the owner's 8.3 h Kick
 * VOD: sequence 402 landed at 5050.15 s while the true start was ≤5000 s) cannot
 * be inverted. Returns null when the body carries no tag (a whole-playlist
 * session, or an upstream body served unchanged).
 */
/** The server's exact anchor for a windowed body, or null when it carries none. */
function windowStartFromBody(body: string | undefined): number | null {
  const m = /^#EXT-X-VODRIP-WINDOW-START:([0-9.]+)\s*$/m.exec(body ?? '');
  return m ? Number(m[1]) : null;
}

/**
 * Put a parsed window on the RECORDING's own timeline, once.
 *
 * hls.js parses every fresh media playlist from 0, so a window served at 4 999 s
 * arrives claiming to start at 0; the server tag says which second that 0 really
 * is. `frag.start` is the offset the transmuxer appends with
 * (`transmuxer-interface`: `timeOffset = frag.start`), so ONE shift moves the
 * media and the element clock together. Idempotent: the marker
 * (`vodripWindowStartSec`) is what makes the second call — a level reload, or the
 * seek's own listener running after `bindLongVodWindow`'s — a no-op.
 *
 * Returns the VOD second of fragment 0, or null when the body carries no tag
 * (a whole-playlist body, or a body hls.js was handed unchanged).
 */
function placeWindowOnVodTimeline(details: LongVodLevelDetails | null | undefined): number | null {
  if (!details) return null;
  const done = Number(details.vodripWindowStartSec);
  if (Number.isFinite(done)) return done;
  const anchor = windowStartFromBody(details.m3u8);
  if (anchor == null) return null;
  for (const frag of details.fragments ?? []) {
    if (typeof frag.setStart !== 'function') return null;
    frag.setStart((Number(frag.start) || 0) + anchor);
  }
  details.vodripWindowStartSec = anchor;
  return anchor;
}

/**
 * Slide a long-VOD window: move the server window to *targetSec*, load the new
 * window as a FRESH source, put its fragments on the recording's own timeline,
 * and land the element exactly.
 *
 * Why a fresh source and not a patched level (measured 2026-11-08, headless
 * Chrome, 8.3 h Kick VOD): a media-sequence jump cannot be patched into a
 * parsed level. hls.js keeps the level's own timeline, so the new window's
 * fragments are placed at 0, 12.5, ... ON TOP of the buffered old ones — a
 * fragment of window 402 buffered at 12.528 s while the element still held
 * 0-25.6 s of the OLD window and nothing ever landed near the target. The arm
 * that did land patched level URLs in place and then reported `duration=63.083,
 * buffered=[0.03,12.53]` — the OLD window's media, i.e. silently wrong bytes.
 * `hls.loadSource` re-creates the MediaSource and re-parses the playlist on a
 * timeline that starts at 0; the server tag says which VOD second that 0 is.
 *
 * The translation is one shift: hls.js hands `frag.start` to the transmuxer as
 * the append offset (`transmuxer-interface` `timeOffset = frag.start`), so
 * moving every fragment forward by the tag's second moves the media AND the
 * element clock onto VOD time — `video.duration` is raised to the recording's
 * own length for the same reason (hls.js would otherwise report the WINDOW's
 * 62 s edge and the element could not name the second it is showing).
 *
 * A window with no `#EXT-X-VODRIP-WINDOW-START` is REFUSED (throw): without the
 * anchor the only "landing" available is another window's seconds.
 */
/**
 * Which slide owns the element. A second press calls this function again on top
 * of the first one (`stopLoad()` + `loadSource()`), and the first one used to
 * keep its own awaits alive and then write ITS target into the shared element —
 * so a fast double press ended up at the OLD position. The newest call wins and
 * every older one returns null without touching the element.
 */
let _longVodSlideGen = 0;

export async function slideLongVodWindowHls(
  hls: Hls,
  sessionId: string,
  video: HTMLVideoElement,
  targetSec: number,
  vodDurationSec = 0,
): Promise<LongVodWindowState | null> {
  // Move the SERVER window first: the plate body the fresh source fetches has
  // to be windowed around this position. Endpoint: POST
  // /api/preview/session/{id}/seek (Twitch/Kick arm -> long_vod_window_seek).
  // `sessionId` is empty only while the session is still being created; the URL
  // suffix (`<rid>@<sec>`) carries the seek either way.
  if (sessionId) {
    // NOT AWAITED, and that is the point. The position already rides the
    // playlist's resource id (`?id=<rid>@<sec>`, applied by
    // `backend/services/preview/proxy.py` before the body is windowed), so the
    // move happens on the reload either way; awaiting this POST put 4-266 ms of
    // a separate round trip in front of the segment fetch for nothing
    // (measured 2026-11-11: POST 4 ms warm, 266 ms cold, playlist 32 ms).
    // It stays because the server stamps `timing_last_seek_mono` from it, which
    // is the anchor its own seek→seg0 ledger line needs.
    void apiPost<{ ok?: boolean; windowed?: boolean; moved?: boolean }>(
      `/api/preview/session/${sessionId}/seek`,
      { position_sec: Math.max(0, targetSec) },
    ).catch(() => {});
  }
  const generation = ++_longVodSlideGen;
  const level = hls.levels?.[0] as { url?: string[] } | undefined;
  const levelUrl = Array.isArray(level?.url) ? level.url[0] : '';
  const playlistUrl = longVodWindowPlaylistUrl(levelUrl || '', targetSec);
  const target = Math.max(0, targetSec);
  video.pause();
  shieldPreviewBuffering(45_000);

  // `loadSource` with a different URL detaches and re-attaches the media, so a
  // NEW MediaSource is created and `MEDIA_ATTACHED` fires again. Capture that
  // one: hls.js sets its duration to the window's edge and never lowers it, so
  // raising it here is the only way the element can report the VOD's length.
  // executor form — tsconfig lib predates ES2024 Promise.withResolvers
  const mediaOpened = new Promise<MediaSource | null>((resolve) => {
    const timer = window.setTimeout(() => {
      hls.off(Hls.Events.MEDIA_ATTACHED, onAttached);
      resolve(null);
    }, 5_000);
    const onAttached = (_event: string, data: { mediaSource?: MediaSource }) => {
      window.clearTimeout(timer);
      hls.off(Hls.Events.MEDIA_ATTACHED, onAttached);
      resolve(data?.mediaSource ?? null);
    };
    hls.on(Hls.Events.MEDIA_ATTACHED, onAttached);
  });
  // The playlist of the new window. The listener has to exist BEFORE the load
  // that produces it; the body (not a second GET) is the anchor's source.
  const parsed = new Promise<{ details: LongVodLevelDetails; anchor: number }>((resolve, reject) => {
    const timer = window.setTimeout(() => {
      cleanup();
      reject(new Error('long-VOD window reload timed out'));
    }, 20_000);
    const cleanup = () => {
      window.clearTimeout(timer);
      hls.off(Hls.Events.LEVEL_LOADED, onLoaded);
    };
    const onLoaded = (_event: string, data: { level?: number; details?: unknown }) => {
      if ((data?.level ?? 0) !== 0) return;
      const details = data?.details as LongVodLevelDetails | undefined;
      if (!details) return;
      const anchor = placeWindowOnVodTimeline(details);
      if (anchor == null) {
        // A body without the tag cannot be placed: refuse loudly instead of
        // landing on whatever seconds this window happens to hold.
        cleanup();
        reject(new Error('long-VOD window served without #EXT-X-VODRIP-WINDOW-START'));
        return;
      }
      // A level load already in flight from the OLD source can answer first;
      // the window we asked for must CONTAIN the target.
      const span = Number(details.totalduration) || 0;
      if (span > 0 && (target < anchor - 1 || target > anchor + span + 1)) return;
      cleanup();
      resolve({ details, anchor });
    };
    hls.on(Hls.Events.LEVEL_LOADED, onLoaded);
  });

  // A FAILED SLIDE MUST NOT LEAVE THE PREVIEW AT ZERO (owner report
  // 2026-11-12: "o seek ta dando glitch ou voltando insta pro segundo 0").
  // `loadSource` swaps the MediaSource, so the element's clock restarts at 0 the
  // moment the new source attaches. Every failure arm below (`served without
  // #EXT-X-VODRIP-WINDOW-START`, a 20 s reload timeout, a 30 s fragment timeout,
  // an HLS fatal) used to throw with the OLD source already destroyed: the
  // caller's catch put the slider back to `video.currentTime`, which was 0. The
  // slide is now cancellable-with-restore: the previous playlist is reloaded at
  // the previous second before the error propagates, so the preview keeps
  // playing where the user was instead of dying at 0:00.
  const prevSec = Number(video.currentTime) || 0;
  const prevPlaylistUrl = levelUrl || '';
  const restorePreviousWindow = async () => {
    if (generation !== _longVodSlideGen || !prevPlaylistUrl) return;
    try {
      hls.stopLoad();
      hls.loadSource(prevPlaylistUrl);
      hls.startLoad(prevSec);
      await applyVideoLocalSeek(video, prevSec);
    } catch {
      // The restore is a safety net; a failure inside it must not mask the
      // original error, which the caller reports.
    }
  };

  hls.stopLoad();
  hls.loadSource(playlistUrl);
  if (generation !== _longVodSlideGen) return null;
  let parsedWindow: { details: LongVodLevelDetails; anchor: number };
  try {
    parsedWindow = await parsed;
  } catch (err) {
    // The reload timed out, or the body arrived without the window tag: both
    // mean the new source is useless and the element is sitting at 0.
    await restorePreviousWindow();
    throw err;
  }
  const { details, anchor } = parsedWindow;
  const spanSec = Number(details.totalduration) || 0;
  if (!(spanSec > 0)) {
    await restorePreviousWindow();
    throw new Error('long-VOD window has no media');
  }

  const mediaSource = await mediaOpened;
  const fullDuration = Number(vodDurationSec) || 0;
  if (mediaSource && mediaSource.readyState === 'open' && fullDuration > spanSec) {
    try {
      mediaSource.duration = fullDuration;
    } catch {
      // The element keeps the window's own end; the landing below still works.
    }
  }

  // Land: the fragment containing the target is the first of the new window.
  // Waiting for ITS append (not for `seeked`) is what distinguishes "the new
  // window is buffered" from "the old window's bytes are still here".
  // executor form — tsconfig lib predates ES2024 Promise.withResolvers
  const buffered = new Promise<void>((resolve, reject) => {
    let raf = 0;
    const cleanup = () => {
      window.clearTimeout(timer);
      if (raf) cancelAnimationFrame(raf);
      hls.off(Hls.Events.FRAG_BUFFERED, onFrag);
      hls.off(Hls.Events.ERROR, onErr);
    };
    const settle = () => {
      cleanup();
      resolve();
    };
    const timer = window.setTimeout(() => {
      cleanup();
      reject(new Error('long-VOD window fragment did not buffer'));
    }, 30_000);
    const onErr = (_event: string, data: { fatal?: boolean }) => {
      if (!data?.fatal) return;
      cleanup();
      reject(new Error('HLS error during the window slide'));
    };
    const onFrag = (
      _event: string,
      data: { frag?: { type?: string; start?: number; duration?: number } },
    ) => {
      const frag = data?.frag;
      if (frag?.type !== 'main') return;
      const start = Number(frag.start) || 0;
      const ending = start + (Number(frag.duration) || 0);
      if (target >= start - 0.25 && target < ending + 0.25) settle();
    };
    // THE ELEMENT IS THE OTHER WITNESS. Measured 2026-11-11: after a window
    // slide the element reported `readyState 4` at 14 479.3 s with the target
    // inside `buffered` while this promise waited for a `FRAG_BUFFERED` whose
    // range matched - it never resolved, so the seek never resumed and the
    // ledger kept `seek_start` with no terminal line. The buffer range IS the
    // contract; the event is only the fast path.
    const poll = () => {
      const buf = video.buffered;
      for (let i = 0; i < buf.length; i += 1) {
        if (target >= buf.start(i) - 0.5 && target <= buf.end(i) + 0.5) {
          settle();
          return;
        }
      }
      raf = requestAnimationFrame(poll);
    };
    hls.on(Hls.Events.FRAG_BUFFERED, onFrag);
    hls.on(Hls.Events.ERROR, onErr);
    raf = requestAnimationFrame(poll);
  });

  hls.startLoad(target);
  try {
    await buffered;
  } catch (err) {
    await restorePreviousWindow();
    throw err;
  }
  // A newer slide took the element while this one waited: do NOT land the stale
  // target on top of it (that is the double-press bug this counter exists for).
  if (generation !== _longVodSlideGen) return null;
  try {
    await applyVideoLocalSeek(video, target);
  } catch (err) {
    await restorePreviousWindow();
    throw err;
  }

  return {
    startSec: anchor,
    spanSec,
    offsetSec: 0,
    timelineStartSec: anchor,
  };
}

/**
 * Wire a long-VOD window session to the refs the player and the timeline use.
 *
 * Three things a window cannot do for itself:
 *  - PLACE itself: hls.js parses every media playlist from 0, so `adopt` shifts
 *    the fragments by the server's `#EXT-X-VODRIP-WINDOW-START` — after that the
 *    element clock is the VOD clock and `longVodWindowState.offsetSec` is 0;
 *  - tell the UI the exact VOD bounds of the window (`startSec`/`spanSec`), which
 *    are the seek's membership test and the only alternative to the
 *    `seq * segSec` guess;
 *  - continue past its own ~60 s of media: the served playlist is ENDLIST, so the
 *    element stops at the window edge instead of playing the next window.
 *
 * CALL SITE (App.tsx, once per hls instance, right after
 * `previewHlsRef.current = hls;`):
 *
 *   bindLongVodWindow({
 *     hls, video, sessionId: previewSessionIdRef.current ?? '',
 *     trimStart: previewTrimStartRef, trimEnd: previewTrimEndRef,
 *     trimTimeline: previewTrimTimelineRef,
 *     muxStart: previewWindowHlsMuxStartRef, muxEnd: previewWindowHlsMuxEndRef,
 *   });
 *
 * Returns a detach for the DOM listener (hls.destroy() owns its own).
 */
export function bindLongVodWindow(opts: {
  hls: Hls;
  video: HTMLVideoElement;
  sessionId: string;
  trimStart: { current: number };
  trimEnd: { current: number };
  trimTimeline: { current: boolean };
  muxStart: { current: number };
  muxEnd: { current: number };
  /** VOD second of the window's first segment, and the window's media length. */
  windowStart: { current: number };
  windowSpan: { current: number };
}): () => void {
  const {
    hls, video, sessionId, trimStart, trimEnd, trimTimeline, muxStart, muxEnd,
    windowStart, windowSpan,
  } = opts;
  const winOf = () => {
    const details = (hls.levels?.[0] as { details?: LongVodLevelDetails } | undefined)?.details;
    return isLongVodWindowPlaylist(details, trimEnd.current - trimStart.current)
      ? longVodWindowState(details)
      : null;
  };
  const adopt = () => {
    // Every windowed body the server serves carries its own VOD anchor; placing
    // it here (once) is what makes `windowState` exact for the UI AND for the
    // seek's membership test, instead of the `seq * segSec` guess.
    placeWindowOnVodTimeline(
      (hls.levels?.[0] as { details?: LongVodLevelDetails } | undefined)?.details,
    );
    const win = winOf();
    if (!win) return;
    trimTimeline.current = true;
    muxStart.current = win.offsetSec;
    muxEnd.current = win.offsetSec + win.spanSec;
    // The absolute window bounds are the seek's membership test. A slide has
    // already written exact ones (server tag); never replace those with the
    // `seq * segSec` guess.
    if (!(windowSpan.current > 0)) {
      windowStart.current = win.startSec;
      windowSpan.current = win.spanSec;
    }
  };
  hls.on(Hls.Events.LEVEL_LOADED, adopt);
  let sliding = false;
  const slideTo = (next: number) => {
    if (sliding || !sessionId) return;
    // The VOD's own end is the trim end: do not slide past it.
    if (next >= trimEnd.current - 1) return;
    sliding = true;
    void slideLongVodWindowHls(hls, sessionId, video, next, trimEnd.current)
      .then((moved) => {
        if (moved) {
          muxStart.current = moved.offsetSec;
          muxEnd.current = moved.offsetSec + moved.spanSec;
          windowStart.current = moved.startSec;
          windowSpan.current = moved.spanSec;
        }
        void video.play().catch(() => {});
      })
      .catch(() => {})
      .finally(() => {
        sliding = false;
      });
  };
  // A window is 60 s of a playlist that is hours long: playback must CONTINUE
  // into the next window instead of stopping at this one's last segment. `ended`
  // alone does not do it any more — `slideLongVodWindowHls` puts the element on
  // the recording's own timeline, so `video.duration` is the VOD's length and the
  // element STARVES at the window edge instead of ending. One second of runway
  // is enough: hls.js buffers the whole window ahead, so the last timeupdate
  // before the edge always crosses this line.
  const onTimeUpdate = () => {
    if (video.paused) return;
    const win = winOf();
    if (!win) return;
    const edge = win.startSec + win.spanSec;
    if (video.currentTime < edge - 1) return;
    slideTo(edge);
  };
  const onEnded = () => {
    const win = winOf();
    if (!win) return;
    slideTo(win.startSec + win.spanSec);
  };
  video.addEventListener('timeupdate', onTimeUpdate);
  video.addEventListener('ended', onEnded);
  return () => {
    hls.off(Hls.Events.LEVEL_LOADED, adopt);
    video.removeEventListener('timeupdate', onTimeUpdate);
    video.removeEventListener('ended', onEnded);
  };
}

export type YoutubeWindowHlsSeekResult = {
  muxStart: number;
  muxEnd: number;
  remuxed: boolean;
};

/** POST /seek + poll seg0 when the backend remuxes a new 90s chunk. */
export async function seekYoutubeWindowHls(
  sessionId: string,
  positionSec: number,
  apiPost: <T>(path: string, body?: unknown) => Promise<T>,
  apiGet: <T>(path: string) => Promise<T>,
  maxMs = 90_000,
): Promise<YoutubeWindowHlsSeekResult> {
  const seekResp = await apiPost<{ remuxed?: boolean }>(
    `/api/preview/session/${sessionId}/seek`,
    { position_sec: positionSec },
  );
  const remuxed = seekResp?.remuxed === true;
  if (!remuxed) {
    const st = await apiGet<PreviewSessionStatusResponse>(
      `/api/preview/session/${sessionId}/status`,
    );
    if (st.mux_status === 'error') {
      throw new Error(st.mux_error || 'Window HLS seek failed');
    }
    if (st.segment_buffer_ready) {
      return {
        muxStart: st.window_hls_mux_start ?? 0,
        muxEnd: st.window_hls_mux_end ?? 0,
        remuxed: false,
      };
    }
  }
  const deadline = Date.now() + maxMs;
  while (Date.now() < deadline) {
    const st = await apiGet<PreviewSessionStatusResponse>(
      `/api/preview/session/${sessionId}/status`,
    );
    if (st.mux_status === 'error') {
      throw new Error(st.mux_error || 'Window HLS seek mux failed');
    }
    if (st.segment_buffer_ready) {
      return {
        muxStart: st.window_hls_mux_start ?? 0,
        muxEnd: st.window_hls_mux_end ?? 0,
        remuxed,
      };
    }
    await new Promise<void>((resolve) => { window.setTimeout(resolve, 200); });
  }
  throw new Error('Window HLS seek timed out');
}

/** legacy dash-segment mux poll cap — backend no longer muxes per segment. */
export function previewDashMuxPollMaxMs(): number {
  return 0;
}

/** Debounce trim-slider / scrub seeks so HLS fragment requests are not stamped on every mousemove. */
export const PREVIEW_SEEK_DEBOUNCE_MS = 100;

/**
 * Window-HLS deep seek — POST /seek so backend remuxes around position when needed.
 */
export function prewarmPreviewDashSeek(
  sessionId: string,
  positionSec: number,
  apiPost: <T>(path: string, body?: unknown) => Promise<T>,
  apiGet?: <T>(path: string) => Promise<T>,
): void {
  if (!apiGet) return;
  void seekYoutubeWindowHls(sessionId, positionSec, apiPost, apiGet).catch(() => {});
}

/** Stagger explore-popup YouTube sessions so ffmpeg mux does not stampede. */
export const YOUTUBE_EXPLORE_SESSION_STAGGER_MS = 0;

export function youtubeExploreSessionStaggerMs(stackIndex: number): number {
  return Math.max(0, stackIndex) * YOUTUBE_EXPLORE_SESSION_STAGGER_MS;
}

let _bufferingShieldUntil = 0;

/** Suppress waiting→buffering overlay during programmatic seek / HLS reload. */
export function shieldPreviewBuffering(ms: number): void {
  _bufferingShieldUntil = Math.max(_bufferingShieldUntil, Date.now() + ms);
}

export function isPreviewBufferingShielded(): boolean {
  return Date.now() < _bufferingShieldUntil;
}

/** Test-only: clear a shield an earlier case left armed. The shield is module
 *  state keyed to wall clock, and a test that seeks (which arms 4-60 s) leaks
 *  it into every later case in the same file — measured here as a `waiting`
 *  that painted nothing because a previous case's 60 s shield was still up. */
export function __resetBufferingShieldForTests(): void {
  _bufferingShieldUntil = 0;
}

/**
 * Set local timeline position and wait for seeked (window-HLS in-chunk seek).
 *
 * The video is paused while seeking so the decoder does not play forward from
 * the previous keyframe to the target. HLS segments start on keyframes, but
 * the seek target can sit in the middle of a segment; without pausing, the user
 * sees (and hears) the pre-target content repeat until the decoder reaches the
 * requested frame.
 */
export async function applyVideoLocalSeek(
  video: HTMLVideoElement,
  localTimeSec: number,
): Promise<void> {
  const target = Math.max(0, localTimeSec);
  if (Math.abs(video.currentTime - target) < 0.05) return;
  shieldPreviewBuffering(4000);
  video.pause();
  return new Promise<void>((resolve, reject) => {
    let fired = false;
    const done = () => {
      fired = true;
      video.removeEventListener('seeked', done);
      resolve();
    };
    video.addEventListener('seeked', done);
    video.currentTime = target;
    window.setTimeout(() => {
      video.removeEventListener('seeked', done);
      // Accept the seek even if the event fired early, but reject if currentTime
      // never moved close to the target (e.g. the video was not ready).
      if (fired || Math.abs(video.currentTime - target) < 0.25) {
        resolve();
      } else {
        reject(new Error('Seek timed out'));
      }
    }, 800);
  });
}

/**
 * Window-HLS media playlist URL — cache-busted `window-playlist` resource.
 * Used to refresh the dynamic chunk list in-place after a backend remux
 * without reloading the master (which would reset the video to 0).
 */
export function windowHlsMediaPlaylistUrl(sessionId: string): string {
  return `/api/preview/hls/${sessionId}/resource?id=window-playlist&t=${Date.now()}`;
}

/**
 * After window-HLS remux, refresh the media playlist in-place and land on
 * *localTimeSec* in the new chunk. Avoids `hls.loadSource(master.m3u8)` —
 * that triggers MANIFEST_PARSED which resets `video.currentTime` to 0.
 *
 * Strategy:
 *  - Shield buffering for the duration of the reload.
 *  - Pause the video so no old buffered content plays while the new fragment
 *    loads.
 *  - Patch the parsed level URLs in-place with a cache-busted media playlist
 *    URL (hls.js will refetch because the URL is new).
 *  - `hls.stopLoad()` → `hls.startLoad(target)`.
 *  - Listen for FRAG_BUFFERED on the main fragment that actually contains the
 *    target time, then call `applyVideoLocalSeek(video, target)`.
 *  - If `hls.levels` is empty (initial attach in flight), fall back to
 *    `hls.loadSource(mediaPlaylistUrl)` — this is the media playlist, not the
 *    master, so it does not reset the player.
 */
export async function reloadWindowHlsAtPosition(
  hls: Hls,
  sessionId: string,
  video: HTMLVideoElement,
  localTimeSec: number,
  playlistUrl?: string,
): Promise<number> {
  shieldPreviewBuffering(60_000);
  const target = Math.max(0, localTimeSec);
  video.pause();
  const url = playlistUrl || windowHlsMediaPlaylistUrl(sessionId);
  return new Promise((resolve, reject) => {
    const failTimer = window.setTimeout(() => {
      cleanup();
      reject(new Error('HLS window seek reload timed out'));
    }, 45_000);
    let positioned = false;
    // The reload is a DIFFERENT playlist: fragments already in flight from the
    // old level keep firing FRAG_BUFFERED while the new one parses, and their
    // `start` values are in the old timeline. Only fragments of the playlist
    // that just loaded may answer this seek (measured 2026-11-08: a stale
    // fragment at 12.5 s resolved the long-VOD slide before the new window was
    // even parsed, so the element seeked inside the old buffer).
    let freshSN: number | null = null;
    const onLevel = (_event: string, data: { level?: number }) => {
      if (data.level !== 0) return;
      const sn = Number(hls.levels?.[0]?.details?.startSN);
      if (Number.isFinite(sn)) freshSN = sn;
    };
    const cleanup = () => {
      window.clearTimeout(failTimer);
      hls.off(Hls.Events.FRAG_BUFFERED, onFrag);
      hls.off(Hls.Events.LEVEL_UPDATED, onLevel);
      hls.off(Hls.Events.ERROR, onErr);
    };
    const onErr = () => {
      cleanup();
      reject(new Error('HLS error during seek reload'));
    };
    const finish = async () => {
      if (positioned) return;
      positioned = true;
      cleanup();
      try {
        await applyVideoLocalSeek(video, target);
        resolve(target);
      } catch (exc) {
        reject(exc);
      }
    };
    const onFrag = (_event: string, data: { frag?: { type?: string; start?: number; duration?: number; sn?: number | string } }) => {
      if (data.frag?.type !== 'main') return;
      const fragSN = typeof data.frag.sn === 'number' ? data.frag.sn : null;
      if (freshSN !== null && fragSN != null && fragSN < freshSN) return;
      const fragStart = data.frag.start ?? 0;
      // Wait for the fragment that actually contains the target time. hls.js may
      // buffer a lead-in fragment first; seeking before the target fragment is
      // buffered causes a stall or lands on the wrong frame.
      const fragEnd = fragStart + (data.frag.duration ?? 0);
      if (target >= fragStart - 0.1 && target < fragEnd + 0.1) {
        void finish();
      }
    };
    hls.on(Hls.Events.FRAG_BUFFERED, onFrag);
    hls.on(Hls.Events.LEVEL_UPDATED, onLevel);
    hls.on(Hls.Events.ERROR, onErr);
    // Patch parsed level URLs in-place — avoids hls.loadSource() which would
    // re-fire MANIFEST_PARSED and reset the video timeline to 0.
    let levelPatched = false;
    try {
      const levels = (hls as Hls).levels;
      if (Array.isArray(levels) && levels.length > 0) {
        for (const lvl of levels) {
          if (!lvl || typeof lvl !== 'object') continue;
          const levelObj = lvl as { url?: string[]; details?: unknown };
          // Level.url is `readonly string[]` in typings but mutable at runtime.
          const urlArr = levelObj.url;
          if (Array.isArray(urlArr)) {
            urlArr.splice(0, urlArr.length, url);
          } else {
            levelObj.url = [url];
          }
          // Drop cached playlist so startLoad refetches the remuxed chunk list.
          levelObj.details = undefined;
        }
        levelPatched = true;
      }
    } catch {
      levelPatched = false;
    }

    hls.stopLoad();
    if (levelPatched) {
      // Start loading at the target position. hls.js will fetch the fragment
      // containing the target; we wait for that fragment to be buffered before
      // explicitly seeking the video element.
      hls.startLoad(target);
    } else {
      // Fallback: no levels parsed yet (very first attach still in flight).
      // Loading the media playlist directly is fine — it is not a master, so
      // MANIFEST_PARSED does not reset the player.
      hls.loadSource(url);
      hls.startLoad(target);
    }
  });
}

export type PreviewBufferingHandle = {
  detach: () => void;
  /** Cancel pending stall timer and clear buffering overlay (after seek). */
  clearStall: () => void;
};

/**
 * Debounced waiting/playing/seeked hooks — avoids spinner flicker on sub-200ms gaps.
 *
 * Every transition is also recorded in the diagnostic trace (previewDiag), so a
 * click that ends in `start_timeout:playback` says whether the element ever
 * entered `waiting`, how long it stayed, and how many times — instead of leaving
 * one bare verdict at 60 000 ms.
 */

/**
 * Silence tolerated before the spinner paints.
 *
 * 180 ms is right for a VOD segment gap: the next fragment is on a socket and
 * lands in tens of milliseconds.
 *
 * A LIVE stream is different in kind — but ONLY once it is playing. Its
 * `waiting` events come from the live-edge cadence itself (a playlist refresh,
 * a level switch, a live-sync nudge) and hls.js recovers from those on its own
 * well inside a segment duration, so after playback starts this number is one
 * full segment plus a margin: measured 2026-11-12, a live arm could register
 * several `waiting` events per minute while the picture never stopped for a
 * viewer.
 *
 * BEFORE THE FIRST FRAME IT IS A TAX, NOT A FILTER. MEASURED 2026-11-26 in the
 * owner's rebuffer ledger (`scripts/verify-live-preview-3s.mjs`, guest surface):
 * the live open painted its overlay `painted_after=1200ms` on a start already
 * measured at `open_ms=7093`, i.e. it made the start look stuck for 1.2 s before
 * saying anything. At startup there is no edge churn to filter — nothing is
 * playing yet — so the effective budget is the VOD one until the element fires
 * its first `playing` (see `attachPreviewBufferingListeners`).
 */
export const DEFAULT_BUFFERING_PAINT_MS = 180;
export const LIVE_BUFFERING_PAINT_MS = 1200;

/**
 * Which silence budget a surface should use for THIS playback.
 *
 * The three surfaces that play media (App's main preview, ChannelExplorePopup,
 * LivePlayerPopup) each attach `attachPreviewBufferingListeners`, and two of
 * them used the 180 ms default for every kind — INCLUDING live. That is the
 * owner's complaint ("fix buffering for any livestream; it should never appear
 * or delay a livestream"): a live stream emits `waiting` from its own edge
 * cadence and hls.js recovers inside one segment without the picture stopping,
 * so 180 ms reports a stall that never happened.
 *
 * One helper instead of three ternaries: a surface that forgets to pass it
 * re-opens the defect, and there is nothing here worth parameterising further.
 */
export function bufferingPaintMsFor(isLive: boolean): number {
  return isLive ? LIVE_BUFFERING_PAINT_MS : DEFAULT_BUFFERING_PAINT_MS;
}

export function attachPreviewBufferingListeners(
  video: HTMLVideoElement,
  onBuffering: (buffering: boolean) => void,
  /** Silence before the spinner paints ONCE PLAYING. See
   *  DEFAULT_BUFFERING_PAINT_MS — before the first `playing` the VOD budget
   *  applies regardless, because there is no edge churn to filter on a stream
   *  that has not started. */
  paintAfterMs: number = DEFAULT_BUFFERING_PAINT_MS,
): PreviewBufferingHandle {
  let stallTimer: number | undefined;
  let stallStartedAt = 0;
  let waits = 0;
  // Has this element ever played? A `waiting` before the first `playing` is the
  // start itself, not live-edge churn, so it gets the VOD budget.
  let started = false;
  const clearStallTimer = () => {
    if (stallTimer !== undefined) {
      window.clearTimeout(stallTimer);
      stallTimer = undefined;
    }
  };
  const clearStall = () => {
    clearStallTimer();
    if (stallStartedAt > 0) {
      noteDiag('buffering_clear', `after=${Math.round(performance.now() - stallStartedAt)}ms waits=${waits}`);
      stallStartedAt = 0;
    }
    onBuffering(false);
  };
  const onWaiting = () => {
    if (isPreviewBufferingShielded()) {
      noteDiag('stall', 'waiting shielded');
      return;
    }
    waits += 1;
    clearStallTimer();
    const budget = started ? paintAfterMs : Math.min(paintAfterMs, DEFAULT_BUFFERING_PAINT_MS);
    stallTimer = window.setTimeout(() => {
      stallStartedAt = performance.now();
      noteDiag(
        'buffering',
        `rs=${video.readyState} nets=${video.networkState} buf=${bufferedAheadSec(video).toFixed(2)}s t=${video.currentTime.toFixed(2)} painted_after=${budget}ms`,
      );
      onBuffering(true);
    }, budget);
  };
  const onResume = () => {
    clearStall();
  };
  const onPlaying = () => {
    started = true;
    clearStall();
  };
  /** The player has a frame: the socket it won at create is its own now. */
  const onFirstFrame = () => {
    releasePreviewPriority();
  };
  const onMediaError = () => {
    const err = video.error;
    noteDiag(
      'media_error',
      err ? `code=${err.code} msg=${(err.message || '').slice(0, 120)}` : 'no error object',
    );
  };
  const onStalled = () => {
    noteDiag(
      'stall',
      `event=stalled rs=${video.readyState} buf=${bufferedAheadSec(video).toFixed(2)}s`,
    );
  };
  video.addEventListener('waiting', onWaiting);
  video.addEventListener('playing', onPlaying);
  video.addEventListener('canplay', onResume);
  video.addEventListener('canplay', onFirstFrame, { once: true });
  video.addEventListener('seeked', onResume);
  video.addEventListener('error', onMediaError);
  video.addEventListener('stalled', onStalled);
  const detach = () => {
    clearStallTimer();
    video.removeEventListener('waiting', onWaiting);
    video.removeEventListener('playing', onPlaying);
    video.removeEventListener('canplay', onResume);
    video.removeEventListener('canplay', onFirstFrame);
    video.removeEventListener('seeked', onResume);
    video.removeEventListener('error', onMediaError);
    video.removeEventListener('stalled', onStalled);
  };
  return { detach, clearStall };
}

/** Seconds of media buffered ahead of the playhead (0 when nothing is buffered). */
function bufferedAheadSec(video: HTMLVideoElement): number {
  const b = video.buffered;
  if (!b || b.length === 0) return 0;
  for (let i = 0; i < b.length; i += 1) {
    if (video.currentTime >= b.start(i) - 0.1 && video.currentTime <= b.end(i)) {
      return b.end(i) - video.currentTime;
    }
  }
  return b.end(b.length - 1) - video.currentTime;
}

/**
 * Instant create: how long the client waits for the upstream resolve.
 *
 * The POST no longer holds the resolve (a cold YouTube resolve is honestly
 * 8-13 s; putting it in front of the click is what made every preview feel
 * broken). This is the ceiling for the session stage, comfortably inside the
 * 45 s first-output ceiling in previewRetry, and it is NOT the usual path: a
 * warm session is already resolved and returns on the first poll.
 */
export function previewResolvePollMaxMs(): number {
  return 30_000;
}

/**
 * Poll until the instant-create session finishes resolving, and HAND BACK THE
 * RESOLVED BODY.
 *
 * The poll reads the session snapshot, not `/status`: `PreviewSessionResponse`
 * already carries `resolving`/`resolve_error` (backend/models/schemas.py:392),
 * so the answer that ends the poll IS the body the caller attaches with. The
 * old pair — poll `/status`, then GET the snapshot — was one extra round trip
 * on every instant create, and it sat exactly between "the resolve landed" and
 * "the player attaches". Measured on the loaded box (2026-11-01): snapshot GET
 * 21 ms median / 130-800 ms tail; `/status` 56 ms median. Polling the heavier
 * body is therefore not a cost, and it removes a hop.
 *
 * `resolve_error` is a terminal ANSWER (the upstream said no), not a timeout —
 * returning it immediately is what makes a dead VOD fail fast instead of
 * burning the poll budget.
 */
export async function waitForPreviewSessionReady(
  sessionId: string,
  apiGet: <T>(path: string) => Promise<T>,
  maxMs = previewResolvePollMaxMs(),
): Promise<{
  ok: boolean;
  /** The server's own reason when it ANSWERED with a failure. */
  error?: string;
  /**
   * `'answered'` (the server delivered `resolve_error`) vs `'silent'` (nothing
   * came back inside the poll budget). Callers MUST branch on this, not on
   * `error`: only `'silent'` may be rendered as "No response from server".
   */
  outcome?: 'answered' | 'silent';
  session?: PreviewSessionResponse;
}> {
  const deadline = Date.now() + maxMs;
  // TIGHT FIRST, THEN LOOSE. The resolve lands 300 ms-1.2 s after the create,
  // and every tick of this cadence is dead time between "the server knows" and
  // "the player attaches". 40 ms for the first 15 ticks costs a 2 KB local GET
  // each and puts the average discovery delay at ~20 ms instead of ~60 ms; after
  // that the answer is late anyway and 120 ms keeps the load trivial.
  const fastPollMs = 40;
  const slowPollMs = 120;
  const fastTicks = 15;
  let tick = 0;
  while (Date.now() < deadline) {
    try {
      const snap = await apiGet<PreviewSessionResponse>(
        `/api/preview/session/${sessionId}`,
      );
      if (snap.resolve_error)
        return { ok: false, error: snap.resolve_error, outcome: 'answered' };
      if (snap.resolving !== true) return { ok: true, session: snap };
    } catch {
      /* keep polling until the deadline */
    }
    tick += 1;
    const pollMs = tick <= fastTicks ? fastPollMs : slowPollMs;
    await new Promise<void>((resolve) => { window.setTimeout(resolve, pollMs); });
  }
  // NOTHING came back — this is the one outcome 'No response from server' names.
  return { ok: false, error: 'preview resolve did not finish', outcome: 'silent' };
}

/**
 * Poll the preview session until playlist/seg0 is ready (window-HLS path) or
 * the full file is muxed (progressive / very-long-window fallback).
 * Backend removed per-segment DASH mux — we never wait on individual segments.
 */
export interface PreviewMuxVerdict {
  ready: boolean;
  /** Why it gave up, when the server said why. */
  upstreamError?: string;
  /** The kind the session reports NOW, which may differ from the create body. */
  kind?: string;
}

/**
 * The same poll, but it keeps the server's REASON.
 *
 * `live_upstream_error` was plumbed end to end and read by nobody: the backend
 * records it when a live master/media prewarm fails (a stream that ended
 * mid-TTL, a 403 from usher/kick/googlevideo), `/status` returns it, the type
 * declares it — and the poll kept waiting. Measured 2026-11-01 in the gate: the
 * `live#1` arm sat at "NO MEDIA within 30 s" on a channel whose stream had
 * ended, i.e. the full poll budget spent on a session the server already knew
 * was dead. A dead upstream is an ANSWER, not a timeout.
 */
export async function waitForPreviewMuxVerdict(
  sessionId: string,
  apiGet: <T>(path: string) => Promise<T>,
  signal?: PreviewMuxPollSignal,
  maxMs?: number,
): Promise<PreviewMuxVerdict> {
  const deadline = Date.now() + (maxMs ?? previewPlaylistPollMaxMs());
  const pollMs = 150;
  while (Date.now() < deadline) {
    if (signal && signal.gen !== signal.current) return { ready: false };
    try {
      const st = await apiGet<PreviewSessionStatusResponse>(
        `/api/preview/session/${sessionId}/status`,
      );
      const kind = st.kind;
      // Short-circuit on playlist / first-segment cache — never wait for full mux.
      if (st.playlist_ready === true || st.segment_buffer_ready === true) return { ready: true, kind };
      if (st.mux_ready) return { ready: true, kind };
      // The server already knows this session cannot play. Stop paying for it.
      const why = (st.live_upstream_error || '').trim();
      if (why) return { ready: false, upstreamError: why, kind };
    } catch {
      /* keep polling until timeout */
    }
    await new Promise<void>((resolve) => { window.setTimeout(resolve, pollMs); });
  }
  return { ready: false };
}

export async function waitForPreviewMuxReady(
  sessionId: string,
  apiGet: <T>(path: string) => Promise<T>,
  signal?: PreviewMuxPollSignal,
  maxMs?: number,
): Promise<boolean> {
  const verdict = await waitForPreviewMuxVerdict(sessionId, apiGet, signal, maxMs);
  return verdict.ready;
}

/**
 * Decide whether to block session create on a readiness poll.
 *
 * - Already attachable (playlist_ready / segment_buffer_ready / mux_ready) → no wait.
 * - Window-HLS (trim_timeline=true): playlist attaches immediately; poll seg0 only.
 * - Muxed CDN HLS (trim_timeline=false): poll playlist/seg0, not full-window mux.
 * - Progressive: wait for the underlying full-file mux.
 *
 * Backend removed per-segment DASH mux, so the old "wait for full mux on HLS"
 * path is intentionally gone — we only wait for playlist/seg0.
 */
export function shouldWaitForPreviewMux(
  res: {
    playlist_ready?: boolean;
    segment_buffer_ready?: boolean;
    trim_timeline?: boolean;
    mux_ready?: boolean;
  },
  playbackKind: 'hls' | 'progressive',
): boolean {
  if (res.segment_buffer_ready === true || res.mux_ready === true) {
    return false;
  }
  // Window-HLS: empty master is not playable — block until seg0 lands.
  if (res.trim_timeline) {
    return playbackKind === 'hls' || playbackKind === 'progressive';
  }
  if (res.playlist_ready === true) {
    return false;
  }
  return playbackKind === 'hls' || playbackKind === 'progressive';
}

/** Skip mux poll when session already returned an attachable proxy URL (explore/main). */
export function shouldPollPreviewMuxReady(
  res: {
    playlist_ready?: boolean;
    segment_buffer_ready?: boolean;
    trim_timeline?: boolean;
    mux_ready?: boolean;
  },
  playbackKind: 'hls' | 'progressive',
  playbackUrl?: string,
): boolean {
  if (!shouldWaitForPreviewMux(res, playbackKind)) return false;
  if (res.trim_timeline) return true;
  if (!playbackUrl || !isValidPreviewUrl(playbackUrl)) return true;
  // Muxed CDN HLS master is attachable while seg0 buffers — don't block on mux status.
  if (playbackKind === 'hls') return false;
  if (res.mux_ready || res.playlist_ready || res.segment_buffer_ready) return false;
  return true;
}

/** Append prefer_height (and cache-bust) so the proxy switches tier on the same request. */
export function previewUrlWithPreferHeight(baseUrl: string, height: number): string {
  try {
    const u = new URL(baseUrl, window.location.origin);
    u.searchParams.set('prefer_height', String(height));
    u.searchParams.set('t', String(Date.now()));
    return `${u.pathname}${u.search}`;
  } catch {
    const sep = baseUrl.includes('?') ? '&' : '?';
    return `${baseUrl}${sep}prefer_height=${height}&t=${Date.now()}`;
  }
}

/** Strip cache-bust only — keep prefer_height so tier changes still reload. */
export function progressivePlaybackUrlKey(playbackUrl: string): string {
  try {
    const u = new URL(playbackUrl, 'http://vod-rip.local');
    u.searchParams.delete('t');
    return `${u.pathname}${u.search}`;
  } catch {
    return playbackUrl.replace(/([?&])t=\d+(&?)/, (_m, lead, tail) => (tail ? lead : ''));
  }
}

/** Unmute + play; falls back to muted autoplay when the browser blocks sound. */
export async function playPreviewWithAudio(
  video: HTMLVideoElement,
  setMuted: (muted: boolean) => void,
  volume = 0.1,
): Promise<void> {
  video.muted = false;
  video.volume = volume;
  setMuted(false);
  try {
    await video.play();
    if (video.muted) setMuted(true);
  } catch {
    video.muted = true;
    setMuted(true);
    await video.play().catch(() => {});
  }
}

/**
 * Start a preview the way the owner measures it: THE FRAME FIRST, the sound
 * second.
 *
 * `playPreviewWithAudio` unmutes BEFORE calling `play()`, and a play promise
 * only resolves once the first frame is presented — so the decoded frame waited
 * on the audio pipeline. Measured 2026-11-09 (`verify-warm-instant.mjs --phase`,
 * warm Twitch row 2918670556): every byte came off disk in 39-120 ms, `canplay`
 * fired at 378 ms, and the first PRESENTED frame landed at 785 ms — 407 ms of
 * audio path after the media was already ready, against a 400 ms budget for the
 * whole click. Playing muted first is the same autoplay the instant-preview
 * overlay uses; the volume comes up on the next tick.
 */
export async function startPreviewPlayback(
  video: HTMLVideoElement,
  setMuted: (muted: boolean) => void,
  volume = 0.1,
): Promise<void> {
  const wasMuted = video.muted;
  video.muted = true;
  await video.play().catch(() => {});
  if (!wasMuted) {
    await playPreviewWithAudio(video, setMuted, volume);
    return;
  }
  setMuted(true);
}

/** Call on click/key — unlocks audio after muted autoplay (explore popup loads async). */
export function unlockPreviewAudioFromGesture(
  video: HTMLVideoElement,
  setMuted: (muted: boolean) => void,
  volume = 0.1,
): void {
  video.muted = false;
  video.volume = Math.max(volume, 0.05);
  setMuted(false);
}

/** Load proxied MP4 into a <video> — use <source type="video/mp4"> so .m3u8 paths still play. */
export function attachProgressivePreview(
  video: HTMLVideoElement,
  playbackUrl: string,
  startTime?: number,
  cacheBust = false,
): void {
  if (!isValidPreviewUrl(playbackUrl)) {
    throw new Error(`Blocked playback URL with disallowed protocol: ${playbackUrl.slice(0, 80)}`);
  }
  const src = cacheBust
    ? `${playbackUrl}${playbackUrl.includes('?') ? '&' : '?'}_=${Date.now()}`
    : playbackUrl;
  const existingSource = video.querySelector('source');
  const existingUrl = existingSource?.getAttribute('src') ?? video.currentSrc;
  if (
    !cacheBust
    && existingUrl
    && progressivePlaybackUrlKey(existingUrl) === progressivePlaybackUrlKey(playbackUrl)
    && video.readyState >= HTMLMediaElement.HAVE_METADATA
  ) {
    if (startTime != null && Number.isFinite(startTime) && Math.abs(video.currentTime - startTime) > 0.25) {
      video.currentTime = startTime;
    }
    return;
  }
  video.innerHTML = '';
  video.removeAttribute('src');
  const source = document.createElement('source');
  source.src = src;
  source.type = 'video/mp4';
  video.appendChild(source);
  video.load();
  // Chrome DEFERS a media element's first request while the element is not yet
  // composited. Measured 2026-10-31 (`url:card`, kind=progressive): src attached
  // at 2 138 ms, the element's first GET reached the API at 5 578 ms, canplay at
  // 6 058 ms - 3.4 s of a 6 s preview spent inside the browser's own scheduler,
  // not in the proxy. A plain fetch() is not deferred, so this opens the socket
  // and gets the backend pulling googlevideo while the element sorts itself out.
  // The response is discarded; the shared cache plus the element's own Range
  // requests mean the bytes are not fetched twice from the CDN.
  try {
    void fetch(src, {
      headers: { Range: 'bytes=0-262143' },
      cache: 'no-store',
      credentials: 'same-origin',
    }).then((r) => r.arrayBuffer()).catch(() => {});
  } catch {
    /* passive prefetch - a failure here must never fail the attach */
  }
  if (startTime != null && Number.isFinite(startTime)) {
    const seek = () => {
      video.currentTime = startTime;
    };
    video.addEventListener('loadedmetadata', seek, { once: true });
    requestAnimationFrame(() => {
      if (video.readyState >= HTMLMediaElement.HAVE_METADATA) seek();
    });
  }
}

export function detachProgressivePreview(video: HTMLVideoElement): void {
  video.pause();
  video.innerHTML = '';
  video.removeAttribute('src');
  video.load();
}

/** Muxed trim-window MP4 uses a 0-based timeline; full VOD progressive URLs do not. */
export function isClipRelativePreviewDuration(
  videoDurationSec: number,
  vodDurationSec: number,
  clipLengthSec: number,
): boolean {
  if (!Number.isFinite(videoDurationSec) || videoDurationSec <= 0) return false;
  if (!Number.isFinite(vodDurationSec) || vodDurationSec <= 0) return false;
  if (videoDurationSec >= vodDurationSec * 0.98) return false;
  if (!Number.isFinite(clipLengthSec) || clipLengthSec <= 0) return false;
  return Math.abs(videoDurationSec - clipLengthSec) <= Math.max(3, clipLengthSec * 0.08);
}

/** Prefer <video> duration when API metadata is off (common on YouTube progressive). */
export function resolvePreviewDurationSec(
  mediaDurationSec: number,
  vodDurationSec: number,
  preferVodDuration = false,
): number {
  if (preferVodDuration && vodDurationSec > 0) {
    if (mediaDurationSec <= 0 || mediaDurationSec < vodDurationSec - 3) {
      return vodDurationSec;
    }
  }
  if (mediaDurationSec > 0 && vodDurationSec > 0) {
    if (Math.abs(mediaDurationSec - vodDurationSec) > 3) return mediaDurationSec;
  }
  return mediaDurationSec > 0 ? mediaDurationSec : vodDurationSec;
}

/**
 * Client-side trim clamp for the window-HLS path (trim_timeline=false).
 *
 * Window-HLS exposes the full VOD timeline — trim is enforced by seeking into
 * [start, end] and clamping the player back if it drifts. This is a no-op when
 * the HLS path uses clip-relative timing (trim_timeline=true / muxed clip MP4),
 * where the timeline itself is already 0-based from crop_start.
 */
export function clampPreviewTimeToVodTrim(
  video: HTMLVideoElement,
  trimStartSec: number,
  trimEndSec: number,
  clipRelative: boolean,
): { applied: boolean; paused: boolean; vodTime: number } {
  if (!Number.isFinite(trimStartSec) || !Number.isFinite(trimEndSec)) {
    return { applied: false, paused: false, vodTime: video.currentTime };
  }
  if (trimEndSec <= trimStartSec) {
    return { applied: false, paused: false, vodTime: video.currentTime };
  }
  const cur = Number.isFinite(video.currentTime) ? video.currentTime : 0;
  if (clipRelative) {
    const clipLen = Math.max(0, trimEndSec - trimStartSec);
    let t = cur;
    if (t < 0) t = 0;
    else if (t > clipLen) t = clipLen;
    const vodTime = trimStartSec + t;
    const applied = Math.abs(video.currentTime - t) > 0.05;
    if (applied) video.currentTime = t;
    let paused = false;
    if (t >= clipLen - 0.05) {
      video.pause();
      paused = true;
    }
    return { applied, paused, vodTime };
  }
  // Window-HLS: currentTime is absolute VOD time.
  let t = cur;
  if (t < trimStartSec) t = trimStartSec;
  else if (t > trimEndSec) t = trimEndSec;
  const applied = Math.abs(video.currentTime - t) > 0.05;
  if (applied) video.currentTime = t;
  let paused = false;
  if (t >= trimEndSec - 0.05) {
    video.pause();
    paused = true;
  }
  return { applied, paused, vodTime: t };
}

export type ProgressivePreviewRecoveryOpts = {
  video: HTMLVideoElement;
  playbackUrl: string;
  /** ref getter — React state is stale when the preview effect first runs. */
  getSessionId: () => string | null;
  youtube: boolean;
  extractSource?: string;
  getResumeSec: () => number;
  apiPost: <T>(path: string, body: unknown) => Promise<T>;
  onRefreshing?: () => void;
  onFatal?: () => void;
  /** Called when /refresh returns HLS/window-HLS — return true if player mode was switched. */
  onSessionRefresh?: (res: {
    kind?: string;
    playback_url?: string;
    master_url: string;
    trim_timeline?: boolean;
    variant_heights?: number[];
    quality_labels?: string[];
    active_height?: number;
    window_hls_mux_start?: number;
    window_hls_mux_end?: number;
  }) => boolean;
  maxRetries?: number;
};

/** Spurious errors while swapping <source> or calling video.load() — not user-visible failures. */
export function isIgnorableProgressivePreviewError(video: HTMLVideoElement): boolean {
  const code = video.error?.code;
  if (code === MediaError.MEDIA_ERR_ABORTED) return true;
  if (!video.currentSrc && video.readyState === HTMLMediaElement.HAVE_NOTHING) return true;
  if (video.networkState === HTMLMediaElement.NETWORK_EMPTY) return true;
  return false;
}

/** Retry progressive preview on CDN 416/expiry — logs extract_source for debugging. */
export function bindProgressivePreviewRecovery(
  opts: ProgressivePreviewRecoveryOpts,
): () => void {
  let retries = 0;
  const max = opts.maxRetries ?? 4;

  const onError = () => {
    if (isIgnorableProgressivePreviewError(opts.video)) return;
    const code = opts.video.error?.code;
    const sessionId = opts.getSessionId();
    console.warn('[VOD.RIP preview] progressive error', {
      code,
      extractSource: opts.extractSource ?? 'unknown',
      retries,
      sessionId,
    });
    if (opts.youtube && sessionId && retries < max) {
      retries += 1;
      opts.onRefreshing?.();
      const resume = opts.getResumeSec();
      void opts.apiPost<{
        kind?: string;
        playback_url?: string;
        master_url: string;
        trim_timeline?: boolean;
        variant_heights?: number[];
        quality_labels?: string[];
        active_height?: number;
        window_hls_mux_start?: number;
        window_hls_mux_end?: number;
        extract_source?: string;
      }>(
        `/api/preview/session/${sessionId}/refresh`,
        {},
      ).then((res) => {
        if (res.kind && res.kind !== 'progressive' && opts.onSessionRefresh?.(res)) {
          return;
        }
        const src = res?.extract_source ?? opts.extractSource;
        if (src) console.info('[VOD.RIP preview] refresh extract_source=', src);
        attachProgressivePreview(opts.video, opts.playbackUrl, resume, true);
        void opts.video.play().catch(() => {});
      }).catch((err: unknown) => {
        console.warn('[VOD.RIP preview] refresh failed', err);
        if (retries < max) {
          const resume = opts.getResumeSec();
          attachProgressivePreview(opts.video, opts.playbackUrl, resume, true);
          void opts.video.play().catch(() => {});
        } else {
          opts.onFatal?.();
        }
      });
      return;
    }
    opts.onFatal?.();
  };

  opts.video.addEventListener('error', onError);
  return () => opts.video.removeEventListener('error', onError);
}

export function channelSlugFromMediaUrl(u: string): string | null {
  const host = hostnameFromUrl(u);
  if (host === 'kick.com' || host === 'www.kick.com') {
    const kick = u.match(/kick\.com\/([^/?#]+)/i);
    if (kick && !['videos', 'clips'].includes(kick[1].toLowerCase())) return kick[1];
  }
  if (host === 'www.twitch.tv' || host === 'twitch.tv' || host.endsWith('.twitch.tv')) {
    const tw = u.match(/twitch\.tv\/([^/?#]+)/i);
    if (tw && !['videos', 'clip', 'directory', 'clips'].includes(tw[1].toLowerCase())) return tw[1];
  }
  return null;
}

const PREVIEW_HEIGHT_STEPS = [240, 360, 480, 720, 1080] as const;

/** Snap CSS player height to a stream tier — avoids fetching 1080p for a tiny panel. */
export function snapPreviewHeight(cssPx: number): number {
  if (!Number.isFinite(cssPx) || cssPx <= 0) return PREVIEW_CLIP_DEFAULT_HEIGHT;
  for (const step of PREVIEW_HEIGHT_STEPS) {
    if (cssPx <= step + 48) return step;
  }
  return 1080;
}

/**
 * Max stream height that matches the on-screen player box (logical CSS pixels).
 *
 * Measure the element the VIDEO renders into, not the panel that happens to
 * contain it. Measured 2026-10-28 (tmp/probe-vod-geom.mjs, real Chrome against
 * the running app, Twitch VOD 2900774070): the app asked the backend for
 * `prefer_height: 720` while the `<video>` was 636x353 and decoded 640x360, so
 * hls.js's own `capLevelToPlayerSize` opened the 360p rung. The backend warmed
 * the 720p playlist the session had asked for, and the player's request for the
 * 360p playlist was a guaranteed cache miss: same 430 KB, different key.
 *
 * Reading the video's own box makes the ask equal the cap, which is what makes
 * the warm land (media playlist 0-31 ms instead of 500-937 ms when it does).
 */
/**
 * The last cap that was measured from a real player box.
 *
 * The COLD create path runs before the preview panel exists, so both refs are
 * null there and the old code answered the 720 default — measured 2026-10-28
 * (`tmp/probe-vod-geom.mjs` + a one-shot `__capDbg` inside this function): the
 * create POST asked `prefer_height: 720` while the very same page then attached a
 * player whose box was 636x353 and whose `<video>` decoded 640x360. hls.js opens
 * the 360p rung, so the backend warmed a 720p rung the player never asked for and
 * the media playlist was a guaranteed miss (505 ms, 430 KB).
 *
 * Remembering the measured cap turns every preview after the first into an ask
 * that matches the box. The first preview of a process still asks the default —
 * unavoidable without a layout to measure — so this narrows the miss, it does not
 * eliminate it.
 */
let lastMeasuredPreviewCap = 0;

/** Below this the box is "not laid out yet" rather than a small player: 160p is
 *  the smallest tier this app serves, so a 160-high rect carries no usable signal
 *  (it snaps to 0, and a 0 cap makes hls.js open the lowest level). */
const MIN_MEASURABLE_BOX_H = 180;

export function measurePlayerHeightCap(element: HTMLElement | null, aspect = 16 / 9): number {
  if (!element) {
    return lastMeasuredPreviewCap || PREVIEW_MAIN_DEFAULT_HEIGHT;
  }
  const median = (el: Element | null): HTMLElement | null => {
    if (!el) return null;
    const video = (el as HTMLElement).querySelector?.('video');
    if (video) return (video.parentElement as HTMLElement) || (video as HTMLElement);
    return el as HTMLElement;
  };
  const box = median(element) || element;
  const r = box.getBoundingClientRect();
  let h = r.height;
  if (r.width > 0) {
    // A video in a 16:9 box can never be TALLER than width/aspect, whatever the
    // panel says. Measured 2026-10-28 (real Chrome): the panel rect was tall
    // enough to snap to 720 while the video inside it rendered 636x353 - so the
    // ask (720) and hls.js's `capLevelToPlayerSize` (360) disagreed and the warm
    // was for a rung the player never requested.
    const byWidth = r.width / aspect;
    if (!(h > 0)) h = byWidth;
    else h = Math.min(h, byWidth);
  }
  // A box that has not been laid out yet is NOT a measurement. The attach path
  // runs one React commit after the element exists, so its rect can still be 0x0
  // (or 284x160 for a player that has not been sized), and snapping that gives a
  // cap of the smallest tier: hls.js then opens 160p while the warm holds the
  // 360p the box will actually render, which is a guaranteed miss.
  // Measured 2026-10-28 (tmp/probe-vod.mjs, 6 reps): 3 reps opened 284x160 and
  // cost ~1.1 s more than the reps that opened 640x360.
  if (!(h >= MIN_MEASURABLE_BOX_H)) {
    return lastMeasuredPreviewCap || PREVIEW_MAIN_DEFAULT_HEIGHT;
  }
  const cap = snapPreviewHeight(h);
  lastMeasuredPreviewCap = cap;
  return cap;
}

/**
 * Wait (bounded) for the element that will host the player to exist.
 *
 * The preview panel mounts on the same click that creates the session, so a COLD
 * open measures BEFORE React has committed the panel: both refs are null, the cap
 * falls back to the 720 default, and the ask stops matching what hls.js will
 * actually open (`capLevelToPlayerSize` picks the box's tier). Measured
 * 2026-10-28: ask 720 vs box 636x353 -> the player opened the 360p rung while the
 * backend had warmed another one, and the media playlist cost 430 KB / ~0.5 s on
 * every cold preview. One frame of waiting is ~16 ms and buys that back.
 *
 * Bounded on purpose: if the panel never appears we must not delay the request,
 * so a caller gets `null` back after `timeoutMs` and keeps its default.
 */
export async function awaitPlayerBox(
  getBox: () => HTMLElement | null,
  {
    timeoutMs = 80,
    now = () => performance.now(),
    nextFrame = () => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())),
  }: { timeoutMs?: number; now?: () => number; nextFrame?: () => Promise<void> } = {},
): Promise<HTMLElement | null> {
  const existing = getBox();
  if (existing) return existing;
  const started = now();
  // The bound must be TIME, not frames. `requestAnimationFrame` does not run in
  // a hidden or fully occluded document, so a frame-only loop never returns and
  // the whole preview POST waits for a window the user cannot even see.
  let timer: ReturnType<typeof setTimeout> | undefined;
  // executor form — tsconfig lib predates ES2024 Promise.withResolvers
  const deadline = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, timeoutMs);
  });
  try {
    for (;;) {
      await Promise.race([nextFrame(), deadline]);
      const box = getBox();
      if (box) return box;
      if (now() - started >= timeoutMs) return null;
    }
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Does this preview request belong to the session currently on screen?
 *
 * The stale-session 404 handler used to tear the player down for ANY 404/410 whose
 * body said "Unknown preview resource", including one belonging to the session the
 * previous click had just deleted. Measured 2026-10-28 (probe-vod.mjs, second
 * preview in one page, session c728aa94): the new preview was playing its first
 * segment when the OLD session's in-flight request 404'd, and the healthy preview
 * was killed with `preview_failed reason=main:session` after 2 022 ms.
 *
 * The hls.js ERROR path already scoped itself (`sid === previewSessionIdRef`); the
 * xhr path did not. Anything that cannot be attributed (no session in the URL) is
 * treated as current, so a real expiry still reports.
 */
export function isCurrentPreviewRequest(url: string, currentSessionId: string | null): boolean {
  const match = /\/api\/preview\/hls\/([0-9a-f]{8,})(?:\/|\?|$)/i.exec(url || '');
  if (!match) return true;
  if (!currentSessionId) return true;
  return match[1].toLowerCase() === currentSessionId.toLowerCase();
}

/** The cap the last preview open measured on this page (0 = never measured).

    `measurePlayerHeightCap(null)` already answers with this number, so a caller
    that cannot see the box yet may treat the frame wait as a refresh rather than
    a requirement. */
export function measuredPreviewCap(): number {
  return lastMeasuredPreviewCap;
}

/** Test seam: the remembered cap is process state, so tests must reset it. */
export function __resetMeasuredPreviewCap(value = 0): void {
  lastMeasuredPreviewCap = value;
}

export type PreviewPreferHeightOpts = {
  youtube?: boolean;
  variantHeights?: number[];
  qualityLabels?: string[];
  activeHeight?: number;
};

/** Highest tier from API hints, else 1080p request for the preview session. */
export function maxAvailablePreviewHeight(
  variantHeights?: number[] | null,
  qualityLabels?: string[] | null,
): number {
  const heights = mergeVariantHeights(
    variantHeights ?? undefined,
    parseQualityHeights(qualityLabels ?? []),
  );
  return heights.length ? heights[heights.length - 1] : PREVIEW_YOUTUBE_PREFER_HEIGHT;
}

/**
 * Head tier for a YouTube VOD preview - what opens instantly.
 *
 * 480, not 360: the preview is meant to be small but watchable, and the
 * fullscreen jump goes to the engaged tier (PREVIEW_ENGAGED_HEIGHT) from the
 * same multi-variant master. Measured cost on the real path: the 480 rung is
 * ~1.47 Mbps vs ~0.75 at 360, and the first segment stays inside the instant
 * budget because the window mux serves 2s chunks.
 */
export const PREVIEW_YOUTUBE_HEAD_HEIGHT = 480;

export function initialPreviewPreferHeight(
  _isClip: boolean,
  playerCap: number,
  opts?: PreviewPreferHeightOpts,
): number {
  // YouTube (including Shorts) fast-starts at the head tier (480p).
  if (opts?.youtube) {
    const fast = PREVIEW_YOUTUBE_HEAD_HEIGHT;
    if (opts.activeHeight && opts.activeHeight > 0) return Math.min(opts.activeHeight, fast);
    const max = maxAvailablePreviewHeight(opts.variantHeights, opts.qualityLabels);
    return Math.min(fast, max || fast);
  }
  // Twitch/Kick clips and VODs start at 720p so the preview is usable; quality
  // menu can still bump up/down. Cap by player size and available variants.
  const target = PREVIEW_MAIN_DEFAULT_HEIGHT;
  const max = maxAvailablePreviewHeight(opts?.variantHeights, opts?.qualityLabels);
  return Math.min(target, max || target, playerCap || target);
}

/** HLS manifest default tier - Twitch/Kick at 720p, YouTube at the 480p head tier. */
export function resolveInitialHlsPreviewHeight(
  _isClip: boolean,
  playerCap: number,
  opts?: PreviewPreferHeightOpts,
): number {
  return initialPreviewPreferHeight(_isClip, playerCap, opts);
}

/** Stream height to fetch: full request in fullscreen, capped to player size otherwise. */
export function effectivePreviewHeight(
  requestedHeight: number,
  playerCap: number,
  fullscreen: boolean,
): number {
  if (!Number.isFinite(requestedHeight) || requestedHeight <= 0) {
    return fullscreen ? 1080 : playerCap;
  }
  if (fullscreen) return requestedHeight;
  return Math.min(requestedHeight, playerCap);
}

/** Pick the highest available tier that does not exceed the target height. */
export function snapHeightToTier(heights: number[], target: number): number {
  const tiers = [...new Set(heights.filter((h) => h > 0))].sort((a, b) => a - b);
  if (!tiers.length) return target;
  const atOrBelow = tiers.filter((h) => h <= target);
  return atOrBelow.length ? atOrBelow[atOrBelow.length - 1] : tiers[0];
}

export function playbackHeightFromRequest(
  requestedHeight: number,
  availableHeights: number[],
  playerCap: number,
  fullscreen: boolean,
): number {
  const effective = effectivePreviewHeight(requestedHeight, playerCap, fullscreen);
  return snapHeightToTier(availableHeights, effective);
}

export function parseQualityHeights(qualities: string[]): number[] {
  const heights = qualities
    .map((q) => {
      const m = q.match(/(\d+)/);
      return m ? parseInt(m[1], 10) : 0;
    })
    .filter((h) => h > 0);
  return [...new Set(heights)].sort((a, b) => a - b);
}

/** Quality menu entries; highest available height is labelled source/… */
export function mapHeightsToPreviewLevels(heights: number[]): PreviewLevelOption[] {
  if (!heights.length) return [];
  const maxH = Math.max(...heights);
  return heights.map((height, index) => ({
    index,
    height,
    label: previewLevelLabel(height, undefined, height === maxH),
  }));
}

/** Highest quality label for download / URL info — never tied to preview playback. */
export function maxQualityLabelFromList(qualities: string[]): string {
  const heights = parseQualityHeights(qualities);
  if (heights.length) return `${heights[heights.length - 1]}p`;
  return '1080p';
}

function _fmtTrimSec(sec: number): string {
  const s = Math.max(0, Math.round(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  if (m > 0) return `${m.toString().padStart(2, '0')}m${r.toString().padStart(2, '0')}s`;
  return `${r.toString().padStart(2, '0')}s`;
}

function _trimRangeTag(cropStart: number | null | undefined, cropEnd: number | null | undefined): string {
  if (cropStart == null && cropEnd == null) return '';
  const start = _fmtTrimSec(cropStart ?? 0);
  const end = _fmtTrimSec(cropEnd ?? (cropStart ?? 0) + 1);
  return `${start}-${end}`;
}

function _durationTag(seconds: number | null | undefined): string {
  if (!seconds || seconds <= 0) return 'clip';
  const sec = Math.max(1, Math.round(seconds));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m > 0) return `clip_${m}m${s}s`;
  return `clip_${s}s`;
}

export function suggestClipDownloadName(
  title: string | null | undefined,
  uploader: string | null | undefined,
  mediaUrl: string,
  options?: {
    duration?: number | null;
    cropStart?: number | null;
    cropEnd?: number | null;
    platform?: 'Kick' | 'Twitch' | string | null;
  },
): string {
  const clipper = uploader?.trim() || channelSlugFromMediaUrl(mediaUrl) || 'channel';
  const clipTitle = title?.trim() || 'Untitled';
  const dur = _durationTag(options?.duration);
  const platform = options?.platform ? options.platform.toLowerCase() : '';
  const parts: string[] = [clipper, clipTitle, dur];
  if (platform) parts.push(platform);
  const trim = _trimRangeTag(options?.cropStart ?? null, options?.cropEnd ?? null);
  if (trim) parts.push(`[${trim}]`);
  return parts.join(' - ');
}

export function suggestVideoDownloadName(
  title: string | null | undefined,
  platform: 'Kick' | 'Twitch' | string | null | undefined,
  vodId: string | null | undefined,
  options?: {
    duration?: number | null;
    cropStart?: number | null;
    cropEnd?: number | null;
  },
): string {
  const cleanTitle = title?.trim() || platform?.toLowerCase() || 'video';
  const dur = options?.duration ? _durationTag(options.duration) : '';
  const platformPart = platform ? platform.toLowerCase() : '';
  const parts: string[] = [cleanTitle];
  if (dur) parts.push(dur);
  if (platformPart) parts.push(platformPart);
  if (vodId) parts.push(vodId);
  const stem = parts.join(' - ');
  const trim = _trimRangeTag(options?.cropStart ?? null, options?.cropEnd ?? null);
  return trim ? `${stem} [${trim}]` : stem;
}

export interface PreviewLevelOption {
  index: number;
  height: number;
  label: string;
}

type HlsLevelLike = {
  height?: number;
  width?: number;
  bitrate?: number;
  url?: string | string[];
  name?: string;
  attrs?: { RESOLUTION?: string };
};

export function previewLevelLabel(height: number, _bitrate?: number, isSourceLevel = false): string {
  if (!height) return 'Auto';
  const res = `${height}p`;
  if (isSourceLevel) return `source/${res}`;
  return res;
}

export function levelIndexForHeight(levels: PreviewLevelOption[], target: number): number {
  if (!levels.length) return 0;
  const matches = levels.filter((l) => l.height === target);
  if (matches.length) return matches[0].index;
  const below = levels.filter((l) => l.height > 0 && l.height < target);
  if (below.length) return below[below.length - 1].index;
  const above = levels.filter((l) => l.height > target);
  if (above.length) return above[0].index;
  return levels[0].index;
}

export function inferLevelHeight(level: HlsLevelLike): number {
  if (level.height && level.height > 0) return level.height;
  const res = level.attrs?.RESOLUTION;
  if (res) {
    const m = res.match(/x(\d+)/i);
    if (m) return parseInt(m[1], 10);
  }
  const urlRaw = level.url;
  const url = (Array.isArray(urlRaw) ? urlRaw[0] : urlRaw) || level.name || '';
  const urlM = url.match(/\/(\d{3,4})p\d*\//i) || url.match(/(\d{3,4})p/i);
  if (urlM) return parseInt(urlM[1], 10);
  return 0;
}

export function mergeVariantHeights(
  ...sources: Array<number[] | undefined | null>
): number[] {
  const set = new Set<number>();
  for (const src of sources) {
    for (const h of src ?? []) {
      if (h > 0) set.add(h);
    }
  }
  return [...set].sort((a, b) => a - b);
}

function mapInferredHlsLevels(
  raw: Array<{ index: number; height: number; bitrate?: number }>,
  initialHeight: number,
): { mapped: PreviewLevelOption[]; defaultIndex: number } {
  const withHeight = raw.filter((l) => l.height > 0);
  if (!withHeight.length) {
    return { mapped: [], defaultIndex: 0 };
  }
  const maxH = Math.max(...withHeight.map((l) => l.height));
  const mapped = withHeight
    .map((l) => ({
      index: l.index,
      height: l.height,
      label: previewLevelLabel(l.height, l.bitrate, l.height === maxH),
    }))
    .sort((a, b) => a.height - b.height);
  return {
    mapped,
    defaultIndex: levelIndexForHeight(mapped, initialHeight),
  };
}

/**
 * Build the preview quality menu for HLS. Menu tiers come from the manifest and/or
 * API variant_heights — never from the player-size cap alone (that only picks initial playback).
 * `allowHeights` (when set) caps the menu to the policy-allowed tiers, preserving
 * ORIGINAL hls.levels indices.
 */
export function resolveHlsPreviewLevels(
  hlsLevels: HlsLevelLike[],
  opts: { initialHeight: number; fallbackHeights?: number[]; allowHeights?: number[] },
): { mapped: PreviewLevelOption[]; defaultIndex: number } {
  const { mapped, defaultIndex } = resolveHlsPreviewLevelsUnfiltered(hlsLevels, opts);
  const allow = opts.allowHeights?.length ? new Set(opts.allowHeights) : null;
  if (!allow) return { mapped, defaultIndex };
  const kept = mapped.filter((m) => allow.has(m.height));
  if (!kept.length) {
    // Policy filter matches nothing — offer only the lowest tier (closest to
    // the policy ceiling); the backend clamp still caps the served stream.
    // mapped is sorted ascending, so index 0 is the lowest.
    const lowest = mapped.length ? mapped[0] : null;
    return lowest ? { mapped: [lowest], defaultIndex: 0 } : { mapped, defaultIndex };
  }
  return {
    mapped: kept,
    defaultIndex: levelIndexForHeight(kept, opts.initialHeight),
  };
}

function resolveHlsPreviewLevelsUnfiltered(
  hlsLevels: HlsLevelLike[],
  opts: { initialHeight: number; fallbackHeights?: number[] },
): { mapped: PreviewLevelOption[]; defaultIndex: number } {
  const fallback = mergeVariantHeights(opts.fallbackHeights);
  const initialHeight = opts.initialHeight;

  if (hlsLevels.length > 0) {
    const raw = hlsLevels.map((l, i) => ({
      index: i,
      height: inferLevelHeight(l),
      bitrate: l.bitrate,
    }));

    if (raw.every((l) => !l.height)) {
      if (fallback.length === hlsLevels.length) {
        raw.forEach((l, i) => { l.height = fallback[i]; });
      } else if (hlsLevels.length === 1 && fallback.length > 1) {
        const mapped = mapHeightsToPreviewLevels(fallback);
        mapped.forEach((m) => { m.index = 0; });
        return {
          mapped,
          defaultIndex: levelIndexForHeight(mapped, initialHeight),
        };
      } else if (fallback.length > 0) {
        const mapped = mapHeightsToPreviewLevels(fallback);
        if (mapped.length === hlsLevels.length) {
          mapped.forEach((m, i) => { m.index = i; });
        }
        return {
          mapped,
          defaultIndex: levelIndexForHeight(mapped, initialHeight),
        };
      }
    }

    const fromHls = mapInferredHlsLevels(raw, initialHeight);
    if (fromHls.mapped.length) {
      const hlsHeights = fromHls.mapped.map((m) => m.height).filter((h) => h > 0);
      const mergedHeights = mergeVariantHeights(hlsHeights, fallback);
      const hlsMax = hlsHeights.length ? Math.max(...hlsHeights) : 0;
      const mergedMax = mergedHeights.length ? Math.max(...mergedHeights) : 0;
      if (mergedMax > hlsMax) {
        const expanded = mapHeightsToPreviewLevels(mergedHeights);
        if (hlsLevels.length === 1) {
          expanded.forEach((m) => { m.index = 0; });
        }
        return {
          mapped: expanded,
          defaultIndex: levelIndexForHeight(expanded, initialHeight),
        };
      }
      return fromHls;
    }
  }

  if (fallback.length > 0) {
    const mapped = mapHeightsToPreviewLevels(fallback);
    return {
      mapped,
      defaultIndex: levelIndexForHeight(mapped, initialHeight),
    };
  }

  if (hlsLevels.length > 0) {
    const mapped = hlsLevels.map((_l, i) => ({
      index: i,
      height: 0,
      label: `Level ${i + 1}`,
    }));
    return { mapped, defaultIndex: 0 };
  }

  return { mapped: [], defaultIndex: 0 };
}

/** Progressive / API-only quality menu (never collapse to active playback height only). */
export function resolveProgressivePreviewLevels(
  opts: {
    variantHeights?: number[];
    qualityLabels?: string[];
    initialHeight: number;
    /** Policy cap — only these tiers may be offered (e.g. YouTube VOD → [360]). */
    allowHeights?: number[];
  },
): { mapped: PreviewLevelOption[]; defaultIndex: number } {
  const heights = applyPolicyHeights(
    mergeVariantHeights(
      opts.variantHeights,
      parseQualityHeights(opts.qualityLabels ?? []),
      opts.allowHeights ?? [],
    ),
    opts.allowHeights,
  );
  const mapped = mapHeightsToPreviewLevels(heights);
  if (!mapped.length) {
    return { mapped: [], defaultIndex: 0 };
  }
  return {
    mapped,
    defaultIndex: levelIndexForHeight(mapped, opts.initialHeight),
  };
}

export type ProgressivePreviewMeta = {
  variantHeights?: number[];
  qualityLabels?: string[];
  initialHeight: number;
};

/** Merge session + optional clip-info qualities; fetch clip info only when still empty. */
export async function resolveProgressivePreviewLevelsAsync(
  pageUrl: string,
  meta: ProgressivePreviewMeta,
  fetchClipQualities?: (url: string) => Promise<string[] | undefined>,
): Promise<{ mapped: PreviewLevelOption[]; defaultIndex: number; qualityLabels?: string[] }> {
  let qualityLabels = meta.qualityLabels;
  let result = resolveProgressivePreviewLevels({
    variantHeights: meta.variantHeights,
    qualityLabels,
    initialHeight: meta.initialHeight,
  });
  if (result.mapped.length || !isClipPreviewUrl(pageUrl) || !fetchClipQualities) {
    return result;
  }
  try {
    const fetched = await fetchClipQualities(pageUrl);
    if (fetched?.length) {
      qualityLabels = fetched;
      result = resolveProgressivePreviewLevels({
        variantHeights: meta.variantHeights,
        qualityLabels,
        initialHeight: meta.initialHeight,
      });
    }
  } catch {
    /* keep empty */
  }
  return { ...result, qualityLabels };
}

export interface HlsLevelController {
  levels: unknown[];
  currentLevel: number;
  nextLevel: number;
  loadLevel: number;
  autoLevelCapping?: number;
  config?: { capLevelToPlayerSize?: boolean };
  media?: HTMLMediaElement | null;
  stopLoad?: () => void;
  loadSource?: (url: string) => void;
  startLoad?: (startPosition?: number) => void;
}

/** Clamp menu level index to manifest level count (YouTube DASH mux exposes one HLS level). */
export function effectiveHlsLevelIndex(hlsIndex: number, levelCount: number): number {
  if (levelCount <= 0) return -1;
  return Math.min(Math.max(0, hlsIndex), levelCount - 1);
}

/**
 * Whether POST /quality + manifest reload is needed.
 * YouTube DASH segment playlists expose one HLS level with height=0 — compare applied tier instead.
 */
/**
 * True when the requested height is already one of the master's variants.
 *
 * The session serves a MULTI-VARIANT master: the small tier (what opens
 * instantly) and the engaged tier, both muxed from the same window bounds.
 * When the requested height is in that list the switch is a local
 * `hls.currentLevel` change - no API round-trip, no re-mux, no stall.
 *
 * This is deliberately separate from `hlsNeedsApiQualitySwitch`, which asks a
 * different question ("is the ACTIVE level the requested height?"). Answering
 * that one with "no" is what used to call POST /quality and reload the source
 * on every fullscreen toggle, which is exactly the stall the dual-tier master
 * exists to remove.
 */
export function hlsLevelExistsForHeight(
  levelHeights: number[],
  playbackHeight: number,
): boolean {
  if (!Number.isFinite(playbackHeight) || playbackHeight <= 0) return false;
  return levelHeights.some((h) => h > 0 && h === playbackHeight);
}

export function hlsNeedsApiQualitySwitch(
  playbackHeight: number,
  appliedHeight: number,
  hlsLevelHeight: number,
  trimTimeline: boolean,
): boolean {
  if (trimTimeline) return playbackHeight !== appliedHeight;
  return !hlsLevelHeight || hlsLevelHeight !== playbackHeight;
}

/** Re-seek on the next frame so MSE fetches the current fragment at the new tier. */
export function resumePreviewAtTime(
  video: HTMLVideoElement,
  time: number,
  wasPaused: boolean,
): void {
  const t = Math.max(0, time);
  const apply = () => {
    const end = video.seekable.length > 0
      ? video.seekable.end(video.seekable.length - 1)
      : Number.POSITIVE_INFINITY;
    const target = Number.isFinite(end) ? Math.min(t, Math.max(0, end - 0.05)) : t;
    if (Math.abs(video.currentTime - target) > 0.02) {
      video.currentTime = target;
    }
    if (!wasPaused) void video.play().catch(() => {});
  };
  requestAnimationFrame(() => requestAnimationFrame(apply));
}

/** Switch HLS quality — reloads the current fragment at the chosen level. */
export function applyHlsQualityLevel(
  hls: HlsLevelController,
  levelIndex: number,
  immediate = false,
): void {
  const idx = effectiveHlsLevelIndex(levelIndex, hls.levels.length);
  if (idx < 0) return;
  if (hls.config) hls.config.capLevelToPlayerSize = false;
  if (typeof hls.autoLevelCapping === 'number') hls.autoLevelCapping = -1;
  if (immediate) {
    hls.currentLevel = idx;
    hls.nextLevel = idx;
    hls.loadLevel = idx;
    const media = hls.media;
    if (media && hls.startLoad) {
      hls.startLoad(Math.max(0, media.currentTime || 0));
    }
    return;
  }
  hls.nextLevel = idx;
}

/**
 * Index of the last preview-panel row whose offset_sec <= currentTime
 * (binary search over the time-ordered offsets array), or -1 when
 * currentTime precedes every row. The 10ms epsilon absorbs jitter from the
 * throttled preview time UI so a row exactly at a seek target stays active.
 */
export function activePanelRowIndex(offsets: readonly number[], currentTime: number): number {
  const t = Number.isFinite(currentTime) ? currentTime : 0;
  let lo = 0;
  let hi = offsets.length - 1;
  let ans = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (offsets[mid] <= t + 0.01) {
      ans = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return ans;
}

void (() => {
  const stub = document.createElement('video');
  Object.defineProperty(stub, 'error', { value: { code: MediaError.MEDIA_ERR_ABORTED } });
  console.assert(isIgnorableProgressivePreviewError(stub), 'abort during load is ignorable');
  console.assert(
    warmYoutubePreviewBatch(['https://www.youtube.com/watch?v=dQw4w9WgXcQ'], 1) === undefined,
    'batch warm is fire-and-forget',
  );
  const cap = 360;
  // Head tier is 480, not 360: the engaged tier (1080) rides the same
  // multi-variant master, so opening at 480 costs one rung of bandwidth and
  // removes the visible step when the preview is enlarged.
  console.assert(
    initialPreviewPreferHeight(false, cap, { youtube: true, variantHeights: [720, 1080] }) ===
      PREVIEW_YOUTUBE_HEAD_HEIGHT,
    'YouTube VOD preview should fast-start at the head tier (480p)',
  );
  console.assert(
    initialPreviewPreferHeight(true, cap, { youtube: true }) === PREVIEW_YOUTUBE_HEAD_HEIGHT,
    'YouTube Shorts preview should fast-start at the head tier (480p)',
  );
  console.assert(
    initialPreviewPreferHeight(true, cap, { variantHeights: [1080] }) === 360,
    'Twitch/Kick clip preview should start at 720p capped to player size',
  );
  console.assert(
    initialPreviewPreferHeight(false, cap, { variantHeights: [1080] }) === 360,
    'Twitch/Kick VOD preview should start at 720p capped to player size',
  );
  console.assert(previewMuxPollMaxMs(0, 900) === 15 * 60 * 1000, 'mux poll capped at 15min');
  console.assert(previewDashMuxPollMaxMs() === 0, 'dash segment mux poll removed');
  console.assert(previewPlaylistPollMaxMs() === 15_000, 'window-HLS playlist poll capped');
  console.assert(
    youtubePreviewMuxPollMaxMs('hls', true) === 8_000,
    'window-HLS waits for chunk seg0',
  );
  console.assert(
    youtubePreviewMuxPollMaxMs('progressive', false) === 15_000,
    'YouTube progressive mux poll capped',
  );
  console.assert(PREVIEW_SEEK_DEBOUNCE_MS === 100, 'seek debounce ms');
  console.assert(
    previewSeekNeedsServerWindow({ length: 1, start: () => 0, end: () => 4398.8 }, 120) === false,
    'a full-file progressive seeks its own byte range natively',
  );
  console.assert(
    previewSeekNeedsServerWindow({ length: 1, start: () => 0, end: () => 60 }, 600) === true,
    'a windowed encode needs the server for a far seek',
  );
  console.assert(
    shouldWaitForPreviewMux({ playlist_ready: true, trim_timeline: true }, 'hls') === true,
    'window-HLS waits for seg0 even when playlist_ready',
  );
  console.assert(
    shouldWaitForPreviewMux({ segment_buffer_ready: true, trim_timeline: true }, 'hls') === false,
    'segment_buffer_ready (seg0) skips mux wait',
  );
  console.assert(
    shouldWaitForPreviewMux({ playlist_ready: false, trim_timeline: true }, 'hls') === true,
    'trim_timeline waits for seg0',
  );
  console.assert(
    shouldWaitForPreviewMux({ playlist_ready: false, trim_timeline: false }, 'hls') === true,
    'window-HLS still waits for playlist/seg0',
  );
  console.assert(
    shouldWaitForPreviewMux({ playlist_ready: false, trim_timeline: false }, 'progressive') === true,
    'full-file mux still waits for progressive',
  );
  console.assert(
    shouldPollPreviewMuxReady(
      { playlist_ready: false, trim_timeline: true, segment_buffer_ready: false },
      'hls',
      '/api/preview/hls/sid/master.m3u8',
    ) === true,
    'window-HLS polls until seg0',
  );
  console.assert(
    shouldPollPreviewMuxReady(
      { playlist_ready: false, trim_timeline: false },
      'hls',
      '/api/preview/session/sid/playlist.m3u8',
    ) === false,
    'attachable CDN HLS URL skips mux poll',
  );
  console.assert(
    shouldPollPreviewMuxReady(
      { playlist_ready: false, trim_timeline: false },
      'progressive',
      '/api/preview/session/sid/file.mp4',
    ) === true,
    'progressive without mux_ready still polls',
  );
  {
    const merged = resolveHlsPreviewLevels(
      [{ height: 720, bitrate: 1_000_000 }],
      { initialHeight: 720, fallbackHeights: [1080, 720, 480] },
    );
    console.assert(
      merged.mapped.some((m) => m.height === 1080),
      'HLS menu merges backend variant_heights (1080p)',
    );
  }
  // prewarmPreviewDashSeek is a no-op now (backend removed per-segment DASH mux).
  prewarmPreviewDashSeek('sid', 12.3, async <T,>() => ({ ok: true } as T));
  {
    const v = document.createElement('video');
    Object.defineProperty(v, 'currentTime', { writable: true, value: 5 });
    const r = clampPreviewTimeToVodTrim(v, 10, 20, false);
    console.assert(r.vodTime === 10 && r.applied, 'window-HLS clamps below trim start');
    Object.defineProperty(v, 'currentTime', { writable: true, value: 25 });
    const r2 = clampPreviewTimeToVodTrim(v, 10, 20, false);
    console.assert(r2.paused && r2.vodTime === 20, 'window-HLS clamps and pauses at trim end');
  }
  console.assert(youtubeExploreSessionStaggerMs(2) === 0, 'explore stagger disabled');
  console.assert(youtubeVideoIdFromUrl('https://youtu.be/dQw4w9WgXcQ') === 'dQw4w9WgXcQ');
  {
    const offs = [0, 5, 10, 10.5, 20];
    console.assert(activePanelRowIndex(offs, -1) === -1, 'panel row index before first row');
    console.assert(activePanelRowIndex(offs, 0) === 0, 'panel row index at first offset');
    console.assert(activePanelRowIndex(offs, 6) === 1, 'panel row index mid-gap');
    console.assert(activePanelRowIndex(offs, 10.5) === 3, 'panel row index at exact offset');
    console.assert(activePanelRowIndex(offs, 999) === 4, 'panel row index after last row');
    console.assert(activePanelRowIndex([], 5) === -1, 'panel row index empty list');
    console.assert(activePanelRowIndex(offs, NaN) === -1, 'panel row index NaN time');
  }
  console.assert(windowHlsVideoTimeSec(868, 823.5) === 44.5, 'vod→chunk-local time');
  {
    // 9 h Kick VOD: 2 422 entries upstream, 5 served from index 289 (12.5 s).
    const win = longVodWindowState({
      startSN: 289,
      totalduration: 62.5,
      fragments: [{ duration: 12.5, start: 0 }, { duration: 12.5, start: 12.5 }],
    });
    console.assert(win !== null && win.startSec === 3612.5, 'window start from media sequence');
    console.assert(win !== null && win.spanSec === 62.5, 'window span from totalduration');
    console.assert(win !== null && win.offsetSec === 3612.5, 'local timeline offsets the window');
    // A reloaded playlist is aligned by media sequence: the same window already
    // occupies its absolute seconds on the element timeline (measured).
    const shifted = longVodWindowState({
      startSN: 289,
      totalduration: 62.5,
      fragments: [{ duration: 12.5, start: 3612.5 }],
    });
    console.assert(shifted !== null && shifted.offsetSec === 0, 'sequence-aligned timeline needs no offset');
    // The server tag is the anchor — never invert MEDIA-SEQUENCE: Kick segments
    // are not uniform, so `seq * 12.5` said 5025.000 while the tag (and the
    // fragments' own PROGRAM-DATE-TIMEs) said 4999.534.
    const taggedWin = longVodWindowState({
      startSN: 402,
      totalduration: 63.083,
      fragments: [{ duration: 12.5, start: 4999.534 }],
      vodripWindowStartSec: 4999.534,
    });
    console.assert(taggedWin !== null && taggedWin.startSec === 4999.534, 'server tag beats the sequence guess');
    console.assert(taggedWin !== null && taggedWin.offsetSec === 0, 'a placed window needs no offset');
    console.assert(
      isLongVodWindowPlaylist(
        { startSN: 0, totalduration: 62.5, fragments: [{ duration: 12.5 }] },
        29_000,
      ) === true,
      'a 62 s playlist inside a 9 h span is a window',
    );
    console.assert(
      isLongVodWindowPlaylist(
        { startSN: 0, totalduration: 86, fragments: [{ duration: 10 }] },
        86,
      ) === false,
      'a whole short VOD is not a window',
    );
    console.assert(
      isLongVodWindowPlaylist(
        { live: true, startSN: 0, totalduration: 62.5, fragments: [{ duration: 10 }] },
        29_000,
      ) === false,
      'a growing archive is never windowed',
    );
    // The TAGGED arm places a window on the recording's timeline; a windowed
    // body WITHOUT the tag must refuse instead of keeping the sequence guess
    // (which is how the old untagged arm landed on another window's media).
    // Control pair: same body, one with the tag in the body, one without.
    {
      const shiftOf = (body: string) => {
        const starts: number[] = [];
        const details = {
          startSN: 402,
          totalduration: 63.083,
          m3u8: body,
          fragments: [{
            duration: 12.5,
            start: 0,
            setStart(v: number) { starts.push(v); },
          }],
        };
        return { anchor: placeWindowOnVodTimeline(details), starts };
      };
      const tagged = shiftOf('#EXTM3U\n#EXT-X-VODRIP-WINDOW-START:4999.534\n');
      console.assert(tagged.anchor === 4999.534, 'body tag anchors the window');
      console.assert(tagged.starts[0] === 4999.534, 'body tag shifts fragment 0 onto the recording');
      const untagged = shiftOf('#EXTM3U\n#EXT-X-TARGETDURATION:13\n');
      console.assert(untagged.anchor === null, 'a windowed body without the tag cannot be placed');
      console.assert(untagged.starts.length === 0, 'a refused window must not shift fragments');
      // `slideLongVodWindowHls` is the only consumer: null ⇒ reject
      // 'long-VOD window served without #EXT-X-VODRIP-WINDOW-START', which the
      // call site turns into `long_vod_window_failed` + a visible error.
    }
    const u = longVodWindowPlaylistUrl(
      '/api/preview/hls/abc123/resource?id=deadbeef&t=1',
      3600,
    );
    console.assert(
      u.startsWith('/api/preview/hls/abc123/resource?id=deadbeef%403600.000'),
      'windowed playlist URL carries the position on the resource id',
    );
  }
  console.assert(isPositionInWindowHlsMux(5, 0, 8) === true, 'in-window seek');
  console.assert(isPositionInWindowHlsMux(20, 0, 8) === false, 'out-of-window seek');
  {
    const u = windowHlsMediaPlaylistUrl('abc123');
    console.assert(
      u.startsWith('/api/preview/hls/abc123/resource?id=window-playlist'),
      'window-HLS media playlist URL points at the window-playlist resource',
    );
    console.assert(
      u.includes('&t='),
      'window-HLS media playlist URL is cache-busted',
    );
    console.assert(
      !u.endsWith('/master.m3u8'),
      'media playlist URL is not the master playlist',
    );
  }
  console.assert(typeof waitForPreviewMuxReady === 'function', 'mux poll helper exported');
  console.assert(VIEWPORT_PREVIEW_QUALITY_DEBOUNCE_MS >= VIEWPORT_PREVIEW_FULLSCREEN_DEBOUNCE_MS);
  console.assert(effectiveHlsLevelIndex(3, 1) === 0, 'single-level manifest clamps menu index');
  console.assert(
    hlsNeedsApiQualitySwitch(720, 720, 0, true) === false,
    'trim timeline: same tier skips API reload',
  );
  console.assert(
    hlsNeedsApiQualitySwitch(720, 0, 0, false) === true,
    'normal HLS: unknown level height needs API',
  );
  {
    // Self-check: in-flight dedup shares one underlying call per key.
    // Pure (fake factory) — a networked check here would fire a real session
    // create on every dev app load.
    const map = new Map<string, Promise<number>>();
    let calls = 0;
    const factory = () => new Promise<number>((resolve) => {
      calls += 1;
      window.setTimeout(() => resolve(calls), 0);
    });
    const p1 = _dedupInflight(map, 'k', factory);
    console.assert(map.has('k'), 'inflight map tracks concurrent call');
    const p2 = _dedupInflight(map, 'k', factory);
    console.assert(p1 === p2, 'concurrent calls share underlying promise');
    void Promise.allSettled([p1, p2]).then(() => {
      console.assert(!map.has('k'), 'inflight cleanup after settlement');
      console.assert(calls === 1, 'factory ran exactly once');
    });
  }
  {
    // Self-check: owner-order warm scope — newest 8 of EACH platform, and a
    // stream published on three platforms warmed exactly once (YouTube wins).
    const mk = (
      platform: string,
      id: string,
      title: string,
      duration: number,
      created_at: string,
    ): WarmPlanRow => ({
      platform,
      id,
      title,
      duration,
      created_at,
      url:
        platform === 'YouTube'
          ? `https://www.youtube.com/watch?v=${id}`
          : platform === 'Twitch'
            ? `https://www.twitch.tv/videos/${id}`
            : `https://kick.com/chan/videos/${id}`,
      content_kind: 'vod',
    });
    const rows: WarmPlanRow[] = [
      // YouTube — 9 rows; y0/y1 also exist on the other platforms.
      mk('YouTube', 'y0', 'Final Boss Marathon', 7200, '2026-11-07T20:00:00Z'),
      mk('YouTube', 'y1', 'Monday Grind', 5400, '2026-11-06T18:00:00Z'),
      mk('YouTube', 'y2', 'Day Two', 4000, '2026-11-05T18:00:00Z'),
      mk('YouTube', 'y3', 'Day Three', 4000, '2026-11-04T18:00:00Z'),
      mk('YouTube', 'y4', 'Day Four', 4000, '2026-11-03T18:00:00Z'),
      mk('YouTube', 'y5', 'Day Five', 4000, '2026-11-02T18:00:00Z'),
      mk('YouTube', 'y6', 'Day Six', 4000, '2026-11-01T18:00:00Z'),
      mk('YouTube', 'y7', 'Day Seven', 4000, '2026-10-31T18:00:00Z'),
      mk('YouTube', 'y8', 'Day Eight', 4000, '2026-10-30T18:00:00Z'), // 9th → dropped
      // Twitch — t0 is the same stream as y0 (60 s duration skew, 90 s start skew).
      mk('Twitch', 't0', 'final boss marathon!', 7260, '2026-11-07T20:01:30Z'),
      mk('Twitch', 't1', 'Twitch Only 1', 3000, '2026-11-04T12:00:00Z'),
      mk('Twitch', 't2', 'Twitch Only 2', 3000, '2026-11-03T12:00:00Z'),
      mk('Twitch', 't3', 'Twitch Only 3', 3000, '2026-11-02T12:00:00Z'),
      mk('Twitch', 't4', 'Twitch Only 4', 3000, '2026-11-01T12:00:00Z'),
      mk('Twitch', 't5', 'Twitch Only 5', 3000, '2026-10-31T12:00:00Z'),
      mk('Twitch', 't6', 'Twitch Only 6', 3000, '2026-10-30T12:00:00Z'),
      mk('Twitch', 't7', 'Twitch Only 7', 3000, '2026-10-29T12:00:00Z'),
      // Kick — k0 is the same stream as y1; k1 exists only on Kick.
      mk('Kick', 'k0', 'Monday Grind', 5430, '2026-11-06T18:02:00Z'),
      mk('Kick', 'k1', 'Kick Only', 3600, '2026-11-05T12:00:00Z'),
    ];
    const plan = planChannelWarmUrls({ vodVideos: rows });
    const youtube = plan.perPlatform.find((p) => p.platform === 'youtube');
    const twitch = plan.perPlatform.find((p) => p.platform === 'twitch');
    const kick = plan.perPlatform.find((p) => p.platform === 'kick');
    console.assert(youtube?.rows.length === 8, 'warm scope: newest 8 YouTube rows');
    console.assert(twitch?.rows.length === 8, 'warm scope: newest 8 Twitch rows');
    console.assert(kick?.rows.length === 2, 'warm scope: newest 8 Kick rows');
    console.assert(
      youtube?.rows[0]?.id === 'y0' && youtube?.rows[7]?.id === 'y7',
      'warm scope: newest-first slice drops the 9th row, not the newest',
    );
    console.assert(plan.deduped === 2, 'warm scope: Kick+Twitch copies collapse onto YouTube');
    console.assert(plan.unsupported === 0, 'warm scope: every row names a warmable platform');
    console.assert(plan.urls.length === 16, 'warm scope: 8 YouTube + 7 Twitch + 1 Kick URL');
    console.assert(
      plan.urls.some((u) => u.includes('kick.com')),
      'warm scope: Kick rides the batch endpoint; the platform gate is the backend',
    );
    console.assert(
      plan.perPlatform[0]?.platform === 'youtube' &&
        plan.perPlatform[1]?.platform === 'twitch',
      'warm scope: dedupe preference is YouTube, then Twitch, then Kick',
    );
    // Duration far outside tolerance is a DIFFERENT stream even with the title.
    const other = planChannelWarmUrls({
      vodVideos: [
        mk('YouTube', 'a0', 'Ranked', 7200, '2026-11-07T20:00:00Z'),
        mk('Twitch', 'a1', 'Ranked', 3600, '2026-11-07T20:00:00Z'),
      ],
    });
    console.assert(other.deduped === 0, 'warm scope: title alone never dedupes');
    // Measured real pair: same 6.4 h stream, YouTube dated 19:21 (its end) and
    // Kick 12:43 (its start), durations 3 s apart.
    const endDated = planChannelWarmUrls({
      vodVideos: [
        mk('YouTube', 'e0', 'Shaco Shaco', 22932, '2026-10-09T19:21:45Z'),
        mk('Kick', 'e1', 'shaco shaco', 22929, '2026-10-09T12:43:23Z'),
      ],
    });
    console.assert(endDated.deduped === 1, 'warm scope: an END-dated archive still dedupes');
  }
})();

/**
 * The ONE session budget every warmer draws from.
 *
 * MEASURED 2026-11-15 (`runs/TC-20261027-preview-3s.md` §83.1): each warm path
 * is bounded on its own — live strip 6, eager rows 3, YouTube VOD 8 — and no path
 * owned their SUM. 6+3+8 = 17 sessions against the backend's soft LRU limit of
 * 12 (`LRU_SIZE_HARD_LIMIT`) and hard cap of 20 (`_MAX_SESSIONS`), and the hard
 * tier evicts regardless of read protection. A tile warmed first is the coldest
 * when the third click lands, which is the owner's report *"if i click to preview
 * 3 videos, maybe the second plays, or the third, not the first"*.
 *
 * This is a *priority* budget, not an additive one: the caller passes the whole
 * ordered candidate list and gets back the members to warm, in order. Cold-start
 * live tiles come first because the strip is the first thing the user sees.
 *
 * The number is deliberately below the soft limit, not at it: the popup itself
 * creates sessions and a session being read is protected for 15 s
 * (`_SESSION_READ_PROTECT_SEC`), so headroom is what keeps "warm" meaning warm
 * instead of "warm until the user opens something".
 */
export const WARM_SESSION_BUDGET = 10;

export type WarmCandidate = { key: string; live: boolean };

/**
 * Pick the sessions worth warming, in priority order, capped at the budget.
 *
 * Live before VOD (the strip is the first surface), then declaration order.
 * A candidate already warm (`isWarm`) is dropped WITHOUT consuming budget — it
 * is already the thing the budget exists to pay for — but its `key` is still
 * reported so the caller can keep its bookkeeping.
 */
export function selectWarmTargets(
  candidates: readonly WarmCandidate[],
  isWarm: (key: string) => boolean = () => false,
  budget: number = WARM_SESSION_BUDGET,
): string[] {
  if (!Number.isFinite(budget) || budget <= 0) return [];
  const seen = new Set<string>();
  const live: string[] = [];
  const rest: string[] = [];
  for (const c of candidates) {
    const key = (c?.key ?? '').trim();
    if (!key || seen.has(key)) continue;
    seen.add(key);
    if (isWarm(key)) continue;
    (c.live ? live : rest).push(key);
  }
  return [...live, ...rest].slice(0, Math.floor(budget));
}
