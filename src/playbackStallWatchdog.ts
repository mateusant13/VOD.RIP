/**
 * Mid-playback stall recovery.
 *
 * MEASURED DEFECT this exists for (2026-11-05): the 20 s live hold arm froze in
 * 4 of 6 gate runs — `clock still for 7-13 s` — while the server log showed
 * playlists refreshing on schedule and the page made only 12 media requests in
 * the whole run. The app had no watchdog for that shape: `attachPreviewBuffering-
 * Listeners` paints a spinner when the element fires `waiting`, and nothing ever
 * ends the wait. A preview that opens fast and then hangs is a failed preview,
 * and `hls.js` fires no fatal error for it, so the fatal path never runs.
 *
 * The policy is deliberately two-strikes and clock-only: a stall is "currentTime
 * has not advanced while the element says it is playing". Two independent
 * observations are required because `readyState`/buffered lie in both directions
 * (a live edge that is legitimately behind looks buffered; a stuck decoder looks
 * ready).
 *
 * Kept pure and clock-injected so the decision table is testable without a
 * browser — the reason this file exists at all rather than an inline interval.
 */

export type StallAction = 'none' | 'reload' | 'give_up';

export interface StallWatchdogOptions {
  /** Monotonic clock in ms. */
  now: () => number;
  /** The element's currentTime in seconds. */
  getCurrentTime: () => number;
  /** True when the element is paused (a paused player is not stalled). */
  isPaused: () => boolean;
  /** Silence before the first strike (one source reload). Default 8 s. */
  firstWindowMs?: number;
  /** Silence after the reload before giving up. Default 8 s. */
  secondWindowMs?: number;
  /** A sample counts as progress above this delta, in seconds. Default 0.05. */
  progressEpsilonSec?: number;
}

export interface StallWatchdog {
  /** Call about once a second. Returns what the caller should do now. */
  sample: () => StallAction;
  /** Forget the current silence (called on play, seek, source change). */
  reset: () => void;
  /** 0 = healthy, 1 = one reload spent, 2 = gave up. */
  strikes: () => number;
}

export function createPlaybackStallWatchdog(opts: StallWatchdogOptions): StallWatchdog {
  const firstWindowMs = opts.firstWindowMs ?? 8_000;
  const secondWindowMs = opts.secondWindowMs ?? 8_000;
  const eps = opts.progressEpsilonSec ?? 0.05;

  let lastCt = Number.NaN;
  let lastAdvanceAt = 0;
  let strikes = 0;
  let armedAt: number | null = null;

  const reset = () => {
    lastCt = Number.NaN;
    lastAdvanceAt = 0;
    strikes = 0;
    armedAt = null;
  };

  const sample = (): StallAction => {
    const t = opts.now();
    const ct = opts.getCurrentTime();
    if (opts.isPaused()) {
      // A pause is not silence: restart the clock so resuming does not inherit
      // the paused time as a strike.
      lastCt = ct;
      lastAdvanceAt = t;
      return 'none';
    }
    if (Number.isNaN(lastCt) || Math.abs(ct - lastCt) > eps || ct < lastCt) {
      // Progress, or a backwards jump (seek/reload): not a stall.
      lastCt = ct;
      lastAdvanceAt = t;
      return 'none';
    }
    lastCt = ct;
    if (lastAdvanceAt === 0) {
      lastAdvanceAt = t;
      return 'none';
    }
    const silentFor = t - lastAdvanceAt;
    if (strikes === 0 && silentFor >= firstWindowMs) {
      strikes = 1;
      armedAt = t;
      return 'reload';
    }
    if (strikes === 1 && armedAt !== null && t - armedAt >= secondWindowMs && silentFor >= firstWindowMs) {
      strikes = 2;
      return 'give_up';
    }
    return 'none';
  };

  return { sample, reset, strikes: () => strikes };
}
