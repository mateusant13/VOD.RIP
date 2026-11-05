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
import { Fragment, memo, useState, useEffect, useCallback, useLayoutEffect, useMemo, useRef, type Dispatch, type KeyboardEvent, type MutableRefObject, type PointerEvent as ReactPointerEvent, type SetStateAction } from 'react';
import { createPortal } from 'react-dom';
import Hls from 'hls.js';
import { createTwitchAdRotationHandler, twitchAdBlockHlsConfig } from './twitchAdBlock';
import { detectSystemLanguage, langFamily, setLanguage, useI18n, type Lang } from './i18n';
import {
  Download, Info, Play, Pause, Link2, X, Clock,
  Users, Database, Settings2, Loader2, Search,
  AlertCircle, RefreshCw, Pencil, Plus,
  ExternalLink, Eye, Volume2, VolumeX, Maximize2, Minimize2,
  GripVertical, MessageSquare,
} from 'lucide-react';
import { twitchClipDownloadRequest, clipSlugFromUrl, type TwitchClipRecord } from './twitchClip';
import { EMPTY_CHAT_MARKERS, type ChatMarkers } from './components/ChatRangeMarkers';
import TwitchClipPopup from './components/TwitchClipPopup';
import TwitchLogoIcon from './components/TwitchLogoIcon';
import ChannelExplorePopup, { type ExplorePopupVod } from './ChannelExplorePopup';
import ArchiveSearchPopup from './components/ArchiveSearchPopup';
import { buildArchiveVodUrl, formatArchiveOffset, pickLeastOpenedTarget, type ArchiveOpenTarget, type ArchiveSearchHit, type ArchiveVideoRow } from './archiveSearchUtils';
import { archiveVideoIdFromUrl, isNativeArchiveVideoId } from './archiveScope';
import { useArchiveFocusSignal } from './archiveFocus';
import LocalFilePopup, { type LocalFilePopupItem } from './LocalFilePopup';
import PreviewQualityMenu from './PreviewQualityMenu';
import { LivePlayerPopup } from './components/LivePlayerPopup';
import FirstRunWizard from './components/FirstRunWizard';
import { backgroundSignal, beginPreviewPriorityWindow } from './lib/backgroundBudget';
import { syncFromBackend } from './lib/featureFlags';
import { syncPluginsFromBackend, tabsForPlugins, usePlugin } from './lib/plugins';
import { BlockedBadge, LiveBadge } from './components/LiveBadge';
import { liveArchiveContext, appendLivePopup } from './livePlayerLevels';
import {
  PREVIEW_CLIP_DEFAULT_HEIGHT,


  attachProgressivePreview,
  bindProgressivePreviewRecovery,
  detachProgressivePreview,
  isClipRelativePreviewDuration,
  initialPreviewPreferHeight,
  resolveInitialHlsPreviewHeight,

  maxQualityLabelFromList,
  measurePlayerHeightCap,

  mergeVariantHeights,
  parseQualityHeights,
  resolveHlsPreviewLevels,
  isClipPreviewUrl,
  resolvePreviewPlayback,
  previewSessionRefreshHandoff,
  previewSeekOptimisticUi,
  resolveProgressivePreviewLevels,
  resolveProgressivePreviewLevelsAsync,
  suggestClipDownloadName,
  suggestVideoDownloadName,
  warmYoutubePreview,
  warmYoutubePreviewBatch,
  warmYoutubePreviewFull,
  warmTwitchVodPreview,
  cancelWarmYoutubePreviewFull,
  bindYoutubeChannelScrollWarm,
  clampPreviewTimeToVodTrim,
  PREVIEW_SEEK_DEBOUNCE_MS,
  youtubePreviewAllowHeights,
  seekYoutubeWindowHls,
  windowHlsVideoTimeSec,
  isPositionInWindowHlsMux,
  attachPreviewBufferingListeners,
  applyVideoLocalSeek,
  reloadWindowHlsAtPosition,
  shieldPreviewBuffering,
  awaitPlayerBox,
  createPreviewSessionWithRetry,
  warmChannelRowVod,
  pickChannelRowVodToWarm,
  channelRowWarmKind,
  isCurrentPreviewRequest,
  pinHlsToLowestLevel,
  waitForPreviewMuxVerdict,
  waitForPreviewSessionReady,
  shouldWaitForPreviewMux,
  previewPlaylistPollMaxMs,
  type PreviewLevelOption,
} from './previewPlayerUtils';
import { PreviewTiming, waitVideoPlayable, notePreviewGesture } from './previewTiming';
import { createPlaybackStallWatchdog } from './playbackStallWatchdog';
import { pauseOtherPreviews, autoPauseOtherPreviews, noteUserUnpause, registerPreviewPlayback } from './previewPlaybackBus';
import DownloadConfirmDialog from './components/DownloadConfirmDialog';
import EditableHmsTime from './components/EditableHmsTime';
import { formatHmsFull } from './utils';
import { createFullscreenGate, type FullscreenGate } from './utils/fullscreenGate';
import { actionBtnHover, platformPreviewCtrlBtn, platformCardShadow, platformVodPanelBtn, platformWatchPreviewBtn, platformBulkDownloadBtn, type PlatformStyleKey } from './platformStyles';
import { fmtDuration, formatClipDurationHuman, fmtDateAndAgo, fmtViews, parseVideoTs, formatBytes, basename, sourceQualityOptionLabel } from './formatters';
import type { VideoInfo, ChannelVideo, ListedChannelVideo, SavedChannel, ChannelPreviewBadge, AppSettings, UpdateInfo, DownloadState, DownloadsResponse, Tab, LayoutPanelBoundsInput, PersistedPanelLayout, PreviewSessionResponse, PanelPos } from './types';
import { isYoutubePlatformLabel, detectUrlPlatform, isClipUrl, detectVideoPlatform, bestAvailableQuality, channelVideoDurationSec, videoInfoDurationSec, syncDurationFromPreviewSession, isLikelyClip, isMembersOnlyVideo, isPublicVideo, mergeVodLists, mergeClipLists, channelClipsMissing, channelVodsMissing, channelStreamsMissing, channelHasCachedContent, effectivePlatformFlags, hiddenPlatformCounts, mergeClipPlatformsFetched, mergeVodPlatformsFetched, buildVodUrl, parseChannelInput, slugFromVideoUrl, isChannelAlreadySaved, dedupeLiveEntries, dedupeSavedChannels, deriveChannelDisplayName, normalizeSavedChannel, displayTitle, loadSavedChannels, orderChannelsForSync, persistChannels, isHiddenChannelPlatformError, channelVodSubline, reorderChannelsById, mapApiChannelItem, channelInsertIndex, estimateDownloadBytes, resolveVideoThumbnail, findCachedVideoThumbnail, isSyntheticArchiveId, CHANNEL_INITIAL_VISIBLE, CHANNEL_EXPAND_STEP, CHANNEL_FETCH_LIMIT, CHANNEL_INCREMENTAL_LIMIT, CHANNEL_CLIP_FETCH_LIMIT, CHANNEL_UI_STORAGE_KEY, loadStoredChannelUi, channelPlatformVisibleSlice, channelPlatformCanExpand, channelShowMoreNeedsFetch, nextChannelPage, stalePageResponse, sortChannelVideosByMode, CHANNEL_RECENT_DAYS, channelLinkDraftFromParsed, channelLinkDraftSlugs, type ChannelLinkDraft, loadStoredChannelLiveStatuses, persistChannelLiveStatuses, type StoredChannelLiveStatus } from './channelUtils';
import ChannelLinkCard from './components/ChannelLinkCard';
import {
  backendContentForFilter,
  
  isClipLikeFilter,
  isShortsVideo,
  selectChannelContent,
  type ChannelContentFilter,
} from './channelContentFilter';
import { channelFilterFromSettings } from './applyPersistedChannelFilter';
import { newWindowId } from './windowId';
import { YOUTUBE_COLOR, platformAccentColor, platformStyleKey, platformActiveBorder, vodCheckboxStyle } from './platformColors';
import { clampTrimEndpoints, trimButtonDeltaForEndpoint, adjustTrimEndpointByDelta, zoomWindowFromView, fracToSec, zoomTrimViewAround, resolveTimestampSeek, TRIM_ZOOM_STEP, type TrimRangeOpts, type TrimViewWindow } from './trimUtils';
import { setPreviewTime, resetPreviewTime, getPreviewTime } from './hooks/usePreviewTime';
import PreviewTimelineBar from './components/PreviewTimelineBar';
import PreviewChatPanelTime from './components/PreviewChatPanelTime';
import { panelMaxW, layoutMaxPanelHeight, layoutMaxPanelWidthAtSiblingMins, clampPanelSizeForLayout, clampAllLayoutPanels, clampPreviewPanelWidth, previewContainerHeight, previewPlayerColumnWidth, resizeLayoutGivingWidthTo, layoutRowEdgeInsets, layoutRowHasMultiplePanels as layoutHasMultiplePanels, applyPanelSize, startPanelResizeDrag, applyPanelWidth, startPanelWidthResize, defaultPanelLayout, loadPanelLayout, persistPanelLayout, clampLayoutNumber, sanitizeStoredPanelSize, effectiveLayoutFromPreferred, userOwnedWidthsFrom, healSqueezedPanelLayout, repairInconsistentPanelLayout, rowPanelHeightFromPreview, ownedPanelHeightSeed, type EffectivePanelLayout, PREVIEW_KEY_SKIP_SEC, PREVIEW_FS_CONTROLS_HIDE_MS, PREVIEW_DEFAULT_VOLUME, PREVIEW_PANEL_MIN_W, PREVIEW_PANEL_CHROME_H_EST, PREVIEW_VIDEO_ASPECT_DEFAULT, PANEL_MIN, EXPLORE_POPUP_Z, SEARCH_POPUP_Z, MAX_EXPLORE_POPUPS } from './layoutUtils';
import ChannelListIndexBadge from './components/ChannelListIndexBadge';
import ChannelParkedOutcomes from './components/ChannelParkedOutcomes';
import ChannelPlatformLabel from './components/ChannelPlatformLabel';
import PlatformVodIcon from './components/PlatformVodIcon';
import ChannelClipThumb from './components/ChannelClipThumb';
import ClipDurationAdjustButtons from './components/ClipDurationAdjustButtons';
import NeedleGlancePopup, { type NeedleGlanceState } from './components/NeedleGlancePopup';
import QueueTab from './components/QueueTab';
import SettingsTab from './components/SettingsTab';
import BotGateBanner from './components/BotGateBanner';
import CookieInstallOffer from './components/CookieInstallOffer';
import { isFirstTime as isFirstTimeFlag } from './lib/firstTime';
import { PanelResizeHandles, type ResizeEdge } from './explorePopupUtils';
import { shouldIgnorePlayerKeyEvent } from './keyboardUtils';
import { applyDownloadSseEvent, useDownloadStreams } from './hooks/useDownloadStreams';import { apiGet, apiGetShared, apiPost, apiDelete } from './hooks/useApiClient';
import { useViewportTier } from './useViewportTier';
import { usePreviewPlayer } from './hooks/usePreviewPlayer';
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

interface ChannelLiveStatus {
  channel_id: string;
  /** Present on the batch endpoint since 2026-10-26: it lets the start view paint
   *  live tiles without waiting for /api/settings (3.2 MB). */
  name?: string;
  live: Array<{
    platform: string;
    is_live: boolean;
    title: string;
    url: string;
    headers: Record<string, string>;
    type: string;
    thumbnail_url?: string;
    viewer_count?: number;
    started_at?: string;
    /** Small rendition + its audio, when the platform signs one per quality
     *  (YouTube live). The popup opens on it: a preview's first frame is a
     *  DECODE event, and the best rendition costs seconds of VP9/AVC work the
     *  user never asked to see in a hover thumbnail. `url` stays untouched —
     *  the download route records archives at full quality. */
    preview_url?: string;
    preview_height?: number;
    audio_url?: string;
  }>;
  /** Platforms that answered "refused", not "offline" (the Kick Cloudflare/
   *  rate-limit gate). Present only while a platform refuses; an entry here is
   *  NEVER live and never becomes a tile — the ChannelRow renders a BLOCKED
   *  chip instead of leaving the channel looking merely offline. */
  blocked?: Array<{
    platform: string;
    reason: string;
    reason_code: string;
    retry_after_sec: number;
  }>;
}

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

const IS_DEV_UI = import.meta.env.DEV;
/** Concurrent live players allowed at once (user requirement). */
const MAX_LIVE_POPUPS = 5;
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
}
const USE_MSE_DIRECT = import.meta.env.VITE_PREVIEW_MSE_DIRECT === "true";
// Expose the flag for e2e probes (see e2e/tests/preview-mse-direct.spec.ts).
(window as unknown as { __VITE_PREVIEW_MSE_DIRECT__?: boolean }).__VITE_PREVIEW_MSE_DIRECT__ = USE_MSE_DIRECT;

// ─── HELPERS ─────────────────────────────────────────────────────────────────


/** Let text fields, modifiers (Ctrl+A, etc.), and contenteditable keep native behavior. */

;

;


function startChannelReorderDrag(
  e: ReactPointerEvent<HTMLButtonElement>,
  channelId: string,
  listRef: MutableRefObject<HTMLDivElement | null>,
  setChannels: Dispatch<SetStateAction<SavedChannel[]>>,
  setDragId: Dispatch<SetStateAction<string | null>>,
  setDropInsertIndex: Dispatch<SetStateAction<number | null>>,
) {
  e.preventDefault();
  e.stopPropagation();
  const handle = e.currentTarget;
  handle.setPointerCapture(e.pointerId);
  setDragId(channelId);

  const prevUserSelect = document.body.style.userSelect;
  document.body.style.userSelect = 'none';
  document.body.style.cursor = 'grabbing';

  let frame = 0;
  let pendingY: number | null = null;
  let lastInsert = -1;

  const flush = () => {
    frame = 0;
    if (pendingY === null) return;
    const list = listRef.current;
    if (!list) return;
    const insertAt = channelInsertIndex(list, pendingY);
    if (insertAt === lastInsert) return;
    lastInsert = insertAt;
    setDropInsertIndex(insertAt);
  };

  const onMove = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return;
    pendingY = ev.clientY;
    if (!frame) frame = requestAnimationFrame(flush);
  };

  const onUp = (ev: PointerEvent) => {
    if (ev.pointerId !== e.pointerId) return;
    if (frame) cancelAnimationFrame(frame);
    const list = listRef.current;
    const insertAt = list && pendingY !== null
      ? channelInsertIndex(list, pendingY)
      : lastInsert;
    if (insertAt >= 0) {
      setChannels((prev) => reorderChannelsById(prev, channelId, insertAt));
    }
    handle.releasePointerCapture(e.pointerId);
    handle.removeEventListener('pointermove', onMove);
    handle.removeEventListener('pointerup', onUp);
    handle.removeEventListener('pointercancel', onUp);
    document.body.style.userSelect = prevUserSelect;
    document.body.style.cursor = '';
    setDragId(null);
    setDropInsertIndex(null);
  };

  handle.addEventListener('pointermove', onMove);
  handle.addEventListener('pointerup', onUp);
  handle.addEventListener('pointercancel', onUp);
}

// ─── CHANNEL ROW ────────────────────────────────────────────────────────────

interface ChannelRowProps {
  ch: SavedChannel;
  index: number;
  selected: boolean;
  dragId: string | null;
  dropInsertIndex: number | null;
  isLast: boolean;
  savedChannelsLength: number;
  liveStatus: ChannelLiveStatus | undefined;
  openLivePreview: (entry: ChannelLiveStatus['live'][number], entries: ChannelLiveStatus['live'], channelName?: string, channel?: SavedChannel | null) => Promise<void> | void;
  onOpenChannelSearch: (ch: SavedChannel) => void;
  channelListRef: MutableRefObject<HTMLDivElement | null>;
  toggleChannelSelection: (id: string) => void;
  removeChannel: (id: string) => void;
  refreshChannel: (channelId: string, channelOverride?: SavedChannel, contentMode?: ChannelContentFilter, opts?: { incremental?: boolean; silent?: boolean; force?: boolean }) => Promise<unknown>;
  clearChannelRefreshFlight: (channelId: string, mode?: ChannelContentFilter) => void;
  startEditChannelLinks: (id: string) => void;
  removePlatformFromChannel: (channelId: string, platform: 'Kick' | 'Twitch' | 'YouTube') => void;
  channelContentFilter: ChannelContentFilter;
  setSavedChannels: Dispatch<SetStateAction<SavedChannel[]>>;
  setChannelDragId: Dispatch<SetStateAction<string | null>>;
  setChannelDropInsertIndex: Dispatch<SetStateAction<number | null>>;
  /** Pre-warm a live session on hover — fired from the LiveBadge. */
  onPrefetchLive?: (entry: ChannelLiveStatus['live'][number]) => void;
}

const ChannelRow = memo(function ChannelRow({
  ch, index, selected,
  dragId, dropInsertIndex, isLast, savedChannelsLength, liveStatus,
  openLivePreview, onOpenChannelSearch,
  channelListRef,
  toggleChannelSelection, removeChannel, refreshChannel, clearChannelRefreshFlight,
  startEditChannelLinks,
  removePlatformFromChannel, channelContentFilter,
  setSavedChannels, setChannelDragId, setChannelDropInsertIndex,
  onPrefetchLive,
}: ChannelRowProps) {
  const { t } = useI18n();
  const dropAbove = dragId != null && dropInsertIndex === index;
  const dropBelow = dragId != null && dropInsertIndex === savedChannelsLength && isLast;
  // Dedupe live entries by URL — a duplicate stream row would render a
  // duplicate badge and feed the popup duplicate fallback/platform entries.
  const liveEntries = dedupeLiveEntries(liveStatus?.live ?? []);
  return (
    <div
      data-channel-row
      data-channel-id={ch.id}
      className={`relative flex items-center gap-1 border px-2 py-1 overflow-visible ${
        selected ? 'border-white bg-zinc-900' : 'border-zinc-800'
      } ${ch.id === dragId ? 'opacity-45' : ''} ${
        dropAbove ? 'shadow-[inset_0_2px_0_0_rgba(255,255,255,0.95)]' : ''
      } ${dropBelow ? 'shadow-[inset_0_-2px_0_0_rgba(255,255,255,0.95)]' : ''}`}
    >
      <button
        type="button"
        title={t('Drag to reorder')}
        aria-label={t('Reorder {name}', { name: ch.displayName })}
        onPointerDown={(e) => {
          setChannelDropInsertIndex(index);
          startChannelReorderDrag(
            e,
            ch.id,
            channelListRef,
            setSavedChannels,
            setChannelDragId,
            setChannelDropInsertIndex,
          );
        }}
        className="shrink-0 text-zinc-600 hover:text-zinc-300 p-0.5 cursor-grab active:cursor-grabbing touch-none disabled:opacity-30 disabled:cursor-not-allowed"
      >
        <GripVertical size={12} />
      </button>
      <div
        role="button"
        tabIndex={0}
        onMouseEnter={() => warmChannelRowVod(ch)}
        onClick={() => {
          // Expand is the click that REVEALS the VOD rows, and the row click that
          // follows it is a separate gesture (100-1 000 ms later in the measured
          // arm: `status` polls alone take 373 ms). Starting the resolve here is
          // what can land before that second click; a hover cannot, because a
          // scripted click moves and clicks in the same frame (measured
          // 2026-10-28: warm resolved 429 ms AFTER session_created). Idempotent
          // and coalesced for 90 s, so expand-then-hover pays once.
          if (!selected) warmChannelRowVod(ch);
          toggleChannelSelection(ch.id);
        }}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            toggleChannelSelection(ch.id);
          }
        }}
        className="flex-1 min-w-0 whitespace-nowrap overflow-visible text-left text-xs font-mono text-zinc-200 hover:text-white select-none cursor-pointer"
      >
          <ChannelPlatformLabel
            kickSlug={ch.kickSlug}
            twitchSlug={ch.twitchSlug}
            youtubeSlug={ch.youtubeSlug}
            onRemoveKick={() => removePlatformFromChannel(ch.id, 'Kick')}
            onRemoveTwitch={() => removePlatformFromChannel(ch.id, 'Twitch')}
            onRemoveYoutube={() => removePlatformFromChannel(ch.id, 'YouTube')}
          />
        </div>
      <BlockedBadge entries={liveStatus?.blocked ?? []} />
      <LiveBadge
        entries={liveEntries}
        invisible={liveEntries.length === 0}
        onClick={liveEntries.length ? (e) => {
          e.stopPropagation();
          void openLivePreview(liveEntries[0], liveEntries, ch.displayName, ch);
        } : undefined}
        onMouseEnter={liveEntries.length ? () => onPrefetchLive?.(liveEntries[0]) : undefined}
        ariaLabel={t('Live {name}', { name: ch.displayName })}
      />
      <button
        type="button"
        title={t('Search channel')}
        onClick={(e) => { e.stopPropagation(); onOpenChannelSearch(ch); }}
        className="text-zinc-600 hover:text-white p-0.5"
      >
        <Search size={11} />
      </button>
      <button type="button" title={t('Edit')}
        onClick={(e) => { e.stopPropagation(); startEditChannelLinks(ch.id); }}
        className="text-zinc-600 hover:text-white p-0.5">
        <Pencil size={11} />
      </button>
      <button type="button" title={t('Reload')}
        onClick={(e) => {
          e.stopPropagation();
          clearChannelRefreshFlight(ch.id);
          void refreshChannel(ch.id, undefined, channelContentFilter, { force: true, incremental: true });
        }}
        disabled={ch.loading}
        className="text-zinc-600 hover:text-white p-0.5 disabled:opacity-40">
        {ch.loading ? <Loader2 size={11} className="animate-spin" /> : <RefreshCw size={11} />}
      </button>
      <button type="button" title={t('Delete')}
        onClick={(e) => { e.stopPropagation(); removeChannel(ch.id); }}
        className="text-zinc-600 hover:text-red-400 p-0.5">
        <X size={11} />
      </button>
    </div>
  );
});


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
const SYNC_MAX_IN_FLIGHT = 3;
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
// Absent (production), the ceiling above is used verbatim.
function syncMaxInFlight(): number {
  const raw = (window as unknown as { __VODRIP_BG_LIMITS__?: { sync?: unknown } }).__VODRIP_BG_LIMITS__;
  const value = raw ? Number(raw.sync) : NaN;
  return Number.isFinite(value) && value > 0 ? value : SYNC_MAX_IN_FLIGHT;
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
  useEffect(() => { void syncFromBackend(); }, []);
  // Backend plugins are the source of truth; 404 (route not deployed) leaves
  // the mirrored catalog in localStorage in charge. Same contract as features.
  useEffect(() => { void syncPluginsFromBackend(); }, []);
  // A disabled plugin hides its main-nav entry instead of greying it out.
  const archiveSearchPluginOn = usePlugin('archive-search');
  /** Subscribes so the tab bar re-renders the moment the plugin is switched
   *  off in Settings (tabsForPlugins itself reads the same store). */
  const channelsPluginOn = usePlugin('channels');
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

  /** Record which single media failed and at which stage. Keeps the per-media
   *  retry count so the NEXT RETRY click escalates stage retry → full pipeline. */
  const markPreviewError = useCallback((mediaUrl: string, stage: PreviewRetryStage) => {
    // Terminal timing event for a click that never reached a playable frame.
    // Every failure path in this component funnels through here, so one call
    // covers them all. markFailed itself ignores post-playable failures.
    previewTimingRef.current?.markFailed(`main:${stage}`);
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
  // Live-status poll cadence, shared across effect re-creations: `savedChannels`
  // lands in waves, and a per-effect counter restarted the fast window (and fired
  // an immediate request) on every wave. See the poll effect's note.
  const livePollCountRef = useRef(0);
  const lastLivePollAtRef = useRef(0);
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
  /** URL tab hidden from bar after picking a VOD from channels; restored only on page refresh. */
  const [urlTabBarHidden, setUrlTabBarHidden] = useState(false);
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
  /** Load start of the current preview session — any user unpause at/after
   *  this timestamp suppresses the load-complete auto-pause. */
  const previewLoadSinceRef = useRef(0);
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
  const liveSessionPrefetchRef = useRef<{
    url: string;
    session: PreviewSessionResponse;
  } | null>(null);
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
    const slugs = [ch.twitchSlug, ch.kickSlug, ch.youtubeSlug]
      .map((s) => (s || '').trim())
      .filter(Boolean);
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
  const explorePauseMapRef = useRef(new Map<string, () => void>());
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
    const clampedUrl = sanitizeStoredPanelSize(pl.urlAside, fallback.urlAside);
    const clampedMain = sanitizeStoredPanelSize(pl.main, fallback.main);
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
  const pendingRemovalIdsRef = useRef<Set<string>>(new Set());
  const [selectedChannelVodUrls, setSelectedChannelVodUrls] = useState<Set<string>>(new Set());
  // Channels — persisted in localStorage (survives server restarts).
  const [savedChannels, setSavedChannels] = useState<SavedChannel[]>(() => loadSavedChannels());
  const [selectedChannelId, setSelectedChannelId] = useState<string | null>(null);
  const [addChannelInput, setAddChannelInput] = useState('');
  const [pendingAddChannel, setPendingAddChannel] = useState<ChannelLinkDraft | null>(null);
  const [editingChannelLink, setEditingChannelLink] = useState<{ channelId: string; draft: ChannelLinkDraft } | null>(null);
  const [editingSlug, setEditingSlug] = useState<{ channelId: string; platform: 'Kick' | 'Twitch' | 'YouTube' } | null>(null);
  const [editingSlugValue, setEditingSlugValue] = useState('');
  const [addChannelNotice, setAddChannelNotice] = useState<string | null>(null);
  const [channelLiveStatuses, setChannelLiveStatuses] = useState<Record<string, ChannelLiveStatus>>(() => loadStoredChannelLiveStatuses() as unknown as Record<string, ChannelLiveStatus>);
  const [channelDragId, setChannelDragId] = useState<string | null>(null);
  const [channelDropInsertIndex, setChannelDropInsertIndex] = useState<number | null>(null);
  const [isLive, setIsLive] = useState(false);
  /** Concurrent live players — capped at MAX_LIVE_POPUPS (5). */
  const [livePopups, setLivePopups] = useState<LivePopupItem[]>([]);
  const livePopupsRef = useRef<LivePopupItem[]>([]);
  const livePopupIdRef = useRef(0);
  const [livePopupNotice, setLivePopupNotice] = useState<string | null>(null);
  const channelListRef = useRef<HTMLDivElement>(null);
  const channelsPersistReadyRef = useRef(false);
  const channelsSaveTimerRef = useRef<number | null>(null);
  const channelUiSaveTimerRef = useRef<number | null>(null);
  /** True after saved channels were hydrated once (localStorage wins over API). */
  const channelsHydratedRef = useRef(false);
  const channelUiPersistReadyRef = useRef(false);
  /** One-shot guard so a failed initial /api/settings schedules exactly one retry. */
  const settingsRetryScheduledRef = useRef(false);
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
  // e.g. 1mo shows clips 14–30 days old, NOT "up to 1 month old".
  const clipRangeMinDays = useMemo(() => {
    const steps = [1, 7, 14, 30, 180, 365];
    const idx = steps.indexOf(clipRangeDays);
    return idx > 0 ? steps[idx - 1] : 0;
  }, [clipRangeDays]);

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
  const youtubePlatformOnly = effectiveYoutubeEnabled && !effectiveKickEnabled && !effectiveTwitchEnabled;

  const selectedChannelFirstLiveEntry = useMemo(() => {
    if (!selectedChannelId) return null;
    const liveStatus = channelLiveStatuses[selectedChannelId];
    if (!liveStatus) return null;
    const live = liveStatus.live.filter((e) => e.is_live === true);
    return live[0] ?? null;
  }, [channelLiveStatuses, selectedChannelId]);

  /** Full live-entry list for the selected channel (fallback chain source). */
  const selectedChannelLiveEntries = useMemo(() => {
    if (!selectedChannelId) return [];
    const liveStatus = channelLiveStatuses[selectedChannelId];
    if (!liveStatus) return [];
    return liveStatus.live.filter((e) => e.is_live === true && e.url);
  }, [channelLiveStatuses, selectedChannelId]);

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

  const channelHasKick = Boolean(selectedChannel?.kickSlug?.trim());
  const channelHasTwitch = Boolean(selectedChannel?.twitchSlug?.trim());
  const channelHasYoutube = Boolean(selectedChannel?.youtubeSlug?.trim());

  const visibleChannelVideos = useMemo(() => {
    const clips = channelContentFilter === 'clips';
    // Era-window guard: clipVideos is MERGED across range changes, so clips
    // from a previously-selected era linger in state. Re-apply the current
    // window client-side so the list only ever shows the selected era.
    const clipWindow = clips && clipRangeDays > 0
      ? { minMs: clipRangeMinDays * 86_400_000, maxMs: clipRangeDays * 86_400_000 }
      : null;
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
    const windowed = clipWindow
      ? items.filter((v) => {
          const ts = parseVideoTs(v.created_at);
          if (!ts) return true; // keep undated — hiding makes sparse platforms look empty
          const age = Date.now() - ts;
          return age >= clipWindow.minMs && age <= clipWindow.maxMs;
        })
      : items;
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
    clipRangeMinDays,
    clipSort,
    channelHasKick,
    channelHasTwitch,
    channelHasYoutube,
    channelBeyondRecent,
  ]);

  // Clip era auto-advance (TASK4): when the selected window has no clips,
  // step to the next wider window. The pending flag blocks advancing BEFORE
  // the current range's fetch settles — otherwise an empty cache would skip
  // Hoje/1–7d on first paint even when the server has clips there.
  const channelsLoading = selectedChannel?.loading ?? false;
  const clipRangeFetchPendingRef = useRef(false);
  useEffect(() => {
    if (channelContentFilter !== 'clips') return;
    const steps = [1, 7, 14, 30, 180, 365, 0];
    const idx = steps.indexOf(clipRangeDays);
    const next = idx >= 0 && idx < steps.length - 1 ? steps[idx + 1] : null;
    if (next == null) return;
    if (visibleChannelVideos.length > 0) {
      clipRangeFetchPendingRef.current = false;
      return;
    }
    if (channelsLoading) {
      clipRangeFetchPendingRef.current = true;
      return;
    }
    if (!clipRangeFetchPendingRef.current) return;
    clipRangeFetchPendingRef.current = false;
    if (next !== clipRangeDays) setClipRangeDays(next);
  }, [channelContentFilter, clipRangeDays, visibleChannelVideos.length, channelsLoading]);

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
      }, i * 250);
      timers.push(id);
    });
    // `savedChannels` changes shape on every poll; the map above is what stops
    // that from becoming a warm per poll.
  }, [savedChannels, selectedChannelId]);

  // Settings — initialized with defaults so the Settings tab renders immediately;
  // the mount loadSettings() below replaces them with the server values.
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_SETTINGS);
  const [settingsSaved, setSettingsSaved] = useState(false);
  const [appVersion, setAppVersion] = useState<string | null>(null);
  const [updateInfo, setUpdateInfo] = useState<UpdateInfo | null>(null);
  const [updateChecking, setUpdateChecking] = useState(false);
  const [updateApplying, setUpdateApplying] = useState(false);
  const [updateMessage, setUpdateMessage] = useState<string | null>(null);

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
    if (
      previewTrimTimelineRef.current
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
          waitVideoPlayable(video, previewTimingRef.current ?? new PreviewTiming('youtube', 'main'));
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

    if (
      youtube
      && !previewTrimTimelineRef.current
      && previewPlaybackKindRef.current === 'progressive'
      && !previewCachedProgressiveRef.current
      && sid
      && target > start + 60
    ) {
      const clipRel = previewClipRelativeRef.current;
      const videoTime = clipRel ? Math.max(0, Math.min(target - start, end - start)) : target;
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
          );
          finishSeek();
        })
        .catch(() => {
          waitVideoPlayable(
            video,
            previewTimingRef.current ?? new PreviewTiming(youtube ? 'youtube' : 'unknown', 'main'),
          );
          finishSeek();
        })
        .finally(() => setPreviewBuffering(false));
      return;
    }

    const clipRel = previewClipRelativeRef.current;
    const videoTime = clipRel ? Math.max(0, Math.min(target - start, end - start)) : target;
    applyLocalTime(videoTime);
    const plat = detectUrlPlatform(pageUrl) ?? 'unknown';
    waitVideoPlayable(
      video,
      previewTimingRef.current ?? new PreviewTiming(plat, 'main'),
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

  const openPreview = useCallback(async (targetUrl?: string): Promise<boolean> => {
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
    try {
      const oldSid = previewSessionId;
      destroyPreviewPlayer();
      if (oldSid) {
        // Fire-and-forget: awaiting this DELETE serialized a 1-11s HTTP
        // round-trip before the new session create — the first frame waited
        // on it. The old session TTLs out anyway if the delete is slow.
        void apiDelete(`/api/preview/session/${oldSid}`).catch(() => {});
      }
      // COLD opens measure before React commits the panel, so both refs are null
      // and the cap fell back to 720 while the player rendered into a 636x353 box
      // - the ask stopped matching the tier hls.js opens, so the backend warmed a
      // rung the player never requested (measured 2026-10-28: 430 KB / ~0.5 s on
      // every cold preview). One bounded frame makes the ask equal the cap.
      const capHost = await awaitPlayerBox(
        () => previewContainerRef.current ?? previewPanelRef.current,
        { timeoutMs: 80 },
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
      const clipInfo = await clipInfoPromise;
      if (bailIfSuperseded()) return false;
      if (clipInfo?.qualities?.length) {
        qualityLabels = clipInfo.qualities;
      }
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
  const YOUTUBE_WARM_VOD_LIMIT = 5;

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
      // uses, instead of a bare substring. And the clip-like check covers the
      // Shorts tab too: this list must never take the long-VOD warm path for a
      // Short, which is the stall openExplorePlayer already guards against.
      .filter((v) => isYoutubePlatformLabel(v.platform) && isPublicVideo(v)
        && v.content_kind !== 'clip' && !isShortsVideo(v)
        && !isClipLikeFilter(channelContentFilter))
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

  // Shared success path for live-status fetches (poll tick + add-channel
  // kick): writes state AND localStorage in one place so the two paths can
  // never diverge.
  const applyLiveStatus = useCallback((channelId: string, status: ChannelLiveStatus) => {
    setChannelLiveStatuses((prev) => {
      const next = { ...prev, [channelId]: status };
      // write last-known live status to localStorage so the next
      // app open paints the LIVE badge immediately (before the first poll
      // round-trip). Server-side warm already keeps the API hot, but
      // local cache means we never paint an empty list.
      persistChannelLiveStatuses(
        Object.fromEntries(
          Object.entries(next).map(([cid, s]) => [cid, { ...s, fetched_at: Date.now() }]),
        ) as unknown as Record<string, StoredChannelLiveStatus>,
      );
      return next;
    });
  }, []);

  // Batch variant of applyLiveStatus: ONE state update and ONE localStorage
  // write for the whole grid. The per-channel path rewrote the full map once
  // per channel, i.e. 39 synchronous localStorage serialisations on the frame
  // the grid paints.
  const applyLiveStatuses = useCallback((statuses: Record<string, ChannelLiveStatus>) => {
    const ids = Object.keys(statuses);
    if (!ids.length) return;
    setChannelLiveStatuses((prev) => {
      const next = { ...prev };
      for (const cid of ids) next[cid] = statuses[cid];
      persistChannelLiveStatuses(
        Object.fromEntries(
          Object.entries(next).map(([cid, s]) => [cid, { ...s, fetched_at: Date.now() }]),
        ) as unknown as Record<string, StoredChannelLiveStatus>,
      );
      return next;
    });
  }, []);

  // Kick an immediate live-status fetch for a freshly added channel. The
  // backend doesn't know the channel until the 2s-debounced settings POST
  // lands, so the first attempt 404s by design; retry once ~2.5s later,
  // which lands after the POST. Covers the case where the poll effect is
  // paused (preview open / other tab). Non-404 errors give up immediately —
  // the poll effect (or the next add) will retry.
  const kickChannelLiveStatus = useCallback((channelId: string) => {
    void (async () => {
      for (let attempt = 0; attempt < 2; attempt++) {
        try {
          const status = await apiGet<ChannelLiveStatus>(`/api/channels/${channelId}/live`);
          applyLiveStatus(channelId, status);
          return;
        } catch (err) {
          const notFound = err instanceof Error && /not found/i.test(err.message);
          if (!notFound || attempt === 1) return;
          // executor form — tsconfig lib predates ES2024 Promise.withResolvers
          await new Promise<void>((resolve) => { window.setTimeout(resolve, 2500); });
        }
      }
    })();
  }, [applyLiveStatus]);

  // Poll live status for every saved channel while the Channels tab is open —
  // ONE batch request for the whole grid.
  //
  // The first poll fires immediately (no setTimeout) so the LIVE badge paints
  // on the same render the Channels tab opens. The backend answers from its
  // disk-persisted live-status cache and never waits on a platform fetch, so
  // this is a single in-memory read: the grid paints all badges at once instead
  // of filling at one badge per ~2.5s (the old per-channel wave).
  useEffect(() => {
    // WARM, not lazy. This used to be gated on `tab === 'channels'`, so the
    // first request only left the browser after the owner clicked Canais - and
    // on a cold `npm run dev` that request hit a backend which was still
    // booting, so the grid waited out the boot AND the fetch. Warming here means
    // the badges are already in state before the click. There is no `tab` in the
    // dependency list on purpose: switching tabs must not restart the cadence.
    //
    // It is ALSO no longer gated on `savedChannels.length` (removed 2026-10-26).
    // The endpoint is a batch read for EVERY saved channel on the server, so this
    // client needs no channel list to call it, and waiting for one serialized the
    // start view behind /api/settings: measured, `savedChannels` lands only after
    // the 3.2 MB settings payload (4-12 s), and the live strip appeared at 13.2 s
    // after the DOM was already ready at 0.98 s. The first tick now fires on
    // mount and the strip paints from this 20 KB response alone.
    if (previewOpen) return;
    let cancelled = false;
    let timeout: number | null = null;
    // Shared ACROSS effect re-creations. `savedChannels` arrives in waves during
    // the startup sync, and every wave changes this effect's dependency list -
    // and the old body called tick() immediately on each re-creation. Measured
    // 2026-10-26: /api/channels/live-status was leaving the browser every
    // ~1.39 s during startup, i.e. one batch request per sync wave, each one
    // competing with the live-probe and preview-resolve traffic that the 3 s
    // preview budget depends on. The counter and the last-poll stamp now live
    // OUTSIDE the effect, so a re-creation resumes the cadence instead of
    // restarting the fast window, and the immediate-start rule only applies
    // when we are genuinely due.
    const FAST_POLL_MS = 1_000;
    const SLOW_POLL_MS = 30_000;
    // Detection must be FINER than the budget it certifies. The preview objective
    // is 3 s, and "this channel is live" is only as fresh as this batch: at the
    // old 3 s fast cadence a stream that went live right after a tick was painted
    // up to 3 s late, i.e. the instrument was as coarse as the claim it proves.
    // 1 s for the first 10 ticks keeps the whole startup window under the budget
    // and still leaves exactly ONE request per grid per second (the burst defect
    // fixed above was several chains firing at once, not a steady cadence).
    const FAST_POLLS = 10;
    // Preload the hls.js chunk while the Channels tab renders - the popup's
    // dynamic import then resolves from the module cache instead of pulling
    // the ~900KB chunk on the live-click critical path.
    void import('hls.js').catch(() => {});
    const tick = async () => {
      // A hidden tab still pays for the badge paint it cannot show, so the
      // steady-state cadence stays quiet (audit 2026-11-01, P3) — but the BOOT
      // fetch is the one tick the skip is wrong. Measured 2026-11-01: a page
      // loaded in a background tab never sent /api/channels/live-status at all,
      // so the live strip rendered from whatever the previous session had
      // persisted and a fresh profile rendered NOTHING. Headless Chromium is
      // always `document.hidden` (`scripts/verify-live-preview-3s.mjs`), which
      // is exactly how the startup arm got "no live surface at all" while the
      // server was answering three live channels in 13 ms.
      if (document.hidden && livePollCountRef.current > 0) {
        lastLivePollAtRef.current = Date.now();
        timeout = window.setTimeout(tick, SLOW_POLL_MS);
        return;
      }
      livePollCountRef.current++;
      const pollCount = livePollCountRef.current;
      lastLivePollAtRef.current = Date.now();
      let failed = false;
      try {
        const res = await apiGet<{ statuses: Record<string, ChannelLiveStatus> }>(
          '/api/channels/live-status',
          // A poll nobody is waiting on: the click must be able to free it.
          { signal: backgroundSignal() },
        );
        if (!cancelled) applyLiveStatuses(res.statuses ?? {});
      } catch {
        // A failed batch must never blank the badges - keep the last known
        // state and let the next tick retry.
        failed = true;
      }
      if (cancelled) return;
      // Retry FAST after a failure: on a cold boot the first attempts hit a
      // proxy/API that is not listening yet, and backing off to 30 s exactly
      // when the server comes up is the "no badges for ages" case this whole
      // effect exists to remove. Scheduling after the await (instead of before
      // it) also stops a slow boot-time tick from stacking requests.
      timeout = window.setTimeout(
        tick,
        failed || pollCount <= FAST_POLLS ? FAST_POLL_MS : SLOW_POLL_MS,
      );
    };
    // ONE request for the whole grid, and never two chains' worth at once: a
    // re-creation inside the cadence waits out the remainder instead of firing.
    const sinceLast = Date.now() - lastLivePollAtRef.current;
    if (sinceLast >= FAST_POLL_MS) {
      void tick();
    } else {
      timeout = window.setTimeout(tick, FAST_POLL_MS - sinceLast);
    }
    // Coming back to the tab must not wait out the 30 s slow cadence: a window
    // that was hidden at boot has an EMPTY strip until the first visible tick,
    // and the owner's default view is the surface the objective is about.
    const onVisible = () => {
      if (cancelled || document.hidden) return;
      if (Date.now() - lastLivePollAtRef.current < FAST_POLL_MS) return;
      if (timeout) window.clearTimeout(timeout);
      void tick();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      cancelled = true;
      document.removeEventListener('visibilitychange', onVisible);
      if (timeout) window.clearTimeout(timeout);
    };
  }, [savedChannels.length, previewOpen, applyLiveStatuses]);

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
      const bufferingHandle = attachPreviewBufferingListeners(video, (stalling) => {
        if (!cancelled) setPreviewBuffering(stalling);
      });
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
        autoPauseOtherPreviews(previewLoadSinceRef.current);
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
      // muted before the first frame keeps their choice.
      setPreviewAudible(true);
    };
    video.addEventListener('playing', onFirstPlaying, { once: true });

    if (playbackKind === 'progressive' || isClipPreviewUrl(previewPageUrl)) {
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
        try { hls.stopLoad(); hls.destroy(); } catch { /* ignore */ }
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
      const hls = new Hls({
        enableWorker: true,
        lowLatencyMode: false,
        backBufferLength: 12,
        // Play-first: start playback once ~3 s are buffered instead of waiting
        // for 20 s (6 s delayed first frame on slow Twitch CDN fetches).
        // Window-HLS keeps a larger buffer because the chunk is muxed.
        maxBufferLength: dashSegTimeline ? 60 : 3,
        maxMaxBufferLength: dashSegTimeline ? 180 : 6,
        startFragPrefetch: true,
        // Deliberately OFF, with our own ceiling in `autoLevelCapping` instead.
        //
        // hls.js caps by the player's CLIENT height, so a 353 px box forbids the
        // 360p rung (360 > 353) and drops straight to 160p. Measured 2026-10-28
        // (tmp/probe-vod.mjs, real Chrome, box 636x353 the whole time): reps
        // reported `played=284x160` — the ENCODED size, not the layout, which is
        // why it looked like a CSS bug and was not one. The panel's own height
        // lands 4-8 px short of the rung it was snapped to, so the player paid a
        // quarter of the resolution for a rounding difference.
        // `measurePlayerHeightCap` already snaps with a 48 px tolerance (353 ->
        // 360), so its answer is the honest ceiling; `syncPreviewLevels` pushes
        // that to `autoLevelCapping`.
        capLevelToPlayerSize: false,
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
        testBandwidth: false,
        ...twitchAdBlockHlsConfig({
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
        }),
        ...(previewIsLiveRef.current ? {
          liveSyncDuration: 3,
          liveMaxLatencyDuration: 10,
          liveDurationInfinity: true,
          maxLiveSyncPlaybackRate: 1.5,
        } : {}),
        startPosition: previewIsLiveRef.current
          ? -1
          : (previewPendingSeekSecRef.current ?? previewTrimStartRef.current),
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
      });
      previewHlsRef.current = hls;
      setHlsRef(hls);
      hls.attachMedia(video);
      let networkRetries = 0;
      let urlRefreshTried = false;
      const sid = previewSessionId;
      const loadPlayback = () => {
        if (cancelled) return;
        hls.loadSource(playbackUrl);
      };
      // Load the manifest in the same tick as attachMedia. hls.js accepts either
      // order, and the two-frame wait cost a full frame (60-150 ms at 90 % CPU) on
      // the click path. The live popup already loads immediately
      // (LivePlayerPopup.tsx:1361).
      loadPlayback();
      let levelsInitialized = false;
      let maxMenuHeight = 0;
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
      const syncPreviewLevels = (levels = hls.levels, applyDefault = false) => {
        const { mapped, defaultIndex } = resolveHlsPreviewLevels(levels, {
          initialHeight: initialHlsHeight,
          fallbackHeights,
          allowHeights,
        });
        if (!mapped.length) return;
        const maxH = Math.max(0, ...mapped.map((m) => m.height));
        const grew = maxH > maxMenuHeight;
        if (grew) maxMenuHeight = maxH;
        setPreviewLevels(mapped);
        // While the first frame has not been shown, the load target is the
        // CHEAPEST rung the ladder offers (`mapped[0]` is sorted cheapest
        // first); the default the box deserves is applied the moment playback
        // starts. See `previewFirstFrameSeenRef`.
        const targetIndex = previewFirstFrameSeenRef.current ? defaultIndex : 0;
        if (!levelsInitialized || applyDefault || grew) {
          levelsInitialized = true;
          const hlsIndex = mapped[targetIndex]?.index ?? mapped[defaultIndex]?.index ?? defaultIndex;
          if (hls.levels.length > 0 && hlsIndex >= 0 && hlsIndex < hls.levels.length) {
            hls.loadLevel = hlsIndex;
            // The ceiling hls.js's own ABR must respect. `loadLevel` alone is a
            // one-shot pick: the next bandwidth sample can move below it, and with
            // `capLevelToPlayerSize` off nothing else bounds the top.
            hls.autoLevelCapping = hlsIndex;
          }
          syncPreviewHlsLevels(mapped, targetIndex);
          const picked = mapped[targetIndex];
          if (picked?.height) previewAppliedHeightRef.current = picked.height;
        }
      };

      // Called once the first frame is on screen: apply the captured default
      // rung (the one the player box and the session's own height ask for).
      previewApplyDefaultLevelRef.current = () => {
        previewFirstFrameSeenRef.current = true;
        syncPreviewLevels(hls.levels, true);
      };

      hls.on(Hls.Events.MANIFEST_PARSED, (_event, data) => {
        syncPreviewLevels(data.levels ?? hls.levels, true);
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
      });
      hls.on(Hls.Events.LEVELS_UPDATED, () => {
        syncPreviewLevels(hls.levels);
      });
      video.addEventListener('canplay', onCanPlay, { once: true });
      // HOW LONG DOES A FATAL COST? (§144 residual)
      //
      // The recovery path retries with `networkRetries * 500` backoff, then a URL
      // refresh, then gives up. Nothing measured the gap in between, so "the
      // recreate is fast" and "the recreate costs 6 s of black" both looked the
      // same in a gate run - the soak only sees the clock freeze, never the cause.
      // `hls_fatal` / `hls_recovered_after_fatal` bracket it, per fatal, with the
      // count so a retry storm is visible instead of averaging away.
      let fatalCount = 0;
      // The recovery mark is attached per fatal; without a handle it outlives the
      // effect (`cleanup()` cannot remove an anonymous listener) and the NEXT
      // preview's `playing` would report a recovery for a session that never
      // recovered. Keep the handle, drop it in `cleanup`, and capture `n` at
      // attach time so two listeners cannot both print the latest count.
      let fatalPlaying: (() => void) | null = null;
      hls.on(Hls.Events.ERROR, (_event, data) => {
        const status = data?.response?.code;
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
                  hls.loadSource(playbackUrl);
                  hls.startLoad();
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
                  hls.loadSource(playbackUrl);
                  hls.startLoad();
                })
                .catch((err: unknown) => {
                  setError(err instanceof Error ? err.message : t('Preview playback failed — try again'));
                  setPreviewVideoLoading(false);
                  previewStartedRef.current = false;
                  markPreviewError(previewPageUrl, 'playback');
                  previewStartTimeoutRef.current?.settle();
                  hls.destroy();
                  previewHlsRef.current = null;
                });
              break;
            }
            setError(t('Preview playback failed — try again'));
            setPreviewVideoLoading(false);
            previewStartedRef.current = false;
            markPreviewError(previewPageUrl, 'playback');
            previewStartTimeoutRef.current?.settle();
            hls.destroy();
            previewHlsRef.current = null;
            break;
          case Hls.ErrorTypes.MEDIA_ERROR:
            hls.recoverMediaError();
            break;
          default:
            setError(t('Preview playback failed — try again'));
            setPreviewVideoLoading(false);
            previewStartedRef.current = false;
            markPreviewError(previewPageUrl, 'playback');
            previewStartTimeoutRef.current?.settle();
            hls.destroy();
            previewHlsRef.current = null;
            break;
        }
      });
      cleanup = () => {
        sessionGoneRef.current = null;
        if (fatalPlaying) video.removeEventListener('playing', fatalPlaying);
        video.removeEventListener('canplay', onCanPlay);
        video.removeEventListener('playing', clearStallUi);
        try {
          hls.stopLoad();
          hls.detachMedia();
          hls.destroy();
        } catch {
          /* ignore */
        }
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

  const pauseAllExplorePopups = useCallback(() => {
    explorePauseMapRef.current.forEach((pause) => pause());
  }, []);

  const registerExplorePause = useCallback((id: string, pause: () => void) => {
    explorePauseMapRef.current.set(id, pause);
  }, []);

  const unregisterExplorePause = useCallback((id: string) => {
    explorePauseMapRef.current.delete(id);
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
    explorePauseMapRef.current.delete(id);
    dropPopupZ(id);
    setFrameCellContents((prev) => prev.map((cell) => (cell?.kind === 'explore' && cell.id === id ? null : cell)));
    setExplorePopups((prev) => prev.filter((p) => p.id !== id));
  }, [dropPopupZ]);
  const openExplorePlayer = useCallback((v: ListedChannelVideo) => {
    // Synthetic watchdog ids have no real video — nothing to preview.
    // (platform arrives capitalized as 'YouTube'; compare case-insensitively.)
    if ((v.platform || '').toLowerCase() === 'youtube' && isSyntheticArchiveId(v.id)) return;
    notePreviewGesture();
    pauseAllExplorePopups();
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
          explorePauseMapRef.current.delete(entry.id);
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
  }, [pauseAllExplorePopups, bringPopupToFront, channelContentFilter]);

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
    pauseAllExplorePopups();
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
          explorePauseMapRef.current.delete(entry.id);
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
  }, [pauseAllExplorePopups, bringPopupToFront, searchOpenCounts]);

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
        const s = await apiGetShared<AppSettings>('/api/settings');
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

  // ── Refresh downloads ──

  const refreshDownloads = useCallback(async () => {
    try {
      const data = await apiGet<DownloadsResponse>('/api/downloads');
      const pending = pendingRemovalIdsRef.current;
      const withoutPending = (list: DownloadState[] | undefined) =>
        (list || []).filter((d) => !pending.has(d.download_id));
      setQueueDownloads(withoutPending(data.queue));
      setRecentDownloads(withoutPending(data.recent));
      setHistoryDownloads(withoutPending(data.history));
    } catch {}
  }, []);

  const hideDownloadOptimistic = useCallback((id: string) => {
    pendingRemovalIdsRef.current.add(id);
    setHistoryDownloads((prev) => prev.filter((d) => d.download_id !== id));
    setRecentDownloads((prev) => prev.filter((d) => d.download_id !== id));
    setQueueDownloads((prev) => prev.filter((d) => d.download_id !== id));
    setSelectedHistoryIds((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
    setSelectedRecentIds((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
    setSelectedQueueIds((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
  }, []);

  const finishDownloadRemoval = useCallback((id: string, ok: boolean) => {
    pendingRemovalIdsRef.current.delete(id);
    if (!ok) void refreshDownloads();
  }, [refreshDownloads, ensureDownloadFolder, settings?.download_transcript_sidecar]);

  const requestDownloadRemoval = useCallback((id: string) => {
    hideDownloadOptimistic(id);
    void apiPost(`/api/download/${id}/remove`, {})
      .then(() => finishDownloadRemoval(id, true))
      .catch((err: unknown) => {
        const msg = err instanceof Error ? err.message : t('Failed to remove download');
        setError(msg);
        finishDownloadRemoval(id, false);
      });
  }, [hideDownloadOptimistic, finishDownloadRemoval]);

  const activeDownloadIds = useMemo(
    () => queueDownloads
      .filter((d) => !d.download_id.startsWith('pending_'))
      .filter((d) => !['Paused', 'Failed', 'Cancelled', 'Interrupted'].includes(d.status))
      .map((d) => d.download_id),
    [queueDownloads],
  );

  const handleDownloadSseEvent = useCallback((id: string, event: { type: string; data: unknown }) => {
    setQueueDownloads((prev) =>
      prev.map((dl) => (dl.download_id === id ? applyDownloadSseEvent(dl, event) : dl)),
    );
  }, []);

  const handleDownloadTerminal = useCallback(() => {
    void refreshDownloads();
  }, [refreshDownloads]);

  useDownloadStreams(activeDownloadIds, handleDownloadSseEvent, handleDownloadTerminal);

  useEffect(() => {
    if (activeDownloadIds.length === 0) return;
    // Per-download SSE already carries every progress and terminal event
    // (`handleDownloadSseEvent` / `handleDownloadTerminal`), so this is a
    // RECONCILE for a missed event, not the live feed. At 2.5 s it refetched
    // the whole /api/downloads list and re-rendered the queue with fresh array
    // identities while the SSE was delivering the same rows (audit
    // 2026-11-01, P2). Slow it down and stop it while the tab is hidden.
    const timer = window.setInterval(() => {
      if (document.hidden) return;
      void refreshDownloads();
    }, 10000);
    return () => window.clearInterval(timer);
  }, [activeDownloadIds.length, refreshDownloads]);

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

  // ── Cancel download ──

  const handleCancel = useCallback(async (id: string) => {
    try {
      await apiPost(`/api/download/${id}/cancel`, {});
    } catch (err: any) {
      setError(err.message || t('Failed to cancel download'));
    }
    refreshDownloads();
  }, [refreshDownloads]);

  const handlePause = useCallback(async (id: string) => {
    try {
      await apiPost(`/api/download/${id}/pause`, {});
    } catch (err: any) {
      setError(err.message || t('Failed to pause download'));
    }
    refreshDownloads();
  }, [refreshDownloads]);

  const handleResume = useCallback(async (id: string) => {
    try {
      await apiPost(`/api/download/${id}/resume`, {});
    } catch (err: any) {
      setError(err.message || t('Failed to resume download'));
    }
    refreshDownloads();
  }, [refreshDownloads]);

  const handleDeleteHistory = useCallback((id: string) => {
    if (!window.confirm(t('Remove this download from history? The file on disk will also be deleted.'))) return;
    requestDownloadRemoval(id);
  }, [requestDownloadRemoval]);

  const handleRemoveFromQueue = useCallback(async (id: string) => {
    if (!window.confirm(t('Remove this download from the queue? Any partial file on disk will also be deleted.'))) return;
    requestDownloadRemoval(id);
  }, [requestDownloadRemoval]);

  const toggleQueueSelection = useCallback((id: string) => {
    setSelectedQueueIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);

  const toggleHistorySelection = useCallback((id: string) => {
    setSelectedHistoryIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);

  const toggleRecentSelection = useCallback((id: string) => {
    setSelectedRecentIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);

  const handleBulkDeleteRecent = useCallback(() => {
    if (selectedRecentIds.size === 0) return;
    if (!window.confirm(t('Remove {count} download(s) from recent? Files on disk will also be deleted.', { count: selectedRecentIds.size }))) return;
    const ids = [...selectedRecentIds];
    setSelectedRecentIds(new Set());
    ids.forEach((id) => requestDownloadRemoval(id));
  }, [selectedRecentIds, requestDownloadRemoval]);

  const handleBulkDeleteQueue = useCallback(() => {
    if (selectedQueueIds.size === 0) return;
    if (!window.confirm(t('Remove {count} download(s) from the queue? Partial files on disk will also be deleted.', { count: selectedQueueIds.size }))) return;
    const ids = [...selectedQueueIds];
    setSelectedQueueIds(new Set());
    ids.forEach((id) => requestDownloadRemoval(id));
  }, [selectedQueueIds, requestDownloadRemoval]);

  const handleBulkDeleteHistory = useCallback(() => {
    if (selectedHistoryIds.size === 0) return;
    if (!window.confirm(t('Remove {count} download(s) from history? Files on disk will also be deleted.', { count: selectedHistoryIds.size }))) return;
    const ids = [...selectedHistoryIds];
    setSelectedHistoryIds(new Set());
    ids.forEach((id) => requestDownloadRemoval(id));
  }, [selectedHistoryIds, requestDownloadRemoval]);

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

  useEffect(() => {
    void refreshDownloads();
  }, [refreshDownloads]);

  // Refresh queue when opening the tab
  useEffect(() => {
    if (tab !== 'queue') return;
    refreshDownloads();
  }, [tab, refreshDownloads]);

  // ── Channel browsing (localStorage) ──

  type ChannelVodsResponse = {
    videos: ChannelVideo[];
    channel: string;
    platforms: string[];
    content?: 'vods';
    days: number;
    per_platform_errors?: Record<string, string>;
    refreshing?: boolean;
    /** True when deeper pages exist — show-more keeps fetching. */
    has_more?: boolean;
    /** 1-based page served (echo of the request). */
    page?: number;
  };

  type ChannelClipsResponse = {
    clips: ChannelVideo[];
    channel: string;
    platforms: string[];
    content?: 'clips';
    per_platform_errors?: Record<string, string>;
    has_more?: boolean;
    page?: number;
  };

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

  const channelRefreshInFlightRef = useRef<Set<string>>(new Set());
  const channelRefreshPromisesRef = useRef<Map<string, Promise<void>>>(new Map());
  // One scheduled silent follow-up per (channel, mode): the backend serves
  // a stale index instantly and refreshes in the background; this timer
  // pulls the merged +1 back once the delta lands.
  const channelFollowupRef = useRef<Set<string>>(new Set());

  const clearChannelRefreshFlight = useCallback((channelId: string, mode?: ChannelContentFilter) => {
    // Flight keys are built from the BACKEND content (refreshChannel), so a
    // `shorts` clear must translate to `clips` or it would miss the in-flight
    // request it is meant to cancel.
    const modes = mode ? [backendContentForFilter(mode)] : (['vods', 'clips', 'streams'] as const);
    for (const m of modes) {
      const prefix = `${channelId}:${m}`;
      channelRefreshInFlightRef.current.delete(prefix);
      channelRefreshPromisesRef.current.delete(prefix);
      // Show-more flights share the (channel, mode) scope — a forced refresh
      // must supersede any in-flight page fetch too.
      for (const k of channelRefreshInFlightRef.current) {
        if (k.startsWith(`${prefix}:page:`)) channelRefreshInFlightRef.current.delete(k);
      }
      for (const k of channelRefreshPromisesRef.current.keys()) {
        if (k.startsWith(`${prefix}:page:`)) channelRefreshPromisesRef.current.delete(k);
      }
    }
  }, []);

  const refreshChannel = useCallback(async (
    channelId: string,
    channelOverride?: SavedChannel,
    contentMode?: ChannelContentFilter,
    opts?: { incremental?: boolean; silent?: boolean; force?: boolean; page?: number },
  ) => {
    const ch = channelOverride ?? savedChannelsRef.current.find((c) => c.id === channelId);
    if (!ch) return;
    const mode = contentMode ?? channelContentFilter;
    const incremental = opts?.incremental ?? false;
    // Show-more fetch: page N>1 of the current mode. Unlike a full refresh it
    // must not reset visible limits, prune cached rows, or show the spinner.
    const requestedPage = opts?.page ?? 1;
    const pageFetch = requestedPage > 1;
    const pageNum = pageFetch ? requestedPage : 1;
    const silent = opts?.silent ?? false;
    // Only bust the cache on explicit forced refresh — non-forced refreshes
    // must hit the backend's 90s in-memory channel cache.
    const cacheBust = opts?.force ? `&_t=${Date.now()}` : '';
    // Page fetches dedupe per (channel, mode, page): rapid Show-more clicks
    // must not fire N concurrent copies of the same page, and a slow older
    // page must not interleave with a newer one (see stalePageResponse).
    // Keyed by the BACKEND content, not the UI filter: `shorts` and `clips`
    // hit the same endpoint, so they must share one in-flight request instead
    // of racing two identical fetches.
    const backendMode = backendContentForFilter(mode);
    const flightKey = pageFetch ? `${channelId}:${backendMode}:page:${pageNum}` : `${channelId}:${backendMode}`;

    if (opts?.force) {
      clearChannelRefreshFlight(channelId, backendMode);
    }

    if (!incremental) {
      const pending = channelRefreshPromisesRef.current.get(flightKey);
      if (pending) return pending;
    }

    const task = (async () => {
    if (!incremental) channelRefreshInFlightRef.current.add(flightKey);

    if (!incremental && !pageFetch && !silent) {
      updateChannel(channelId, { loading: true });
      resetChannelListPaging();
    }
    const errs: Record<string, string> = {};
    const incoming: ChannelVideo[] = [];
    const attempted: Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>> = {};
    // Per-platform backend has_more for this fetch (vods/streams only; the
    // clips request returns one merged answer).
    const pageHasMore: Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>> = {};

    // Always fetch both platforms; Kick/Twitch toggles only filter the display.
    const wantKick = true;
    const wantTwitch = true;
    const wantYoutube = true;

    try {
      // `shorts` and `clips` share ONE backend request (the clips payload is a
      // merge of the YouTube shorts playlist with the Twitch/Kick clip crawls),
      // so both take this branch and are split on arrival — see
      // channelContentFilter.ts RULE 2.
      if (isClipLikeFilter(mode)) {
        const slug = ch.kickSlug?.trim() || ch.twitchSlug?.trim() || ch.youtubeSlug?.trim() || '';
        const clipPlatforms = ['Kick', 'Twitch'];
        if (ch.youtubeSlug?.trim()) clipPlatforms.push('YouTube');
        // Shorts have no Range control of their own, so inheriting the Clips
        // era window (default "Today") would leave the Shorts tab showing only
        // today's rows and read as an empty channel. Shorts therefore always
        // fetch the full window (days=0 => All) and sort by date.
        const shortsMode = mode === 'shorts';
        const params = new URLSearchParams({
          platforms: clipPlatforms.join(','),
          limit: String(CHANNEL_CLIP_FETCH_LIMIT),
          page: String(pageNum),
          days: String(shortsMode ? 0 : clipRangeDays),
          min_days: String(shortsMode ? 0 : clipRangeMinDays),
          sort: shortsMode ? 'date' : clipSort,
          kick_slug: ch.kickSlug,
          twitch_login: ch.twitchSlug,
          youtube_slug: ch.youtubeSlug,
        });
        if (slug) params.set('url', slug);
        let clipsMore = false;
        let clipsPage = pageNum;
        try {
          let data: ChannelClipsResponse;
          try {
            data = await apiGet<ChannelClipsResponse>(`/api/channel/clips?${params}${cacheBust}`);
          } catch (clipErr: unknown) {
            const msg = clipErr instanceof Error ? clipErr.message : '';
            if (!msg.includes('Clips API not on server') && !msg.includes('Clips API unavailable')) {
              throw clipErr;
            }
            params.set('content', 'clips');
            data = await apiGet<ChannelClipsResponse>(`/api/channel/videos?${params}${cacheBust}`);
          }
          if (data.content && data.content !== 'clips') {
            errs.Kick = IS_DEV_UI
              ? 'Clips API unavailable — restart with npm run dev'
              : 'Clips API unavailable — reopen VOD.RIP';
            errs.Twitch = errs.Kick;
          } else {
            incoming.push(...(data.clips ?? (data as unknown as ChannelVodsResponse).videos ?? []).map(mapApiChannelItem));
            for (const [platform, pe] of Object.entries(data.per_platform_errors ?? {})) {
              if (pe && !isHiddenChannelPlatformError(pe)) errs[platform] = pe;
            }
            clipsMore = Boolean(data.has_more);
            if (typeof data.page === 'number' && data.page > 0) clipsPage = data.page;
          }
        } catch (err: unknown) {
          const msg = err instanceof Error ? err.message : 'Failed to fetch clips';
          errs.Kick = msg;
          errs.Twitch = msg;
          if (ch.kickSlug?.trim()) attempted.Kick = true;
          if (ch.twitchSlug?.trim()) attempted.Twitch = true;
          if (ch.youtubeSlug?.trim()) attempted.YouTube = true;
        }
        if (ch.kickSlug?.trim() && !attempted.Kick) attempted.Kick = true;
        if (ch.twitchSlug?.trim() && !attempted.Twitch) attempted.Twitch = true;
        if (ch.youtubeSlug?.trim() && !attempted.YouTube) attempted.YouTube = true;
        const latest = savedChannelsRef.current.find((c) => c.id === channelId) ?? ch;
        const clipVideos = mergeClipLists(latest.clipVideos ?? [], incoming);
        if (incremental) {
          updateChannel(channelId, {
            clipVideos,
            updatedAt: new Date().toISOString(),
          });
        } else if (pageFetch) {
          // A newer page already landed — a slow out-of-order response must
          // not regress the cursor (see stalePageResponse).
          if (stalePageResponse(pageNum, latest.clipPage)) return;
          // Every platform errored → keep the previous hasMore so Show-more
          // stays available (a failed page must not look like the backend
          // ran dry until a full refresh).
          const clipHasMore = incoming.length === 0 && Object.keys(errs).length > 0
            ? (latest.clipHasMore ?? false)
            : clipsMore;
          updateChannel(channelId, {
            clipVideos,
            clipErrors: { ...(latest.clipErrors ?? {}), ...errs },
            clipPage: clipsPage,
            clipHasMore,
            updatedAt: new Date().toISOString(),
          });
        } else {
          const prevClipErrors = latest.clipErrors ?? {};
          const clipPlatformsFetched = mergeClipPlatformsFetched(
            latest.clipPlatformsFetched ?? {},
            ch,
            incoming,
            errs,
            attempted,
          );
          updateChannel(channelId, {
            clipVideos,
            clipErrors: { ...prevClipErrors, ...errs },
            clipsFetched: Object.values(clipPlatformsFetched).some(Boolean),
            clipPlatformsFetched,
            clipPage: clipsPage,
            clipHasMore: clipsMore,
            loading: false,
            updatedAt: new Date().toISOString(),
          });
        }
      } else if (mode === 'streams') {
        const limit = incremental ? CHANNEL_INCREMENTAL_LIMIT : CHANNEL_FETCH_LIMIT;
        if (ch.youtubeSlug?.trim()) {
          const params = new URLSearchParams({
            platforms: 'YouTube',
            content: 'streams',
            youtube_slug: ch.youtubeSlug,
            url: ch.youtubeSlug,
            limit: String(limit),
            page: String(pageNum),
            days: '0',
            kick_slug: ch.kickSlug,
            twitch_login: ch.twitchSlug,
          });
          try {
            const data = await apiGet<ChannelVodsResponse>(`/api/channel/videos?${params}${cacheBust}`);
            attempted.YouTube = true;
            incoming.push(...(data.videos ?? []).map(mapApiChannelItem));
            delete errs.YouTube;
            pageHasMore.YouTube = Boolean(data.has_more);
            const pe = data.per_platform_errors?.YouTube;
            if (pe && !isHiddenChannelPlatformError(pe)) errs.YouTube = pe;
          } catch (err: unknown) {
            attempted.YouTube = true;
            errs.YouTube = err instanceof Error ? err.message : 'Failed to fetch YouTube stream VODs';
          }
        } else if (wantYoutube) {
          errs.YouTube = 'YouTube channel is required';
        }
        const latest = savedChannelsRef.current.find((c) => c.id === channelId) ?? ch;
        // No prune here: the vods fetch owns the YouTube slice (it merges
        // /videos + /streams), so replacing it with streams-only would drop
        // regular uploads from state on every VODs-tab visit.
        const vodVideos = mergeVodLists(latest.vodVideos ?? [], incoming);
        const anyMore = Boolean(pageHasMore.YouTube);
        if (incremental) {
          updateChannel(channelId, {
            vodVideos,
            updatedAt: new Date().toISOString(),
          });
        } else if (pageFetch) {
          // A newer page already landed — ignore the stale response (see
          // stalePageResponse).
          if (stalePageResponse(pageNum, latest.streamPage)) return;
          // Fetch errored entirely → keep the previous hasMore (P2-2).
          const streamHasMore = incoming.length === 0 && Object.keys(errs).length > 0
            ? (latest.streamHasMore ?? false)
            : anyMore;
          updateChannel(channelId, {
            vodVideos,
            vodErrors: { ...(latest.vodErrors ?? {}), ...errs },
            streamPage: pageNum,
            streamHasMore,
            updatedAt: new Date().toISOString(),
          });
        } else {
          updateChannel(channelId, {
            vodVideos,
            vodErrors: { ...(latest.vodErrors ?? {}), ...errs },
            streamsFetched: !ch.youtubeSlug?.trim()
              || incoming.some((v) => v.content_kind === 'stream')
              || Boolean(errs.YouTube),
            streamPage: pageNum,
            streamHasMore: anyMore,
            loading: false,
            updatedAt: new Date().toISOString(),
          });
        }
      } else {
        const limit = incremental ? CHANNEL_INCREMENTAL_LIMIT : CHANNEL_FETCH_LIMIT;
        let anyRefreshing = false;
        const vodTasks: Promise<void>[] = [];
        const fetchVods = async (platform: 'Kick' | 'Twitch' | 'YouTube', slug: string) => {
          if (!slug?.trim()) return;
          const params = new URLSearchParams({
            url: slug,
            limit: String(limit),
            page: String(pageNum),
            days: '0',
            platforms: platform,
            content: 'vods',
            kick_slug: ch.kickSlug,
            twitch_login: ch.twitchSlug,
            youtube_slug: ch.youtubeSlug,
            force: opts?.force ? '1' : '',
          });
          try {
            const data = await apiGet<ChannelVodsResponse>(`/api/channel/videos?${params}${cacheBust}`);
            attempted[platform] = true;
            incoming.push(...(data.videos ?? []).map(mapApiChannelItem));
            delete errs[platform];
            pageHasMore[platform] = Boolean(data.has_more);
            if (data.refreshing) anyRefreshing = true;
            const pe = data.per_platform_errors?.[platform];
            if (pe && !isHiddenChannelPlatformError(pe)) errs[platform] = pe;
          } catch (err: unknown) {
            attempted[platform] = true;
            errs[platform] = err instanceof Error ? err.message : `Failed to fetch ${platform} VODs`;
          }
        };
        if (wantKick) vodTasks.push(fetchVods('Kick', ch.kickSlug));
        if (wantTwitch) vodTasks.push(fetchVods('Twitch', ch.twitchSlug));
        if (wantYoutube) vodTasks.push(fetchVods('YouTube', ch.youtubeSlug));
        if (!wantKick) delete errs.Kick;
        if (!wantTwitch) delete errs.Twitch;
        if (!wantYoutube) delete errs.YouTube;
        await Promise.all(vodTasks);
        const latest = savedChannelsRef.current.find((c) => c.id === channelId) ?? ch;
        const prunePlatforms: string[] = [];
        if (!incremental && !pageFetch) {
          for (const p of ['Kick', 'Twitch', 'YouTube'] as const) {
            if (attempted[p] && !errs[p] && incoming.some((v) => v.platform === p)) prunePlatforms.push(p);
          }
        }
        const vodVideos = mergeVodLists(latest.vodVideos ?? [], incoming,
          prunePlatforms.length ? { prunePlatforms } : undefined);
        const anyMore = Object.values(pageHasMore).some(Boolean);
        const scheduleRefreshingFollowup = () => {
          if (!anyRefreshing) return;
          const followKey = `${channelId}:${mode}`;
          if (channelFollowupRef.current.has(followKey)) return;
          channelFollowupRef.current.add(followKey);
          window.setTimeout(() => {
            channelFollowupRef.current.delete(followKey);
            refreshChannel(channelId, ch, mode, { incremental: true, silent: true }).catch(() => {});
          }, 6000);
        };
        if (incremental) {
          updateChannel(channelId, {
            vodVideos,
            updatedAt: new Date().toISOString(),
          });
          scheduleRefreshingFollowup();
        } else if (pageFetch) {
          // Show-more page: append-only (no prune), advance the cursor. A
          // stale response (a newer page already landed) is ignored — see
          // stalePageResponse.
          if (stalePageResponse(pageNum, latest.vodPages)) return;
          // Every platform errored → keep the previous hasMore so Show-more
          // stays available (P2-2).
          const vodHasMore = incoming.length === 0 && Object.keys(errs).length > 0
            ? (latest.vodHasMore ?? false)
            : anyMore;
          updateChannel(channelId, {
            vodVideos,
            vodErrors: { ...(latest.vodErrors ?? {}), ...errs },
            vodPages: pageNum,
            vodHasMore,
            updatedAt: new Date().toISOString(),
          });
        } else {
          const vodPlatformsFetched = mergeVodPlatformsFetched(
            latest.vodPlatformsFetched ?? {},
            ch,
            incoming,
            errs,
            attempted,
          );
          updateChannel(channelId, {
            vodVideos,
            vodErrors: errs,
            vodPlatformsFetched,
            // The vods fetch now merges the /streams tab, so a successful
            // YouTube fetch with stream rows satisfies the streams cache —
            // otherwise the prefetch effect would re-fetch content=streams
            // and prune the merged uploads+streams list down to streams.
            streamsFetched: !ch.youtubeSlug?.trim()
              || incoming.some((v) => v.content_kind === 'stream')
              || Boolean(errs.YouTube),
            vodPages: pageNum,
            vodHasMore: anyMore,
            loading: false,
            updatedAt: new Date().toISOString(),
          });
          // Backend served an index while refreshing in the background.
          // Poll from both the initial request and each silent follow-up so a
          // cold YouTube channel cannot remain permanently empty.
          scheduleRefreshingFollowup();
        }
      }

    } finally {
      if (!incremental) {
        channelRefreshInFlightRef.current.delete(flightKey);
        channelRefreshPromisesRef.current.delete(flightKey);
        if (!silent) {
          updateChannel(channelId, { loading: false });
        }
      }
    }
    })();

    if (!incremental) {
      channelRefreshPromisesRef.current.set(flightKey, task);
    }
    return task;
  }, [updateChannel, channelContentFilter, clipRangeDays, clipRangeMinDays, clipSort, resetChannelListPaging, clearChannelRefreshFlight]);

  const refreshChannelRef = useRef(refreshChannel);
  refreshChannelRef.current = refreshChannel;

  const channelFiltersRef = useRef({
    channelContentFilter,
    kickEnabled,
    twitchEnabled,
    youtubeEnabled,
  });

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

    // Persist the latest filter choices to localStorage regardless of
    // whether a fetch happens (matches the prior behaviour).
    channelFiltersRef.current = { channelContentFilter, kickEnabled, twitchEnabled, youtubeEnabled };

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
    if (ch.loading) return;

    const hasCache = channelHasCachedContent(ch, mode, effectiveKickEnabled, effectiveTwitchEnabled, effectiveYoutubeEnabled);
    void refreshChannelRef.current(selectedChannelId, undefined, mode, {
      silent: hasCache,
      force: !hasCache,
      incremental: hasCache,
    });
  }, [channelContentFilter, effectiveKickEnabled, effectiveTwitchEnabled, effectiveYoutubeEnabled, selectedChannelId]);

  // Re-fetch when the user picks a new clip range or sort — only on the Clips tab.
  useEffect(() => {
    if (channelContentFilter !== 'clips') return;
    if (!channelUiPersistReadyRef.current || !selectedChannelId) return;
    const ch = savedChannelsRef.current.find((c) => c.id === selectedChannelId);
    if (!ch) return;
    void refreshChannelRef.current(selectedChannelId, undefined, 'clips', {
      silent: false,
      force: true,
    });
  }, [clipRangeDays, clipRangeMinDays, clipSort, channelContentFilter, selectedChannelId]);

  // prefetch YouTube stream-tab VODs while user is on Videos/Shorts
  useEffect(() => {
    if (!selectedChannelId) return;
    const ch = savedChannelsRef.current.find((c) => c.id === selectedChannelId);
    if (!ch?.youtubeSlug?.trim()) return;
    if (!channelStreamsMissing(ch, true)) return;
    void refreshChannelRef.current(selectedChannelId, undefined, 'streams', { silent: true });
  }, [selectedChannelId]);

  useEffect(() => {
    // Only `streams` is YouTube-only, so only `streams` is reset when YouTube
    // is not the sole platform. `shorts` is deliberately NOT reset: separating
    // Shorts from Clips in multi-platform mode is the whole point of the
    // filter, and falling back to `vods` here would undo it.
    if (channelContentFilter === 'streams' && !youtubePlatformOnly) {
      setChannelContentFilter('vods');
    }
  }, [channelContentFilter, youtubePlatformOnly]);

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
  const runIncrementalChannelSync = useCallback((maxInFlight: number = syncMaxInFlight()) => {
    if (incrementalSyncDoneRef.current) return;
    incrementalSyncDoneRef.current = true;
    // Never-loaded (just-added) channels first so a newly added channel's
    // VODs/clips/streams fetch ahead of the older backlog - the same priority
    // the archive scheduler applies to new channels.
    const channels = orderChannelsForSync(loadSavedChannels());
    const tasks: Array<() => Promise<unknown>> = [];
    channels.forEach((c) => {
      tasks.push(() => refreshChannelRef.current(c.id, c, 'vods', { silent: true, incremental: true }));
      tasks.push(() => refreshChannelRef.current(c.id, c, 'clips', { silent: true, incremental: true }));
      // Stream VODs need the same incremental sync - without it the VODs tab
      // goes stale after the first full fetch and never shows new streams.
      if (c.youtubeSlug?.trim()) {
        tasks.push(() => refreshChannelRef.current(c.id, c, 'streams', { silent: true, incremental: true }));
      }
    });
    // cap the sync's concurrency (browser limits ~6 connections per
    // host) - firing the whole grid at once saturates the pool and starves
    // the preview player's manifest fetch past hls.js's 10s timeout. The grid
    // fills in the background; the preview must never wait on it.
    let cursor = 0;
    const runNext = (): void => {
      if (cursor >= tasks.length) return;
      const task = tasks[cursor++];
      void Promise.resolve(task()).finally(runNext);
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
    if (previewOpen || livePopups.length > 0) return;
    const id = window.setTimeout(
      () => runIncrementalChannelSync(CHANNEL_STARTUP_SYNC_IN_FLIGHT),
      CHANNEL_STARTUP_SYNC_DELAY_MS,
    );
    return () => window.clearTimeout(id);
  }, [runIncrementalChannelSync, previewOpen, livePopups.length]);

  // Opening the Channels tab still syncs immediately - a late tab switch must
  // not wait out the startup delay, and the shared guard above makes the two
  // paths idempotent.
  useEffect(() => {
    if (tab !== 'channels') return;
    runIncrementalChannelSync();
  }, [tab, runIncrementalChannelSync]);

  // Warm YouTube preview cache for the top N long-form URLs of every channel
  // (VODs + stream VODs only — shorts/clips are cheap to extract on click and
  // don't justify background warm traffic). Runs while the Channels tab is
  // open so app startup stays quiet — the cache is only needed once the user
  // starts browsing channels.
  const warmedUrlsRef = useRef<Set<string>>(new Set());
  const warmingUrlsRef = useRef<Set<string>>(new Set());
  const warmBatchChainRef = useRef<Promise<void>>(Promise.resolve());
  // How many live popups are on screen RIGHT NOW, readable from a chained
  // callback that was created when there were none.
  const livePopupCountRef = useRef(0);
  useEffect(() => {
    livePopupCountRef.current = livePopups.length;
  }, [livePopups.length]);
  useEffect(() => {
    if (tab !== 'channels') return;
    // A preview owns the box the moment it opens. Measured 2026-10-27 from the
    // page's own resource timeline (tmp/probe-vod.mjs): the VOD click happened
    // while 10-17 /api/preview/warm/batch requests were still chaining past it,
    // and the player's own POST /api/preview/live|session sat at +432....+713 ms
    // with master.m3u8 arriving at +908...+2045 ms — the arm that reports 3.0 s
    // instead of the 0.5 s it costs when it starts first. The same guard the
    // startup sync effect above uses (`previewOpen || livePopups.length`) is
    // applied here: warming grid rows nobody is looking at must never race the
    // thing the owner just clicked. The effect re-arms when the preview closes.
    if (previewOpen || livePopups.length > 0) return;
    const channels = savedChannels;
    if (!channels.length) return;
    const PER_KIND = 3;
    const STAGGER_MS = 100;
    const KINDS = ['vods', 'streams'] as const;
    const queue: string[] = [];
    const seenForBatch = new Set<string>();
    for (const ch of channels) {
      for (const kind of KINDS) {
        // A Short is not warmed as a long VOD: this queue feeds the YouTube
        // resolve/mux path, which is the wrong (and stalling) path for a Short.
        // The other warm effect already excludes Shorts; this one did not.
        const pool = (ch.vodVideos ?? []).slice(0, YOUTUBE_WARM_VOD_LIMIT).filter((v) =>
          kind === 'streams'
            ? v.content_kind === 'stream'
            : v.content_kind !== 'stream' && v.content_kind !== 'clip' && !isShortsVideo(v),
        );
        let kindCount = 0;
        for (const v of pool) {
          const u = v?.url;
          if (!u || !/youtube\.com|youtu\.be/.test(u)
            || warmedUrlsRef.current.has(u) || warmingUrlsRef.current.has(u)
            || seenForBatch.has(u)) continue;
          warmingUrlsRef.current.add(u);
          seenForBatch.add(u);
          queue.push(u);
          if (++kindCount >= PER_KIND) break;
        }
      }
    }
    if (!queue.length) return;

    const sendBatch = (urls: string[]) => {
      const request = warmBatchChainRef.current.then(async () => {
        // Checked at SEND time, not only when the effect armed (measured
        // 2026-10-30): the effect's own guard runs once, and the chain it leaves
        // behind kept firing 11 batches in the 50 ms around a VOD click — 44
        // YouTube resolves racing the thing the owner just clicked. A queued
        // batch is background work whose reason may be gone by the time it runs,
        // so it asks again. The reservations are released either way, or those
        // URLs would never be warmed at all.
        if (previewOpenRef.current || livePopupCountRef.current > 0) {
          for (const u of urls) warmingUrlsRef.current.delete(u);
          return;
        }
        try {
          const response = await fetch('/api/preview/warm/batch', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ urls, prefer_height: 360 }),
            signal: backgroundSignal(),
          });
          if (response.ok) {
            for (const u of urls) {
              warmedUrlsRef.current.add(u);
              warmingUrlsRef.current.delete(u);
            }
          } else {
            for (const u of urls) warmingUrlsRef.current.delete(u);
          }
        } catch (e) {
          for (const u of urls) warmingUrlsRef.current.delete(u);
          console.warn('[warm] fetch failed:', e);
        }
      });
      warmBatchChainRef.current = request;
      return request;
    };

    // One cancellable chain per effect run. New channel data can arrive while
    // a prior chain is alive; the in-flight set prevents duplicate requests.
    let i = 0;
    const BATCH = 4;
    let timer: number | null = null;
    let cancelled = false;
    const tick = () => {
      if (cancelled) return;
      const slice = queue.slice(i, i + BATCH);
      i += BATCH;
      if (!slice.length) return;
      void sendBatch(slice);
      if (i < queue.length) timer = window.setTimeout(tick, STAGGER_MS);
    };
    tick();
    return () => {
      cancelled = true;
      if (timer != null) window.clearTimeout(timer);
      // Unsent URLs were only reserved by this chain; allow the next state
      // snapshot to enqueue them instead of losing them.
      for (const u of queue.slice(i)) warmingUrlsRef.current.delete(u);
    };
  }, [savedChannels, tab, previewOpen, livePopups.length]);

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
    // The poll effect re-runs on this list change, but its first tick fires
    // before the 2s-debounced settings POST reaches the backend (the add race)
    // and the effect may be paused entirely (preview open / other tab). Kick
    // a dedicated fetch that retries once after the POST lands.
    kickChannelLiveStatus(id);
    channelRefreshInFlightRef.current.delete(`${id}:vods`);
    channelRefreshInFlightRef.current.delete(`${id}:clips`);
    channelRefreshInFlightRef.current.delete(`${id}:streams`);
    channelRefreshPromisesRef.current.delete(`${id}:vods`);
    channelRefreshPromisesRef.current.delete(`${id}:clips`);
    channelRefreshPromisesRef.current.delete(`${id}:streams`);
    await refreshChannel(id, entry, 'vods', { force: true });
    if (isClipLikeFilter(channelContentFilter) && (kick || twitch || youtube)) {
      await refreshChannel(id, entry, 'clips');
    }
    if (channelContentFilter === 'streams' && youtube) {
      await refreshChannel(id, entry, 'streams');
    }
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
      displayName: deriveChannelDisplayName(kick, twitch),
      kickSlug: kick,
      twitchSlug: twitch,
      youtubeSlug: youtube,
      ...cleared,
    };
    channelRefreshInFlightRef.current.delete(`${channelId}:vods`);
    channelRefreshInFlightRef.current.delete(`${channelId}:clips`);
    channelRefreshInFlightRef.current.delete(`${channelId}:streams`);
    updateChannel(channelId, updated);
    await refreshChannel(channelId, updated);
  }, [editingChannelLink, savedChannels, updateChannel, refreshChannel]);

  const startEditPlatformSlug = useCallback((channelId: string, platform: 'Kick' | 'Twitch' | 'YouTube') => {
    const ch = savedChannels.find((c) => c.id === channelId);
    if (!ch) return;
    setEditingSlug({ channelId, platform });
    setEditingSlugValue(
      platform === 'Kick' ? ch.kickSlug : platform === 'Twitch' ? ch.twitchSlug : ch.youtubeSlug,
    );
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
    const channelId = editingSlug.channelId;

    setEditingSlug(null);
    setEditingSlugValue('');

    if (slug === prevSlug) return;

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
    const slugPatch = editingSlug.platform === 'Kick'
      ? { kickSlug: slug }
      : editingSlug.platform === 'Twitch'
        ? { twitchSlug: slug }
        : { youtubeSlug: slug };
    const updated: SavedChannel = { ...ch, ...slugPatch, ...cleared };

    channelRefreshInFlightRef.current.delete(`${channelId}:vods`);
    channelRefreshInFlightRef.current.delete(`${channelId}:clips`);
    channelRefreshInFlightRef.current.delete(`${channelId}:streams`);
    updateChannel(channelId, { ...slugPatch, ...cleared });
    await refreshChannel(channelId, updated);
  }, [editingSlug, editingSlugValue, savedChannels, updateChannel, refreshChannel]);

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
  const warmLiveTile = useCallback(async (entry: ChannelLiveStatus['live'][number]) => {
    if (!entry?.url) return;
    if (livePopupsRef.current.some((p) => p.entry.url === entry.url)) return;
    if (liveStripWarmInFlightRef.current.has(entry.url)) return;
    liveStripWarmInFlightRef.current.add(entry.url);
    try {
      const body: { url: string; is_live: boolean; platform?: string; preview_url?: string; preview_height?: number; audio_url?: string } = { url: entry.url, is_live: true };
      if (entry.platform) body.platform = entry.platform;
      if (entry.preview_url) body.preview_url = entry.preview_url;
      if (entry.preview_height) body.preview_height = entry.preview_height;
      if (entry.audio_url) body.audio_url = entry.audio_url;
      await apiPost<PreviewSessionResponse>('/api/preview/live', body, { signal: backgroundSignal() });
    } catch {
      // Best effort: a failed warm must not affect the tile or the strip.
    } finally {
      liveStripWarmInFlightRef.current.delete(entry.url);
    }
  }, []);

  /** Pre-warm a live session on channel hover — the popup consumes it on mount. */
  const prefetchLiveSession = useCallback(async (entry: ChannelLiveStatus['live'][number]) => {
    if (!entry?.url) return;
    // A popup already playing this URL — the popup owns the POST/session, so a
    // hover pre-warm would just duplicate the request and the HLS consumer.
    if (livePopupsRef.current.some((p) => p.entry.url === entry.url)) return;
    // In-flight guard: a hover storm on one channel issues one POST, not N.
    if (livePrefetchInFlightRef.current === entry.url) return;
    // Replace the previous pre-warm. An un-consumed prefetch (one the popup did
    // NOT take) would otherwise linger on the backend as an orphan session, so
    // release it server-side now instead of waiting for its TTL. If a popup owns
    // that URL, only drop the ref — the popup holds the session in sessionRef.
    const prev = liveSessionPrefetchRef.current;
    if (prev && prev.url !== entry.url
      && !livePopupsRef.current.some((p) => p.entry.url === prev.url)) {
      void apiDelete(`/api/preview/session/${prev.session.session_id}`).catch(() => {});
    }
    liveSessionPrefetchRef.current = null;
    livePrefetchInFlightRef.current = entry.url;
    try {
      const body: { url: string; is_live: boolean; platform?: string; preview_url?: string; preview_height?: number; audio_url?: string } = { url: entry.url, is_live: true };
      if (entry.platform) body.platform = entry.platform;
      if (entry.preview_url) body.preview_url = entry.preview_url;
      if (entry.preview_height) body.preview_height = entry.preview_height;
      if (entry.audio_url) body.audio_url = entry.audio_url;
      const res = await apiPost<PreviewSessionResponse>('/api/preview/live', body);
      if (res?.session_id) {
        liveSessionPrefetchRef.current = { url: entry.url, session: res };
      }
    } catch {
      // Best effort — don't break the UI
    } finally {
      if (livePrefetchInFlightRef.current === entry.url) livePrefetchInFlightRef.current = null;
    }
  }, []);

  const openLivePreview = useCallback(async (entry: ChannelLiveStatus['live'][number], entries: ChannelLiveStatus['live'], channelName?: string, channel?: SavedChannel | null): Promise<void> => {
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
    };
    // Dedupe by live URL: clicking a live that already has an open popup
    // FOCUSES the existing one instead of spawning a duplicate popup + a
    // second backend session (mirrors the explore-popup dedup, f189b99d).
    const res = appendLivePopup(livePopupsRef.current, item, MAX_LIVE_POPUPS, (p) => p.entry.url);
    if (res.existing) {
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

  const closeLivePopup = useCallback((id: number) => {
    dropPopupZ(String(id));
    // A live popup can now hold a frame cell — release it or the cell stays
    // occupied by a window that no longer exists.
    unsnapFrameWindow(frameWindowKey('live', String(id)));
    livePopupsRef.current = livePopupsRef.current.filter((p) => p.id !== id);
    setLivePopups(livePopupsRef.current);
  }, [dropPopupZ, unsnapFrameWindow]);

  const removePlatformFromChannel = useCallback((channelId: string, platform: 'Kick' | 'Twitch' | 'YouTube') => {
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
      channelRefreshInFlightRef.current.delete(`${channelId}:vods`);
      channelRefreshInFlightRef.current.delete(`${channelId}:clips`);
      return prev.map((c) => (c.id === channelId ? updated : c));
    });
  }, [selectedChannelId]);

  // ── Load settings ──

  const hydrateSavedChannelsOnce = useCallback((apiChannels?: SavedChannel[] | null) => {
    if (channelsHydratedRef.current) return;
    channelsHydratedRef.current = true;
    const local = loadSavedChannels();
    if (!apiChannels || apiChannels.length === 0) {
      if (local.length > 0) setSavedChannels(local);
      channelsPersistReadyRef.current = true;
      return;
    }
    // Reconcile: the API list already carries the DB-indexed channels merged
    // into saved_channels (see backend get_settings). Local entries win — they
    // hold cached VOD/clips rows and the user's manual ordering — and missing
    // indexed channels are appended. Local-only channels the index does not
    // know (never fetched) are kept too: removing them would discard a
    // channel the user explicitly pinned.
    const byId = new Map(local.map((ch) => [ch.id, ch]));
    const merged: SavedChannel[] = [...local];
    for (const ch of apiChannels) {
      if (byId.has(ch.id)) continue;
      byId.set(ch.id, ch);
      merged.push(ch);
    }
    // Indexed rows that share a platform slug with a local channel would
    // otherwise double-render one row — merge by identity instead.
    const deduped = dedupeSavedChannels(merged);
    setSavedChannels(deduped);
    if (deduped.some((ch) => !local.some((l) => l.id === ch.id))) {
      persistChannels(deduped);
    }
    channelsPersistReadyRef.current = true;
  }, []);
  const loadSettings = useCallback(async () => {
    try {
      const s = await apiGetShared<AppSettings>('/api/settings');
      setSettings(s);
      if (typeof s.channel_kick_enabled === 'boolean') {
        setKickEnabled(s.channel_kick_enabled);
      }
      if (typeof s.channel_twitch_enabled === 'boolean') {
        setTwitchEnabled(s.channel_twitch_enabled);
      }
      if (typeof s.channel_youtube_enabled === 'boolean') {
        setYoutubeEnabled(s.channel_youtube_enabled);
      }
      // Must accept EVERY ChannelContentFilter value, including `shorts`. This
      // used to enumerate clips|vods|streams inline, so a persisted `shorts`
      // was dropped here and the UI silently fell back to `vods` on reload —
      // the filter set fine and then reverted with no visible cause.
      // Extracted so this path is testable: it used to be an inline
      // `isChannelContentFilter(...)` guard buried in this effect, so no test
      // could reach the reload behaviour it exists to protect.
      const persisted = channelFilterFromSettings(s);
      if (persisted) setChannelContentFilter(persisted);
      // ── i18n: honor a saved UI language; on first run (no saved value)
      // seed it from the system language and persist, and seed the caption
      // language (asr_language) from the same family ONLY while it is still
      // the default 'auto' — an explicit user choice is never overridden. ──
      const savedLang = s.ui_language as Lang | '' | undefined;
      if (savedLang === 'en' || savedLang === 'pt-BR' || savedLang === 'es') {
        setLanguage(savedLang);
      } else {
        const detected = detectSystemLanguage();
        setLanguage(detected);
        const seed: Partial<AppSettings> = { ui_language: detected };
        if (!s.asr_language || s.asr_language === 'auto') {
          seed.asr_language = langFamily(detected);
        }
        setSettings((prev) => ({ ...prev, ...seed }));
        void apiPost('/api/settings', seed).catch(() => {});
      }
      hydrateSavedChannelsOnce(
        Array.isArray(s.saved_channels)
          ? s.saved_channels.map((ch) => normalizeSavedChannel(ch as SavedChannel))
          : null,
      );
      if (s.panel_layout) {
        const pl = s.panel_layout as PersistedPanelLayout;
        if (pl.previewPanelWidth && pl.urlAside && pl.main) {
          restorePanelLayout(pl);
        }
      }
    } catch (err: unknown) {
      console.warn('[settings] initial load failed', err);
      if (!settingsRetryScheduledRef.current) {
        // The backend may still be booting when the UI mounts — retry once
        // shortly instead of silently stranding the app on stale settings.
        settingsRetryScheduledRef.current = true;
        window.setTimeout(() => { void loadSettings(); }, 2500);
      } else {
        hydrateSavedChannelsOnce(null);
      }
    } finally {
      channelUiPersistReadyRef.current = true;
      panelLayoutPersistReadyRef.current = true;
    }
  }, [restorePanelLayout, hydrateSavedChannelsOnce]);

  useEffect(() => {
    // THE 3.3 MB PARSE MUST NOT BLOCK THE FIRST PAINT.
    //
    // `/api/settings` is 3 385 559 bytes on this box (measured 2026-10-27 17:4x:
    // 3 518 KB of it is `saved_channels` carrying each channel's clip/VOD catalog),
    // and `res.json()` parses that on the main thread. The live strip does not read
    // a byte of it — it paints from `/api/channels/live-status` alone, by design —
    // yet it was being held behind the parse: the falsifier's startup arm reported
    // `strip at 1 205 ms` while its own page-side stamp put the strip's render in
    // the 200-300 ms range on an idle API, and the arm's resource marks put
    // `settings` at 270→746 ms in the same window (TC-20261027 §33.2).
    //
    // So the initial load waits for the browser to be idle instead of racing the
    // first paint. Nothing on the start view consumes settings synchronously, and
    // every consumer already renders after the fetch resolves — this only moves the
    // work off the paint the owner actually sees.
    // THE PLAYER MODULE IS ON THE CLICK PATH; THE START VIEW MUST WARM IT TOO.
    //
    // `LivePlayerPopup` starts `import('hls.js')` when it opens, and the Channels
    // grid preloads the ~900 KB chunk while its tab renders — so a click from the
    // GRID resolves from the module cache, but a click on a start-view tile paid
    // the chunk inside its own budget. Measured 2026-10-30 with the falsifier's
    // per-arm FRESH browser context (i.e. what a boot looks like): the same build
    // produced 1 308-1 934 ms in a reused context (tmp/probe_chain.mjs) and
    // 3 026-4 572 ms in a fresh one, and the difference is the chunk.
    //
    // Queued BEFORE the settings load on purpose: 900 KB of player is on the
    // owner's click, 3.2 MB of settings is not on any path they wait for.
    const idle = (
      globalThis as {
        requestIdleCallback?: (cb: () => void, o?: { timeout: number }) => number;
      }
    ).requestIdleCallback;
    if (typeof idle === 'function') {
      idle(() => { void import('hls.js').catch(() => {}); }, { timeout: 600 });
      idle(() => { void loadSettings(); }, { timeout: 1200 });
    } else {
      window.setTimeout(() => { void import('hls.js').catch(() => {}); }, 0);
      window.setTimeout(() => { void loadSettings(); }, 0);
    }
  }, [loadSettings]);

  const loadUpdateStatus = useCallback(async (force = false) => {
    try {
      const [ver, check] = await Promise.all([
        apiGet<{ version: string }>('/api/app/version'),
        apiGet<{ current: string; update: UpdateInfo | null }>(
          `/api/update/check${force ? '?force=true' : ''}`,
        ),
      ]);
      setAppVersion(ver.version);
      setUpdateInfo(check.update);
      if (!check.update && force) {
        setUpdateMessage(t("You're on the latest version (v{version}).", { version: ver.version }));
      }
    } catch {
      /* packaged-only endpoints may be unavailable in dev */
    }
  }, []);

  useEffect(() => {
    if (tab === 'settings') void loadUpdateStatus();
  }, [tab, loadUpdateStatus]);

  const handleCheckUpdate = useCallback(async () => {
    setUpdateChecking(true);
    setUpdateMessage(null);
    try {
      await loadUpdateStatus(true);
    } catch (err: any) {
      setUpdateMessage(err.message || t('Update check failed'));
    } finally {
      setUpdateChecking(false);
    }
  }, [loadUpdateStatus]);

  const handleApplyUpdate = useCallback(async () => {
    if (!updateInfo) return;
    const isSetup = (updateInfo.asset_name || '').toLowerCase().includes('setup');
    const prompt = isSetup
      ? t('Install VOD.RIP v{version}? The installer will open and this app will close.', { version: updateInfo.version })
      : t('Download VOD.RIP v{version}? The verified zip will open in Explorer — extract it over your install folder, or use Setup.exe from GitHub.', { version: updateInfo.version });
    if (!window.confirm(prompt)) return;
    setUpdateApplying(true);
    setUpdateMessage(null);
    try {
      const res = await apiPost<{ ok: boolean; message?: string }>('/api/update/apply', {});
      setUpdateMessage(res.message || t('Update started'));
      if (!isSetup) setUpdateApplying(false);
    } catch (err: any) {
      setUpdateMessage(err.message || t('Update failed'));
      setUpdateApplying(false);
    }
  }, [updateInfo]);

  const handleSaveSettings = useCallback(async () => {
    if (!settings) return;
    try {
      const payload: AppSettings = {
        ...settings,
        panel_layout: {
          previewPanelWidth,
          urlAside: urlAsidePanelSize,
          main: mainPanelSize,
        },
        saved_channels: savedChannels.map(({ loading: _loading, ...ch }) => ch),
        channel_kick_enabled: kickEnabled,
        channel_twitch_enabled: twitchEnabled,
        channel_youtube_enabled: youtubeEnabled,
        channel_content_filter: channelContentFilter,
      };
      await apiPost('/api/settings', payload);
      setSettingsSaved(true);
      setError(null);
      setTimeout(() => setSettingsSaved(false), 2000);
    } catch (err: any) {
      setError(err.message || t('Failed to save settings'));
    }
  }, [
    settings,
    previewPanelWidth,
    urlAsidePanelSize,
    mainPanelSize,
    savedChannels,
    kickEnabled,
    twitchEnabled,
    youtubeEnabled,
    channelContentFilter,
  ]);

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
    setUrlTabBarHidden(true);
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

  const estBytes = estimateDownloadBytes(
    videoInfo,
    quality,
    clipSec,
    fullDur || clipSec,
    downloadAsAudio && Boolean(activePlatform),
  );

  const sourceQualityLabel = useMemo(
    () => sourceQualityOptionLabel(maxQualityLabelFromList(videoInfo?.qualities ?? [])),
    [videoInfo?.qualities],
  );

  // Live content on the start view, BEFORE the Channels tab is opened.
  //
  // Owner requirement: live streams must already be visible when the app comes
  // up. The batch poll above already lands the statuses on mount (it is not
  // gated on the tab), so this is only a projection of state the app already
  // holds - no request, no timer, no extra platform traffic. One card per
  // channel, first live entry, deduped exactly like the grid's badge.
  const liveNowChannels = useMemo<LiveNowChannel[]>(() => {
    // Driven by the live-status map, NOT by savedChannels: the strip is the first
    // thing on screen, and savedChannels only exists once the 3.2 MB /api/settings
    // payload has landed (measured 2026-10-26: strip appeared at 13.2 s, DOM at
    // 0.98 s). The batch endpoint now carries each channel's `name`, so this
    // renders from the 20 KB response alone; savedChannels only upgrades the
    // display name when it arrives.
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
    return out;
  }, [savedChannels, channelLiveStatuses]);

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
  // runs every second and `applyLiveStatuses` returns a fresh object, so
  // `liveNowChannels` changes IDENTITY once a second even when the tile list is
  // identical. Restarting (or cleaning up) this effect on every identity change
  // killed the chain before it reached its first rest tile: the 800 ms timer was
  // cleared at the next second's tick, every tick, through the whole cold window
  // - so entries 4-6 were never warmed and each tick also leaked a promise that
  // could never settle. The chain is keyed on the URLs themselves instead.
  useEffect(() => {
    const entries =
      tab === 'channels'
        ? []
        : liveNowChannels
            .flatMap((c) => c.entries as unknown as ChannelLiveStatus['live'])
            .filter((e) => e?.url)
            .slice(0, 6);
    if (!entries.length) return;
    const key = entries.map((e) => e.url).join('|');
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
      const first = entries.slice(0, 3);
      await Promise.all(first.map((entry) => warmLiveTile(entry)));
      const rest = entries.slice(3);
      for (const entry of rest) {
        if (token.cancelled) return;
        await sleep(300);
        if (token.cancelled) return;
        await warmLiveTile(entry);
      }
    })();
  }, [liveNowChannels, tab, warmLiveTile]);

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
  const showUrlInMainCard = tab === 'url' && !urlPanelAside && !urlTabBarHidden;
  const urlMainCompact = showUrlInMainCard && Boolean(videoInfo);
  const mainCardHeaderCompact = triplePanelLayout || urlMainCompact;
  // Plugin-gated nav: a plugin that is off removes its tab entirely, so a
  // surface the user switched off never shows a dead button.
  const visibleTabs: Tab[] = useMemo(
    () => tabsForPlugins<Tab>(
      urlPanelAside || urlTabBarHidden
        ? ['channels', 'queue', 'settings']
        : ['url', 'channels', 'queue', 'settings'],
    ),
    [urlPanelAside, urlTabBarHidden, channelsPluginOn],
  );

  useEffect(() => {
    if ((urlPanelAside || urlTabBarHidden) && tab === 'url') {
      setTab('channels');
    }
  }, [urlPanelAside, urlTabBarHidden, tab]);

  // A tab whose plugin was switched off while it was selected must not stay
  // selected — fall back to the first tab still on screen.
  useEffect(() => {
    if (!visibleTabs.includes(tab)) setTab(visibleTabs[0] ?? 'settings');
  }, [visibleTabs, tab]);

  const urlFetched = Boolean(videoInfo);
  const extractBtnHoverClass = urlPanelAside && !previewOpen
    ? actionBtnHover(null)
    : actionBtnHover(urlActionPlatform);
  const urlInputClass = urlFetched
    ? 'w-full bg-zinc-950 border border-zinc-800 text-zinc-400 font-mono placeholder:text-zinc-600 pl-7 pr-7 py-1 focus:outline-none focus:border-zinc-500 transition-colors text-[10px] truncate'
    : 'w-full bg-zinc-900 border-2 border-zinc-800 text-white font-mono placeholder:text-zinc-600 pl-10 pr-10 py-3 focus:outline-none focus:border-white transition-colors uppercase text-sm';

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

  const urlTabContent = (
    <div className="flex flex-col gap-2 min-h-0 h-full">
      <div className="flex flex-col gap-1 shrink-0">
        <div className="relative group">
          <div className={`absolute inset-y-0 left-0 flex items-center pointer-events-none text-white/40 ${urlFetched ? 'pl-2' : 'pl-3'}`}>
            <Link2 size={urlFetched ? 12 : 18} strokeWidth={urlFetched ? 2 : 3} />
          </div>
          <input
            type="text"
            value={url}
            onChange={(e) => {
              const v = e.target.value;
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
                warmTwitchVodPreview(trimmed, 0);
              }
            }}
            placeholder={urlFetched ? t('VOD or clip link') : t('PASTE VOD OR CLIP LINK...')}
            onKeyDown={(e) => e.key === 'Enter' && handleGetInfo(e.currentTarget.value)}
            className={urlInputClass}
          />
          {url && (
            <button type="button" onClick={() => setUrl('')}
              className={`absolute inset-y-0 right-0 flex items-center text-zinc-500 hover:text-white ${urlFetched ? 'pr-2' : 'pr-3'}`}>
              <X size={urlFetched ? 12 : 18} strokeWidth={urlFetched ? 2 : 3} />
            </button>
          )}
        </div>

        {!videoInfo && (
          <button
            onClick={() => handleGetInfo()}
            disabled={!url || loading}
            className={`w-full bg-zinc-800 text-white font-black uppercase py-3 flex items-center justify-center gap-2 transition-all duration-300 disabled:opacity-50 disabled:cursor-default border-2 border-zinc-700 ${extractBtnHoverClass}`}
          >
            {loading ? (
              <><Loader2 size={16} className="animate-spin" /> {t('Loading...')}</>
            ) : (
              <><Info size={16} strokeWidth={3} /> {t('Extract Info')}</>
            )}
          </button>
        )}
        {/* §86: a cold Twitch VOD extract is 3 349-5 625 ms on this box
            (measured 2026-10-30) and the metadata panel - with its WATCH
            PREVIEW button - does not exist until it lands. A preview needs
            neither the duration nor the trim bounds, so past the same deadline
            the card offers one on its own, in the same place the extract
            button sits. */}
        {!videoInfo && urlInfoDeadlinePassed && url.trim() !== '' && (
          <button
            onClick={() => void openPreview()}
            disabled={previewVideoLoading}
            className={`w-full bg-zinc-800 text-white font-black uppercase py-3 flex items-center justify-center gap-2 transition-all duration-300 disabled:opacity-50 disabled:cursor-default border-2 border-zinc-700 ${extractBtnHoverClass}`}
          >
            {previewVideoLoading ? (
              <Loader2 size={16} className="animate-spin" />
            ) : (
              <Play size={16} strokeWidth={3} fill="currentColor" />
            )}
            {previewOpen ? t('Close preview') : t('Watch preview')}
          </button>
        )}

        {videoInfo && loading && (
          <div className="flex items-center justify-center gap-2 py-1 text-[10px] font-mono text-zinc-500">
            <Loader2 size={12} className="animate-spin" />
            {t('Updating…')}
          </div>
        )}
      </div>

      {videoInfo && (
        <div className="flex flex-col gap-2 shrink-0">
          <div className="border border-zinc-800 p-2 flex gap-2 bg-zinc-900/80 relative overflow-hidden shrink-0">
            <div className={`absolute top-0 right-0 w-10 h-10 opacity-15 blur-xl ${
              videoInfo.platform?.toLowerCase() === 'kick'
                ? 'bg-[#53fc18]'
                : videoInfo.platform?.toLowerCase() === 'youtube'
                  ? 'bg-[#F03030]'
                  : 'bg-[#9146FF]'
            }`} />
            <div className="w-12 h-9 bg-zinc-800 border border-zinc-700 flex items-center justify-center shrink-0 overflow-hidden">
              {videoInfoThumbSrc && !videoInfoThumbFailed ? (
                <img
                  src={videoInfoThumbSrc}
                  alt=""
                  className="w-full h-full object-cover"
                  onError={() => setVideoInfoThumbFailed(true)}
                />
              ) : (
                <Play size={12} className="text-zinc-500" />
              )}
            </div>
            <div className="flex flex-col justify-center overflow-hidden w-full min-w-0 gap-0.5">
              <h3 className="font-bold truncate uppercase text-[10px] leading-tight">
                {videoInfo.title || t('Untitled')}
              </h3>
              <p className="text-[9px] text-zinc-500 font-mono truncate">
                {videoInfo.uploader || t('Unknown')}
                {videoInfo.created_at ? ` · ${fmtDateAndAgo(videoInfo.created_at)}` : ''}
              </p>
              <div className="flex justify-between items-center gap-1 text-[9px] font-mono text-zinc-500">
                <span className="flex items-center gap-1 truncate">
                  <Clock size={9} /> {videoInfo.duration_string || fmtDuration(videoInfo.duration || 0)}
                  {videoInfo.views != null && Number(videoInfo.views) > 0 ? (
                    <span className="flex items-center gap-0.5 text-zinc-400">
                      <Eye size={9} /> {fmtViews(Number(videoInfo.views))}
                    </span>
                  ) : null}
                </span>
                <span className="flex items-center gap-0.5 shrink-0 text-zinc-300">
                  <Database size={9} className={
                    videoInfo.platform?.toLowerCase() === 'kick'
                      ? 'text-[#53fc18]'
                      : videoInfo.platform?.toLowerCase() === 'youtube'
                        ? 'text-[#F03030]'
                        : 'text-[#9146FF]'
                  } /> {formatBytes(estBytes)}
                </span>
              </div>
            </div>
          </div>

          {pendingAddChannel && (
            <ChannelLinkCard
              draft={pendingAddChannel}
              onChange={setPendingAddChannel}
              onConfirm={() => void commitChannelLink()}
              onCancel={() => setPendingAddChannel(null)}
              duplicateMessage={channelLinkDuplicate}
              className="shrink-0"
            />
          )}

          <div className="grid grid-cols-2 gap-2 shrink-0">
            <div className="flex flex-col gap-0.5">
              <span className="text-[8px] font-mono uppercase tracking-wider text-zinc-600">{t('Quality')}</span>
                <select value={quality} onChange={(e) => {
                  setQuality(e.target.value);
                  qualityUserTouchedUrlRef.current = url.trim();
                }}
                className="w-full bg-zinc-950 border border-zinc-800 text-white font-mono py-1 px-1.5 focus:outline-none focus:border-white text-[10px] cursor-pointer">
                {/* Always offer quality tiers so users can pick higher resolutions.
                    Backend fetches the requested height on demand (yt-dlp format filter).
                    When the API returned specific tiers we list those; otherwise the
                    standard ladder is shown as a fallback. */}
                <option value="source">{sourceQualityLabel}</option>
                {['1080p', '720p', '480p', '360p'].map((q) => {
                  const lower = q.toLowerCase();
                  const haveIt = (videoInfo.qualities || []).some((x) => x.toLowerCase() === lower);
                  if (haveIt) return null; // already listed below from API
                  return <option key={q} value={lower}>{q}</option>;
                })}
                {(videoInfo.qualities || []).map((q) => (
                  <option key={q} value={q.toLowerCase()}>{q}</option>
                ))}
              </select>
            </div>
            <div className="flex flex-col gap-0.5">
              <span className="text-[8px] font-mono uppercase tracking-wider text-zinc-600">{t('Est. size')}</span>
              <div className="w-full bg-zinc-950 border border-zinc-800 text-white font-mono py-1 px-1.5 text-[10px] flex items-center justify-center">
                {formatBytes(estBytes)}
              </div>
            </div>
          </div>

          {!currentIsClip && activePlatform && (
            <label className="flex items-center gap-2 text-[10px] font-mono text-zinc-400 shrink-0 cursor-pointer hover:text-zinc-200">
              <input
                type="checkbox"
                checked={downloadAsAudio}
                onChange={(e) => setDownloadAsAudio(e.target.checked)}
                className="shrink-0"
                style={vodCheckboxStyle(platformAccentColor(activePlatform))}
              />
              {t('Audio only (MP3)')}
            </label>
          )}

          <div className="flex flex-col gap-2.5 shrink-0 py-0.5">
            <div className="flex justify-between items-center gap-2">
              <span className="text-[10px] font-mono uppercase tracking-wider text-zinc-500 shrink-0">{t('Trim')}</span>
              <ClipDurationAdjustButtons
                onAdjust={adjustUrlClipDuration}
                activeEndpoint={lastUrlTrimEndpoint}
                disabled={vodDurationSec <= 0 || trimEndSec <= trimStartSec}
              />
              <span className="text-xs font-mono text-zinc-400 shrink-0">{formatHmsFull(trimEndSec - trimStartSec)}</span>
            </div>
            <div className="flex justify-between text-xs font-mono text-white px-0.5">
              <EditableHmsTime
                valueSec={trimStartSec}
                minSec={0}
                maxSec={Math.max(0, Math.min(urlTrimStartMax, vodDurationSec - 1))}
                onChange={(sec) => handleUrlTrimSlider('in', sec)}
              />
              <EditableHmsTime
                valueSec={trimEndSec}
                minSec={urlTrimEndMin}
                maxSec={vodDurationSec}
                onChange={(sec) => handleUrlTrimSlider('out', sec)}
                className="text-zinc-500"
              />
            </div>
            <input type="range" min={0} max={vodDurationSec} step={1} value={trimStartSec}
              onPointerDown={(e) => {
                markUrlTrimEndpoint('in');
                e.currentTarget.setPointerCapture(e.pointerId);
                trimDragActiveRef.current = true;
                urlTrimDragPinRef.current = {
                  which: 'in',
                  fixedStart: trimStartSecRef.current,
                  fixedEnd: trimEndSecRef.current,
                };
                trimDragOriginRef.current = trimStartSecRef.current;
                urlTrimPointerRef.current = { x: e.clientX, y: e.clientY };
                if (previewFsHideTimerRef.current) window.clearTimeout(previewFsHideTimerRef.current);
                setPreviewFsControlsVisible(true);
              }}
              onPointerMove={(e) => {
                urlTrimPointerRef.current = { x: e.clientX, y: e.clientY };
              }}
              onInput={(e) => {
                handleUrlTrimSlider(
                  'in',
                  Number((e.target as HTMLInputElement).value),
                  urlTrimPointerRef.current,
                );
              }}
              onPointerUp={(e) => {
                try { e.currentTarget.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
                finishUrlTrimDrag();
              }}
              onPointerCancel={(e) => {
                try { e.currentTarget.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
                finishUrlTrimDrag();
              }}
              className="url-trim-range w-full accent-zinc-400" />
            <input type="range" min={0} max={vodDurationSec} step={1} value={trimEndSec}
              onPointerDown={(e) => {
                markUrlTrimEndpoint('out');
                e.currentTarget.setPointerCapture(e.pointerId);
                trimDragActiveRef.current = true;
                urlTrimDragPinRef.current = {
                  which: 'out',
                  fixedStart: trimStartSecRef.current,
                  fixedEnd: trimEndSecRef.current,
                };
                trimDragOriginRef.current = trimEndSecRef.current;
                urlTrimPointerRef.current = { x: e.clientX, y: e.clientY };
                if (previewFsHideTimerRef.current) window.clearTimeout(previewFsHideTimerRef.current);
                setPreviewFsControlsVisible(true);
              }}
              onPointerMove={(e) => {
                urlTrimPointerRef.current = { x: e.clientX, y: e.clientY };
              }}
              onInput={(e) => {
                handleUrlTrimSlider(
                  'out',
                  Number((e.target as HTMLInputElement).value),
                  urlTrimPointerRef.current,
                );
              }}
              onPointerUp={(e) => {
                try { e.currentTarget.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
                finishUrlTrimDrag();
              }}
              onPointerCancel={(e) => {
                try { e.currentTarget.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
                finishUrlTrimDrag();
              }}
              className="url-trim-range w-full accent-zinc-400" />
          </div>
        </div>
      )}
    </div>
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

  const previewCtrlBtn = (fsOverlay: boolean, large = false) =>
    platformPreviewCtrlBtn(layoutPlatform, fsOverlay, large);

  function VolumeControlPopover(opts: {
    volume: number;
    muted: boolean;
    onMuteToggle: () => void;
    onVolumeChange: (level: number) => void;
    disabled: boolean;
    buttonClassName: string;
    popoverFs?: boolean;
  }) {
    const [hovered, setHovered] = useState(false);
    const displayVol = opts.muted ? 0 : opts.volume;
    const popoverClass = opts.popoverFs
      ? 'border border-white/20 bg-black/85 backdrop-blur-sm'
      : 'border-2 border-zinc-600 bg-zinc-950';
    return (
      <div
        className="relative"
        data-volume-menu
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
      >
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            opts.onMuteToggle();
          }}
          disabled={opts.disabled}
          className={opts.buttonClassName}
          title={opts.muted ? t('Unmute') : t('Mute')}
        >
          {opts.muted || opts.volume <= 0 ? <VolumeX size={18} /> : <Volume2 size={18} />}
        </button>
        {hovered && (
          <div
            className={`absolute left-full bottom-0 ml-1.5 z-30 flex items-center gap-2 px-2.5 py-2 shadow-lg ${popoverClass}`}
            onClick={(e) => e.stopPropagation()}
            onMouseEnter={() => setHovered(true)}
            onMouseLeave={() => setHovered(false)}
          >
            <input
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={displayVol}
              disabled={opts.disabled}
              onChange={(e) => opts.onVolumeChange(parseFloat(e.target.value))}
              className={`w-24 accent-white ${opts.popoverFs ? 'h-1' : 'h-1.5'}`}
            />
          </div>
        )}
      </div>
    );
  }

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
    const pause = () => {
      const video = previewVideoRef.current;
      if (video && !video.paused) {
        video.pause();
        setPreviewPlaying(false);
      }
    };
    return registerPreviewPlayback(pause);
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
    try { previewVideoRef.current?.pause(); } catch { /* ignore */ }
    pauseOtherPreviews();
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
    />
  );

  const previewTransportUi = (opts: { fsCornerExit?: boolean }) => (
    <div className="flex items-center gap-2 justify-between">
      <div className="flex items-center gap-1.5">
        <button type="button" onClick={togglePreviewPlay}
          disabled={!previewVideoReady}
          className={previewCtrlBtn(previewFullscreen, true)}>
          {previewPlaying ? <Pause size={18} /> : <Play size={18} />}
        </button>
        <VolumeControlPopover
          volume={previewVolume}
          muted={previewMuted}
          onMuteToggle={() => {
            setPreviewMuted((m) => {
              const next = !m;
              const video = previewVideoRef.current;
              if (video) video.muted = next;
              return next;
            });
          }}
          onVolumeChange={setPreviewVolumeLevel}
          disabled={!previewVideoReady}
          buttonClassName={previewCtrlBtn(previewFullscreen, true)}
          popoverFs={previewFullscreen}
        />
      </div>
      <div className="flex items-center gap-1.5 ml-auto relative z-20 overflow-visible">
        {urlPlatform === 'twitch' && !isLive && (
          <button
            type="button"
            onClick={() => void openPreviewTwitchClip()}
            disabled={!videoInfo?.channel?.trim()}
            className={`${previewCtrlBtn(previewFullscreen, true)} flex items-center gap-1.5`}
            title={
              !videoInfo?.channel?.trim()
                ? t('Extract VOD info first to enable Twitch clip')
                : t('Open the Twitch clip mini-preview at the playhead')
            }
          >
            <TwitchLogoIcon size={15} className="shrink-0" />
            {/* Logo already says Twitch — label stays bare "clip" (user request). */}
            <span className="text-[9px] font-bold uppercase tracking-wider whitespace-nowrap leading-none">clip</span>
          </button>
        )}
        {isLive && (
          <button
            type="button"
            onClick={() => {
              const hls = previewHlsRef.current;
              if (!hls?.media) return;
              // Belt-and-suspenders: verify the Hls instance is in live mode
              if (hls.levels[0]?.details?.live !== true) return;
              if (typeof (hls as any).seekToLiveEdge === 'function') {
                (hls as any).seekToLiveEdge();
                return;
              }
              // Fallback for older HLS.js — prefer liveEdgePosition, else compute
              if (!(hls as any).liveEdgePosition && !isFinite(hls.media.duration)) return;
              const syncDur = (hls.config as any).liveSyncDuration ?? 3;
              const pos = (hls as any).liveEdgePosition ?? hls.media.duration - syncDur;
              if (pos > 0 && isFinite(pos)) hls.media.currentTime = pos;
            }}
            className={previewCtrlBtn(false, true)}
            title={t('Real Time — snap to live edge')}
          >
            <span className="text-[9px] font-bold tracking-wider">{t('● LIVE')}</span>
          </button>
        )}
        <PreviewQualityMenu
          levels={previewLevels}
          currentLevel={previewQualityLevel}
          menuOpen={previewQualityMenuOpen}
          setMenuOpen={setPreviewQualityMenuOpen}
          onSelect={applyPreviewQuality}
          disabled={!previewVideoReady}
          buttonClassName={previewCtrlBtn(previewFullscreen, true)}
          iconSize={18}
          onMenuOpen={() => {}}
          popoverPlacement="up"
          popoverClassName={previewFullscreen
            ? 'border border-white/20 bg-black/85 backdrop-blur-sm'
            : 'border-2 border-zinc-600 bg-zinc-950'}
        />
        {opts.fsCornerExit ? (
          <button type="button" onClick={() => void togglePreviewFullscreen()}
            disabled={!previewVideoReady}
            className={previewCtrlBtn(false, true)}
            title={t('Exit fullscreen')}>
            <Minimize2 size={18} />
          </button>
        ) : (
          <button type="button" onClick={() => void togglePreviewFullscreen()}
            disabled={!previewVideoReady}
            className={previewCtrlBtn(false, true)}
            title={t('Fullscreen')}>
            <Maximize2 size={18} />
          </button>
        )}
      </div>
    </div>
  );

  const edgePinnedRow = triplePanelLayout;
  const rowEdgeInsets = edgePinnedRow ? layoutRowEdgeInsets() : null;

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
          className={`group relative shrink-0 overflow-visible bg-zinc-950 border-2 border-white p-4 flex flex-col gap-3 min-h-0 min-w-0 ${platformCardShadow(layoutPlatform, true)}`}
          style={{ width: effectivePreviewPanelWidth }}
        >
          <div className="flex items-start justify-between gap-2 shrink-0">
            {previewChannelBadge ? (
              <div className="flex items-start gap-1.5 min-w-0">
                <ChannelListIndexBadge
                  platform={previewChannelBadge.platform}
                  index={previewChannelBadge.platformListIndex}
                  size="md"
                />
                <div className="min-w-0">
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
            <div className="flex items-center gap-1.5 shrink-0">
              <button
                type="button"
                onClick={togglePreviewSearch}
                aria-pressed={previewSearchOpen}
                title={t('Search the local archive (transcripts + chat)')}
                className={`flex items-center gap-1 border-2 px-1.5 py-0.5 text-[8px] font-mono uppercase tracking-widest font-bold transition-colors ${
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
                className={`flex items-center gap-1 border-2 px-1.5 py-0.5 text-[8px] font-mono uppercase tracking-widest font-bold transition-colors ${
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
          <div ref={previewRowRef} className="flex flex-row gap-2 w-full min-h-0 items-stretch" data-preview-panel>
            <div
              ref={previewContainerRef}
              tabIndex={0}
              role="application"
              aria-label={t('Trim preview player')}
              onKeyDown={handlePreviewContainerKeyDown}
              onMouseMove={previewFullscreen ? bumpPreviewFsControls : undefined}
              onMouseLeave={previewFullscreen ? () => {
                if (trimDragActiveRef.current) return;
                if (previewFsHideTimerRef.current) window.clearTimeout(previewFsHideTimerRef.current);
                previewFsHideTimerRef.current = window.setTimeout(() => {
                  if (!trimDragActiveRef.current) {
                    setPreviewFsControlsVisible(false);
                  }
                }, PREVIEW_FS_CONTROLS_HIDE_MS);
              } : undefined}
              onFocus={focusPreviewPlayer}
              className={`preview-fs-host outline-none focus:ring-2 focus:ring-white/30 bg-black overflow-hidden flex flex-col ${
                previewFullscreen
                  ? 'relative flex-1 min-w-0 border-0'
                  : 'relative flex-1 min-w-0 shrink-0 border-2 border-zinc-700'
              }`}
              style={!previewFullscreen ? { height: previewContainerHeight(previewPanelHeightRef.current, previewPlayerColumnWidth(effectivePreviewPanelWidth, 0), previewVideoAspect, previewChromeHRef.current), maxHeight: previewVideoAspect < 1 ? '80vh' : undefined, transition: 'max-height 0.3s ease' } : undefined}

            >
              <div
                className="relative bg-black overflow-hidden cursor-pointer absolute inset-0 z-0"
                onClick={() => {
                  focusPreviewPlayer();
                  togglePreviewPlay();
                }}
              >
                {previewYoutubeEmbedUrl ? (
                  <>
                    <iframe
                      ref={previewYoutubeIframeRef}
                      className="youtube-embed-frame pointer-events-none"
                      src={previewYoutubeEmbedUrl}
                      title={t('YouTube trim preview')}
                      allow="autoplay; encrypted-media; picture-in-picture"
                      tabIndex={-1}
                      onLoad={() => {
                        previewStartTimeoutRef.current?.markReady();
                        setPreviewVideoReady(true);
                        setPreviewVideoLoading(false);
                        youtubeIframeListen(previewYoutubeIframeRef.current);
                        postYoutubePreviewCommand('setVolume', [Math.round(previewVolumeRef.current * 100)]);
                      }}
                    />
                    <div className="absolute inset-0 z-[1]" aria-hidden="true" />
                  </>
                ) : (
                  <video
                    ref={previewVideoRef}
                    className="w-full h-full object-contain pointer-events-none"
                    muted={previewMuted || !previewAudible}
                    playsInline
                    poster={previewPosterSrc || videoInfoThumbSrc || undefined}
                    onLoadedMetadata={handlePreviewLoadedMetadata}
                    onTimeUpdate={handlePreviewTimeUpdate}
                    onPlay={() => {
                      if (previewSuppressPlayRef.current) {
                        previewVideoRef.current?.pause();
                        return;
                      }
                      setPreviewPlaying(true);
                    }}
                    onPause={() => setPreviewPlaying(false)}
                  />
                )}
                {!previewYoutubeEmbedUrl && instantPreview.show && instantPreview.matched && (
                  <video
                    ref={instantPreview.videoRef}
                    className="absolute inset-0 w-full h-full object-contain pointer-events-none z-30"
                    src={instantPreview.matched.media_url}
                    autoPlay
                    muted
                    playsInline
                    preload="auto"
                    onEnded={instantPreview.onOverlayEnded}
                    onError={instantPreview.onOverlayError}
                  />
                )}
                {previewVideoLoading && !previewVideoReady && (
                  <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-black/60 z-20 pointer-events-none">
                    <Loader2 size={40} className="animate-spin text-zinc-300" />
                    {!previewPlayback && (
                      <span className="text-zinc-300 text-xs font-mono">
                        {urlPlatform === 'youtube' ? t('Starting YouTube preview…') : t('Preparing preview…')}
                      </span>
                    )}
                  </div>
                )}
                {previewBuffering && previewVideoReady && !previewVideoLoading && (
                  <div className="absolute inset-0 flex items-center justify-center bg-black/35 z-20 pointer-events-none">
                    <Loader2 size={32} className="animate-spin text-zinc-200/90" />
                  </div>
                )}
              </div>
              <div
                ref={previewControlsRef}
                data-player-controls
                data-preview-fs-ui={previewFullscreen ? '' : undefined}

                className={
                  previewFullscreen
                    ? `absolute bottom-0 left-0 right-0 z-10 flex flex-col gap-1 px-2 pb-2 pt-2 max-h-[50vh] overflow-x-hidden overflow-y-visible bg-gradient-to-t from-black/90 to-black/75 transition-opacity duration-150 ${
                      previewFsControlsVisible ? 'opacity-100' : 'opacity-0 pointer-events-none'
                    }`
                    : 'absolute bottom-0 left-0 right-0 z-10 flex flex-col gap-1.5 px-2 pb-2 pt-2 bg-gradient-to-t from-black/80 to-black/50'
                }
                onClick={previewFullscreen ? (e) => e.stopPropagation() : undefined}
                onPointerDown={previewFullscreen ? (e) => e.stopPropagation() : undefined}
                onPointerUp={previewFullscreen ? (e) => e.stopPropagation() : undefined}
                onMouseMove={previewFullscreen ? bumpPreviewFsControls : undefined}
              >
                {previewTimelineUi}
                {previewTransportUi({ fsCornerExit: previewFullscreen })}
                {clipOpenNotice && (
                  <div className={`flex items-center gap-1.5 text-[9px] font-mono uppercase tracking-wider px-1 ${
                    clipOpenNotice.kind === 'error' ? 'text-red-400' : 'text-[#53fc18]'
                  }`}>
                    <AlertCircle size={11} className="shrink-0" />
                    <span className="truncate">{clipOpenNotice.text}</span>
                  </div>
                )}
              </div>
              {previewChatOpen && (
                <div
                  data-preview-chat-overlay
                  // Floating overlay anchored to the right edge of the player
                  // container: above the video (z-0) and the transport controls
                  // (z-10), below the fullscreen exit (z-30). The chat no
                  // longer occupies row width — the player column keeps its
                  // full width whether the chat is open or closed. `hidden`
                  // (fullscreen) keeps the panel mounted so its state survives.
                  className="absolute top-0 right-0 bottom-0 z-20 flex max-w-full"
                >
                  <PreviewChatPanelTime
                    platform={activePlatform}
                    videoId={previewArchiveVideoId}
                    open={previewChatOpen}
                    onOpenChange={setPreviewChatOpen}
                    // Channel-scoped custom emotes (BTTV/FFZ/7TV) for twitch rows.
                    channel={videoInfo?.channel ?? null}
                    // Age-gated caption park: its remedy is a YouTube sign-in,
                    // which lives in Settings > Cookie Bridge. Same handler the
                    // bot-gate banner uses to send the user there.
                    onOpenCookieBridge={() => setTab('settings')}
                    // Click-to-seek: chat/transcript/event rows and the subtitle
                    // caption seek the CURRENT preview player. handlePreviewChatSeek
                    // widens the trim when the click falls outside it so the jump
                    // always lands on the archive-absolute offset (seekPreviewVideo
                    // no-ops until the player is ready; the shared seekToTimestamp
                    // helper owns the dispatch).
                    onSeek={handlePreviewChatSeek}
                    hidden={previewFullscreen}
                    // Clamp the overlay to the player container's width so a
                    // narrow preview never overflows it. Container = card minus
                    // p-4(16) and border-2(2) per side = 36. The panel's own
                    // PANEL_MIN_W collapse below 220px is handled internally.
                    maxWidth={Math.max(0, effectivePreviewPanelWidth - 36)}
                    // Start/end markers lifted for the next download's chat .txt
                    // export (the panel clears them on video switch too).
                    onMarkersChange={handleChatMarkersChange}
                  />
                </div>
              )}
            </div>
          </div>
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
            {urlTabContent}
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
            {urlTabContent}
            {urlAsideActionBar}
          </>
        )}

        {/* ═══════════════ LIVE NOW — the start view, before Channels ═══════════════ */}
        {tab !== 'channels' && liveNowChannels.length > 0 && (
          <LiveNowStrip
            channels={liveNowChannels}
            onHover={(_channel, entry) => {
              void warmLiveTile(entry as unknown as ChannelLiveStatus['live'][number]);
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

            {savedChannels.length > 0 && (
              <div ref={channelListRef} className="flex flex-col gap-1">
                {savedChannels.map((ch, index) => {
                  const liveStatus = channelLiveStatuses[ch.id];
                  return (
                  <Fragment key={ch.id}>
                  <ChannelRow
                    ch={ch}
                    index={index}
                    selected={ch.id === selectedChannelId}
                    dragId={channelDragId}
                    dropInsertIndex={channelDropInsertIndex}
                    isLast={index === savedChannels.length - 1}
                    savedChannelsLength={savedChannels.length}
                    liveStatus={liveStatus}
                    channelListRef={channelListRef}
                    toggleChannelSelection={toggleChannelSelection}
                    removeChannel={removeChannel}
                    refreshChannel={refreshChannel}
                    clearChannelRefreshFlight={clearChannelRefreshFlight}
                    startEditChannelLinks={startEditChannelLinks}
                    removePlatformFromChannel={removePlatformFromChannel}
                    channelContentFilter={channelContentFilter}
                    setSavedChannels={setSavedChannels}
                    setChannelDragId={setChannelDragId}
                    setChannelDropInsertIndex={setChannelDropInsertIndex}
                    openLivePreview={openLivePreview}
                    onOpenChannelSearch={openChannelSearch}
                    onPrefetchLive={prefetchLiveSession}
                  />
                  {selectedChannelId === ch.id && (
                    <div className="flex flex-col gap-2 ml-1 pl-2 border-l-2 border-zinc-700 py-1 min-w-0">
                      {(() => {
                        const platformFiltersOn = Number(effectiveKickEnabled) + Number(effectiveTwitchEnabled) + Number(effectiveYoutubeEnabled);
                        // Per-channel lock: a channel whose only platform is enabled must keep it on,
                        // otherwise the chip toggle (which is global) empties this channel's view.
                        const channelPlatformsOn = (['Kick', 'Twitch', 'YouTube'] as const).filter((p) => {
                          const s = p === 'Kick' ? ch.kickSlug : p === 'Twitch' ? ch.twitchSlug : ch.youtubeSlug;
                          const on = p === 'Kick' ? effectiveKickEnabled : p === 'Twitch' ? effectiveTwitchEnabled : effectiveYoutubeEnabled;
                          return Boolean(s?.trim()) && on;
                        }).length;
                        const chipLocked = (enabled: boolean) => enabled && (platformFiltersOn <= 1 || channelPlatformsOn <= 1);
                        return (
                      <div className="flex flex-col gap-1.5 min-w-0 w-full">
                      <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                        {(['Kick', 'Twitch', 'YouTube'] as const).map((platform) => {
                          const slug = platform === 'Kick'
                            ? ch.kickSlug
                            : platform === 'Twitch'
                              ? ch.twitchSlug
                              : ch.youtubeSlug;
                          if (!slug?.trim()) return null;
                          const enabled = platform === 'Kick'
                            ? effectiveKickEnabled
                            : platform === 'Twitch'
                              ? effectiveTwitchEnabled
                              : effectiveYoutubeEnabled;
                          const color = platform === 'Kick'
                            ? '#53fc18'
                            : platform === 'Twitch'
                              ? '#9146FF'
                              : YOUTUBE_COLOR;
                          const setEnabled = platform === 'Kick'
                            ? setKickEnabled
                            : platform === 'Twitch'
                              ? setTwitchEnabled
                              : setYoutubeEnabled;
                          const loading = channelsLoading;
                          const editing = editingSlug?.channelId === ch.id && editingSlug.platform === platform;
                          return (
                            <div key={platform} className="group relative flex items-center shrink-0">
                              {editing ? (
                                <input type="text" value={editingSlugValue}
                                  onChange={(e) => setEditingSlugValue(e.target.value)}
                                  onKeyDown={(e) => {
                                    if (e.key === 'Enter') commitEditPlatformSlug();
                                    if (e.key === 'Escape') setEditingSlug(null);
                                  }}
                                  onBlur={commitEditPlatformSlug}
                                  autoFocus
                                  className="w-28 bg-zinc-950 border text-white font-mono text-[10px] px-1.5 py-0.5 focus:outline-none"
                                  style={{ borderColor: color }} />
                              ) : (
                                <div
                                  role="button"
                                  tabIndex={0}
                                  onClick={() => {
                                    if (chipLocked(enabled)) return;
                                    setEnabled((v) => !v);
                                  }}
                                  onKeyDown={(e) => {
                                    if (e.key === 'Enter' || e.key === ' ') {
                                      e.preventDefault();
                                      if (chipLocked(enabled)) return;
                                      setEnabled((v) => !v);
                                    }
                                  }}
                                  title={chipLocked(enabled) ? t('At least one platform filter must stay on') : undefined}
                                  className={`flex items-center gap-1 px-2 py-0.5 border font-mono text-[10px] uppercase font-bold cursor-pointer select-none ${
                                    enabled ? '' : 'opacity-40'
                                  }`}
                                  style={enabled ? { borderColor: color, color } : { borderColor: '#3f3f46' }}
                                >
                                  <input type="checkbox" checked={enabled} readOnly tabIndex={-1}
                                    className="vod-cb-sm pointer-events-none" style={vodCheckboxStyle(color)} />
                                  <span>{platform}</span>
                                  <span className="text-zinc-500 normal-case font-normal">{slug}</span>
                                  <span className="inline-flex w-3 h-3 shrink-0 items-center justify-center">
                                    {loading ? <Loader2 size={9} className="animate-spin" /> : null}
                                  </span>
                                </div>
                              )}
                              {!editing && (
                                <button type="button" title={`Edit ${platform} name`}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    startEditPlatformSlug(ch.id, platform);
                                  }}
                                  className="absolute -top-1 -right-1 opacity-0 group-hover:opacity-100 p-0.5 bg-zinc-900 border rounded-sm"
                                  style={{ borderColor: color, color }}>
                                  <Pencil size={9} />
                                </button>
                              )}
                            </div>
                          );
                        })}
                      </div>
                      {(() => {
                        // Gap 2: cached rows dropped by an OFF platform filter
                        // were invisible with no explanation ("zero Kick VODs"
                        // while 48 sat in the cache). Name the count and offer
                        // the one-click fix (turn that filter on).
                        const hidden = hiddenPlatformCounts(selectedChannel, effectiveFlags, channelContentFilter);
                        if (hidden.length === 0) return null;
                        return (
                          <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-[9px] text-zinc-500">
                            {hidden.map(({ platform, count }) => (
                              <button
                                key={platform}
                                type="button"
                                onClick={() => {
                                  if (platform === 'Kick') setKickEnabled(true);
                                  else if (platform === 'Twitch') setTwitchEnabled(true);
                                  else setYoutubeEnabled(true);
                                }}
                                className="underline decoration-dotted underline-offset-2 hover:text-zinc-300"
                              >
                                {t('{platform}: {n} hidden by filter — show', { platform, n: count })}
                              </button>
                            ))}
                          </div>
                        );
                      })()}
                      <div className="flex flex-wrap items-center gap-1.5 font-mono text-[10px] uppercase w-full min-w-0 pt-0.5">
                        <span className="text-zinc-500 shrink-0">Show:</span>
                        <button
                          type="button"
                          onClick={() => setChannelContentFilter('vods')}
                          className={`px-2 py-0.5 border font-bold ${
                            channelContentFilter === 'vods'
                              ? 'border-white text-white bg-zinc-900'
                              : 'border-zinc-700 text-zinc-500 hover:text-white'
                          }`}
                        >
                          {youtubePlatformOnly ? t('Videos') : t('VODs')}
                        </button>
                        <button
                          type="button"
                          onClick={() => setChannelContentFilter('shorts')}
                          className={`px-2 py-0.5 border font-bold ${
                            channelContentFilter === 'shorts'
                              ? 'border-white text-white bg-zinc-900'
                              : 'border-zinc-700 text-zinc-500 hover:text-white'
                          }`}
                        >
                          {t('Shorts')}
                        </button>
                        <button
                          type="button"
                          onClick={() => setChannelContentFilter('clips')}
                          className={`px-2 py-0.5 border font-bold ${
                            channelContentFilter === 'clips'
                              ? 'border-white text-white bg-zinc-900'
                              : 'border-zinc-700 text-zinc-500 hover:text-white'
                          }`}
                        >
                          {t('Clips')}
                        </button>
                        {youtubePlatformOnly && (
                          <button
                            type="button"
                            onClick={() => setChannelContentFilter('streams')}
                            className={`px-2 py-0.5 border font-bold ${
                              channelContentFilter === 'streams'
                                ? 'border-white text-white bg-zinc-900'
                                : 'border-zinc-700 text-zinc-500 hover:text-white'
                            }`}
                          >
                            VODs
                          </button>
                        )}
                      </div>
                      {channelContentFilter === 'clips' && !youtubePlatformOnly && (
                        <div className="flex flex-wrap items-center gap-1 font-mono text-[9px] uppercase w-full min-w-0 pt-0.5">
                          <span className="text-zinc-500 shrink-0 mr-1">{t('Range:')}</span>
                          {([
                            { label: t('Today'), days: 1 },
                            { label: '1–7d', days: 7 },
                            { label: '7–14d', days: 14 },
                            { label: '14d–1mo', days: 30 },
                            { label: '1–6mo', days: 180 },
                            { label: '6mo–1y', days: 365 },
                            { label: 'All', days: 0 },
                          ] as const).map((r) => (
                            <button
                              key={r.label}
                              type="button"
                              onClick={() => setClipRangeDays(r.days)}
                              className={`px-1.5 py-0.5 border ${
                                clipRangeDays === r.days
                                  ? 'border-white text-white bg-zinc-900'
                                  : 'border-zinc-700 text-zinc-500 hover:text-white'
                              }`}
                            >
                              {r.label}
                            </button>
                          ))}
                          <span className="text-zinc-500 shrink-0 ml-2 mr-1">{t('Sort:')}</span>
                          <button
                            type="button"
                            onClick={() => setClipSort('date')}
                            className={`px-1.5 py-0.5 border ${
                              clipSort === 'date'
                                ? 'border-white text-white bg-zinc-900'
                                : 'border-zinc-700 text-zinc-500 hover:text-white'
                            }`}
                          >
                            {t('Newest')}
                          </button>
                          <button
                            type="button"
                            onClick={() => setClipSort('views')}
                            className={`px-1.5 py-0.5 border ${
                              clipSort === 'views'
                                ? 'border-white text-white bg-zinc-900'
                                : 'border-zinc-700 text-zinc-500 hover:text-white'
                            }`}
                          >
                            {t('Most Views')}
                          </button>
                        </div>
                      )}
                      </div>
                        );
                      })()}
                      {channelsLoading && visibleChannelVideos.length === 0 ? (
                        <div className="flex justify-center py-4 text-zinc-500">
                          <Loader2 size={18} className="animate-spin" />
                        </div>
                      ) : visibleChannelVideos.length === 0 ? (
                        <>
                          {selectedChannelFirstLiveEntry && (
                            <div
                              role="button"
                              tabIndex={0}
                              onClick={() => void openLivePreview(selectedChannelFirstLiveEntry, selectedChannelLiveEntries, selectedChannel?.displayName, selectedChannel)}
                              onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); void openLivePreview(selectedChannelFirstLiveEntry, selectedChannelLiveEntries); } }}
                              onMouseEnter={() => void prefetchLiveSession(selectedChannelFirstLiveEntry)}
                              className="flex items-center gap-1.5 px-1.5 py-1 rounded border border-red-800/40 bg-zinc-800/20 hover:bg-zinc-800/50 cursor-pointer"
                            >
                              <span className="h-1.5 w-1.5 rounded-full bg-red-500 animate-pulse shrink-0" />
                              <span className="text-[9px] font-bold text-red-400 shrink-0">{t('● LIVE')}</span>
                              <span className="text-[10px] text-zinc-300 truncate">{selectedChannelFirstLiveEntry.title}</span>
                              <span className="text-[9px] text-zinc-500 shrink-0 ml-auto">{t('LIVE')}</span>
                              {selectedChannelFirstLiveEntry.viewer_count != null && (
                                <span className="text-[9px] text-zinc-500 shrink-0">{selectedChannelFirstLiveEntry.viewer_count}w</span>
                              )}
                            </div>
                          )}
                          <p className="text-center text-zinc-600 font-mono text-[10px] py-3">
                            {channelContentFilter === 'shorts'
                              ? t('No shorts')
                              : channelContentFilter === 'clips'
                                ? t('No clips')
                                : channelContentFilter === 'streams'
                                  ? t('No VODs')
                                  : (youtubePlatformOnly ? t('No videos') : t('No VODs'))}
                          </p>
                        </>
                      ) : (
                        <div className="flex flex-col gap-1">
                          {selectedChannelVodUrls.size > 0 && (
                            <div className="flex items-center justify-between mb-1">
                              <label className="flex items-center gap-1.5 text-[9px] font-mono text-zinc-500 cursor-pointer hover:text-zinc-300">
                                <input
                                  type="checkbox"
                                  checked={selectedChannelVodUrls.size === visibleChannelVideos.length}
                                  onChange={() => {
                                    if (selectedChannelVodUrls.size === visibleChannelVideos.length) {
                                      setSelectedChannelVodUrls(new Set());
                                    } else {
                                      setSelectedChannelVodUrls(new Set(visibleChannelVideos.map(v => buildVodUrl(v))));
                                    }
                                  }}
                                  className="shrink-0"
                                  style={vodCheckboxStyle('#a1a1aa')}
                                />
                                {t('Select all')}
                              </label>
                              <button
                                type="button"
                                onClick={handleBulkDownloadChannelVods}
                                className={platformBulkDownloadBtn(bulkDownloadPlatform, bulkDownloadPlatforms.size > 1)}
                              >
                                <Download size={10} /> {t('Download {count}', { count: selectedChannelVodUrls.size })}
                              </button>
                            </div>
                          )}
                          <div className={`flex flex-col gap-1 transition-opacity duration-150 ${channelsLoading ? 'opacity-60' : ''}`}>
                          {selectedChannelFirstLiveEntry && (
                            <div
                              role="button"
                              tabIndex={0}
                              onClick={() => void openLivePreview(selectedChannelFirstLiveEntry, selectedChannelLiveEntries, selectedChannel?.displayName, selectedChannel)}
                              onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); void openLivePreview(selectedChannelFirstLiveEntry, selectedChannelLiveEntries); } }}
                              onMouseEnter={() => void prefetchLiveSession(selectedChannelFirstLiveEntry)}
                              className="flex items-center gap-1.5 px-1.5 py-1 rounded border border-red-800/40 bg-zinc-800/20 hover:bg-zinc-800/50 cursor-pointer"
                            >
                              <span className="h-1.5 w-1.5 rounded-full bg-red-500 animate-pulse shrink-0" />
                              <span className="text-[9px] font-bold text-red-400 shrink-0">{t('● LIVE')}</span>
                              <span className="text-[10px] text-zinc-300 truncate">{selectedChannelFirstLiveEntry.title}</span>
                              <span className="text-[9px] text-zinc-500 shrink-0 ml-auto">{t('LIVE')}</span>
                              {selectedChannelFirstLiveEntry.viewer_count != null && (
                                <span className="text-[9px] text-zinc-500 shrink-0">{selectedChannelFirstLiveEntry.viewer_count}w</span>
                              )}
                            </div>
                          )}
                          {/* `data-vod-row` / `data-vod-platform` are the acceptance
                              instrument's stable handles (scripts/verify-live-preview-3s.mjs).
                              Its vod arm used to hunt for "the shortest element whose text
                              looks like MM:SS" anywhere in the document, which can land on a
                              live row's uptime or another channel's list and click something
                              inert — reported as NO MEDIA, a product verdict for the
                              instrument's own miss. */}
                          {visibleChannelVideos.map((v, i) => {
                            const fullUrl = buildVodUrl(v);
                            const subline = channelVodSubline(v);
                            const durSec = channelVideoDurationSec(v);
                            const isClipItem = v.content_kind === 'clip' || isClipLikeFilter(channelContentFilter);
                            const isShortItem = isShortsVideo(v);
                            const isMembersOnly = isMembersOnlyVideo(v);
                            const isSyntheticYt = (v.platform || '').toLowerCase() === 'youtube' && isSyntheticArchiveId(v.id);
                            const isActiveVod = url.trim() === fullUrl.trim();
                            const rowAccent = platformAccentColor(v.platform);
                            const rowBorder = platformActiveBorder(v.platform);
                            return (
                              <div
                                key={`${v.platform}-${v.id}-${i}`}
                                role="button"
                                tabIndex={isSyntheticYt ? -1 : 0}
                                aria-disabled={isSyntheticYt || undefined}
                                title={isSyntheticYt ? t('Live chat capture — no video') : undefined}
                                data-vod-row="true"
                                data-vod-platform={(v.platform || '').toLowerCase()}
                                data-youtube-warm={isYoutubePlatformLabel(v.platform) && !isMembersOnly && !isClipItem && !isShortItem ? fullUrl : undefined}
                                onClick={() => {
                                  if (isSyntheticYt) return;
                                  selectVod(fullUrl, {
                                  platform: v.platform,
                                  platformListIndex: v.platformListIndex,
                                  isClip: isClipItem,
                                }, {
                                  durationSec: durSec ?? undefined,
                                  title: v.title || undefined,
                                  thumbnailUrl: v.thumbnail_url ?? undefined,
                                  createdAt: v.created_at ?? null,
                                  views: v.views ?? null,
                                  channel: v.channel,
                                  skipNetwork: true,
                                })}}
                                onMouseEnter={() => {
                                  // The platform is the UI LABEL ('YouTube'), so this
                                  // decision lives in one tested helper: comparing the
                                  // label to the lowercase slug here made the YouTube
                                  // branch dead and sent YouTube rows down the Twitch
                                  // warm, which refuses a YouTube URL (2026-10-28).
                                  const warmKind = channelRowWarmKind(v.platform, {
                                    membersOnly: isMembersOnly,
                                    clip: isClipItem,
                                    short: isShortItem,
                                  });
                                  if (warmKind === 'youtube') {
                                    warmYoutubePreview(fullUrl);
                                    // longer-delay full-VOD mux on hover.
                                    // Fires after ~1s of mouse rest so it only runs
                                    // when the user is genuinely browsing rather than
                                    // sweeping the list. Cache hit makes the next
                                    // click ~instant from local MP4.
                                    warmYoutubePreviewFull(fullUrl, 1000);
                                  } else if (warmKind === 'vod') {
                                    // Twitch/Kick had NO hover warm at all: the click
                                    // paid the whole resolve before asking for a
                                    // playlist (409-1 069 ms in POST /api/preview/session).
                                    warmTwitchVodPreview(fullUrl);
                                  }
                                }}
                                onMouseLeave={() => {
                                  if (isYoutubePlatformLabel(v.platform) && !isMembersOnly) cancelWarmYoutubePreviewFull(fullUrl);
                                }}
                                onKeyDown={(e) => {
                                  if (isSyntheticYt) return;
                                  if (e.key === 'Enter' || e.key === ' ') {
                                    e.preventDefault();
                                    selectVod(fullUrl, {
                                      platform: v.platform,
                                      platformListIndex: v.platformListIndex,
                                      isClip: isClipItem,
                                    }, {
                                      durationSec: durSec ?? undefined,
                                      title: v.title || undefined,
                                      thumbnailUrl: v.thumbnail_url ?? undefined,
                                      createdAt: v.created_at ?? null,
                                      views: v.views ?? null,
                                      channel: v.channel,
                                      skipNetwork: true,
                                    });
                                  }
                                }}
                                data-frame-card={frameMode ? fullUrl : undefined}
                                draggable={frameMode || undefined}
                                onDragStart={frameMode ? (e: React.DragEvent) => {
                                  e.dataTransfer.setData('text/plain', fullUrl);
                                  e.dataTransfer.effectAllowed = 'move';
                                } : undefined}
                                className={`flex items-center gap-1 border bg-zinc-950 px-2 py-1.5 hover:border-zinc-600 hover:text-white ${isSyntheticYt ? 'cursor-not-allowed' : 'cursor-pointer group'} ${
                                  isActiveVod ? `${rowBorder} bg-zinc-900` : 'border-zinc-800'
                                }`}
                              >
                                <label
                                  className="flex items-center self-stretch pl-2 -ml-2 pr-1 cursor-pointer"
                                  onClick={(e) => {
                                    e.preventDefault();
                                    e.stopPropagation();
                                    if (isSyntheticYt) return;
                                    toggleChannelVodSelection(fullUrl);
                                  }}
                                >
                                  <input
                                    type="checkbox"
                                    checked={selectedChannelVodUrls.has(fullUrl)}
                                    readOnly
                                    tabIndex={-1}
                                    disabled={isSyntheticYt}
                                    className="shrink-0 pointer-events-none"
                                    style={vodCheckboxStyle(rowAccent)}
                                  />
                                </label>
                                <span className="@max-xs:hidden shrink-0"><ChannelClipThumb video={v} /></span>
                                <span className="@max-xs:hidden shrink-0"><ChannelListIndexBadge platform={v.platform} index={v.platformListIndex} /></span>
                                <div className="flex-1 min-w-0 text-left text-[11px] font-mono text-zinc-300 group-hover:text-white">
                                  <span className="truncate flex items-center gap-1">
                                    <PlatformVodIcon platform={v.platform} />
                                    <span className="truncate">
                                      {v.title || t('Untitled')}
                                      {v.channel_language ? (
                                        <span
                                          title={`Channel language: ${v.channel_language}`}
                                          className="ml-1 shrink-0 border border-zinc-700 px-1 py-px text-[8px] font-bold uppercase tracking-wider text-zinc-400"
                                        >
                                          {v.channel_language}
                                        </span>
                                      ) : null}
                                    </span>
                                  </span>
                                  {subline && (
                                    <span className="text-[11px] text-zinc-300 block truncate font-medium">
                                      {subline}
                                    </span>
                                  )}
                                </div>
                                {isMembersOnly ? (
                                  <span
                                    title={t('Members-only video — preview requires channel membership')}
                                    className="shrink-0 border border-amber-900 px-1.5 py-0.5 text-[8px] font-bold uppercase tracking-wider text-amber-600 flex items-center gap-0.5 cursor-not-allowed"
                                  >
                                    <Eye size={10} />
                                    Members
                                  </span>
                                ) : isSyntheticYt ? (
                                  <span
                                    title={t('Live chat capture — no video')}
                                    className="shrink-0 border border-zinc-800 px-1.5 py-0.5 text-[8px] font-bold uppercase tracking-wider text-zinc-600 flex items-center gap-0.5 cursor-not-allowed"
                                  >
                                    <Eye size={10} />
                                    Chat only
                                  </span>
                                ) : (
                                <button
                                  type="button"
                                  title={isClipItem ? t('Preview clip') : t('Preview VOD')}
                                  onMouseEnter={() => {
                                    // Same decision as the row body - one helper, one
                                    // spelling rule (the platform is the UI LABEL).
                                    const warmKind = channelRowWarmKind(v.platform, { clip: isClipItem });
                                    if (warmKind === 'youtube') {
                                      warmYoutubePreview(fullUrl);
                                      warmYoutubePreviewFull(fullUrl, 1000);
                                    } else if (warmKind === 'vod') {
                                      warmTwitchVodPreview(fullUrl);
                                    }
                                  }}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    void openExplorePlayer(v);
                                  }}
                                  className="shrink-0 border border-zinc-700 px-1 py-0.5 text-[8px] font-bold uppercase text-zinc-400 hover:border-white hover:text-white flex items-center gap-0.5"
                                >
                                  <Eye size={10} />
                                  Preview
                                </button>
                                )}
                                <button
                                  type="button"
                                  title={isSyntheticYt ? t('Live chat capture — no video') : t('Open in browser')}
                                  disabled={isSyntheticYt}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    window.open(fullUrl, '_blank', 'noopener,noreferrer');
                                  }}
                                  className="text-zinc-600 hover:text-white p-1 shrink-0 @max-xs:hidden disabled:opacity-40 disabled:cursor-not-allowed disabled:hover:text-zinc-600"
                                >
                                  <ExternalLink size={11} />
                                </button>
                              </div>
                            );
                          })}
                        </div>
                      </div>
                      )}
                      {canExpandChannelList && (
                        <button type="button" onClick={handleExpandChannelList}
                          className="text-[10px] font-mono text-zinc-500 hover:text-white uppercase">
                          +{CHANNEL_EXPAND_STEP} more
                        </button>
                      )}
                    </div>
                  )}
                  </Fragment>
                  );
                })}
              </div>
            )}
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
              onRegisterPause={registerExplorePause}
              onUnregisterPause={unregisterExplorePause}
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
      <FrameToggle frameMode={frameMode} setFrameMode={setFrameMode} />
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
