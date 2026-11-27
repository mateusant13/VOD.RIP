/**
 * LIVE REBUFFER RECOVERY — the playhead is moved FORWARD, on the event hls.js
 * actually reports, instead of waiting for the fatal that only arrives after the
 * library's own recovery ladder has already failed.
 *
 * MEASURED DEFECT this exists for (owner, 2026-11-26): "e a livestream ta
 * buffering. nao é pra existir isso".
 *
 * `BufferController._reportStall()` raises `BUFFER_STALLED_ERROR` **non-fatal,
 * once per stall period**, and only after `detectStallWithCurrentTimeMs` (1 250
 * ms, hls.js 1.6.2 default) says the clock is not moving. The popup's ERROR
 * handler returned early on every non-fatal event (`if (data?.fatal === false)
 * return;`), so on the popup's own live path that signal had NO recovery at all:
 * the only reaction was hls.js's internal nudge ladder (`nudgeOffset 0.1` ×
 * `nudgeMaxRetry 3` = 0.3 s of movement against a 2 s segment) and, once that
 * was spent, the FATAL — whose handler sought to `hls.liveSyncPosition`, i.e.
 * `edge - targetduration` ≈ 6 s **backwards**, onto a part of the timeline
 * hls.js had already given up on. A second fatal within 2 s then called
 * `tryAdvanceEntry()`, which deletes the preview session and rebuilds a player
 * on another entry: the viewer sees a long freeze and then a channel hop.
 *
 * So the mechanism removed here is: react only after the fatal, and recover by
 * seeking BACKWARD into the region that just stalled. The mechanism added is:
 * react on the stall the moment hls.js names it, and land the playhead on the
 * nearest playable position FORWARD of it (a buffered range past a hole, or
 * `LIVE_STALL_RECOVERY_CUSHION_SEC` inside the newest seekable second), which
 * keeps a runway ahead so the next fragment fetch cannot re-stall on an empty
 * buffer.
 *
 * INVARIANTS (deliberate, see the popup's Hls config):
 *  - no `loadSource()`, no `recoverMediaError()`, no new Hls instance: a stall
 *    is a clock/buffer position problem, and every teardown here costs seconds
 *    of black picture;
 *  - no `lowLatencyMode` / parts: this proxy stalls on LL-HLS parts;
 *  - the recovery never INCREASES the delay the governor is holding below the
 *    documented aim window — it lands inside `[LIVE_DELAY_AIM_RESERVE_SEC,
 *    LIVE_DELAY_CEILING_SEC]` seconds from the edge, and the assert below makes
 *    that window a build-time fact rather than a comment.
 */
import { LIVE_DELAY_AIM_RESERVE_SEC, LIVE_DELAY_MAX_LATENCY_SEC } from './livePlayerLevels';
import { LIVE_HLS_LOAD_TARGET_SEC } from './liveHlsConfig';

/**
 * How far INSIDE the newest seekable second a recovery lands, in seconds.
 *
 * SIX seconds is `LIVE_DELAY_AIM_RESERVE_SEC` — the depth the live governor
 * already aims at (`liveDelayAimSec` = `max(5, edgeAge + 6)`) — so a recovery
 * lands exactly where steady state is supposed to sit instead of fighting the
 * next governor tick. It is also the measured reload→append span (2 715-5 421
 * ms on this proxy, see that constant's receipt): landing shallower re-stalls.
 * Landing ON the edge (the old `seekableEnd - 0.1`) is a guaranteed second
 * stall — the platform is mid-publish, so the last tenth of a second is not a
 * playable cushion.
 *
 * The UPPER bound is `LIVE_DELAY_MAX_LATENCY_SEC`, not the 5 s ceiling: the
 * ceiling is a FLOOR of the aim (the aim is `max(ceiling, edgeAge + reserve)`),
 * so once the reserve is 6 the aim legitimately sits above 5 and a window ending
 * at the ceiling would throw at module load. Above `liveMaxLatencyDuration`
 * hls.js would force-seek on its own, so a recovery landing deeper than that is
 * strictly worse than leaving it to the library.
 */
export const LIVE_STALL_RECOVERY_CUSHION_SEC = LIVE_DELAY_AIM_RESERVE_SEC;

/**
 * Minimum spacing between recoveries, so a buffer that keeps reporting stalls
 * cannot turn this into a seek loop (the shape the governor's own seek spacing
 * exists to prevent — see LIVE_DELAY_SEEK_MIN_GAP_MS). One recovery per stall
 * period is what hls.js itself promises; this is the belt for the case where
 * two stall periods overlap a seek.
 */
export const LIVE_STALL_RECOVERY_MIN_GAP_MS = 3_000;

/** A move smaller than this is not worth dropping the buffer for: hls.js's own
 *  nudge (0.1 s steps) is the cheaper tool at that size. */
export const LIVE_STALL_RECOVERY_MIN_GAIN_SEC = 1;
/** A playhead with less forward runway than this is dry: at 0.75x a 0.08 s
 *  lead is one decode frame, so the next `waiting` is seconds away, not
 *  minutes. Measured 2026-11-27 on :7961 at ct 29.98 with buffered 30.07. */
export const LIVE_DRY_FORWARD_MAX_SEC = 0.25;
/** A recovery seek that did NOT end the stall may be retried after this gap,
 *  instead of being locked out until the normal rate limit expires. MEASURED
 *  2026-11-27 on :7897: three `waiting` strikes 2.7 s apart with zero media
 *  fetch each; the first recovery seek spent the 4 s window, so the second
 *  strike had `seeks-in-episode 0` and held the picture for 1 342 ms with the
 *  remedy already computed. The limit must bound how often the playhead moves,
 *  never whether a freeze that outlived the last move is fixed.
 */
export const LIVE_RECOVERY_RETRY_AFTER_FAILED_MS = 1_500;

/** A clock frozen for this long while media is still buffered is STARVED, not
 *  healthy: hls.js has stopped requesting segments (its load frontier sits
 *  behind the playhead) and the element is not decoding what it holds.
 *  MEASURED 2026-11-27 on the guest :7897 verifier: `live#1:hold` froze 7 s
 *  with 34 s buffered and ZERO segment requests, because the popup read the
 *  buffer as proof of playback and returned out of every recovery path. */
export const LIVE_STARVED_MIN_FROZEN_MS = 1_500;
/** Forward runway above this is "data in hand" — the shape that used to be
 *  mistaken for health while the clock was frozen. */
export const LIVE_STARVED_MIN_BUFFER_SEC = 1;

/** Pure starved gate: a frozen clock WITH buffered media is a defect signal,
 *  not an all-clear. `bufferSec` may be null when the element reports nothing;
 *  a dry playhead is the existing freeze watchdog's case, not this one. */
export function liveIsStarvedWithBuffer(opts: {
  bufferSec: number | null;
  frozenMs: number;
}): boolean {
  return typeof opts.bufferSec === 'number'
    && Number.isFinite(opts.bufferSec)
    && opts.bufferSec > LIVE_STARVED_MIN_BUFFER_SEC
    && Number.isFinite(opts.frozenMs)
    && opts.frozenMs >= LIVE_STARVED_MIN_FROZEN_MS;
}

/** Bounded playlist-load retries when the popup has NO media element bound.
 *  Measured 2026-11-27 (live#2): the session existed but the element never
 *  bound, and the first fatal painted the overlay. A bounded re-fetch of the
 *  playlist is the only client action that can recover that attach; an
 *  unbounded one would hammer the origin. */
export const LIVE_NO_MEDIA_MAX_RETRIES = 3;

export function liveNoMediaRetryAllowed(attempt: number): boolean {
  return Number.isFinite(attempt) && attempt >= 0 && attempt < LIVE_NO_MEDIA_MAX_RETRIES;
}

/** May a backward recovery seek run now?
 *
 *  `movedAt`     when the playhead last moved for recovery (0 = never)
 *  `strikeAt`    when the freeze being treated started (null = not frozen yet)
 *  `normalGapMs` the ordinary rate limit between recovery moves
 *
 *  A strike that began AFTER the last move proves that move did not fix it, so
 *  only the shorter retry gap applies. Anything else keeps the full limit.
 */
export function liveRecoveryAllowed(opts: {
  now: number;
  movedAt: number;
  strikeAt: number | null;
  normalGapMs?: number;
  retryGapMs?: number;
}): boolean {
  const normal = Number.isFinite(opts.normalGapMs) ? (opts.normalGapMs as number) : 4_000;
  const retry = Number.isFinite(opts.retryGapMs)
    ? (opts.retryGapMs as number)
    : LIVE_RECOVERY_RETRY_AFTER_FAILED_MS;
  // `movedAt` is 0 until the first move. `performance.now()` counts from
  // navigation start, so a viewer who opens a live tile two seconds in would
  // otherwise have the first recovery refused for the rest of the limit.
  if (!(opts.movedAt > 0)) return true;
  const since = opts.now - opts.movedAt;
  const failedLast = opts.strikeAt != null && opts.strikeAt > opts.movedAt;
  return since >= (failedLast ? Math.min(normal, retry) : normal);
}

/** Do not spend a backward seek unless it restores at least this much runway.
 *  A 0.2 s hop leaves the playhead dry and buys another freeze. */
export const LIVE_BACKWARD_MIN_RUNWAY_SEC = 2;

/** hls.js 1.6.2 `ErrorDetails` values that mean "the playhead is stuck on the
 *  buffer". Strings, not the enum, so this module stays import-free and
 *  testable without the hls.js runtime. */
export const LIVE_STALL_RECOVERY_DETAILS = [
  'bufferStalledError',
  'bufferSeekOverHole',
  'bufferNudgeOnStall',
] as const;

/** `Hls.Events.ERROR` in hls.js 1.6.2. */
export const LIVE_STALL_ERROR_EVENT = 'hlsError';

/** A thousandth of a second of slack between the playhead and a range start:
 *  after a seek `currentTime` lands a hair outside its own range.
 *
 *  THIS IS NOT A MINIMUM GAIN. MEASURED 2026-11-26 (owner's rebuffer ledger):
 *  every stalled playhead sat 0.03-0.05 s BEFORE the newest buffered range
 *  (`ct 24.95 / buffered 25.0->25.1`, `ct 29.13 / buffered 29.17->29.48`,
 *  `ct 33.3 / buffered 33.33->37.5`) — a fragment boundary, not a drained
 *  range. Snapping INTO that range is free (already appended, no fetch) and
 *  must never be refused for being "only 0.04 s": the previous 1 s minimum
 *  gain rejected exactly the move that ends these stalls, so the hole had to
 *  drain into a multi-second freeze first. */
const HOLE_EPS_SEC = 0.001;

// THE CUSHION MUST LIVE INSIDE THE DOCUMENTED WINDOW. Loud at import time: a
// number that drifts out of it either re-stalls (below the aim reserve) or
// re-creates the owner's "seconds behind" complaint (above the library's own
// force-seek threshold). The upper bound is `LIVE_DELAY_MAX_LATENCY_SEC` — see
// LIVE_STALL_RECOVERY_CUSHION_SEC for why the 5 s ceiling cannot be the bound.
if (LIVE_STALL_RECOVERY_CUSHION_SEC < LIVE_DELAY_AIM_RESERVE_SEC
  || LIVE_STALL_RECOVERY_CUSHION_SEC > LIVE_DELAY_MAX_LATENCY_SEC) {
  throw new Error(
    `live stall recovery cushion ${LIVE_STALL_RECOVERY_CUSHION_SEC}s outside the live aim window `
    + `[${LIVE_DELAY_AIM_RESERVE_SEC}, ${LIVE_DELAY_MAX_LATENCY_SEC}]`,
  );
}

export interface LiveRange {
  start: number;
  end: number;
}

/**
 * WHERE A STALLED LIVE PLAYHEAD SHOULD GO — pure, so the decision is testable
 * without a media element.
 *
 * Candidates, in priority order:
 *  1. SNAP (free): a buffered range that starts past the playhead. That media
 *     is already appended, so landing on it costs no fetch and no buffer — a
 *     0.04 s snap into the next fragment is the correct answer to a playhead
 *     parked 0.04 s before it, which is the shape every row of the owner's
 *     ledger has. NO minimum gain applies here: refusing a free snap is what
 *     left the stall to drain into a 4.4 s freeze.
 *  2. BACKWARD (opt-in): when the forward runway is thinner than
 *     `dryForwardSec` and there is no snap, move INTO the buffered media
 *     behind the playhead. This is not a "rewind to catch up" — it is the
 *     only way to restore a decode cushion when the live frontier has
 *     advanced but the fragment in flight was aborted and the playhead is
 *     parked at the buffer end. Measured 2026-11-27: ct 29.98, buffered
 *     [20.1, 30.07], forward 0.08 s, no next range, and 30 s of no progress
 *     while every existing recovery candidate was forward-only.
 *  3. EDGE (`seekableEnd - cushionSec`): the last resort. It is a FORWARD
 *     seek off the end of the buffer, so it discards runway and costs a fetch.
 * `null` means "no move worth making": stay put and let hls.js's own nudge and
 * the next fragment land.
 */
export function liveStallRecoveryTarget(opts: {
  currentTime: number;
  buffered?: readonly LiveRange[] | null;
  seekableEnd?: number | null;
  cushionSec?: number;
  minGainSec?: number;
  dryForwardSec?: number;
  recoverBackwardWhenDry?: boolean;
  backwardRunwaySec?: number;
}): number | null {
  const ct = opts.currentTime;
  if (!Number.isFinite(ct) || ct < 0) return null;
  const cushion = Number.isFinite(opts.cushionSec)
    ? (opts.cushionSec as number)
    : LIVE_STALL_RECOVERY_CUSHION_SEC;
  const minGain = Number.isFinite(opts.minGainSec)
    ? (opts.minGainSec as number)
    : LIVE_STALL_RECOVERY_MIN_GAIN_SEC;
  const end = opts.seekableEnd;
  let best: number | null = null;
  const take = (pos: number) => {
    if (!Number.isFinite(pos)) return;
    if (best === null || pos < best) best = pos;
  };
  // 1. FREE SNAPS — any buffered range starting past the playhead.
  for (const r of opts.buffered ?? []) {
    if (!Number.isFinite(r.start) || !Number.isFinite(r.end) || r.end <= r.start) continue;
    if (r.start > ct + HOLE_EPS_SEC) take(r.start);
  }
  // 2. BACKWARD — opt-in, LAST RESORT, and only when no free forward snap
  //    exists and the forward runway is dry. Land below hls.js's
  //    `liveSyncPosition` (edge - liveSyncDuration): with the playhead parked
  //    PAST that load frontier hls.js refuses to fetch another fragment, so a
  //    rewind that stops short of it leaves the player deadlocked. MEASURED
  //    2026-11-27: ct 30.00, buffered [28.07, 30.07], edge 30.08, no request
  //    after the last fragment, 30 s of frozen clock.
  if (opts.recoverBackwardWhenDry && best === null) {
    const dry = Number.isFinite(opts.dryForwardSec)
      ? (opts.dryForwardSec as number)
      : LIVE_DRY_FORWARD_MAX_SEC;
    const runway = Number.isFinite(opts.backwardRunwaySec)
      ? (opts.backwardRunwaySec as number)
      : LIVE_BACKWARD_MIN_RUNWAY_SEC;
    let forward = 0;
    for (const r of opts.buffered ?? []) {
      if (!Number.isFinite(r.start) || !Number.isFinite(r.end) || r.end <= r.start) continue;
      if (ct >= r.start - HOLE_EPS_SEC && ct <= r.end + HOLE_EPS_SEC) {
        forward = Math.max(forward, r.end - ct);
      }
    }
    if (forward <= dry) {
      const loadFrontier = typeof end === 'number' && Number.isFinite(end)
        ? end - LIVE_HLS_LOAD_TARGET_SEC - 0.5
        : Number.POSITIVE_INFINITY;
      for (const r of opts.buffered ?? []) {
        if (!Number.isFinite(r.start) || !Number.isFinite(r.end) || r.end <= r.start) continue;
        // A range shorter than the runway cannot give a usable cushion.
        if (r.end - r.start < runway) continue;
        const wanted = Math.min(loadFrontier, r.end - runway, ct - 0.25);
        const target = Math.max(r.start, wanted);
        if (target < ct - HOLE_EPS_SEC) take(target);
      }
    }
  }
  // 3. THE EDGE — only when it is a real move, not a sideways hop. Forward
  //    only, so it can never win over a backward recovery inside the buffer.
  if (typeof end === 'number' && Number.isFinite(end)) {
    const edgeTarget = Math.max(0, end - cushion);
    if (edgeTarget - ct >= minGain) take(edgeTarget);
  }
  return best;
}

/** What a media element must offer for a recovery; `HTMLVideoElement` satisfies
 *  it. Kept structural so the arm can drive a plain object. */
export interface LiveStallMedia {
  currentTime: number;
  paused: boolean;
  readonly seekable: { readonly length: number; end(index: number): number } | null;
  readonly buffered: { readonly length: number; start(index: number): number; end(index: number): number } | null;
  play(): Promise<void> | void;
}

/** The slice of hls.js this module needs. */
export interface LiveStallEmitter {
  on(event: string, listener: (event: string, data: LiveStallErrorData) => void): void;
  off(event: string, listener: (event: string, data: LiveStallErrorData) => void): void;
}

export interface LiveStallErrorData {
  fatal?: boolean;
  details?: string;
}

/** One recovery, handed to the caller for logging/observability. */
export interface LiveStallRecovery {
  detail: string;
  fatal: boolean;
  fromSec: number;
  toSec: number;
  gainedSec: number;
}

/** The registered recovery. `recover` is public because the FATAL escalation
 *  path (hls.js gave up after its own nudge ladder) must land on the SAME
 *  forward target, not seek backwards into the region that stalled. */
export interface LiveStallRecoveryHandle {
  /** Attempt one recovery now; true when the playhead actually moved. */
  recover(detail: string, fatal?: boolean): boolean;
  detach(): void;
}

export interface LiveStallRecoveryDeps {
  getMedia: () => LiveStallMedia | null;
  /** Clock, injectable for tests. */
  now?: () => number;
  cushionSec?: number;
  minGapMs?: number;
  minGainSec?: number;
  /** A user pause is not a stall (the popup owns that state). */
  isUserPaused?: () => boolean;
  onRecovered?: (info: LiveStallRecovery) => void;
}

/**
 * Register the recovery on a live hls.js instance. Returns the detach.
 *
 * Recovery fires on the NON-fatal stall signal too: that is the whole point —
 * waiting for `fatal === true` means waiting for hls.js to give up, which is
 * several seconds of frozen picture (and, in this popup, a session hop).
 */
export function attachLiveStallRecovery(
  hls: LiveStallEmitter,
  deps: LiveStallRecoveryDeps,
): LiveStallRecoveryHandle {
  const now = deps.now ?? (() => Date.now());
  const minGap = Number.isFinite(deps.minGapMs)
    ? (deps.minGapMs as number)
    : LIVE_STALL_RECOVERY_MIN_GAP_MS;
  let lastRecoveryAt = Number.NEGATIVE_INFINITY;

  const recover = (detail: string, fatal = false): boolean => {
    const media = deps.getMedia();
    if (!media) return false;
    // A user pause is not a stall: never move the clock under a frozen picture.
    if (media.paused && deps.isUserPaused?.()) return false;
    const at = now();
    if (at - lastRecoveryAt < minGap) return false;
    let seekableEnd: number | null = null;
    try {
      const s = media.seekable;
      seekableEnd = s && s.length ? s.end(s.length - 1) : null;
    } catch {
      seekableEnd = null;
    }
    const buffered: LiveRange[] = [];
    try {
      const b = media.buffered;
      if (b) for (let i = 0; i < b.length; i += 1) buffered.push({ start: b.start(i), end: b.end(i) });
    } catch {
      /* a detached element reports nothing — the edge candidate still applies */
    }
    const target = liveStallRecoveryTarget({
      currentTime: media.currentTime,
      buffered,
      seekableEnd,
      cushionSec: deps.cushionSec,
      minGainSec: deps.minGainSec,
    });
    if (target == null) return false;
    const fromSec = media.currentTime;
    lastRecoveryAt = at;
    media.currentTime = target;
    // A seek on a live element can leave it paused (autoplay promise aborted by
    // the seek); the recovery is only done when the clock is allowed to move.
    try {
      const p = media.play();
      if (p && typeof (p as Promise<void>).catch === 'function') (p as Promise<void>).catch(() => {});
    } catch {
      /* play() on a detached element throws synchronously */
    }
    deps.onRecovered?.({
      detail,
      fatal,
      fromSec,
      toSec: target,
      gainedSec: target - fromSec,
    });
    return true;
  };

  const onError = (_event: string, data: LiveStallErrorData) => {
    const detail = data?.details;
    if (!detail || !(LIVE_STALL_RECOVERY_DETAILS as readonly string[]).includes(detail)) return;
    recover(detail, data?.fatal === true);
  };

  hls.on(LIVE_STALL_ERROR_EVENT, onError);
  return {
    recover,
    detach: () => hls.off(LIVE_STALL_ERROR_EVENT, onError),
  };
}
