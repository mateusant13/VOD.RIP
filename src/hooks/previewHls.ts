/**
 * The one hls.js path for the preview players (`App.tsx` mini preview and
 * `ChannelExplorePopup`) — construction, manifest/level wiring, teardown and
 * the quality-menu synchroniser.
 *
 * The same 40 lines existed twice before (App.tsx:3108/3277/3296 and
 * ChannelExplorePopup.tsx:1655-1679) and the two copies had already drifted:
 * one capped hls.js's ABR by hand and delayed the default rung until the first
 * frame, the other let hls.js cap by player size and pinned `loadLevel` only.
 *
 * What stays per-caller is the part that is genuinely a decision, passed as
 * options — no `isPopup` branch lives here:
 *  - `config`: hls.js tuning. The popup keeps the legacy load timeouts and
 *    `capLevelToPlayerSize: platform !== 'youtube'`; the mini player fast-fails
 *    on loaders and bounds ABR itself.
 *  - `levels.*`: how the quality menu is pinned (see PreviewHlsLevelOptions).
 *  - `onError`: the recovery policy. The mini player attributes 404s to a
 *    session and runs a retry ladder; the popup reloads immediately.
 */

import Hls from 'hls.js';
import {
  inferLevelHeight,
  resolveHlsPreviewLevels,
  type PreviewLevelOption,
} from '../previewPlayerUtils';

/** The subset of hls.js `ErrorData` the two preview players read. */
export interface PreviewHlsErrorData {
  fatal?: boolean;
  type?: string;
  details?: string;
  response?: { code?: number; text?: string; url?: string };
  url?: string;
}

export interface PreviewHlsLevelOptions {
  initialHeight: number;
  fallbackHeights?: number[];
  allowHeights?: number[];
  /** Pin the cheapest rung until the first frame is on screen (fast start). */
  cheapestUntilFirstFrame?: boolean;
  /** Read live: true once the first frame of THIS preview has been shown. */
  firstFrameSeen?: () => boolean;
  /** Write `hls.loadLevel` so playback opens on the chosen rung. */
  pinLoadLevel?: boolean;
  /** Bound hls.js's own ABR to the pinned rung (`autoLevelCapping`). */
  capAbrToPinnedLevel?: boolean;
  /** Only pin a rung whose height the manifest can tell us. */
  pinOnlyKnownHeight?: boolean;
  onLevels: (mapped: PreviewLevelOption[]) => void;
  onPinned: (mapped: PreviewLevelOption[], targetIndex: number) => void;
}

export interface PreviewHlsOptions {
  video: HTMLVideoElement;
  url: string;
  config?: Partial<Hls['config']>;
  levels: PreviewHlsLevelOptions;
  /** Runs after the manifest's levels have been synced. */
  onManifestParsed?: (hls: Hls, data: { levels?: Hls['levels'] }) => void;
  /** Every hls.js error, fatal or not — the caller owns the recovery policy. */
  onError?: (data: PreviewHlsErrorData, player: PreviewHlsPlayer) => void;
}

export interface PreviewHlsPlayer {
  hls: Hls;
  /** Re-run the level sync (e.g. once the first frame is up). */
  syncLevels: (applyDefault?: boolean) => void;
  destroy: () => void;
}

/**
 * The shared preview tuning. `capLevelToPlayerSize` is deliberately OFF, with
 * the app's own ceiling in `autoLevelCapping` instead: hls.js caps by the
 * player's CLIENT height, so a 353 px box forbids the 360p rung (360 > 353) and
 * drops straight to 160p. Measured 2026-10-28 (tmp/probe-vod.mjs, real Chrome,
 * box 636x353 the whole time): reps reported `played=284x160` — the ENCODED
 * size, not the layout. The panel's own height lands 4-8 px short of the rung
 * it was snapped to, so the player paid a quarter of the resolution for a
 * rounding difference. `measurePlayerHeightCap` already snaps with a 48 px
 * tolerance (353 -> 360), so its answer is the honest ceiling.
 */
export const PREVIEW_HLS_BASE_CONFIG: Partial<Hls['config']> = {
  enableWorker: true,
  lowLatencyMode: false,
  backBufferLength: 12,
  startFragPrefetch: true,
  testBandwidth: false,
  capLevelToPlayerSize: false,
};

/**
 * Build, wire and load one preview Hls instance.
 *
 * Levels are synced on MANIFEST_PARSED (with the default rung) and on
 * LEVELS_UPDATED (menu growth only), exactly where both call sites used to do
 * it by hand.
 */
export function createPreviewHlsPlayer(opts: PreviewHlsOptions): PreviewHlsPlayer {
  const hls = new Hls({ ...PREVIEW_HLS_BASE_CONFIG, ...opts.config });
  const state = { initialized: false, maxMenuHeight: 0 };
  let destroyed = false;

  function syncLevels(levels: Hls['levels'], applyDefault: boolean): void {
    const o = opts.levels;
    const { mapped, defaultIndex } = resolveHlsPreviewLevels(levels, {
      initialHeight: o.initialHeight,
      fallbackHeights: o.fallbackHeights,
      allowHeights: o.allowHeights,
    });
    if (!mapped.length) return;
    const maxH = Math.max(0, ...mapped.map((m) => m.height));
    const grew = maxH > state.maxMenuHeight;
    if (grew) state.maxMenuHeight = maxH;
    o.onLevels(mapped);
    if (state.initialized && !applyDefault && !grew) return;
    state.initialized = true;
    // While the first frame has not been shown, the load target is the CHEAPEST
    // rung the ladder offers (`mapped` is sorted cheapest first); the default
    // the box deserves is applied the moment playback starts.
    const targetIndex = o.cheapestUntilFirstFrame && !o.firstFrameSeen?.() ? 0 : defaultIndex;
    const hlsIndex = mapped[targetIndex]?.index ?? mapped[defaultIndex]?.index ?? defaultIndex;
    if (o.pinLoadLevel && hlsIndex >= 0 && hlsIndex < hls.levels.length) {
      if (!o.pinOnlyKnownHeight || inferLevelHeight(hls.levels[hlsIndex]) > 0) {
        hls.loadLevel = hlsIndex;
        // `loadLevel` alone is a one-shot pick: the next bandwidth sample can
        // move below it, and with `capLevelToPlayerSize` off nothing else
        // bounds the top.
        if (o.capAbrToPinnedLevel) hls.autoLevelCapping = hlsIndex;
      }
    }
    o.onPinned(mapped, targetIndex);
  }

  const player: PreviewHlsPlayer = {
    hls,
    syncLevels: (applyDefault = false) => syncLevels(hls.levels, applyDefault),
    destroy: () => {
      if (destroyed) return;
      destroyed = true;
      try {
        hls.stopLoad();
        hls.detachMedia();
      } catch { /* never attached, or already detached */ }
      try {
        hls.destroy();
      } catch { /* already destroyed */ }
    },
  };

  hls.on(Hls.Events.MANIFEST_PARSED, (_event, data) => {
    syncLevels(data.levels ?? hls.levels, true);
    opts.onManifestParsed?.(hls, data);
  });
  hls.on(Hls.Events.LEVELS_UPDATED, () => syncLevels(hls.levels, false));
  hls.on(Hls.Events.ERROR, (_event, data) => {
    opts.onError?.(data as unknown as PreviewHlsErrorData, player);
  });
  // Load the manifest in the same tick as attachMedia. hls.js accepts either
  // order, and the two-frame wait cost a full frame (60-150 ms at 90 % CPU) on
  // the click path.
  hls.attachMedia(opts.video);
  hls.loadSource(opts.url);
  return player;
}
