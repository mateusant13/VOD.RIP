// ─── TECH DEBT ──────────────────────────────────────────────────────────────
// ⚠  This file is ~8000 lines — a monolith component with all UI logic
//    inlined.  It compiles and ships, but every new feature widens the blast
//    radius of changes and makes navigation painful.
//
//    Recommended extraction hooks (prioritised by coupling breadth):
//      • useLivePopups      — player lifecycle, z-ladder, spawn/close
//      • useChannelList     — CRUD, reorder drag, platform edits
//      • usePanelLayout     — sidebar/main preview width, responsive toggle
//      • useDownloadQueue   — download state, progress, retry
//      • useUrlInput        — URL parsing, validation, submit flow
//
//    Each hook should own its state + effects and return a narrow API;
//    the App component stays a thin layout shell.
// ─────────────────────────────────────────────────────────────────────────────
import { useState, useEffect, useCallback, useLayoutEffect, useMemo, useRef, type KeyboardEvent, type PointerEvent as ReactPointerEvent } from 'react';
import { createPortal } from 'react-dom';
import Hls from 'hls.js';
import { createTwitchAdRotationHandler, twitchAdBlockHlsConfig } from './twitchAdBlock';
import { useI18n } from './i18n';
import {
  Download, Play, Link2, X,
  Users, Settings2, Loader2, Search,
  AlertCircle, RefreshCw, Plus,
  ExternalLink,
  MessageSquare,
} from 'lucide-react';
import { twitchClipDownloadRequest, clipSlugFromUrl, type TwitchClipRecord } from './twitchClip';
import { EMPTY_CHAT_MARKERS, type ChatMarkers } from './components/ChatRangeMarkers';
import TwitchClipPopup from './components/TwitchClipPopup';
import ChannelExplorePopup, { type ExplorePopupVod } from './ChannelExplorePopup';
import ArchiveSearchPopup from './components/ArchiveSearchPopup';
import { buildArchiveVodUrl, formatArchiveOffset, pickLeastOpenedTarget, type ArchiveOpenTarget, type ArchiveSearchHit, type ArchiveVideoRow } from './archiveSearchUtils';
import { archiveVideoIdFromUrl, isNativeArchiveVideoId } from './archiveScope';
import { useArchiveFocusSignal } from './archiveFocus';
import LocalFilePopup, { type LocalFilePopupItem } from './LocalFilePopup';
import { LivePlayerPopup } from './components/LivePlayerPopup';
import FirstRunWizard from './components/FirstRunWizard';
import { backgroundSignal, beginPreviewPriorityWindow } from './lib/backgroundBudget';
import { recordUserEvent, timeUserAction } from './userEvents';
import { syncPluginsFromBackend, tabsForPlugins, usePlugin } from './lib/plugins';
import { liveArchiveContext, appendLivePopup } from './livePlayerLevels';
import { noteLiveTileWatch, sortByLiveClicks } from './liveClickOrder';
import {
  PREVIEW_CLIP_DEFAULT_HEIGHT,


  attachProgressivePreview,
  bindProgressivePreviewRecovery,
  detachProgressivePreview,
  isClipRelativePreviewDuration,
  initialPreviewPreferHeight,
  resolveInitialHlsPreviewHeight,

  measurePlayerHeightCap,

  mergeVariantHeights,
  parseQualityHeights,
  resolvePreviewPlayback,
  previewSessionRefreshHandoff,
  previewSeekOptimisticUi,
  previewSeekNeedsServerWindow,
  resolveProgressivePreviewLevels,
  resolveProgressivePreviewLevelsAsync,
  suggestClipDownloadName,
  suggestVideoDownloadName,
  warmYoutubePreview,
  warmYoutubePreviewBatch,
  warmYoutubePreviewFull,
  warmTwitchVodPreview,
  warmClipPreview,
  pickChannelRowClipToWarm,
  bindYoutubeChannelScrollWarm,
  planChannelWarmUrls,
  planChannelsWarmUrls,
  publishWarmScope,
  postWarmBatch,
  WARM_BATCH_SIZE,
  warmBatchGapMs,
  PREVIEW_FAST_START_HEIGHT,
  clampPreviewTimeToVodTrim,
  PREVIEW_SEEK_DEBOUNCE_MS,
  youtubePreviewAllowHeights,
  seekYoutubeWindowHls,
  previewAttachStartPosition,
  windowHlsVideoTimeSec,
  isPositionInWindowHlsMux,
  isLongVodWindowPlaylist,
  longVodWindowState,
  slideLongVodWindowHls,
  type LongVodLevelDetails,
  attachPreviewBufferingListeners,
  bufferingPaintMsFor,
  applyVideoLocalSeek,
  bindLongVodWindow,
  reloadWindowHlsAtPosition,
  shieldPreviewBuffering,
  awaitPlayerBox,
  measuredPreviewCap,
  createPreviewSessionWithRetry,
  pickChannelRowVodToWarm,
  channelRowWarmKind,
  isCurrentPreviewRequest,
  pinHlsToLowestLevel,
  waitForPreviewMuxVerdict,
  waitForPreviewSessionReady,
  shouldWaitForPreviewMux,
  previewPlaylistPollMaxMs,
  type PreviewLevelOption,
  PREVIEW_INTENT_EVENT,
  PREVIEW_INTENT_YIELD_MS,
  selectWarmTargets,
  WARM_SESSION_BUDGET,
  type WarmCandidate,
} from './previewPlayerUtils';
import { PreviewTiming, waitVideoPlayable, notePreviewGesture } from './previewTiming';
import { noteDiag } from './previewDiag';
import { createPlaybackStallWatchdog } from './playbackStallWatchdog';
import { claimAudioFocus, claimAudioFocusIfNewest, noteUserUnpause, ownsAudioFocus, registerPreviewPlayback } from './previewPlaybackBus';
import DownloadConfirmDialog from './components/DownloadConfirmDialog';
import { formatHmsFull } from './utils';
import { createFullscreenGate, type FullscreenGate } from './utils/fullscreenGate';
import { actionBtnHover, platformCardShadow, platformVodPanelBtn, platformWatchPreviewBtn, type PlatformStyleKey } from './platformStyles';
import { fmtDuration, formatClipDurationHuman, parseVideoTs, basename } from './formatters';
import type { VideoInfo, ChannelVideo, ListedChannelVideo, SavedChannel, ChannelPreviewBadge, AppSettings, DownloadState, Tab, LayoutPanelBoundsInput, PersistedPanelLayout, PreviewSessionResponse, PanelPos } from './types';
import { livePrefetchKey, livePrefetchUsable, type LivePrefetchEntry, type LivePrefetchMap } from './livePrefetch';
import { isYoutubePlatformLabel, detectUrlPlatform, isClipUrl, detectVideoPlatform, bestAvailableQuality, channelVideoDurationSec, videoInfoDurationSec, syncDurationFromPreviewSession, isLikelyClip, isMembersOnlyVideo, isPublicVideo, channelClipsMissing, channelVodsMissing, channelStreamsMissing, channelHasCachedContent, effectivePlatformFlags, buildVodUrl, parseChannelInput, slugFromVideoUrl, isChannelAlreadySaved, dedupeLiveEntries, dedupeSavedChannels, normalizeSavedChannel, deriveChannelDisplayName, displayTitle, loadSavedChannels, orderChannelsForSync, persistChannels, resolveVideoThumbnail, findCachedVideoThumbnail, isSyntheticArchiveId, CHANNEL_INITIAL_VISIBLE, CHANNEL_EXPAND_STEP, CHANNEL_UI_STORAGE_KEY, loadStoredChannelUi, channelPlatformVisibleSlice, channelPlatformCanExpand, channelShowMoreNeedsFetch, nextChannelPage, sortChannelVideosByMode, CHANNEL_RECENT_DAYS, channelLinkDraftFromParsed, channelLinkDraftSlugs, type ChannelLinkDraft } from './channelUtils';
import ChannelLinkCard from './components/ChannelLinkCard';
import {
  isClipLikeFilter,
  isShortsVideo,
  selectChannelContent,
  type ChannelContentFilter,
} from './channelContentFilter';
import {
  clipEraFetchWindow,
  filterClipsByEra,
  resolveClipEra,
  tallyClipEras,
} from './clipEra';
import { newWindowId } from './windowId';
import { platformAccentColor, platformStyleKey } from './platformColors';
import { clampTrimEndpoints, trimButtonDeltaForEndpoint, adjustTrimEndpointByDelta, zoomWindowFromView, fracToSec, zoomTrimViewAround, resolveTimestampSeek, TRIM_ZOOM_STEP, type TrimRangeOpts, type TrimViewWindow } from './trimUtils';
import { setPreviewTime, resetPreviewTime, getPreviewTime } from './hooks/usePreviewTime';
import PreviewTimelineBar from './components/PreviewTimelineBar';
import PreviewStage, { PreviewTransportBar } from './components/PreviewStage';
import { panelMaxW, layoutMaxPanelHeight, layoutMaxPanelWidthAtSiblingMins, clampPanelSizeForLayout, clampAllLayoutPanels, clampPreviewPanelWidth, previewContainerHeight, previewPlayerColumnWidth, resizeLayoutGivingWidthTo, layoutRowEdgeInsets, layoutRowHasMultiplePanels as layoutHasMultiplePanels, applyPanelSize, startPanelResizeDrag, applyPanelWidth, startPanelWidthResize, defaultPanelLayout, loadPanelLayout, persistPanelLayout, clampLayoutNumber, sanitizeStoredPanelSize, effectiveLayoutFromPreferred, userOwnedWidthsFrom, healSqueezedPanelLayout, repairInconsistentPanelLayout, rowPanelHeightFromPreview, ownedPanelHeightSeed, type EffectivePanelLayout, PREVIEW_KEY_SKIP_SEC, PREVIEW_FS_CONTROLS_HIDE_MS, PREVIEW_DEFAULT_VOLUME, PREVIEW_PANEL_MIN_W, PREVIEW_PANEL_CHROME_H_EST, PREVIEW_VIDEO_ASPECT_DEFAULT, PANEL_MIN, EXPLORE_POPUP_Z, SEARCH_POPUP_Z, MAX_EXPLORE_POPUPS } from './layoutUtils';
import ChannelListIndexBadge from './components/ChannelListIndexBadge';
import ChannelParkedOutcomes from './components/ChannelParkedOutcomes';
import NeedleGlancePopup, { type NeedleGlanceState } from './components/NeedleGlancePopup';
import QueueTab from './components/QueueTab';
import ChannelList, { type ChannelLiveStatus } from './panels/ChannelList';
import SelectedChannelPanel from './panels/SelectedChannelPanel';
import UrlTabPanel, { type TrimEndpoint, type TrimPointerDetail, type TrimPointerKind } from './panels/UrlTabPanel';
import SettingsTab from './components/SettingsTab';
import BotGateBanner from './components/BotGateBanner';
import CookieInstallOffer from './components/CookieInstallOffer';
import { isFirstTime as isFirstTimeFlag } from './lib/firstTime';
import { directApiUrl } from './lib/directApi';
import { PanelResizeHandles, type ResizeEdge } from './explorePopupUtils';
import { shouldIgnorePlayerKeyEvent } from './keyboardUtils';
import { apiGet, apiPost, apiDelete } from './hooks/useApiClient';
import { forgetChannelAvatars, invalidateChannelAvatars, type AvatarPlatform } from './channelAvatars';
import { useDownloadQueue } from './hooks/useDownloadQueue';
import { useChannelLiveStatus } from './hooks/useChannelLiveStatus';
import { useChannelRefresh } from './hooks/useChannelRefresh';
import { useSettingsSync } from './hooks/useSettingsSync';
import { useViewportTier } from './useViewportTier';
import { usePreviewPlayer } from './hooks/usePreviewPlayer';
import { createPreviewHlsPlayer, type PreviewHlsErrorData, type PreviewHlsPlayer } from './hooks/previewHls';
import { useInstantPreview } from './hooks/useInstantPreview';
import { refreshInstantPreviews } from './instantPreview';
import { useDirectMSEPlayer } from './hooks/useDirectMSEPlayer';
import { youtubeIframeCommand, youtubeIframeListen } from './youtubeEmbed';
import { previewRetryAfterError, previewRetryMode, previewDeadlineVerdict, type PreviewRetryStage, type PreviewRetryState } from './previewRetry';
import { PreviewStartTimeout } from './previewStartTimeout';
import FrameToggle from './components/FrameToggle';
import FrameOverlay from './components/FrameOverlay';
import PanelResizer from './components/PanelResizer';
import LiveNowStrip, { type LiveNowChannel } from './LiveNowStrip';
import { applyA11y, normalizeA11y } from './a11yPrefs';
import DiskWarningPopup from './components/DiskWarningPopup';
import './styles/frame.css';
import {
  decodeFrameDragPayload,
  frameWindowKey,
  getFrameCellRect,
  parseFrameWindowKey,
  type FrameRect,
  type FrameWindowRef,
} from './frameLayout';
// ─── TYPES (migrated to src/types.ts) ───────────────

/** How long a list-VOD click waits for /api/video-info before opening the
 *  preview without it.
 *
 *  Measured 2026-10-13: with no deadline the open effect treated missing
 *  metadata as "not ready yet" forever, so when that fetch was slow or failed
 *  openPreview() was never called and the player never asked for a source -
 *  the video element stayed empty for 49 s with zero /api/preview/* requests.
 *  1500 ms leaves the fast path unchanged (info normally lands well under 1 s)
 *  and bounds the slow one; a preview needs neither duration nor trim bounds to
 *  start playing. */
const PREVIEW_OPEN_INFO_DEADLINE_MS = 1500;

/** Concurrent live players allowed at once (user requirement). */
const MAX_LIVE_POPUPS = 5;
/** Warm live sessions kept for clicks: the chain's three plus a hover warm, with
 *  headroom. A cap BELOW what the chain creates evicts what the chain just
 *  made, and the next chain key re-creates it — measured 2026-11-23 as 18-24
 *  creates for 14 tiles. An evicted entry is released server-side, so the cap
 *  is also the orphan-session bound. */
const LIVE_PREFETCH_CAP = 6;
/** Ladder IDs for the two floating archive-search popups — they share the
 *  popupZCounterRef rank ladder with players, so a clicked search popup
 *  climbs above every player and the two instances stack against each
 *  other. */
const ARCHIVE_SEARCH_POPUP_ID = 'archive-search';
const PREVIEW_SEARCH_POPUP_ID = 'preview-search';
/** Ladder ID for the floating Twitch clip mini-preview (VOD path) — it used
 *  to sit at a fixed EXPLORE_POPUP_Z + 200, which the unbounded rank counter
 *  eventually overtakes; a real ladder rank keeps it above every window at
 *  spawn and on every raise. */
const TWITCH_CLIP_POPUP_ID = 'twitch-clip-popup';

interface LivePopupItem {
  id: number;
  entry: ChannelLiveStatus['live'][number];
  /** All of the channel's live entries — the popup auto-advances through
   *  them when an entry's session fails/stalls (one attempt each). */
  entries: ChannelLiveStatus['live'];
  channelName: string;
  channel: SavedChannel | null;
  /** Opened from a tile's CHAT button — chat only, no video until armed. */
  chatOnly?: boolean;
}
const USE_MSE_DIRECT = import.meta.env.VITE_PREVIEW_MSE_DIRECT === "true";
// Expose the flag for e2e probes (see e2e/tests/preview-mse-direct.spec.ts).
(window as unknown as { __VITE_PREVIEW_MSE_DIRECT__?: boolean }).__VITE_PREVIEW_MSE_DIRECT__ = USE_MSE_DIRECT;

// ─── HELPERS ─────────────────────────────────────────────────────────────────


/** Let text fields, modifiers (Ctrl+A, etc.), and contenteditable keep native behavior. */

;

;


// ─── APP ─────────────────────────────────────────────────────────────────────

// The Channels grid polls live status with ONE request for every channel
// (/api/channels/live-status).
//
// The old per-channel wave — 39 '/api/channels/{id}/live' fetches, ceiling 2 in
// flight — is what made "clicked Canais, ~5s until the livestreams of all
// appeared": every request that crossed the 60s backend TTL WAITED on a
// platform fetch (Kick ~0.7s, Twitch ~2s, YouTube ~6s), so badges landed at
// roughly one per 2.5s and the browser's connection pool was full meanwhile.
// The batch endpoint answers from the disk-persisted cache and never waits, so
// the whole grid paints on the first response. The paired A/B that produced the
// old ceiling (uncapped 17.7s median click->playable vs 2.2s at ceiling 2) was
// about that wave's pool pressure; the wave is gone, so the lane is too.
// 3 was measured to be OVER the line the click can survive. With the wave
// running at 3 in flight, a card press took 3 755 ms before this file's yield
// existed and 3 113-3 307 ms after it, and one arm never reached a frame at
// all; at 2 the same press measured 1 286-1 372 ms (probe-card-vs-wave.mjs,
// 2026-11-07). A background freshness wave has no deadline; a click does.
const SYNC_MAX_IN_FLIGHT = 2;
// App-entry channel sync starts this long after the app opens. The sync used to
// wait for a click on the Channels tab "so entering the app stays network-quiet";
// the cost was that the first screen showed the PREVIOUS session's snapshot until
// the owner clicked. A delay keeps the boot quiet (the first previews get the
// connection pool) while still updating the grid without any interaction.
//
// 8000 -> 1500 (2026-10-22): the owner's complaint was that opening Canais right
// after boot showed a stale grid. 8s is most of the time it takes to decide the
// app is "loaded", so the sync landed after the click it was meant to preempt.
// The wave is capped at 2 in flight, and the live badges no longer share this
// path at all (one batch request), so 1.5s keeps boot quiet without letting the
// grid go stale behind the first click.
//
// RAISED 1500 -> 20000 (measured 2026-10-26). 1.5s was not "after the first
// click": the owner clicks the live strip the moment it paints, and the strip now
// paints at ~1.5s - the same instant the wave starts. The wave is 39 saved
// channels x (vods + clips + streams) = ~117 `/api/channel/videos` calls, each a
// yt-dlp channel extraction, and while it ran the API burned 31.2 CPU-seconds per
// 8 wall seconds with /api/health at 10,317 ms; a live click measured 24,990 ms
// to first frame and 7,654 ms in the gate. The grid is served from the persisted
// snapshot meanwhile, so freshness arriving 20s later costs the owner nothing,
// while a click that lands inside the wave costs seconds it cannot get back.
const CHANNEL_STARTUP_SYNC_DELAY_MS = 20000;
// The startup wave runs at a lower concurrency than the tab path (SYNC_MAX_IN_FLIGHT
// = 3): it is the only wave that shares the connection pool with a first-ever
// preview attach, and a mid-wave click measured 900ms at 3 vs 52-76ms with the
// wave drained. 2 keeps the grid filling while leaving headroom for the player.
const CHANNEL_STARTUP_SYNC_IN_FLIGHT = 2;

// Measurement seam: a paired A/B runs both arms on one page by writing
// window.__VODRIP_BG_LIMITS__ = { sync } before the sync runs.
// Absent (production), the caller's own ceiling is used verbatim — the startup
// path passes CHANNEL_STARTUP_SYNC_IN_FLIGHT (2), the tab path SYNC_MAX_IN_FLIGHT.
// The seam must reach BOTH, or a probe that forces a deep wave measures a wave
// the startup path never runs (measured 2026-11-07: with {sync: 8} the startup
// wave still opened at most 2 requests).
function syncMaxInFlight(fallback: number = SYNC_MAX_IN_FLIGHT): number {
  const raw = (window as unknown as { __VODRIP_BG_LIMITS__?: { sync?: unknown } }).__VODRIP_BG_LIMITS__;
  const value = raw ? Number(raw.sync) : NaN;
  return Number.isFinite(value) && value > 0 ? value : fallback;
}


// Measurement seam #2: a paired A/B on the yield itself.
// `window.__VODRIP_BG_LIMITS__ = { waveYield: false }` disables the pause so the
// same page can be measured with the wave competing (the pre-fix behaviour).
function waveYieldEnabled(): boolean {
  const raw = (window as unknown as { __VODRIP_BG_LIMITS__?: { waveYield?: unknown } }).__VODRIP_BG_LIMITS__;
  return !(raw && raw.waveYield === false);
}

// Defaults mirror backend models/schemas.py AppSettings so the Settings tab
// renders real content before the first GET /api/settings resolves.
const DEFAULT_SETTINGS: AppSettings = {
  download_folder: '',
  download_threads: 8,
  max_cache_mb: 512,
  throttle_kib: -1,
  ffmpeg_path: '',
  temp_folder: '',
  cache_dir: '',
  quality: '1080p',
  channel_kick_enabled: true,
  channel_twitch_enabled: true,
  channel_youtube_enabled: true,
  channel_content_filter: 'vods',
  start_with_windows: true,
  download_layout: 'typed',
  download_transcript_sidecar: true,
  download_transcript_sidecar_format: 'srt',
  experimental_ai_enabled: false,
  ai_api_key_set: false,
};

/** Main-preview panel default: CLOSED. The first tab is transcription; the
 * panel's own state selects it when the header opens the panel. */
export const PREVIEW_CHAT_DEFAULT_OPEN = false;

export default function App() {
  const viewportTier = useViewportTier();
  // Backend plugins are the source of truth; 404 (route not deployed) leaves
  // the mirrored catalog in localStorage in charge.
  useEffect(() => { void syncPluginsFromBackend(); }, []);
  // A disabled plugin hides its main-nav entry instead of greying it out.
  const archiveSearchPluginOn = usePlugin('archive-search');
  /** Subscribes so the tab bar re-renders the moment the plugin is switched
   *  off in Settings (tabsForPlugins itself reads the same store). */
  const channelsPluginOn = usePlugin('channels');
  /**
   * The live strip is the live-preview plugin's surface — its own blurb is
   * "vê de relance quem está ao vivo E abre a prévia na hora" — so it follows
   * the plugin like every other surface does (LivePlayerPopup already gates
   * the player the same way, commit 1b98e9d6: "turning a plugin off takes its
   * whole surface off the screen").
   *
   * MEASURED 2026-11-09, and this is the defect it closes: the strip was added
   * ungated on 2026-10-27, so a profile with `plugin_live_preview: false` still
   * painted three LIVE tiles; every click landed on EnablePluginPrompt and no
   * <video> ever entered the DOM (`tmp/probe_live_flag.mjs` ->
   * `first_frame_ms null`, falsifier live arms `NO MEDIA`). A tile that cannot
   * open a player is the "greyed-out button" the plugin model forbids, so with
   * the plugin off the strip is not on screen at all.
   */
  const livePreviewPluginOn = usePlugin('live-preview');
  // presence heartbeat: foreground 80% / background 40%
  useEffect(() => {
    let hb: number | null = null;
    const send = (fg: boolean) => fetch('/api/presence', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ foreground: fg }) }).catch(()=>{});
    const onVis = () => send(!document.hidden);
    document.addEventListener('visibilitychange', onVis);
    send(!document.hidden);
    hb = window.setInterval(() => send(!document.hidden), 30000);
    return () => { document.removeEventListener('visibilitychange', onVis); if (hb) clearInterval(hb); };
  }, []);
  const { t } = useI18n();
  const [tab, setTab] = useState<Tab>('url');

  // URL mode
  const [url, setUrl] = useState('');
  const [videoInfo, setVideoInfo] = useState<VideoInfo | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [videoInfoThumbFailed, setVideoInfoThumbFailed] = useState(false);

  // Per-media preview retry: which single media failed + how many retries
  // already failed, so the error banner's RETRY button escalates stage → full.
  const [previewRetry, setPreviewRetry] = useState<PreviewRetryState | null>(null);
  const previewRetryRef = useRef<PreviewRetryState | null>(null);
  const previewRetryingRef = useRef(false);
  // Bumping this re-runs the playback-attach effect (stage retry for the same session).
  const [previewRetryTick, setPreviewRetryTick] = useState(0);
  const setPreviewRetryBoth = useCallback((s: PreviewRetryState | null) => {
    previewRetryRef.current = s;
    setPreviewRetry(s);
  }, []);

  /** Terminal callback for the last user open, settled by the existing
   *  canplay/error funnels so the trail's ms covers click → first frame. */
  const previewOpenDoneRef = useRef<((ok: boolean) => void) | null>(null);
  /** Record which single media failed and at which stage. Keeps the per-media
   *  retry count so the NEXT RETRY click escalates stage retry → full pipeline. */
  const markPreviewError = useCallback((mediaUrl: string, stage: PreviewRetryStage) => {
    // Terminal timing event for a click that never reached a playable frame.
    // Every failure path in this component funnels through here, so one call
    // covers them all. markFailed itself ignores post-playable failures.
    previewTimingRef.current?.markFailed(`main:${stage}`);
    const settle = previewOpenDoneRef.current;
    if (settle) {
      previewOpenDoneRef.current = null;
      settle(false);
    }
    const wasRetry = previewRetryingRef.current;
    previewRetryingRef.current = false;
    setPreviewRetryBoth(previewRetryAfterError(previewRetryRef.current, mediaUrl, stage, wasRetry));
  }, [setPreviewRetryBoth]);

  // Download options
  const [quality, setQuality] = useState('source');
  const [downloadAsAudio, setDownloadAsAudio] = useState(false);
  const urlPlatform = detectUrlPlatform(url);
  const [trimStartSec, setTrimStartSec] = useState(0);
  const [previewMetaDurationSec, setPreviewMetaDurationSec] = useState(0);
  const [trimEndSec, setTrimEndSec] = useState(3600);
  const [trimPanelHeight, setTrimPanelHeight] = useState(0);
  /** Wheel zoom for the preview trim rail — 1 = full duration visible. */
  const [previewTrimZoom, setPreviewTrimZoom] = useState(1);
  /** Window centre as a fraction (0..1) of the full duration. */
  const [previewTrimAnchorFrac, setPreviewTrimAnchorFrac] = useState(0.5);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewSessionId, setPreviewSessionId] = useState<string | null>(null);
  const [previewPlayback, setPreviewPlayback] = useState<{
    url: string;
    kind: 'hls' | 'progressive';
    variantHeights?: number[];
    qualityLabels?: string[];
    activeHeight?: number;
  } | null>(null);
  const [previewVideoLoading, setPreviewVideoLoading] = useState(false);
  const [previewBuffering, setPreviewBuffering] = useState(false);
  const [previewVideoReady, setPreviewVideoReady] = useState(false);
  const [previewYoutubeEmbedUrl, setPreviewYoutubeEmbedUrl] = useState<string | null>(null);
  const previewYoutubeIframeRef = useRef<HTMLIFrameElement>(null);
  const previewVideoLoadingRef = useRef(false);
  const previewVideoReadyRef = useRef(false);
  /** Hard bound for the 'Starting…' phase — see PreviewStartTimeout. */
  const previewStartTimeoutRef = useRef<PreviewStartTimeout | null>(null);
  // Bounded re-attach budget for a progressive source that failed while the
  // server was still muxing it. Reset by the attach effect on every new session.
  const progressiveErrorRetriesRef = useRef(0);
  const [previewPlaying, setPreviewPlaying] = useState(false);
  const [previewMuted, setPreviewMuted] = useState(false);
  // Audible only once the first frame is actually PLAYING. `play()` on an
  // unmuted element is the one call Chromium's autoplay policy can refuse, and
  // the refusal costs a rejected promise plus a second play() (instrumented as
  // `play_rejected_muted`). A muted start cannot be refused, and the element
  // goes audible on the same `playing` event that ends the spinner.
  const [previewAudible, setPreviewAudible] = useState(false);
  const [previewVolume, setPreviewVolume] = useState(PREVIEW_DEFAULT_VOLUME);
  const [previewFullscreen, setPreviewFullscreen] = useState(false);
  const [previewFsControlsVisible, setPreviewFsControlsVisible] = useState(true);
  const [previewQualityMenuOpen, setPreviewQualityMenuOpen] = useState(false);
  const [channelVodPanelOpen, setChannelVodPanelOpen] = useState(false);
  const [previewChannelBadge, setPreviewChannelBadge] = useState<ChannelPreviewBadge | null>(null);
  const [previewTrimStart, setPreviewTrimStart] = useState(0);
  const [previewTrimEnd, setPreviewTrimEnd] = useState(3600);
  /** Twitch clip editor open — transient notice shown in the transport row. */
  const [clipOpenNotice, setClipOpenNotice] = useState<{ kind: 'error' | 'ok'; text: string } | null>(null);
  /** Twitch clip mini-preview (VOD path) — opened at the current playhead,
   * centred on the user's typed trim range when one is set. */
  const [twitchClipPopup, setTwitchClipPopup] = useState<{
    url: string;
    broadcasterLogin: string;
    vodId: string;
    playheadSec: number;
    vodDurationSec: number;
    anchorRange?: { start: number; end: number };
    reuseSession?: { sessionId: string; trimTimeline: boolean } | null;
  } | null>(null);
  const clipOpenNoticeTimerRef = useRef<number | null>(null);
  /** Main-preview chat open state (header toggle). The chat FLOATS over the
   *  video (see data-preview-chat-overlay), so no layout footprint is
   *  tracked. Starts closed; reset on close so the next preview also starts
   *  closed. */
  const [previewChatOpen, setPreviewChatOpen] = useState(PREVIEW_CHAT_DEFAULT_OPEN);
  // The whole-broadcast chat heatmap sits under the player when open: it is
  // the fastest way from an 11 h VOD to its 20 interesting minutes, and it is
  // opt-in so the URL card keeps its space for people who don't want it.
  /** Load start of the current preview session — any user unpause at/after
   *  this timestamp suppresses the load-complete auto-pause. */
  const previewLoadSinceRef = useRef(0);
  /** The main preview's audio-focus callback: MUTES it, never pauses it (see
   *  previewPlaybackBus). Declared with the other refs because the playback
   *  effect's canplay handler claims focus through it. */
  const previewSilenceRef = useRef<() => void>(() => {});
  const previewVideoRef = useRef<HTMLVideoElement>(null);
  const previewPlayheadRef = useRef<HTMLDivElement>(null);
  const previewCurrentTimeRef = useRef(0);
  const previewTimeUiRef = useRef(0);
  const vodDurationSecRef = useRef(0);
  const previewContainerRef = useRef<HTMLDivElement>(null);
  const previewControlsRef = useRef<HTMLDivElement>(null);
  const previewHlsRef = useRef<Hls | null>(null);
  const previewIsLiveRef = useRef(false);
  const previewVolumeRef = useRef(PREVIEW_DEFAULT_VOLUME);
  const previewFsHideTimerRef = useRef<number | null>(null);
  const previewInitialSeekDoneRef = useRef(false);
  const previewInitialPlayDoneRef = useRef(false);
  const previewSuppressPlayRef = useRef(false);
  /** Monotonic generation counter — increment to cancel in-flight openPreview. */
  const previewGenRef = useRef(0);
  const previewClipRelativeRef = useRef(false);
  /** YouTube window-HLS — HLS timeline is chunk-relative (see previewWindowHlsMuxStartRef). */
  const previewTrimTimelineRef = useRef(false);
  /** YouTube window-HLS chunk offset — local timeline 0 = mux_start on VOD. */
  const previewWindowHlsMuxStartRef = useRef(0);
  const previewWindowHlsMuxEndRef = useRef(0);
  /** Long-VOD moving window: VOD second of the window's first segment, and its
   *  media length. Exact once a slide returned them (server tag). */
  const previewLongVodWindowStartRef = useRef(0);
  const previewLongVodWindowSpanRef = useRef(0);
  const previewSeekInflightRef = useRef(0);
  const previewSeekLockedRef = useRef(false);
  const previewRecoveryTimerRef = useRef<number | null>(null);
  const previewBufferingClearRef = useRef<(() => void) | null>(null);
  const fetchVideoInfoGenRef = useRef(0);
  /** URL that current videoInfo / trim sliders belong to — gates Watch Preview. */
  const [videoInfoUrl, setVideoInfoUrl] = useState<string | null>(null);
  /** in-memory VideoInfo cache. Avoids re-fetching the same URL when
   *  the user pastes/types it again. Bounded to 32 entries (LRU-ish). */
  const videoInfoCacheRef = useRef<Map<string, VideoInfo>>(new Map());
  /** Cancels debounced YouTube metadata prefetch when URL changes. */
  const youtubePrefetchGenRef = useRef(0);
  /** debounce URL warm so every keystroke doesn't fire a network call. */
  const urlWarmTimerRef = useRef<number | null>(null);
  const channelsScrollRef = useRef<HTMLDivElement>(null);
  /** True while a preview is active (loaded or loading) — blocks re-clicks. */
  const previewStartedRef = useRef(false);
  /** URL currently loaded in the preview player (may differ from `url` while browsing channel VODs). */
  const previewLoadedUrlRef = useRef<string | null>(null);
  const previewTrimStartRef = useRef(0);
  const previewTrimEndRef = useRef(3600);
  const previewSessionMetaRef = useRef<{
    variantHeights: number[];
    qualityLabels?: string[];
    activeHeight: number;
    /** Quality policy: YouTube session resolved without user auth — 360p only. */
    anonymous?: boolean;
    /** True for create_live_session sessions (live popup) — YouTube live tiers allowed. */
    isLive?: boolean;
    /** WS-3: detected channel language from the session response ('' = unknown). */
    channelLanguage?: string;
  } | null>(null);
  /** Menu selection — may exceed on-screen playback height until fullscreen. */
  const previewRequestedHeightRef = useRef(0);
  const previewAppliedHeightRef = useRef(0);
  /** FALSE until the FIRST frame of this preview has been shown. While it is
   *  false the player is pinned to the LOWEST rung, and only after the first
   *  frame does the ABR get the captured default.
   *
   *  WHY (measured 2026-10-30, this box, Twitch VOD 2913537299): the warm and
   *  the player both opened 1280x720 (`/resource?id=a60dfed8...`, BANDWIDTH
   *  3417758 = a 4.33 MB ten-second fragment). Every server leg answered in
   *  0-31 ms (`path=prefetch_hit`) and `canplay` still landed 3.6 s after
   *  `session_ready` — the cost is appending and decoding that first fragment
   *  under load. The same ladder carries 480p (1.44 Mbps) and 360p (0.71 Mbps);
   *  a preview's first second does not need 720p, and every fast-start player
   *  (YouTube included) opens on the cheapest rung and climbs. */
  const previewFirstFrameSeenRef = useRef(false);
  /** Set by the preview effect so the first-frame handler can re-apply the
   *  captured default rung without re-running the effect. */
  const previewApplyDefaultLevelRef = useRef<(() => void) | null>(null);
  const previewExtractSourceRef = useRef('');
  const previewSessionIdRef = useRef<string | null>(null);
  /** Published by the playback effect: what to do when the SESSION itself is gone. */
  const sessionGoneRef = useRef<((reason: string) => void) | null>(null);
  /** YouTube Extract Info — session created in parallel so Watch Preview attaches instantly. */
  const previewSessionPrefetchRef = useRef<{
    url: string;
    session: PreviewSessionResponse;
  } | null>(null);
  /** Live session pre-warm — created on channel hover, consumed by LivePlayerPopup on mount. */
  /** URLs whose strip pre-warm POST is in flight (one POST per tile per strip). */
  const liveStripWarmInFlightRef = useRef<Set<string>>(new Set());
  // Which tile set the strip warm chain owns; see the effect below.
  const liveStripWarmChainRef = useRef<{ key: string; cancelled: boolean } | null>(null);
  /** Live session pre-warm — created by the strip's render chain and by
   *  channel hover, consumed by LivePlayerPopup on open. Keyed by master URL so
   *  a click JOINs the create already on the wire instead of issuing a second
   *  one (see the prop's note: four concurrent creates cost the browser
   *  5.7-6.4 s each, measured 2026-11-23). Values may be in-flight promises. */
  const liveSessionPrefetchRef = useRef<LivePrefetchMap>(new Map());
  /** URL currently being warmed by prefetchLiveSession — an in-flight guard so
   *  a hover storm on one channel issues one POST, not N. */
  const livePrefetchInFlightRef = useRef<string | null>(null);
  /** URL of the last VOD clicked in a list — auto-opens the main preview once its info loads. */
  const autoOpenPreviewPendingRef = useRef<string | null>(null);
  /**
   * When the last list-VOD click happened.
   *
   * The open effect must let metadata DELAY the preview, never veto it: with no
   * timestamp it could not tell "the info fetch is still running" from "the info
   * fetch will never land", and chose to wait forever. Measured 2026-10-13: the
   * video element stayed empty for 49 s and not one /api/preview/* request was
   * ever made.
   */
  const autoOpenPreviewClickedAtRef = useRef<number>(0);
  // The deadline in the effect below only ran when a DEPENDENCY changed, and
  // the slow case it exists for changes none of them until the fetch finally
  // lands: measured 2026-10-30, pasting https://www.twitch.tv/videos/2912677493
  // spent 4 993 ms in the extract and then opened, so the 1 500 ms deadline had
  // no timer behind it at all. One shot per click, cleared when it fires.
  const autoOpenPreviewDeadlineTimerRef = useRef<number | null>(null);

  /**
   * The URL card's own metadata wait, bounded the same way (§86).
   *
   * The WATCH PREVIEW button used to stay DISABLED until /api/video-info landed,
   * so the card's extract was a hard gate on the click itself: measured
   * 2026-10-30 on a cold paste, `url:card` spent 3 629-4 993 ms in the extract
   * before the button could even be pressed. That is the same defect the effect
   * above documents for list VODs - metadata may DELAY a preview, never VETO it
   * - and a preview needs neither the duration nor the trim bounds to start.
   * After the same deadline the button enables and openPreview() runs without
   * the info, which is exactly what the effect already does on its own clock.
   */
  const [urlInfoDeadlinePassed, setUrlInfoDeadlinePassed] = useState(false);
  useEffect(() => {
    setUrlInfoDeadlinePassed(false);
    if (!url.trim()) return;
    const timer = window.setTimeout(
      () => setUrlInfoDeadlinePassed(true),
      PREVIEW_OPEN_INFO_DEADLINE_MS,
    );
    return () => window.clearTimeout(timer);
  }, [url]);
  /** Bumped on every list-VOD click so re-clicking the already-active VOD re-fires the auto-open effect. */
  const [autoOpenPreviewTick, setAutoOpenPreviewTick] = useState(0);
  const previewTimingRef = useRef<PreviewTiming | null>(null);
  /**
   * Metadata backfill waiting for the first frame. Set when a YouTube preview
   * opens with an unknown duration, drained by `onCanPlay`, and fired anyway
   * after 4 s so a preview that never plays still fills its trim slider.
   */
  const previewMetaBackfillRef = useRef<(() => void) | null>(null);
  const previewSeekDebounceRef = useRef<number | null>(null);
  const previewPlaybackKindRef = useRef<'hls' | 'progressive'>('progressive');
  const previewPendingSeekSecRef = useRef<number | null>(null);
  /** Position carried from the explore popup's handoff — replayed when the
   *  player flips ready if the 500ms attempt landed too early (non-YouTube
   *  paths drop a not-ready seek silently). */
  const handoffSeekSecRef = useRef<number | null>(null);
  const previewSeekTargetRef = useRef<number | null>(null);
  const previewCachedProgressiveRef = useRef(false);
  // ── Shared preview hook (quality state machine) ──────────────────────────
  const {
    previewLevels,
    qualityLevel: previewQualityLevel,

    syncPlaybackToViewport: syncPreviewPlaybackToViewport,
    applyQuality: applyPreviewQuality,
    setPreviewLevels,
    setQualityLevel: setPreviewQualityLevel,
    setHlsRef,
    syncHlsLevels: syncPreviewHlsLevels,
    prefetchNextSegments,
  } = usePreviewPlayer({
    videoRef: previewVideoRef,
    playback: previewPlayback,
    sessionId: previewSessionId,
    isClipPreview: isClipUrl(url.trim()),
    isYoutubePreview: urlPlatform === 'youtube',
    containerRef: previewContainerRef,
    trimStart: previewTrimStartRef.current,
    trimTimelineRef: previewTrimTimelineRef,
    onPreviewError: (msg: string) => {
      if (msg) {
        setError(msg);
        markPreviewError(url.trim(), 'playback');
      }
    },
  });

  // Direct MSE player for YouTube window-HLS (opt-in via VITE_PREVIEW_MSE_DIRECT).
  const msePlayer = useDirectMSEPlayer(previewVideoRef);
  const msePlayerRef = useRef<typeof msePlayer | null>(null);
  const mseActiveRef = useRef(false);
  msePlayerRef.current = msePlayer;

  // Instant preview: if the opened VOD has a local 6s clip, play it right away
  // (overlay) while the remote session boots; hand off when the remote is ready.
  const instantPreview = useInstantPreview({
    url: previewLoadedUrlRef.current ?? url.trim(),
    active: previewOpen,
    remoteReady: previewVideoReady,
    startSec: previewTrimStart,
  });

  useEffect(() => {
    previewPlaybackKindRef.current = previewPlayback?.kind ?? 'progressive';
  }, [previewPlayback?.kind]);

  const previewSessionHandoffRefs = {
    trimTimelineRef: previewTrimTimelineRef,
    windowHlsMuxStartRef: previewWindowHlsMuxStartRef,
    windowHlsMuxEndRef: previewWindowHlsMuxEndRef,
    extractSourceRef: previewExtractSourceRef,
    pendingSeekSecRef: previewPendingSeekSecRef,
    cachedProgressiveRef: previewCachedProgressiveRef,
    sessionMetaRef: previewSessionMetaRef,
  };

  const applyPreviewSessionRefresh = useCallback((res: PreviewSessionResponse) => (
    previewSessionRefreshHandoff(
      previewLoadedUrlRef.current ?? url.trim(),
      res,
      previewSessionHandoffRefs,
      setPreviewPlayback,
      () => previewVideoRef.current?.currentTime ?? 0,
    )
  ), [url]);

  const previewNeedleRailRef = useRef<HTMLDivElement>(null);
  const [needleGlance, setNeedleGlance] = useState<NeedleGlanceState | null>(null);
  const [downloadConfirmOpen, setDownloadConfirmOpen] = useState(false);
  const [downloadFilename, setDownloadFilename] = useState('');
  const [dlIncludeTranscript, setDlIncludeTranscript] = useState(true);
  /** Explicit 'Download chat history (.txt)' toggle on the confirm form.
   *  Chat sidecar bounds follow the chat-section markers when set, else the
   *  download's trim range (backend falls back); unchecked = no chat sidecar. */
  const [dlIncludeChat, setDlIncludeChat] = useState(true);
  /** Chat start/end markers lifted from the main preview's chat panel —
   *  when set, the next download of the previewed video also writes a
   *  <media>.chat.txt covering [start, end] (no timestamps, user: message).
   *  Reset when the previewed video changes (markers belong to one video). */
  const [chatStartSec, setChatStartSec] = useState<number | null>(null);
  const [chatEndSec, setChatEndSec] = useState<number | null>(null);
  const handleChatMarkersChange = useCallback((m: ChatMarkers) => {
    setChatStartSec(m.start);
    setChatEndSec(m.end);
  }, []);
  /** Same markers per recorded Twitch clip slug — set in QueueTab's clip
   *  chat viewer, applied when that clip is downloaded (its chat lives
   *  under the source VOD id, which the clip's download URL resolves to). */
  const [clipChatMarkers, setClipChatMarkers] = useState<Record<string, ChatMarkers>>({});
  const handleClipChatMarkersChange = useCallback((slug: string, m: ChatMarkers) => {
    setClipChatMarkers((prev) => ({ ...prev, [slug]: m }));
  }, []);
  /** Chat range carried from the explore popup's handoff. Applied by the
   *  effect below (after the video-switch clear), not synchronously in the
   *  handoff: switching the previewed video clears chatStartSec/chatEndSec
   *  after commit, so a synchronous write would be wiped. The tick forces a
   *  re-run even when the handoff reuses the already-loaded video. */
  const carriedChatMarkersRef = useRef<ChatMarkers | null>(null);
  const [carriedChatMarkersTick, setCarriedChatMarkersTick] = useState(0);
  const trimStartSecRef = useRef(0);
  const trimEndSecRef = useRef(3600);
  const trimDragOriginRef = useRef(0);
  /** URL for which the user manually picked a download quality. When a
   *  re-extract/refresh runs for the SAME url, the auto-set to the best
   *  available tier must NOT clobber that pick (fixes downloads silently
   *  switching quality after the user chose it in the VOD trim panel). */
  const qualityUserTouchedUrlRef = useRef<string | null>(null);
  const trimPanelResizeRef = useRef<{ startY: number; startHeight: number } | null>(null);
  const previewOpenRef = useRef(false);
  /** True while dragging URL trim sliders or preview in/out needles. */
  const trimDragActiveRef = useRef(false);
  /** Opposite trim endpoint pinned for the duration of a URL slider drag. */
  const urlTrimDragPinRef = useRef<{
    which: 'in' | 'out';
    fixedStart: number;
    fixedEnd: number;
  } | null>(null);
  const urlTrimPointerRef = useRef({ x: 0, y: 0 });
  const lastUrlTrimEndpointRef = useRef<'in' | 'out'>('in');
  const lastPreviewTrimEndpointRef = useRef<'in' | 'out'>('out');
  const [lastUrlTrimEndpoint, setLastUrlTrimEndpoint] = useState<'in' | 'out'>('in');
  const [lastPreviewTrimEndpoint, setLastPreviewTrimEndpoint] = useState<'in' | 'out'>('out');

  // Channel explore players (up to 5 floating popups)
  const [explorePopups, setExplorePopups] = useState<{ id: string; vod: ExplorePopupVod; layoutIndex: number }[]>([]);
  const [localFilePopups, setLocalFilePopups] = useState<LocalFilePopupItem[]>([]);
  const [archiveSearchOpen, setArchiveSearchOpen] = useState(false);
  /** Session counters: archive search hits opened per platform (0-init).
   *  Multi-platform hits open the LEAST-used platform so playback spreads
   *  across the mirrors of a canonical VOD (the backend balances
   *  transcription extraction; this balances playback). */
  const [searchOpenCounts, setSearchOpenCounts] = useState<Record<string, number>>({});
  /** Per-video scope for the archive search popup (SEARCH THIS VIDEO). */
  const [archiveSearchScope, setArchiveSearchScope] = useState<{ videoId: string; title: string } | null>(null);
  /** Channel scope (comma-joined slugs) for the archive search popup — set
   *  by the per-channel Search action in the channel list row. */
  const [archiveSearchChannel, setArchiveSearchChannel] = useState<string | null>(null);
  const openChannelSearch = useCallback((ch: SavedChannel) => {
    // The dropdown options carry LOWERCASED slugs (ArchiveSearchPopup's
    // channelOptions), so the seed must be lowercased too or the <select>
    // matches no option and paints "ALL CHANNELS" while the filter state is
    // actually scoped — the owner's "abre em todos os canais".
    const slugs = [ch.twitchSlug, ch.kickSlug, ch.youtubeSlug]
      .map((s) => (s || '').trim().toLowerCase())
      .filter(Boolean);
    // A channel search is not a video search: a leftover SEARCH THIS VIDEO
    // scope would keep the popup pinned to one video and hide the channel.
    setArchiveSearchScope(null);
    setArchiveSearchChannel(slugs.join(',') || null);
    setArchiveSearchOpen(true);
    bringPopupToFront(ARCHIVE_SEARCH_POPUP_ID);
  }, []);
  /** Floating archive-search popup anchored to the main preview panel
   *  (SEARCH THIS VIDEO / SEARCH ARCHIVE). Floating — never part of the
   *  panel row — so opening it cannot move or resize the panels. */
  const [previewSearchOpen, setPreviewSearchOpen] = useState(false);
  /** Seed position computed from the preview panel rect at open time. */
  const previewSearchAnchorRef = useRef<PanelPos | null>(null);
  /** Monotonic z-ranks for ALL floating player popups (explore, live,
   *  local-file). zIndex = EXPLORE_POPUP_Z + rank — the last pointer-down
   *  wins across types, so any player can be dragged above any other. */
  const [popupZOrder, setPopupZOrder] = useState<Record<string, number>>({});
  // The bottom-right frame control must stay clickable when a floating player
  // covers it. The old z 50 lost to every popup (EXPLORE_POPUP_Z = 9999 plus
  // rank); a fixed LIVE_POPUP_ACTIVE_Z loses once the monotonic rank passes 5.
  // One above the CURRENT maximum rank keeps it on top without raising modals.
  const frameToggleZ = EXPLORE_POPUP_Z + Math.max(0, ...Object.values(popupZOrder)) + 1;
  /** Per-explore-pane SILENCE callbacks (see previewPlaybackBus): calling one
   *  mutes that pane, it never pauses it. */
  const exploreSilenceMapRef = useRef(new Map<string, () => void>());
  const popupZCounterRef = useRef(0);
  // User focus (the owner's "pause the others when the user interacts with
  // one"): the worker restricts transcribe claims to the VOD the user is
  // watching RIGHT NOW. Driven off the popup ladder rather than the open
  // handlers so every way in — channel list, archive search, mirror picking —
  // is covered by the one seam, and following the z-rank means clicking an
  // older window up front moves the pause with it.
  const archiveFocusCandidates = useMemo(
    () => explorePopups.map((p) => ({ id: p.id, platform: p.vod.platform, videoId: p.vod.videoId })),
    [explorePopups],
  );
  useArchiveFocusSignal(archiveFocusCandidates, popupZOrder);
  const [initialPanelLayout] = useState(loadPanelLayout);
  // Frame mode: bottom-right fixed checkbox, persists to localStorage vodrip.ui.frameMode
  const [frameMode, setFrameMode] = useState<boolean>(() => {
    try { const v = localStorage.getItem('vodrip.ui.frameMode'); return v === '1' || v === 'true'; } catch { return false; }
  });
  useEffect(() => { try { localStorage.setItem('vodrip.ui.frameMode', frameMode ? '1' : '0'); } catch {} }, [frameMode]);
  // Frame cell contents: which floating window occupies each grid cell.
  // Carries the window FAMILY as well as its id — a bare id string could only
  // ever describe an explore popup, which is why live players could not snap.
  const [frameCellContents, setFrameCellContents] = useState<(FrameWindowRef | null)[]>(Array(6).fill(null));
  const pendingFrameDropRef = useRef<{ index: number; url: string } | null>(null);
  const [frameLayoutTick, setFrameLayoutTick] = useState(0);
  useEffect(() => {
    if (!frameMode) return;
    const onResize = () => setFrameLayoutTick((t) => t + 1);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [frameMode]);

  /**
   * Cell rects keyed by window key — MEMOIZED, one object per cell.
   *
   * This is the fix for "snaps, then springs back": the rect used to be a
   * fresh object literal built inline on every App render, and it was a
   * dependency of each window's pin effect, so every timeupdate / chat tick /
   * quality change re-ran the pin and re-wrote the position.
   */
  const frameSnapRects = useMemo(() => {
    void frameLayoutTick; // re-read window.innerWidth/innerHeight after a resize
    const map = new Map<string, FrameRect>();
    frameCellContents.forEach((entry, i) => {
      if (entry) map.set(frameWindowKey(entry.kind, entry.id), getFrameCellRect(i));
    });
    return map;
  }, [frameCellContents, frameLayoutTick]);

  const assignWindowToFrameCell = useCallback((index: number, ref: FrameWindowRef) => {
    setFrameCellContents((prev) => {
      const next = prev.map((c) => (
        c && frameWindowKey(c.kind, c.id) === frameWindowKey(ref.kind, ref.id) ? null : c
      ));
      next[index] = ref;
      return next;
    });
  }, []);

  /** Release a window from whichever cell holds it (a drag started on it). */
  const unsnapFrameWindow = useCallback((key: string) => {
    setFrameCellContents((prev) => prev.map((c) => (
      c && frameWindowKey(c.kind, c.id) === key ? null : c
    )));
  }, []);

  const [previewPanelWidth, setPreviewPanelWidth] = useState(initialPanelLayout.previewPanelWidth);
  const [previewVideoAspect, setPreviewVideoAspect] = useState(PREVIEW_VIDEO_ASPECT_DEFAULT);
  const [urlAsidePanelSize, setUrlAsidePanelSize] = useState(initialPanelLayout.urlAside);
  const [mainPanelSize, setMainPanelSize] = useState(initialPanelLayout.main);
  const previewPanelWidthRef = useRef(initialPanelLayout.previewPanelWidth);
  const previewVideoAspectRef = useRef(PREVIEW_VIDEO_ASPECT_DEFAULT);
  const previewChromeHRef = useRef(PREVIEW_PANEL_CHROME_H_EST);
  // lock the preview container height across refetch/aspect changes.
  // The CSS `aspect-ratio` would re-derive the height from the new video aspect
  // on every metadata load, collapsing a 16:9 panel to a square when the next
  // video is 1:1. Storing the picked height in a ref and using it as explicit
  // `height` keeps the panel size the user chose — previewContainerHeight caps
  // it so a landscape panel never becomes taller than wide, applied at
  // render/DOM-apply time (the ref itself is only written by preview drags),
  // so a sibling squeeze shrinks the panel transiently and the picked height
  // returns when the width grows back. Upgrade: persist this to
  // loadPanelLayout so the height survives reloads.
  const previewPanelHeightRef = useRef(0);
  const urlAsidePanelSizeRef = useRef(initialPanelLayout.urlAside);
  const mainPanelSizeRef = useRef(initialPanelLayout.main);
  /**
   * User-owned widths: the width each panel last had when the user dragged IT.
   * Sibling squeezes never write here, so the next drag restores the row to the
   * user's shapes instead of latching the squeezed (thin) widths forever.
   * Persisted via `owned` so the restore target survives reloads.
   */
  const preferredDragRef = useRef<{ preview: number; urlAside: number; main: number }>(
    userOwnedWidthsFrom(initialPanelLayout),
  );
  /**
   * User-owned heights: the height each center panel last had when the user
   * dragged ITS south edge. Preview-driven row sync (syncRowHeightsToPreview)
   * falls back to these when the preview shrinks instead of ratcheting at the
   * tall value forever. Seeded from the stored height capped at the panel's
   * aspect-consistent height, so heights ratcheted by the pre-fix one-way sync
   * heal toward the default shape on load; a deliberate in-session S-edge drag
   * overwrites the seed.
   */
  const ownedPanelHeightRef = useRef<{ urlAside: number; main: number }>({
    urlAside: ownedPanelHeightSeed('urlAside', initialPanelLayout.urlAside.w, initialPanelLayout.urlAside.h),
    main: ownedPanelHeightSeed('main', initialPanelLayout.main.w, initialPanelLayout.main.h),
  });
  /** Previous previewOpen, for the open→closed height-restore transition. */
  const prevPreviewOpenRef = useRef(previewOpen);
  const previewPanelRef = useRef<HTMLDivElement>(null);
  const previewRowRef = useRef<HTMLDivElement>(null);
  const previewColHRef = useRef(0);
  const urlAsidePanelRef = useRef<HTMLDivElement>(null);
  const mainPanelRef = useRef<HTMLDivElement>(null);
  const panelLayoutPersistReadyRef = useRef(false);
  const panelLayoutSaveTimerRef = useRef<number | null>(null);

  const restorePanelLayout = useCallback((pl: PersistedPanelLayout) => {
    const fallback = defaultPanelLayout();
    const clampedUrl = sanitizeStoredPanelSize(pl.urlAside, fallback.urlAside, 'urlAside');
    const clampedMain = sanitizeStoredPanelSize(pl.main, fallback.main, 'main');
    const clampedPreviewW = clampLayoutNumber(
      pl.previewPanelWidth,
      PREVIEW_PANEL_MIN_W,
      panelMaxW(),
      fallback.previewPanelWidth,
    );
    // Heal layouts corrupted by the pre-owned resize bug (panels parked at
    // their minimum are squeeze artifacts): owned widths reset to the default
    // shape, and min-parked visual widths grow back when the row has slack.
    const healed = healSqueezedPanelLayout({
      previewPanelWidth: clampedPreviewW,
      urlAside: clampedUrl,
      main: clampedMain,
      livePanelWidth: pl.livePanelWidth ?? fallback.livePanelWidth,
      owned: pl.owned,
    });
    // Repair VERY inconsistent rows persisted by the pre-fix persist bug
    // (squeezed runtime widths saved as the preferred widths) — same guard as
    // loadPanelLayout, so the backend-synced layout heals at boot too.
    const repaired = repairInconsistentPanelLayout(healed);
    // Preferred (dragged) widths are restored from storage as-is, within hard caps.
    // Runtime viewport clamps happen via effectiveLayoutFromPreferred each render.
    // No localStorage write here — the user's stored preferred widths must survive.
    previewPanelWidthRef.current = repaired.previewPanelWidth;
    urlAsidePanelSizeRef.current = repaired.urlAside;
    mainPanelSizeRef.current = repaired.main;
    setPreviewPanelWidth(repaired.previewPanelWidth);
    setUrlAsidePanelSize(repaired.urlAside);
    setMainPanelSize(repaired.main);
    preferredDragRef.current = userOwnedWidthsFrom(repaired);
    ownedPanelHeightRef.current = {
      urlAside: ownedPanelHeightSeed('urlAside', repaired.urlAside.w, repaired.urlAside.h),
      main: ownedPanelHeightSeed('main', repaired.main.w, repaired.main.h),
    };
  }, []);

  // Persist the USER-PREFERRED widths (preferredDragRef), never the runtime
  // row: preview-open sibling squeezes and small-viewport clamps live only in
  // the runtime layer (state/refs) and must not be saved as the visual
  // widths — otherwise a squeezed close loads squeezed on the next boot.
  // Heights stay runtime as today (viewport-coupled by design).
  const readCurrentPanelLayout = useCallback((): PersistedPanelLayout => {
    const preferred = preferredDragRef.current;
    return {
      previewPanelWidth: preferred.preview,
      urlAside: { w: preferred.urlAside, h: urlAsidePanelSizeRef.current.h },
      main: { w: preferred.main, h: mainPanelSizeRef.current.h },
      owned: { ...preferred },
    };
  }, []);

  const flushPanelLayoutToBackend = useCallback(() => {
    if (!panelLayoutPersistReadyRef.current) return;
    const layout = readCurrentPanelLayout();
    persistPanelLayout(layout);
    if (panelLayoutSaveTimerRef.current) {
      window.clearTimeout(panelLayoutSaveTimerRef.current);
      panelLayoutSaveTimerRef.current = null;
    }
    const body = JSON.stringify({ panel_layout: layout });
    try {
      void fetch('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body,
        keepalive: true,
      });
    } catch {
      apiPost('/api/settings', { panel_layout: layout }).catch(() => {});
    }
  }, [readCurrentPanelLayout]);

  useEffect(() => {
    const win = window as Window & {
      __vodripFlushPanelLayout?: () => void;
      __vodripReadPanelLayout?: () => PersistedPanelLayout;
    };
    win.__vodripFlushPanelLayout = flushPanelLayoutToBackend;
    win.__vodripReadPanelLayout = readCurrentPanelLayout;
    const onPageHide = () => flushPanelLayoutToBackend();
    window.addEventListener('pagehide', onPageHide);
    return () => {
      delete win.__vodripFlushPanelLayout;
      delete win.__vodripReadPanelLayout;
      window.removeEventListener('pagehide', onPageHide);
    };
  }, [flushPanelLayoutToBackend, readCurrentPanelLayout]);

  // Persist main layout panels (preview / URL aside / main card) — not channel explore popups.
  // localStorage write is gated by panelLayoutPersistReadyRef so the mount/restore path
  // (which setState'd from loadPanelLayout) does NOT immediately overwrite the stored
  // preferred widths.
  useEffect(() => {
    if (!panelLayoutPersistReadyRef.current) return;
    // Write the user-preferred widths, not the runtime visual widths — the
    // runtime row carries preview-open squeezes and viewport clamps that must
    // never be persisted as the restore shape (see readCurrentPanelLayout).
    // Heights stay runtime as today (viewport-coupled; F2 close-restore).
    const preferred = preferredDragRef.current;
    persistPanelLayout({
      previewPanelWidth: preferred.preview,
      urlAside: { w: preferred.urlAside, h: urlAsidePanelSize.h },
      main: { w: preferred.main, h: mainPanelSize.h },
      owned: { ...preferred },
    });
    if (panelLayoutSaveTimerRef.current) {
      window.clearTimeout(panelLayoutSaveTimerRef.current);
    }
    // Debounced reconciler for state-driven changes; serializes the latest
    // refs (incl. `owned`) via the keepalive flush so an in-flight POST
    // survives navigation. Drag-end calls flushPanelLayoutToBackend() directly.
    panelLayoutSaveTimerRef.current = window.setTimeout(() => {
      flushPanelLayoutToBackend();
    }, 400);
    return () => {
      if (panelLayoutSaveTimerRef.current) {
        window.clearTimeout(panelLayoutSaveTimerRef.current);
      }
    };
  }, [previewPanelWidth, urlAsidePanelSize, mainPanelSize, flushPanelLayoutToBackend]);

  // Queue
  const [queueDownloads, setQueueDownloads] = useState<DownloadState[]>([]);
  const [recentDownloads, setRecentDownloads] = useState<DownloadState[]>([]);
  const [historyDownloads, setHistoryDownloads] = useState<DownloadState[]>([]);
  const [selectedQueueIds, setSelectedQueueIds] = useState<Set<string>>(new Set());
  const [selectedHistoryIds, setSelectedHistoryIds] = useState<Set<string>>(new Set());
  const [selectedRecentIds, setSelectedRecentIds] = useState<Set<string>>(new Set());
  const [selectedChannelVodUrls, setSelectedChannelVodUrls] = useState<Set<string>>(new Set());
  // Channels — persisted in localStorage (survives server restarts).
  const [savedChannels, setSavedChannels] = useState<SavedChannel[]>(() => loadSavedChannels());
  const [selectedChannelId, setSelectedChannelId] = useState<string | null>(null);
  const [addChannelInput, setAddChannelInput] = useState('');
  const [pendingAddChannel, setPendingAddChannel] = useState<ChannelLinkDraft | null>(null);
  const [editingChannelLink, setEditingChannelLink] = useState<{ channelId: string; draft: ChannelLinkDraft } | null>(null);
  const [editingSlug, setEditingSlug] = useState<{ channelId: string; platform: 'Kick' | 'Twitch' | 'YouTube' } | null>(null);
  const [editingSlugValue, setEditingSlugValue] = useState('');
  // Captured at edit start: a refresh while the input is open must not make
  // the commit forget which avatar (old slug + composite name) to evict.
  const editingSlugPrevRef = useRef<{ slug: string; displayName: string } | null>(null);
  const [addChannelNotice, setAddChannelNotice] = useState<string | null>(null);
  const [channelDragId, setChannelDragId] = useState<string | null>(null);
  const [channelDropInsertIndex, setChannelDropInsertIndex] = useState<number | null>(null);
  const [isLive, setIsLive] = useState(false);
  /** Concurrent live players — capped at MAX_LIVE_POPUPS (5). */
  const [livePopups, setLivePopups] = useState<LivePopupItem[]>([]);
  const livePopupsRef = useRef<LivePopupItem[]>([]);
  const livePopupIdRef = useRef(0);
  const [livePopupNotice, setLivePopupNotice] = useState<string | null>(null);
  /** Bumped when a live tile is clicked so the strip re-sorts by click count
   *  on the next render (the localStorage log is not reactive by itself). */
  const [liveClickTick, setLiveClickTick] = useState(0);
  const channelListRef = useRef<HTMLDivElement>(null);
  const channelsPersistReadyRef = useRef(false);
  const channelsSaveTimerRef = useRef<number | null>(null);
  const channelUiSaveTimerRef = useRef<number | null>(null);
  /** True after saved channels were hydrated once (localStorage wins over API). */
  const channelsHydratedRef = useRef(false);
  const channelUiPersistReadyRef = useRef(false);
  const [pickingFolder, setPickingFolder] = useState(false);
  const initialChannelUi = useMemo(() => loadStoredChannelUi(), []);
  // Platform filter for channel browsing — persisted in settings + localStorage.
  const [kickEnabled, setKickEnabled] = useState(initialChannelUi.kick);
  const [twitchEnabled, setTwitchEnabled] = useState(initialChannelUi.twitch);
  const [youtubeEnabled, setYoutubeEnabled] = useState(initialChannelUi.youtube);
  // How many cached VODs to show per platform (expand is client-side only).
  const [kickVisibleLimit, setKickVisibleLimit] = useState(CHANNEL_INITIAL_VISIBLE);
  const [twitchVisibleLimit, setTwitchVisibleLimit] = useState(CHANNEL_INITIAL_VISIBLE);
  const [youtubeVisibleLimit, setYoutubeVisibleLimit] = useState(CHANNEL_INITIAL_VISIBLE);
  const [channelBeyondRecent, setChannelBeyondRecent] = useState<
    Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>>
  >({});
  const [channelContentFilter, setChannelContentFilter] = useState<ChannelContentFilter>(
    initialChannelUi.content,
  );
  /** Clip listing: time range (server filter) + sort key. Defaults to Today. */
  const [clipRangeDays, setClipRangeDays] = useState<number>(1);
  const [clipSort, setClipSort] = useState<'date' | 'views'>('date');

  // Era window: each Range option covers (previous step, selected step] —
  // e.g. 1mo shows clips 14–30 days old, NOT "up to 1 month old". The ladder
  // and its window arithmetic live in `clipEra.ts` (shared with the fetch,
  // the visible list and the buttons) so no second copy can drift.

  const selectedChannel = useMemo(
    () => savedChannels.find((c) => c.id === selectedChannelId) ?? null,
    [savedChannels, selectedChannelId],
  );

  // Effective per-channel platform flags: a channel with exactly one platform
  // keeps it ON regardless of the global toggle, so its content can never be
  // hidden (e.g. a Twitch-only channel with the global Twitch filter off).
  // The persisted global flags are untouched — this only drives display/fetch.
  const effectiveFlags = effectivePlatformFlags(selectedChannel, {
    kick: kickEnabled,
    twitch: twitchEnabled,
    youtube: youtubeEnabled,
  });
  const effectiveKickEnabled = effectiveFlags.kick;
  const effectiveTwitchEnabled = effectiveFlags.twitch;
  const effectiveYoutubeEnabled = effectiveFlags.youtube;
  const channelHasKick = Boolean(selectedChannel?.kickSlug?.trim());
  const channelHasTwitch = Boolean(selectedChannel?.twitchSlug?.trim());
  const channelHasYoutube = Boolean(selectedChannel?.youtubeSlug?.trim());
  // One enabled platform is the one in focus: its rows are on screen and its
  // photo is the one the detail pane shows. Clicking a chip makes it the only
  // enabled platform for this view; a modifier-click still toggles the filter.
  const focusedPlatform: AvatarPlatform | null = (() => {
    const on = ([
      ['kick', channelHasKick && effectiveKickEnabled],
      ['twitch', channelHasTwitch && effectiveTwitchEnabled],
      ['youtube', channelHasYoutube && effectiveYoutubeEnabled],
    ] as const).filter(([, enabled]) => enabled);
    return on.length === 1 ? on[0][0] : null;
  })();
  const selectChannelPlatform = useCallback((platform: AvatarPlatform) => {
    setKickEnabled(platform === 'kick');
    setTwitchEnabled(platform === 'twitch');
    setYoutubeEnabled(platform === 'youtube');
  }, [setKickEnabled, setTwitchEnabled, setYoutubeEnabled]);

  // "YouTube-only" is a property of the CHANNEL'S VISIBLE SET, not of the global
  // toggles alone. Measured 2026-11-15 against the owner's report
  // ("when ONLY youtube selected, should not have a section of 'clips'"):
  // a channel with Twitch+YouTube slugs kept `youtubePlatformOnly` false while
  // Twitch was toggled off, so the panel still offered Clips — a Kick/Twitch
  // concept — on a view where the only rows that can appear are YouTube's, and
  // the VODs tab kept PLAIN UPLOADS under a heading that also held broadcasts.
  // Per-channel flags (`effectivePlatformFlags`) already keep a single-platform
  // channel's own platform ON, so this reads as "every platform this channel
  // could show is YouTube".
  const youtubePlatformOnly = effectiveYoutubeEnabled
    && channelHasYoutube
    && !(effectiveKickEnabled && channelHasKick)
    && !(effectiveTwitchEnabled && channelHasTwitch);

  // "YouTube is on screen" at all — the broader set the Show row needs, because
  // Shorts is a YouTube-only concept: OWNER (2026-11-20), on a multi-platform
  // live popup, "NAO E PRA TER O FILTRO CHAMADO 'SHORTS'". Read from the same
  // per-channel flags as `youtubePlatformOnly` so the two can never disagree
  // about whether YouTube is visible.
  const youtubeVisible = effectiveYoutubeEnabled && channelHasYoutube;

  const allChannelVideos = useMemo(() => {
    if (!selectedChannel) return [];
    // Members-only rows can linger in cached lists from before the backend
    // filtered them; they can never be previewed or downloaded, so drop them
    // at the source for every tab.
    const visible = (list: ChannelVideo[] | undefined) =>
      (list ?? []).filter((v) => isPublicVideo(v));
    // Shorts and Clips are ONE cached list (the backend's `clips` payload is a
    // merge of the YouTube shorts playlist with the Twitch/Kick clip crawls -
    // see channelContentFilter.ts) presented as two filters. Splitting there is
    // what keeps a Short out of Clips instead of showing the pile twice.
    return selectChannelContent(
      channelContentFilter,
      {
        clipVideos: visible(selectedChannel.clipVideos),
        vodVideos: visible(selectedChannel.vodVideos),
      },
      { youtubePlatformOnly, keyOf: buildVodUrl },
    );
  }, [selectedChannel, channelContentFilter, youtubePlatformOnly]);

  const kickChannelVideos = useMemo(
    () => allChannelVideos.filter((v) => v.platform === 'Kick'),
    [allChannelVideos],
  );
  const twitchChannelVideos = useMemo(
    () => allChannelVideos.filter((v) => v.platform === 'Twitch'),
    [allChannelVideos],
  );
  const youtubeChannelVideos = useMemo(
    () => allChannelVideos.filter((v) => v.platform === 'YouTube'),
    [allChannelVideos],
  );

  const visibleChannelVideos = useMemo(() => {
    const clips = channelContentFilter === 'clips';
    const items: ChannelVideo[] = [];
    if (effectiveKickEnabled && channelHasKick) {
      items.push(...channelPlatformVisibleSlice(
        kickChannelVideos,
        kickVisibleLimit,
        channelBeyondRecent.Kick ?? false,
        clips,
      ));
    }
    if (effectiveTwitchEnabled && channelHasTwitch) {
      items.push(...channelPlatformVisibleSlice(
        twitchChannelVideos,
        twitchVisibleLimit,
        channelBeyondRecent.Twitch ?? false,
        clips,
      ));
    }
    if (effectiveYoutubeEnabled && channelHasYoutube) {
      items.push(...channelPlatformVisibleSlice(
        youtubeChannelVideos,
        youtubeVisibleLimit,
        channelBeyondRecent.YouTube ?? false,
        clips,
      ));
    }
    // Era-window guard: clipVideos is MERGED across range changes, so clips
    // from a previously-selected era linger in state. Re-apply the current
    // window with the SAME predicate the buttons count with (clipEra.ts), so a
    // button can never show a count for rows this list then hides.
    const windowed = clips ? filterClipsByEra(items, clipRangeDays) : items;
    const sorted = [...windowed].sort((a, b) => {
      // Clips "Most Views": keep the server's views ordering — re-sorting by
      // date here silently undoes the sort=views fetch.
      if (clips && clipSort === 'views') return (b.views ?? 0) - (a.views ?? 0);
      const ta = parseVideoTs(a.created_at);
      const tb = parseVideoTs(b.created_at);
      // Null/empty dates sort to end
      if (ta === 0 && tb === 0) return 0;
      if (ta === 0) return 1;
      if (tb === 0) return -1;
      return tb - ta; // newest first
    });
    let kickN = 0;
    let twitchN = 0;
    let youtubeN = 0;
    return sorted.map((v): ListedChannelVideo => ({
      ...v,
      platformListIndex: v.platform === 'Kick'
        ? ++kickN
        : v.platform === 'Twitch'
          ? ++twitchN
          : ++youtubeN,
    }));
  }, [
    kickChannelVideos,
    twitchChannelVideos,
    youtubeChannelVideos,
    effectiveKickEnabled,
    effectiveTwitchEnabled,
    effectiveYoutubeEnabled,
    kickVisibleLimit,
    twitchVisibleLimit,
    youtubeVisibleLimit,
    channelContentFilter,
    clipRangeDays,
    clipSort,
    channelHasKick,
    channelHasTwitch,
    channelHasYoutube,
    channelBeyondRecent,
  ]);

  // Clip era selection — "se não tem nada, vai pro próximo filtro
  // automaticamente, até ter" (owner, 2026-11-19).
  //
  // This used to WALK the ladder one window at a time with one `/api/channel/clips`
  // request per step, so an empty channel cost seven serial round trips:
  // measured on this box 2026-11-19, `kaicenat` 26.1 s and `jynxzi` 24.4 s for a
  // walk that found nothing. Every month-sized era (Today … 14d-1mo) is now ONE
  // request (`clipEraFetchWindow`), and the era is a local filter over those
  // rows — so the walk below costs zero network calls and resolves in a single
  // render instead of one effect pass per step.
  //
  // The walk is bounded by SETTLED DATA, not by the era list: `channelsLoading`
  // means the fetch is still in flight (an empty cache is not evidence of an
  // empty era), and an errored fetch says nothing about whether the era held
  // clips — walking on it re-asks and pins the spinner, exactly the owner's
  // "refreshing forever" of 2026-11-15. Both end the walk.
  const channelsLoading = selectedChannel?.loading ?? false;
  // ONE tally, used by BOTH the auto-advance and the buttons. Two copies of this
  // arithmetic is what shows a count next to an empty list (or, measured
  // 2026-11-19, an auto-selected era reading "Sem clipes" while 25 clips sat in
  // the cached page): the walk advanced on a raw array instead of the tally.
  //
  // `complete` is the crawl's own answer: the page ran dry (no `has_more`). A
  // short page is NOT proof an era is empty, so an unproven empty era stops the
  // walk instead of being skipped.
  const clipEraTally = useMemo(
    () => (channelContentFilter === 'clips'
      ? tallyClipEras(allChannelVideos, { complete: !selectedChannel?.clipHasMore })
      : { counts: {}, proven: {} }),
    [channelContentFilter, allChannelVideos, selectedChannel?.clipHasMore],
  );
  useEffect(() => {
    if (channelContentFilter !== 'clips') return;
    if (channelsLoading) return;
    if (Object.keys(selectedChannel?.clipErrors ?? {}).length > 0) return;
    const next = resolveClipEra(clipRangeDays, clipEraTally);
    if (next !== clipRangeDays) setClipRangeDays(next);
  }, [channelContentFilter, clipRangeDays, clipEraTally, channelsLoading, selectedChannel?.clipErrors]);

  const bulkDownloadPlatforms = useMemo(() => {
    const platforms = new Set<PlatformStyleKey>();
    for (const v of visibleChannelVideos) {
      if (!selectedChannelVodUrls.has(buildVodUrl(v))) continue;
      const key = platformStyleKey(v.platform);
      if (key) platforms.add(key);
    }
    return platforms;
  }, [visibleChannelVideos, selectedChannelVodUrls]);

  const bulkDownloadPlatform = useMemo((): PlatformStyleKey => {
    if (bulkDownloadPlatforms.size === 1) return [...bulkDownloadPlatforms][0]!;
    return null;
  }, [bulkDownloadPlatforms]);

  // Two different questions, deliberately two flags.
  //   clipsMode      - DISPLAY: the era window and the "Most Views" sort, which
  //                    are Clips-only controls (the Range/Views UI is rendered
  //                    for `clips` only), so Shorts keeps date order and is not
  //                    cut down to the selected era.
  //   clipsPayloadMode - PAYLOAD: Shorts are served by the backend's `clips`
  //                    response, so paging/has-more bookkeeping must follow the
  //                    clips list or "Show more" would page the wrong counter.
  const clipsMode = channelContentFilter === 'clips';
  const clipsPayloadMode = isClipLikeFilter(channelContentFilter);
  const streamsMode = channelContentFilter === 'streams';
  // Per-platform "backend has deeper pages" signal for the current mode.
  // useCallback keeps a stable identity so handleExpandChannelList (which
  // reads it) is not recreated on every render (P2-7).
  const platformHasMore = useCallback((p: 'Kick' | 'Twitch' | 'YouTube'): boolean => {
    if (clipsPayloadMode) return selectedChannel?.clipHasMore ?? false;
    if (streamsMode) return p === 'YouTube' ? (selectedChannel?.streamHasMore ?? false) : false;
    return selectedChannel?.vodHasMore ?? false;
  }, [clipsPayloadMode, streamsMode, selectedChannel]);
  const canExpandKick = effectiveKickEnabled && channelHasKick && channelPlatformCanExpand(
    kickChannelVideos, kickVisibleLimit, channelBeyondRecent.Kick ?? false, clipsMode,
    platformHasMore('Kick'),
  );
  const canExpandTwitch = effectiveTwitchEnabled && channelHasTwitch && channelPlatformCanExpand(
    twitchChannelVideos, twitchVisibleLimit, channelBeyondRecent.Twitch ?? false, clipsMode,
    platformHasMore('Twitch'),
  );
  const canExpandYoutube = effectiveYoutubeEnabled && channelHasYoutube && channelPlatformCanExpand(
    youtubeChannelVideos, youtubeVisibleLimit, channelBeyondRecent.YouTube ?? false, clipsMode,
    platformHasMore('YouTube'),
  );
  const canExpandChannelList = canExpandKick || canExpandTwitch || canExpandYoutube;

  const resetChannelListPaging = useCallback(() => {
    setKickVisibleLimit(CHANNEL_INITIAL_VISIBLE);
    setTwitchVisibleLimit(CHANNEL_INITIAL_VISIBLE);
    setYoutubeVisibleLimit(CHANNEL_INITIAL_VISIBLE);
    setChannelBeyondRecent({});
  }, []);

  useEffect(() => {
    resetChannelListPaging();
  }, [selectedChannelId, channelContentFilter, resetChannelListPaging]);

  // EAGER VOD WARM — the resolve starts when the ROWS render, not when a
  // pointer arrives.
  //
  // The `vod` arm's seconds are the Twitch resolve, and until now it only
  // started on a gesture (`onMouseEnter` / expand) — 350 ms before the click
  // that measures it, while the resolve itself costs 600-3 000 ms. Measured on
  // this box 2026-10-30, same row, alternating: 551 / 1 793 / 1 992 / 2 210 ms
  // warm, 4 114 / 5 978 ms once the coalescer had expired and the click paid
  // the whole resolve. The row's VOD list is in the boot payload long before
  // anyone points at it.
  //
  // Bounded on purpose: the first EAGER_WARM_ROWS rows, the selected channel
  // first, staggered — a warm per row is the global warm storm that already
  // cost this box seconds (§81 of the 3s receipt).
  const eagerVodWarmedRef = useRef<Map<string, number>>(new Map());
  const eagerWarmTimersRef = useRef<number[]>([]);
  useEffect(
    () => () => {
      while (eagerWarmTimersRef.current.length) {
        window.clearTimeout(eagerWarmTimersRef.current.pop() as number);
      }
    },
    [],
  );
  useEffect(() => {
    const EAGER_WARM_ROWS = 3;
    const EAGER_WARM_REFRESH_MS = 60_000;
    const now = Date.now();
    const ordered = [
      ...savedChannels.filter((c) => c.id === selectedChannelId),
      ...savedChannels.filter((c) => c.id !== selectedChannelId),
    ].slice(0, EAGER_WARM_ROWS);
    const timers = eagerWarmTimersRef.current;
    ordered.forEach((ch, i) => {
      const url = pickChannelRowVodToWarm(ch);
      if (!url) return;
      const last = eagerVodWarmedRef.current.get(url) ?? 0;
      if (now - last < EAGER_WARM_REFRESH_MS) return;
      eagerVodWarmedRef.current.set(url, now);
      // Tracked so an unmount can drop the pending stagger. It must NOT be
      // dropped when `savedChannels` changes: this effect re-runs on every
      // channel poll, and cancelling there killed the warm the `vod` arm
      // measures (gate 2026-11-01: vod 11 094 ms with the cancel in place,
      // 989 ms the run before). Self-removing on fire keeps the list bounded.
      const id = window.setTimeout(() => {
        const at = timers.indexOf(id);
        if (at >= 0) timers.splice(at, 1);
        warmTwitchVodPreview(url, 0);
        // THE CLIP ROW OF THE SAME CHANNEL, warmed for the same reason: a clip's
        // click IS its resolve (measured 2026-11-12: cold 4 852 ms to playing in
        // the owner's browser, 170 ms warm). Backend caches by clip slug, so one
        // warm per row satisfies every click of it inside the 90 s window.
        const clipUrl = pickChannelRowClipToWarm(ch);
        if (clipUrl) warmClipPreview(clipUrl, 0);
      }, i * 250);
      timers.push(id);
    });
    // `savedChannels` changes shape on every poll; the map above is what stops
    // that from becoming a warm per poll.
  }, [savedChannels, selectedChannelId]);

  // Settings — initialized with defaults so the Settings tab renders immediately;
  // useSettingsSync (below) replaces them with the server values on mount.
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_SETTINGS);
  // Legibility prefs are CSS variables on <html> (src/a11yPrefs.ts): applied
  // once per persisted change and on boot, so the app opens with the owner's
  // chosen text size instead of snapping to it after the first interaction.
  useEffect(() => {
    applyA11y(normalizeA11y(settings?.a11y));
  }, [settings?.a11y]);

  // First-run cookie-extension install offer: probed once on mount. The modal
  // opens only while cookies are NOT paired and the 'cookieInstall' tutorial
  // flag is unseen; the component marks it seen on dismiss/install-success.
  const [cookieOfferOpen, setCookieOfferOpen] = useState(false);
  useEffect(() => {
    let alive = true;
    void apiGet<{ paired: boolean }>('/api/session/cookies/status')
      .then((s) => {
        if (alive && !s.paired && isFirstTimeFlag('cookieInstall')) setCookieOfferOpen(true);
      })
      .catch(() => {
        // Backend unreachable — never nag blind.
      });
    return () => {
      alive = false;
    };
  }, []);

  const syncPreviewTimeUi = useCallback((t: number, force = false) => {
    previewCurrentTimeRef.current = t;
    const dur = vodDurationSecRef.current;
    if (previewPlayheadRef.current && dur > 0) {
      previewPlayheadRef.current.style.left = `${(t / dur) * 100}%`;
    }
    const quant = Math.round(t * 4) / 4;
    if (force || quant !== previewTimeUiRef.current) {
      previewTimeUiRef.current = quant;
      setPreviewTime(quant);
    }
  }, []);

  const vodDurationSec = useMemo(() => {
    if (previewMetaDurationSec > 0) return previewMetaDurationSec;
    return videoInfoDurationSec(videoInfo);
  }, [videoInfo, previewMetaDurationSec]);

  useEffect(() => {
    vodDurationSecRef.current = vodDurationSec;
  }, [vodDurationSec]);

  // Instant-preview status: fetch once on mount (and again after every channel
  // save) so an opened VOD that has a local clip plays it instantly. The
  // backend fills those clips in a background pass, so the page also re-reads
  // the registry every minute while it is visible — otherwise a page opened
  // during the fill would never see the clips that landed after it loaded.
  // Any failure silently degrades to an empty map.
  useEffect(() => {
    void refreshInstantPreviews();
    const id = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refreshInstantPreviews();
    }, 60_000);
    return () => window.clearInterval(id);
  }, []);

  // Keep previewOpenRef in sync
  useEffect(() => {
    previewOpenRef.current = previewOpen;
  }, [previewOpen]);

  useEffect(() => {
    previewVideoLoadingRef.current = previewVideoLoading;
  }, [previewVideoLoading]);

  useEffect(() => {
    previewVideoReadyRef.current = previewVideoReady;
  }, [previewVideoReady]);

  /** Selected clip length in preview (not full VOD duration). */
  const previewClipLengthSec = useMemo(() => {
    if (needleGlance?.dragging) {
      return Math.max(0, needleGlance.rangeEnd - needleGlance.rangeStart);
    }
    return Math.max(0, previewTrimEnd - previewTrimStart);
  }, [previewTrimStart, previewTrimEnd, needleGlance]);

  const postYoutubePreviewCommand = useCallback((func: string, args: unknown[] = []) => {
    youtubeIframeCommand(previewYoutubeIframeRef.current, func, args);
  }, []);

  const destroyPreviewPlayer = useCallback(() => {
    setPreviewYoutubeEmbedUrl(null);
    if (previewSeekDebounceRef.current != null) {
      window.clearTimeout(previewSeekDebounceRef.current);
      previewSeekDebounceRef.current = null;
    }
    if (previewRecoveryTimerRef.current != null) {
      window.clearTimeout(previewRecoveryTimerRef.current);
      previewRecoveryTimerRef.current = null;
    }
    // Invalidate any in-flight seek so its async callbacks become no-ops.
    previewSeekInflightRef.current += 1;
    previewSeekTargetRef.current = null;
    previewSeekLockedRef.current = false;
    previewPendingSeekSecRef.current = null;
    previewBufferingClearRef.current = null;
    const hls = previewHlsRef.current;
    if (hls) {
      try {
        hls.stopLoad();
        hls.detachMedia();
        hls.destroy();
      } catch {
        /* ignore */
      }
      previewHlsRef.current = null;
      setHlsRef(null);
    }
    // Tear down direct-MSE player if it was used for this session.
    mseActiveRef.current = false;
    msePlayerRef.current?.destroy();
    const video = previewVideoRef.current;
    if (video) {
      detachProgressivePreview(video);
    }
    previewClipRelativeRef.current = false;
    previewTrimTimelineRef.current = false;
    previewWindowHlsMuxStartRef.current = 0;
    previewWindowHlsMuxEndRef.current = 0;
    previewLongVodWindowStartRef.current = 0;
    previewLongVodWindowSpanRef.current = 0;
    setPreviewMetaDurationSec(0);
  }, [setHlsRef]);

  const resetPreview = useCallback(async () => {
    previewGenRef.current += 1; // cancel any in-flight openPreview
    previewStartTimeoutRef.current?.settle();
    previewStartedRef.current = false;
    previewLoadedUrlRef.current = null;
    previewRetryingRef.current = false;
    setPreviewRetryBoth(null);
    const sid = previewSessionId;
    destroyPreviewPlayer();
    // A user-initiated close abandons any still-pending handoff seek.
    handoffSeekSecRef.current = null;
    setPreviewOpen(false);
    setPreviewSessionId(null);
    setIsLive(false);
    previewIsLiveRef.current = false;
    setPreviewPlayback(null);
    setPreviewYoutubeEmbedUrl(null);
    setPreviewVideoLoading(false);
    setPreviewVideoReady(false);
    previewCurrentTimeRef.current = 0;
    previewTimeUiRef.current = 0;
    resetPreviewTime();
    setPreviewPlaying(false);
    setPreviewFullscreen(false);
    setPreviewChatOpen(false);
    setTrimPanelHeight(0);
    setPreviewLevels([]);
    setPreviewQualityLevel(0);
    setPreviewQualityMenuOpen(false);
    previewSessionMetaRef.current = null;
    previewSessionIdRef.current = null;
    previewRequestedHeightRef.current = 0;
    previewAppliedHeightRef.current = 0;
    previewInitialSeekDoneRef.current = false;
    previewInitialPlayDoneRef.current = false;
    previewFirstFrameSeenRef.current = false;
    if (sid) {
      try { await apiDelete(`/api/preview/session/${sid}`); } catch { /* ignore */ }
    }
  }, [previewSessionId, destroyPreviewPlayer]);

  const seekPreviewVideoImmediate = useCallback((sec: number, force = false) => {
    const start = previewTrimStartRef.current;
    const end = previewTrimEndRef.current;
    const target = Math.max(start, Math.min(sec, end));
    if (previewYoutubeEmbedUrl) {
      // if the iframe API hasn'target bound yet, the seekTo command is
      // dropped silently and the user thinks the seek is broken. Queue the
      // target — the effect below replays it the moment previewVideoReady
      // flips, and the slider stays in sync (optimistic UI was already set).
      if (!previewVideoReady) {
        previewPendingSeekSecRef.current = target;
        return;
      }
      // Keep this target until YouTube reports the new position. The iframe
      // emits its old time briefly after seekTo; accepting it makes the
      // controlled scrubber jump backwards.
      previewSeekTargetRef.current = target;
      previewTimingRef.current?.markSeekStart(target);
      syncPreviewTimeUi(target, true);
      postYoutubePreviewCommand('seekTo', [target, true]);
      return;
    }
    const video = previewVideoRef.current;
    if (!video || !previewVideoReady) return;
    pinHlsToLowestLevel(previewHlsRef.current);
    previewSeekTargetRef.current = target;
    previewTimingRef.current?.markSeekStart(target);
    const pageUrl = previewLoadedUrlRef.current ?? url.trim();
    const youtube = detectUrlPlatform(pageUrl) === 'youtube';
    const optimistic = previewSeekOptimisticUi(
      youtube,
      previewTrimTimelineRef.current,
      previewPlaybackKindRef.current,
    );
    const finishSeek = () => {
      previewSeekTargetRef.current = null;
      syncPreviewTimeUi(target, true);
    };
    const applyLocalTime = (videoTime: number) => {
      if (force || Math.abs(video.currentTime - videoTime) > 0.05) {
        video.currentTime = videoTime;
      }
      if (optimistic) syncPreviewTimeUi(target, true);
    };

    const sid = previewSessionIdRef.current;
    // LONG-VOD WINDOW (Kick/Twitch). The backend serves a ~60 s window of a
    // media playlist that is thousands of entries long
    // (`services/preview/long_vod_window.py`). The window is placed on the
    // RECORDING's timeline, not a local one: `bindLongVodWindow` shifts the
    // fragments by the server's `#EXT-X-VODRIP-WINDOW-START`, so
    // `video.currentTime` IS the VOD second and `previewWindowHlsMuxStartRef` is
    // 0. Inside the buffered window a seek is a local seek; outside it, the
    // window has to MOVE — the position rides the resource id of the playlist
    // request (`?id=<rid>@<sec>`), one round trip, no session re-create.
    {
      const hls = previewHlsRef.current;
      const details = (hls?.levels?.[0] as { details?: LongVodLevelDetails } | undefined)?.details;
      if (
        sid
        && !youtube
        && !previewClipRelativeRef.current
        && isLongVodWindowPlaylist(details, end - start)
      ) {
        const win = longVodWindowState(details);
        if (win) {
          previewTrimTimelineRef.current = true;
          // Fill-in only: a session that has not adopted a window yet has no
          // mux bounds, and `offsetSec` is 0 for a window already placed on the
          // VOD timeline (every parsed window is, see `placeWindowOnVodTimeline`).
          if (previewWindowHlsMuxEndRef.current <= previewWindowHlsMuxStartRef.current) {
            previewWindowHlsMuxStartRef.current = win.offsetSec;
            previewWindowHlsMuxEndRef.current = win.offsetSec + win.spanSec;
          }
        }
        const muxStart = previewWindowHlsMuxStartRef.current;
        // The window's VOD bounds: the server tag once a window was adopted, the
        // parsed details before that. A target outside them must slide, not seek
        // locally — `#EXT-X-MEDIA-SEQUENCE` is an index, so a sequence-derived
        // start can be tens of seconds off.
        const windowStartVod = previewLongVodWindowStartRef.current;
        const windowEndVod = windowStartVod + (previewLongVodWindowSpanRef.current || 0);
        const seekId = ++previewSeekInflightRef.current;
        const resumePlay = !video.paused;
        const releaseLock = () => {
          if (seekId !== previewSeekInflightRef.current) return;
          previewSeekLockedRef.current = false;
          previewBufferingClearRef.current?.();
          setPreviewBuffering(false);
        };
        if (win && isPositionInWindowHlsMux(target, windowStartVod, windowEndVod)) {
          // Already buffered: a local seek, no network at all.
          previewSeekLockedRef.current = true;
          void applyVideoLocalSeek(video, windowHlsVideoTimeSec(target, muxStart))
            .then(() => {
              if (seekId !== previewSeekInflightRef.current) return;
              finishSeek();
              releaseLock();
              if (resumePlay) void video.play().then(() => setPreviewPlaying(true)).catch(() => {});
            })
            .catch(() => {
              if (seekId !== previewSeekInflightRef.current) return;
              previewSeekTargetRef.current = null;
              releaseLock();
            });
          return;
        }
        if (hls) {
          // Outside the window: the new window comes back on the reload itself.
          // The slider already jumped optimistically; do not move currentTime
          // until the new window's fragments exist (a local seek now would snap
          // to the old window's edge).
          previewSeekLockedRef.current = true;
          video.pause();
          setPreviewPlaying(false);
          setPreviewBuffering(true);
          shieldPreviewBuffering(45_000);
          void slideLongVodWindowHls(
            hls,
            sid,
            video,
            target,
            // The element's duration is the recording's own length (the window
            // is placed on the VOD timeline), so a local seek anywhere inside
            // the trim stays legal.
            end,
          )
            .then((moved) => {
              if (moved) {
                previewWindowHlsMuxStartRef.current = moved.offsetSec;
                previewWindowHlsMuxEndRef.current = moved.offsetSec + moved.spanSec;
                previewLongVodWindowStartRef.current = moved.startSec;
                previewLongVodWindowSpanRef.current = moved.spanSec;
              }
              if (seekId !== previewSeekInflightRef.current) return;
              finishSeek();
              releaseLock();
              // The mark carries the position the window was moved FOR: a seek
              // whose frame never arrives now says so instead of scoring the
              // first `readyState >= 3` tick (measured 2026-11-11: a 682 ms
              // "seek_playable" for a seek to 14 479 s that painted nothing).
              // `target`, not `videoTime`: this branch runs BEFORE `videoTime`
              // is declared (it is a `const` further down), so reading it inside
              // this closure threw `ReferenceError: Cannot access 'ns' before
              // initialization` on every window slide - measured 2026-11-11, the
              // ledger's `long_vod_window_failed` carried that exact text and no
              // seek ever wrote a terminal mark. A windowed long VOD is placed on
              // the recording's own timeline, so the element's seconds ARE `target`.
              waitVideoPlayable(
                video,
                previewTimingRef.current
                  ?? new PreviewTiming(detectUrlPlatform(pageUrl) ?? 'unknown', 'main'),
                30_000,
                target,
              );
              if (resumePlay) void video.play().then(() => setPreviewPlaying(true)).catch(() => {});
            })
            .catch((err: unknown) => {
              if (seekId !== previewSeekInflightRef.current) return;
              const reason = err instanceof Error ? err.message : String(err);
              // A window with no server anchor must FAIL here, never land on
              // another window's seconds: say so and leave the mark.
              previewTimingRef.current?.mark('long_vod_window_failed', reason);
              setError(reason || t('Seek failed'));
              previewSeekTargetRef.current = null;
              releaseLock();
            });
          return;
        }
      }
    }
    if (
      previewTrimTimelineRef.current
      // A PROGRESSIVE SESSION MUST NEVER REMUX. Its media is one HTTP
      // resource and a byte range at any offset is served in ~200 ms; asking
      // the backend to cut a chunk costs seconds for a file the element can
      // already seek into. Measured on this box 2026-11-08 on a 2 h YouTube
      // VOD (row 12 of `ch_mrafykd6`): the raw `currentTime` arm reached 90 s /
      // 271 s / 541 s in 188 / 257 / 162 ms while the SAME seeks through this
      // handler took 653 / 3 392 / 2 118 ms (the app's own `seek_playable`
      // telemetry). The trim timeline is present on an ordinary VOD preview, so
      // this branch was claiming progressive sessions and remuxing them.
      && previewPlaybackKindRef.current !== 'progressive'
      && sid
      && youtube
    ) {
      // Invalidate any previous seek before starting the next one so callbacks
      // for the old one become no-ops and cannot leak the timeline lock.
      const seekId = ++previewSeekInflightRef.current;
      const clearLockIfCurrent = () => {
        if (seekId === previewSeekInflightRef.current) {
          previewSeekLockedRef.current = false;
          setPreviewBuffering(false);
        }
      };
      const muxStart = previewWindowHlsMuxStartRef.current;
      const muxEnd = previewWindowHlsMuxEndRef.current;
      const resumePlay = !video.paused;
      if (isPositionInWindowHlsMux(target, muxStart, muxEnd)) {
        previewSeekLockedRef.current = true;
        // The slider already jumped optimistically in seekPreviewVideo.
        // applyVideoLocalSeek pauses during the seek so the decoder does not
        // play forward from the previous keyframe to the target.
        void applyVideoLocalSeek(video, windowHlsVideoTimeSec(target, muxStart))
          .then(() => {
            if (seekId !== previewSeekInflightRef.current) return;
            previewSeekLockedRef.current = false;
            finishSeek();
            previewBufferingClearRef.current?.();
            setPreviewBuffering(false);
            if (resumePlay) void video.play().then(() => setPreviewPlaying(true)).catch(() => {});
          })
          .catch(() => {
            if (seekId !== previewSeekInflightRef.current) return;
            previewSeekTargetRef.current = null;
            clearLockIfCurrent();
          });
        return;
      }
      // MSE-direct: out-of-window seek → tell the MSE player to remux+seek.
      if (mseActiveRef.current && msePlayerRef.current) {
        previewSeekLockedRef.current = true;
        video.pause();
        setPreviewPlaying(false);
        setPreviewBuffering(true);
        void msePlayerRef.current.seek(target).then(() => {
          if (seekId !== previewSeekInflightRef.current) return;
          previewSeekLockedRef.current = false;
          finishSeek();
          previewBufferingClearRef.current?.();
          waitVideoPlayable(
            video,
            previewTimingRef.current ?? new PreviewTiming("youtube", "main"),
            30_000,
            videoTime,
          );
          if (resumePlay)
            void video.play().then(() => setPreviewPlaying(true)).catch(() => {});
        }).catch((err: unknown) => {
          if (seekId === previewSeekInflightRef.current) {
            setError(err instanceof Error ? err.message : t('MSE seek failed'));
            previewSeekTargetRef.current = null;
          }
        });
        return;
      }
      // Out-of-window seek: keep the slider at the target (already set
      // optimistically) and wait for the backend remux. Do not touch
      // video.currentTime until the new chunk is ready — the old window does
      // not contain the target, so any local seek would snap to the wrong frame.
      previewSeekLockedRef.current = true;
      video.pause();
      setPreviewPlaying(false);
      shieldPreviewBuffering(120_000);
      // Show loading immediately so the user knows the requested frame is being
      // prepared while the backend remuxes.
      setPreviewBuffering(true);
      let slowSpinner: number | undefined;
      void (async () => {
        try {
          slowSpinner = window.setTimeout(() => setPreviewBuffering(true), 800);
          const { muxStart: newStart, muxEnd: newEnd, remuxed } = await seekYoutubeWindowHls(sid, target, apiPost, apiGet, 12_000);
          if (seekId !== previewSeekInflightRef.current) return;
          previewWindowHlsMuxStartRef.current = newStart;
          previewWindowHlsMuxEndRef.current = newEnd;
          const videoTime = windowHlsVideoTimeSec(target, newStart);
          if (remuxed && previewHlsRef.current) {
            await reloadWindowHlsAtPosition(
              previewHlsRef.current,
              sid,
              video,
              videoTime,
            );
          } else {
            await applyVideoLocalSeek(video, videoTime);
          }
          if (seekId !== previewSeekInflightRef.current) return;
          previewSeekLockedRef.current = false;
          finishSeek();
          previewBufferingClearRef.current?.();
          waitVideoPlayable(
            video,
            previewTimingRef.current ?? new PreviewTiming('youtube', 'main'),
            30_000,
            videoTime,
          );
          if (resumePlay) void video.play().then(() => setPreviewPlaying(true)).catch(() => {});
        } catch (err: unknown) {
          if (seekId === previewSeekInflightRef.current) {
            setError(err instanceof Error ? err.message : t('Seek failed'));
            previewSeekTargetRef.current = null;
          }
        } finally {
          if (slowSpinner !== undefined) window.clearTimeout(slowSpinner);
          clearLockIfCurrent();
        }
      })();
      return;
    }

    const clipRel = previewClipRelativeRef.current;
    const videoTime = clipRel ? Math.max(0, Math.min(target - start, end - start)) : target;
    if (
      youtube
      && !previewTrimTimelineRef.current
      && previewPlaybackKindRef.current === 'progressive'
      && !previewCachedProgressiveRef.current
      && sid
      && target > start + 60
      // ONE RESOURCE, ONE SEEK. A progressive session's element answers any
      // byte range inside its own `seekable` span by itself; asking the server
      // for a "full-window" URL first only added a re-resolve ahead of the
      // frame (and, while that hung, the seek was never marked playable —
      // measured 2026-11-08, `PQAsERaqRs4`: seek_start with no seek_playable
      // while the element had already landed). Only a WINDOWED encode, whose
      // `seekable` ends before the target, needs the server to hand back
      // another window.
      && previewSeekNeedsServerWindow(video.seekable, videoTime)
    ) {
      // Show a teaser frame at the target immediately while /refresh resolves
      // the full-window progressive URL in the background.
      applyLocalTime(videoTime);
      previewPendingSeekSecRef.current = target;
      setPreviewBuffering(true);
      void apiPost<PreviewSessionResponse>(`/api/preview/session/${sid}/refresh`, {})
        .then((res) => {
          // The element already played ~0.5s past target while the refresh was in
          // flight. Resume the handoff from the LIVE position — re-seeking to
          // the original target would visibly replay the same half second.
          const clipRelNow = previewClipRelativeRef.current;
          previewPendingSeekSecRef.current = clipRelNow ? start + video.currentTime : video.currentTime;
          if (applyPreviewSessionRefresh(res)) {
            finishSeek();
            setPreviewBuffering(false);
            return;
          }
          // No handoff: same progressive stream, element is already at/past
          // the target — do NOT re-seek (that was the seek-repeat glitch).
          waitVideoPlayable(
            video,
            previewTimingRef.current ?? new PreviewTiming(youtube ? 'youtube' : 'unknown', 'main'),
            30_000,
            videoTime,
          );
          finishSeek();
        })
        .catch(() => {
          waitVideoPlayable(
            video,
            previewTimingRef.current ?? new PreviewTiming(youtube ? 'youtube' : 'unknown', 'main'),
            30_000,
            videoTime,
          );
          finishSeek();
        })
        .finally(() => setPreviewBuffering(false));
      return;
    }

    applyLocalTime(videoTime);
    const plat = detectUrlPlatform(pageUrl) ?? 'unknown';
    waitVideoPlayable(
      video,
      previewTimingRef.current ?? new PreviewTiming(plat, 'main'),
      30_000,
      videoTime,
    );
    finishSeek();
  }, [previewYoutubeEmbedUrl, previewVideoReady, syncPreviewTimeUi, url, applyPreviewSessionRefresh, postYoutubePreviewCommand]);

  // Replay a queued iframe seek when the YouTube embed API finally binds.
  useEffect(() => {
    if (!previewVideoReady || !previewYoutubeEmbedUrl) return;
    const pending = previewPendingSeekSecRef.current;
    if (pending == null) return;
    previewPendingSeekSecRef.current = null;
    previewSeekTargetRef.current = pending;
    previewTimingRef.current?.markSeekStart(pending);
    syncPreviewTimeUi(pending, true);
    postYoutubePreviewCommand('seekTo', [pending, true]);
  }, [previewVideoReady, previewYoutubeEmbedUrl, syncPreviewTimeUi, postYoutubePreviewCommand]);

  const seekPreviewVideo = useCallback((sec: number, force = false) => {
    const start = previewTrimStartRef.current;
    const end = previewTrimEndRef.current;
    const clamped = Math.max(start, Math.min(sec, end));
    previewSeekTargetRef.current = clamped;
    const pageUrl = previewLoadedUrlRef.current ?? url.trim();
    if (previewSeekOptimisticUi(
      detectUrlPlatform(pageUrl) === 'youtube',
      previewTrimTimelineRef.current,
      previewPlaybackKindRef.current,
    )) {
      syncPreviewTimeUi(clamped, true);
    }
    if (force) {
      if (previewSeekDebounceRef.current != null) {
        window.clearTimeout(previewSeekDebounceRef.current);
        previewSeekDebounceRef.current = null;
      }
      seekPreviewVideoImmediate(sec, true);
      return;
    }
    if (previewSeekDebounceRef.current != null) {
      window.clearTimeout(previewSeekDebounceRef.current);
    }
    previewSeekDebounceRef.current = window.setTimeout(() => {
      previewSeekDebounceRef.current = null;
      seekPreviewVideoImmediate(sec, false);
    }, PREVIEW_SEEK_DEBOUNCE_MS);
  }, [seekPreviewVideoImmediate]);

  // Handoff seek retry: the 500ms attempt can land before the player is ready
  // (session/HLS init) and the non-YouTube paths drop a not-ready seek
  // silently. Replay the carried position once the player flips ready.
  useEffect(() => {
    if (!previewVideoReady || previewYoutubeEmbedUrl) return;
    const target = handoffSeekSecRef.current;
    if (target == null) return;
    handoffSeekSecRef.current = null;
    seekPreviewVideo(target, true);
  }, [previewVideoReady, previewYoutubeEmbedUrl, seekPreviewVideo]);

  // Arm the 'Starting…' phase hard bound (see PreviewStartTimeout). Called by
  // openPreview (fresh open) and retryPreview's playback-stage retry (re-attach
  // to the same session) — BOTH can hang on a session whose playback never
  // starts, so both must carry a terminal timeout.
  const armPreviewStartTimeout = (mediaUrl: string): PreviewStartTimeout => {
    const armedGen = previewGenRef.current;
    const guard = new PreviewStartTimeout(mediaUrl, {
      onTimeout: (url, stage) => {
        if (armedGen !== previewGenRef.current) return false;
        previewStartedRef.current = false;
        previewLoadedUrlRef.current = null;
        // The guard fires because the 'Starting' phase NEVER produced output,
        // so the deadline was spent before first output in both stages.
        const deadline = previewDeadlineVerdict({ stage, firstOutputArrived: false });
        setError(t(deadline.messageKey));
        markPreviewError(url, stage);
        destroyPreviewPlayer();
        setPreviewOpen(false);
        setPreviewVideoLoading(false);
        return true;
      },
    });
    previewStartTimeoutRef.current = guard;
    guard.start();
    return guard;
  };

  const openPreviewCore = useCallback(async (targetUrl?: string): Promise<boolean> => {
    // §88: `targetUrl` is the value in the URL BOX at the moment of the press.
    // The state can still be one render behind a paste (the same race that
    // `handleGetInfo` documents), and Enter now opens the preview directly.
    const trimmedUrl = (targetUrl ?? url).trim();
    if (!trimmedUrl) return false;
    // Unknown duration (in-progress VOD): both ends are 0 — open anyway so the
    // growing archive can play; only bail on a known inverted range.
    if ((trimEndSec !== 0 || trimStartSec !== 0) && trimEndSec <= trimStartSec) return false;
    // Already showing this URL — no-op unless playback failed and user is retrying
    if (
      previewStartedRef.current
      && previewLoadedUrlRef.current === trimmedUrl
      && previewOpenRef.current
      && (previewVideoReadyRef.current || previewVideoLoadingRef.current)
    ) return true;
    // A manual open starts a fresh retry budget; a RETRY-triggered open keeps it
    // so a repeated failure escalates to the full pipeline.
    if (!previewRetryingRef.current) {
      setPreviewRetryBoth(null);
    }
    previewStartedRef.current = true;
    youtubePrefetchGenRef.current += 1;
    const pagePlatform = detectUrlPlatform(trimmedUrl) ?? 'unknown';
    const timing = new PreviewTiming(pagePlatform, 'main');
    previewTimingRef.current = timing;
    timing.markOpen(trimmedUrl.slice(0, 80));

    // Cancel any previously in-flight openPreview
    const gen = ++previewGenRef.current;
    const bailIfSuperseded = () => {
      if (gen !== previewGenRef.current) {
        if (!previewOpenRef.current) setPreviewVideoLoading(false);
        return true;
      }
      return false;
    };
    let start = trimStartSecRef.current;
    let end = trimEndSecRef.current;
    const clipPreview = isClipUrl(trimmedUrl);
    const youtubePreview = detectUrlPlatform(trimmedUrl) === 'youtube';
    if (youtubePreview && videoInfoDurationSec(videoInfo) <= 0) {
      // THE DURATION BACKFILL IS METADATA, AND METADATA NEVER PRE-EMPTS THE
      // FRAME. Fired here it issued its own YouTube extract at the same instant
      // as the preview's, on the same box and the same rate budget: measured
      // 2026-10-31 (URL card, built UI) two `/api/info/video` calls landed
      // inside the preview window (1.4 s and 2.4 s) and the media leg that
      // followed cost 2.6 s to canplay. The trim slider can wait for the first
      // frame; a `canplay` that never comes falls back to the 4 s timer below.
      const runMetaBackfill = () => {
      void apiGet<VideoInfo>(`/api/info/video?id=${encodeURIComponent(trimmedUrl)}`)
        .then((info) => {
          if (gen !== previewGenRef.current) return;
          const dur = videoInfoDurationSec(info);
          if (dur > 0) {
            setVideoInfo(info);
            setPreviewMetaDurationSec(dur);
            if (trimEndSecRef.current === 3600) {
              trimStartSecRef.current = 0;
              trimEndSecRef.current = dur;
              previewTrimStartRef.current = 0;
              previewTrimEndRef.current = dur;
              setTrimStartSec(0);
              setTrimEndSec(dur);
              setPreviewTrimStart(0);
              setPreviewTrimEnd(dur);
            }
          }
        })
        .catch(() => {});
      };
      previewMetaBackfillRef.current = runMetaBackfill;
      window.setTimeout(() => {
        if (previewMetaBackfillRef.current === runMetaBackfill) {
          previewMetaBackfillRef.current = null;
          runMetaBackfill();
        }
      }, 4000);
    }
    // Preview window follows trim range (full VOD when sliders span entire duration).
    previewTrimStartRef.current = start;
    previewTrimEndRef.current = end;
    setPreviewTrimStart(start);
    setPreviewTrimEnd(end);
    previewInitialSeekDoneRef.current = false;
    previewInitialPlayDoneRef.current = false;
    previewFirstFrameSeenRef.current = false;
    previewVolumeRef.current = PREVIEW_DEFAULT_VOLUME;
    setPreviewVolume(PREVIEW_DEFAULT_VOLUME);
    setPreviewMuted(false);
    setPreviewAudible(false);
    const initialAspect = clipPreview ? 9 / 16 : PREVIEW_VIDEO_ASPECT_DEFAULT;
    previewVideoAspectRef.current = initialAspect;
    setPreviewVideoAspect(initialAspect);
    // Preferred width is unchanged; the render-time effective layout honors the aspect.
    const _clampedPreviewW = clampPreviewPanelWidth(
      previewPanelWidthRef.current,
      previewChromeHRef.current,
      initialAspect,
      {
        previewOpen: true,
        urlPanelAside: true,
        preview: { w: previewPanelWidthRef.current, h: 0 },
        urlAside: urlAsidePanelSizeRef.current,
        main: mainPanelSizeRef.current,
      },
    );
    void _clampedPreviewW;
    setPreviewOpen(true);
    setPreviewPlayback(null);
    setPreviewVideoLoading(true);
    setPreviewVideoReady(false);
    // Hard bound on the 'Starting…' phase (create POST + attach + first frame).
    // On expiry without ready, the guard tears the player down, surfaces the
    // retry UI, and aborts the in-flight session create — the spinner can no
    // longer persist forever behind a hung create or a session whose playback
    // never starts (e.g. window-HLS mux failure serving an empty playlist).
    // Superseded opens (gen mismatch) return false: the newer open owns the
    // phase and the old create fetch keeps running (its in-flight dedup may
    // serve the newer open; the stale continuation is discarded by gen).
    const guard = armPreviewStartTimeout(trimmedUrl);
    // Auto-pause guard: any user unpause at/after this instant suppresses the
    // load-complete pause (see autoPauseOtherPreviews).
    previewLoadSinceRef.current = Date.now();
    syncPreviewTimeUi(start, true);
    setError(null);
    // YouTube deliberately uses the app's proxied <video>/HLS pipeline too.
    // An iframe can display native YouTube overlays regardless of controls=0 and
    // has unreliable desktop fullscreen, so it must never be the preview surface.
    // THE CAP IS MEASURED BEFORE THE TEARDOWN. `destroyPreviewPlayer()` below
    // unmounts the player container, so on a warm re-open the lookup fell through
    // to the bounded frame wait and paid its whole 80 ms bound before the POST
    // could leave — measured 2026-11-08 in the gate's own phase line: `session
    // 191ms@153ms` (the create POST did not start until 102-330 ms after the
    // click) while the server's resolve was 78 ms. The new player occupies the
    // same panel box the old one did, so reading it first is both cheaper and
    // more accurate. COLD opens still need this: before React commits the panel
    // both refs are null and the cap fell back to 720 while the player rendered
    // into a 636x353 box, so the ask stopped matching the tier hls.js opens and
    // the backend warmed a rung the player never requested (measured 2026-10-28:
    // 430 KB / ~0.5 s on every cold preview). One bounded frame makes the ask
    // equal the cap.
    // A page that already measured a preview keeps the number, and
    // `measurePlayerHeightCap(null)` returns it - so this wait is a REFRESH, not
    // a requirement, and one frame is enough. Measured 2026-11-08: even after the
    // teardown fix, arms 5-8 of every platform still carried `session
    // @+114..+344 ms` because the gate closes the previous popup before the next
    // click, so the container was unmounted on every arm and the full 80 ms bound
    // was paid again. The 80 ms bound stays for the FIRST open of a page, where
    // there is no number yet and a 0x0 rect would snap the cap to the smallest tier.
    const capHost = await awaitPlayerBox(
      () => previewContainerRef.current ?? previewPanelRef.current,
      { timeoutMs: measuredPreviewCap() > 0 ? 17 : 80 },
    );
    // The click path's own hops, so a slow open can be attributed instead of
    // guessed at: `player_box` is the pre-POST frame wait (measured 2026-10-30
    // as ~1.1 s of the 3.7 s the client saw while the box was at cpu=70%) and
    // `session_created` is the POST plus its parse.
    timing.mark('player_box');
    const playerCap = measurePlayerHeightCap(capHost, previewVideoAspectRef.current);
    const previewPreferHeight = initialPreviewPreferHeight(clipPreview, playerCap, {
      youtube: youtubePreview,
      variantHeights: videoInfo?.qualities
        ? parseQualityHeights(videoInfo.qualities)
        : undefined,
    });
    try {
      const oldSid = previewSessionId;
      destroyPreviewPlayer();
      if (oldSid) {
        // Fire-and-forget: awaiting this DELETE serialized a 1-11s HTTP
        // round-trip before the new session create — the first frame waited
        // on it. The old session TTLs out anyway if the delete is slow.
        void apiDelete(`/api/preview/session/${oldSid}`).catch(() => {});
      }
      let qualityLabels = videoInfo?.qualities;
      // CLIP QUALITY LABELS DO NOT DEPEND ON THE SESSION. This used to be a
      // second await AFTER the create answered, so a clip preview paid the two
      // legs one after the other for no reason: the info request needs only the
      // URL. Start it here and await it where its answer is used (below, after
      // the resolve) — same two requests, overlapped.
      const clipInfoPromise: Promise<VideoInfo | null> =
        clipPreview && !qualityLabels?.length
          ? apiGet<VideoInfo>(`/api/info/clip?id=${encodeURIComponent(trimmedUrl)}`).catch(() => null)
          : Promise.resolve(null);
      const prefetched =
        previewSessionPrefetchRef.current?.url === trimmedUrl
          ? previewSessionPrefetchRef.current.session
          : null;
      if (prefetched) previewSessionPrefetchRef.current = null;
      let res = prefetched ?? await createPreviewSessionWithRetry({
        url: trimmedUrl,
        crop_start: start,
        crop_end: end,
        prefer_height: previewPreferHeight,
      }, guard.signal ?? undefined);
      if (prefetched) timing.mark('session_prefetched');
      else timing.mark('session_created');
      // INSTANT CREATE: the POST answers before the upstream resolve finishes,
      // so this body holds placeholders (no variants, trim_timeline=false,
      // duration 0). The poll returns the RESOLVED BODY — the snapshot it reads
      // carries `resolving` — so every downstream decision (playback kind,
      // quality menu, trim window, duration clamp) reads fields that exist.
      // Done BEFORE markCreateResolved so the start guard keeps us in the
      // session stage, where it belongs.
      if (res.resolving === true) {
        timing.mark('session_pending');
        const resolved = await waitForPreviewSessionReady(res.session_id, apiGet);
        if (bailIfSuperseded()) return false;
        if (!resolved.ok || !resolved.session) {
          timing.mark('session_resolve_failed');
          const deadline = previewDeadlineVerdict({ stage: 'session', firstOutputArrived: false });
          throw new Error(t(deadline.messageKey));
        }
        res = resolved.session;
      }
      if (bailIfSuperseded()) return false;
      guard.markCreateResolved();
      timing.setSessionId(res.session_id);
      timing.mark('session_ready', `kind=${res.kind} trim=${res.trim_timeline === true}`);
      previewExtractSourceRef.current = res.extract_source ?? '';
      if (previewExtractSourceRef.current) {
        console.info('[VOD.RIP preview] extract_source=', previewExtractSourceRef.current);
      }
      // CLIP QUALITIES ARE A MENU LABEL, NOT A GATE. This used to `await` the
      // `/api/info/clip` leg here, before the stage attached — measured
      // 2026-11-09 on a real Twitch clip card: `GET /api/info/clip` 4 742 ms
      // while the session create answered in 82 ms and the first bytes in
      // 201 ms, so the whole 4.7 s was a quality-label fetch blocking playback.
      // The labels only relabel the quality menu (they never pick a level:
      // `res.variant_heights` does), so they land when they land.
      void clipInfoPromise.then((info) => {
        if (!info?.qualities?.length) return;
        if (previewLoadedUrlRef.current !== trimmedUrl) return; // superseded
        // THE MENU, NOT THE BINDING. This used to `setPreviewPlayback({...prev,
        // qualityLabels})` and that object is a dependency of the attach effect
        // (below), so a label arriving late TORE DOWN A PLAYING ELEMENT and
        // re-attached it from 0. Measured 2026-11-22 on the clip card: frame at
        // 839 ms, `detachProgressivePreview` at 2 925 ms, fresh attach at 2 928,
        // `paused=true currentTime=0` — the preview the user came for, killed by
        // its own quality labels. The labels only rename menu entries; the
        // heights come from `variant_heights` and the clip fallback inside
        // `resolveProgressivePreviewLevelsAsync` (which fetches them itself when
        // the menu is still empty). So they land in the meta the menu reads and
        // the playback binding is left alone.
        if (previewSessionMetaRef.current) {
          previewSessionMetaRef.current.qualityLabels = info.qualities;
        }
      });
      if (bailIfSuperseded()) return false;
      const mergedQualityLabels = qualityLabels?.length
        ? qualityLabels
        : (res.quality_labels?.length ? res.quality_labels : undefined);
      let activeHeight = res.active_height ?? previewPreferHeight;
      previewSessionMetaRef.current = {
        variantHeights: res.variant_heights ?? [],
        qualityLabels: mergedQualityLabels,
        activeHeight,
        anonymous: res.anonymous === true,
        isLive: res.is_live === true,
        channelLanguage: res.channel_language ?? '',
      };
      previewSessionIdRef.current = res.session_id;
      setPreviewSessionId(res.session_id);
      previewTrimTimelineRef.current = res.trim_timeline === true;
      previewWindowHlsMuxStartRef.current = res.window_hls_mux_start ?? 0;
      previewWindowHlsMuxEndRef.current = res.window_hls_mux_end ?? 0;
      previewCachedProgressiveRef.current = res.cached_progressive === true;
      const synced = syncDurationFromPreviewSession(res.duration_sec, start, end);
      if (synced) {
        start = synced.start;
        end = synced.end;
        previewTrimStartRef.current = start;
        previewTrimEndRef.current = end;
        setPreviewTrimStart(start);
        setPreviewTrimEnd(end);
        trimStartSecRef.current = start;
        trimEndSecRef.current = end;
        setTrimStartSec(start);
        setTrimEndSec(end);
        setPreviewMetaDurationSec(synced.duration);
      }
      // In-progress VOD (growing archive) is a live HLS stream — enable the live
      // knobs (liveSyncDuration/liveDurationInfinity) or playback stalls at the
      // playlist edge because duration keeps growing.
      if (res.growing_vod || res.is_live) previewIsLiveRef.current = true;
      // Window-HLS mux races the attach: a cold YouTube session (first click,
      // shorts/channel-list batch warm is resolve-only, no mux preflight)
      // returns from create with an EMPTY window playlist. Attaching hls.js
      // then stalls forever — no fragments, no error, no media-playlist
      // retry — and the start-phase guard kills the preview. Wait for
      // playlist/seg0 instead; muxed-CDN-HLS and already-ready sessions
      // short-circuit immediately (shouldWaitForPreviewMux).
      if (youtubePreview && res.kind === 'hls' && shouldWaitForPreviewMux(res, 'hls')) {
        timing.mark('wait_mux');
        const muxWait = await waitForPreviewMuxVerdict(
          res.session_id,
          apiGet,
          undefined,
          previewPlaylistPollMaxMs(),
        );
        if (guard.handled) return false;
        if (bailIfSuperseded()) return false;
        if (!muxWait.ready) {
          // Backend mux never produced a playable window playlist — surface
          // the retry UI (session-stage: a fresh create re-muxes) instead of
          // attaching to an empty playlist and spinning until the guard.
          timing.mark('wait_mux_timeout');
          const deadline = previewDeadlineVerdict({ stage: 'session', firstOutputArrived: false });
          // The poll stops as soon as the SERVER names the cause (a stream that
          // ended mid-TTL, a 403 master), so say what it said instead of only
          // "timed out" — that sentence is the difference between a spinner
          // and a reason the user can act on.
          throw new Error(
            muxWait.upstreamError
              ? `${t(deadline.messageKey)} — ${muxWait.upstreamError}`
              : t(deadline.messageKey),
          );
        }
        timing.mark('mux_ready');
        // THE KIND IS NOT FIXED AT CREATE. The create body says `kind=hls`
        // before the extract lands, and the backend can turn the session into
        // progressive a second later (`_apply_muxed_progressive_session`).
        // Measured 2026-11-01: the card bound hls.js to that create-time kind,
        // the window master answered 409 for 22 s, and the video never played —
        // while the same session was already serving a playable progressive MP4.
        // The poll above already reads `/status`, so the flip costs nothing to
        // see; re-read the body ONCE, only when the kind actually moved.
        if (muxWait.kind && res.kind && muxWait.kind !== res.kind) {
          try {
            const fresh = await apiGet<typeof res>(`/api/preview/session/${res.session_id}`);
            if (fresh && fresh.kind === muxWait.kind) {
              timing.mark('kind_flip', `${res.kind}->${fresh.kind}`);
              res = fresh;
              activeHeight = fresh.active_height ?? activeHeight;
              previewSessionMetaRef.current = {
                variantHeights: fresh.variant_heights ?? [],
                qualityLabels: fresh.quality_labels?.length ? fresh.quality_labels : mergedQualityLabels,
                activeHeight: fresh.active_height ?? previewPreferHeight,
                anonymous: fresh.anonymous === true,
                isLive: fresh.is_live === true,
                channelLanguage: fresh.channel_language ?? '',
              };
            }
          } catch {
            /* the snapshot is an optimisation over the stale body, not a gate */
          }
        }
      } else if (youtubePreview && (res.trim_timeline || !res.segment_buffer_ready)) {
        timing.mark('attach_before_segments');
      }
      // NO RE-READ. This used to GET the session one more time here, on the
      // theory that "the backend can flip a session from HLS to progressive
      // behind the create response". It cannot, and the hop sat on every open:
      // measured 2026-11-01 on this box, that GET cost 21 ms median with a
      // 130-800 ms tail — a click-path round trip guarding an event that has
      // no writer. `session.kind` is only assigned by request-path helpers
      // (`_refresh_youtube_preview_urls`, `_apply_muxed_progressive_session`,
      // the create/mux branches), and the body in `res` is already
      // post-resolve: an instant create gets it back from the poll, an inline
      // create builds it after the resolve. If a flip is ever observed, the
      // fix is a backend field saying "kind may still change" — not a client
      // poll of the whole body on every click.
      const playback = resolvePreviewPlayback(url.trim(), res);
      // NO PRE-WARM BEFORE THE COMMIT. Tried 2026-11-09: a ranged fetch fired
      // from this handler, before React commits the state that attaches the
      // element, cost MORE than it saved - uninterruptible runs measured
      // 774 -> 1 133 ms and 1 040 -> 2 675 ms with res 29 -> 70 requests, and
      // the restricted (local-bytes-only) arm measured 720-2 203 ms against
      // 619-1 124 ms without it. The timing here is dominated by the browser's
      // media pipeline and by run-to-run noise (the SAME build measured 774 and
      // 1 133 ms on the SAME arm), so a lever cannot be credited from one run.
      setPreviewPlayback({
        ...playback,
        variantHeights: res.variant_heights ?? [],
        qualityLabels: mergedQualityLabels,
        activeHeight,
      });
      previewLoadedUrlRef.current = trimmedUrl;
      return true;
    } catch (err: any) {
      if (guard.handled) {
        // The start-phase timeout already tore the player down and marked the
        // error; the abort rejection of the create lands here — settle quietly.
        return false;
      }
      guard.settle();
      previewStartedRef.current = false;
      previewLoadedUrlRef.current = null;
      const aborted = err instanceof DOMException && err.name === 'AbortError';
      // A cut-short create is a deadline spent before first output; which side of
      // the first-output line it landed on decides the wording, so the KEY comes
      // from the table and no branch on a message is written here.
      const deadline = previewDeadlineVerdict({
        stage: guard.createResolved ? 'playback' : 'session',
        firstOutputArrived: false,
      });
      setError(aborted ? t(deadline.messageKey) : (err.message || t('Preview failed')));
      markPreviewError(trimmedUrl, aborted ? (guard.createResolved ? 'playback' : 'session') : 'session');
      setPreviewOpen(false);
      setPreviewVideoLoading(false);
      return false;
    }
  }, [url, trimEndSec, trimStartSec, vodDurationSec, previewSessionId, destroyPreviewPlayer, videoInfo, videoInfo?.qualities, videoInfo?.title]);

  /** Every user path that opens the main preview lands here (VOD card effect,
   *  Enter on the URL, WATCH PREVIEW buttons). canplay/error settle the timer. */
  const openPreview = useCallback(async (targetUrl?: string): Promise<boolean> => {
    const target = (targetUrl ?? url).trim();
    if (!target) return false;
    const done = timeUserAction('preview_open', {
      action: 'open',
      target,
      surface: 'main',
    });
    previewOpenDoneRef.current = done;
    let ok = false;
    try {
      ok = await openPreviewCore(targetUrl);
    } catch {
      ok = false;
    }
    if (!ok && previewOpenDoneRef.current === done) {
      // Invalid trim or superseded open: no error funnel ran for this click.
      previewOpenDoneRef.current = null;
      done(false);
    }
    return ok;
  }, [url, openPreviewCore]);

  // List-VOD click → main preview. selectVod records the clicked URL; once the
  // info fetch for it lands (and the video gate passes — the same conditions
  // that enable the WATCH PREVIEW button), open the preview. The pending flag
  // drops only when the user moves on to a different URL — NOT when the info
  // for the clicked URL is missing: a superseded fetch's finally{} clears
  // `loading` before the newest fetch lands, so dropping on videoInfoUrl
  // mismatch there would strand the newest click.
  useEffect(() => {
    const pendingUrl = autoOpenPreviewPendingRef.current;
    if (!pendingUrl) return;
    if (url.trim() !== pendingUrl) {
      autoOpenPreviewPendingRef.current = null;
      return;
    }
    // METADATA IS NOT A HARD GATE ON THE PREVIEW.
    //
    // Measured 2026-10-13, end to end: clicking a channel VOD created the video
    // element and then NOTHING happened for 49+ seconds - the element stayed
    // {src: "", paused: true, ct: 0, rs: 0} while the network carried ZERO
    // /api/preview/* requests. The cause was here: this effect returned early
    // unless /api/video-info had ALREADY landed for the clicked URL, and again
    // unless it carried a positive duration. When that fetch is slow or fails,
    // `videoInfoUrl !== pendingUrl` stays true forever, openPreview() is never
    // called, and the user gets a player shell that never even asks for a
    // source. A preview needs neither the duration nor the trim bounds to start
    // playing, so metadata may DELAY it but must never veto it.
    const waitedMs = Date.now() - (autoOpenPreviewClickedAtRef.current || 0);
    const infoReady =
      !loading &&
      videoInfoUrl === pendingUrl &&
      vodDurationSec > 0 &&
      trimEndSec > trimStartSec;
    // A URL that already names a video does not need metadata to OPEN: the
    // session resolve takes only the URL, and `openPreview` fetches the duration
    // in the background on its own. Waiting the full deadline for a paste was
    // measured on the goal arm (2026-10-30, `url:card`): 1 500 ms of dead wait
    // before the first byte, so the arm read 3 056-5 995 ms on a path whose
    // server legs are 312 ms (session) + 47 ms (playlist) + 625 ms (segment).
    // Unparseable text keeps the deadline -- there the preview genuinely cannot
    // start until the extract says what the thing is.
    const parseableUrl = !!detectUrlPlatform(pendingUrl) || isClipUrl(pendingUrl) || /^\d+$/.test(pendingUrl.trim());
    const infoDeadline = parseableUrl ? 0 : PREVIEW_OPEN_INFO_DEADLINE_MS;
    if (!infoReady && waitedMs < infoDeadline) return;
    autoOpenPreviewPendingRef.current = null;
    if (autoOpenPreviewDeadlineTimerRef.current != null) {
      window.clearTimeout(autoOpenPreviewDeadlineTimerRef.current);
      autoOpenPreviewDeadlineTimerRef.current = null;
    }
    void openPreview();
  }, [loading, videoInfoUrl, url, vodDurationSec, trimEndSec, trimStartSec, openPreview, autoOpenPreviewTick]);

  /**
   * RETRY button for the failing media only. First click re-runs just the
   * failed stage; after a failed retry the next click runs the full pipeline
   * end-to-end for that media (drop stale session + force fresh backend
   * extract — never touches other media/channels).
   */
  const retryPreview = useCallback(async () => {
    const ctx = previewRetryRef.current;
    if (!ctx) return;
    setError(null);
    previewRetryingRef.current = true;
    try {
      if (previewRetryMode(ctx) === 'full') {
        // Escalation: end-to-end for THIS media only. Delete any stale session
        // and clear the backend's per-URL caches (fatal/negative extract caches
        // live 30-300s) so the fresh POST re-extracts instead of re-raising.
        const sid = previewSessionIdRef.current;
        if (sid) {
          try { await apiDelete(`/api/preview/session/${sid}`); } catch { /* ignore */ }
        }
        try { await apiPost('/api/preview/invalidate', { url: ctx.url }); } catch { /* ignore */ }
      }
      if (ctx.stage === 'playback' && previewRetryMode(ctx) === 'stage') {
        // Stage retry: re-attach playback to the SAME session. The attach
        // effect reports success (canplay clears the context) or failure
        // (markPreviewError escalates attempts). No new session, no refresh.
        // A fresh guard bounds this phase too — the retry can land on the same
        // never-starting session (empty window-HLS playlist) and must not spin
        // forever a second time.
        armPreviewStartTimeout(ctx.url);
        setPreviewRetryTick((t) => t + 1);
        return;
      }
      // Session-stage retry and full retries both re-run create + attach.
      const ok = await openPreview();
      if (ok) {
        previewRetryingRef.current = false;
        setPreviewRetryBoth(null);
      }
    } catch (err: unknown) {
      previewRetryingRef.current = false;
      setError(err instanceof Error ? err.message : t('Preview failed'));
    }
  }, [openPreview, setPreviewRetryBoth]);

  // ─── YouTube preview warm — per-channel VOD limit ────────────────
  // mergeVodLists sorts vodVideos by created_at desc (newest first; see channelUtils.ts:157-160),
  // so slice(0, limit) reliably selects the most recent entries.
  //
  // 8 is the OWNER'S NUMBER ("if top 8 videos from each channel/platform, they
  // should be warm") and MUST equal the backend's `_CHANNEL_WARM_SLOTS_MAX`.
  // When the two disagree the backend evicts an entry the frontend still
  // believes is warm, and that click pays a cold extract instead of opening
  // instantly — the exact stall the warm tier exists to remove.
  const YOUTUBE_WARM_VOD_LIMIT = 8;

  // Warm YouTube extract cache while user reads the page (no UI update until Extract Info).
  useEffect(() => {
    const trimmed = url.trim();
    if (!trimmed || videoInfo?.title || loading) return;
    if (detectUrlPlatform(trimmed) !== 'youtube') return;
    const gen = ++youtubePrefetchGenRef.current;
    const timer = window.setTimeout(() => {
      if (gen !== youtubePrefetchGenRef.current) return;
      warmYoutubePreview(trimmed, 0);
    }, 450);
    return () => window.clearTimeout(timer);
  }, [url, videoInfo?.title, loading]);

  // Channel list: warm first YouTube rows + IntersectionObserver on scroll.
  useEffect(() => {
    if (tab !== 'channels' || !selectedChannelId || !youtubeEnabled) return;
    // defer batch warm while user is on a Twitch URL — frees INFO_EXECUTOR for Twitch info/preview.
    if (detectUrlPlatform(url.trim()) === 'twitch') return;
    const root = channelsScrollRef.current;
    if (!root) return;

    const youtubeUrls = visibleChannelVideos
      // Host-anchored via isShortsVideo, the same rule the Shorts/Clips split
      // uses, instead of a bare substring.
      //
      // THE TAB-LEVEL CLIP FILTER IS GONE, AND IT WAS THE SHORTS TAB'S WHOLE
      // PROBLEM: `isClipLikeFilter` is true for `shorts` as well as `clips`, so
      // on the Shorts tab this list was empty and the tab got no batch warm at
      // all — the one tab the owner browses was the one tab guaranteed cold.
      // Measured 2026-11-15 (`tmp/probe_shorts_vs_watch.py`, 5 runs per shape):
      // a cold Short answered `POST /api/preview/session` in p50 17 625 ms, the
      // same id as `/watch?v=` in 20 726 ms, and both ~100 ms warm. The rows
      // still carry the per-row refusal below, and what this batch posts is a
      // RESOLVE-only warm (`/api/preview/warm/batch` -> `kickoff_youtube_batch_warm`,
      // no full mux), so the "long-VOD path" the old comment feared is not
      // what this call would have taken.
      .filter((v) => isYoutubePlatformLabel(v.platform) && isPublicVideo(v)
        && v.content_kind !== 'clip')
      .filter((v) => !warmedUrlsRef.current.has(buildVodUrl(v)))
      .slice(0, YOUTUBE_WARM_VOD_LIMIT)
      .map((v) => buildVodUrl(v));
    warmYoutubePreviewBatch(youtubeUrls);

    let cleanup: (() => void) | undefined;
    const raf = requestAnimationFrame(() => {
      const rows = Array.from(root.querySelectorAll<HTMLElement>('[data-youtube-warm]'));
      cleanup = bindYoutubeChannelScrollWarm(root, rows);
    });
    return () => {
      cancelAnimationFrame(raf);
      cleanup?.();
    };
  }, [tab, selectedChannelId, youtubeEnabled, visibleChannelVideos, url, channelContentFilter]);

  // Twitch/Kick: warm the rows the channel list just RENDERED, not only the ones
  // a pointer happens to cross. The list appears on the expand click, so a fast
  // click on the first VOD row happens before any hover warm can start — and the
  // click then pays the whole GQL resolve. Measured 2026-10-30 with the gate's
  // vod arm (which clicks the row with no dwell): the clip-less row measured
  // 2 016-3 837 ms, while the same row after a 350 ms dwell measured 515-907 ms.
  // Bounded to the first two rows and deduped client-side for 90 s
  // (`warmTwitchVodPreview`), and the backend coalesces repeats anyway.
  useEffect(() => {
    if (tab !== 'channels' || !selectedChannelId) return;
    const urls: string[] = [];
    for (const v of visibleChannelVideos) {
      const kind = channelRowWarmKind(v.platform, {
        membersOnly: isMembersOnlyVideo(v),
        clip: v.content_kind === 'clip' || isClipLikeFilter(channelContentFilter),
        short: isShortsVideo(v),
      });
      if (kind !== 'vod') continue;
      urls.push(buildVodUrl(v));
      if (urls.length >= 2) break;
    }
    for (const u of urls) warmTwitchVodPreview(u, 120);
  }, [tab, selectedChannelId, visibleChannelVideos, channelContentFilter]);

  // Live status: state, batch poll, derived live entries and the add-channel
  // kick all live in the hook. The poll effect is registered HERE — same place
  // it was inline — so its ordering against every sibling effect is unchanged.
  const {
    channelLiveStatuses,
    selectedChannelFirstLiveEntry,
    selectedChannelLiveEntries,
    kickChannelLiveStatus,
  } = useChannelLiveStatus({
    selectedChannelId,
    savedChannelsLength: savedChannels.length,
    previewOpen,
  });

  useEffect(() => {
    if (!previewOpen || !previewPlayback?.url) return;
    // Where the last ~1.6 s of a cold YouTube VOD click hides: session_ready is
    // marked on the server write, this effect is the FIRST thing the client does
    // with the resolved playback, and `src_attached` is when the element owns the
    // URL. Measured 2026-10-31 (`url:card`, kind=progressive): ready 1.86 s ->
    // /stream.mp4 request 3.6 s with nothing in between but these two edges.
    previewTimingRef.current?.mark('player_effect');
    const previewPageUrl = previewLoadedUrlRef.current ?? url.trim();
    const youtubePreview = detectUrlPlatform(previewPageUrl) === 'youtube';
    let cancelled = false;
    let cleanup: (() => void) | undefined;
    let detachBuffering: (() => void) | undefined;
    let stallTimer: number | undefined;

    const setup = () => {
      if (cancelled) return;
      // A RE-ATTACH HAS NO FIRST FRAME YET. This ref is set true on the first
      // playing frame and was only reset on a NEW preview, so the playback-stage
      // retry (`previewRetryTick` re-runs this effect on the SAME session) started
      // with it true: the stall watchdog below would then reload the source 8 s
      // into the re-attach and paint "stalled" 8 s later, while the start guard
      // had granted that phase a longer budget (review, 2026-11-05).
      previewFirstFrameSeenRef.current = false;
      const video = previewVideoRef.current;
      if (!video) {
        requestAnimationFrame(setup);
        return;
      }
      // A LIVE stream's `waiting` events come from the live-edge cadence
      // itself (playlist refresh, level switch, live-sync nudge) and hls.js
      // recovers from those well inside one segment. 180 ms — right for a VOD
      // fragment gap on a hot socket — paints "Buffering…" over a picture that
      // never actually stopped. Measured 2026-11-12 in the owner's Chrome: the
      // live arm registers several `waiting` events per minute with no visible
      // freeze. Live gets one segment plus a margin; a genuine freeze still
      // paints and the 8 s stall watchdog reloads.
      const bufferingHandle = attachPreviewBufferingListeners(video, (stalling) => {
        if (!cancelled) setPreviewBuffering(stalling);
      }, bufferingPaintMsFor(previewIsLiveRef.current));
      previewBufferingClearRef.current = bufferingHandle.clearStall;
      detachBuffering = bufferingHandle.detach;
      const { url: playbackUrl, kind: playbackKind } = previewPlayback;

    setPreviewVideoLoading(true);
    setPreviewBuffering(false);
    setPreviewVideoReady(false);

    const performInitialSeek = () => {
      if (previewInitialSeekDoneRef.current) return;
      previewInitialSeekDoneRef.current = true;
      const start = previewTrimStartRef.current;
      const end = previewTrimEndRef.current;
      const clipRel = previewClipRelativeRef.current;
      const dashSegTimeline = previewTrimTimelineRef.current;
      let target = clipRel ? 0 : start;
      if (dashSegTimeline) {
        target = windowHlsVideoTimeSec(start, previewWindowHlsMuxStartRef.current);
      }
      if (Number.isFinite(target) && Math.abs(video.currentTime - target) > 0.25) {
        video.currentTime = target;
      }
      const vodT = dashSegTimeline
        ? previewWindowHlsMuxStartRef.current + video.currentTime
        : clipRel
          ? start + video.currentTime
          : Math.max(start, Math.min(video.currentTime, end));
      syncPreviewTimeUi(vodT, true);
    };

    const onCanPlay = () => {
      const settle = previewOpenDoneRef.current;
      if (settle) {
        previewOpenDoneRef.current = null;
        settle(true);
        recordUserEvent('preview_painted', {
          action: 'open', target: previewPageUrl, surface: 'main', ok: true,
        });
      }
      // The frame is up: the deferred metadata backfill may run now.
      const deferredMeta = previewMetaBackfillRef.current;
      if (deferredMeta) {
        previewMetaBackfillRef.current = null;
        deferredMeta();
      }
      // Playback genuinely started — any in-flight retry succeeded.
      previewRetryingRef.current = false;
      progressiveErrorRetriesRef.current = 0;
      setPreviewRetryBoth(null);
      previewStartTimeoutRef.current?.markReady();
      setPreviewVideoReady(true);
      setPreviewBuffering(false);
      setPreviewVideoLoading(false);
      previewTimingRef.current?.mark('canplay');
      video.volume = PREVIEW_DEFAULT_VOLUME;
      previewVolumeRef.current = PREVIEW_DEFAULT_VOLUME;
      setPreviewVolume(PREVIEW_DEFAULT_VOLUME);
      // AUDIBLE AFTER THE FRAME, NOT BEFORE IT. This used to do
      // `video.muted = false` here, one line before `play()` - i.e. it handed
      // Chromium a request it is allowed to refuse (autoplay policy) and then
      // paid a rejected promise plus a second `play()` in the catch below. The
      // element stays muted for the first play and `onFirstPlaying` makes it
      // audible on the same event that ends the spinner.
      performInitialSeek();
      if (!previewInitialPlayDoneRef.current && video.paused) {
        previewInitialPlayDoneRef.current = true;
        // Take the SOUND only if no preview opened/resumed since this load
        // began. The other previews keep playing, muted - they are never paused.
        claimAudioFocusIfNewest(previewSilenceRef.current, previewLoadSinceRef.current);
        // MARKS for the canplay -> playing gap. Measured 2026-10-30 on a vod arm
        // that reported 5 618 ms while every server leg had answered by +760 ms:
        // the video sat ready and paused. Without these two marks the gap can
        // only be guessed at (seek flush vs autoplay rejection vs decode).
        previewTimingRef.current?.mark('play_called');
        void video.play().then(() => {
          previewTimingRef.current?.mark('play_resolved');
        }).catch(() => {
          // Muted already, so the autoplay policy is not the reason: one more
          // attempt, then let the stall watchdog own it.
          previewTimingRef.current?.mark('play_rejected_muted');
          void video.play().catch(() => {});
        });
      }
      if (video.readyState >= 3 && !video.paused && video.currentTime > 0.02) {
        previewTimingRef.current?.markFirstPlayable('canplay_already_playing');
      }
    };

    const clearStallUi = () => {
      if (cancelled) return;
      setPreviewVideoLoading(false);
      setPreviewBuffering(false);
    };
    video.addEventListener('playing', clearStallUi);
    // A PREVIEW THAT OPENS FAST AND THEN HANGS IS A FAILED PREVIEW.
    //
    // Measured 2026-11-05 (see src/playbackStallWatchdog.ts): the hold arm froze
    // in 4 of 6 runs and nothing in the app ever ended the wait — hls.js fires
    // no fatal error for "the clock stopped", so the fatal path above never ran
    // and the spinner stayed. One reload of the source, then the retry UI.
    const stallWatchdog = createPlaybackStallWatchdog({
      now: () => performance.now(),
      getCurrentTime: () => previewVideoRef.current?.currentTime ?? 0,
      isPaused: () => previewVideoRef.current?.paused ?? true,
    });
    stallTimer = window.setInterval(() => {
      if (cancelled) return;
      const v = previewVideoRef.current;
      // Only after a first frame: before that the start guard already owns the
      // click, and a seek is a legitimate silence.
      if (!v || !previewFirstFrameSeenRef.current || v.paused || v.seeking) {
        stallWatchdog.reset();
        return;
      }
      const action = stallWatchdog.sample();
      if (action === 'reload') {
        const hls = previewHlsRef.current;
        previewTimingRef.current?.mark(
          'playback_stall_reload',
          `ct=${v.currentTime.toFixed(1)} buffered=${v.buffered.length ? v.buffered.end(v.buffered.length - 1).toFixed(1) : 'n/a'}`,
        );
        if (hls) {
          try {
            hls.stopLoad();
            hls.loadSource(playbackUrl);
            hls.startLoad();
          } catch {
            /* a dead instance is the fatal path's business */
          }
        }
      } else if (action === 'give_up') {
        previewTimingRef.current?.mark('playback_stall_giveup', `ct=${v.currentTime.toFixed(1)}`);
        window.clearInterval(stallTimer);
        stallTimer = undefined;
        setError(t('Preview stalled — try again'));
        setPreviewVideoLoading(false);
        setPreviewBuffering(false);
        previewStartedRef.current = false;
        markPreviewError(previewPageUrl, 'playback');
        previewStartTimeoutRef.current?.settle();
      }
    }, 1000);
    // Native (non-hls.js) playback error — no Hls.Events.ERROR pipeline exists,
    // so a dead source must surface here or the spinner never terminates.
    const onNativeError = () => {
      if (cancelled) return;
      // A progressive source that fails is usually the server still MUXING it
      // (PreviewMuxPending → 503 + Retry-After, documented as "poll /status
      // then retry stream.mp4"). The 20 s start watchdog used to be the only
      // recovery, so a cold pasted VOD sat on a dead element for the whole
      // window — measured 2026-10-30, `url:card` arm: NO MEDIA at 30 s with
      // `kind=progressive` and one 503 in the API log. Re-attach at once,
      // bounded, instead of waiting out the watchdog.
      if (playbackKind === 'progressive' && progressiveErrorRetriesRef.current < 4) {
        progressiveErrorRetriesRef.current += 1;
        window.setTimeout(() => {
          if (!cancelled) setPreviewRetryTick((t) => t + 1);
        }, 150 * progressiveErrorRetriesRef.current);  // 150/300/450/600 ms: a mux that lands in ~1 s must not cost 4 s of backoff
        return;
      }
      setError(t('Preview playback failed — try again'));
      setPreviewVideoLoading(false);
      previewStartedRef.current = false;
      previewLoadedUrlRef.current = null;
      markPreviewError(previewPageUrl, 'playback');
      previewStartTimeoutRef.current?.settle();
    };
    const onFirstPlaying = () => {
      previewTimingRef.current?.markFirstPlayable();
      previewApplyDefaultLevelRef.current?.();
      previewApplyDefaultLevelRef.current = null;
      // The frame is on screen - audio may join now (see `previewAudible`).
      // React writes `muted={previewMuted}` on the next commit, so a user who
      // muted before the first frame keeps their choice. Also re-check the
      // audio-focus owner here: going audible is async, and another preview may
      // have claimed the sound in the meantime (measured 2026-11-15, 3 previews
      // opened 150 ms apart all ended muted because each late unmute beat the
      // next claim).
      setPreviewAudible(true);
      if (!ownsAudioFocus(previewSilenceRef.current)) previewSilenceRef.current();
    };
    video.addEventListener('playing', onFirstPlaying, { once: true });

    if (playbackKind === 'progressive') {
      const meta = previewSessionMetaRef.current;
      const activeH = meta?.activeHeight
        ?? previewPlayback.activeHeight
        ?? PREVIEW_CLIP_DEFAULT_HEIGHT;
      const syncProgressiveLevels = (
        mapped: PreviewLevelOption[],
        defaultIndex: number,
      ) => {
        if (cancelled) return;
        setPreviewLevels(mapped);
        setPreviewQualityLevel(defaultIndex);
        const picked = mapped[defaultIndex];
        if (picked?.height) previewRequestedHeightRef.current = picked.height;
      };
      const levelOpts = {
        variantHeights: meta?.variantHeights ?? previewPlayback.variantHeights,
        qualityLabels: meta?.qualityLabels
          ?? previewPlayback.qualityLabels
          ?? videoInfo?.qualities,
        initialHeight: activeH,
        allowHeights: detectUrlPlatform(previewPageUrl) === 'youtube'
          ? youtubePreviewAllowHeights({
            isLive: meta?.isLive ?? previewIsLiveRef.current,
            anonymous: meta?.anonymous ?? false,
          })
          : undefined,
      };
      const immediate = resolveProgressivePreviewLevels(levelOpts);
      syncProgressiveLevels(immediate.mapped, immediate.defaultIndex);
      void resolveProgressivePreviewLevelsAsync(
        previewPageUrl,
        levelOpts,
        async (clipUrl) => {
          const clipInfo = await apiGet<VideoInfo>(
            `/api/info/clip?id=${encodeURIComponent(clipUrl)}`,
          );
          return clipInfo.qualities;
        },
      ).then(({ mapped, defaultIndex, qualityLabels: resolvedLabels }) => {
        if (resolvedLabels?.length && meta) {
          previewSessionMetaRef.current = {
            ...meta,
            qualityLabels: resolvedLabels,
          };
        }
        if (mapped.length !== immediate.mapped.length) {
          syncProgressiveLevels(mapped, defaultIndex);
        }
      }).catch(() => { /* keep immediate levels */ });
      previewAppliedHeightRef.current = activeH;
      const syncClipRelative = () => {
        const start = previewTrimStartRef.current;
        const end = previewTrimEndRef.current;
        previewClipRelativeRef.current = isClipRelativePreviewDuration(
          video.duration,
          vodDurationSecRef.current,
          end - start,
        );
      };
      const onLoadedMeta = () => {
        syncClipRelative();
        handlePreviewLoadedMetadata();
      };
      attachProgressivePreview(video, playbackUrl);
      previewTimingRef.current?.mark('src_attached');
      const cleanupRecovery = bindProgressivePreviewRecovery({
        video,
        playbackUrl,
        getSessionId: () => previewSessionIdRef.current,
        youtube: youtubePreview,
        extractSource: previewExtractSourceRef.current,
        getResumeSec: () => previewSeekTargetRef.current ?? video.currentTime,
        apiPost,
        onRefreshing: () => setPreviewBuffering(true),
        onFatal: () => {
          setError(t('Preview interrupted — try again'));
          setPreviewVideoLoading(false);
          markPreviewError(previewPageUrl, 'playback');
          previewStartTimeoutRef.current?.settle();
        },
        onSessionRefresh: (res) => {
          previewPendingSeekSecRef.current = previewSeekTargetRef.current ?? video.currentTime;
          const ok = applyPreviewSessionRefresh(res as PreviewSessionResponse);
          if (ok) setPreviewBuffering(false);
          return ok;
        },
      });
      video.addEventListener('loadedmetadata', onLoadedMeta, { once: true });
      // Named, so a preview that is torn down before its first `canplay` does
      // not keep this closure on the persistent <video> (audit 2026-11-01).
      const onCanPlayOnce = () => {
        syncClipRelative();
        onCanPlay();
      };
      video.addEventListener('canplay', onCanPlayOnce, { once: true });
      cleanup = () => {
        video.removeEventListener('loadedmetadata', onLoadedMeta);
        video.removeEventListener('canplay', onCanPlayOnce);
        video.removeEventListener('playing', clearStallUi);
        cleanupRecovery();
        detachProgressivePreview(video);
        sessionGoneRef.current = null;
      };
      return;
    }

    if (Hls.isSupported()) {
      const attachViaHls = () => {
        const dashSegTimeline = previewTrimTimelineRef.current;
      let staleSessionFired = false;
      let player: PreviewHlsPlayer | null = null;
      const markSessionGone = (reason: string) => {
        if (staleSessionFired) return;
        staleSessionFired = true;
        const msg = t('Preview expired — refresh and try again');
        console.warn('[VOD.RIP preview] session gone:', reason);
        setError(msg);
        setPreviewVideoLoading(false);
        previewStartedRef.current = false;
        previewLoadedUrlRef.current = null;
        markPreviewError(previewPageUrl, 'session');
        previewStartTimeoutRef.current?.settle();
        player?.destroy();
        previewHlsRef.current = null;
        setHlsRef(null);
      };
      sessionGoneRef.current = markSessionGone;
      // NOTHING WATCHED THE SESSION AFTER PLAYBACK STARTED. Measured 2026-11-05
      // (tmp/fatal-recover-probe.mjs): DELETE the session while `currentTime` was
      // advancing at 40.7 s and the page made no request for a new session in the
      // next 30 s - hls.js keeps retrying a dead playlist WITHOUT a fatal, so the
      // 404 branch above (the only caller of `markSessionGone`) never ran, and the
      // `/status` poll only ever ran until READY. The owner's player therefore
      // showed a frozen picture with no error and no recovery.
      //
      // This is the missing observer: one cheap GET every 5 s while a session is
      // attached (56 ms median server-side, measured in previewPlayerUtils). A
      // 404/410 is the app's OWN resource disappearing - capacity eviction or the
      // reaper - so it takes exactly the path a 404 fatal takes, which already
      // re-creates the session through the retry ladder.
      const hlsConfig: Partial<Hls['config']> = {
        // Play-first: start playback once ~3 s are buffered instead of waiting
        // for 20 s (6 s delayed first frame on slow Twitch CDN fetches).
        // Window-HLS keeps a larger buffer because the chunk is muxed.
        maxBufferLength: dashSegTimeline ? 60 : 3,
        maxMaxBufferLength: dashSegTimeline ? 180 : 6,
        // THE FIRST FRAGMENT MUST BE THE CHEAPEST ONE. Measured 2026-11-15 on
        // the owner's tab (`tmp/probe_gap.mjs`, timeline of one press): the
        // server produced a 360p segment in 238 ms p50 (130-987 ms over 15
        // samples), yet the card spent 2 300-3 700 ms to its first frame. The
        // gap was the LEVEL: without `startLevel` hls.js picks by ABR from its
        // own bandwidth estimate, and the YouTube master lists 1080p FIRST
        // (4.5 Mbit, ~900 KB fragments) - the first fragment alone cost
        // 1 065 ms of that window. `LivePlayerPopup` already starts at level 0
        // (the LOWEST manifest level, hls.js 1.6.2 sorts ascending) and its
        // first frame is cheap; the card never got the same rule. ABR climbs
        // back to source quality on its own once the picture is moving, so this
        // trades nothing the viewer keeps - it only refuses to pay 900 KB
        // before the first frame.
        startLevel: 0,
        // The level's FIRST fragment is fetched with the playlist instead of
        // after it: one round-trip saved on the slowest hop of a cold press.
        startFragPrefetch: true,
        // FAST-FAIL LOADERS (2026-10-30). hls.js 1.6 deprecated
        // fragLoadingTimeOut/manifestLoadingTimeOut in favour of the policy
        // objects; the old pair left a STALLED master or media playlist holding
        // the arm for the full 10 s. Measured outliers on this box (vod arm
        // 3 360-5 618 ms) all had one thing in common: a single playlist request
        // that took seconds while every other leg answered in milliseconds. A
        // retry on a fresh socket is cheap and usually immediate, so a slow
        // first byte is worth abandoning at 3 s and handing to the retry, which
        // is what the policy below does (0 ms backoff, two attempts). Muxed
        // window-HLS keeps its long budget: its playlist is produced by OUR
        // mux, and giving up on it early would abandon work that is about to
        // land.
        fragLoadPolicy: dashSegTimeline
          ? { default: { maxTimeToFirstByteMs: 20000, maxLoadTimeMs: 90000, timeoutRetry: { maxNumRetry: 1, retryDelayMs: 0, maxRetryDelayMs: 0 }, errorRetry: { maxNumRetry: 2, retryDelayMs: 500, maxRetryDelayMs: 2000 } } }
          : { default: { maxTimeToFirstByteMs: 3000, maxLoadTimeMs: 8000, timeoutRetry: { maxNumRetry: 2, retryDelayMs: 0, maxRetryDelayMs: 0 }, errorRetry: { maxNumRetry: 3, retryDelayMs: 300, maxRetryDelayMs: 2000 } } },
        playlistLoadPolicy: dashSegTimeline
          ? { default: { maxTimeToFirstByteMs: 10000, maxLoadTimeMs: 30000, timeoutRetry: { maxNumRetry: 1, retryDelayMs: 0, maxRetryDelayMs: 0 }, errorRetry: { maxNumRetry: 2, retryDelayMs: 500, maxRetryDelayMs: 2000 } } }
          : { default: { maxTimeToFirstByteMs: 3000, maxLoadTimeMs: 6000, timeoutRetry: { maxNumRetry: 2, retryDelayMs: 0, maxRetryDelayMs: 0 }, errorRetry: { maxNumRetry: 3, retryDelayMs: 300, maxRetryDelayMs: 2000 } } },
        // THE AD-STRIPPING LOADER IS TWITCH-ONLY. It rewrites Twitch
        // playlists and rotates Twitch ad breaks; on any other platform it is
        // a plain pLoader with the rewriting off — and it was still installed
        // for YouTube, where it swallowed the manifest's HTTP status (a thrown
        // `Error("HTTP 409")` carries no `response.code`) and re-fetched the
        // master ~50x/s. Measured 2026-11-08 on the owner's screen: 1 435
        // `409 .../master.m3u8` in 15 s on a YouTube preview whose session was
        // progressive, i.e. a route that can never answer — the owner's
        // "youtube keeps loading forever". Off-Twitch the stock loader reports
        // the 409 and the recovery below can switch the source.
        ...(detectUrlPlatform(previewPageUrl) === 'twitch' ? twitchAdBlockHlsConfig({
          // vaft midroll rotation: on repeated ad-tainted refreshes the
          // backend swaps the live session's usher master in place (404 for
          // non-Twitch / non-usher sessions — the pLoader keeps stripping).
          onAdRotation: createTwitchAdRotationHandler({
            getSessionId: () => previewSessionIdRef.current,
            getHls: () => previewHlsRef.current,
            getVideo: () => previewVideoRef.current,
            requestRotation: (sid) =>
              apiPost<{ ok?: boolean; master_url?: string }>(`/api/preview/live/rotate/${sid}`, {}),
          }),
        }) : {}),
        ...(previewIsLiveRef.current ? {
          liveSyncDuration: 3,
          liveMaxLatencyDuration: 10,
          liveDurationInfinity: true,
          maxLiveSyncPlaybackRate: 1.5,
        } : {}),
        // The mux-window element clock is CHUNK-LOCAL: an absolute VOD second
        // handed to hls.js here is clamped to the chunk edge (see
        // previewAttachStartPosition).
        startPosition: previewAttachStartPosition(
          previewPendingSeekSecRef.current ?? previewTrimStartRef.current,
          Boolean(dashSegTimeline),
          previewWindowHlsMuxStartRef.current,
          previewIsLiveRef.current,
        ),
        // peel stale-session 404s out of the HLS retry loop. Without
        // this, a player that comes back after a backend restart retries the
        // same dead manifest URLs forever and the user sees only INFO 404 lines.
        xhrSetup: (xhr) => {
          const requestUrl = xhr.responseURL || '';
          xhr.addEventListener('readystatechange', () => {
            if (xhr.readyState === 4 && (xhr.status === 404 || xhr.status === 410)) {
              try {
                // Scope to THIS session: the previous click's session is deleted on
                // open, and its in-flight requests 404 afterwards. Treating that as
                // this preview expiring killed a healthy second preview at 2 022 ms
                // (measured 2026-10-28, session c728aa94).
                const url = xhr.responseURL || requestUrl;
                if (!isCurrentPreviewRequest(url, previewSessionIdRef.current)) return;
                const body = xhr.responseText || '';
                if (body.includes('not found or expired')
                  || body.includes('Unknown preview resource')) {
                  markSessionGone(`xhr ${xhr.status}`);
                }
              } catch { /* ignore */ }
            }
          });
        },
      };
      let networkRetries = 0;
      let urlRefreshTried = false;
      const sid = previewSessionId;
      const playerCap = measurePlayerHeightCap(
        previewContainerRef.current ?? previewPanelRef.current,
        previewVideoAspectRef.current,
      );
      const fallbackHeights = mergeVariantHeights(
        previewPlayback.variantHeights,
        parseQualityHeights(videoInfo?.qualities ?? []),
      );
      const meta = previewSessionMetaRef.current;
      const initialHlsHeight = resolveInitialHlsPreviewHeight(
        isClipUrl(previewPageUrl),
        playerCap,
        {
          youtube: youtubePreview,
          variantHeights: fallbackHeights,
          activeHeight: meta?.activeHeight ?? previewPlayback.activeHeight,
        },
      );
      // Quality policy: YouTube VOD/anonymous previews cap the menu at 360p;
      // live sessions with user cookies may raise to 1080p.
      const allowHeights = youtubePreview
        ? youtubePreviewAllowHeights({
          isLive: meta?.isLive ?? previewIsLiveRef.current,
          anonymous: meta?.anonymous ?? false,
        })
        : undefined;
      // HOW LONG DOES A FATAL COST? (§144 residual)
      //
      // The recovery path retries with `networkRetries * 500` backoff, then a URL
      // refresh, then gives up. Nothing measured the gap in between, so "the
      // recreate is fast" and "the recreate costs 6 s of black" both looked the
      // same in a gate run - the soak only sees the clock freeze, never the cause.
      // `hls_fatal` / `hls_recovered_after_fatal` bracket it, per fatal, with the
      // count so a retry storm is visible instead of averaging away.
      let fatalCount = 0;
      // One 409→progressive switch per attach. The effect re-runs with the new
      // source, so this is per-preview-instance, not per-session: a second 409
      // after the switch must NOT stack a second switch.
      let flippedToProgressive = false;
      // The recovery mark is attached per fatal; without a handle it outlives the
      // effect (`cleanup()` cannot remove an anonymous listener) and the NEXT
      // preview's `playing` would report a recovery for a session that never
      // recovered. Keep the handle, drop it in `cleanup`, and capture `n` at
      // attach time so two listeners cannot both print the latest count.
      let fatalPlaying: (() => void) | null = null;
      const onHlsManifestParsed = (hls: Hls) => {
        const pending = previewPendingSeekSecRef.current;
        if (pending != null && pending > 0 && !previewTrimTimelineRef.current) {
          previewPendingSeekSecRef.current = null;
          previewSeekTargetRef.current = null;
          syncPreviewTimeUi(pending, true);
          hls.startLoad(pending);
        }
        if (previewTrimTimelineRef.current) {
          const start = previewTrimStartRef.current;
          const end = previewTrimEndRef.current;
          previewClipRelativeRef.current = isClipRelativePreviewDuration(
            vodDurationSecRef.current,
            vodDurationSecRef.current,
            end - start,
          );
        }
      };
      const onHlsError = (data: PreviewHlsErrorData, hlsPlayer: PreviewHlsPlayer) => {
        const status = data?.response?.code;
        // EVERY hls.js error reaches the diagnostic trace, fatal or not.
        //
        // Measured 2026-11-12: a click that ended in `start_timeout:playback`
        // at 60 003 ms left no evidence of any kind. The non-fatal half matters
        // most — hls.js retries those silently, so a stream that only ever
        // produces recoverable errors looks identical to a stream that produces
        // none until the deadline fires. `resp=` carries the HTTP status when
        // there was one; without it "sem resposta do servidor" has no number.
        noteDiag(
          'hls_error',
          `type=${String(data?.type)} details=${String(data?.details)} ` +
            `fatal=${data?.fatal === true ? 1 : 0}` +
            (status !== undefined ? ` http=${status}` : ' http=none') +
            (data?.response?.text ? ` text=${String(data.response.text).slice(0, 60)}` : '') +
            (data?.response?.url ? ` url=${String(data.response.url).slice(-60)}` : ''),
        );
        // The request that failed may belong to ANOTHER session: a playlist body
        // carrying stale `/api/preview/hls/<old-sid>/…` URLs makes hls.js report
        // that 404 against THIS instance. Measured 2026-10-28 (tmp/probe-vod.mjs,
        // 4 of 5 reps): `session gone: hls 404` fired while the failing URL was
        // `/api/preview/hls/1c696f14…/resource?id=b55daa06` — a different session
        // — and the healthy preview was destroyed at 1 156-1 456 ms. Attribute the
        // failure to a session first; only a CURRENT-session 404 means expiry.
        const failedUrl = String(
          (data as { response?: { url?: string }; url?: string })?.response?.url
            ?? (data as { url?: string })?.url
            ?? '',
        );
        const ownedByCurrentSession = isCurrentPreviewRequest(failedUrl, previewSessionIdRef.current);
        if ((status === 404 || status === 410) && !ownedByCurrentSession) {
          // Not ours: ignore it here so a foreign body cannot kill this preview.
          return;
        }
        // A 409 ON OUR OWN MASTER MEANS "THIS SESSION IS PROGRESSIVE — USE
        // stream.mp4", AND hls.js RETRIES IT FOREVER.
        //
        // Measured 2026-11-08 on the owner's screen (YouTube channel row
        // `titiltei`): 26 consecutive `409 /api/preview/hls/<sid>/master.m3u8`
        // in 500 ms while the player showed the spinner, and the owner's report
        // is exactly "youtube keeps loading forever, kick and twitch work".
        // The create body said `kind=hls`; the session flipped to progressive a
        // moment later and nothing re-read the body, so the HLS branch stayed
        // bound to a route that can never answer. Switch the source once.
        // `response.url` is empty on some transport-level failures, so the
        // ownership test is the SID we are already bound to: the only route in
        // this app that answers 409 on a manifest is
        // `/api/preview/hls/<sid>/master.m3u8` for a progressive session.
        if (status === 409 && sid && sid === previewSessionIdRef.current) {
          if (flippedToProgressive) return; // already switching; do not stack
          previewTimingRef.current?.mark('session_flipped_progressive', 'hls 409 -> stream.mp4');
          flippedToProgressive = true;
          hlsPlayer.destroy();
          previewHlsRef.current = null;
          // NO RE-READ: the 409 IS the instruction ("this session is progressive
          // - use stream.mp4"). Asking the body back raced the flip and burned
          // the single switch this handler allows.
          setPreviewPlayback((p) => (p
            ? { ...p, url: directApiUrl(`/api/preview/hls/${sid}/stream.mp4`), kind: 'progressive' }
            : p));
          return;
        }
        if (!data.fatal) return;
        // Bracketed BEFORE the own-session 404 branch, which returns early: a
        // manifest 404 that tears the session down is a fatal too, and it used to
        // be the one class of fatal with no `hls_fatal` mark at all.
        fatalCount += 1;
        const fatalN = fatalCount;
        const fatalAt = performance.now();
        previewTimingRef.current?.mark(
          'hls_fatal',
          `n=${fatalN} type=${String(data.type)} details=${String(data.details)}`,
        );
        if (fatalPlaying) video.removeEventListener('playing', fatalPlaying);
        fatalPlaying = () => {
          previewTimingRef.current?.mark(
            'hls_recovered_after_fatal',
            `fatal→playing=${(performance.now() - fatalAt).toFixed(0)}ms n=${fatalN}`,
          );
        };
        video.addEventListener('playing', fatalPlaying, { once: true });
        if ((status === 404 || status === 410) && sid === previewSessionIdRef.current) {
          markSessionGone(`hls ${status}`);
          return;
        }
        switch (data.type) {
          case Hls.ErrorTypes.NETWORK_ERROR:
            if (networkRetries < 2) {
              networkRetries += 1;
              window.setTimeout(() => {
                if (!cancelled) {
                  // startLoad() alone is a no-op after a fatal manifest error
                  // (levels empty → StreamController returns immediately);
                  // re-loadSource forces a fresh manifest fetch.
                  hlsPlayer.hls.loadSource(playbackUrl);
                  hlsPlayer.hls.startLoad();
                }
              }, networkRetries * 500);
              break;
            }
            if (youtubePreview && sid && !urlRefreshTried) {
              urlRefreshTried = true;
              networkRetries = 0;
              void apiPost(`/api/preview/session/${sid}/refresh`, {})
                .then(() => {
                  if (cancelled) return;
                  hlsPlayer.hls.loadSource(playbackUrl);
                  hlsPlayer.hls.startLoad();
                })
                .catch((err: unknown) => {
                  setError(err instanceof Error ? err.message : t('Preview playback failed — try again'));
                  setPreviewVideoLoading(false);
                  previewStartedRef.current = false;
                  markPreviewError(previewPageUrl, 'playback');
                  previewStartTimeoutRef.current?.settle();
                  hlsPlayer.destroy();
                  previewHlsRef.current = null;
                });
              break;
            }
            setError(t('Preview playback failed — try again'));
            setPreviewVideoLoading(false);
            previewStartedRef.current = false;
            markPreviewError(previewPageUrl, 'playback');
            previewStartTimeoutRef.current?.settle();
            hlsPlayer.destroy();
            previewHlsRef.current = null;
            break;
          case Hls.ErrorTypes.MEDIA_ERROR:
            hlsPlayer.hls.recoverMediaError();
            break;
          default:
            setError(t('Preview playback failed — try again'));
            setPreviewVideoLoading(false);
            previewStartedRef.current = false;
            markPreviewError(previewPageUrl, 'playback');
            previewStartTimeoutRef.current?.settle();
            hlsPlayer.destroy();
            previewHlsRef.current = null;
            break;
        }
      };

      player = createPreviewHlsPlayer({
        video,
        url: playbackUrl,
        config: hlsConfig,
        levels: {
          initialHeight: initialHlsHeight,
          fallbackHeights,
          allowHeights,
          cheapestUntilFirstFrame: true,
          firstFrameSeen: () => previewFirstFrameSeenRef.current,
          pinLoadLevel: true,
          capAbrToPinnedLevel: true,
          onLevels: setPreviewLevels,
          onPinned: (mapped, targetIndex) => {
            syncPreviewHlsLevels(mapped, targetIndex);
            const picked = mapped[targetIndex];
            if (picked?.height) previewAppliedHeightRef.current = picked.height;
          },
        },
        onManifestParsed: onHlsManifestParsed,
        onError: onHlsError,
      });
      const hls = player.hls;
      previewHlsRef.current = hls;
      setHlsRef(hls);
      // A windowed Twitch/Kick VOD (thousands of segments served as a ~60 s
      // window) has two lifecycle needs the generic path cannot meet: tell the
      // trim timeline the element's offset, and CONTINUE past the window's own
      // ENDLIST by sliding to the next window when the fragment list runs out.
      // Inert unless the parsed level actually is a window. YouTube has its own
      // mux window and its own slide (`seekYoutubeWindowHls`), so the long-VOD
      // wiring is only for the Twitch/Kick arms — same gate as the seek block.
      const detachLongVodWindow = youtubePreview ? () => {} : bindLongVodWindow({
        hls,
        video,
        sessionId: sid ?? previewSessionIdRef.current ?? '',
        trimStart: previewTrimStartRef,
        trimEnd: previewTrimEndRef,
        trimTimeline: previewTrimTimelineRef,
        muxStart: previewWindowHlsMuxStartRef,
        muxEnd: previewWindowHlsMuxEndRef,
        windowStart: previewLongVodWindowStartRef,
        windowSpan: previewLongVodWindowSpanRef,
      });
      // Called once the first frame is on screen: apply the captured default
      // rung (the one the player box and the session's own height ask for).
      previewApplyDefaultLevelRef.current = () => {
        previewFirstFrameSeenRef.current = true;
        player?.syncLevels(true);
      };
      video.addEventListener('canplay', onCanPlay, { once: true });
      cleanup = () => {
        sessionGoneRef.current = null;
        detachLongVodWindow();
        if (fatalPlaying) video.removeEventListener('playing', fatalPlaying);
        video.removeEventListener('canplay', onCanPlay);
        video.removeEventListener('playing', clearStallUi);
        player?.destroy();
        previewHlsRef.current = null;
      };
      return;
      };

      // Define the HLS fallback before selecting the optional MSE path.
      if (USE_MSE_DIRECT && youtubePreview && previewTrimTimelineRef.current) {
        const sid = previewSessionIdRef.current;
        const mse = msePlayerRef.current;
        if (!sid || !mse) {
          setError(!sid ? "Preview session missing" : "MSE player unavailable");
          setPreviewVideoLoading(false);
          markPreviewError(previewPageUrl, !sid ? 'session' : 'playback');
          previewStartTimeoutRef.current?.settle();
          return;
        }
        const onMseCanPlay = () => {
          if (!cancelled) onCanPlay();
        };
        mse.attach(sid)
          .then(() => {
            if (cancelled) return;
            mseActiveRef.current = true;
            // attach waits for appends; canplay may already have fired.
            if (video.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA) onMseCanPlay();
            else video.addEventListener('canplay', onMseCanPlay, { once: true });
          })
          .catch((err: unknown) => {
            if (cancelled) return;
            mseActiveRef.current = false;
            video.removeEventListener('canplay', onMseCanPlay);
            console.error("[MSE] attach failed, falling back to hls.js:", err);
            attachViaHls();
          });
        cleanup = () => {
          mseActiveRef.current = false;
          video.removeEventListener('canplay', onMseCanPlay);
          mse.destroy();
        };
        return;
      }
      attachViaHls();
      return; // hls.js owns this session — do not fall through to native/unsupported

    }

    if (video.canPlayType('application/vnd.apple.mpegurl')) {
      video.src = playbackUrl;
      video.addEventListener('canplay', onCanPlay, { once: true });
      // Native playback has no hls.js ERROR pipeline — without this listener a
      // dead source (404/expired URL) left the 'Starting…' spinner forever.
      video.addEventListener('error', onNativeError, { once: true });
      cleanup = () => {
        video.removeEventListener('canplay', onCanPlay);
        video.removeEventListener('error', onNativeError);
        video.removeEventListener('playing', clearStallUi);
        video.removeAttribute('src');
        video.load();
      };
      return;
    }

    setError(t('HLS playback is not supported in this browser'));
    setPreviewVideoLoading(false);
    markPreviewError(previewPageUrl, 'playback');
    previewStartTimeoutRef.current?.settle();
    };

    setup();
    return () => {
      cancelled = true;
      if (stallTimer !== undefined) window.clearInterval(stallTimer);
      previewBufferingClearRef.current = null;
      detachBuffering?.();
      cleanup?.();
    };
  }, [previewOpen, previewPlayback, previewSessionId, previewRetryTick]);

  /**
   * The app's own session can disappear MID-PLAYBACK - capacity eviction or the
   * disk reaper - and nothing noticed. Measured 2026-11-05 with a real fault
   * injection (tmp/fatal-recover-probe.mjs): `DELETE /api/preview/session/<sid>`
   * while `currentTime` was advancing at 40.7 s, and the page asked for nothing
   * for the next 30 s. `hls.js` keeps re-requesting the dead playlist WITHOUT a
   * fatal, so the only 404 handler (`markSessionGone`) never ran, and the
   * `/status` poll only ever ran until the session was READY.
   *
   * 5 s is the cheapest rate that still turns an eviction into a re-open inside
   * one or two live segments; `/status` measured 56 ms median server-side. The
   * handler already existed - this only supplies the missing observation.
   */
  useEffect(() => {
    const sid = previewSessionId;
    if (!sid) return;
    const iv = window.setInterval(() => {
      void fetch(`/api/preview/session/${sid}/status`, { cache: 'no-store' })
        .then((r) => {
          if (r.status === 404 || r.status === 410) sessionGoneRef.current?.(`liveness ${r.status}`);
        })
        .catch(() => { /* a network blip is not a dead session */ });
    }, 5000);
    return () => window.clearInterval(iv);
  }, [previewSessionId]);

  useEffect(() => {
    if (!previewYoutubeEmbedUrl) return;
    const onMessage = (event: MessageEvent) => {
      // YouTube's IFrame API delivers `infoDelivery` events with `currentTime`
      // via postMessage. The safe way to filter them is by comparing
      // `event.source` against the iframe's contentWindow — checking origin
      // alone is unreliable because YouTube occasionally proxies through
      // related origins.
      const iframe = previewYoutubeIframeRef.current;
      if (!iframe || event.source !== iframe.contentWindow) {
        // Fall back: also accept messages whose origin is the embed origin.
        if (event.origin !== 'https://www.youtube.com') return;
      }
      let data: any;
      try { data = typeof event.data === 'string' ? JSON.parse(event.data) : event.data; } catch { return; }
      if (!data || data.event !== 'infoDelivery') return;
      const state = Number(data?.info?.playerState);
      if (state === 1) setPreviewPlaying(true);
      else if (state === 2 || state === 0) setPreviewPlaying(false);
      const t = Number(data?.info?.currentTime);
      if (!Number.isFinite(t)) return;
      const target = previewSeekTargetRef.current;
      if (target != null) {
        if (Math.abs(t - target) > 1.5) return;
        previewSeekTargetRef.current = null;
      }
      const start = previewTrimStartRef.current;
      const end = previewTrimEndRef.current;
      if (t < start - 0.5) {
        postYoutubePreviewCommand('seekTo', [start, true]);
        syncPreviewTimeUi(start, true);
        return;
      }
      if (t >= end - 0.05) {
        postYoutubePreviewCommand('pauseVideo');
        syncPreviewTimeUi(end, true);
        setPreviewPlaying(false);
      } else {
        syncPreviewTimeUi(Math.max(start, t));
      }
    };
    youtubeIframeListen(previewYoutubeIframeRef.current);
    const poll = window.setInterval(() => {
      // A hidden tab cannot show a playhead, and the iframe posts its own
      // `infoDelivery` (currentTime + playerState, handled above) while it
      // plays — so polling a hidden page spent 8-12 postMessage/s into a
      // YouTube iframe for nothing (audit 2026-11-01, P2).
      if (document.hidden) return;
      youtubeIframeListen(previewYoutubeIframeRef.current);
      postYoutubePreviewCommand('getCurrentTime');
      postYoutubePreviewCommand('getPlayerState');
    }, 250);
    window.addEventListener('message', onMessage);
    return () => {
      window.clearInterval(poll);
      window.removeEventListener('message', onMessage);
    };
  }, [previewYoutubeEmbedUrl, postYoutubePreviewCommand, syncPreviewTimeUi]);

    const handlePreviewTimeUpdate = useCallback(() => {
    const video = previewVideoRef.current;
    if (!video) return;
    // During an out-of-chunk remux the HLS loader briefly reports positions
    // near the new chunk's mux start while we wait for FRAG_BUFFERED to land
    // the explicit seek. Ignore those reports so the slider doesn't bounce.
    if (previewSeekLockedRef.current) return;
    // While a user seek is in flight (optimistic UI already shows the target),
    // ignore timeupdate reports at the old position. Otherwise the controlled
    // slider snaps back before the debounced seek fires on the first drag.
    if (previewSeekTargetRef.current != null) return;
    const start = previewTrimStartRef.current;
    const end = previewTrimEndRef.current;
    if (previewTrimTimelineRef.current) {
      const vodTime = previewWindowHlsMuxStartRef.current + video.currentTime;
      if (vodTime > end - 0.05) {
        video.pause();
        syncPreviewTimeUi(end, true);
        setPreviewPlaying(false);
        return;
      }
      syncPreviewTimeUi(Math.max(start, vodTime));
      // Predictive prefetch: fetch upcoming window-HLS segments in the background.
      prefetchNextSegments(video.currentTime);
      return;
    }
    const clipRel = previewClipRelativeRef.current;
    const { paused, vodTime } = clampPreviewTimeToVodTrim(video, start, end, clipRel);
    syncPreviewTimeUi(vodTime);
    if (paused) {
      syncPreviewTimeUi(end, true);
      setPreviewPlaying(false);
    }
  }, [syncPreviewTimeUi]);

  const togglePreviewPlay = useCallback(() => {
    if (previewYoutubeEmbedUrl) {
      if (!previewVideoReady) return;
      const start = previewTrimStartRef.current;
      const outOfTrim = previewTimeUiRef.current >= previewTrimEndRef.current - 0.1 || previewTimeUiRef.current < start - 0.1;
      if (!previewPlaying) {
        if (outOfTrim) {
          postYoutubePreviewCommand('seekTo', [start, true]);
          syncPreviewTimeUi(start, true);
        }
        postYoutubePreviewCommand('setVolume', [Math.round(previewVolumeRef.current * 100)]);
        postYoutubePreviewCommand(previewMuted ? 'mute' : 'unMute');
        postYoutubePreviewCommand('playVideo');
        setPreviewPlaying(true);
        noteUserUnpause();
        claimAudioFocus(previewSilenceRef.current);
      } else {
        postYoutubePreviewCommand('pauseVideo');
        setPreviewPlaying(false);
      }
      return;
    }
    const video = previewVideoRef.current;
    if (!video || !previewVideoReady) return;
    if (video.paused) {
      const start = previewTrimStartRef.current;
      const end = previewTrimEndRef.current;
      const clipRel = previewClipRelativeRef.current;
      const clipLen = Math.max(0, end - start);
      if (clipRel) {
        if (video.currentTime >= clipLen - 0.1) {
          video.currentTime = 0;
          syncPreviewTimeUi(start, true);
        }
      } else if (video.currentTime >= end - 0.1 || video.currentTime < start) {
        video.currentTime = start;
        syncPreviewTimeUi(start, true);
      }
      void video.play();
      setPreviewPlaying(true);
      noteUserUnpause();
      claimAudioFocus(previewSilenceRef.current);
    } else {
      video.pause();
      setPreviewPlaying(false);
    }
  }, [previewYoutubeEmbedUrl, previewVideoReady, previewPlaying, postYoutubePreviewCommand, syncPreviewTimeUi]);
;


  const skipPreview = useCallback((deltaSec: number) => {
    if (!previewVideoReady) return;
    const video = previewVideoRef.current;
    if (!video && !previewYoutubeEmbedUrl) return;
    const start = previewTrimStartRef.current;
    const end = previewTrimEndRef.current;
    const base = previewYoutubeEmbedUrl
      ? previewTimeUiRef.current
      : (previewTrimTimelineRef.current
        ? previewTimeUiRef.current
        : video!.currentTime);
    const t = Math.max(start, Math.min(end, base + deltaSec));
    seekPreviewVideo(t, true);
  }, [previewVideoReady, previewYoutubeEmbedUrl, seekPreviewVideo]);

  const seekPreviewPercent = useCallback((fraction: number) => {
    const start = previewTrimStartRef.current;
    const end = previewTrimEndRef.current;
    const t = start + (end - start) * Math.max(0, Math.min(1, fraction));
    seekPreviewVideo(t);
  }, [seekPreviewVideo]);

  const commitUrlTrimRange = useCallback((
    rawStart: number,
    rawEnd: number,
    opts?: TrimRangeOpts,
  ) => {
    const dur = Math.max(1, vodDurationSec);
    const { start, end } = clampTrimEndpoints(
      rawStart,
      rawEnd,
      dur,
      trimStartSecRef.current,
      trimEndSecRef.current,
      opts,
    );
    trimStartSecRef.current = start;
    trimEndSecRef.current = end;
    setTrimStartSec(start);
    setTrimEndSec(end);
    // Sync preview trim when preview is open
    if (previewOpenRef.current) {
      previewTrimStartRef.current = start;
      previewTrimEndRef.current = end;
      setPreviewTrimStart(start);
      setPreviewTrimEnd(end);
    }
    // Pin endpoints are frozen at pointerdown — updating them during drag shifts the
    // other slider's min/max and makes its thumb appear to move the wrong way.
    return { start, end };
  }, [vodDurationSec]);

  const clampPreviewPlaybackToTrim = useCallback(() => {
    if (!previewVideoReady) return;
    const start = previewTrimStartRef.current;
    const end = previewTrimEndRef.current;
    if (previewYoutubeEmbedUrl) {
      const t = Math.max(start, Math.min(previewTimeUiRef.current, end));
      if (Math.abs(previewTimeUiRef.current - t) > 0.05) {
        postYoutubePreviewCommand('seekTo', [t, true]);
        syncPreviewTimeUi(t, true);
      }
      return;
    }
    const video = previewVideoRef.current;
    if (!video) return;
    let t = video.currentTime;
    if (t < start) t = start;
    else if (t > end) t = end;
    if (Math.abs(video.currentTime - t) > 0.05) {
      video.currentTime = t;
      syncPreviewTimeUi(t, true);
    }
  }, [previewVideoReady, previewYoutubeEmbedUrl, postYoutubePreviewCommand, syncPreviewTimeUi]);

  const commitPreviewTrimRange = useCallback((
    rawStart: number,
    rawEnd: number,
    opts?: TrimRangeOpts,
  ) => {
    const dur = Math.max(1, vodDurationSec);
    const { start, end } = clampTrimEndpoints(
      rawStart,
      rawEnd,
      dur,
      previewTrimStartRef.current,
      previewTrimEndRef.current,
      opts,
    );
    previewTrimStartRef.current = start;
    previewTrimEndRef.current = end;
    setPreviewTrimStart(start);
    setPreviewTrimEnd(end);
    trimStartSecRef.current = start;
    trimEndSecRef.current = end;
    setTrimStartSec(start);
    setTrimEndSec(end);
    if (opts?.seek === 'in') seekPreviewVideo(start, true);
    else if (opts?.seek === 'out') seekPreviewVideo(end, true);
    else clampPreviewPlaybackToTrim();
    return { start, end };
  }, [vodDurationSec, seekPreviewVideo, clampPreviewPlaybackToTrim]);

  // Chat/transcript/subtitle timestamp clicks ALWAYS seek the archive-absolute
  // time — even with a trim active. seekPreviewVideo clamps to the trim window
  // and the timeupdate clamp drags the playhead back to the boundary, so widen
  // the trim to include the clicked offset first (resolveTimestampSeek).
  const handlePreviewChatSeek = useCallback((offsetSec: number) => {
    const { target, start, end } = resolveTimestampSeek(
      offsetSec,
      previewTrimStartRef.current,
      previewTrimEndRef.current,
      vodDurationSec,
    );
    if (start !== previewTrimStartRef.current || end !== previewTrimEndRef.current) {
      commitPreviewTrimRange(start, end);
    }
    seekPreviewVideo(target);
  }, [vodDurationSec, commitPreviewTrimRange, seekPreviewVideo]);

  const markUrlTrimEndpoint = useCallback((which: 'in' | 'out') => {
    lastUrlTrimEndpointRef.current = which;
    setLastUrlTrimEndpoint(which);
  }, []);

  const markPreviewTrimEndpoint = useCallback((which: 'in' | 'out') => {
    lastPreviewTrimEndpointRef.current = which;
    setLastPreviewTrimEndpoint(which);
  }, []);

  const adjustUrlClipDuration = useCallback((buttonDelta: number) => {
    const dur = Math.max(1, vodDurationSec);
    const which = lastUrlTrimEndpointRef.current;
    const adjusted = adjustTrimEndpointByDelta(
      trimStartSecRef.current,
      trimEndSecRef.current,
      dur,
      which,
      trimButtonDeltaForEndpoint(which, buttonDelta),
    );
    commitUrlTrimRange(adjusted.start, adjusted.end);
  }, [vodDurationSec, commitUrlTrimRange]);

  const adjustPreviewClipDuration = useCallback((buttonDelta: number) => {
    const dur = Math.max(1, vodDurationSec);
    const which = lastPreviewTrimEndpointRef.current;
    const adjusted = adjustTrimEndpointByDelta(
      previewTrimStartRef.current,
      previewTrimEndRef.current,
      dur,
      which,
      trimButtonDeltaForEndpoint(which, buttonDelta),
    );
    commitPreviewTrimRange(adjusted.start, adjusted.end);
  }, [vodDurationSec, commitPreviewTrimRange]);

  const updateNeedleGlance = useCallback((
    which: 'in' | 'out',
    ev: PointerEvent,
    rangeStart: number,
    rangeEnd: number,
    activeSec: number,
    deltaSec: number,
  ) => {
    setNeedleGlance({
      which,
      x: ev.clientX,
      y: ev.clientY,
      sec: activeSec,
      rangeStart,
      rangeEnd,
      deltaSec,
      dragging: true,
    });
  }, []);

  const beginPreviewNeedleDrag = useCallback((
    e: ReactPointerEvent<HTMLElement>,
    which: 'in' | 'out',
  ) => {
    markPreviewTrimEndpoint(which);
    e.preventDefault();
    e.stopPropagation();
    const rail = previewNeedleRailRef.current;
    if (!rail || vodDurationSec <= 0) return;

    const handle = e.currentTarget;
    const pointerId = e.pointerId;
    handle.setPointerCapture(pointerId);
    trimDragActiveRef.current = true;
    if (previewFsHideTimerRef.current) {
      window.clearTimeout(previewFsHideTimerRef.current);
    }
    setPreviewFsControlsVisible(true);

    const fixedStart = previewTrimStartRef.current;
    const fixedEnd = previewTrimEndRef.current;
    const dragOrigin = which === 'in' ? fixedStart : fixedEnd;
    trimDragOriginRef.current = dragOrigin;
    // Pin the zoomed window at drag start so the mapping cannot change mid-drag.
    const dragView = zoomWindowFromView(previewTrimZoom, previewTrimAnchorFrac, vodDurationSec);

    const prevUserSelect = document.body.style.userSelect;
    document.body.style.userSelect = 'none';

    const xToSec = (clientX: number) => {
      const rect = rail.getBoundingClientRect();
      if (rect.width <= 0) return 0;
      const frac = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
      return Math.round(fracToSec(frac, dragView));
    };

    let ended = false;
    const endDrag = () => {
      if (ended) return;
      ended = true;
      trimDragActiveRef.current = false;
      setNeedleGlance(null);
      document.body.style.userSelect = prevUserSelect;
      handle.removeEventListener('pointermove', onMove);
      handle.removeEventListener('pointerup', onUp);
      handle.removeEventListener('pointercancel', onUp);
      handle.removeEventListener('lostpointercapture', onLostCapture);
      try { handle.releasePointerCapture(pointerId); } catch { /* ignore */ }
    };

    const onMove = (ev: PointerEvent) => {
      if (ev.pointerId !== pointerId) return;
      const sec = xToSec(ev.clientX);
      // seek: the needle is the playhead while dragging — scrub in BOTH
      // directions (clamp-only used to move the video only when the playhead
      // fell outside the new range, i.e. one direction).
      const applied = which === 'in'
        ? commitPreviewTrimRange(sec, fixedEnd, { move: 'in', fixedEnd, seek: 'in' })
        : commitPreviewTrimRange(fixedStart, sec, { move: 'out', fixedStart, seek: 'out' });
      const activeSec = which === 'in' ? applied.start : applied.end;
      updateNeedleGlance(
        which,
        ev,
        applied.start,
        applied.end,
        activeSec,
        activeSec - dragOrigin,
      );
    };

    const onUp = (ev: PointerEvent) => {
      if (ev.pointerId !== pointerId) return;
      endDrag();
    };

    const onLostCapture = (ev: PointerEvent) => {
      if (ev.pointerId !== pointerId) return;
      endDrag();
    };

    handle.addEventListener('pointermove', onMove);
    handle.addEventListener('pointerup', onUp);
    handle.addEventListener('pointercancel', onUp);
    handle.addEventListener('lostpointercapture', onLostCapture);
    onMove(e.nativeEvent);
  }, [vodDurationSec, previewTrimZoom, previewTrimAnchorFrac, commitPreviewTrimRange, updateNeedleGlance, markPreviewTrimEndpoint]);

  const finishUrlTrimDrag = useCallback(() => {
    urlTrimDragPinRef.current = null;
    trimDragActiveRef.current = false;
    setNeedleGlance(null);
  }, []);

  const handleUrlTrimSlider = useCallback((
    which: 'in' | 'out',
    value: number,
    pointer?: { x: number; y: number },
  ) => {
    markUrlTrimEndpoint(which);
    const pin = urlTrimDragPinRef.current;
    // Allow either slider to use the pin values regardless of which was dragged

    const dragOrigin = trimDragOriginRef.current;
    const applied = which === 'in'
      ? commitUrlTrimRange(value, pin?.fixedEnd ?? trimEndSecRef.current, {
        move: 'in',
        fixedEnd: pin?.fixedEnd ?? trimEndSecRef.current,
      })
      : commitUrlTrimRange(pin?.fixedStart ?? trimStartSecRef.current, value, {
        move: 'out',
        fixedStart: pin?.fixedStart ?? trimStartSecRef.current,
      });
    if (pointer) {
      const activeSec = which === 'in' ? applied.start : applied.end;
      setNeedleGlance({
        which,
        x: pointer.x,
        y: pointer.y,
        sec: activeSec,
        rangeStart: applied.start,
        rangeEnd: applied.end,
        deltaSec: activeSec - dragOrigin,
        dragging: true,
      });
    }
  }, [commitUrlTrimRange, markUrlTrimEndpoint]);

  const setPreviewVolumeLevel = useCallback((level: number) => {
    const v = Math.max(0, Math.min(1, level));
    if (previewYoutubeEmbedUrl) {
      postYoutubePreviewCommand('setVolume', [Math.round(v * 100)]);
      previewVolumeRef.current = v;
      setPreviewVolume(v);
      postYoutubePreviewCommand(v <= 0 ? 'mute' : 'unMute');
      setPreviewMuted(v <= 0);
      if (v > 0) {
        noteUserUnpause();
        claimAudioFocus(previewSilenceRef.current);
      }
      return;
    }
    const video = previewVideoRef.current;
    if (!video) return;
    video.volume = v;
    previewVolumeRef.current = v;
    setPreviewVolume(v);
    if (v <= 0) {
      video.muted = true;
      setPreviewMuted(true);
    } else {
      video.muted = false;
      setPreviewMuted(false);
      // An explicit unmute picks this preview as the audible one: every other
      // preview goes quiet and KEEPS PLAYING (see previewPlaybackBus).
      setPreviewAudible(true);
      noteUserUnpause();
      claimAudioFocus(previewSilenceRef.current);
    }
  }, [previewYoutubeEmbedUrl, postYoutubePreviewCommand]);

  const bumpPreviewFsControls = useCallback(() => {
    setPreviewFsControlsVisible(true);
    if (previewFsHideTimerRef.current) {
      window.clearTimeout(previewFsHideTimerRef.current);
    }
    if (previewFullscreen && !trimDragActiveRef.current) {
      previewFsHideTimerRef.current = window.setTimeout(() => {
        if (!trimDragActiveRef.current) {
          setPreviewFsControlsVisible(false);
        }
      }, PREVIEW_FS_CONTROLS_HIDE_MS);
    }
  }, [previewFullscreen]);


  const togglePreviewSearch = useCallback(() => {
    const next = !previewSearchOpen;
    if (next) {
      const rect = previewPanelRef.current?.getBoundingClientRect();
      if (rect) {
        // Anchor just right of the preview panel, top-aligned, clamped to the viewport.
        const popupW = 460;
        previewSearchAnchorRef.current = {
          x: Math.max(8, Math.min(rect.right + 8, window.innerWidth - popupW - 8)),
          y: Math.max(8, rect.top),
        };
      } else {
        previewSearchAnchorRef.current = null;
      }
      // Fresh rank = above any player the popup anchored next to.
      bringPopupToFront(PREVIEW_SEARCH_POPUP_ID);
    } else {
      dropPopupZ(PREVIEW_SEARCH_POPUP_ID);
    }
    setPreviewSearchOpen(next);
  }, [previewSearchOpen]);

  const focusPreviewPlayer = useCallback(() => {
    previewContainerRef.current?.focus();
  }, []);

  const previewFsGateRef = useRef<FullscreenGate | null>(null);
  if (previewFsGateRef.current === null) {
    previewFsGateRef.current = createFullscreenGate();
  }
  /** Whether the last fullscreenchange event had the preview as the active element. */
  const previewFsActiveRef = useRef(false);

  const togglePreviewFullscreen = useCallback(() => {
    const container = previewContainerRef.current;
    if (!container || !previewVideoReady) return;
    // The gate ignores calls while a transition is in flight and decides
    // direction from the CURRENT fullscreen element — no sync element check.
    if (previewFsGateRef.current?.toggle(container) === 'enter') {
      setTrimPanelHeight(0);
    }
  }, [previewVideoReady]);

  const handlePreviewContainerKeyDown = useCallback((e: KeyboardEvent) => {
    if (!previewVideoReady) return;
    if (shouldIgnorePlayerKeyEvent(e)) return;

    const { key } = e;
    const transportKeys = [' ', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End',
      '0', '1', '2', '3', '4', '5', '6', '7', '8', '9', 'f', 'F'];
    if (!transportKeys.includes(key)) return;

    e.preventDefault();
    e.stopPropagation();

    if (key === ' ') {
      togglePreviewPlay();
      return;
    }
    if (key === 'ArrowLeft') {
      skipPreview(-PREVIEW_KEY_SKIP_SEC);
      return;
    }
    if (key === 'ArrowRight') {
      skipPreview(PREVIEW_KEY_SKIP_SEC);
      return;
    }
    if (key === 'ArrowUp') {
      setPreviewVolumeLevel(previewVolumeRef.current + 0.1);
      return;
    }
    if (key === 'ArrowDown') {
      setPreviewVolumeLevel(previewVolumeRef.current - 0.1);
      return;
    }
    if (key.toLowerCase() === 'f') {
      void togglePreviewFullscreen();
      return;
    }
    if (key === 'Home' || key === '0') {
      seekPreviewPercent(0);
      return;
    }
    if (key === 'End') {
      seekPreviewPercent(1);
      return;
    }
    if (key >= '1' && key <= '9') {
      seekPreviewPercent(parseInt(key, 10) * 0.1);
    }
  }, [
    previewVideoReady,
    togglePreviewPlay,
    skipPreview,
    setPreviewVolumeLevel,
    seekPreviewPercent,
    togglePreviewFullscreen,
  ]);

  useEffect(() => {
    const onFullscreenChange = () => {
      previewFsGateRef.current?.sync();
      // Always derive state from the browser. The old YouTube-only "fake"
      // fullscreen left the controls locked after Escape.
      const fs = document.fullscreenElement === previewContainerRef.current;
      const wasFs = previewFsActiveRef.current;
      previewFsActiveRef.current = fs;
      setPreviewFullscreen(fs);
      // Show the transport on enter and on exit; on enter, arm the auto-hide
      // so idle fullscreen still clears the overlay (the old behaviour hid
      // the controls the instant fullscreen began, so they only reappeared on
      // a mousemove and then vanished ~200ms later — the "fullscreen works
      // but the controls are unusable/bugged" report).
      setPreviewFsControlsVisible(true);
      if (previewFsHideTimerRef.current) {
        window.clearTimeout(previewFsHideTimerRef.current);
        previewFsHideTimerRef.current = null;
      }
      if (fs) {
        previewFsHideTimerRef.current = window.setTimeout(() => {
          if (!trimDragActiveRef.current) {
            setPreviewFsControlsVisible(false);
          }
        }, PREVIEW_FS_CONTROLS_HIDE_MS);
      }
      // Leaving fullscreen must not keep the in-fullscreen resize — reset to
      // the default panel height (entering may keep the user's resize). The
      // wasFs guard keeps other surfaces' fullscreenchange events out of it.
      if (wasFs && !fs) setTrimPanelHeight(0);
      requestAnimationFrame(() => {
        void syncPreviewPlaybackToViewport(fs);
      });
    };
    document.addEventListener('fullscreenchange', onFullscreenChange);
    return () => document.removeEventListener('fullscreenchange', onFullscreenChange);
  }, [syncPreviewPlaybackToViewport, previewYoutubeEmbedUrl]);

  useEffect(() => {
    if (!previewOpen || !previewVideoReady || previewFullscreen) return;
    if (previewPlayback?.kind === 'progressive') return;
    void syncPreviewPlaybackToViewport();
  }, [
    previewOpen,
    previewVideoReady,
    previewFullscreen,
    previewVideoAspect,
    previewPlayback?.kind,
    syncPreviewPlaybackToViewport,
  ]);

  // Height explosion guard: PreviewChatPanel's self-stretching column grows
  // to the unbounded virtualized list (topPad/bottomPad spacers ~112k px for
  // a long VOD). The main-preview chat now floats over the video
  // (data-preview-chat-overlay, absolutely positioned inside the player
  // column) so it can no longer stretch the row — the pin is kept because
  // the row is still content-driven and must never outgrow the column.
  useLayoutEffect(() => {
    const row = previewRowRef.current;
    const col = previewContainerRef.current;
    if (!row || !col) return;
    if (previewFullscreen) {
      row.style.height = '';
      return;
    }
    const h = col.offsetHeight;
    if (h > 0) {
      previewColHRef.current = h;
      row.style.height = `${h}px`;
    }
  }, [previewFullscreen, previewOpen]);

  // Keep the pin exact as the player column's content height changes (video
  // aspect resolves, panel resize, viewport clamp). Re-attaches when the
  // preview row mounts (App stays mounted; the row is conditional). Skipped
  // while fullscreen so exiting fullscreen never flashes a viewport-tall row.
  useEffect(() => {
    const col = previewContainerRef.current;
    if (!col || !previewOpen) return;
    const ro = new ResizeObserver(() => {
      if (previewFsActiveRef.current) return;
      const row = previewRowRef.current;
      const h = col.offsetHeight;
      if (row && h > 0 && h !== previewColHRef.current) {
        previewColHRef.current = h;
        row.style.height = `${h}px`;
      }
    });
    ro.observe(col);
    return () => ro.disconnect();
  }, [previewOpen]);

  const anyPlayerMenuOpen = previewQualityMenuOpen;

  useEffect(() => {
    if (!anyPlayerMenuOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      const target = e.target as HTMLElement;
      if (previewQualityMenuOpen && target.closest('[data-quality-menu]')) return;
      setPreviewQualityMenuOpen(false);
    };
    document.addEventListener('mousedown', onPointerDown);
    return () => document.removeEventListener('mousedown', onPointerDown);
  }, [previewQualityMenuOpen]);

  useEffect(() => {
    if (!previewOpen || !previewVideoReady) return;
    const video = previewVideoRef.current;
    if (video) {
      video.volume = previewVolumeRef.current;
    }
    const t = window.setTimeout(() => focusPreviewPlayer(), 0);
    return () => window.clearTimeout(t);
  }, [previewOpen, previewVideoReady, focusPreviewPlayer]);

  // ── Channel explore players ──

  /**
   * Silence every open explore pane. NOT pause: opening another preview takes
   * the sound from the panes already on screen, and they keep playing (muted).
   * The map is fed by each popup's silence callback (see previewPlaybackBus).
   */
  const silenceAllExplorePopups = useCallback(() => {
    exploreSilenceMapRef.current.forEach((silence) => silence());
  }, []);

  const registerExploreSilence = useCallback((id: string, silence: () => void) => {
    exploreSilenceMapRef.current.set(id, silence);
  }, []);

  const unregisterExploreSilence = useCallback((id: string) => {
    exploreSilenceMapRef.current.delete(id);
  }, []);


  /**
   * THE single shared raise-to-front mechanism for every floating window
   * (explore, live, local-file, clip, both search popups). Each popup gets a
   * monotonic ladder rank from one counter: zIndex = EXPLORE_POPUP_Z + rank.
   * A rank is assigned at SPAWN (open handlers below) and re-assigned on
   * pointer-down (drag to front), so the last-opened / last-clicked window
   * always paints above every other — including across the portal boundary,
   * because no container in the chain owns a z-index (see #explore-portal).
   * Close handlers drop the rank (dropPopupZ) so the map never grows.
   */
  const bringPopupToFront = useCallback((id: string) => {
    popupZCounterRef.current += 1;
    const rank = popupZCounterRef.current;
    setPopupZOrder((prev) => ({ ...prev, [id]: rank }));
  }, []);

  /** Drop a closed popup's rank so the ladder map never grows unboundedly. */
  const dropPopupZ = useCallback((id: string) => {
    setPopupZOrder((prev) => {
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }, []);

  const closeExplorePopup = useCallback((id: string) => {
    exploreSilenceMapRef.current.delete(id);
    dropPopupZ(id);
    setFrameCellContents((prev) => prev.map((cell) => (cell?.kind === 'explore' && cell.id === id ? null : cell)));
    setExplorePopups((prev) => prev.filter((p) => p.id !== id));
  }, [dropPopupZ]);
  const openExplorePlayer = useCallback((v: ListedChannelVideo) => {
    // Synthetic watchdog ids have no real video — nothing to preview.
    // (platform arrives capitalized as 'YouTube'; compare case-insensitively.)
    if ((v.platform || '').toLowerCase() === 'youtube' && isSyntheticArchiveId(v.id)) return;
    notePreviewGesture();
    silenceAllExplorePopups();
    const vodUrl = buildVodUrl(v);
    if (isYoutubePlatformLabel(v.platform)) {
      warmYoutubePreview(vodUrl);
      warmYoutubePreviewFull(vodUrl, 500);
    }
    // A Short is played through the same cheap path as a clip (no long-form
    // YouTube resolve/mux), so both clip-like filters set this. Without it a
    // Short on the Shorts tab would try the long-VOD warm path and stall.
    const isClipItem = v.content_kind === 'clip' || isClipLikeFilter(channelContentFilter) || isLikelyClip(v);
    const vod: ExplorePopupVod = {
      url: buildVodUrl(v),
      title: displayTitle(v),
      platform: v.platform,
      durationSec: channelVideoDurationSec(v) ?? 0,
      platformListIndex: v.platformListIndex,
      isClip: isClipItem,
      thumbnailUrl: resolveVideoThumbnail(v.thumbnail_url ?? null, 640, 360),
      created_at: v.created_at ?? null,
      views: v.views ?? null,
      duration_string: v.duration_string ?? null,
      channel_language: v.channel_language ?? null,
      channel: v.channel,
      // Native id, same format as the archive DB videos.video_id (Twitch ids
      // come 'v'-prefixed from the API; the archive stores the bare digits).
      videoId: v.platform === 'Twitch' && v.id.startsWith('v') ? v.id.slice(1) : v.id,
    };
    setExplorePopups((prev) => {
      // Dedupe: bring existing popup to front instead of opening a duplicate
      const existing = prev.find((p) => p.vod.url === vod.url);
      if (existing) {
        bringPopupToFront(existing.id);
        return prev;
      }
      // NOT crypto.randomUUID(): that is secure-context only, and this runs
      // inside a setState updater, so an insecure context threw a TypeError as
      // a render-phase error and blanked the whole app. See windowId.ts.
      const id = newWindowId();
      bringPopupToFront(id);
      const next = [...prev, { id, vod, layoutIndex: prev.length }];
      if (next.length > MAX_EXPLORE_POPUPS) {
        const dropped = next.slice(0, next.length - MAX_EXPLORE_POPUPS);
        dropped.forEach((entry) => {
          exploreSilenceMapRef.current.delete(entry.id);
        });
        setPopupZOrder((zPrev) => {
          const zNext = { ...zPrev };
          for (const entry of dropped) delete zNext[entry.id];
          return zNext;
        });
        return next.slice(-MAX_EXPLORE_POPUPS);
      }
      return next;
    });
  }, [silenceAllExplorePopups, bringPopupToFront, channelContentFilter]);

  const handleDropCell = useCallback((index: number, raw: string) => {
    const parsed = decodeFrameDragPayload(raw);
    let target: FrameWindowRef | null = null;
    if (parsed.kind === 'popup') {
      // "explore:<id>" / "live:<id>" from the attribute-based arm, or a bare
      // explore popup id from the legacy HTML5 header drag — both still work.
      target = parseFrameWindowKey(parsed.id) ?? { kind: 'explore', id: parsed.id };
    } else {
      const existing = explorePopups.find((ep) => ep.vod.url === parsed.url);
      if (existing) {
        target = { kind: 'explore', id: existing.id };
      } else {
        const video = visibleChannelVideos.find((v) => buildVodUrl(v) === parsed.url);
        if (video) {
          pendingFrameDropRef.current = { index, url: parsed.url };
          openExplorePlayer(video);
          return;
        }
      }
    }
    // Previously a bare `return` with no signal: a drop whose payload did not
    // match an open window (a native <video>/<img> drag carrying a URL, a
    // popup closed mid-drag) looked identical to the app ignoring you. Log it
    // so the next failure is diagnosable instead of invisible.
    const open = target && (
      target.kind === 'explore'
        ? explorePopups.some((ep) => ep.id === target!.id)
        : livePopups.some((lp) => String(lp.id) === target!.id)
    );
    if (!target || !open) {
      console.warn('[frame] drop ignored — no open window for payload', { index, raw, target });
      return;
    }
    assignWindowToFrameCell(index, target);
  }, [explorePopups, livePopups, visibleChannelVideos, openExplorePlayer, assignWindowToFrameCell]);

  useEffect(() => {
    const pending = pendingFrameDropRef.current;
    if (!pending) return;
    const popup = explorePopups.find((ep) => ep.vod.url === pending.url);
    if (!popup) return;
    pendingFrameDropRef.current = null;
    assignWindowToFrameCell(pending.index, { kind: 'explore', id: popup.id });
  }, [explorePopups, assignWindowToFrameCell]);

  /**
   * Archive search → open the hit in the explore-player flow at its offset.
   * A re-click on the same video drops the old popup and opens a fresh
   * session so the new initialTimeSec actually lands (dedupe would only
   * bring the stale one to front).
   *
   * `targets` = the hit's resolvable per-platform mirrors (primary first,
   * resolved by the popup). The canonical VOD may exist on several
   * platforms — open the LEAST-used one this session (ties → primary) so
   * playback spreads across mirrors, mirroring the backend's extraction
   * balancing (canonical_key priority).
   */
  const openArchiveHit = useCallback((hit: ArchiveSearchHit, video: ArchiveVideoRow | undefined, targets?: ArchiveOpenTarget[]) => {
    notePreviewGesture();
    silenceAllExplorePopups();
    const candidates = targets && targets.length > 0 ? targets : [{ platform: hit.platform, video }];
    const chosen = pickLeastOpenedTarget(candidates, searchOpenCounts);
    setSearchOpenCounts((prev) => ({ ...prev, [chosen.platform]: (prev[chosen.platform] ?? 0) + 1 }));
    const videoId = chosen.video?.video_id ?? hit.video_id;
    const channel = chosen.video?.channel ?? hit.channel ?? undefined;
    const vodUrl = buildArchiveVodUrl(chosen.platform, videoId, channel);
    if (chosen.platform === 'youtube') {
      warmYoutubePreview(vodUrl);
    }
    const vod: ExplorePopupVod = {
      url: vodUrl,
      title: displayTitle({ title: chosen.video?.title ?? video?.title, originalTitle: chosen.video?.originalTitle ?? video?.originalTitle }) || hit.video_id,
      platform: chosen.platform,
      durationSec: chosen.video?.duration_sec ?? video?.duration_sec ?? 0,
      platformListIndex: 0,
      isClip: false,
      initialTimeSec: hit.offset_sec,
      videoId,
      channel,
    };
    setExplorePopups((prev) => {
      const next = prev.filter((p) => p.vod.url !== vodUrl);
      // NOT crypto.randomUUID(): that is secure-context only, and this runs
      // inside a setState updater, so an insecure context threw a TypeError as
      // a render-phase error and blanked the whole app. See windowId.ts.
      const id = newWindowId();
      bringPopupToFront(id);
      const after = [...next, { id, vod, layoutIndex: next.length }];
      if (after.length > MAX_EXPLORE_POPUPS) {
        const dropped = after.slice(0, after.length - MAX_EXPLORE_POPUPS);
        dropped.forEach((entry) => {
          exploreSilenceMapRef.current.delete(entry.id);
        });
        setPopupZOrder((zPrev) => {
          const zNext = { ...zPrev };
          for (const entry of dropped) delete zNext[entry.id];
          return zNext;
        });
        return after.slice(-MAX_EXPLORE_POPUPS);
      }
      return after;
    });
  }, [silenceAllExplorePopups, bringPopupToFront, searchOpenCounts]);

  const layoutBoundsInput = useCallback((): LayoutPanelBoundsInput => {
    const aside = previewOpen || channelVodPanelOpen;
    return {
      previewOpen,
      urlPanelAside: aside,
      preview: { w: previewPanelWidthRef.current, h: 0 },
      urlAside: urlAsidePanelSizeRef.current,
      main: mainPanelSizeRef.current,
    };
  }, [previewOpen, channelVodPanelOpen]);
  // Render-time effective layout: enforces viewport bounds on the preferred widths.
  // This is the SOLE source of truth for panel widths in JSX. State holds preferred;
  // the effective layout is re-derived each render from preferred + viewport.
  // innerWidth/innerHeight in the deps: the viewport is part of the derived
  // value (layoutRowWidthBudget etc. read it), so a window resize must
  // recompute — otherwise derived props (e.g. the chat panel's maxWidth) go
  // stale while the DOM width is kept live by applyLayoutPanelClamps.
  const effectiveLayout = useMemo<EffectivePanelLayout>(
    () =>
      effectiveLayoutFromPreferred(
        {
          previewPanelWidth,
          urlAside: urlAsidePanelSize,
          main: mainPanelSize,
        },
        {
          previewOpen,
          urlPanelAside: previewOpen || channelVodPanelOpen,
          chromeH: previewChromeHRef.current,
          aspect: previewVideoAspect,
        },
      ),
    [
      previewPanelWidth,
      urlAsidePanelSize,
      mainPanelSize,
      previewOpen,
      channelVodPanelOpen,
      previewVideoAspect,
      window.innerWidth,
      window.innerHeight,
    ],
  );
  const effectivePreviewPanelWidth = effectiveLayout.preview.w;

  /** Apply the preview panel width and keep the player container height
   *  inside the aspect constraint (a landscape panel must never become
   *  taller than wide). The frozen ref is NOT overwritten here — it holds
   *  the user's picked height so the render-time clamp restores it when the
   *  width grows back. The height derives from the PLAYER COLUMN width
   *  (card minus chrome) — never the card width, or the container goes
   *  portrait the moment the card shrinks. The chat floats over the video
   *  (data-preview-chat-overlay) and no longer eats into the column, so the
   *  column width is the full row width: chat footprint = 0. */
  const applyPreviewWidthWithHeight = useCallback((w: number) => {
    previewPanelWidthRef.current = w;
    if (previewPanelRef.current) applyPanelWidth(previewPanelRef.current, w);
    const colW = previewPlayerColumnWidth(w, 0);
    const h = previewContainerHeight(
      previewPanelHeightRef.current,
      colW,
      previewVideoAspectRef.current,
      previewChromeHRef.current,
    );
    const c = previewContainerRef.current;
    if (c) c.style.height = `${h}px`;
  }, []);

  const handlePreviewLoadedMetadata = useCallback(() => {
    const video = previewVideoRef.current;
    if (!video?.videoWidth || !video?.videoHeight) return;
    const aspect = video.videoWidth / video.videoHeight;
    previewVideoAspectRef.current = aspect;
    setPreviewVideoAspect(aspect);
    // Aspect change re-derives the effective layout via the render-time useMemo;
    // we apply the DOM here so the user sees the (possibly clamped) width immediately.
    if (document.fullscreenElement !== previewContainerRef.current) {
      const effective = effectiveLayoutFromPreferred(
        {
          previewPanelWidth: previewPanelWidthRef.current,
          urlAside: urlAsidePanelSizeRef.current,
          main: mainPanelSizeRef.current,
        },
        {
          previewOpen: true,
          urlPanelAside: previewOpen || channelVodPanelOpen,
          chromeH: previewChromeHRef.current,
          aspect,
        },
      );
      const w = effective.preview.w;
      applyPreviewWidthWithHeight(w);
    }
  }, [layoutBoundsInput, previewOpen, channelVodPanelOpen, applyPreviewWidthWithHeight]);

  /**
   * Sync DOM panel sizes from the runtime-clamped effective layout.
   * NEVER writes to React state — preferred widths (state) must not be mutated by
   * info refetch, viewport resize, or any non-user action. Render-time clamping
   * produces effective widths; this function only paints the DOM.
   */
  const applyLayoutPanelClamps = useCallback(() => {
    // A viewport smaller than the panel minimums is a PRE-LAYOUT reading, not a
    // size: clamping against it floors every panel at PANEL_MIN and that value
    // is persisted, so the app came back a 180 px slab and the URL tab's
    // `flex-1` content collapsed to 0 (measured 2026-11-24: stored main
    // height 448 → DOM + localStorage 180 on the next boot).
    if (window.innerHeight < 240 || window.innerWidth < 240) return;
    const layout = layoutBoundsInput();
    const clamped = clampAllLayoutPanels(layout);
    if (layout.previewOpen) {
      const w = clampPreviewPanelWidth(
        clamped.preview.w,
        previewChromeHRef.current,
        previewVideoAspectRef.current,
        { ...layout, preview: clamped.preview, urlAside: clamped.urlAside, main: clamped.main },
      );
      applyPreviewWidthWithHeight(w);
    }
    if (layout.urlPanelAside) {
      urlAsidePanelSizeRef.current = clamped.urlAside;
      if (urlAsidePanelRef.current) applyPanelSize(urlAsidePanelRef.current, clamped.urlAside);
    }
    mainPanelSizeRef.current = clamped.main;
    if (mainPanelRef.current) applyPanelSize(mainPanelRef.current, clamped.main);
  }, [layoutBoundsInput, applyPreviewWidthWithHeight]);

  useEffect(() => {
    // Preview close: side panels fall back to their owned heights instead of
    // keeping the tall height the preview's row sync forced on them (the
    // one-way ratchet). Guarded on the open→closed transition so a deliberate
    // closed-preview S-edge drag is never clobbered by this effect.
    if (prevPreviewOpenRef.current && !previewOpen) {
      const maxH = layoutMaxPanelHeight();
      const targetUrlH = Math.min(maxH, Math.max(PANEL_MIN.h, ownedPanelHeightRef.current.urlAside));
      if (urlAsidePanelSizeRef.current.h !== targetUrlH) {
        const nextUrl = { ...urlAsidePanelSizeRef.current, h: targetUrlH };
        urlAsidePanelSizeRef.current = nextUrl;
        setUrlAsidePanelSize(nextUrl);
        if (urlAsidePanelRef.current) applyPanelSize(urlAsidePanelRef.current, nextUrl);
      }
      const targetMainH = Math.min(maxH, Math.max(PANEL_MIN.h, ownedPanelHeightRef.current.main));
      if (mainPanelSizeRef.current.h !== targetMainH) {
        const nextMain = { ...mainPanelSizeRef.current, h: targetMainH };
        mainPanelSizeRef.current = nextMain;
        setMainPanelSize(nextMain);
        if (mainPanelRef.current) applyPanelSize(mainPanelRef.current, nextMain);
      }
      // Preview-open preview/URL-aside drags squeeze the SIBLING widths and
      // commit them to state (applyLayoutRowSizes persists the fitted row);
      // closing the preview must release them. Restore the widths the user
      // last deliberately dragged each panel to (preferredDragRef — sibling
      // squeezes never write it), like the height fallback above. A deliberate
      // closed-preview S-edge drag is never clobbered: it only runs on the
      // open→closed transition, and the owned width is the user's own choice.
      const ownedW = preferredDragRef.current;
      const targetUrlW = Math.max(PANEL_MIN.w, Number.isFinite(ownedW.urlAside) ? ownedW.urlAside : urlAsidePanelSizeRef.current.w);
      if (urlAsidePanelSizeRef.current.w !== targetUrlW) {
        const nextUrl = { ...urlAsidePanelSizeRef.current, w: targetUrlW };
        urlAsidePanelSizeRef.current = nextUrl;
        setUrlAsidePanelSize(nextUrl);
        if (urlAsidePanelRef.current) applyPanelSize(urlAsidePanelRef.current, nextUrl);
      }
      const targetMainW = Math.max(PANEL_MIN.w, Number.isFinite(ownedW.main) ? ownedW.main : mainPanelSizeRef.current.w);
      if (mainPanelSizeRef.current.w !== targetMainW) {
        const nextMain = { ...mainPanelSizeRef.current, w: targetMainW };
        mainPanelSizeRef.current = nextMain;
        setMainPanelSize(nextMain);
        if (mainPanelRef.current) applyPanelSize(mainPanelRef.current, nextMain);
      }
    }
    prevPreviewOpenRef.current = previewOpen;
    applyLayoutPanelClamps();
    const onResize = () => applyLayoutPanelClamps();
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [applyLayoutPanelClamps, previewOpen, channelVodPanelOpen]);

  const layoutRowHasMultiplePanels = useCallback(() => {
    return layoutHasMultiplePanels(layoutBoundsInput());
  }, [layoutBoundsInput]);

  const syncRowHeightsToPreview = useCallback((commitState = true) => {
    const layout = layoutBoundsInput();
    if (!layout.previewOpen || !previewPanelRef.current) return;
    const maxH = layoutMaxPanelHeight();
    const previewH = Math.min(maxH, previewPanelRef.current.offsetHeight);
    if (previewH <= 0) return;
    // Two-way row sync: side panels follow the preview while it is tall, but
    // fall back to their OWNED heights when the preview shrinks — the old
    // max(current.h, previewH) ratchet never released a tall panel.
    const nextUrlH = rowPanelHeightFromPreview(
      ownedPanelHeightRef.current.urlAside,
      previewH,
      maxH,
      PANEL_MIN.h,
    );
    const nextMainH = rowPanelHeightFromPreview(
      ownedPanelHeightRef.current.main,
      previewH,
      maxH,
      PANEL_MIN.h,
    );
    if (nextUrlH === urlAsidePanelSizeRef.current.h && nextMainH === mainPanelSizeRef.current.h) return;
    urlAsidePanelSizeRef.current = { ...urlAsidePanelSizeRef.current, h: nextUrlH };
    mainPanelSizeRef.current = { ...mainPanelSizeRef.current, h: nextMainH };
    if (commitState) {
      setUrlAsidePanelSize((prev) => ({ ...prev, h: nextUrlH }));
      setMainPanelSize((prev) => ({ ...prev, h: nextMainH }));
    }
    if (urlAsidePanelRef.current) applyPanelSize(urlAsidePanelRef.current, urlAsidePanelSizeRef.current);
    if (mainPanelRef.current) applyPanelSize(mainPanelRef.current, mainPanelSizeRef.current);
  }, [layoutBoundsInput]);

  const applyLayoutRowSizes = useCallback((fitted: {
    preview: { w: number; h: number };
    urlAside: { w: number; h: number };
    main: { w: number; h: number };
  }, commitState = true) => {
    // Commit the FULL fitted row (dragged panel + siblings) to refs and DOM on
    // every move. State is what the render derives effective widths from;
    // committing the siblings too keeps that derivation identical to the
    // live drag — no proportional re-split, no release-time yank, no flicker.
    // WS-9: during a drag, `commitState` is false — refs + DOM update per
    // frame, React state commits once on pointerup. React's fiber holds the
    // pre-drag style props, so its virtual DOM never changes mid-drag and it
    // cannot clobber the direct DOM writes (verified: no style re-write on
    // unrelated re-renders). Deferring the setStates removes the full-App
    // re-render per frame that the coupled layout previously paid.
    const layout = layoutBoundsInput();
    previewPanelWidthRef.current = fitted.preview.w;
    urlAsidePanelSizeRef.current = fitted.urlAside;
    mainPanelSizeRef.current = fitted.main;
    if (layout.previewOpen) {
      if (commitState) setPreviewPanelWidth(fitted.preview.w);
      applyPreviewWidthWithHeight(fitted.preview.w);
    }
    if (layout.urlPanelAside) {
      if (commitState) setUrlAsidePanelSize(fitted.urlAside);
      if (urlAsidePanelRef.current) applyPanelSize(urlAsidePanelRef.current, fitted.urlAside);
    }
    if (commitState) setMainPanelSize(fitted.main);
    if (mainPanelRef.current) applyPanelSize(mainPanelRef.current, fitted.main);
    syncRowHeightsToPreview(commitState);
  }, [layoutBoundsInput, syncRowHeightsToPreview, applyPreviewWidthWithHeight]);

  const onPreviewPanelResize = useCallback((e: ReactPointerEvent<HTMLDivElement>, edge: ResizeEdge) => {
    const chromeH = previewChromeHRef.current;
    const aspect = previewVideoAspectRef.current;
    const coupled = layoutRowHasMultiplePanels();
    // Snapshot the row at drag start; sibling restore targets come from the
    // user-owned widths (survive squeezes across drags, unlike a live snapshot).
    const dragLayout = layoutBoundsInput();
    const preferred = preferredDragRef.current;
    const dragStartW = previewPanelWidthRef.current;

    // The container height is frozen (previewPanelHeightRef) so a refetch's
    // aspect change can't collapse the panel; a user resize must re-derive it
    // from the new width or the panel stays locked on the vertical axis. The
    // constraint keeps a landscape panel from ever flipping to portrait. The
    // height derives from the PLAYER COLUMN width (card minus chrome); the
    // chat floats over the video and takes no column space anymore.
    const setPreviewHeightFromWidth = (w: number) => {
      const colW = previewPlayerColumnWidth(w, 0);
      const h = previewContainerHeight(
        Math.round(colW / Math.max(0.01, aspect)),
        colW,
        aspect,
        chromeH,
      );
      previewPanelHeightRef.current = h;
      const c = previewContainerRef.current;
      if (c) c.style.height = `${h}px`;
    };

    startPanelWidthResize(e, edge, previewPanelWidthRef, setPreviewPanelWidth, {
      panelEl: previewPanelRef.current,
      aspect,
      clampWidth: (w) => {
        if (coupled) {
          return resizeLayoutGivingWidthTo(dragLayout, 'preview', w, preferred).preview.w;
        }
        return clampPreviewPanelWidth(w, chromeH, aspect, dragLayout);
      },
      onResizeMove: (w) => {
        setPreviewHeightFromWidth(w);
        if (coupled) {
          // WS-9: refs + DOM per frame, React state commits once on pointerup
          // (see onResizeEnd) — removes the per-frame full-App re-render.
          applyLayoutRowSizes(resizeLayoutGivingWidthTo(dragLayout, 'preview', w, preferred), false);
        }
      },
      onResizeEnd: () => {
        preferredDragRef.current.preview = previewPanelWidthRef.current;
        // Commit the row state once, matching the live DOM exactly (no yank).
        if (coupled) {
          applyLayoutRowSizes(
            resizeLayoutGivingWidthTo(dragLayout, 'preview', previewPanelWidthRef.current, preferred),
            true,
          );
        }
        applyLayoutPanelClamps();
        // Only re-derive the height when the width actually moved — a plain
        // click on a handle must not collapse the freeze to w/aspect (e.g.
        // after a wider-aspect refetch).
        const w = previewPanelWidthRef.current;
        if (w !== dragStartW) {
          // Follow the (possibly clamped) final width; the freeze effect
          // re-measures offsetHeight on the next render and stays consistent.
          setPreviewHeightFromWidth(w);
        }
        // Persist right away (localStorage + keepalive POST): waiting for the
        // debounced effect would lose the fresh `owned` on a fast reload.
        flushPanelLayoutToBackend();
      },
    });
  }, [layoutBoundsInput, applyLayoutPanelClamps, layoutRowHasMultiplePanels, applyLayoutRowSizes, flushPanelLayoutToBackend]);

  const onUrlAsidePanelResize = useCallback((e: ReactPointerEvent<HTMLDivElement>, edge: ResizeEdge) => {
    const coupled = layoutRowHasMultiplePanels();
    const dragLayout = layoutBoundsInput();
    const preferred = preferredDragRef.current;

    startPanelResizeDrag(e, edge, urlAsidePanelSizeRef, setUrlAsidePanelSize, {
      panelEl: urlAsidePanelRef.current,
      maxW: layoutMaxPanelWidthAtSiblingMins('urlAside', dragLayout),
      maxH: layoutMaxPanelHeight(),
      clampSize: (s) => {
        if (!coupled) return clampPanelSizeForLayout('urlAside', s, dragLayout);
        const fitted = resizeLayoutGivingWidthTo(dragLayout, 'urlAside', s.w, preferred);
        return { w: fitted.urlAside.w, h: s.h };
      },
      onResizeMove: coupled
        ? (next) => {
            const fitted = resizeLayoutGivingWidthTo(dragLayout, 'urlAside', next.w, preferred);
            // WS-9: refs + DOM per frame, React state commits once on pointerup.
            applyLayoutRowSizes({ ...fitted, urlAside: { ...fitted.urlAside, h: next.h } }, false);
          }
        : undefined,
      onResizeEnd: () => {
        // Ref holds the raw drag height here (pre row-sync), which is the
        // user's choice — the sync's fallback target for later preview shrinks.
        ownedPanelHeightRef.current.urlAside = urlAsidePanelSizeRef.current.h;
        preferredDragRef.current.urlAside = urlAsidePanelSizeRef.current.w;
        if (coupled) {
          // Commit the row state once; keep the live height the drag produced.
          const fitted = resizeLayoutGivingWidthTo(dragLayout, 'urlAside', urlAsidePanelSizeRef.current.w, preferred);
          applyLayoutRowSizes({ ...fitted, urlAside: { ...fitted.urlAside, h: urlAsidePanelSizeRef.current.h } }, true);
        }
        applyLayoutPanelClamps();
        flushPanelLayoutToBackend();
      },
    });
  }, [layoutBoundsInput, applyLayoutPanelClamps, layoutRowHasMultiplePanels, applyLayoutRowSizes, flushPanelLayoutToBackend]);

  const onMainPanelResize = useCallback((e: ReactPointerEvent<HTMLDivElement>, edge: ResizeEdge) => {
    const coupled = layoutRowHasMultiplePanels();
    const dragLayout = layoutBoundsInput();
    const preferred = preferredDragRef.current;
    startPanelResizeDrag(e, edge, mainPanelSizeRef, setMainPanelSize, {
      panelEl: mainPanelRef.current,
      maxW: layoutMaxPanelWidthAtSiblingMins('main', dragLayout),
      maxH: layoutMaxPanelHeight(),
      clampSize: (s) => {
        if (!coupled) return clampPanelSizeForLayout('main', s, dragLayout);
        const fitted = resizeLayoutGivingWidthTo(dragLayout, 'main', s.w, preferred);
        return { w: fitted.main.w, h: s.h };
      },
      onResizeMove: coupled
        ? (next) => {
            const fitted = resizeLayoutGivingWidthTo(dragLayout, 'main', next.w, preferred);
            // WS-9: refs + DOM per frame, React state commits once on pointerup.
            applyLayoutRowSizes({ ...fitted, main: { ...fitted.main, h: next.h } }, false);
          }
        : undefined,
      onResizeEnd: () => {
        // Ref holds the raw drag height here (pre row-sync), which is the
        // user's choice — the sync's fallback target for later preview shrinks.
        ownedPanelHeightRef.current.main = mainPanelSizeRef.current.h;
        preferredDragRef.current.main = mainPanelSizeRef.current.w;
        if (coupled) {
          // Commit the row state once; keep the live height the drag produced.
          const fitted = resizeLayoutGivingWidthTo(dragLayout, 'main', mainPanelSizeRef.current.w, preferred);
          applyLayoutRowSizes({ ...fitted, main: { ...fitted.main, h: mainPanelSizeRef.current.h } }, true);
        }
        applyLayoutPanelClamps();
        flushPanelLayoutToBackend();
      },
    });
  }, [layoutBoundsInput, applyLayoutPanelClamps, layoutRowHasMultiplePanels, applyLayoutRowSizes, flushPanelLayoutToBackend]);

  useEffect(() => {
    if (!previewOpen || previewFullscreen || !previewPanelRef.current || !previewContainerRef.current) return;
    const chromeH = previewPanelRef.current.offsetHeight - previewContainerRef.current.offsetHeight;
    if (chromeH > 0) {
      previewChromeHRef.current = chromeH;
    }
  }, [previewOpen, previewFullscreen, previewVideoAspect, previewVideoReady]);

  // ── Fetch video info ──

  type FetchVideoInfoHint = {
    durationSec?: number;
    title?: string;
    thumbnailUrl?: string | null;
    createdAt?: string | null;
    views?: number | null;
    /** Native archive video id (same value as archive DB videos.video_id). */
    videoId?: string;
    /** Channel slug/login (broadcaster login for Twitch) — carried into the
     *  synthetic VideoInfo so the TWITCH CLIP button stays enabled before the
     *  (possibly skipped) /api/info/video round-trip. */
    channel?: string | null;
    /** Skip the /api/info/video round-trip when the caller already has enough metadata
     *  (e.g. from the channel list). The VOD · Trim panel renders immediately from the
     *  hint; explicit Extract Info can still refresh later. */
    skipNetwork?: boolean;
  };

  const applyVideoInfoTrim = useCallback((trimmed: string, end: number) => {
    trimStartSecRef.current = 0;
    trimEndSecRef.current = end;
    setTrimStartSec(0);
    setTrimEndSec(end);
    previewTrimStartRef.current = 0;
    previewTrimEndRef.current = end;
    setPreviewTrimStart(0);
    setPreviewTrimEnd(end);
    setVideoInfoUrl(trimmed);
    // A new video starts unzoomed — the previous clip's zoom/anchor would
    // show a nonsensical window on a different duration.
    setPreviewTrimZoom(1);
    setPreviewTrimAnchorFrac(0.5);
  }, []);

  const fetchVideoInfo = useCallback(async (videoUrl: string, hint?: FetchVideoInfoHint) => {
    const trimmed = videoUrl.trim();
    if (!trimmed) return;
    const gen = ++fetchVideoInfoGenRef.current;
    if (previewSessionPrefetchRef.current?.url !== trimmed) {
      previewSessionPrefetchRef.current = null;
    }
    setLoading(true);
    setError(null);
    setPendingAddChannel(null);

    // cache hit — user has pasted/typed this URL before. Apply it
    // immediately so the UI populates while we skip the network call.
    const cached = videoInfoCacheRef.current.get(trimmed);
    if (cached && gen === fetchVideoInfoGenRef.current) {
      setUrl(trimmed);
      setVideoInfo(cached);
      if (qualityUserTouchedUrlRef.current !== trimmed) {
        setQuality(bestAvailableQuality(cached));
      }
      const end = Math.max(1, videoInfoDurationSec(cached));
      if (end > 0) applyVideoInfoTrim(trimmed, end);
      setLoading(false);
      return;
    }
    const hintDuration = hint?.durationSec;
    const hintTitle = hint?.title;
    // when the caller passes channel-list metadata (skipNetwork), render it
    // immediately WITHOUT hitting /api/info/video. We do this even when duration is
    // unknown (e.g. YouTube RSS rows have no duration) so the user sees the
    // title/date/views they already fetched from the channel list instead of a
    // redundant, slow re-extraction.
    if (hint?.skipNetwork && hintTitle) {
      const end = hintDuration && hintDuration > 0 ? Math.max(1, Math.floor(hintDuration)) : 0;
      if (end > 0) applyVideoInfoTrim(trimmed, end);
      const platform = detectUrlPlatform(trimmed);
      const synthetic: VideoInfo = {
        id: hint.videoId ?? trimmed,
        title: hintTitle,
        duration: end,
        duration_string: end > 0 ? fmtDuration(end) : null,
        created_at: hint.createdAt ?? null,
        views: hint.views ?? null,
        uploader: hint.channel ?? null,
        channel: hint.channel ?? null,
        thumbnail: hint.thumbnailUrl || findCachedVideoThumbnail(trimmed, savedChannels),
        webpage_url: trimmed,
        extractor: platform,
        is_live: null,
        qualities: ['source'],
        platform: platform === 'youtube' ? 'YouTube' : platform === 'twitch' ? 'Twitch' : platform === 'kick' ? 'Kick' : null,
      };
      setUrl(trimmed);
      setVideoInfo(synthetic);
      if (qualityUserTouchedUrlRef.current !== trimmed) {
        setQuality(bestAvailableQuality(synthetic));
      }
      // §88: the REF, not the state. `fetchVideoInfo` is called in the same tick
      // that Enter opens the preview, so its in-flight body still closes over
      // `previewOpen === false` and closed the pane it had just opened -
      // measured 2026-10-30: the <video> mounted at t+0.8 s and was gone by
      // t+1.3 s, exactly when the metadata landed.
      if (!previewOpenRef.current) {
        void resetPreview();
      }
      setLoading(false);
      return;
    }
    if (hintDuration && hintDuration > 0 && hintTitle) {
      const end = Math.max(1, Math.floor(hintDuration));
      applyVideoInfoTrim(trimmed, end);
      const platform = detectUrlPlatform(trimmed);
      const synthetic: VideoInfo = {
        id: hint.videoId ?? trimmed,
        title: hintTitle,
        duration: end,
        duration_string: fmtDuration(end),
        uploader: hint.channel ?? null,
        channel: hint.channel ?? null,
        thumbnail: hint.thumbnailUrl || findCachedVideoThumbnail(trimmed, savedChannels),
        webpage_url: trimmed,
        extractor: platform,
        is_live: null,
        qualities: ['source'],
        platform: platform === 'youtube' ? 'YouTube' : platform === 'twitch' ? 'Twitch' : platform === 'kick' ? 'Kick' : null,
      };
      setUrl(trimmed);
      setVideoInfo(synthetic);
      if (qualityUserTouchedUrlRef.current !== trimmed) {
        setQuality(bestAvailableQuality(synthetic));
      }
      if (hint.skipNetwork) {
        if (!previewOpenRef.current) {
          void resetPreview();
        }
        setLoading(false);
        return;
      }
    } else if (trimmed !== videoInfoUrl) {
      setVideoInfoUrl(null);
    }
    const infoPath = isClipUrl(trimmed) ? '/api/info/clip' : '/api/info/video';
    const encoded = encodeURIComponent(trimmed);
    let lastErr: Error | null = null;
    try {
      for (let attempt = 0; attempt < 3; attempt++) {
        try {
          const info = await apiGet<VideoInfo>(`${infoPath}?id=${encoded}`);
          if (gen !== fetchVideoInfoGenRef.current) return;
          setUrl(trimmed);
          // store in cache so re-pasting the same URL is instant.
          const cache = videoInfoCacheRef.current;
          cache.set(trimmed, info);
          if (cache.size > 32) {
            const firstKey = cache.keys().next().value;
            if (firstKey !== undefined) cache.delete(firstKey);
          }
          setVideoInfo(info);
          if (qualityUserTouchedUrlRef.current !== trimmed) {
            setQuality(bestAvailableQuality(info));
          }
          const end = Math.max(1, videoInfoDurationSec(info));
          if (end <= 0) {
            setError(t('Could not determine video length'));
            return;
          }
          applyVideoInfoTrim(trimmed, end);
          if (!previewOpenRef.current) {
            void resetPreview();
          }
          const isMediaUrl = isClipUrl(trimmed) || /\/videos\//i.test(trimmed) || /^\d+$/.test(trimmed)
            || detectUrlPlatform(trimmed) === 'youtube';
          if (isMediaUrl) {
            const platform = detectUrlPlatform(trimmed) ?? detectVideoPlatform(info, trimmed);
            const { kickSlug, twitchSlug, youtubeSlug } = slugFromVideoUrl(
              trimmed,
              platform === 'kick' || platform === 'twitch' ? platform : null,
              info.uploader,
              info.channel ?? info.uploader,
            );
            if (
              (kickSlug || twitchSlug || youtubeSlug)
              && !isChannelAlreadySaved(kickSlug, twitchSlug, savedChannels, youtubeSlug)
            ) {
              setPendingAddChannel(channelLinkDraftFromParsed({
                displayName: info.channel ?? info.uploader ?? '',
                kickSlug,
                twitchSlug,
                youtubeSlug,
              }, trimmed));
            }
          }
          return;
        } catch (err: unknown) {
          lastErr = err instanceof Error ? err : new Error(String(err));
          if (attempt + 1 < 3) {
            await new Promise((r) => window.setTimeout(r, 350 * (attempt + 1)));
          }
        }
      }
      if (lastErr) setError(lastErr.message);
    } finally {
      setLoading(false);
    }
  }, [previewOpen, resetPreview, savedChannels, applyVideoInfoTrim, videoInfoUrl]);

  const handleGetInfo = useCallback((override?: string) => {
    previewStartedRef.current = false;
    // The press that opens a preview frees the origin FIRST. Measured
    // 2026-11-24 on the built UI: the card's own background warms held sockets
    // for 7.1-7.3 s (`/api/preview/warm` x2) while the interactive
    // `/api/preview/session` waited 7.2 s and the first frame arrived at
    // 10.8 s — the owner's "o do youtube ta dando load pra sempre". Alone, the
    // same YouTube create answers in 0.17 s and paints in 1.9 s. The channel
    // wave listens to this event; so does every `backgroundSignal()` caller.
    try { window.dispatchEvent(new Event(PREVIEW_INTENT_EVENT)); } catch { /* no window */ }
    // §86: Enter is the FIRST moment the app knows this URL, and the preview
    // seeds only when its button is pressed - 1 500 ms later at the earliest,
    // usually much later on a cold paste whose extract takes 3.3-5.6 s. The
    // backend warm is coalesced and best-effort, so starting the resolve (and
    // its first-segment prefetch) HERE buys exactly that head start.
    const warmTarget = (override ?? url).trim();
    if (warmTarget) {
      warmTwitchVodPreview(warmTarget, 0);
      if (detectUrlPlatform(warmTarget) === 'youtube') warmYoutubePreviewFull(warmTarget, 0);
      // §88: ENTER IS THE CLICK. The owner's contract is "from the first click on
      // the frontend the preview is under 3 s", and the card charged a SECOND
      // press for metadata the preview never reads. Measured 2026-10-30: the
      // first press bought nothing before the 1 500 ms deadline and the click
      // landed after it, so Enter->frame was the deadline PLUS a full open.
      // Opening here makes that single window the measurement - 2.2-2.7 s cold
      // with the 360 rung already on disk (`segment_serve path=prefetch_hit
      // server_ms=16-31`, two serves), ~1 s warm.
      if (detectUrlPlatform(warmTarget)) {
        setUrl(warmTarget);
        // The METADATA extract must not compete with the PREVIEW extract.
        // Measured 2026-10-31 (URL card, built UI, page waterfall): Enter fired
        // `/api/info/video` (1 557 ms and 3 568 ms — the card fetches it twice
        // on some paths) at the same instant as the preview's own resolve
        // (1 294 ms), and the preview extract is the client-side one that the
        // box's rate budget is shared with. The preview is what the press is
        // for; the panel below it can arrive afterwards.
        void openPreview(warmTarget).finally(() =>
          fetchVideoInfo(override ?? url),
        );
        return;
      }
    }
    // The Enter key must use the VALUE in the box, not the `url` state: a paste
    // followed by a quick Enter fires before React commits the onChange, and
    // the stale state was an EMPTY string - so the key did nothing at all
    // (measured 2026-10-30: paste + Enter issued no request; the same URL
    // typed slowly fetched in 111 ms).
    fetchVideoInfo(override ?? url);
  }, [url, fetchVideoInfo, openPreview]);

  const pickDownloadFolder = useCallback(async (): Promise<string | null> => {
    setPickingFolder(true);
    setError(null);
    try {
      const res = await apiPost<{ path: string | null; error?: string | null }>('/api/pick-folder', {});
      if (res.error && !res.path) {
        setError(res.error);
        return null;
      }
      if (res.path) {
        try {
          const s = await apiGet<AppSettings>('/api/settings');
          setSettings(s);
        } catch {
          setSettings((prev) => (prev ? { ...prev, download_folder: res.path! } : prev));
        }
      }
      return res.path;
    } catch (err: any) {
      setError(err.message || t('Could not open folder picker'));
      return null;
    } finally {
      setPickingFolder(false);
    }
  }, []);

  const ensureDownloadFolder = useCallback(async (): Promise<boolean> => {
    let confirmed = settings?.download_folder_confirmed;
    let folder = settings?.download_folder?.trim();
    if (confirmed === undefined || !folder) {
      try {
        const s = await apiGet<AppSettings>('/api/settings');
        folder = s.download_folder?.trim();
        confirmed = s.download_folder_confirmed;
        setSettings(s);
      } catch {
        /* ignore */
      }
    }
    if (confirmed && folder) return true;
    const picked = await pickDownloadFolder();
    return Boolean(picked);
  }, [settings?.download_folder, settings?.download_folder_confirmed, pickDownloadFolder]);

  const openFolder = useCallback((filePath: string) => {
    if (!filePath) return;
    void apiPost('/api/open-folder', { path: filePath }).catch((err: unknown) => {
      const msg = err instanceof Error ? err.message : t('Could not open folder');
      setError(msg);
    });
  }, []);

  const openLocalFilePreview = useCallback((dl: DownloadState) => {
    if (!dl.output_file || !/\.(mp4|mkv|webm|mov|m4v)$/i.test(dl.output_file)) return;
    const id = `local_${Date.now().toString(36)}`;
    bringPopupToFront(id);
    setLocalFilePopups((prev) => [
      ...prev,
      {
        id,
        filePath: dl.output_file,
        title: dl.title || dl.url,
        platform: dl.platform,
      },
    ]);
  }, [bringPopupToFront]);

  const closeLocalFilePopup = useCallback((id: string) => {
    dropPopupZ(id);
    setLocalFilePopups((prev) => prev.filter((p) => p.id !== id));
  }, [dropPopupZ]);

  // ── Start download ──

  const effectiveDownloadTrim = useCallback(() => ({
    start: previewOpen ? previewTrimStartRef.current : trimStartSecRef.current,
    end: previewOpen ? previewTrimEndRef.current : trimEndSecRef.current,
  }), [previewOpen, trimStartSec, trimEndSec, previewTrimStart, previewTrimEnd]);

  const promptStartDownload = useCallback(() => {
    if (!videoInfo) return;
    const { start: effectiveStart, end: effectiveEnd } = effectiveDownloadTrim();
    if (effectiveEnd <= effectiveStart) {
      setError('Set a valid trim range before downloading.');
      return;
    }
    setDownloadConfirmOpen(true);
  }, [videoInfo, effectiveDownloadTrim]);

  // ── Download queue: fetch + SSE + row actions ──

  const {
    refreshDownloads,
    handleCancel,
    handlePause,
    handleResume,
    handleDeleteHistory,
    handleRemoveFromQueue,
    toggleQueueSelection,
    toggleHistorySelection,
    toggleRecentSelection,
    handleBulkDeleteRecent,
    handleBulkDeleteQueue,
    handleBulkDeleteHistory,
  } = useDownloadQueue({
    tab,
    queueDownloads,
    setQueueDownloads,
    setRecentDownloads,
    setHistoryDownloads,
    selectedQueueIds,
    setSelectedQueueIds,
    selectedRecentIds,
    setSelectedRecentIds,
    selectedHistoryIds,
    setSelectedHistoryIds,
    onError: setError,
  });

  const executeStartDownload = useCallback(async () => {
    setDownloadConfirmOpen(false);
    if (!videoInfo) return;
    setError(null);
    if (!(await ensureDownloadFolder())) {
      setError('Choose a download folder to continue.');
      return;
    }
    const clipDownload = isClipUrl(url.trim());
    const { start: cropStart, end: cropEnd } = effectiveDownloadTrim();
    if (cropEnd <= cropStart) {
      setError('Set a valid trim range before downloading.');
      return;
    }
    const platform = (videoInfo as VideoInfo & { platform?: string }).platform
      || detectVideoPlatform(videoInfo, url.trim())
      || 'Unknown';
    const pendingId = `pending_${Date.now().toString(36)}`;
    const optimistic: DownloadState = {
      download_id: pendingId,
      url: url.trim(),
      type: clipDownload ? 'clip' : (downloadAsAudio ? 'audio' : 'video'),
      platform: String(platform),
      status: 'Starting...',
      progress: 0,
      output_file: '',
      error: null,
      started_at: new Date().toISOString(),
      title: videoInfo.title ?? null,
      channel: videoInfo.channel ?? videoInfo.uploader ?? null,
      thumbnail: videoInfo.thumbnail ?? null,
    };
    setQueueDownloads((prev) => [...prev, optimistic]);
    setTab('queue');
    try {
      const endpoint = clipDownload ? '/api/download/clip' : '/api/download/video';
      const clipDuration = clipDownload
        ? (videoInfo?.duration ?? Math.max(1, cropEnd - cropStart))
        : (videoInfo?.duration ?? null);
      const defaultName = clipDownload
        ? suggestClipDownloadName(
            videoInfo.title,
            videoInfo.uploader,
            url.trim(),
            {
              duration: clipDuration,
              cropStart,
              cropEnd,
              platform: String(platform),
            },
          )
        : suggestVideoDownloadName(
            videoInfo.title,
            platform,
            null,
            { duration: clipDuration, cropStart, cropEnd },
          );
      const clipName = downloadFilename.trim() || defaultName;
      const trimBody = { crop_start: cropStart, crop_end: cropEnd };
      const metaBody = {
        title: videoInfo.title ?? undefined,
        channel: videoInfo.channel ?? videoInfo.uploader ?? undefined,
        thumbnail: videoInfo.thumbnail ?? undefined,
        duration: videoInfo.duration ?? undefined,
      };
      // Chat .txt export: the user toggle decides whether a chat sidecar is
      // written at all; the START/END chat markers bound it when set (a clip
      // download uses its recorded clip slug's markers, everything else the
      // main preview's), otherwise null ranges — the backend falls back to
      // the download's trim window.
      const clipSlug = clipDownload ? clipSlugFromUrl(url.trim()) : null;
      const clipMarkers = clipSlug ? (clipChatMarkers[clipSlug] ?? EMPTY_CHAT_MARKERS) : EMPTY_CHAT_MARKERS;
      const chatStart = clipSlug ? clipMarkers.start : chatStartSec;
      const chatEnd = clipSlug ? clipMarkers.end : chatEndSec;
      const sidecarBody = {
        include_transcript: dlIncludeTranscript,
        include_chat: dlIncludeChat,
        chat_start_sec: dlIncludeChat ? chatStart : null,
        chat_end_sec: dlIncludeChat ? chatEnd : null,
      };
      const body = clipDownload
        ? {
            url: url.trim(),
            quality: quality || undefined,
            output_file: clipName,
            ...trimBody,
            ...metaBody,
            ...sidecarBody,
          }
        : {
            url: url.trim(),
            quality: quality || undefined,
            ...trimBody,
            ...metaBody,
            ...sidecarBody,
            ...(downloadAsAudio && !clipDownload ? { audio_only: true } : {}),
          };
      await apiPost<{ download_id: string; status: string }>(endpoint, body);
      void refreshDownloads();
    } catch (err: unknown) {
      setQueueDownloads((prev) => prev.filter((d) => d.download_id !== pendingId));
      setError(err instanceof Error ? err.message : t('Download failed'));
    }
  }, [videoInfo, url, quality, effectiveDownloadTrim, ensureDownloadFolder, refreshDownloads, downloadFilename, downloadAsAudio, dlIncludeTranscript, dlIncludeChat, chatStartSec, chatEndSec, clipChatMarkers]);

  const downloadConfirmCopy = useMemo(() => {
    const clipDownload = isClipUrl(url.trim());
    const title = videoInfo?.title || 'Untitled';
    const trimStart = previewOpen ? previewTrimStart : trimStartSec;
    const trimEnd = previewOpen ? previewTrimEnd : trimEndSec;
    const trimDur = Math.max(1, trimEnd - trimStart);
    const platform = (videoInfo as any)?.platform || undefined;
    if (clipDownload) {
      const human = formatClipDurationHuman(trimDur);
      const defaultFilename = suggestClipDownloadName(
        videoInfo?.title,
        videoInfo?.uploader,
        url.trim(),
        { duration: videoInfo?.duration, cropStart: trimStart, cropEnd: trimEnd, platform },
      );
      const rangeNote = trimDur < (videoInfo?.duration ?? trimDur)
        ? ` (${formatHmsFull(trimStart)} → ${formatHmsFull(trimEnd)})`
        : '';
      return {
        title: t('Download clip?'),
        message: t('Save this clip ({size}){note}. Edit the file name below if you want.', { size: human, note: rangeNote }),
        defaultFilename,
      };
    }
    return {
      title: t('Download trim?'),
      message: t('Download "{title}" from {start} to {end}?', { title, start: formatHmsFull(trimStart), end: formatHmsFull(trimEnd) }),
      defaultFilename: '',
    };
  }, [url, videoInfo, trimStartSec, trimEndSec, previewOpen, previewTrimStart, previewTrimEnd]);

  useEffect(() => {
    if (!downloadConfirmOpen) return;
    setDownloadFilename('');
    setDlIncludeTranscript(settings?.download_transcript_sidecar !== false);
    setDlIncludeChat(true);
  }, [downloadConfirmOpen, downloadConfirmCopy.defaultFilename, settings?.download_transcript_sidecar]);

  const handleBulkDownloadChannelVods = useCallback(async () => {
    if (selectedChannelVodUrls.size === 0) return;
    const count = selectedChannelVodUrls.size;
    if (!window.confirm(t('Download {count} selected item(s)?\n\nEach will download at source quality with no trim.', { count }))) return;
    if (!(await ensureDownloadFolder())) {
      setError(t('Choose a download folder to continue.'));
      return;
    }
    setError(null);
    const urls = [...selectedChannelVodUrls];
    setSelectedChannelVodUrls(new Set());
    setTab('queue');
    for (const vodUrl of urls) {
      const chVideo = visibleChannelVideos.find((v) => buildVodUrl(v) === vodUrl);
      const platform = chVideo?.platform ?? detectUrlPlatform(vodUrl) ?? 'Unknown';
      const pendingId = `pending_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
      setQueueDownloads((prev) => [...prev, {
        download_id: pendingId,
        url: vodUrl,
        type: isClipUrl(vodUrl) ? 'clip' : 'video',
        platform: String(platform),
        status: 'Starting...',
        progress: 0,
        output_file: '',
        error: null,
        started_at: new Date().toISOString(),
        title: chVideo?.title ?? null,
        channel: chVideo?.channel ?? null,
        thumbnail: chVideo?.thumbnail_url ?? null,
      }]);
      try {
        const dlEndpoint = isClipUrl(vodUrl) ? '/api/download/clip' : '/api/download/video';
        await apiPost<{ download_id: string }>(dlEndpoint, {
          url: vodUrl,
          quality: 'source',
          title: chVideo?.title ?? undefined,
          channel: chVideo?.channel ?? undefined,
          thumbnail: chVideo?.thumbnail_url ?? undefined,
          duration: chVideo?.duration ?? undefined,
        });
      } catch (err: unknown) {
        setQueueDownloads((prev) => prev.filter((d) => d.download_id !== pendingId));
        setError(err instanceof Error ? err.message : t('Failed to start download'));
        break;
      }
    }
    void refreshDownloads();
  }, [selectedChannelVodUrls, ensureDownloadFolder, refreshDownloads, visibleChannelVideos]);

  /** Download a Twitch clip from the clip-history row (QueueTab). */
  const handleDownloadClip = useCallback(async (clip: TwitchClipRecord) => {
    if (!(await ensureDownloadFolder())) {
      setError('Choose a download folder to continue.');
      return;
    }
    const pendingId = `pending_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
    setQueueDownloads((prev) => [...prev, {
      download_id: pendingId,
      url: clip.url,
      type: 'clip',
      platform: 'Twitch',
      status: 'Starting...',
      progress: 0,
      output_file: '',
      error: null,
      started_at: new Date().toISOString(),
      title: clip.title,
      channel: clip.channel,
      thumbnail: clip.thumbnail_url ?? null,
    }]);
    try {
      const clipMarkers = clipChatMarkers[clip.id] ?? EMPTY_CHAT_MARKERS;
      await apiPost<{ download_id: string }>(
        '/api/download/clip',
        {
          ...twitchClipDownloadRequest(clip),
          include_transcript: settings?.download_transcript_sidecar !== false,
          include_chat: dlIncludeChat,
          chat_start_sec: dlIncludeChat ? clipMarkers.start : null,
          chat_end_sec: dlIncludeChat ? clipMarkers.end : null,
        },
      );
    } catch (err: unknown) {
      setQueueDownloads((prev) => prev.filter((d) => d.download_id !== pendingId));
      setError(err instanceof Error ? err.message : t('Failed to start download'));
    }
    void refreshDownloads();
  }, [refreshDownloads, ensureDownloadFolder, settings?.download_transcript_sidecar, clipChatMarkers, dlIncludeChat]);

  const toggleChannelVodSelection = useCallback((vodUrl: string) => {
    setSelectedChannelVodUrls((prev) => {
      const next = new Set(prev);
      if (next.has(vodUrl)) next.delete(vodUrl); else next.add(vodUrl);
      return next;
    });
  }, []);

  // ── Channel browsing (localStorage) ──

  useEffect(() => {
    persistChannels(savedChannels);
    if (!channelsPersistReadyRef.current) return;
    const payload = savedChannels.map(({ loading: _loading, ...ch }) => ch);
    if (channelsSaveTimerRef.current) {
      window.clearTimeout(channelsSaveTimerRef.current);
    }
    channelsSaveTimerRef.current = window.setTimeout(() => {
      apiPost('/api/settings', { saved_channels: payload }).catch(() => {});
      // Channel list changed — the backend may have (re)generated instant
      // preview clips for the new set; pick them up right away.
      void refreshInstantPreviews(true);
    }, 2000);
    return () => {
      if (channelsSaveTimerRef.current) {
        window.clearTimeout(channelsSaveTimerRef.current);
      }
    };
  }, [savedChannels]);

  useEffect(() => {
    try {
      localStorage.setItem(
        CHANNEL_UI_STORAGE_KEY,
        JSON.stringify({
          kick: kickEnabled,
          twitch: twitchEnabled,
          youtube: youtubeEnabled,
          content: channelContentFilter,
        }),
      );
    } catch {
      /* ignore */
    }
    if (!channelUiPersistReadyRef.current) return;
    if (channelUiSaveTimerRef.current) {
      window.clearTimeout(channelUiSaveTimerRef.current);
    }
    channelUiSaveTimerRef.current = window.setTimeout(() => {
      apiPost('/api/settings', {
        channel_kick_enabled: kickEnabled,
        channel_twitch_enabled: twitchEnabled,
        channel_youtube_enabled: youtubeEnabled,
        channel_content_filter: channelContentFilter,
      }).catch(() => {});
    }, 800);
    setSettings((prev) =>
      prev
        ? {
            ...prev,
            channel_kick_enabled: kickEnabled,
            channel_twitch_enabled: twitchEnabled,
            channel_youtube_enabled: youtubeEnabled,
            channel_content_filter: channelContentFilter,
          }
        : prev,
    );
    return () => {
      if (channelUiSaveTimerRef.current) {
        window.clearTimeout(channelUiSaveTimerRef.current);
      }
    };
  }, [kickEnabled, twitchEnabled, youtubeEnabled, channelContentFilter]);

  const updateChannel = useCallback((id: string, patch: Partial<SavedChannel>) => {
    setSavedChannels((prev) => prev.map((c) => (c.id === id ? { ...c, ...patch } : c)));
  }, []);

  const savedChannelsRef = useRef(savedChannels);
  savedChannelsRef.current = savedChannels;

  // Channel fetching (VODs / clips / streams tabs, show-more paging, silent
  // incremental merges and their in-flight dedupe) lives in the hook. It is
  // called HERE — where the fetch refs and `refreshChannel` used to be
  // declared — so the three refetch effects below keep operating on the same
  // state and no effect above them changed position.
  const { refreshChannel, clearChannelRefreshFlight, isChannelRefreshInFlight } = useChannelRefresh({
    savedChannelsRef,
    updateChannel,
    channelContentFilter,
    clipRangeDays,
    clipSort,
    resetChannelListPaging,
  });

  const refreshChannelRef = useRef(refreshChannel);
  refreshChannelRef.current = refreshChannel;
  // Effect-time view of the hook's flight set: an effect callback captured at
  // an earlier render must not answer with a stale closure.
  const isChannelRefreshInFlightRef = useRef(isChannelRefreshInFlight);
  isChannelRefreshInFlightRef.current = isChannelRefreshInFlight;

  // Whenever the user clicks any of the four filter surfaces (channel
  // selection, VODs/Clips toggle, Kick toggle, Twitch toggle) we
  // re-check the displayed data is populated for the current filter
  // combination and re-fetch anything that is missing.
  //
  // Why this matters: the old code had three separate useEffects, two
  // of which were gated by Sets that persisted for the life of the
  // page. As soon as a fetch had been kicked off once, toggling Kick /
  // Twitch / VODs / Clips no longer triggered a re-fetch — so the user
  // would see "No VODs" or "No clips" after clicking around the filters
  // even when the underlying channels had plenty of content.
  //
  // The only guard we still need is the in-flight ref, so we don't
  // re-fire a fetch that's already running. In-flight is keyed by
  // `channelId:mode` so concurrent fetches for the OTHER mode (clips
  // vs VODs) are unaffected.
  useEffect(() => {
    if (!channelUiPersistReadyRef.current || !selectedChannelId) return;

    const ch = savedChannelsRef.current.find((c) => c.id === selectedChannelId);
    if (!ch) return;
    const mode = channelContentFilter;

    const needsFetch =
      isClipLikeFilter(mode)
        // Shorts live in the clips payload, so the same "is the clips cache
        // populated" question applies to both.
        ? channelClipsMissing(ch, effectiveKickEnabled, effectiveTwitchEnabled, effectiveYoutubeEnabled)
        : mode === 'streams'
          ? channelStreamsMissing(ch, effectiveYoutubeEnabled)
          : channelVodsMissing(ch, effectiveKickEnabled, effectiveTwitchEnabled, effectiveYoutubeEnabled);
    if (!needsFetch) return;
    // A just-added channel is fetched explicitly by addChannelFromSlugs on the
    // same commit. Re-fetching here (force:!hasCache) would clear that in-flight
    // fetch and launch a duplicate channel-list request — doubling the backend
    // yt-dlp work and lock wait for a brand-new channel. The add path sets
    // loading:true and clears it once its fetch lands.
    //
    // A `loading` flag with NO fetch behind it is a DEADLOCK, not a reason to
    // wait: the panel renders the spinner on `loading && no rows`, and this
    // effect is the only thing that would populate those rows, so it waited on
    // itself forever. MEASURED 2026-11-20 on the owner's Chrome tab: clicked
    // CLIP on alanzoka with 71 clips already cached, spinner ran 55 s+ with no
    // `/api/channel/clips` request in the log at all, and F5 cleared it —
    // a reload resets `loading`, which is the signature of a stale flag.
    // A stale flag is cleared and the fetch proceeds; a real in-flight fetch
    // still bails (its own answer populates the cache this effect asks about).
    if (ch.loading) {
      const anyFlight = isChannelRefreshInFlightRef.current(selectedChannelId, 'vods')
        || isChannelRefreshInFlightRef.current(selectedChannelId, 'clips')
        || isChannelRefreshInFlightRef.current(selectedChannelId, 'streams');
      if (anyFlight) return;
      updateChannel(selectedChannelId, { loading: false });
    }
    // Same reason, generalised: `force: !hasCache` CLEARS the flight key, so a
    // request already running for this channel+mode is silently duplicated
    // instead of joined. Measured 2026-11-15 (NecrosOW): two byte-identical
    // `/api/channel/clips` requests 13 ms apart on one filter click. Joining the
    // in-flight one is what a missing-cache re-check wants anyway — its answer
    // is what will populate the cache this effect is asking about.
    if (isChannelRefreshInFlightRef.current(selectedChannelId, mode)) return;

    const hasCache = channelHasCachedContent(ch, mode, effectiveKickEnabled, effectiveTwitchEnabled, effectiveYoutubeEnabled);
    void refreshChannelRef.current(selectedChannelId, undefined, mode, {
      silent: hasCache,
      force: !hasCache,
      incremental: hasCache,
    });
  }, [channelContentFilter, effectiveKickEnabled, effectiveTwitchEnabled, effectiveYoutubeEnabled, selectedChannelId, updateChannel]);

  // Re-fetch when the user picks a new clip range or sort — only on the Clips tab.
  //
  // Keyed on what the user actually CHANGED (the window actually REQUESTED +
  // sort), not on the tab: this effect used to fire on every
  // `channelContentFilter` change as well as the missing-content effect above,
  // and since it passes `force: true` it cleared the flight the other one had
  // just registered and issued a SECOND identical request. Measured 2026-11-15
  // on NecrosOW (Twitch+YouTube, clips cache empty): THREE identical
  // `/api/channel/clips` requests per era window, 19 requests in 97 s for one
  // click on Clips, spinner up for the whole window — the owner's "channel
  // refreshing forever when I change the content or filter".
  //
  // The key is the FETCH window, not the era: Today/1–7d/7–14d/14d–1mo all map
  // to ONE month-wide request, so stepping those buttons no longer re-asks the
  // backend at all. Wider eras map to themselves and still fetch (that is the
  // only way to know what a 1–6mo probe holds).
  const lastClipQueryRef = useRef<{ channel: string; query: string } | null>(null);
  useEffect(() => {
    if (channelContentFilter !== 'clips') return;
    if (!channelUiPersistReadyRef.current || !selectedChannelId) return;
    const eraWindow = clipEraFetchWindow(clipRangeDays);
    const query = `${eraWindow.days}:${eraWindow.minDays}:${clipSort}`;
    const prev = lastClipQueryRef.current;
    lastClipQueryRef.current = { channel: selectedChannelId, query };
    // A NEW CHANNEL or a tab switch is the missing-content effect's job (it asks
    // "is anything cached for this mode" and joins an in-flight fetch). Firing
    // here too would `force`-clear that fetch and duplicate it.
    if (!prev || prev.channel !== selectedChannelId || prev.query === query) return;
    const ch = savedChannelsRef.current.find((c) => c.id === selectedChannelId);
    if (!ch) return;
    void refreshChannelRef.current(selectedChannelId, undefined, 'clips', {
      silent: false,
      force: true,
    });
  }, [clipRangeDays, clipSort, channelContentFilter, selectedChannelId]);

  // prefetch YouTube stream-tab VODs while user is on Videos/Shorts
  useEffect(() => {
    if (!selectedChannelId) return;
    const ch = savedChannelsRef.current.find((c) => c.id === selectedChannelId);
    if (!ch?.youtubeSlug?.trim()) return;
    if (!channelStreamsMissing(ch, true)) return;
    void refreshChannelRef.current(selectedChannelId, undefined, 'streams', { silent: true });
  }, [selectedChannelId]);

  useEffect(() => {
    // Two filters are platform-bound:
    //  - `streams` exists only on a YouTube view, so it is reset when YouTube is
    //    not the sole visible platform;
    //  - `clips` is a Kick/Twitch concept ("that one is for twitch and kick",
    //    2026-11-15) and its tab is not rendered on a YouTube-only view, so a
    //    persisted `clips` would leave the panel showing a filter with no
    //    button and no rows. It falls back to Videos.
    // `shorts` is platform-bound too: SHORTS ARE YouTube rows, so the button
    // exists exactly while YouTube is among the visible platforms (owner,
    // 2026-11-20: "EM LIVE COM MAIS DE UMA PLATAFORMA, CASO YOUTUBE NAO ESTEJA
    // FILTRADO, NAO E PRA TER O FILTRO CHAMADO 'SHORTS'"). When YouTube is
    // filtered OUT on a multi-platform channel the tab is gone, and a persisted
    // `shorts` would otherwise keep the panel on a filter with no button and no
    // possible rows — same defect class as `clips` above.
    if (channelContentFilter === 'streams' && !youtubePlatformOnly) {
      setChannelContentFilter('vods');
    } else if (channelContentFilter === 'clips' && youtubePlatformOnly) {
      setChannelContentFilter('vods');
    } else if (channelContentFilter === 'shorts' && !youtubeVisible && !youtubePlatformOnly) {
      setChannelContentFilter('vods');
    }
  }, [channelContentFilter, youtubePlatformOnly, youtubeVisible]);

  // Deferred incremental VOD sync — fires once, on the first Channels tab
  // open (not at app startup, so entering the app stays network-quiet).
  // Shows cached channel data immediately, then silently refetches every
  // channel (both VODs and clips); the merge functions
  // (mergeVodLists/mergeClipLists) do incoming-wins merge, so the cached
  // data stays visible until fresh data arrives.
  const incrementalSyncDoneRef = useRef(false);
  // The sync body is shared by the app-entry path and the Channels-tab path:
  // one implementation, one guard, so a tab visit right after boot never
  // doubles the traffic.
  // Set while anything preview-shaped is starting or open. Read by the wave
  // runner above; see its comment for the measurement that produced it.
  const waveYieldRef = useRef(false);
  // The RUNNING wave's next-step function, so a wave paused by the yield can
  // continue once the preview closes instead of dying with its tasks pending.
  const waveResumeRef = useRef<(() => void) | null>(null);
  // The RUNNING wave's abort handle. Yielding stops new tasks; aborting is what
  // gives the browser back the sockets the IN-FLIGHT ones are holding - a cap
  // and a pause cannot free them, and without this the click still waited
  // behind 6 yt-dlp extractions (3 307 ms at a 3-wide wave, 2026-11-07).
  const waveAbortRef = useRef<AbortController | null>(null);

  const runIncrementalChannelSync = useCallback((maxInFlight: number = syncMaxInFlight()) => {
    if (incrementalSyncDoneRef.current) return;
    incrementalSyncDoneRef.current = true;
    if (!waveAbortRef.current) waveAbortRef.current = new AbortController();
    // Never-loaded (just-added) channels first so a newly added channel's
    // VODs/clips/streams fetch ahead of the older backlog - the same priority
    // the archive scheduler applies to new channels.
    const channels = orderChannelsForSync(loadSavedChannels());
    const tasks: Array<() => Promise<unknown>> = [];
    channels.forEach((c) => {
      tasks.push(() => refreshChannelRef.current(c.id, c, 'vods', { silent: true, incremental: true, signal: waveAbortRef.current?.signal }));
      tasks.push(() => refreshChannelRef.current(c.id, c, 'clips', { silent: true, incremental: true, signal: waveAbortRef.current?.signal }));
      // Stream VODs need the same incremental sync - without it the VODs tab
      // goes stale after the first full fetch and never shows new streams.
      if (c.youtubeSlug?.trim()) {
        tasks.push(() => refreshChannelRef.current(c.id, c, 'streams', { silent: true, incremental: true, signal: waveAbortRef.current?.signal }));
      }
    });
    // cap the sync's concurrency (browser limits ~6 connections per
    // host) - firing the whole grid at once saturates the pool and starves
    // the preview player's manifest fetch past hls.js's 10s timeout. The grid
    // fills in the background; the preview must never wait on it.
    //
    // A CAP IS NOT ENOUGH ONCE THE WAVE IS ALREADY RUNNING. Measured after this
    // cap was in place (2026-11-07): the falsifier's own card arms ran on a box
    // whose app had the wave in flight, and the same arms that measure 2 156 ms
    // on a quiet box answered `NO MEDIA` (no <video> ever reached
    // HAVE_CURRENT_DATA) and 4 923 ms on the VOD click, with three
    // `/api/channel/*` requests from THIS page still outstanding at 10 469 /
    // 12 624 / 30 001 ms. `previewOpen` defers the wave's START but cannot stop
    // one that has begun, so the click still loses connections it needs.
    // `waveYieldRef` is set the moment anything preview-shaped opens; the
    // pending tasks stay pending and the next sync (a fresh page) re-derives
    // them from `incrementalSyncDoneRef`, so nothing is lost - the grid simply
    // does not race the thing the owner is clicking.
    // The width is restored on resume by COUNTING the lanes the yield swallowed:
    // a lane that returns from `runNext` without launching its task must be
    // relaunched, or a single preview click silently halves the wave's width
    // for the rest of its life (117 tasks at 1-wide instead of 2).
    let cursor = 0;
    let paused = 0;
    const runNext = (): void => {
      if (cursor >= tasks.length) { waveResumeRef.current = null; return; }
      if (waveYieldRef.current) { paused += 1; return; }
      const task = tasks[cursor++];
      // An aborted lane rejects on purpose; it is not an error to report.
      void Promise.resolve(task())
        .catch((e: unknown) => { if (!(e instanceof Error && e.name === 'AbortError')) console.warn('channel wave task failed', e); })
        .finally(runNext);
    };
    // Resuming a wave that was never paused launches nothing: the counter is
    // the only thing that can add a lane, so an effect re-run on a merely
    // RUNNING wave cannot push it past maxInFlight.
    waveResumeRef.current = () => {
      const n = paused;
      paused = 0;
      // A fresh controller per resume: an aborted signal cannot be reused.
      if (n > 0) waveAbortRef.current = new AbortController();
      for (let i = 0; i < n; i += 1) runNext();
    };
    for (let i = 0; i < Math.min(maxInFlight, tasks.length); i += 1) runNext();
  }, []);

  // App entry: refresh every saved channel once, without waiting for the user
  // to open the Channels tab and without asking for a click. This used to be
  // gated on `tab === 'channels'` "so entering the app stays network-quiet",
  // which meant the first thing the owner saw was the previous session's
  // snapshot - the manual refresh this exists to remove.
  //
  // The quiet is kept, not dropped: the sync starts after the first previews
  // have had their window, runs silently, and uses a lower concurrency than the
  // tab path so the player still wins the connection races it was winning
  // before. Measured through the browser (2026-10-20): a click 4.2s after
  // opening = 58ms (the wave had not started); a click mid-wave (14s) = 900ms,
  // still well under the 2.4s cold resolve it replaces; once the wave drains,
  // 52-76ms.
  useEffect(() => {
    // A preview or a live popup owns the box while it is starting: the startup
    // wave is ~117 yt-dlp channel extractions and it was measured starving the
    // player (24,990 ms to first frame). Defer the wave instead of competing
    // with the thing the owner is actually watching; the re-render when the
    // popup closes re-arms this timer.
    if (previewOpen || livePopups.length > 0) {
      // The seam's control arm must behave EXACTLY like the pre-change code:
      // suppress the yield AND skip the resume branch below, or the "no-yield"
      // arm gets a lane the old build never issued, inside the timed window.
      waveYieldRef.current = waveYieldEnabled();
      if (waveYieldRef.current) waveAbortRef.current?.abort();
      return;
    }
    waveYieldRef.current = false;
    // A wave paused by the yield still has pending tasks: give the player a
    // beat to attach, then continue filling the grid.
    if (waveResumeRef.current) {
      const resume = window.setTimeout(() => waveResumeRef.current?.(), 1500);
      const id = window.setTimeout(
        () => runIncrementalChannelSync(syncMaxInFlight(CHANNEL_STARTUP_SYNC_IN_FLIGHT)),
        CHANNEL_STARTUP_SYNC_DELAY_MS,
      );
      return () => {
        window.clearTimeout(resume);
        window.clearTimeout(id);
      };
    }
    const id = window.setTimeout(
      () => runIncrementalChannelSync(syncMaxInFlight(CHANNEL_STARTUP_SYNC_IN_FLIGHT)),
      CHANNEL_STARTUP_SYNC_DELAY_MS,
    );
    return () => window.clearTimeout(id);
  }, [runIncrementalChannelSync, previewOpen, livePopups.length]);

  // THE CLICK MUST NOT QUEUE BEHIND THE GRID BEING FILLED.
  //
  // `previewOpen` above yields the channel wave, but it becomes true only when
  // the POPUP MOUNTS - long after the click's own request is already queued.
  // Measured 2026-11-09 with the warm gate's new `held` cell (the requests in
  // flight at click time, by name and age):
  //   `held 3: fetch /api/channel/videos?...content=vods&...force= (11 510 ms) ;
  //            fetch /api/channel/clips?...url=gaveta (11 507 ms) ; ...`
  // and the click's own session request sat `q=292-629 ms` in the browser while
  // the server answered in 12-42 ms. Three sockets of the origin's six were held
  // by channel fetches that had been outstanding for 8-28 SECONDS.
  //
  // So the wave yields at the earliest gesture - `pointerdown`, which
  // `startEarlyPreviewSession` fires before `click` - and resumes after a bound
  // (1 500 ms) whether or not a popup ever appears, so a pointer that lands and
  // drags away cannot leave the grid half-filled for the rest of the session.
  useEffect(() => {
    // The yield is BOUNDED for a pointer that lands and drags away, and that
    // bound is what let the wave flood the sockets while a preview was still
    // binding: the browser's own resource timeline on a clip arm (2026-11-12)
    // shows ~20 `/api/channel/videos` requests starting at 1 536 / 1 537 / 1 553
    // / 1 577 / 2 041 / 2 458 / 2 942 / 3 366 / 3 636 / 3 783 / 4 103 / 4 202 /
    // 4 620 ms - i.e. the instant PREVIEW_INTENT_YIELD_MS expired - and the
    // preview's own request landing at 4 827 ms, 5 of 6 sockets held by the
    // grid. So the timer keeps its bound only while NO preview is open: if the
    // popup mounted, the `previewOpen` effect owns the release and resumes the
    // wave the moment it closes.
    const onIntent = (): void => {
      if (!waveYieldEnabled()) return;
      waveYieldRef.current = true;
      waveAbortRef.current?.abort();
      // Released after the bound UNLESS a preview is open. The two owners do
      // not overlap: an open preview keeps the yield because its own effect
      // (above, on `previewOpen`) resumes the wave when it closes, so nothing
      // has to poll for it. A plain unconditional release is what lets the grid
      // flood the sockets while the preview is still binding (measured
      // 2026-11-12: the preview's request landed at 4 827 ms behind 20 channel
      // fetches that all started when this timer expired).
      window.setTimeout(() => {
        if (previewOpenRef.current) return;
        waveYieldRef.current = false;
        waveAbortRef.current = new AbortController();
        waveResumeRef.current?.();
      }, PREVIEW_INTENT_YIELD_MS);
    };
    window.addEventListener(PREVIEW_INTENT_EVENT, onIntent);
    return () => window.removeEventListener(PREVIEW_INTENT_EVENT, onIntent);
  }, []);

  // Opening the Channels tab still syncs immediately - a late tab switch must
  // not wait out the startup delay, and the shared guard above makes the two
  // paths idempotent.
  useEffect(() => {
    if (tab !== 'channels') return;
    runIncrementalChannelSync();
  }, [tab, runIncrementalChannelSync]);

  // ─── Warm scope: the LAST 8 videos of EACH PLATFORM of EACH CHANNEL ─────
  //
  // The owner's order, restated on every review. This replaces the boot wave
  // that warmed `slice(0, 5)` of the MERGED newest-first list: that picked
  // whichever platform happened to publish last, so a channel whose newest
  // rows were all Kick warmed zero Twitch VODs — and the Twitch resolve is the
  // 1.5 s the click's first frame waits on. `planChannelsWarmUrls` splits by
  // platform first, takes the newest 8 of each, and collapses the same stream
  // re-published on several platforms onto one URL (YouTube > Twitch > Kick).
  //
  // Priority: this is BACKGROUND work. Visible rows keep their own warms
  // (viewport IntersectionObserver for YouTube, hover for Twitch/Kick) and they
  // win: this pump sends ONE batch at a time, waits a beat between batches, and
  // re-checks the preview guard before every send. The measured cost of
  // ignoring that guard (2026-10-27) is the click's POST sitting 432-713 ms
  // behind 10-17 warm batches nobody asked for.
  const warmedUrlsRef = useRef<Set<string>>(new Set());
  // How many live popups are on screen RIGHT NOW.
  const livePopupCountRef = useRef(0);
  useEffect(() => {
    livePopupCountRef.current = livePopups.length;
  }, [livePopups.length]);
  useEffect(() => {
    if (tab !== 'channels') return;
    if (previewOpen || livePopups.length > 0) return;
    if (!savedChannels.length) return;

    // Pure (no network): newest 8 warmable rows per platform per channel, with
    // cross-platform copies collapsed. Numbers land in the console marker and
    // on `globalThis.__vodripWarmScope`.
    //
    // The channel the person just OPENED goes first: the promise is about the
    // rows he is looking at, and the sweep of the other 44 channels is 700 URLs
    // — long enough that an unprioritised queue reaches his channel last.
    const ordered = selectedChannel
      ? [selectedChannel, ...savedChannels.filter((c) => c.id !== selectedChannel.id)]
      : savedChannels;
    const { urls: planned } = planChannelsWarmUrls(ordered);
    // The opened channel's own URLs, so the batch that carries them tells the
    // server `wave: true`. Planning order alone cannot say it: the same pump
    // sweeps the other 44 channels, and a Kick row the sweep queued first is
    // exactly what must not run before the channel being looked at
    // (`routers/preview.py _kick_wave_admit`).
    const openedUrls = new Set(
      selectedChannel ? planChannelWarmUrls(selectedChannel).urls : [],
    );
    publishWarmScope();
    const queue = planned.filter((u) => !warmedUrlsRef.current.has(u));
    if (!queue.length) return;

    let cancelled = false;
    const pump = async () => {
      for (let i = 0; i < queue.length; i += WARM_BATCH_SIZE) {
        if (cancelled) return;
        // A queued batch is background work whose reason may be gone by the
        // time it runs, so the guard is asked again right before the send.
        if (previewOpenRef.current || livePopupCountRef.current > 0) return;
        const slice = queue.slice(i, i + WARM_BATCH_SIZE);
        const batchStartedAt = performance.now();
        const { sent, skipped } = await postWarmBatch(slice, {
          preferHeight: PREVIEW_FAST_START_HEIGHT,
          shouldSend: () => !previewOpenRef.current && livePopupCountRef.current === 0,
          signal: backgroundSignal(),
          wave: slice.some((u) => openedUrls.has(u)),
        });
        // Remembered here too: the visible-row YouTube warm reads this set and
        // must not re-offer a URL this scan already queued. A URL the endpoint
        // NAMED in `skipped` was not warmed, so it stays out of the set: the
        // next plan (a channel open, a sync) offers it again instead of the
        // row being written off for the session.
        if (sent) {
          const refused = new Set(skipped);
          for (const u of slice) if (!refused.has(u)) warmedUrlsRef.current.add(u);
        }
        // Yield between batches for a DUTY CYCLE of what the batch JUST cost,
        // not a flat 400 ms (see `warmBatchGapMs`). The flat value made a
        // 40-row wave pay 2 000 ms of sleep for 75 ms of route work, and it
        // protected nothing: a click never queues behind this lane and the
        // backend's admission is already order-aware. A slow box still rests
        // generously, because the gap follows its own measured cost.
        const gapMs = warmBatchGapMs(performance.now() - batchStartedAt);
        if (gapMs > 0) {
          await new Promise<void>((resolve) => window.setTimeout(resolve, gapMs));
        }
      }
      if (!cancelled) publishWarmScope();
    };
    void pump();
    return () => {
      cancelled = true;
    };
  }, [savedChannels, tab, previewOpen, livePopups.length, selectedChannel]);

  const addChannelFromSlugs = useCallback(async (
    kickSlug: string,
    twitchSlug: string,
    youtubeSlug: string,
  ) => {
    const kick = kickSlug.trim();
    const twitch = twitchSlug.trim();
    const youtube = youtubeSlug.trim();
    if (!kick && !twitch && !youtube) return;
    setAddChannelNotice(null);
    const id = `ch_${Date.now().toString(36)}`;
    const entry: SavedChannel = {
      id,
      displayName: deriveChannelDisplayName(kick, twitch, youtube),
      kickSlug: kick,
      twitchSlug: twitch,
      youtubeSlug: youtube,
      vodVideos: [],
      clipVideos: [],
      vodErrors: {},
      clipErrors: {},
      updatedAt: '',
      loading: true,
    };
    setSavedChannels((prev) => [...prev, entry]);
    setSelectedChannelId(id);
    // A previously cached handle with the same name must not paint an old
    // photo on this new row.
    invalidateChannelAvatars([kick, twitch, youtube]);
    // The poll effect re-runs on this list change, but its first tick fires
    // before the 2s-debounced settings POST reaches the backend (the add race)
    // and the effect may be paused entirely (preview open / other tab). Kick
    // a dedicated fetch that retries once after the POST lands.
    kickChannelLiveStatus(id);
    clearChannelRefreshFlight(id);
    const followUps: Promise<unknown>[] = [];
    if (isClipLikeFilter(channelContentFilter) && (kick || twitch || youtube)) {
      followUps.push(refreshChannel(id, entry, 'clips'));
    }
    if (channelContentFilter === 'streams' && youtube) {
      followUps.push(refreshChannel(id, entry, 'streams'));
    }
    // VODs, clips and streams are independent reads. Awaiting them one after
    // another held the add flow behind three crawls; each one merges its own
    // rows as it lands, so none of them needs to wait for the others.
    await Promise.all([refreshChannel(id, entry, 'vods', { force: true }), ...followUps]);
  }, [savedChannels.length, refreshChannel, channelContentFilter, kickChannelLiveStatus]);

  const channelLinkDuplicate = useMemo(() => {
    if (!pendingAddChannel) return null;
    const { kick, twitch, youtube } = channelLinkDraftSlugs(pendingAddChannel);
    if (!kick && !twitch && !youtube) return null;
    if (isChannelAlreadySaved(kick, twitch, savedChannels, youtube)) {
      return t('This channel is already linked.');
    }
    return null;
  }, [pendingAddChannel, savedChannels]);

  const channelLinkEditDuplicate = useMemo(() => {
    if (!editingChannelLink) return null;
    const { channelId, draft } = editingChannelLink;
    const { kick, twitch, youtube } = channelLinkDraftSlugs(draft);
    if (!kick && !twitch && !youtube) return null;
    // The channel being edited must not count as a duplicate of itself.
    const others = savedChannels.filter((c) => c.id !== channelId);
    if (isChannelAlreadySaved(kick, twitch, others, youtube)) {
      return t('This channel is already linked.');
    }
    return null;
  }, [editingChannelLink, savedChannels]);

  const commitChannelLink = useCallback(async () => {
    if (!pendingAddChannel) return;
    const { kick, twitch, youtube } = channelLinkDraftSlugs(pendingAddChannel);
    if (!kick && !twitch && !youtube) return;
    setPendingAddChannel(null);
    setAddChannelInput('');
    await addChannelFromSlugs(kick, twitch, youtube);
  }, [pendingAddChannel, addChannelFromSlugs]);

  const handleAddChannel = useCallback(() => {
    const raw = addChannelInput.trim();
    if (!raw) return;
    const parsed = parseChannelInput(raw);
    if (!parsed.kickSlug && !parsed.twitchSlug && !parsed.youtubeSlug && !parsed.displayName) return;
    setPendingAddChannel(channelLinkDraftFromParsed(parsed, raw));
    setAddChannelInput('');
  }, [addChannelInput]);
  // A confirmed-missing Kick/YouTube live channel hands its name up from the
  // player popup's not-found input; open the same add-channel editor the top
  // input uses so the user can correct or complete the channel.
  const openChannelFromName = useCallback((name: string) => {
    const raw = name.trim();
    if (!raw) return;
    const parsed = parseChannelInput(raw);
    if (!parsed.kickSlug && !parsed.twitchSlug && !parsed.youtubeSlug && !parsed.displayName) return;
    setAddChannelInput(raw);
    setPendingAddChannel(channelLinkDraftFromParsed(parsed, raw));
  }, []);


  const toggleChannelSelection = useCallback((channelId: string) => {
    setSelectedChannelId((prev) => {
      if (prev === channelId) return null;
      return channelId;
    });
    setEditingChannelLink(null);
    setEditingSlug(null);
  }, []);

  const startEditChannelLinks = useCallback((channelId: string) => {
    const ch = savedChannels.find((c) => c.id === channelId);
    if (!ch) return;
    setEditingChannelLink({
      channelId,
      draft: {
        kickSlug: ch.kickSlug || '',
        twitchSlug: ch.twitchSlug || '',
        youtubeSlug: ch.youtubeSlug || '',
        kickEnabled: Boolean(ch.kickSlug),
        twitchEnabled: Boolean(ch.twitchSlug),
        youtubeEnabled: Boolean(ch.youtubeSlug),
        detectedFrom: null,
      },
    });
  }, [savedChannels]);

  const commitEditChannelLinks = useCallback(async () => {
    if (!editingChannelLink) return;
    const { channelId, draft } = editingChannelLink;
    const { kick, twitch, youtube } = channelLinkDraftSlugs(draft);
    if (!kick && !twitch && !youtube) return;
    const ch = savedChannels.find((c) => c.id === channelId);
    if (!ch) return;
    setEditingChannelLink(null);
    const slugChanged =
      kick.toLowerCase() !== (ch.kickSlug || '').toLowerCase() ||
      twitch.toLowerCase() !== (ch.twitchSlug || '').toLowerCase() ||
      youtube.toLowerCase() !== (ch.youtubeSlug || '').toLowerCase();
    if (!slugChanged) return;
    const cleared = {
      vodVideos: [] as ChannelVideo[],
      clipVideos: [] as ChannelVideo[],
      vodErrors: {} as Record<string, string>,
      clipErrors: {} as Record<string, string>,
      clipsFetched: false,
      streamsFetched: false,
      vodPlatformsFetched: {},
      clipPlatformsFetched: {},
    };
    const updated: SavedChannel = {
      ...ch,
      displayName: deriveChannelDisplayName(kick, twitch, youtube),
      kickSlug: kick,
      twitchSlug: twitch,
      youtubeSlug: youtube,
      ...cleared,
    };
    await forgetChannelAvatars([
      ch.kickSlug, ch.twitchSlug, ch.youtubeSlug, ch.displayName,
    ]);
    clearChannelRefreshFlight(channelId);
    updateChannel(channelId, updated);
    await refreshChannel(channelId, updated);
  }, [editingChannelLink, savedChannels, updateChannel, refreshChannel, forgetChannelAvatars]);

  const startEditPlatformSlug = useCallback((channelId: string, platform: 'Kick' | 'Twitch' | 'YouTube') => {
    const ch = savedChannels.find((c) => c.id === channelId);
    if (!ch) return;
    const slug = platform === 'Kick' ? ch.kickSlug : platform === 'Twitch' ? ch.twitchSlug : ch.youtubeSlug;
    editingSlugPrevRef.current = { slug, displayName: ch.displayName };
    setEditingSlug({ channelId, platform });
    setEditingSlugValue(slug);
  }, [savedChannels]);

  const commitEditPlatformSlug = useCallback(async () => {
    if (!editingSlug) return;
    const slug = editingSlugValue.trim();
    if (!slug) return;
    const ch = savedChannels.find((c) => c.id === editingSlug.channelId);
    if (!ch) return;

    const prevSlug = editingSlug.platform === 'Kick'
      ? ch.kickSlug
      : editingSlug.platform === 'Twitch'
        ? ch.twitchSlug
        : ch.youtubeSlug;
    const old = editingSlugPrevRef.current;
    editingSlugPrevRef.current = null;
    // The edit may outlive a background refresh: the ref, not the current
    // record, names the photo that must be evicted.
    const oldSlug = old?.slug || prevSlug;
    const oldDisplayName = old?.displayName || ch.displayName;
    const channelId = editingSlug.channelId;

    setEditingSlug(null);
    setEditingSlugValue('');

    if (slug === prevSlug && slug === oldSlug) return;

    const nextKick = editingSlug.platform === 'Kick' ? slug : ch.kickSlug;
    const nextTwitch = editingSlug.platform === 'Twitch' ? slug : ch.twitchSlug;
    const nextYoutube = editingSlug.platform === 'YouTube' ? slug : ch.youtubeSlug;
    const displayName = deriveChannelDisplayName(nextKick, nextTwitch, nextYoutube);
    const cleared = {
      vodVideos: [] as ChannelVideo[],
      clipVideos: [] as ChannelVideo[],
      vodErrors: {} as Record<string, string>,
      clipErrors: {} as Record<string, string>,
      clipsFetched: false,
      streamsFetched: false,
      vodPlatformsFetched: {},
      clipPlatformsFetched: {},
    };
    const slugPatch = {
      kickSlug: nextKick,
      twitchSlug: nextTwitch,
      youtubeSlug: nextYoutube,
      displayName,
      ...cleared,
    };
    const updated: SavedChannel = { ...ch, ...slugPatch };

    // Evict the old handle on both sides before the refresh captures the new
    // one; otherwise the replaced URL is served from the store/cache again.
    await forgetChannelAvatars(
      [oldSlug, oldDisplayName],
      editingSlug.platform.toLowerCase() as AvatarPlatform,
    );
    // The new handle keeps whatever row the refresh captures; only its
    // client cache is dropped, so a stale pre-edit entry cannot win.
    invalidateChannelAvatars([slug, displayName]);

    clearChannelRefreshFlight(channelId);
    updateChannel(channelId, slugPatch);
    await refreshChannel(channelId, updated);
  }, [editingSlug, editingSlugValue, savedChannels, updateChannel, refreshChannel, forgetChannelAvatars]);

  const handleExpandChannelList = useCallback(() => {
    const ch = selectedChannel;
    const markBeyond = (videos: ChannelVideo[], nextLimit: number, platform: 'Kick' | 'Twitch' | 'YouTube') => {
      const sorted = sortChannelVideosByMode(videos, clipsMode);
      const cutoff = Date.now() - CHANNEL_RECENT_DAYS * 86_400_000;
      const recent = sorted.filter((v) => {
        const ts = parseVideoTs(v.created_at);
        return ts === 0 || ts >= cutoff;
      });
      const recentPool = recent.length > 0 ? recent : sorted;
      if (nextLimit > recentPool.length && sorted.length > recentPool.length) {
        setChannelBeyondRecent((prev) => ({ ...prev, [platform]: true }));
      }
    };
    // Show-more must keep fetching when the reveal pierces the cached rows
    // AND the backend has deeper pages (has_more). Streams mode only has a
    // YouTube list; kick/twitch never fetch there.
    let needsFetch = false;
    if (effectiveKickEnabled && channelHasKick) {
      setKickVisibleLimit((n) => {
        const next = n + CHANNEL_EXPAND_STEP;
        markBeyond(kickChannelVideos, next, 'Kick');
        return next;
      });
      if (!streamsMode && channelShowMoreNeedsFetch(
        kickChannelVideos, kickVisibleLimit, platformHasMore('Kick'),
      )) needsFetch = true;
    }
    if (effectiveTwitchEnabled && channelHasTwitch) {
      setTwitchVisibleLimit((n) => {
        const next = n + CHANNEL_EXPAND_STEP;
        markBeyond(twitchChannelVideos, next, 'Twitch');
        return next;
      });
      if (!streamsMode && channelShowMoreNeedsFetch(
        twitchChannelVideos, twitchVisibleLimit, platformHasMore('Twitch'),
      )) needsFetch = true;
    }
    if (effectiveYoutubeEnabled && channelHasYoutube) {
      setYoutubeVisibleLimit((n) => {
        const next = n + CHANNEL_EXPAND_STEP;
        markBeyond(youtubeChannelVideos, next, 'YouTube');
        return next;
      });
      if (channelShowMoreNeedsFetch(
        youtubeChannelVideos, youtubeVisibleLimit, platformHasMore('YouTube'),
      )) needsFetch = true;
    }
    if (needsFetch && ch) {
      const current = clipsPayloadMode ? (ch.clipPage ?? 1)
        : streamsMode ? (ch.streamPage ?? 1)
        : (ch.vodPages ?? 1);
      const page = nextChannelPage(true, current) ?? 1;
      // One page fetch per click — the backend slices the merged list and
      // the per-platform merges append + dedupe by id.
      void refreshChannel(ch.id, undefined, undefined, {
        page,
        silent: true,
      });
    }
  }, [
    clipsMode,
    clipsPayloadMode,
    streamsMode,
    effectiveKickEnabled,
    effectiveTwitchEnabled,
    effectiveYoutubeEnabled,
    channelHasKick,
    channelHasTwitch,
    channelHasYoutube,
    kickChannelVideos,
    twitchChannelVideos,
    youtubeChannelVideos,
    kickVisibleLimit,
    twitchVisibleLimit,
    youtubeVisibleLimit,
    platformHasMore,
    selectedChannel,
    selectedChannelId,
    refreshChannel,
  ]);
  const removeChannel = useCallback((channelId: string) => {
    setSavedChannels((prev) => {
      const next = prev.filter((c) => c.id !== channelId);
      if (selectedChannelId === channelId) {
        setSelectedChannelId(next[0]?.id ?? null);
      }
      return next;
    });
  }, [selectedChannelId]);
  // live preview opens the same player as a VOD but registers the
  // already-resolved HLS playlist directly. No InnerTube/yt-dlp extraction —
  // live CDNs (usher.ttvnw.net, googlevideo manifests, etc.) are token-bound
  // and those extractors can't resolve them. Trim/download still work because
  // the session is a regular PreviewSession (kind=hls) proxied via the same
  // /api/preview/hls/{sid}/master.m3u8 endpoint.

  /**
   * Warm a live session WITHOUT taking the single prefetch slot.
   *
   * `prefetchLiveSession` below is a one-slot handoff to the popup: starting a
   * second pre-warm deletes the first session server-side, so it can only serve
   * ONE tile at a time. The strip has several tiles on screen and the user may
   * click any of them, so warming through that slot would cancel three of four
   * warms and then have the popup create a cold session for the tile it clicks.
   *
   * This path just asks the backend to create the session. `create_live_session`
   * dedupes on platform+master URL, so the popup's own POST lands on the same
   * session — already resolved, already pre-warmed — and returns in ~10 ms.
   */
  /** Register a warm create under its master URL so the click joins it.
   *
   *  The map is what turns "the strip warmed this tile" into "the click paid
   *  0 ms of create" instead of a second POST. It is bounded: an evicted entry
   *  is released server-side, because an unconsumed create holds a session
   *  slot until its TTL. */
  const rememberLivePrefetch = useCallback(
    (url: string, value: PreviewSessionResponse | Promise<PreviewSessionResponse | null>) => {
      const map = liveSessionPrefetchRef.current;
      const key = livePrefetchKey(url);
      map.delete(key);
      map.set(key, { value, at: Date.now() });
      while (map.size > LIVE_PREFETCH_CAP) {
        const oldest = map.entries().next().value as [string, LivePrefetchEntry];
        map.delete(oldest[0]);
        const release = (session: PreviewSessionResponse | null | undefined) => {
          if (session?.session_id) {
            void apiDelete(`/api/preview/session/${session.session_id}`).catch(() => {});
          }
        };
        if (oldest[1].value instanceof Promise) void (oldest[1].value as Promise<PreviewSessionResponse | null>).then(release).catch(() => {});
        else release(oldest[1].value);
      }
    },
    [],
  );

  const warmLiveTile = useCallback(async (entry: ChannelLiveStatus['live'][number], channel?: SavedChannel | null) => {
    if (!entry?.url) return;
    if (livePopupsRef.current.some((p) => p.entry.url === entry.url)) return;
    if (liveStripWarmInFlightRef.current.has(entry.url)) return;
    // Already warm AND still young: a resolved session sitting in the map is
    // exactly what the click wants, and re-creating it was measured on
    // 2026-11-23 as the same Usher URL posted twice from ONE page load. An
    // entry past its TTL is not warm — its upstream may have gone stale (measured:
    // readyState 0 for 16 s with no error on a click that consumed one) — so it
    // is dropped and re-created instead of being left for that click.
    const existing = liveSessionPrefetchRef.current.get(livePrefetchKey(entry.url));
    if (existing && !(existing.value instanceof Promise)) {
      if (livePrefetchUsable(existing)) return;
      liveSessionPrefetchRef.current.delete(livePrefetchKey(entry.url));
      void apiDelete(`/api/preview/session/${existing.value.session_id}`).catch(() => {});
    }
    liveStripWarmInFlightRef.current.add(entry.url);
    try {
      const body: { url: string; is_live: boolean; platform?: string; preview_url?: string; preview_height?: number; audio_url?: string; preview_ladder?: Array<{ height: number; url: string; width?: number; tbr?: number; muxed?: boolean }>; vod_url?: string } = { url: entry.url, is_live: true };
      if (entry.platform) body.platform = entry.platform;
      if (entry.preview_url) body.preview_url = entry.preview_url;
      if (entry.preview_height) body.preview_height = entry.preview_height;
      if (entry.audio_url) body.audio_url = entry.audio_url;
      if (entry.preview_ladder && entry.preview_ladder.length > 1) body.preview_ladder = entry.preview_ladder;
      // SAME body the popup builds, including the DVR archive hint: the click
      // consumes THIS session, so a warm without `vod_url` would open a player
      // whose replay rail has no archive to seek (the backend keys its session
      // on platform+url+vod_url, so anything less is a different session).
      const archive = liveArchiveContext(channel ?? null, entry.platform);
      const archiveHint = archive.vodUrl ?? archive.channelSlug;
      if (archiveHint) body.vod_url = archiveHint;
      // NOT abortable by the click's priority window: this create IS what the
      // click consumes. The window aborts background traffic to free sockets;
      // aborting the very create the click joins would make it pay again.
      const promise = apiPost<PreviewSessionResponse>('/api/preview/live', body).catch(
        () => null,
      );
      rememberLivePrefetch(entry.url, promise);
      const res = await promise;
      if (!res?.session_id && liveSessionPrefetchRef.current.get(livePrefetchKey(entry.url))?.value === promise) {
        liveSessionPrefetchRef.current.delete(livePrefetchKey(entry.url));
      }
    } finally {
      liveStripWarmInFlightRef.current.delete(entry.url);
    }
  }, [rememberLivePrefetch]);

  /** Pre-warm a live session on channel hover — the popup consumes it on mount. */
  const prefetchLiveSession = useCallback(async (entry: ChannelLiveStatus['live'][number]) => {
    if (!entry?.url) return;
    // A popup already playing this URL — the popup owns the POST/session, so a
    // hover pre-warm would just duplicate the request and the HLS consumer.
    if (livePopupsRef.current.some((p) => p.entry.url === entry.url)) return;
    // In-flight guard: a hover storm on one channel issues one POST, not N.
    if (livePrefetchInFlightRef.current === entry.url) return;
    livePrefetchInFlightRef.current = entry.url;
    try {
      const body: { url: string; is_live: boolean; platform?: string; preview_url?: string; preview_height?: number; audio_url?: string; preview_ladder?: Array<{ height: number; url: string; width?: number; tbr?: number; muxed?: boolean }> } = { url: entry.url, is_live: true };
      if (entry.platform) body.platform = entry.platform;
      if (entry.preview_url) body.preview_url = entry.preview_url;
      if (entry.preview_height) body.preview_height = entry.preview_height;
      if (entry.audio_url) body.audio_url = entry.audio_url;
      if (entry.preview_ladder && entry.preview_ladder.length > 1) body.preview_ladder = entry.preview_ladder;
      const promise = apiPost<PreviewSessionResponse>('/api/preview/live', body).catch(
        () => null,
      );
      rememberLivePrefetch(entry.url, promise);
      const res = await promise;
      if (!res?.session_id && liveSessionPrefetchRef.current.get(livePrefetchKey(entry.url))?.value === promise) {
        liveSessionPrefetchRef.current.delete(livePrefetchKey(entry.url));
      }
    } finally {
      if (livePrefetchInFlightRef.current === entry.url) livePrefetchInFlightRef.current = null;
    }
  }, [rememberLivePrefetch]);

  const openLivePreview = useCallback(async (entry: ChannelLiveStatus['live'][number], entries: ChannelLiveStatus['live'], channelName?: string, channel?: SavedChannel | null, opts?: { chatOnly?: boolean }): Promise<void> => {
    if (!entry?.url) return;
    // A live click opens the SAME socket race the VOD create does, and until now
    // only the VOD path claimed it: `createPreviewSessionWithRetry` calls
    // `beginPreviewPriorityWindow`, the live popup did not. Measured 2026-10-30
    // with the in-flight counter on the live arm: the first tile click of a
    // session measured 2 019-7 160 ms while the second tile (same tile, same
    // page weight, the boot warm chain already finished) measured 417-764 ms.
    // The boot wave holds browsers sockets for the first seconds; a popup that
    // wants POST /api/preview/live + master.m3u8 + one segment queues behind
    // them. The window aborts the background requests and caps the rest at one
    // socket until it closes on its own.
    beginPreviewPriorityWindow();
    // A watch click is what orders the strip (owner: order by what I click to
    // WATCH). The CHAT button is a different intent and logs nothing.
    if (!opts?.chatOnly) {
      noteLiveTileWatch(String(channel?.id ?? channelName ?? entry.url));
      setLiveClickTick((t) => t + 1);
    }
    const name = channelName || entry.platform || 'Live';
    // Dedupe by URL so duplicated platform rows don't feed the popup duplicate
    // fallback/platform entries (matches ChannelRow's badge dedupe).
    const deduped = dedupeLiveEntries(entries);
    const item: LivePopupItem = {
      id: ++livePopupIdRef.current,
      entry,
      entries: deduped.length > 0 ? deduped : [entry],
      channelName: name,
      channel: channel ?? null,
      chatOnly: Boolean(opts?.chatOnly),
    };
    // Dedupe by live URL: clicking a live that already has an open popup
    // FOCUSES the existing one instead of spawning a duplicate popup + a
    // second backend session (mirrors the explore-popup dedup, f189b99d).
    const res = appendLivePopup(livePopupsRef.current, item, MAX_LIVE_POPUPS, (p) => p.entry.url);
    if (res.existing) {
      // The tile thumbnail clicked while a CHAT-ONLY popup of the same stream
      // is open: arm that popup instead of leaving a chat window the owner
      // already asked to watch (owner order 2026-11-23). Same popup, chat
      // stays docked.
      if (!opts?.chatOnly && res.existing.chatOnly) {
        const armedItems = res.items.map((p) =>
          p.id === res.existing!.id ? { ...p, chatOnly: false } : p,
        );
        livePopupsRef.current = armedItems;
        setLivePopups(armedItems);
      }
      bringPopupToFront(String(res.existing.id));
      return;
    }
    if (res.blocked) {
      setLivePopupNotice(t('Max {n} live players at once — close one first.', { n: MAX_LIVE_POPUPS }));
      return;
    }
    livePopupsRef.current = res.items;
    bringPopupToFront(String(item.id));
    setLivePopups(res.items);
  }, [bringPopupToFront]);

  /** Record a live stream to disk — POST /api/download/live.
   *
   *  Added 2026-11-15 because the endpoint had ZERO callers while README line
   *  22 advertised "Record live streams": the feature existed only as an API.
   *  The job it returns is an ordinary download, so it appears in the queue
   *  with progress, pause, resume and cancel like any other.
   */
  const handleRecordLive = useCallback(async (entry: { url: string; title?: string; platform?: string; headers?: Record<string, string> }) => {
    // NO FOLDER PROMPT. The backend already resolves the configured download
    // folder (`utils.download_dir`, defaulting to ~/Downloads) and writes a
    // live recording under its `Live/` kind folder — the same place every other
    // VOD.RIP download goes. Owner order 2026-11-23: "o botao de record this
    // livestream to disk nao deveria pedir uma pasta promptada".
    const platform = entry.platform ?? detectUrlPlatform(entry.url) ?? 'Unknown';
    const pendingId = `pending_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
    setQueueDownloads((prev) => [...prev, {
      download_id: pendingId,
      url: entry.url,
      type: 'live',
      platform: String(platform),
      status: 'Starting...',
      progress: 0,
      output_file: '',
      error: null,
      started_at: new Date().toISOString(),
      title: entry.title ?? null,
      channel: null,
      thumbnail: null,
    }]);
    try {
      await apiPost<{ download_id: string }>('/api/download/live', {
        url: entry.url,
        platform: String(platform),
        title: entry.title ?? 'live',
        headers: entry.headers ?? {},
      });
    } catch (err: unknown) {
      setQueueDownloads((prev) => prev.filter((d) => d.download_id !== pendingId));
      setError(err instanceof Error ? err.message : t('Failed to start recording'));
      throw err;
    } finally {
      void refreshDownloads();
    }
  }, [refreshDownloads, t]);

  const closeLivePopup = useCallback((id: number) => {
    dropPopupZ(String(id));
    // A live popup can now hold a frame cell — release it or the cell stays
    // occupied by a window that no longer exists.
    unsnapFrameWindow(frameWindowKey('live', String(id)));
    livePopupsRef.current = livePopupsRef.current.filter((p) => p.id !== id);
    setLivePopups(livePopupsRef.current);
  }, [dropPopupZ, unsnapFrameWindow]);

  const removePlatformFromChannel = useCallback((channelId: string, platform: 'Kick' | 'Twitch' | 'YouTube') => {
    // The channel's platform set is changing, so any in-flight fetch was built
    // from the old slugs — drop its bookkeeping BEFORE the state update (a
    // setState updater must stay side-effect free).
    const removed = savedChannelsRef.current.find((c) => c.id === channelId);
    if (removed) {
      const slug = platform === 'Kick'
        ? removed.kickSlug
        : platform === 'Twitch' ? removed.twitchSlug : removed.youtubeSlug;
      void forgetChannelAvatars(
        [slug, removed.displayName],
        platform.toLowerCase() as AvatarPlatform,
      );
    }
    clearChannelRefreshFlight(channelId);
    setSavedChannels((prev) => {
      const ch = prev.find((c) => c.id === channelId);
      if (!ch) return prev;
      const nextKick = platform === 'Kick' ? '' : ch.kickSlug;
      const nextTwitch = platform === 'Twitch' ? '' : ch.twitchSlug;
      const nextYoutube = platform === 'YouTube' ? '' : ch.youtubeSlug;
      if (!nextKick.trim() && !nextTwitch.trim() && !nextYoutube.trim()) {
        const next = prev.filter((c) => c.id !== channelId);
        if (selectedChannelId === channelId) {
          setSelectedChannelId(next[0]?.id ?? null);
        }
        return next;
      }
      const stripPlatform = (v: ChannelVideo) => v.platform !== platform;
      const updated: SavedChannel = {
        ...ch,
        kickSlug: nextKick,
        twitchSlug: nextTwitch,
        youtubeSlug: nextYoutube,
        displayName: deriveChannelDisplayName(nextKick, nextTwitch, nextYoutube),
        vodVideos: (ch.vodVideos ?? []).filter(stripPlatform),
        clipVideos: (ch.clipVideos ?? []).filter(stripPlatform),
        vodErrors: Object.fromEntries(
          Object.entries(ch.vodErrors ?? {}).filter(([k]) => k !== platform),
        ),
        clipErrors: Object.fromEntries(
          Object.entries(ch.clipErrors ?? {}).filter(([k]) => k !== platform),
        ),
      };
      return prev.map((c) => (c.id === channelId ? updated : c));
    });
  }, [selectedChannelId, clearChannelRefreshFlight, forgetChannelAvatars]);

  // ── Load settings ──

  const hydrateSavedChannelsOnce = useCallback(async () => {
    if (channelsHydratedRef.current) return;
    channelsHydratedRef.current = true;
    try {
      const apiChannels = await apiGet<SavedChannel[]>('/api/settings/saved-channels');
      if (!Array.isArray(apiChannels) || apiChannels.length === 0) {
        const local = loadSavedChannels();
        if (local.length > 0) setSavedChannels(local);
        return;
      }
      // The API list carries DB-indexed channels merged into the server's
      // saved_channels. Local entries win — they hold cached VOD/clip rows
      // and the user's manual ordering — and indexed channels are appended.
      // Local-only channels the index does not know stay pinned.
      const local = loadSavedChannels();
      const byId = new Map(local.map((ch) => [ch.id, ch]));
      const merged: SavedChannel[] = [...local];
      for (const raw of apiChannels) {
        const ch = normalizeSavedChannel(raw);
        if (byId.has(ch.id)) continue;
        byId.set(ch.id, ch);
        merged.push(ch);
      }
      // Indexed rows sharing a platform slug with a local channel would
      // double-render one row — merge by identity instead.
      const deduped = dedupeSavedChannels(merged);
      setSavedChannels(deduped);
      if (deduped.some((ch) => !local.some((l) => l.id === ch.id))) {
        persistChannels(deduped);
      }
    } catch {
      // localStorage already seeded the list; a dead backend must not blank it.
    } finally {
      channelsPersistReadyRef.current = true;
    }
  }, []);

  // Only the channel/video pickers need the multi-megabyte channel list.
  // Boot settings carry everything else; this request never runs at boot.
  useEffect(() => {
    if (tab === 'channels' || archiveSearchOpen || previewSearchOpen) {
      void hydrateSavedChannelsOnce();
    }
  }, [tab, archiveSearchOpen, previewSearchOpen, hydrateSavedChannelsOnce]);

  // The settings/update backend contract (initial load, idle-deferred; save
  // round-trip; version + update probe) lives in the hook. It is called HERE —
  // where `loadSettings` used to be declared — so its two effects register at
  // the same point in the hook order they always had.
  const {
    settingsSaved,
    appVersion,
    updateInfo,
    updateChecking,
    updateApplying,
    updateMessage,
    handleCheckUpdate,
    handleApplyUpdate,
    handleSaveSettings,
  } = useSettingsSync({
    settings,
    setSettings,
    kickEnabled,
    twitchEnabled,
    youtubeEnabled,
    channelContentFilter,
    setKickEnabled,
    setTwitchEnabled,
    setYoutubeEnabled,
    setChannelContentFilter,
    previewPanelWidth,
    urlAsidePanelSize,
    mainPanelSize,
    restorePanelLayout,
    channelUiPersistReadyRef,
    panelLayoutPersistReadyRef,
    activeTab: tab,
    setError,
  });

  // ── Fill VOD from channel ──
  const selectVod = useCallback((
    vodUrl: string,
    badge?: ChannelPreviewBadge,
    hint?: FetchVideoInfoHint,
  ) => {
    // The user's click on a list VOD. openPreview() runs later from an effect
    // (autoOpenPreviewTick), so without this the main surface had NO gesture
    // origin at all and every preview_open reported click→open=unknown/-1 —
    // the metric could never include the click segment the law is about.
    notePreviewGesture();
    autoOpenPreviewPendingRef.current = vodUrl.trim();
    // The preview may wait this long for metadata before opening without it.
    autoOpenPreviewClickedAtRef.current = Date.now();
    setAutoOpenPreviewTick((t) => t + 1);
    // ...and the wait needs a CLOCK. The effect re-runs on dependency changes,
    // and a slow extract changes none of them until it lands, so the deadline
    // was only ever evaluated at the moment it was already too late.
    if (autoOpenPreviewDeadlineTimerRef.current != null) {
      window.clearTimeout(autoOpenPreviewDeadlineTimerRef.current);
    }
    autoOpenPreviewDeadlineTimerRef.current = window.setTimeout(() => {
      autoOpenPreviewDeadlineTimerRef.current = null;
      setAutoOpenPreviewTick((t) => t + 1);
    }, PREVIEW_OPEN_INFO_DEADLINE_MS);
    setUrl(vodUrl);
    setChannelVodPanelOpen(true);
    setPreviewChannelBadge(badge ?? null);
    void fetchVideoInfo(vodUrl, hint);
  }, [fetchVideoInfo]);

  /** History-row click → same flow as a channel-list pick (auto-opens the preview). */
  const handleOpenVodFromHistory = useCallback((vodUrl: string, hint?: FetchVideoInfoHint) => {
    selectVod(vodUrl, undefined, hint);
  }, [selectVod]);

  const carryExploreToUrl = useCallback((
    vod: ExplorePopupVod,
    timeSec = 0,
    trim?: { start: number; end: number } | null,
    chat?: ChatMarkers | null,
  ) => {
    selectVod(vod.url, {
      platform: vod.platform,
      platformListIndex: vod.platformListIndex,
      isClip: vod.isClip,
    }, {
      durationSec: vod.durationSec > 0 ? vod.durationSec : undefined,
      title: vod.title,
      thumbnailUrl: vod.thumbnailUrl ?? undefined,
      createdAt: vod.created_at ?? null,
      views: vod.views ?? null,
      videoId: vod.videoId,
      channel: vod.channel,
      skipNetwork: true,
    });
    // Same trim as main preview: selectVod's skipNetwork path resets the
    // preview trim to the full VOD (applyVideoInfoTrim), so apply the carried
    // In/Out afterwards — the main preview rail/timeline now matches the mini.
    if (trim && Number.isFinite(trim.start) && Number.isFinite(trim.end) && trim.end > trim.start) {
      const start = Math.max(0, trim.start);
      const end = Math.max(start + 1, trim.end);
      trimStartSecRef.current = start;
      trimEndSecRef.current = end;
      previewTrimStartRef.current = start;
      previewTrimEndRef.current = end;
      setTrimStartSec(start);
      setTrimEndSec(end);
      setPreviewTrimStart(start);
      setPreviewTrimEnd(end);
    }
    // Carry the mini preview's chat range so the next download writes the
    // same chat txt. Applied via effect (not here): switching the previewed
    // video clears chatStartSec/chatEndSec after commit, so a synchronous
    // write would be wiped.
    if (chat && (chat.start != null || chat.end != null)) {
      carriedChatMarkersRef.current = { start: chat.start, end: chat.end };
      setCarriedChatMarkersTick((t) => t + 1);
    }
    const seekTo = Number.isFinite(timeSec) ? Math.max(0, timeSec) : 0;
    if (seekTo > 0) {
      // Fallback for the not-ready case below: replay once the player is ready.
      handoffSeekSecRef.current = seekTo;
      window.setTimeout(() => {
        if (previewVideoReadyRef.current) handoffSeekSecRef.current = null;
        seekPreviewVideo(seekTo, true);
      }, 500);
    }
  }, [selectVod, seekPreviewVideo]);

  const currentIsClip = isClipUrl(url);

  const urlTrimStartMax = Math.max(0, trimEndSec - 1);
  const urlTrimEndMin = Math.min(vodDurationSec, trimStartSec + 1);

  // ── Size estimate ──
  const estTrimStart = previewOpen ? previewTrimStart : trimStartSec;
  const estTrimEnd = previewOpen ? previewTrimEnd : trimEndSec;
  const effectiveTrimSec = Math.max(0, estTrimEnd - estTrimStart);
  const fullDur = videoInfo?.duration ?? 0;
  const trimActive = fullDur > 0 && (estTrimStart > 0 || estTrimEnd < fullDur);
  const clipSec = trimActive
    ? effectiveTrimSec
    : currentIsClip && fullDur > 0
      ? Math.max(1, Math.floor(fullDur))
      : effectiveTrimSec;

  const activePlatform = detectVideoPlatform(videoInfo, url);
  const layoutPlatform = useMemo(() => {
    const fromBadge = platformStyleKey(previewChannelBadge?.platform);
    if (fromBadge) return fromBadge;
    return urlPlatform || platformStyleKey(activePlatform ?? '') || null;
  }, [previewChannelBadge, urlPlatform, activePlatform]);
  const urlActionPlatform = layoutPlatform;

  /**
   * Native archive video id for the current main-preview entry, when known.
   * Prefer the /api/info id (native); fall back to parsing the URL only when
   * unambiguous. Null → hide the SEARCH THIS VIDEO button.
   */
  const previewArchiveVideoId = useMemo(() => {
    if (isNativeArchiveVideoId(videoInfo?.id)) return videoInfo.id;
    return archiveVideoIdFromUrl(url);
  }, [videoInfo?.id, url]);

  // Markers belong to the previewed video's chat: switching the previewed
  // video clears the pair so a stale range can't ride onto another video's
  // download (the panel also lifts its own clear on video switch).
  useEffect(() => {
    setChatStartSec(null);
    setChatEndSec(null);
  }, [previewArchiveVideoId, activePlatform]);

  // Apply the explore popup's carried chat range AFTER the video-switch clear
  // above — effects run in declaration order for the same commit, so a handoff
  // that loads a new video clears first, then this re-applies the carried
  // range; the tick covers same-video handoffs where the clear never fires.
  useEffect(() => {
    const markers = carriedChatMarkersRef.current;
    if (!markers) return;
    carriedChatMarkersRef.current = null;
    handleChatMarkersChange(markers);
  }, [carriedChatMarkersTick, handleChatMarkersChange]);

  /** Stable scope object for the preview-search popup. App rebuilds this
   *  inline on every render (preview time sync re-renders constantly); the
   *  popup's search effect depends on the scope CONTENT, but a raw literal
   *  would still churn the whole popup subtree each tick. Memoize on the
   *  primitive values so the prop identity is stable. */
  const previewSearchScope = useMemo(
    () => (previewArchiveVideoId ? { videoId: previewArchiveVideoId, title: videoInfo?.title ?? '' } : undefined),
    [previewArchiveVideoId, videoInfo?.title],
  );

  // Live content on the start view, BEFORE the Channels tab is opened.
  //
  // Owner requirement: live streams must already be visible when the app comes
  // up. The batch poll above already lands the statuses on mount (it is not
  // gated on the tab), so this is only a projection of state the app already
  // holds - no request, no timer, no extra platform traffic. One card per
  // channel, first live entry, deduped exactly like the grid's badge.
  const liveNowChannels = useMemo<LiveNowChannel[]>(() => {
    // Driven by the live-status map, NOT by the saved-channel fetch: the strip
    // is the first thing on screen, and savedChannels now arrives only when a
    // channel/video picker is opened. The batch endpoint carries each
    // channel's `name`, so this renders from the 20 KB response alone;
    // savedChannels only upgrades the display name when it lands.
    const names = new Map<string, string>();
    for (const channel of savedChannels) names.set(String(channel.id), channel.displayName);
    const out: LiveNowChannel[] = [];
    for (const [channelId, status] of Object.entries(channelLiveStatuses)) {
      if (!status?.live?.length) continue;
      const live = dedupeLiveEntries(status.live).filter((e) => e.is_live === true);
      if (!live.length) continue;
      out.push({
        channelId,
        channelName: names.get(String(channelId)) || status.name || channelId,
        entries: live,
      });
    }
    return sortByLiveClicks(out, (c) => c.channelId);
  }, [savedChannels, channelLiveStatuses, liveClickTick]);

  // WARM THE STRIP AT RENDER, NOT ON HOVER (2026-10-30).
  //
  // The owner's requirement is that a livestream preview plays in under 3 s from
  // the FIRST click, and the measurement says the first click is the expensive
  // one: `live#1` on a tile nobody hovered ran 814-3 450 ms on a warm process,
  // while `live:hover` (350 ms of pointer over the tile, which fires
  // `warmLiveTile`) ran 223-522 ms. The difference is not the click - it is that
  // the hover created the session before it.
  //
  // THREE NOW, THE REST IN A CHAIN. Measured 2026-10-30 on a cold process:
  // eleven creates at once produced a storm through the executor that also
  // serves the click, and six at 400 ms still lost the race (`live#1`
  // 5 070-7 072 ms after a reload) because the strip paints before 400 ms. Three
  // concurrent creates is what a cold process absorbs without the click's own
  // fetches queueing behind them; the remaining tiles follow one at a time so a
  // tile further down the strip still gets its session, never racing a near one.
  //
  // BOUNDED TO THE FIRST SIX. A strip can carry eleven live tiles, and the last
  // ones are not what a person clicks first - warming them would only spend the
  // cold budget the first three need.
  //
  // THE CHAIN SURVIVES THE POLL, and that is not a detail. The live-status poll
  // runs every second and its batch apply (`useChannelLiveStatus`) returns a
  // fresh object, so `liveNowChannels` changes IDENTITY once a second even when
  // the tile list is identical. Restarting (or cleaning up) this effect on every
  // killed the chain before it reached its first rest tile: the 800 ms timer was
  // cleared at the next second's tick, every tick, through the whole cold window
  // - so entries 4-6 were never warmed and each tick also leaked a promise that
  // could never settle. The chain is keyed on the URLs themselves instead.
  useEffect(() => {
    // No strip, no tiles to warm: with the plugin off this chain would create
    // six backend live sessions nobody can click (each one holds a session
    // until its TTL). Same gate as the render below.
    const entries =
      tab !== 'url' || !livePreviewPluginOn
        ? []
        : liveNowChannels.flatMap((c) => {
            const saved = savedChannels.find((s) => String(s.id) === c.channelId) ?? null;
            return (c.entries as unknown as ChannelLiveStatus['live'])
              .filter((e) => e?.url)
              .map((e) => ({ entry: e, channel: saved }));
          });
    if (!entries.length) return;
    // ONE shared budget bounds the sum of every warmer; within it, the strip
    // spends on the tiles a person actually clicks first. THREE, not ten:
    // measured 2026-11-23 on the built UI, a 10-tile wave re-created signed
    // Usher URLs (token rotation changes the URL, so the chain restarts) and
    // cost 24 creates for 14 tiles, while the first-click budget buys nothing
    // past the third tile. The click now CONSUMES the warm it lands on, so the
    // warm's only job is to be there for the first click.
    const budget = Math.min(3, WARM_SESSION_BUDGET);
    // Only the HEAD of click order is ever warmed. Letting the selector walk
    // past warm tiles made the chain chase the whole strip: each round warmed
    // tiles 4-6, eviction (cap 6) made tiles 1-3 cold again, and the chain
    // restarted — measured 2026-11-23 on the built UI as 16 creates in 90 s
    // idle and 10 creates during one click. The head window is fixed; once its
    // tiles are warm (or in flight) the chain is done until the page reloads.
    const head = entries.slice(0, budget);
    const budgeted = selectWarmTargets(
      head.map((e): WarmCandidate => ({ key: livePrefetchKey(e.entry.url), live: true })),
      // Presence means warm OR in flight — either way another create would
      // duplicate it. Same canonical key as `rememberLivePrefetch`.
      (key) => liveSessionPrefetchRef.current.has(key),
      budget,
    );
    const allowed = new Set(budgeted);
    const warmEntries = head.filter((e) => allowed.has(livePrefetchKey(e.entry.url)));
    if (!warmEntries.length) return;
    // The chain key is the CANONICAL identity list: a poll that rotates the
    // signed token must not restart the chain (measured 2026-11-23: 50 creates
    // in 90 s idle when it did).
    const key = warmEntries.map((e) => livePrefetchKey(e.entry.url)).join('|');
    if (liveStripWarmChainRef.current?.key === key) return; // same tiles: keep the chain
    if (liveStripWarmChainRef.current) liveStripWarmChainRef.current.cancelled = true;
    const token = { key, cancelled: false };
    liveStripWarmChainRef.current = token;
    const sleep = (ms: number) =>
      new Promise<void>((resolve) => {
        window.setTimeout(resolve, ms);
      });
    void (async () => {
      // NOT ON THE PAINT TICK. `src/liveAtStart.test.tsx` pins the measurement
      // that created a create on the same tick as the strip's own live-status
      // fetch: the startup arm went 235 -> 3 574 ms.
      //
      // AND NOT IN FRONT OF THE FIRST CLICK. A fixed 250 ms put three tile
      // creates on the wire exactly when the gate (and a person) clicks, and on
      // a loaded box those three compete with the click's own resolve. An idle
      // callback yields the main thread to whatever the user is doing and still
      // lands well before a human click; the 1 200 ms cap keeps the strip warm
      // when the page never goes idle (measured 2026-10-31: the warm is what
      // makes a strip click 300-600 ms instead of 1.5 s).
      await new Promise<void>((resolve) => {
        const idle = (window as unknown as { requestIdleCallback?: (cb: () => void, o?: { timeout: number }) => void }).requestIdleCallback;
        if (typeof idle === 'function') idle(() => resolve(), { timeout: 1200 });
        else window.setTimeout(resolve, 600);
      });
      if (token.cancelled) return;
      const first = warmEntries.slice(0, 3);
      await Promise.all(first.map((e) => warmLiveTile(e.entry, e.channel)));
      const rest = warmEntries.slice(3);
      for (const e of rest) {
        if (token.cancelled) return;
        await sleep(300);
        if (token.cancelled) return;
        await warmLiveTile(e.entry, e.channel);
      }
    })();
  }, [liveNowChannels, tab, warmLiveTile, livePreviewPluginOn, savedChannels]);

  // The chain outlives individual renders, so its stop signal is the unmount.
  useEffect(
    () => () => {
      if (liveStripWarmChainRef.current) liveStripWarmChainRef.current.cancelled = true;
    },
    [],
  );


  // Warm the strip's first tile the moment it paints.
  //
  // A live first frame is a three-hop upstream chain (master -> media playlist
  // -> first fragment) and every hop is its own Kick/Twitch fetch, measured
  // 2026-10-27 at 500-1150 ms each: ~1.5 s when the CDN is healthy, 3 s+ when
  // it is loaded. A click cannot shorten the chain, so it starts here instead —
  // the same pre-warm the Channels grid rows already fire on hover. The POST
  // itself returns in ~11 ms (create is off the critical path by design), so
  // this cannot slow the strip: the strip has already painted by the time this
  // runs.
  // NOTE: the start view deliberately does NOT pre-warm its tiles.
  //
  // The idea is sound in isolation — a live first frame is a three-hop upstream
  // chain (master -> media playlist -> first fragment), each hop its own
  // Kick/Twitch fetch measured at 500-1,150 ms on 2026-10-27, so ~1.5 s on a
  // healthy CDN, and the paint-to-click gap is 0.6-1.2 s. It was implemented,
  // built, and measured, and it was REMOVED because the measurement said so:
  //
  //   * warming every tile (limit 4-5): ~35 upstream GETs fired within 300 ms of
  //     paint. live#1 went 3084 -> 26808 ms and then NO MEDIA within 30 s while
  //     the vod arm stayed at 332-644 ms — the click's own fetches queued behind
  //     the warms. 0 of 6 runs green (`tmp/verify-batch-builtui-130213.log`).
  //   * warming exactly one tile, once per load (a latch, because the status poll
  //     re-fires the effect): 4 of 6 green with live#1 at 176-415 ms, then two
  //     runs at 23750/8124 ms with the vod arm still at 525 ms
  //     (`tmp/verify-batch-onewarm-131257.log`). One extra warm is enough to tip
  //     this box's live path over when its own background lanes are busy.
  //
  // Without any strip pre-warm the same build measured 16 consecutive green runs
  // (live#1 176-448 ms) purely on the backend fixes.
  //
  // RE-TESTED 2026-10-27 14:40, one latched warm for ONE tile, because the reason
  // the one-tile variant failed is gone: its two bad runs were 23750/8124 ms, the
  // signature of the 10 s player abort on a stuck single-flight leader, and that
  // leader is now bounded to 250 ms (`LIVE_UPSTREAM_JOIN_WAIT_SEC`). Measured
  // through the page (`tmp/probe-chunk.mjs`, first tile, fresh context per rep, so
  // every rep is a COLD first click):
  //
  // RE-TESTED 2026-10-27 14:41 and REMOVED AGAIN, with the 10 s join stall already
  // fixed, so the earlier excuse no longer applies. One latched warm for ONE tile,
  // measured through the page (`tmp/probe-chunk.mjs`, first tile, fresh context per
  // rep = a COLD first click every time):
  //
  //   no paint warm   1706 1641 2170 4044 4161  and  217 496 117 338 321 303 152 291
  //   one tile warmed 4715 2435 4001 8745 2991 729 15836 2697
  //
  // The warm does not start the chain early enough to pay for itself: the click
  // follows the paint by ~0.3 s in automation, and a second live session created
  // then competes with the click's own create for the same executors and platform
  // gates. The variance it adds is larger than the hop it removes.
  const channelsSplitActive = channelVodPanelOpen && !previewOpen;
  const showUrlInSidebar = channelsSplitActive;
  const showUrlInPreviewMiddle = previewOpen;
  const urlPanelAside = showUrlInSidebar || showUrlInPreviewMiddle;
  const splitLayout = urlPanelAside;
  const triplePanelLayout = previewOpen && urlPanelAside;
  const showUrlInMainCard = tab === 'url' && !urlPanelAside;
  const urlMainCompact = showUrlInMainCard && Boolean(videoInfo);
  const mainCardHeaderCompact = triplePanelLayout || urlMainCompact;
  // Plugin-gated nav: a plugin that is off removes its tab entirely, so a
  // surface the user switched off never shows a dead button.
  //
  // THE URL TAB COMES BACK (owner report 2026-11-23: "a tab url some e nao
  // volta"). It used to be latched off by a `urlTabBarHidden` flag the moment a
  // VOD was opened from a channel list, and only a page refresh cleared it. It
  // now follows the SURFACE instead: hidden while the preview/VOD panel it
  // opened is engaged, back the moment that closes.
  const visibleTabs: Tab[] = useMemo(
    () => tabsForPlugins<Tab>(
      urlPanelAside
        ? ['channels', 'queue', 'settings']
        : ['url', 'channels', 'queue', 'settings'],
    ),
    [urlPanelAside, channelsPluginOn],
  );

  // The URL tab comes BACK when the preview/VOD panel it was hidden behind
  // closes (owner, 2026-11-23: "a tab url some e nao volta"): the tab item
  // reappears AND the URL section is selected again, not just clickable.
  const urlTabRestoreRef = useRef(false);
  useEffect(() => {
    if (urlPanelAside && tab === 'url') {
      urlTabRestoreRef.current = true;
      setTab('channels');
    } else if (!urlPanelAside && urlTabRestoreRef.current) {
      urlTabRestoreRef.current = false;
      setTab('url');
    }
  }, [urlPanelAside, tab]);

  // A tab whose plugin was switched off while it was selected must not stay
  // selected — fall back to the first tab still on screen.
  useEffect(() => {
    if (!visibleTabs.includes(tab)) setTab(visibleTabs[0] ?? 'settings');
  }, [visibleTabs, tab]);

  const urlFetched = Boolean(videoInfo);
  const extractBtnHoverClass = urlPanelAside && !previewOpen
    ? actionBtnHover(null)
    : actionBtnHover(urlActionPlatform);

  const videoInfoThumbSrc = useMemo(() => {
    const fromInfo = resolveVideoThumbnail(videoInfo?.thumbnail, 48, 36);
    if (fromInfo) return fromInfo;
    const cached = findCachedVideoThumbnail(url, savedChannels);
    return resolveVideoThumbnail(cached, 48, 36);
  }, [videoInfo?.thumbnail, url, savedChannels]);

  const previewPosterSrc = useMemo(() => {
    const fromInfo = resolveVideoThumbnail(videoInfo?.thumbnail, 640, 360);
    if (fromInfo) return fromInfo;
    const cached = findCachedVideoThumbnail(url, savedChannels);
    return resolveVideoThumbnail(cached, 640, 360);
  }, [videoInfo?.thumbnail, url, savedChannels]);

  useEffect(() => {
    setVideoInfoThumbFailed(false);
  }, [videoInfoThumbSrc]);

  /** URL-box input: drop the stale preview badge and warm the resolve so the
   *  click does not pay the whole serial extract. */
  const handleUrlInputChange = useCallback((v: string) => {
    setUrl(v);
    setPreviewChannelBadge(null);
    const trimmed = v.trim();
    // debounce warm calls so a paste/typing doesn't fire on every keystroke.
    if (urlWarmTimerRef.current != null) {
      window.clearTimeout(urlWarmTimerRef.current);
      urlWarmTimerRef.current = null;
    }
    if (detectUrlPlatform(trimmed) === 'youtube' && !isClipUrl(trimmed) && trimmed.length >= 12) {
      urlWarmTimerRef.current = window.setTimeout(() => {
        urlWarmTimerRef.current = null;
        warmYoutubePreview(trimmed);
        // also queue a full-VOD mux so first preview open is instant.
        warmYoutubePreviewFull(trimmed, 1500);
      }, 300);
    } else if (trimmed.length >= 12) {
      // Twitch/Kick VOD: the click used to pay the whole serial
      // GQL -> Usher chain (measured 2026-10-31: gql_ms=3203 on a
      // pasted VOD at 98% CPU) because nothing warmed it - the row
      // warm only fires for channel rows. Start it at the PASTE with
      // no delay; the click then joins the same resolve (single
      // flight on the server) instead of paying a second one.
      //
      // A PASTED CLIP goes to its own warm: `warmTwitchVodPreview` refuses clips
      // by design, so before 2026-11-12 a pasted clip warmed NOTHING and the
      // paste-then-click path paid the 3.3 s resolve (the gate's clip arm: 4 852
      // ms to playing). Same 90 s backend coalescer, same single flight.
      if (isClipUrl(trimmed)) warmClipPreview(trimmed, 0);
      else warmTwitchVodPreview(trimmed, 0);
    }
  }, []);

  /** Quality pick: the touched marker parks the auto-chosen ladder value. */
  const handleUrlQualityChange = useCallback((next: string) => {
    setQuality(next);
    qualityUserTouchedUrlRef.current = url.trim();
  }, [url]);

  /** Trim-slider drag protocol shared by the URL tab's two range inputs:
   *  `down` arms the pin refs, `move` tracks the cursor, `input` commits the
   *  slider value and `up` finishes. Pointer capture stays with the element. */
  const handleUrlTrimPointer = useCallback((
    kind: TrimPointerKind,
    which: TrimEndpoint,
    detail: TrimPointerDetail,
  ) => {
    if (kind === 'down') {
      markUrlTrimEndpoint(which);
      trimDragActiveRef.current = true;
      urlTrimDragPinRef.current = {
        which,
        fixedStart: trimStartSecRef.current,
        fixedEnd: trimEndSecRef.current,
      };
      trimDragOriginRef.current = (which === 'in' ? trimStartSecRef : trimEndSecRef).current;
      if (detail.client) urlTrimPointerRef.current = { ...detail.client };
      if (previewFsHideTimerRef.current) window.clearTimeout(previewFsHideTimerRef.current);
      setPreviewFsControlsVisible(true);
      return;
    }
    if (kind === 'move') {
      if (detail.client) urlTrimPointerRef.current = { ...detail.client };
      return;
    }
    if (kind === 'input') {
      handleUrlTrimSlider(which, detail.value ?? 0, urlTrimPointerRef.current);
      return;
    }
    finishUrlTrimDrag();
  }, [markUrlTrimEndpoint, handleUrlTrimSlider, finishUrlTrimDrag]);

  // Rendered twice: the URL tab in the main card and the URL aside panel.
  // Owner, 2026-11-24 (red box drawn over the empty band under the URL form):
  // *"deveria ficar nessa caixa as lives, nao ali embaixo"*. The strip is now a
  // footer of the SAME card: below the paste box and the extract button, in the
  // space that used to be empty, with its own scrollbar so it can never cover
  // the input (the earlier defect: "elas tao por cima da div/textbox").
  const urlLiveStrip = livePreviewPluginOn && liveNowChannels.length > 0 ? (
    <LiveNowStrip
      channels={liveNowChannels}
      onHover={(channel, entry) => {
        void warmLiveTile(
          entry as unknown as ChannelLiveStatus['live'][number],
          savedChannels.find((c) => c.id === channel.channelId) ?? null,
        );
      }}
      onOpenChat={(channel, entry) => {
        // Chat only: no playback, no session (owner order 2026-11-23).
        const saved = savedChannels.find((c) => c.id === channel.channelId) ?? null;
        void openLivePreview(
          entry as unknown as ChannelLiveStatus['live'][number],
          channel.entries as unknown as ChannelLiveStatus['live'],
          channel.channelName,
          saved,
          { chatOnly: true },
        );
      }}
      onOpen={(channel, entry) => {
        const saved = savedChannels.find((c) => c.id === channel.channelId) ?? null;
        // `entry` IS a ChannelLiveStatus['live'][number] at runtime - it comes
        // straight out of that response and is only narrowed by the strip's
        // presentational type (which declares the fields it paints). The popup
        // needs the full record (headers/type) to build its session request
        // without a second resolve, so the width is restored here.
        void openLivePreview(
          entry as unknown as ChannelLiveStatus['live'][number],
          channel.entries as unknown as ChannelLiveStatus['live'],
          channel.channelName,
          saved,
        );
      }}
    />
  ) : null;

  const urlTabPanel = (
    <UrlTabPanel
      url={url}
      urlFetched={urlFetched}
      extractBtnHoverClass={extractBtnHoverClass}
      loading={loading}
      urlInfoDeadlinePassed={urlInfoDeadlinePassed}
      previewOpen={previewOpen}
      previewVideoLoading={previewVideoLoading}
      videoInfo={videoInfo}
      videoInfoThumbSrc={videoInfoThumbFailed ? null : videoInfoThumbSrc}
      quality={quality}
      downloadAsAudio={downloadAsAudio}
      currentIsClip={currentIsClip}
      activePlatform={activePlatform}
      clipSec={clipSec}
      fullDur={fullDur}
      pendingAddChannel={pendingAddChannel}
      channelLinkDuplicate={channelLinkDuplicate}
      trimStartSec={trimStartSec}
      trimEndSec={trimEndSec}
      vodDurationSec={vodDurationSec}
      urlTrimStartMax={urlTrimStartMax}
      urlTrimEndMin={urlTrimEndMin}
      lastUrlTrimEndpoint={lastUrlTrimEndpoint}
      onUrlChange={handleUrlInputChange}
      onClearUrl={() => setUrl('')}
      onExtract={handleGetInfo}
      onOpenPreview={() => void openPreview()}
      onThumbError={() => setVideoInfoThumbFailed(true)}
      footer={urlLiveStrip}
      onQualityChange={handleUrlQualityChange}
      onDownloadAsAudioChange={setDownloadAsAudio}
      onPendingAddChannelChange={setPendingAddChannel}
      onConfirmChannelLink={() => void commitChannelLink()}
      onCancelChannelLink={() => setPendingAddChannel(null)}
      onAdjustClipDuration={adjustUrlClipDuration}
      onTrimStartChange={(sec) => handleUrlTrimSlider('in', sec)}
      onTrimEndChange={(sec) => handleUrlTrimSlider('out', sec)}
      onTrimPointer={handleUrlTrimPointer}
    />
  );

  const urlAsideActionBar = videoInfo ? (
    <div className={`${urlPanelAside ? 'flex-1' : 'shrink-0'} min-h-[6.5rem] flex flex-col gap-2 shrink-0 pt-2 border-t border-zinc-800 overflow-hidden`}>
      <button
        type="button"
        onClick={() => {
          const trimmed = url.trim();
          if (trimmed) window.open(trimmed, '_blank', 'noopener,noreferrer');
        }}
        disabled={!url.trim()}
        className={`flex-1 min-h-0 ${platformWatchPreviewBtn(urlActionPlatform, false)} disabled:opacity-40`}
      >
        <ExternalLink size={12} className="shrink-0" />
        {t('Open URL')}
      </button>
      <button
        type="button"
        onMouseEnter={() => {
          const trimmed = url.trim();
          if (detectUrlPlatform(trimmed) === 'youtube' && !isClipUrl(trimmed)) {
            warmYoutubePreview(trimmed);
          }
        }}
        onClick={() => {
          if (previewOpen) {
            void resetPreview();
          } else {
            void openPreview();
          }
        }}
        disabled={
          previewOpen
            ? false
            // Past the metadata deadline the ONLY thing that may hold the button
            // is a preview already in flight (§86).
            : urlInfoDeadlinePassed
              ? previewVideoLoading
              : (previewVideoLoading
                || loading
                || vodDurationSec <= 0
                || trimEndSec <= trimStartSec
                || (url.trim() !== '' && videoInfoUrl !== url.trim()))
        }
        className={`flex-1 min-h-0 ${platformWatchPreviewBtn(urlActionPlatform, previewOpen)} disabled:opacity-40`}
      >
        {previewVideoLoading ? (
          <Loader2 size={12} className="animate-spin shrink-0" />
        ) : previewOpen ? (
          <X size={12} className="shrink-0" />
        ) : (
          <Play size={12} fill="currentColor" className="shrink-0" />
        )}
        {previewOpen ? t('Close preview') : t('Watch preview')}
      </button>
      <button
        onClick={promptStartDownload}
        disabled={loading || !videoInfo}
        className={`flex-1 min-h-0 ${platformVodPanelBtn(urlActionPlatform)}`}
      >
        <Download size={16} strokeWidth={3} />
        <span className="inline-flex items-center">
          <span className="tracking-widest">{currentIsClip ? t('Clip rip it') : t('VOD rip it')}</span>
          <span className="rip-btn-bang" aria-hidden="true">!</span>
        </span>
      </button>
    </div>
  ) : null;

  /** `<video>` play: a suppressed start (see previewSuppressPlayRef) is
   *  re-paused instead of flipping the transport. */
  const handlePreviewVideoPlay = useCallback(() => {
    if (previewSuppressPlayRef.current) {
      previewVideoRef.current?.pause();
      return;
    }
    setPreviewPlaying(true);
  }, []);

  const handlePreviewVideoPause = useCallback(() => setPreviewPlaying(false), []);

  /** YouTube embed onLoad: mark the session ready, wire the message bridge,
   *  and hand the iframe the current volume. */
  const handlePreviewYoutubeFrameLoad = useCallback(() => {
    previewStartTimeoutRef.current?.markReady();
    setPreviewVideoReady(true);
    setPreviewVideoLoading(false);
    youtubeIframeListen(previewYoutubeIframeRef.current);
    postYoutubePreviewCommand('setVolume', [Math.round(previewVolumeRef.current * 100)]);
  }, [postYoutubePreviewCommand]);

  /** Fullscreen chrome idle: hide the controls once the pointer has left. */
  const previewStageIdle = useCallback(() => {
    if (trimDragActiveRef.current) return;
    if (previewFsHideTimerRef.current) window.clearTimeout(previewFsHideTimerRef.current);
    previewFsHideTimerRef.current = window.setTimeout(() => {
      if (!trimDragActiveRef.current) {
        setPreviewFsControlsVisible(false);
      }
    }, PREVIEW_FS_CONTROLS_HIDE_MS);
  }, []);

  /** ● LIVE: snap the live window back to the real edge. */
  const seekPreviewLiveEdge = useCallback(() => {
    const hls = previewHlsRef.current;
    if (!hls?.media) return;
    // Belt-and-suspenders: verify the Hls instance is in live mode
    if (hls.levels[0]?.details?.live !== true) return;
    // Real HLS.js members the bundled typings do not declare.
    const live = hls as unknown as { seekToLiveEdge?: () => void; liveEdgePosition?: number };
    if (typeof live.seekToLiveEdge === 'function') {
      live.seekToLiveEdge();
      return;
    }
    // Fallback for older HLS.js — prefer liveEdgePosition, else compute
    if (!live.liveEdgePosition && !isFinite(hls.media.duration)) return;
    const syncDur = hls.config.liveSyncDuration ?? 3;
    const pos = live.liveEdgePosition ?? hls.media.duration - syncDur;
    if (pos > 0 && isFinite(pos)) hls.media.currentTime = pos;
  }, []);

  const previewTrimView: TrimViewWindow = useMemo(
    () => zoomWindowFromView(previewTrimZoom, previewTrimAnchorFrac, vodDurationSec),
    [previewTrimZoom, previewTrimAnchorFrac, vodDurationSec],
  );

  // Wheel-to-zoom on the trim rail. React's synthetic onWheel is passive at the
  // root, so preventDefault would not stop page scroll — attach a native
  // non-passive listener instead (only while the rail is on screen).
  useEffect(() => {
    const rail = previewNeedleRailRef.current;
    if (!rail || !previewOpen || vodDurationSec <= 0) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      bumpPreviewFsControls();
      const rect = rail.getBoundingClientRect();
      if (rect.width <= 0) return;
      const cursorFrac = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      const factor = e.deltaY < 0 ? TRIM_ZOOM_STEP : 1 / TRIM_ZOOM_STEP;
      const next = zoomTrimViewAround(previewTrimView, cursorFrac, factor, vodDurationSec);
      setPreviewTrimZoom(next.zoom);
      setPreviewTrimAnchorFrac(next.anchorFrac);
    };
    rail.addEventListener('wheel', onWheel, { passive: false });
    return () => rail.removeEventListener('wheel', onWheel);
  }, [previewOpen, vodDurationSec, previewTrimView, bumpPreviewFsControls]);

  useEffect(() => {
    const silence = () => {
      const video = previewVideoRef.current;
      if (!video || video.muted) return;
      video.muted = true;
      // React owns `muted` through `previewAudible`/`previewMuted`; without this
      // the next commit would write `muted={false}` straight back.
      setPreviewAudible(false);
    };
    previewSilenceRef.current = silence;
    return registerPreviewPlayback(silence);
  }, []);

  const showClipOpenNotice = useCallback((kind: 'error' | 'ok', text: string) => {
    if (clipOpenNoticeTimerRef.current) window.clearTimeout(clipOpenNoticeTimerRef.current);
    setClipOpenNotice({ kind, text });
    clipOpenNoticeTimerRef.current = window.setTimeout(() => setClipOpenNotice(null), 4000);
  }, []);

  /**
   * VOD: open the Twitch clip mini-preview at the playhead (120s window, user
   * trims there and creates the clip). Live: open the editor directly — no
   * VOD timeline to select from.
   */
  const openPreviewTwitchClip = useCallback(async () => {
    const login = (videoInfo?.channel || '').trim();
    if (!login) {
      showClipOpenNotice('error', t('Extract VOD info first (need the channel login)'));
      return;
    }
    if (isClipUrl(url.trim())) {
      showClipOpenNotice('error', t('A clip can\u2019t be clipped'));
      return;
    }
    const vodId = archiveVideoIdFromUrl(url) ?? undefined;
    if (!vodId) {
      showClipOpenNotice('error', t('Not a Twitch VOD URL'));
      return;
    }
    // This preview stops (the user is leaving it for the clip editor); the other
    // previews keep playing and the clip popup claims the sound when it mounts.
    try { previewVideoRef.current?.pause(); } catch { /* ignore */ }
    setTwitchClipPopup({
      url: url.trim(),
      broadcasterLogin: login,
      vodId,
      playheadSec: getPreviewTime(),
      vodDurationSec,
      anchorRange: previewTrimEnd > previewTrimStart
        ? { start: previewTrimStart, end: previewTrimEnd }
        : undefined,
      reuseSession: previewSessionIdRef.current
        ? { sessionId: previewSessionIdRef.current, trimTimeline: previewTrimTimelineRef.current }
        : null,
    });
    // Spawn on top of whatever is open (search panel included) via the
    // shared ladder — a fixed offset would eventually lose to the
    // monotonic rank counter.
    bringPopupToFront(TWITCH_CLIP_POPUP_ID);
  }, [videoInfo?.channel, isLive, url, vodDurationSec, previewTrimStart, previewTrimEnd, showClipOpenNotice, bringPopupToFront]);

  const previewTimelineUi = (
    <PreviewTimelineBar
      trimView={previewTrimView}
      trimStart={previewTrimStart}
      trimEnd={previewTrimEnd}
      vodDurationSec={vodDurationSec}
      clipLengthSec={previewClipLengthSec}
      zoom={previewTrimZoom}
      fullscreen={previewFullscreen}
      videoReady={previewVideoReady}
      panelHeight={trimPanelHeight}
      adjustEndpoint={lastPreviewTrimEndpoint}
      needleEndpoints={{ rail: previewNeedleRailRef, playhead: previewPlayheadRef }}
      panelResizeRef={trimPanelResizeRef}
      panelDragRef={trimDragActiveRef}
      onSeek={seekPreviewVideo}
      onAdjust={adjustPreviewClipDuration}
      onNeedleDrag={beginPreviewNeedleDrag}
      setPanelHeight={setTrimPanelHeight}
      bumpPreviewFsControls={bumpPreviewFsControls}
      heatmap={
        previewArchiveVideoId
          ? { platform: activePlatform, videoId: previewArchiveVideoId, durationSec: videoInfo?.duration ?? vodDurationSec }
          : null
      }
    />
  );

  const previewTransportUi = (
    <PreviewTransportBar
      platform={layoutPlatform}
      fullscreen={previewFullscreen}
      playing={previewPlaying}
      videoReady={previewVideoReady}
      onTogglePlay={togglePreviewPlay}
      volume={{
        level: previewVolume,
        muted: previewMuted,
        // The element's `muted` is imperative state owned by the <video>, so the
        // toggle writes both the element and React's flag.
        onMuteToggle: () => {
          setPreviewMuted((m) => {
            const next = !m;
            const video = previewVideoRef.current;
            if (video) video.muted = next;
            if (!next) {
              // Unmuting is the user choosing this preview as the audible one.
              setPreviewAudible(true);
              noteUserUnpause();
              claimAudioFocus(previewSilenceRef.current);
            }
            return next;
          });
        },
        onLevelChange: setPreviewVolumeLevel,
      }}
      quality={{
        levels: previewLevels,
        currentLevel: previewQualityLevel,
        menuOpen: previewQualityMenuOpen,
        setMenuOpen: setPreviewQualityMenuOpen,
        onSelect: applyPreviewQuality,
      }}
      onOpenTwitchClip={urlPlatform === 'twitch' && !isLive ? () => void openPreviewTwitchClip() : null}
      twitchClipDisabled={!videoInfo?.channel?.trim()}
      onSeekLiveEdge={isLive ? seekPreviewLiveEdge : null}
      onToggleFullscreen={() => void togglePreviewFullscreen()}
      fsCornerExit={previewFullscreen}
    />
  );

  const edgePinnedRow = triplePanelLayout;
  const rowEdgeInsets = edgePinnedRow ? layoutRowEdgeInsets() : null;

  // Detail pane handed to <ChannelList>, which renders it under the selected
  // row (the only row it can belong to: `selectedChannel` is that row's data).
  const channelDetailNode = selectedChannel ? (
    <SelectedChannelPanel
      channel={selectedChannel}
      selectedChannel={selectedChannel}
      effectiveFlags={effectiveFlags}
      effectiveKickEnabled={effectiveKickEnabled}
      effectiveTwitchEnabled={effectiveTwitchEnabled}
      effectiveYoutubeEnabled={effectiveYoutubeEnabled}
      setKickEnabled={setKickEnabled}
      setTwitchEnabled={setTwitchEnabled}
      setYoutubeEnabled={setYoutubeEnabled}
      selectedPlatform={focusedPlatform}
      onSelectPlatform={selectChannelPlatform}
      youtubePlatformOnly={youtubePlatformOnly}
      youtubeVisible={youtubeVisible}
      channelContentFilter={channelContentFilter}
      setChannelContentFilter={setChannelContentFilter}
      clipRangeDays={clipRangeDays}
      setClipRangeDays={setClipRangeDays}
      clipEraCounts={clipEraTally.counts}
      clipEraProven={clipEraTally.proven}
      clipSort={clipSort}
      setClipSort={setClipSort}
      editingSlug={editingSlug}
      editingSlugValue={editingSlugValue}
      setEditingSlug={setEditingSlug}
      setEditingSlugValue={setEditingSlugValue}
      startEditPlatformSlug={startEditPlatformSlug}
      commitEditPlatformSlug={commitEditPlatformSlug}
      channelsLoading={channelsLoading}
      visibleChannelVideos={visibleChannelVideos}
      selectedChannelVodUrls={selectedChannelVodUrls}
      setSelectedChannelVodUrls={setSelectedChannelVodUrls}
      toggleChannelVodSelection={toggleChannelVodSelection}
      onBulkDownloadSelected={handleBulkDownloadChannelVods}
      bulkDownloadPlatform={bulkDownloadPlatform}
      bulkDownloadPlatforms={bulkDownloadPlatforms}
      canExpandChannelList={canExpandChannelList}
      onExpandChannelList={handleExpandChannelList}
      selectedChannelFirstLiveEntry={selectedChannelFirstLiveEntry}
      selectedChannelLiveEntries={selectedChannelLiveEntries}
      onOpenLive={openLivePreview}
      onPrefetchLive={prefetchLiveSession}
      onSelectVod={selectVod}
      onOpenExplore={openExplorePlayer}
      frameMode={frameMode}
      url={url}
    />
  ) : null;

  return (
    <main
      className="vod-app-shell h-screen max-h-screen min-h-0 flex justify-center items-center overflow-hidden p-4 selection:bg-white selection:text-black bg-[#09090b]"
      style={{
        backgroundImage: 'radial-gradient(#27272a 1px, transparent 1px)',
        backgroundSize: 'calc(24px * var(--ui-scale)) calc(24px * var(--ui-scale))',
      }}
    >
      {/* Any-tab YouTube bot-gate banner (dismissible; polls /cookies/status). */}
      <BotGateBanner onOpenInstructions={() => setTab('settings')} />
      <FirstRunWizard />
      {/* First-run cookie-extension install offer (once per profile, until
          the tutorial reset re-arms it). */}
      <CookieInstallOffer
        open={cookieOfferOpen}
        toggleOn={settings.auto_install_extension !== false}
        onClose={() => setCookieOfferOpen(false)}
      />
      <div
        className={`vod-layout-row flex items-start max-w-full min-w-0 w-full justify-center ${
        triplePanelLayout || splitLayout
          ? viewportTier === 'narrow'
            ? 'gap-2'
            : triplePanelLayout
              ? 'gap-3'
              : 'gap-6'
          : 'gap-6'
      }`}
        style={
          rowEdgeInsets
            ? { width: rowEdgeInsets.usableWidth, maxWidth: rowEdgeInsets.usableWidth }
            : !triplePanelLayout && !splitLayout
              ? { width: effectiveLayout.main.w }
              : undefined
        }
      >
      {previewOpen && (
        <div
          ref={previewPanelRef}
          className={`group relative shrink-0 overflow-visible bg-zinc-950 border-2 border-white p-4 flex flex-col gap-3 min-h-0 min-w-0 @container ${platformCardShadow(layoutPlatform, true)}`}
          style={{ width: effectivePreviewPanelWidth }}
        >
          <div className="flex items-start justify-between gap-2 shrink-0 flex-wrap @max-[360px]:flex-col @max-[360px]:items-stretch">
            {previewChannelBadge ? (
              <div className="flex items-start gap-1.5 min-w-0 flex-1 @max-[360px]:w-full @max-[360px]:flex-none">
                <ChannelListIndexBadge
                  platform={previewChannelBadge.platform}
                  index={previewChannelBadge.platformListIndex}
                  size="md"
                />
                <div className="min-w-0 flex-1">
                  <span className="text-[8px] font-mono uppercase tracking-widest text-zinc-500 block">
                    {previewChannelBadge.isClip ? t('Channel clip preview') : isLive ? t('Live stream') : t('Channel VOD preview')}
                  </span>
                  {!isLive && videoInfo?.title && (
                    <p className="text-[10px] font-bold uppercase truncate text-zinc-200 leading-tight">
                      {videoInfo.title}
                    </p>
                  )}
                  {!isLive && previewSessionMetaRef.current?.channelLanguage ? (
                    <span
                      title={`Channel language: ${previewSessionMetaRef.current.channelLanguage}`}
                      className="mt-0.5 inline-block border border-zinc-700 px-1 py-px text-[7px] font-bold uppercase tracking-wider text-zinc-400 leading-tight"
                    >
                      {previewSessionMetaRef.current.channelLanguage}
                    </span>
                  ) : null}
                  {isLive && (
                    <span className="inline-flex items-center gap-1 mt-0.5">
                      <span className="h-1.5 w-1.5 rounded-full bg-red-500 animate-pulse" />
                      <span className="text-[10px] font-bold text-red-400">LIVE</span>
                    </span>
                  )}
                </div>
              </div>
            ) : (
              <span className="text-[8px] font-mono uppercase tracking-widest text-zinc-500 pt-0.5">
                Preview
              </span>
            )}
            <div className="flex items-center gap-1.5 shrink-0 flex-wrap @max-[360px]:justify-start">
              <button
                type="button"
                onClick={togglePreviewSearch}
                aria-pressed={previewSearchOpen}
                title={t('Search the local archive (transcripts + chat)')}
                className={`flex items-center gap-1 whitespace-nowrap border-2 px-1.5 py-0.5 text-[8px] font-mono uppercase tracking-widest font-bold transition-colors ${
                  previewSearchOpen
                    ? 'bg-white text-black border-white'
                    : 'border-zinc-700 bg-zinc-800/60 text-zinc-300 hover:border-white hover:text-white'
                }`}
              >
                <Search size={10} className="shrink-0" />
                {previewArchiveVideoId ? t('SEARCH THIS VIDEO') : t('SEARCH ARCHIVE')}
              </button>
              <button
                type="button"
                onClick={() => setPreviewChatOpen((o) => !o)}
                aria-pressed={previewChatOpen}
                title={previewChatOpen ? t('Close preview chat panel') : t('Open preview chat panel')}
                className={`flex items-center gap-1 whitespace-nowrap border-2 px-1.5 py-0.5 text-[8px] font-mono uppercase tracking-widest font-bold transition-colors ${
                  previewChatOpen
                    ? 'bg-white text-black border-white'
                    : 'border-zinc-700 bg-zinc-800/60 text-zinc-300 hover:border-white hover:text-white'
                }`}
              >
                <MessageSquare size={10} className="shrink-0" />
                {previewChatOpen ? t('Close chat') : t('Transcription / chat')}
              </button>
              <button
                type="button"
                onClick={() => {
                  const trimmed = url.trim();
                  if (trimmed) window.open(trimmed, '_blank', 'noopener,noreferrer');
                }}
                disabled={!url.trim()}
                title={t('Open in browser')}
                aria-label={t('Open in browser')}
                className="text-zinc-500 hover:text-white p-1 shrink-0 disabled:opacity-40 disabled:cursor-not-allowed"
              >
                <ExternalLink size={14} />
              </button>
              <button type="button" onClick={() => void resetPreview()} className="text-zinc-500 hover:text-white p-1 shrink-0">
                <X size={18} />
              </button>
            </div>
          </div>
          <PreviewStage
            fullscreen={previewFullscreen}
            rowRef={previewRowRef}
            containerRef={previewContainerRef}
            controlsRef={previewControlsRef}
            containerHeight={previewContainerHeight(previewPanelHeightRef.current, previewPlayerColumnWidth(effectivePreviewPanelWidth, 0), previewVideoAspect, previewChromeHRef.current)}
            aspect={previewVideoAspect}
            controlsVisible={previewFsControlsVisible}
            onKeyDown={handlePreviewContainerKeyDown}
            onFocusPlayer={focusPreviewPlayer}
            onTogglePlay={togglePreviewPlay}
            onActivity={bumpPreviewFsControls}
            onIdle={previewStageIdle}
            youtube={previewYoutubeEmbedUrl ? {
              src: previewYoutubeEmbedUrl,
              iframeRef: previewYoutubeIframeRef,
              onLoad: handlePreviewYoutubeFrameLoad,
            } : null}
            video={{
              ref: previewVideoRef,
              muted: previewMuted || !previewAudible,
              poster: previewPosterSrc || videoInfoThumbSrc || undefined,
              onLoadedMetadata: handlePreviewLoadedMetadata,
              onTimeUpdate: handlePreviewTimeUpdate,
              onPlay: handlePreviewVideoPlay,
              onPause: handlePreviewVideoPause,
            }}
            instant={instantPreview}
            ready={previewVideoReady}
            loading={previewVideoLoading}
            buffering={previewBuffering}
            hasPlayback={!!previewPlayback}
            youtubePlatform={urlPlatform === 'youtube'}
            clipNotice={clipOpenNotice}
            timeline={previewTimelineUi}
            transport={previewTransportUi}
            chat={{
              open: previewChatOpen,
              onOpenChange: setPreviewChatOpen,
              platform: activePlatform,
              videoId: previewArchiveVideoId,
              channel: videoInfo?.channel ?? null,
              onOpenCookieBridge: () => setTab('settings'),
              onSeek: handlePreviewChatSeek,
              maxWidth: Math.max(0, effectivePreviewPanelWidth - 36),
              onMarkersChange: handleChatMarkersChange,
            }}
          />
          {!previewFullscreen && (
            <PanelResizeHandles onPointerDown={onPreviewPanelResize} />
          )}
        </div>
      )}
      {previewOpen && (showUrlInSidebar || showUrlInPreviewMiddle) && (
        <PanelResizer leftRef={previewPanelRef} rightRef={urlAsidePanelRef} persistKey="previewCol" minLeft={280} minRight={240} />
      )}
      {(showUrlInSidebar || showUrlInPreviewMiddle) && (
        <div
          ref={urlAsidePanelRef}
          className={`group relative shrink-0 overflow-clip bg-zinc-950 border-2 border-white p-4 flex flex-col gap-2 min-h-0 ${platformCardShadow(layoutPlatform, true)}`}
          style={{ width: effectiveLayout.urlAside.w, height: effectiveLayout.urlAside.h, overflowClipMargin: 6 }}
        >
          {showUrlInSidebar && (
            <div className="flex items-center justify-between shrink-0">
              <span className="text-[9px] font-mono uppercase tracking-widest text-zinc-500">{t('Selected VOD')}</span>
              <button
                type="button"
                onClick={() => {
                  setChannelVodPanelOpen(false);
                  setVideoInfo(null);
                  setUrl('');
                  setPreviewChannelBadge(null);
                }}
                className="text-zinc-500 hover:text-white p-1"
                title={t('Clear selection')}
              >
                <X size={14} />
              </button>
            </div>
          )}
          {showUrlInPreviewMiddle && (
            <div className="flex items-center justify-between shrink-0">
              <span className="text-[9px] font-mono uppercase tracking-widest text-zinc-500">{t('VOD · Trim')}</span>
            </div>
          )}
          <div className="flex-[2] min-h-0 overflow-hidden flex flex-col">
            {urlTabPanel}
          </div>
          {urlAsideActionBar}
          {/* urlAside uses overflow-clip + overflow-clip-margin so the
              resize handles can straddle its border like the other panels. */}
          <PanelResizeHandles onPointerDown={onUrlAsidePanelResize} />
        </div>
      )}
      <PanelResizer leftRef={urlAsidePanelRef} rightRef={mainPanelRef} persistKey="main" minLeft={240} minRight={260} />
      <div
        ref={mainPanelRef}
        style={{ width: effectiveLayout.main.w, height: effectiveLayout.main.h }}
        // @container: VOD-row chrome (thumbnail, index badge, open-in-browser)
        // hides below 320px so the title keeps a real share and stays single-line.
        className={`relative shrink-0 overflow-visible bg-zinc-950 border-2 border-white flex flex-col @container ${
          triplePanelLayout ? 'p-4 gap-3' : urlMainCompact ? 'p-4 gap-2' : 'p-6 gap-4'
        } ${platformCardShadow(layoutPlatform)}`}
      >
        {/* ── HEADER ── */}
        <div className="flex justify-between items-start shrink-0 min-w-0 gap-2">
          <div className="flex flex-col min-w-0">
            <h1 className={`font-black uppercase tracking-tighter truncate ${
              mainCardHeaderCompact ? 'text-2xl' : 'text-4xl md:text-5xl'
            }`}>
              VOD<span className="text-[#9146FF]">.</span>RIP
            </h1>
            {!mainCardHeaderCompact && (
              <p className="text-zinc-400 text-[10px] font-mono tracking-widest uppercase mt-1">
                <span className="text-[#53fc18]">Kick</span> {'//'} <span className="text-[#9146FF]">Twitch</span> {'//'} <span className="text-[#F03030]">YouTube</span> {t('Downloader')}
              </p>
            )}
            {triplePanelLayout && !urlMainCompact && (
              <p className="text-zinc-500 text-[9px] font-mono tracking-widest uppercase mt-0.5 truncate">
                <span className="text-[#53fc18]">Kick</span> {'//'} <span className="text-[#9146FF]">Twitch</span> {'//'} <span className="text-[#F03030]">YouTube</span>
              </p>
            )}
          </div>
          <div className={`flex gap-1 shrink-0 ${mainCardHeaderCompact ? 'mt-1' : 'mt-2'}`}>
            {/* Plugin-gated: with 'archive-search' off the entry point is
                gone from the header entirely, not just disabled. */}
            {archiveSearchPluginOn && (
            <button
              type="button"
              onClick={() => {
                setArchiveSearchScope(null);
                const opening = !archiveSearchOpen;
                setArchiveSearchOpen(opening);
                if (opening) bringPopupToFront(ARCHIVE_SEARCH_POPUP_ID);
                else dropPopupZ(ARCHIVE_SEARCH_POPUP_ID);
              }}
              title={t('Search the local archive (transcripts + chat)')}
              aria-pressed={archiveSearchOpen}
              className={`flex items-center gap-1 border-2 px-1.5 py-0.5 text-[8px] font-mono uppercase tracking-widest font-bold transition-colors ${
                archiveSearchOpen
                  ? 'bg-white text-black border-white'
                  : 'border-zinc-700 border-b-yellow-300/60 bg-zinc-800/60 text-yellow-100/90 hover:border-white hover:text-white'
              }`}
            >
              <Search size={10} className="shrink-0" />
              {t('SEARCH CHAT')}
            </button>
            )}
            <div className="w-2 h-2 bg-[#53fc18] rounded-full animate-pulse" />
            <div className="w-2 h-2 bg-[#9146FF] rounded-full animate-pulse" style={{ animationDelay: '0.5s' }} />
            <div className="w-2 h-2 bg-[#F03030] rounded-full animate-pulse" style={{ animationDelay: '1s' }} />
          </div>
        </div>

        {/* ── TABS ── */}
        <div className="flex w-full border-2 border-zinc-800 font-mono text-[10px] uppercase font-bold tracking-widest shrink-0">
          {visibleTabs.map((tabId) => (
            <button
              key={tabId}
              onClick={() => setTab(tabId)}
              className={`flex-1 min-w-0 text-center transition-all flex items-center justify-center gap-2 ${
                mainCardHeaderCompact ? 'py-2' : 'py-3'
              } ${
                tab === tabId ? 'bg-white text-black' : 'bg-transparent text-zinc-500 hover:text-white'
              }`}
            >
              {tabId === 'url' && <Link2 size={14} className="shrink-0" />}
              {tabId === 'channels' && <Users size={14} className="shrink-0" />}
              {tabId === 'queue' && <Download size={14} className="shrink-0" />}
              {tabId === 'settings' && <Settings2 size={14} className="shrink-0" />}
              <span className="truncate">{tabId === 'url' ? t('URL') : tabId === 'channels' ? t('CHANNELS') : tabId === 'queue' ? t('HISTORY') : t('SETTINGS')}</span>
            </button>
          ))}
        </div>

        {/* ── ERROR ── */}
        {error && (
          <div className="border-2 border-red-500/75 bg-red-500/15 p-3 text-red-300 text-xs font-mono flex items-center gap-2 shrink-0">
            <AlertCircle size={14} className="shrink-0" />
            <span className="min-w-0">{error}</span>
            {previewRetry && (
              <button
                type="button"
                onClick={() => void retryPreview()}
                title={t('Retry this preview only')}
                className="ml-auto shrink-0 flex items-center gap-1 border border-red-400/50 hover:border-red-300 hover:bg-red-500/20 px-2 py-1 text-[10px] font-bold uppercase tracking-wider"
              >
                <RefreshCw size={12} />
                {t('Retry')}
              </button>
            )}
            <button onClick={() => { setError(null); previewRetryingRef.current = false; setPreviewRetryBoth(null); }} className={`${previewRetry ? '' : 'ml-auto '}text-red-400/60 hover:text-red-400 shrink-0`}>
              <X size={14} />
            </button>
          </div>
        )}

        <div
          ref={channelsScrollRef}
          className={`flex-1 min-h-0 ${
          showUrlInMainCard
            ? 'overflow-hidden flex flex-col'
            : 'overflow-y-auto overflow-x-hidden custom-scrollbar pr-1 pb-2 overscroll-y-contain'
        }`}>
        {/* ════════════════════════════ URL TAB ════════════════════════════ */}
        {showUrlInMainCard && (
          <>
            <div className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden custom-scrollbar pr-1">
              {urlTabPanel}
            </div>
            {urlAsideActionBar}
          </>
        )}

        {/* ════════════════════════════ CHANNELS TAB ════════════════════════════ */}
          {tab === 'channels' && (
          <div className="flex flex-col gap-3 min-w-0">
            <div className="flex gap-2">
              <input type="text" value={addChannelInput}
                onChange={(e) => setAddChannelInput(e.target.value)}
                placeholder={t('KICK / TWITCH / YOUTUBE NAME OR URL...')}
                onKeyDown={(e) => e.key === 'Enter' && handleAddChannel()}
                className="flex-1 bg-zinc-900 border-2 border-zinc-800 text-white font-mono placeholder:text-zinc-600 px-2 py-1.5 focus:outline-none focus:border-white uppercase text-[10px] min-h-0" />
              <button type="button" onClick={handleAddChannel}
                disabled={channelsLoading || !addChannelInput.trim()}
                className="bg-white text-black font-black uppercase px-3 text-xs border-2 border-white disabled:opacity-50">
                <Plus size={14} />
              </button>
            </div>
            {pendingAddChannel && tab === 'channels' && (
              <ChannelLinkCard
                draft={pendingAddChannel}
                onChange={setPendingAddChannel}
                onConfirm={() => void commitChannelLink()}
                onCancel={() => setPendingAddChannel(null)}
                duplicateMessage={channelLinkDuplicate}
              />
            )}
            {editingChannelLink && tab === 'channels' && (
              <ChannelLinkCard
                mode="edit"
                draft={editingChannelLink.draft}
                onChange={(draft) => setEditingChannelLink((prev) => (prev ? { ...prev, draft } : prev))}
                onConfirm={() => void commitEditChannelLinks()}
                onCancel={() => setEditingChannelLink(null)}
                duplicateMessage={channelLinkEditDuplicate}
              />
            )}
            {addChannelNotice && (
              <p className="text-amber-400 text-[10px] font-mono">{addChannelNotice}</p>
            )}
            {livePopupNotice && (
              <p className="text-amber-400 text-[10px] font-mono">{livePopupNotice}</p>
            )}
            {/* Learned per-channel yt-dlp parks, in the channels tab because
                that is where the owner looks at channels: a parked channel is
                otherwise invisible — the walk skips it before drawing a
                governor token, so the row never changes and there is no way to
                un-park one. Self-fetching; one read on mount, one per release. */}
            <ChannelParkedOutcomes />

            <ChannelList
              savedChannels={savedChannels}
              selectedChannelId={selectedChannelId}
              channelLiveStatuses={channelLiveStatuses}
              channelListRef={channelListRef}
              channelDragId={channelDragId}
              channelDropInsertIndex={channelDropInsertIndex}
              channelContentFilter={channelContentFilter}
              setSavedChannels={setSavedChannels}
              setChannelDragId={setChannelDragId}
              setChannelDropInsertIndex={setChannelDropInsertIndex}
              toggleChannelSelection={toggleChannelSelection}
              removeChannel={removeChannel}
              refreshChannel={refreshChannel}
              clearChannelRefreshFlight={clearChannelRefreshFlight}
              startEditChannelLinks={startEditChannelLinks}
              removePlatformFromChannel={removePlatformFromChannel}
              openLivePreview={openLivePreview}
              openChannelSearch={openChannelSearch}
              prefetchLiveSession={prefetchLiveSession}
              detailChannelId={selectedChannelId}
              detail={channelDetailNode}
            />
          </div>
        )}

        {tab === 'queue' && (
          <QueueTab
            queueDownloads={queueDownloads}
            recentDownloads={recentDownloads}
            historyDownloads={historyDownloads}
            onPause={handlePause}
            onResume={handleResume}
            onCancel={handleCancel}
            onDelete={handleRemoveFromQueue}
            onDeleteHistory={handleDeleteHistory}
            onOpenFolder={openFolder}
            onRefresh={refreshDownloads}
            basename={basename}
            selectedQueueIds={selectedQueueIds}
            selectedHistoryIds={selectedHistoryIds}
            onToggleQueueSelection={toggleQueueSelection}
            onToggleHistorySelection={toggleHistorySelection}
            onBulkDeleteQueue={handleBulkDeleteQueue}
            onBulkDeleteHistory={handleBulkDeleteHistory}
            selectedRecentIds={selectedRecentIds}
            onToggleRecentSelection={toggleRecentSelection}
            onBulkDeleteRecent={handleBulkDeleteRecent}
            onWatchLocal={openLocalFilePreview}
            onOpenVod={handleOpenVodFromHistory}
            onDownloadClip={handleDownloadClip}
            onClipChatMarkersChange={handleClipChatMarkersChange}
          />
        )}

        {tab === 'settings' && (
          <SettingsTab
            settings={settings}
            setSettings={setSettings}
            appVersion={appVersion}
            updateInfo={updateInfo}
            updateChecking={updateChecking}
            updateApplying={updateApplying}
            updateMessage={updateMessage}
            pickingFolder={pickingFolder}
            settingsSaved={settingsSaved}
            onPickFolder={pickDownloadFolder}
            onSave={handleSaveSettings}
            onCheckUpdate={handleCheckUpdate}
            onApplyUpdate={handleApplyUpdate}
            onFlushPanelLayout={flushPanelLayoutToBackend}
          />
        )}

      </div>

      {/* Handles must be a direct child of the panel, NOT of the tab-content
          scroll container: on CHANNELS/HISTORY/SETTINGS that container carries
          .custom-scrollbar (contain: layout paint), which would make it the
          containing block for the absolute handle host and park the handles at
          the scroll-area edge instead of the panel border. */}
      <PanelResizeHandles onPointerDown={onMainPanelResize} />
      </div>
      </div>

      {/* Background */}
      <div className="fixed top-10 left-10 text-zinc-800 font-black text-9xl opacity-10 pointer-events-none select-none z-[-1] blur-sm">
        KICK
      </div>
      {explorePopups.length > 0 && createPortal(
        <>
          {explorePopups.map((entry) => (
            <div key={entry.id}>
            <ChannelExplorePopup
              id={entry.id}
              vod={entry.vod}
              zIndex={EXPLORE_POPUP_Z + (popupZOrder[entry.id] ?? 0)}
              stackIndex={entry.layoutIndex}
              frameMode={frameMode}
              // Memoized rect (see frameSnapRects) — a fresh object here
              // re-pinned the window on every unrelated App render.
              frameSnapRect={frameMode ? frameSnapRects.get(frameWindowKey('explore', entry.id)) ?? null : null}
              onUnsnap={() => unsnapFrameWindow(frameWindowKey('explore', entry.id))}
              onClose={() => closeExplorePopup(entry.id)}
              onHandoffToMain={(vod: ExplorePopupVod, timeSec: number, trim?: { start: number; end: number } | null, chat?: ChatMarkers | null) => carryExploreToUrl(vod, timeSec, trim, chat)}
              onRegisterSilence={registerExploreSilence}
              onUnregisterSilence={unregisterExploreSilence}
              onBringToFront={() => bringPopupToFront(entry.id)}
              onOpenHit={openArchiveHit}
            />
            </div>
          ))}
        </>,
        document.getElementById('explore-portal') ?? document.body,
      )}
      {localFilePopups.length > 0 && createPortal(
        <>
          {localFilePopups.map((entry, i) => (
            <LocalFilePopup
              key={entry.id}
              item={entry}
              zIndex={EXPLORE_POPUP_Z + (popupZOrder[entry.id] ?? 0)}
              stackIndex={i}
              onClose={() => closeLocalFilePopup(entry.id)}
              onBringToFront={() => bringPopupToFront(entry.id)}
              onOpenHit={openArchiveHit}
              savedChannels={savedChannels}
            />
          ))}
        </>,
        document.getElementById('explore-portal') ?? document.body,
      )}
      <div className="fixed bottom-10 right-10 text-zinc-800 font-black text-9xl opacity-10 pointer-events-none select-none z-[-1] blur-sm">
        TWITCH
      </div>

      {livePopups.map((popup, idx) => {
        // DVR REPLAY archive context (channel slug + newest public in-progress
        // VOD) resolved from the ENTRY's own channel — the live button on any
        // row may be clicked, not just the selected channel's.
        const { channelSlug, vodUrl } = liveArchiveContext(
          popup.channel,
          popup.entry.platform,
        );
        return (
          <LivePlayerPopup
            key={popup.id}
            popupId={String(popup.id)}
            entry={popup.entry}
            entries={popup.entries}
            channelName={popup.channelName}
            channelSlug={channelSlug}
            channel={popup.channel}
            vodUrl={vodUrl}
            cascadeIndex={idx}
            zIndex={EXPLORE_POPUP_Z + (popupZOrder[String(popup.id)] ?? 0)}
            // Same frame contract the explore popup gets — this is what makes
            // a live player snappable at all.
            frameMode={frameMode}
            frameSnapRect={frameMode ? frameSnapRects.get(frameWindowKey('live', String(popup.id))) ?? null : null}
            onUnsnap={() => unsnapFrameWindow(frameWindowKey('live', String(popup.id)))}
            onBringToFront={() => bringPopupToFront(String(popup.id))}
            onClose={() => closeLivePopup(popup.id)}
            onOpenHit={openArchiveHit}
            savedChannels={savedChannels}
            liveSessionPrefetchRef={liveSessionPrefetchRef}
            onRecordLive={handleRecordLive}
            chatOnly={popup.chatOnly === true}
            onNotFoundChannel={(name) => {
              openChannelFromName(name);
              closeLivePopup(popup.id);
            }}
          />
        );
      })}
      <NeedleGlancePopup glance={needleGlance} vodDurationSec={vodDurationSec} />
      {twitchClipPopup && (
        <TwitchClipPopup
          url={twitchClipPopup.url}
          broadcasterLogin={twitchClipPopup.broadcasterLogin}
          vodId={twitchClipPopup.vodId}
          playheadSec={twitchClipPopup.playheadSec}
          vodDurationSec={twitchClipPopup.vodDurationSec}
          anchorRange={twitchClipPopup.anchorRange}
          vodTitle={videoInfo?.title ?? ''}
          zIndex={EXPLORE_POPUP_Z + (popupZOrder[TWITCH_CLIP_POPUP_ID] ?? 0)}
          initialVolume={PREVIEW_DEFAULT_VOLUME}
          reuseSession={twitchClipPopup.reuseSession}
          onDownloadSelection={(sel) => {
            void handleDownloadClip({
              id: `range-${sel.vodId}-${Math.floor(sel.end)}`,
              created_at: new Date().toISOString(),
              channel: sel.channel,
              vod_id: sel.vodId,
              offset_sec: Math.floor(sel.end),
              duration_sec: Math.max(1, Math.round(sel.end - sel.start)),
              title: sel.title,
              url: sel.url,
              status: 'created',
            });
          }}
          onClose={() => { setTwitchClipPopup(null); dropPopupZ(TWITCH_CLIP_POPUP_ID); }}
        />
      )}
      {archiveSearchOpen && (
        <ArchiveSearchPopup
          zIndex={SEARCH_POPUP_Z + (popupZOrder[ARCHIVE_SEARCH_POPUP_ID] ?? 0)}
          onBringToFront={() => bringPopupToFront(ARCHIVE_SEARCH_POPUP_ID)}
          onClose={() => { setArchiveSearchOpen(false); setArchiveSearchScope(null); setArchiveSearchChannel(null); dropPopupZ(ARCHIVE_SEARCH_POPUP_ID); }}
          onOpenHit={openArchiveHit}
          scope={archiveSearchScope ?? undefined}
          savedChannels={savedChannels}
          initialChannel={archiveSearchChannel ?? undefined}
        />
      )}
      {previewOpen && previewSearchOpen && (
        <ArchiveSearchPopup
          zIndex={SEARCH_POPUP_Z + (popupZOrder[PREVIEW_SEARCH_POPUP_ID] ?? 0)}
          onBringToFront={() => bringPopupToFront(PREVIEW_SEARCH_POPUP_ID)}
          initialPos={previewSearchAnchorRef.current ?? undefined}
          onClose={() => { setPreviewSearchOpen(false); dropPopupZ(PREVIEW_SEARCH_POPUP_ID); }}
          onOpenHit={openArchiveHit}
          onSeekHit={previewArchiveVideoId ? (hit) => handlePreviewChatSeek(hit.offset_sec) : undefined}
          onSeekOffset={previewArchiveVideoId ? (sec) => handlePreviewChatSeek(sec) : undefined}
          scope={previewSearchScope}
          savedChannels={savedChannels}
        />
      )}
      <DownloadConfirmDialog
        open={downloadConfirmOpen}
        title={downloadConfirmCopy.title}
        message={downloadConfirmCopy.message}
        accentColor={platformAccentColor(urlActionPlatform || activePlatform || 'kick')}
        filenamePlaceholder={
          downloadConfirmCopy.defaultFilename
            ? downloadConfirmCopy.defaultFilename
            : undefined
        }
        filename={downloadFilename}
        onFilenameChange={setDownloadFilename}
        extras={(
          <div className="flex flex-col gap-2 border-2 border-zinc-800 p-2">
            <label className="flex items-center gap-2 text-[10px] font-mono text-zinc-300 cursor-pointer">
              <input type="checkbox" checked={dlIncludeTranscript} onChange={(e) => setDlIncludeTranscript(e.target.checked)} />
              {t('Download subtitles (.srt)')}
            </label>
            <label className="flex items-center gap-2 text-[10px] font-mono text-zinc-300 cursor-pointer">
              <input type="checkbox" checked={dlIncludeChat} onChange={(e) => setDlIncludeChat(e.target.checked)} />
              {t('Download chat history (.txt)')}
            </label>
            {(() => {
              const clipSlug = isClipUrl(url.trim()) ? clipSlugFromUrl(url.trim()) : null;
              const start = clipSlug ? (clipChatMarkers[clipSlug]?.start ?? null) : chatStartSec;
              const end = clipSlug ? (clipChatMarkers[clipSlug]?.end ?? null) : chatEndSec;
              const trimStart = previewOpen ? previewTrimStart : trimStartSec;
              const trimEnd = previewOpen ? previewTrimEnd : trimEndSec;
              if (!dlIncludeChat) {
                return (
                  <p data-chat-txt-note className="text-[9px] font-mono text-zinc-600">
                    {t('Chat .txt: not included')}
                  </p>
                );
              }
              if (start != null || end != null) {
                return (
                  <p data-chat-txt-note className="text-[9px] font-mono text-[#53fc18]">
                    {t('Chat .txt: {start} → {end}', {
                      start: start != null ? formatArchiveOffset(start) : t('—'),
                      end: end != null ? formatArchiveOffset(end) : t('—'),
                    })}
                  </p>
                );
              }
              return (
                <p data-chat-txt-note className="text-[9px] font-mono text-zinc-400">
                  {t('Chat .txt: trim {start} → {end}', {
                    start: formatArchiveOffset(trimStart),
                    end: formatArchiveOffset(trimEnd),
                  })}
                </p>
              );
            })()}
          </div>
        )}
        onConfirm={() => void executeStartDownload()}
        onCancel={() => setDownloadConfirmOpen(false)}
      />
      <DiskWarningPopup
        hidden={settings?.disk_warning_hidden === true}
        onHide={() => setSettings((prev) => ({ ...prev, disk_warning_hidden: true }))}
      />
      <FrameToggle frameMode={frameMode} setFrameMode={setFrameMode} zIndex={frameToggleZ} />
      {frameMode && (
        <div
          style={{
            position: 'fixed',
            inset: 0,
            pointerEvents: 'none',
            // Above every floating popup (EXPLORE_POPUP_Z + rank) so snap cells paint
            // over the popups while a drag is active. pointerEvents:none keeps the
            // wrapper click-through when idle; the grid itself is opacity 0 + pointerEvents
            // none unless a drag is in flight.
            zIndex: EXPLORE_POPUP_Z + 40,
          }}
        >
            <FrameOverlay
              active={frameMode}
              onDropCell={handleDropCell}
            />
        </div>
      )}
    </main>
  );
}
