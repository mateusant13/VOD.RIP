/**
 * Shared preview-player hook — extracted from App.tsx & ChannelExplorePopup.tsx
 * (duplicates merged, ~100 lines saved per consumer).
 *
 * Manages:
 *  - Quality level resolution & switching (HLS + progressive)
 *  - Viewport-synced playback height
 *  - Session quality sync with the backend
 *
 * Consumers (App.tsx, ChannelExplorePopup.tsx) retain their own UI state
 * (playing, muted, fullscreen, currentTime, error) because their layout and
 * control surfaces differ. Only the *quality state machine* lives here.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import Hls from 'hls.js';
import {
  PREVIEW_CLIP_DEFAULT_HEIGHT,
  PREVIEW_ENGAGED_HEIGHT,
  WINDOW_HLS_SEGMENT_SEC,
  applyHlsQualityLevel,
  attachProgressivePreview,
  effectiveHlsLevelIndex,
  hlsLevelExistsForHeight,
  hlsNeedsApiQualitySwitch,
  inferLevelHeight,
  resolveInitialHlsPreviewHeight,
  levelIndexForHeight,
  playbackHeightFromRequest,
  snapHeightToTier,
  mergeVariantHeights,
  resolveHlsPreviewLevels,
  resolveProgressivePreviewLevels,
  resolveProgressivePreviewLevelsAsync,
  resumePreviewAtTime,
  VIEWPORT_PREVIEW_FULLSCREEN_DEBOUNCE_MS,
  VIEWPORT_PREVIEW_QUALITY_DEBOUNCE_MS,
  type PreviewLevelOption,
} from '../previewPlayerUtils';

export interface PlaybackInfo {
  url: string;
  kind: 'hls' | 'progressive';
  variantHeights?: number[];
  qualityLabels?: string[];
  activeHeight?: number;
}

export interface PreviewPlayerState {
  previewLevels: PreviewLevelOption[];
  qualityLevel: number;
}

/**
 * The ONE empty level list. The initial state and every "clear the ladder" call
 * share this reference, so clearing a ladder that is already empty is a no-op
 * for React instead of a fresh array that re-renders the whole preview window
 * inside the click's own task (measured on the explore popup: the click paid a
 * second render for `setPreviewLevels([])` on a popup that had no levels yet).
 */
export const NO_PREVIEW_LEVELS: PreviewLevelOption[] = [];

export interface PreviewPlayerActions {
  applyPlaybackHeight: (
    playbackHeight: number,
    opts?: boolean | { userInitiated?: boolean },
  ) => Promise<void>;
  syncPlaybackToViewport: (fullscreenOverride?: boolean) => Promise<void>;
  applyQuality: (levelIndex: number) => Promise<void>;
  setPreviewLevels: (levels: PreviewLevelOption[]) => void;
  setQualityLevel: (level: number) => void;
}

interface PreviewPlayerOptions {
  videoRef: React.RefObject<HTMLVideoElement | null>;
  playback: PlaybackInfo | null;
  sessionId: string | null;
  isClipPreview: boolean;
  isYoutubePreview?: boolean;
  trimStart?: number;
  /**
   * Container element used to measure the player viewport cap.
   * Pass a ref to the outermost wrapper of the player so height
   * calculations reflect the actual available space.
   */
  containerRef: React.RefObject<HTMLElement | null>;
  /**
   * Called when applyPlaybackHeight encounters an error.
   * If not provided, errors are silently swallowed.
   */
  onPreviewError?: (message: string) => void;
  /** Legacy clip-relative HLS timeline (trim_timeline=true); window-HLS uses absolute VOD time. */
  trimTimelineRef?: React.RefObject<boolean>;
}

/**
 * Shared hook for preview player quality management.
 * Callers provide a video ref, playback info, and session id.
 * Returns levels state + action callbacks.
 */
export function usePreviewPlayer({
  videoRef,
  playback,
  sessionId,
  isClipPreview,
  isYoutubePreview = false,
  trimStart = 0,
  containerRef,
  onPreviewError,
  trimTimelineRef,
}: PreviewPlayerOptions): PreviewPlayerState & PreviewPlayerActions & {
  setHlsRef: (hls: Hls | null) => void;
  syncProgressiveLevels: (mapped: PreviewLevelOption[], defaultIndex: number) => void;
  syncHlsLevels: (mapped: PreviewLevelOption[], defaultIndex: number) => void;
  resolveAndSyncProgressive: typeof resolveAndSyncProgressive;
  resolveAndSyncHls: typeof resolveAndSyncHls;
  prefetchNextSegments: (currentTime: number) => Promise<void>;
} {
  const [previewLevels, setPreviewLevels] = useState<PreviewLevelOption[]>(NO_PREVIEW_LEVELS);
  const [qualityLevel, setQualityLevel] = useState(0);

  const hlsRef = useRef<Hls | null>(null);
  const requestedHeightRef = useRef(0);
  const appliedHeightRef = useRef(0);
  // True once the user picks a rung from the quality menu. Until then the
  // preview is on its automatic tier, and enlarging it is the signal to go to
  // the engaged tier - a deliberate pick is never overridden by a resize.
  const qualityPinnedRef = useRef(false);
  const previewLevelsRef = useRef<PreviewLevelOption[]>([]);
  const viewportSyncTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pendingViewportHeightRef = useRef(0);
  // Mirror sessionId into a ref for closures inside debounced /
  // viewport-sync callbacks. Without this, a session swap would let those
  // callbacks read a stale sid from the closure and POST /quality against
  // an expired session -> 400 spam.
  const sessionIdRef = useRef<string | null>(sessionId);
  useEffect(() => { sessionIdRef.current = sessionId; }, [sessionId]);
  // A SESSION THAT ANSWERED "gone" IS GONE FOR THIS POPUP. The quality POSTs
  // below are driven by a viewport-sync effect that re-fires whenever the
  // layout changes, and every 400 restored `appliedHeightRef`, so the same
  // request re-aimed itself forever. MEASURED 2026-11-22: one popup bound to an
  // expired session sent
  // `POST /api/preview/session/0ad8fce3d33cf9fe/quality` **1 518 times** over
  // 16 minutes, every one of them a 400, while five other popups shared the
  // same API. 404/410 mean the session id will never be valid again; pinning
  // the applied height to the requested one is what stops the loop (the video
  // keeps playing on whatever the master already served).
  const sessionDeadRef = useRef(false);
  useEffect(() => { sessionDeadRef.current = false; }, [sessionId]);

  const cancelViewportSync = useCallback(() => {
    if (viewportSyncTimerRef.current != null) {
      clearTimeout(viewportSyncTimerRef.current);
      viewportSyncTimerRef.current = null;
    }
    pendingViewportHeightRef.current = 0;
  }, []);

  // Keep a ref in sync for closures
  const setLevels = useCallback((levels: PreviewLevelOption[]) => {
    previewLevelsRef.current = levels;
    setPreviewLevels(levels);
  }, []);

  /** Registered by the consumer after creating an Hls instance. */
  const setHlsRef = useCallback((hls: Hls | null) => {
    hlsRef.current = hls;
  }, []);

  const apiPost = useCallback(async <T,>(path: string, body: unknown): Promise<T> => {
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(err.detail || `HTTP ${res.status}`);
    }
    return res.json();
  }, []);

  const measurePlayerCap = useCallback(() => {
    if (!containerRef.current) return PREVIEW_CLIP_DEFAULT_HEIGHT;
    const r = containerRef.current.getBoundingClientRect();
    let h = r.height;
    if (h < 48 && r.width > 0) h = r.width / (16 / 9);
    const steps = [240, 360, 480, 720, 1080] as const;
    for (const step of steps) {
      if (h <= step + 48) return step;
    }
    return 1080;
  }, []);

  const applyPlaybackHeight = useCallback(async (
    playbackHeight: number,
    opts?: boolean | { userInitiated?: boolean },
  ) => {
    if (!playbackHeight) return;
    if (playbackHeight === appliedHeightRef.current && !opts) return;
    if (sessionDeadRef.current) return;

    const userInitiated = typeof opts === 'boolean' ? opts : (opts?.userInitiated ?? false);
    const levels = previewLevelsRef.current;
    const menuIndex = levelIndexForHeight(levels, playbackHeight);
    const level = levels[menuIndex];
    if (!level) return;

    const video = videoRef.current;
    const wasPaused = video?.paused ?? true;
    const savedTime = video?.currentTime ?? trimStart;
    const sid = sessionIdRef.current;
    // Restored when a switch fails, so a rejected preference cannot leave the
    // ref claiming a tier that is not playing (which re-armed the sync loop).
    const prevApplied = appliedHeightRef.current;
    // A QUALITY-SWITCH FAILURE IS NOT A PLAYBACK FAILURE. Only escalate when
    // nothing is playable; on a video that already has data this is a silent
    // no-op. MEASURED 2026-11-11: a warm-head session answered
    // `/quality` with 400 "Preview session has no quality variants", this
    // `onPreviewError` fired, and the popup turned a playing preview into
    // `preview_failed reason=playback`.
    const failQualitySwitch = (err: unknown) => {
      const msg = err instanceof Error ? err.message : String(err);
      // The session is gone, not the tier: stop asking. See sessionDeadRef.
      if (/no quality variants|not found|expired|gone/i.test(msg)) {
        sessionDeadRef.current = true;
        appliedHeightRef.current = playbackHeight;
        if (video && video.readyState > 0) return;
      }
      appliedHeightRef.current = prevApplied;
      if (video && video.readyState > 0) return;
      onPreviewError?.(err instanceof Error ? err.message : 'Could not change preview quality');
    };

    const syncSessionQuality = () => apiPost(
      `/api/preview/session/${sid}/quality`,
      { prefer_height: playbackHeight },
    );

    // ── Progressive (direct MP4) path ──
    if (playback?.kind === 'progressive' && sid) {
      if (!video || !playback.url) return;
      appliedHeightRef.current = playbackHeight;
      try {
        await syncSessionQuality();
        const sep = playback.url.includes('?') ? '&' : '?';
        attachProgressivePreview(video, `${playback.url}${sep}t=${Date.now()}`, savedTime);
        resumePreviewAtTime(video, savedTime, wasPaused);
      } catch (err: unknown) {
        failQualitySwitch(err);
      }
      return;
    }

    // ── HLS path ──
    const hls = hlsRef.current;
    if (!hls) return;

    const hlsIndex = level.index;
    const hlsLevel = hls.levels[hlsIndex] as { height?: number } | undefined;
    const hlsHeight = hlsLevel ? inferLevelHeight(hlsLevel) : 0;
    const trimTimeline = trimTimelineRef?.current === true;
    // A multi-variant master already carries every tier the session can serve,
    // so "the requested height is in hls.levels" is the whole test. Asking the
    // API for a 1080 master when 1080 is already loaded re-muxed the window and
    // stalled the video - the reason fullscreen felt broken.
    const masterHeights = (hls.levels || [])
      .map((l) => inferLevelHeight(l as { height?: number }))
      .filter((h) => h > 0);
    const canSwitchInPlace = hlsLevelExistsForHeight(masterHeights, playbackHeight);
    const needsApiSwitch = canSwitchInPlace
      ? false
      : hlsNeedsApiQualitySwitch(
          playbackHeight,
          appliedHeightRef.current,
          hlsHeight,
          trimTimeline,
        );
    const playbackUrl = playback?.url ?? '';

    if (userInitiated && hlsIndex >= 0 && hlsIndex < hls.levels.length && !needsApiSwitch) {
      appliedHeightRef.current = playbackHeight;
      applyHlsQualityLevel(hls, hlsIndex, true);
      if (video) resumePreviewAtTime(video, savedTime, wasPaused);
      return;
    }

    if (needsApiSwitch && sid && playbackUrl) {
      appliedHeightRef.current = playbackHeight;
      try {
        // Apply tier server-side first — avoid master?prefer_height racing POST /quality
        // and clearing ytseg cache while HLS.js fetches segments.
        await syncSessionQuality();
        const sep = playbackUrl.includes('?') ? '&' : '?';
        const targetUrl = `${playbackUrl}${sep}t=${Date.now()}`;
        const onManifest = () => {
          hls.off?.(Hls.Events.MANIFEST_PARSED, onManifest);
          const effectiveIndex = effectiveHlsLevelIndex(hlsIndex, hls.levels.length);
          if (effectiveIndex >= 0) {
            applyHlsQualityLevel(hls, effectiveIndex, true);
          }
          if (video) {
            resumePreviewAtTime(video, savedTime, wasPaused);
          } else {
            hls.startLoad?.(Math.max(0, savedTime));
          }
        };
        hls.stopLoad?.();
        hls.on?.(Hls.Events.MANIFEST_PARSED, onManifest);
        requestAnimationFrame(() => {
          hls.loadSource?.(targetUrl);
        });
      } catch (err: unknown) {
        failQualitySwitch(err);
      }
    } else if (hlsIndex >= 0 && hlsIndex < hls.levels.length) {
      appliedHeightRef.current = playbackHeight;
      applyHlsQualityLevel(hls, hlsIndex, userInitiated);
      if (userInitiated && video) resumePreviewAtTime(video, savedTime, wasPaused);
    }
  }, [apiPost, playback, sessionId, trimStart, trimTimelineRef, videoRef, onPreviewError]);

  const syncPlaybackToViewport = useCallback((fullscreenOverride?: boolean) => {
    if (trimTimelineRef?.current) return Promise.resolve();
    const levels = previewLevelsRef.current;
    if (!levels.length) return Promise.resolve();
    const fullscreen = fullscreenOverride ?? false;
    const requested = requestedHeightRef.current || levels[qualityLevel]?.height || PREVIEW_CLIP_DEFAULT_HEIGHT;
    const cap = measurePlayerCap();
    const available = levels.map((l) => l.height);
    let playbackHeight = playbackHeightFromRequest(requested, available, cap, fullscreen);
    // Engaged tier. Enlarging the preview IS the request for the high tier:
    // `playbackHeightFromRequest` otherwise keeps the small tier the preview
    // opened at (that is correct while the panel is small, and wrong in
    // fullscreen). A rung the user picked from the menu always wins.
    if (fullscreen && !qualityPinnedRef.current) {
      playbackHeight = snapHeightToTier(available, PREVIEW_ENGAGED_HEIGHT);
    }
    if (!playbackHeight || playbackHeight === appliedHeightRef.current) {
      cancelViewportSync();
      return Promise.resolve();
    }
    pendingViewportHeightRef.current = playbackHeight;
    if (viewportSyncTimerRef.current != null) {
      clearTimeout(viewportSyncTimerRef.current);
    }
    const delay = fullscreenOverride === undefined
      ? VIEWPORT_PREVIEW_QUALITY_DEBOUNCE_MS
      : VIEWPORT_PREVIEW_FULLSCREEN_DEBOUNCE_MS;
    return new Promise<void>((resolve) => {
      viewportSyncTimerRef.current = setTimeout(() => {
        viewportSyncTimerRef.current = null;
        const h = pendingViewportHeightRef.current;
        pendingViewportHeightRef.current = 0;
        if (!h || h === appliedHeightRef.current) {
          resolve();
          return;
        }
        void applyPlaybackHeight(h).finally(resolve);
      }, delay);
    });
  }, [applyPlaybackHeight, cancelViewportSync, measurePlayerCap, qualityLevel, trimTimelineRef]);

  const applyQuality = useCallback(async (levelIndex: number) => {
    cancelViewportSync();
    const level = previewLevelsRef.current[levelIndex];
    if (!level) return;
    // skip if the same level is already applied (or in flight).
    if (levelIndex === qualityLevel && level.height === appliedHeightRef.current) return;
    requestedHeightRef.current = level.height;
    qualityPinnedRef.current = true;
    setQualityLevel(levelIndex);
    await applyPlaybackHeight(level.height, { userInitiated: true });
  }, [applyPlaybackHeight, cancelViewportSync, qualityLevel]);

  const syncProgressiveLevels = useCallback((
    mapped: PreviewLevelOption[],
    defaultIndex: number,
  ) => {
    setLevels(mapped);
    setQualityLevel(defaultIndex);
    qualityPinnedRef.current = false;
    const picked = mapped[defaultIndex];
    if (picked?.height) requestedHeightRef.current = picked.height;
  }, [setLevels]);

  /**
   * HLS variant of syncProgressiveLevels.
   * Sets both requestedHeightRef and appliedHeightRef so the first
   * quality switch doesn't re-apply the same height.
   * extracted to fix the ref sync gap — was previously
   * handled inline with local refs that never synced back to the hook.
   */
  const syncHlsLevels = useCallback((
    mapped: PreviewLevelOption[],
    defaultIndex: number,
  ) => {
    setLevels(mapped);
    setQualityLevel(defaultIndex);
    qualityPinnedRef.current = false;
    const picked = mapped[defaultIndex];
    if (picked?.height) {
      requestedHeightRef.current = picked.height;
      appliedHeightRef.current = picked.height;
    }
  }, [setLevels]);

  // Predictive segment prefetch for window-HLS (YouTube window-HLS only)
  // Consumers call this from their video onTimeUpdate handler.
  // Fetches the next N segments in background so they're ready when needed.
  const prefetchNextSegments = useCallback(async (currentTime: number) => {
    // Re-read sid from ref so an in-progress click on a *different* video
    // doesn't leak prefetches against the stale session.
    if (!sessionIdRef.current) return;
    // Only prefetch for YouTube window-HLS sessions (trimTimeline = true)
    if (!trimTimelineRef?.current) return;
    if (!isYoutubePreview) return;

    const segmentDuration = WINDOW_HLS_SEGMENT_SEC; // 4s segments
    const currentSegmentIdx = Math.floor(currentTime / segmentDuration);
    const prefetchCount = 3; // N+1, N+2, N+3

    // Avoid re-fetching already-prefetched segments
    const alreadyPrefetched = prefetchedSegmentsRef.current;
    const toFetch = [];
    for (let i = 1; i <= prefetchCount; i++) {
      const idx = currentSegmentIdx + i;
      if (!alreadyPrefetched.has(idx)) {
        toFetch.push(idx);
        alreadyPrefetched.add(idx);
      }
    }
    if (!toFetch.length) return;

    const sessionIdStr = sessionIdRef.current;
    await Promise.allSettled(
      toFetch.map((idx) =>
        fetch(`/api/preview/hls/${sessionIdStr}/resource?id=window-seg-${idx.toString().padStart(3, '0')}`, {
          method: 'GET',
          cache: 'no-cache',
        }).then((r) => {
          if (r.ok) void r.arrayBuffer().catch(() => {});
        }),
      ),
    );
  }, [sessionId, isYoutubePreview]);

  // Track which segments have already been prefetched
  const prefetchedSegmentsRef = useRef<Set<number>>(new Set());

  // Reset prefetched set on session change
  useEffect(() => {
    prefetchedSegmentsRef.current.clear();
  }, [sessionId]);

  const resolveAndSyncProgressive = useCallback(async (
    pageUrl: string,
    meta: {
      variantHeights?: number[];
      qualityLabels?: string[];
      initialHeight: number;
    },
    fetchClipQualities?: (url: string) => Promise<string[] | undefined>,
  ) => {
    const immediate = resolveProgressivePreviewLevels(meta);
    syncProgressiveLevels(immediate.mapped, immediate.defaultIndex);

    if (fetchClipQualities) {
      void resolveProgressivePreviewLevelsAsync(pageUrl, meta, fetchClipQualities)
        .then(({ mapped, defaultIndex }) => {
          if (mapped.length !== immediate.mapped.length) {
            syncProgressiveLevels(mapped, defaultIndex);
          }
        })
        .catch(() => {});
    }

    return immediate;
  }, [syncProgressiveLevels]);

  const resolveAndSyncHls = useCallback((
    hls: Hls,
    playerCap: number,
    fallbackHeights?: number[],
  ) => {
    return resolveHlsPreviewLevels(hls.levels, {
      initialHeight: resolveInitialHlsPreviewHeight(isClipPreview, playerCap, {
        youtube: isYoutubePreview,
      }),
      fallbackHeights: mergeVariantHeights(fallbackHeights),
    });
  }, [isClipPreview, isYoutubePreview]);

  return {
    previewLevels,
    qualityLevel,
    applyPlaybackHeight,
    syncPlaybackToViewport,
    applyQuality,
    setPreviewLevels: setLevels,
    setQualityLevel,
    // Hls instance ref — consumer sets this after creating the player
    setHlsRef,
    // Internal helpers for consumer setup
    syncProgressiveLevels,
    syncHlsLevels,
    resolveAndSyncProgressive,
    resolveAndSyncHls,
    // Predictive prefetch for window-HLS
    prefetchNextSegments,
  } as PreviewPlayerState & PreviewPlayerActions & {
    setHlsRef: (hls: Hls | null) => void;
    syncProgressiveLevels: (mapped: PreviewLevelOption[], defaultIndex: number) => void;
    syncHlsLevels: (mapped: PreviewLevelOption[], defaultIndex: number) => void;
    resolveAndSyncProgressive: typeof resolveAndSyncProgressive;
    resolveAndSyncHls: typeof resolveAndSyncHls;
    prefetchNextSegments: typeof prefetchNextSegments;
  };
}
