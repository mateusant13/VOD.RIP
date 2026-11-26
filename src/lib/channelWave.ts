/**
 * The background channel wave: ~117 `/api/channel/videos` calls that fill the
 * saved-channel grid once per page load. It is useful and it is never the thing
 * the owner is waiting on, so it runs behind ONE scheduler that has a rate, a
 * width, and a single pause switch.
 *
 * WHY A SCHEDULER AND NOT A `Promise.all` WITH A COUNTER (measured 2026-11-26):
 * a live click measured 26 481 ms to the first painted frame while the app put
 * **118 `/api/channel/videos` requests in one minute** on the wire. One socket
 * carried 38 serialized requests in 17 s, 14 of them channel fetches, and the
 * request that should have fetched the first media playlist sat behind six of
 * them. Statistics over the session: slow arms (>3 s, n=5) averaged 9.4 channel
 * fetches in the 20 s around the open; fast arms (<=3 s, n=33) averaged 0.6.
 *
 * A concurrency cap alone does NOT bound a rate: two lanes against a cached
 * answer still issue two requests per round trip, and the measured burst was
 * 118/min at two lanes. So the wave carries two declared limits:
 *   - `CHANNEL_WAVE_MIN_START_INTERVAL_MS` - between ANY two starts (the actual
 *     per-minute ceiling: 60 000 / 750 = 80 requests/min, vs the measured 118);
 *   - `CHANNEL_WAVE_PER_CHANNEL_INTERVAL_MS` - between two starts of the SAME
 *     channel, so its vods/clips/streams are three extractions spread over time
 *     instead of one burst that holds three sockets at once.
 *
 * Ordering is preserved exactly: the queue is FIFO and the head task is the one
 * dispatched, so the caller's priority (never-loaded channels first) survives.
 * Nothing is ever dropped: `pause()` stops starts, in-flight work is aborted to
 * free sockets, and an aborted task goes back to the HEAD of the queue, so the
 * wave always completes after the pause (the owner's rule: optimize, never stop).
 */
import { previewPriorityActive } from './backgroundBudget';

/** The measurement seam lives on `window`, so it is read through one binding. */
const w = window as unknown as { __VODRIP_BG_LIMITS__?: { waveYield?: unknown } };

/** Width of the wave: concurrent `/api/channel/*` requests (one unit = request). */
export const CHANNEL_WAVE_MAX_IN_FLIGHT = 2;
/** Minimum gap between two wave starts, ANY channel (unit: ms). 750 = 80/min. */
export const CHANNEL_WAVE_MIN_START_INTERVAL_MS = 750;
/** Minimum gap between two starts of the SAME channel (unit: ms). */
export const CHANNEL_WAVE_PER_CHANNEL_INTERVAL_MS = 500;
/** How often a held wave re-reads its hold predicate (unit: ms). A re-check,
 *  not a release deadline: the preview's own lifecycle decides when the hold
 *  ends (first painted frame, or its failure). */
export const CHANNEL_WAVE_HOLD_RECHECK_MS = 250;
/**
 * The gesture window: how long a `pointerdown` may hold the wave before any
 * preview session exists. A click (or Enter) starts its create in the same
 * task, so this only covers a pointer that never became a click. The REAL open
 * lifetime after that is `previewPriorityActive()` (create -> first frame or
 * failure) plus an opening live popup (mount -> its own first frame).
 */
export const CHANNEL_WAVE_INTENT_HOLD_MS = 1_500;

export interface ChannelWaveTask {
  /** The channel this task refreshes; the per-channel pace keys on it. */
  channelId: string;
  /** Runs one request. The signal aborts when the wave is paused. */
  run: (signal: AbortSignal) => Promise<unknown>;
}

export interface ChannelWaveOptions {
  maxInFlight?: number;
  minStartIntervalMs?: number;
  perChannelIntervalMs?: number;
  /**
   * True while the owner is waiting on the origin (a preview is opening). Read
   * before every dispatch; while true no new request starts, in-flight ones are
   * aborted to free their sockets, and the wave polls this predicate at
   * `CHANNEL_WAVE_HOLD_RECHECK_MS`.
   */
  held?: () => boolean;
  /** Errors from tasks; an AbortError is expected and never reported. */
  onError?: (err: unknown) => void;
  /** Injected clock for the scheduler's own time-based tests. */
  clock?: { now: () => number; set: (fn: () => void, ms: number) => number; clear: (id: number) => void };
}

export interface ChannelWaveHandle {
  /** Queue tasks (appends, preserving order) and start dispatching. */
  start(tasks: ChannelWaveTask[], maxInFlight?: number): void;
  /** Stop starting requests; in-flight ones are left alone. One unit. */
  pause(): void;
  /** Resume a paused wave. One unit. */
  resume(): void;
  /** Abort every in-flight request (frees sockets); the tasks are requeued. */
  abortInFlight(): void;
  /** Drop the queue and stop for good. */
  stop(): void;
  pending(): number;
  inFlight(): number;
  dispatched(): number;
  isPaused(): boolean;
}

export function createChannelWave(opts: ChannelWaveOptions = {}): ChannelWaveHandle {
  const defaultMaxInFlight = Math.max(1, Math.floor(opts.maxInFlight ?? CHANNEL_WAVE_MAX_IN_FLIGHT));
  const minStartIntervalMs = Math.max(0, opts.minStartIntervalMs ?? CHANNEL_WAVE_MIN_START_INTERVAL_MS);
  const perChannelIntervalMs = Math.max(0, opts.perChannelIntervalMs ?? CHANNEL_WAVE_PER_CHANNEL_INTERVAL_MS);
  const held = opts.held ?? (() => false);

  let maxInFlight = defaultMaxInFlight;
  let queue: ChannelWaveTask[] = [];
  let inFlight = 0;
  let dispatched = 0;
  let paused = false;
  let stopped = false;
  let timer: number | null = null;
  let lastStartAt = Number.NEGATIVE_INFINITY;
  const lastStartByChannel = new Map<string, number>();
  let controller = new AbortController();

  // The clock is injected because this scheduler's whole contract is time.
  // Production uses the real timers; the vitest arm drives the SAME pump with
  // fake ones, so "no dispatch in 5 s" is a real measurement of the scheduler
  // and not a stub of it.
  const clock = opts.clock ?? { now: () => Date.now(), set: window.setTimeout.bind(window), clear: window.clearTimeout.bind(window) };

  const clearTimer = () => {
    if (timer != null) {
      clock.clear(timer);
      timer = null;
    }
  };

  const arm = (ms: number) => {
    clearTimer();
    timer = clock.set(() => {
      timer = null;
      pump();
    }, Math.max(0, Math.ceil(ms)));
  };

  function pump(): void {
    clearTimer();
    if (stopped || queue.length === 0) return;
    if (paused) return;
    if (held()) {
      // A hold is not a queue: the sockets the wave already owns go back now,
      // and every aborted task returns to the queue (see the catch below), so
      // the wave resumes exactly where it stopped.
      if (inFlight > 0) {
        controller.abort();
        controller = new AbortController();
      }
      arm(CHANNEL_WAVE_HOLD_RECHECK_MS);
      return;
    }
    while (queue.length > 0 && inFlight < maxInFlight) {
      const now = clock.now();
      const sinceAnyStart = now - lastStartAt;
      if (sinceAnyStart < minStartIntervalMs) {
        arm(minStartIntervalMs - sinceAnyStart);
        return;
      }
      const task = queue[0];
      const sinceChannelStart = now - (lastStartByChannel.get(task.channelId) ?? Number.NEGATIVE_INFINITY);
      if (sinceChannelStart < perChannelIntervalMs) {
        arm(perChannelIntervalMs - sinceChannelStart);
        return;
      }
      queue.shift();
      lastStartAt = now;
      lastStartByChannel.set(task.channelId, now);
      inFlight += 1;
      dispatched += 1;
      const signal = controller.signal;
      void Promise.resolve()
        .then(() => task.run(signal))
        .catch((err: unknown) => {
          // `instanceof Error` IS NOT ENOUGH: a fetch aborted through
          // `AbortController` rejects with a `DOMException('…','AbortError')`,
          // which is not an Error subclass in any engine, so the guard below
          // used to fall through to `onError` and the task was DROPPED — the
          // exact loss this requeue exists to prevent (measured 2026-11-26
          // with a probe: after `abortInFlight()`, `pending=0 inFlight=0` and
          // the task never ran again). The signal's own state is the ground
          // truth, with the name as the fallback for a task that rejects with a
          // hand-built error.
          const aborted =
            signal.aborted ||
            (typeof err === 'object' &&
              err !== null &&
              'name' in err &&
              err.name === 'AbortError');
          if (aborted) {
            // A paused wave gives the sockets back; the request is not done, so
            // the task returns to the queue (head, to keep the caller's order)
            // instead of being lost with the aborted fetch.
            if (!stopped) queue.unshift(task);
            return;
          }
          opts.onError?.(err);
        })
        .finally(() => {
          inFlight -= 1;
          pump();
        });
    }
  }

  return {
    start(tasks, limit) {
      if (stopped) return;
      // The caller's ceiling wins - including the `__VODRIP_BG_LIMITS__.sync`
      // A/B seam, which would otherwise be silently clamped back to 2.
      if (limit != null && Number.isFinite(limit) && limit > 0) {
        maxInFlight = Math.max(1, Math.floor(limit));
      }
      queue = queue.concat(tasks);
      pump();
    },
    pause() {
      if (paused || stopped) return;
      paused = true;
      clearTimer();
    },
    resume() {
      if (!paused || stopped) return;
      paused = false;
      pump();
    },
    abortInFlight() {
      if (stopped) return;
      controller.abort();
      // A fresh controller for the next dispatch: an aborted signal cannot be
      // reused, and the resumed tasks must not inherit the dead one.
      controller = new AbortController();
    },
    stop() {
      stopped = true;
      queue = [];
      clearTimer();
      controller.abort();
    },
    pending: () => queue.length,
    inFlight: () => inFlight,
    dispatched: () => dispatched,
    isPaused: () => paused,
  };
}

/**
 * The wave's hold predicate, as the APP writes it: the owner is waiting on the
 * origin while a preview session is opening (create -> first painted frame or
 * its failure), which `previewPriorityActive()` already tracks. Live opens
 * claim the same state from their click (`openLivePreview`), so no second
 * timer or popup counter can disagree with the player.
 *
 * `__VODRIP_BG_LIMITS__ = { waveYield: false }` is the measurement control arm:
 * it must behave exactly like the pre-fix build, so the hold disappears.
 */
export function waveYieldEnabled(): boolean {
  return !w.__VODRIP_BG_LIMITS__ || w.__VODRIP_BG_LIMITS__.waveYield !== false;
}

export function holdingForPreview(intentUntil: number): boolean {
  if (!waveYieldEnabled()) return false;
  return previewPriorityActive() || Date.now() < intentUntil;
}
