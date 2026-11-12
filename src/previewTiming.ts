import { apiPost } from './hooks/useApiClient';
import { createConcurrencyLane, type ConcurrencyLane } from './lib/backgroundBudget';
import { dumpDiag, resetDiag } from './previewDiag';

export type PreviewTimingSurface = 'main' | 'explore';

type TimingPayload = {
  platform: string;
  surface: PreviewTimingSurface;
  event: string;
  session_id?: string;
  open_ms?: number;
  seek_ms?: number;
  detail?: string;
};

/**
 * Telemetry is emitted through a lane of ceiling 1, NOT fire-and-forget.
 *
 * "Fire-and-forget" was the intent, and it was wrong in the way that matters.
 * Each POST is a real fetch, and a browser allows ~6 connections per origin.
 * Emitting telemetry on the click path spent those sockets on the measurement.
 *
 * Measured 2026-10-15 (tmp/ab_phases.txt, 6 reps, click -> playable): the
 * slowest single request in the click path was POST /api/preview/timing in 3 of
 * 6 reps - 4070 ms, 4093 ms and 2501 ms - beside the hls manifest it was
 * competing with for a socket. The request that exists to report the latency
 * was itself a leading contributor to it.
 *
 * A lane of ceiling 1 keeps the telemetry (these numbers are how the latency
 * was found in the first place) while making it structurally impossible for it
 * to contend with the preview. Absent telemetry is a diagnostic gap; telemetry
 * that slows what it measures is a thermometer that cools the room.
 *
 * Injectable so the module own tests stay synchronous: they assert what a
 * click emitted, in the same tick, and install an immediate lane.
 */
/**
 * Telemetry: ONE coalesced POST per flush, through a FIFO lane.
 *
 * Measured 2026-10-15, three generations of the same defect:
 *
 *  gen 1 - emitTiming called apiPost directly ("fire-and-forget"). The
 *    slowest request in the click path was POST /api/preview/timing in 3 of 6
 *    reps (4070 / 4093 / 2501 ms), sitting on a socket the hls manifest
 *    needed. A browser allows ~6 connections per origin, so a best-effort
 *    log line was competing with playback.
 *
 *  gen 2 - the same POSTs routed through a lane of ceiling 1. The requests
 *    stopped contending (gone from the slowest list) but the VOLUME was still
 *    there: 26 posts in 6 reps, 4-6 per click, 3.1-8.0 s of total duration.
 *    A queue that serialises the problem is not a fix for it.
 *
 *  gen 3 (this) - buffer the events and flush ONE POST. markOpen, mark,
 *    markFirstPlayable, markFailed, markSeekStart and markSeekPlayable all
 *    append to one array; a microtask flush sends them together. The backend
 *    already accepts a single event, and the log keeps every field because
 *    the payload carries the events array.
 *
 * A click that produces six log lines now spends one socket once.
 */
let _timingLane: ConcurrencyLane = createConcurrencyLane(1);
let _pending: TimingPayload[] = [];
let _flushScheduled = false;

export function __setTimingLaneForTests(lane: ConcurrencyLane): void {
  _timingLane = lane;
}

/** Drop anything buffered (tests call this to isolate a case). */
/** Tests await this so a coalesced flush has actually been sent. */
export async function __flushTimingForTests(): Promise<void> {
  _flushScheduled = false;
  const batch = _pending;
  _pending = [];
  if (!batch.length) return;
  await _timingLane.run(() => apiPost<{ ok: boolean; accepted?: number }>(
    '/api/preview/timing',
    batch.length === 1 ? batch[0] : { events: batch },
  ));
}

export function __resetTimingBufferForTests(): void {
  _pending = [];
  _flushScheduled = false;
}

/** Coalescing window for the beacon. */
export const TIMING_FLUSH_MS = 300;

/**
 * How long an open may be re-run and still count as the SAME open.
 *
 * The popup's create effect re-runs on a retry tick seconds after the click, so
 * a retry has to reuse the original clock. A click ten minutes later on the same
 * URL is a NEW open, and reusing the old tracker makes the log report the old
 * clock against the new click — measured 2026-11-12, `open_ms=24 283` and
 * `open_ms=30 398` printed for clicks two seconds old. The guard's own deadline
 * is the natural ceiling: past it, nothing about this open is still running.
 */
const RETRY_REUSE_MAX_MS = 70_000;

/**
 * A seek counts as landed when a PRESENTED frame's own media time is this close
 * to the requested position. Half a second is below one HLS segment and above
 * the keyframe rounding Twitch/Kick segments carry.
 */
const SEEK_FRAME_TOLERANCE_SEC = 0.5;

function flushTiming(): void {
  _flushScheduled = false;
  const batch = _pending;
  _pending = [];
  if (!batch.length) return;
  void _timingLane.run(() => apiPost<{ ok: boolean; accepted?: number }>(
    '/api/preview/timing',
    batch.length === 1 ? batch[0] : { events: batch },
  )).catch(() => {});
}

function emitTiming(payload: TimingPayload): void {
  _pending.push(payload);
  if (_flushScheduled) return;
  _flushScheduled = true;
  // NOT a microtask. Measured 2026-10-30 with an in-flight counter on the click:
  // the marks for ONE preview open were landing as several `preview/timing`
  // POSTs, and at click+234 ms the browser held 7 requests to this origin of
  // Chrome's ~6-connection budget (`settings`, two `preview/warm/vod`,
  // `preview/timing`, the session POST, the instant clip's media). The click's
  // own requests queue behind telemetry it does not need.
  // A 300 ms window folds the whole open into one POST, off the click path.
  if (typeof window === 'undefined') return;
  window.setTimeout(() => {
    if (_pending.length) flushTiming();
  }, TIMING_FLUSH_MS);
}

// A closed tab must not swallow the last window.
if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', () => {
    if (_pending.length) flushTiming();
  });
}

/**
 * A channel-row VOD warm that found nothing to warm (§58.3).
 *
 * The expand gesture fires, no warm goes out, and the only evidence used to be
 * `session_created` coming back at 313-328 ms instead of ~200 ms — a number that
 * could equally mean "the warm was slow". Reported through the same coalesced
 * lane as every other milestone, so it costs no socket of its own, and the
 * backend counts it into `/api/health` (`vod_warm_misses`) so the rate is
 * readable on demand instead of living in a console log.
 */
export function noteChannelRowVodWarmMiss(channelId: string, vodCount: number): void {
  emitTiming({
    platform: 'twitch',
    surface: 'main',
    event: 'vod_warm_miss',
    detail: `channel=${channelId || '?'} vod_videos=${vodCount}`,
  });
}

/** Gesture start (pointerdown/click) captured before React mount so the
 *  click→markOpen gap (main-thread stalls, re-render storms) is measurable. */
let _gestureStartMs = 0;

export function notePreviewGesture(): void {
  _gestureStartMs = performance.now();
}

/** Per-preview timing tracker (main panel or channel explore popup). */
export class PreviewTiming {
  private tOpen = 0;
  private tSeek = 0;
  private sessionId = '';
  private firstPlayableSent = false;
  private clickToOpenMs = -1;
  /** Key of the open this tracker is measuring (see isRetryOf). */
  private openedKey = '';
  /** This open already reached a terminal event (played, or failed). */
  private terminal = false;

  constructor(
    private readonly platform: string,
    private readonly surface: PreviewTimingSurface,
  ) {}

  markOpen(detail?: string): void {
    this.tOpen = performance.now();
    this.tSeek = 0;
    this.firstPlayableSent = false;
    // One trace per open: a failure must not carry the previous click's events.
    resetDiag();
    // Consume the gesture timestamp — only trust it when it's fresh (<15s).
    const gap = _gestureStartMs > 0 ? this.tOpen - _gestureStartMs : -1;
    this.clickToOpenMs = gap >= 0 && gap < 15_000 ? gap : -1;
    _gestureStartMs = 0;
    this.openedKey = detail ?? '';
    emitTiming({
      platform: this.platform,
      surface: this.surface,
      event: 'preview_open',
      open_ms: 0,
      detail:
        `${detail ?? ''} click→open=` +
        (this.clickToOpenMs >= 0 ? `${this.clickToOpenMs.toFixed(0)}ms` : 'unknown'),
    });
  }

  /**
   * Is this the SAME open we already measured, re-running?
   *
   * The popup's open effect depends on sessionRetryTick, so a retry re-runs it.
   * Calling markOpen again there was wrong twice over: the gesture had already
   * been consumed, so it reported click→open=-1, and it RESTARTED the clock, so
   * a retried open looked faster than the click the user actually made — the
   * metric improving as the experience got worse. A retry keeps the original
   * origin and is recorded as its own event.
   *
   * RECENCY IS PART OF THE QUESTION. A retry is the app re-running its own open
   * seconds later; it is never a fresh click minutes later on the same URL. The
   * first version compared the key alone, so re-clicking a clip whose preview
   * had already been measured reused the OLD tracker and reported its clock:
   * measured 2026-11-12, `session_ready open_ms=24 283` and `open_ms=30 398`
   * were printed against clicks that were 2 s old, which is the number a reader
   * would then chase. A terminal event also ends the question: once this open
   * played or failed, the next open is a new one.
   */
  isRetryOf(detail?: string): boolean {
    if (this.tOpen <= 0) return false;
    if (this.openedKey !== (detail ?? '')) return false;
    if (this.firstPlayableSent) return false;
    if (this.terminal) return false;
    return performance.now() - this.tOpen <= RETRY_REUSE_MAX_MS;
  }

  setSessionId(sessionId: string): void {
    this.sessionId = sessionId;
  }

  private openMs(): number {
    return this.tOpen > 0 ? performance.now() - this.tOpen : 0;
  }

  mark(event: string, detail?: string): void {
    emitTiming({
      platform: this.platform,
      surface: this.surface,
      event,
      session_id: this.sessionId || undefined,
      open_ms: this.openMs(),
      detail,
    });
  }

  markFirstPlayable(detail?: string): void {
    if (this.firstPlayableSent) return;
    this.firstPlayableSent = true;
    this.terminal = true;
    const ms = this.openMs();
    emitTiming({
      platform: this.platform,
      surface: this.surface,
      event: 'first_playable',
      session_id: this.sessionId || undefined,
      open_ms: ms,
      // A green `first_playable` that took 4 000 ms IS the buffering complaint
      // in numbers, and the trace is the only record of where the wait went.
      // Same ring the failure path serialises (previewDiag); empty stays
      // visible as EMPTY rather than reading as "nothing happened".
      detail: `${detail ?? `open→playable=${ms.toFixed(0)}ms`} trace=${dumpDiag(24) || 'EMPTY'}`,
    });
    // Full-path summary: the one line that accounts for the whole click.
    //
    // When no gesture was captured, clickToOpenMs is -1 and this used to report
    // `click→playable = open→playable` — a number wearing the name of a segment
    // it did not contain. On the explore surface that was EVERY click (the
    // popup never called notePreviewGesture), so the log read green while the
    // user waited ~26 s. An unmeasurable segment is now reported as unknown and
    // never silently substituted.
    const measured = this.clickToOpenMs >= 0;
    const total = measured ? this.clickToOpenMs + ms : -1;
    emitTiming({
      platform: this.platform,
      surface: this.surface,
      event: 'full_path',
      session_id: this.sessionId || undefined,
      open_ms: measured ? total : ms,
      detail: measured
        ? `click→open=${this.clickToOpenMs.toFixed(0)} open→playable=${ms.toFixed(0)} ` +
          `click→playable=${total.toFixed(0)}ms`
        : `click→open=unknown open→playable=${ms.toFixed(0)} ` +
          `click→playable=unknown (no gesture captured — this is open→playable only)`,
    });
  }

  /**
   * Terminal event for a click that never reached a playable frame.
   *
   * Without it the last word in the log was the fast `preview_open` line
   * (20-29 ms), so a click that hung for 26 s and then failed read as a success
   * in the very log kept to catch it. A failed click must state its own
   * duration.
   */
  markFailed(reason: string): void {
    // A failure AFTER the first playable frame is not a failed click: the
    // preview opened and played, so this is a stall/playback event. Reporting
    // it as preview_failed would make a working open look broken.
    if (this.firstPlayableSent) return;
    this.terminal = true;
    const ms = this.openMs();
    const total = this.clickToOpenMs >= 0 ? this.clickToOpenMs + ms : -1;
    // THE VERDICT CARRIES ITS EVIDENCE. Measured 2026-11-12: the ledger held
    // `reason=start_timeout:playback` at 60 003 ms with nothing under it, so
    // the only way to learn what happened was to reproduce the click. The
    // trace is the events that led here (hls errors, media errors, HTTP
    // statuses, buffering transitions, reloads), serialised onto this line.
    const trace = dumpDiag();
    emitTiming({
      platform: this.platform,
      surface: this.surface,
      event: 'preview_failed',
      session_id: this.sessionId || undefined,
      open_ms: ms,
      detail:
        `click→fail=${total >= 0 ? `${total.toFixed(0)}ms` : 'unknown'} ` +
        `open→fail=${ms.toFixed(0)}ms reason=${reason}` +
        (trace ? ` trace=${trace}` : ' trace=EMPTY'),
    });
  }

  /** A playback stall/freeze the user actually felt (after a first frame). */
  markStall(detail: string): void {
    const ms = this.openMs();
    emitTiming({
      platform: this.platform,
      surface: this.surface,
      event: 'preview_stalled',
      session_id: this.sessionId || undefined,
      open_ms: ms,
      detail: `${detail} trace=${dumpDiag(24) || 'EMPTY'}`,
    });
  }

  markSeekStart(positionSec: number): void {
    this.tSeek = performance.now();
    emitTiming({
      platform: this.platform,
      surface: this.surface,
      event: 'seek_start',
      session_id: this.sessionId || undefined,
      open_ms: this.openMs(),
      detail: `pos=${positionSec.toFixed(1)}s`,
    });
  }

  /**
   * The seek is done when A FRAME AT THE TARGET HAS BEEN PRESENTED.
   *
   * `seek_ms` used to be written by the first `readyState >= 3 && currentTime >
   * 0.02` tick — ANY position, never the target. Measured 2026-11-11 in
   * `state/preview-timing.jsonl`: `seek_playable seek_ms=682` was recorded for a
   * seek to 14 479 s whose very next ledger line moved the served window back to
   * 5 s and painted nothing there. A claim that cannot name its target is not a
   * measurement, so the target rides the mark and the frame test lives in
   * `waitVideoPlayable` (requestVideoFrameCallback carries the media time of the
   * frame it delivers).
   */
  markSeekPlayable(targetSec?: number, detail?: string): void {
    const seekMs = this.tSeek > 0 ? performance.now() - this.tSeek : 0;
    emitTiming({
      platform: this.platform,
      surface: this.surface,
      event: 'seek_playable',
      session_id: this.sessionId || undefined,
      open_ms: this.openMs(),
      seek_ms: seekMs,
      detail:
        detail
        ?? (targetSec === undefined
          ? `seek→playable=${seekMs.toFixed(0)}ms`
          : `seek→frame@${targetSec.toFixed(1)}s=${seekMs.toFixed(0)}ms`),
    });
    this.tSeek = 0;
  }

  /** A seek that never reached its target, WITH the position it was aiming at. */
  markSeekFailed(targetSec: number | undefined, reason: string): void {
    const seekMs = this.tSeek > 0 ? performance.now() - this.tSeek : 0;
    emitTiming({
      platform: this.platform,
      surface: this.surface,
      event: 'seek_failed',
      session_id: this.sessionId || undefined,
      open_ms: this.openMs(),
      seek_ms: seekMs,
      detail:
        `seek→fail@${targetSec === undefined ? '?' : targetSec.toFixed(1)}s=` +
        `${seekMs.toFixed(0)}ms reason=${reason}`,
    });
    this.tSeek = 0;
  }
}

/**
 * Wait until the seek's TARGET has been presented, then log it once.
 *
 * With `targetSec` the completion is a presented frame whose own media time is at
 * the target (rVFC), not merely "the clock moved": that is the only test that
 * distinguishes a landed seek from a still-old picture, and it is what the
 * windowed long-VOD path (window slides via a playlist reload) needs. Without
 * `targetSec` the legacy "playing" test is kept for call sites that are not a
 * seek.
 */
export function waitVideoPlayable(
  video: HTMLVideoElement,
  timing: PreviewTiming,
  timeoutMs = 30_000,
  targetSec?: number,
): void {
  if (targetSec === undefined) {
    if (video.readyState >= 3 && !video.paused && video.currentTime > 0.02) {
      timing.markSeekPlayable();
      return;
    }
  }
  const t0 = performance.now();
  let raf = 0;
  let frameHandle = 0;
  const done = () => {
    cleanup();
    timing.markSeekPlayable(targetSec);
  };
  const cleanup = () => {
    video.removeEventListener('playing', onPlaying);
    video.removeEventListener('seeked', onSeeked);
    if (raf) cancelAnimationFrame(raf);
  };
  const onPlaying = () => {
    if (targetSec === undefined && (video.currentTime > 0.01 || video.readyState >= 3)) done();
  };
  const onSeeked = () => {
    // Fallback for an element with no requestVideoFrameCallback: the seek event
    // plus the element's own reported position, within the same tolerance.
    if (targetSec === undefined) return;
    if (Math.abs(video.currentTime - targetSec) <= SEEK_FRAME_TOLERANCE_SEC) done();
  };
  const armFrame = () => {
    if (targetSec === undefined || typeof video.requestVideoFrameCallback !== 'function') return;
    frameHandle = video.requestVideoFrameCallback((_now, meta) => {
      frameHandle = 0;
      if (Math.abs(meta.mediaTime - targetSec) <= SEEK_FRAME_TOLERANCE_SEC) {
        done();
        return;
      }
      // A frame of the OLD position: keep watching, never score it.
      if (performance.now() - t0 <= timeoutMs) armFrame();
    });
  };
  const tick = () => {
    if (performance.now() - t0 > timeoutMs) {
      cleanup();
      timing.markSeekFailed(targetSec, `no presented frame within ${timeoutMs} ms`);
      return;
    }
    if (targetSec === undefined && video.readyState >= 3 && !video.paused && video.currentTime > 0.02) {
      done();
      return;
    }
    // Keep the element moving so a paused seek can still present its frame; the
    // mark itself still requires a frame AT the target.
    if (video.paused && video.readyState >= 2) {
      video.muted = true;
      void video.play().catch(() => {});
    }
    if (!frameHandle) armFrame();
    raf = requestAnimationFrame(tick);
  };
  video.addEventListener('playing', onPlaying);
  video.addEventListener('seeked', onSeeked);
  armFrame();
  raf = requestAnimationFrame(tick);
}
