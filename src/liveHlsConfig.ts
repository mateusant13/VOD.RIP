/**
 * THE LIVE PLAYER'S hls.js GEOMETRY — extracted from `LivePlayerPopup` so the
 * numbers that decide whether a live picture stalls are one exported, testable
 * object instead of a literal buried in a 4 800-line component.
 *
 * Every value here is load-bearing for the owner's two live complaints
 * ("a livestream levou mais que 3 segundos" / "e a livestream ta buffering"):
 * the sync geometry decides how far behind the edge playback sits, and the
 * buffer/back-buffer pair decides whether a slow segment can drain the runway.
 * `src/liveStallRecovery.ts` is the other half: this file says where the
 * playhead should sit, that one moves it back to a playable position on the
 * stall hls.js reports.
 *
 * INVARIANT: `lowLatencyMode` is FALSE. The proxy stalls on LL-HLS parts
 * (measured on Twitch and Kick), so parts are never requested — which also
 * makes hls.js's own `maxLiveSyncPlaybackRate` catch-up inert
 * (`LatencyController.onTimeupdate` returns early); the live governor in
 * `LivePlayerPopup.correctLiveDelay` is the catch-up that actually runs.
 */
import { twitchAdBlockHlsConfig } from './twitchAdBlock';
import {
  LIVE_DELAY_CEILING_SEC,
  LIVE_DELAY_MAX_LATENCY_SEC,
} from './livePlayerLevels';

/** hls.js's `liveSyncDuration` is BOTH the startup target and the point up to
 *  which it keeps loading media (liveSyncPosition = edge - this value). It
 *  must sit INSIDE the governor's aim, not at it. Measured 2026-11-27 on
 *  `KickMandiocaa906906` (guest :7897): with 5 s here and a ~6 s governor
 *  aim, hls stopped at buffered end 24 s while edge was 30 s; the playhead
 *  reached 23.95 s with 0.05 s ahead, readyState fell 4 -> 2 and the clock
 *  stayed frozen for 19 s although 6 s of live existed at the edge. At 2 s
 *  hls loads to edge-2, leaving ~4 s of forward media at the governor aim. */
export const LIVE_HLS_LOAD_TARGET_SEC = 2;
/** Retained live back-buffer (hls.js `backBufferLength`) — the ArrowLeft/Right
 *  seek window when the live has NO DVR archive. It is also the only media a
 *  backward seek can land on, so it must stay ≥ the arrow-jump size. */
export const LIVE_BACK_BUFFER_SEC = 20;

export interface LiveHlsOptions {
  /** True for a DVR/replay snapshot: its position is applied in
   *  MANIFEST_PARSED, so loading must not auto-start. */
  replay: boolean;
  onAdRotation?: (info: { url: string }) => void;
}

/**
 * The exact config the LIVE popup hands to `new Hls(...)`.
 *
 * Composed as `twitchAdBlockHlsConfig(...)` spread FIRST and every live knob
 * after it, so the builder's own live defaults (`lowLatencyMode: true`,
 * `liveSyncDuration: 3`, `maxBufferLength: 20`, …) are overridden here rather
 * than leaking into the popup. The explicit `undefined` COUNT variants are
 * required: hls.js throws when a count and a duration variant are both set,
 * and the builder injects the count form for the mini preview.
 */
export function buildLiveHlsConfig(opts: LiveHlsOptions): Record<string, unknown> {
  return {
    ...twitchAdBlockHlsConfig({ live: true, onAdRotation: opts.onAdRotation }),
    enableWorker: true,
    // 0 = the LOWEST manifest level — hls.js 1.6.2 sorts levels ascending, so
    // index 0 is the smallest fragment → fastest first frame. MANIFEST_PARSED
    // then pins the quality policy (see applyQualityPolicy).
    startLevel: 0,
    lowLatencyMode: false, // proxy + LL-HLS parts stall — disabled for stable playback
    // Fill target, not a latency knob: at the live edge the playlist bounds
    // the buffer, so this only decides how deep the prefetch runs.
    maxBufferLength: 30,
    maxMaxBufferLength: 60,
    // Retained back-buffer = the arrow-seek window: LIVE without a DVR
    // archive still lets ArrowLeft/Right rewind into the stream (the rail
    // stays disabled — see the keydown listener).
    backBufferLength: LIVE_BACK_BUFFER_SEC,
    startFragPrefetch: true,
    // hls.js 1.6 deprecated fragLoadingTimeOut/manifestLoadingTimeOut in favor
    // of fragLoadPolicy/playlistLoadPolicy. Fast-fail: TTFB 8 s (detect a dead
    // CDN fast), total load 15 s, 2 retries with 0/1 s delay — a 30 s timeout
    // means a dead request holds the buffer while it drains.
    fragLoadPolicy: {
      default: {
        maxTimeToFirstByteMs: 8000,
        maxLoadTimeMs: 15000,
        timeoutRetry: { maxNumRetry: 2, retryDelayMs: 0, maxRetryDelayMs: 0 },
        errorRetry: { maxNumRetry: 3, retryDelayMs: 1000, maxRetryDelayMs: 4000 },
      },
    },
    playlistLoadPolicy: {
      default: {
        // 2 500, not 5 000 (2026-10-30): the live arm's cost is two serial
        // upstream round-trips — master then the lowest rung's media playlist
        // — measured at 459 + 639 ms on a healthy click. A stalled first byte
        // used to hold the arm for 5 s before the retry; the retry on a fresh
        // socket is immediate, so waiting is strictly worse than re-asking
        // inside a 3 s budget.
        maxTimeToFirstByteMs: 2500,
        maxLoadTimeMs: 5000,
        timeoutRetry: { maxNumRetry: 2, retryDelayMs: 0, maxRetryDelayMs: 0 },
        errorRetry: { maxNumRetry: 3, retryDelayMs: 1000, maxRetryDelayMs: 4000 },
      },
    },
    testBandwidth: false,
    // DURATION-FORM SYNC, NOT A SEGMENT COUNT. Measured 2026-11-15:
    // `liveSyncDurationCount: 3` means 18 s on a 6 s-target playlist, which
    // put the playhead ~20 s from the edge. The 5 s owner ceiling lives in
    // the governor's aim (`liveDelayAimSec`), NOT in this knob: this value is
    // hls.js's LOAD TARGET (edge - liveSyncDuration), so it must sit well
    // inside the aim or the playhead parks on the dry end of its own buffer.
    liveSyncDuration: LIVE_HLS_LOAD_TARGET_SEC,
    // hls.js's own force-seek threshold. MEASURED 2026-11-19: at 2x (10 s) it
    // fired `synchronizeToLiveEdge` mid-playback toward `edge - targetduration`
    // (~6 s back) — a backward jump the viewer reads as a time skip. Held far
    // above the governor's own seek band so the rate catch-up is the only
    // thing closing steady-state drift.
    liveMaxLatencyDuration: LIVE_DELAY_MAX_LATENCY_SEC,
    liveSyncDurationCount: undefined,
    liveMaxLatencyDurationCount: undefined,
    // hls.js raises its own target latency by this per BUFFER_STALLED_ERROR.
    // Measured 2026-11-15: six corrections pushed targetLatency 5 → 11 s, i.e.
    // the recovery itself widened the delay the owner complains about.
    liveSyncOnStallIncrease: 0,
    // THE LIVE ELEMENT MUST NEVER REACH A FINITE END.
    //
    // MEASURED 2026-11-26 (guest-headless, `scripts/verify-live-preview-3s.mjs`,
    // two consecutive Kick runs on `lubumr20018614` and `lubumr19618214`): with
    // `false`, hls.js sets `mediaSource.duration = details.edge` (see
    // `getDurationAndRange`), so the published live frontier IS the element's
    // end. Both runs died the same way, and neither ever recovered:
    //   #1 waiting at +13341 ms  lasted open 30000 ms  FAIL
    //   ct 37.47  dur 37.5  hls edge 37.52  ahead 0.03s  rate 1x
    //   live#1:hold  PLAYED THROUGH (media ended at ct 37.5 of 37.5s)
    // The playhead walks to the frontier (it has no reason not to: the governor
    // only pushes FORWARD), touches `duration`, the element fires `ended`, and
    // hls.js's `onMediaEnded` answers by resetting `startPosition` to 0 — a live
    // element does not restart itself. So one frontier contact freezes the
    // picture for the rest of the session, which is exactly the `longest
    // 30000 ms` both runs printed.
    //
    // `true` makes the duration Infinity and hands the seekable window to
    // `setLiveSeekableRange(fragmentStart, edge)`, so the element has no end to
    // reach. The arrow-seek back-buffer is NOT lost: Chrome's MSE implements
    // `setLiveSeekableRange`, and hls.js only takes that branch when
    // `details.fragments.length` and the method both exist — the seekable range
    // then starts at the playlist's first fragment, which is behind the
    // playhead, so a backward `currentTime` write still lands. This is what the
    // two other live players in this repo already configure (`App.tsx` preview
    // and `twitchAdBlockHlsConfig` both set it `true`); the popup was the
    // outlier.
    liveDurationInfinity: true,
    // Inert here (see the lowLatencyMode invariant) — kept as the documented
    // ceiling for the catch-up the popup drives itself.
    maxLiveSyncPlaybackRate: 1.15,
    startPosition: -1,
    autoStartLoad: !opts.replay,
  };
}
