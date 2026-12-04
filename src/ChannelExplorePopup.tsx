import {
  useState, useEffect, useLayoutEffect, useCallback, useMemo, useRef,
  type KeyboardEvent, type PointerEvent as ReactPointerEvent,
} from 'react';
import Hls from 'hls.js';
import { createTwitchAdRotationHandler, twitchAdBlockHlsConfig } from './twitchAdBlock';
import { Play, Pause, X, Volume2, VolumeX, Maximize2, Minimize2, Download, Loader2, RefreshCw, Search, AlertCircle, MessageSquare, Sparkles, ChevronDown, ExternalLink, SquareArrowOutUpRight } from 'lucide-react';
import { apiGet, apiPost, apiDelete } from './hooks/useApiClient';
import { directApiUrl } from './lib/directApi';
import { archiveVideoIdFromUrl } from './archiveScope';
import { fmtDate } from './formatters';
import TwitchClipPopup from './components/TwitchClipPopup';
import { useI18n } from './i18n';
import { usePlugin } from './lib/plugins';
import EnablePluginPrompt from './components/EnablePluginPrompt';
import TwitchLogoIcon from './components/TwitchLogoIcon';
import ArchiveSearchPopup from './components/ArchiveSearchPopup';
import PreviewChatPanel, { readPreviewChatPanelWidth } from './components/PreviewChatPanel';
import VodHeatmap from './components/VodHeatmap';
import { openPreviewPopout } from './previewPopout';
import PreviewMiniEditor from './components/PreviewMiniEditor';
import type { ChatMarkers } from './components/ChatRangeMarkers';
import PreviewQualityMenu from './PreviewQualityMenu';
import { usePreviewPlayer, NO_PREVIEW_LEVELS } from './hooks/usePreviewPlayer';
import { createPreviewHlsPlayer } from './hooks/previewHls';
import { useInstantPreview } from './hooks/useInstantPreview';
import {
  PREVIEW_CLIP_DEFAULT_HEIGHT,
  attachProgressivePreview,
  bindProgressivePreviewRecovery,
  detachProgressivePreview,
  isClipRelativePreviewDuration,
  resolvePreviewDurationSec,
  initialPreviewPreferHeight,
  resolveInitialHlsPreviewHeight,
  measurePlayerHeightCap,
  mergeVariantHeights,
  resolvePreviewPlayback,
  previewSessionRefreshHandoff,
  previewSeekOptimisticUi,
  previewSeekNeedsServerWindow,
  resolveProgressivePreviewLevels,
  resolveProgressivePreviewLevelsAsync,
  seekYoutubeWindowHls,
  windowHlsVideoTimeSec,
  windowHlsVodTimeSec,
  isYoutubeWindowHlsPreview,
  isPositionInWindowHlsMux,
  isLongVodWindowPlaylist,
  longVodWindowState,
  slideLongVodWindowHls,
  type LongVodLevelDetails,
  longVodWindowOwnsTimeline,
  PREVIEW_SEEK_DEBOUNCE_MS,
  youtubePreviewAllowHeights,
  attachPreviewBufferingListeners,
  bufferingPaintMsFor,
  applyVideoLocalSeek,
  reloadWindowHlsAtPosition,
  shieldPreviewBuffering,
  playPreviewWithAudio,
  startPreviewPlayback,
  unlockPreviewAudioFromGesture,
  type PreviewLevelOption,
  isValidPreviewUrl,
  createPreviewSessionWithRetry,
  previewSessionCreateBody,
  takeEarlyPreviewSession,
  pinHlsToLowestLevel,
  waitForPreviewSessionReady,
} from './previewPlayerUtils';
import { PreviewTiming, waitVideoPlayable } from './previewTiming';
import { previewResolveErrorKey } from './previewResolveError';
import { PreviewStartTimeout } from './previewStartTimeout';
import { PREVIEW_DEFAULT_VOLUME } from './layoutUtils';
import { claimAudioFocus, claimAudioFocusIfNewest, noteUserUnpause, ownsAudioFocus, registerPreviewPlayback } from './previewPlaybackBus';
import { youtubeIframeCommand, youtubeIframeListen } from './youtubeEmbed';
import {
  EXPLORE_PANEL_DEFAULT_W,
  EXPLORE_PANEL_MIN_W,
  EXPLORE_PANEL_CHROME_H_EST,
  EXPLORE_VIDEO_ASPECT_DEFAULT,
  VIEWPORT_EDGE_LOCK,
  PanelResizeHandles,
  clampExplorePanelWidth,
  clampPopupWidthToViewport,
  layoutExplorePopupWindow,
  applyExplorePopupWindowPosition,
  applyExplorePopupFullscreenPosition,
  startExplorePanelWidthResize,
  startFloatingPanelDrag,
  type PanelPos,
  type ResizeEdge,
} from './explorePopupUtils';
import type { FrameRect } from './frameLayout';
import { frameWindowKey } from './frameLayout';
import { exploreSnapVideoWidth, useFrameSnapPin } from './frameSnap';
import { formatHmsFull } from './utils';
import { createFullscreenGate, FULLSCREEN_SETTLE_FALLBACK_MS, type FullscreenGate } from './utils/fullscreenGate';
import type { PreviewSessionResponse, AiAskResponse } from './types';
import type { ArchiveSearchHit, ArchiveVideoRow } from './archiveSearchUtils';
import { resolveVideoThumbnail, isSyntheticArchiveId } from './channelUtils';
import { channelVodSubline } from './channelUtils';
import { platformPreviewCtrlBtn, platformCardShadow, type PlatformStyleKey } from './platformStyles';
import { platformAccentColor } from './platformColors';
import { previewRetryAfterError, previewRetryMode, previewDeadlineVerdict, type PreviewRetryStage, type PreviewRetryState } from './previewRetry';

function explorePlatformKey(raw: string): PlatformStyleKey {
  const p = raw.toLowerCase();
  if (p === 'twitch') return 'twitch';
  if (p === 'youtube') return 'youtube';
  return 'kick';
}

const PREVIEW_KEY_SKIP_SEC = 5;
const PREVIEW_FS_CONTROLS_HIDE_MS = 200;

export interface ExplorePopupVod {
  url: string;
  title: string;
  platform: string;
  durationSec: number;
  platformListIndex: number;
  isClip: boolean;
  thumbnailUrl?: string | null;
  /** Channel metadata for the subline (days-ago · length · views). */
  created_at?: string | null;
  views?: number | null;
  duration_string?: string | null;
  /** Open the player already positioned at this VOD time (archive search seek-to-moment). */
  initialTimeSec?: number;
  /** Native archive video id (same value as archive DB videos.video_id) —
   *  enables the header's SEARCH THIS VIDEO button; absent → button hidden. */
  videoId?: string;
  /** Channel slug/login (broadcaster login for Twitch) — enables the CLIP button. */
  channel?: string;
  /** WS-3: detected channel language ('' / absent = unknown). */
  channel_language?: string | null;
}

interface ChannelExplorePopupProps {
  id: string;
  vod: ExplorePopupVod;
  zIndex: number;
  stackIndex: number;
  onClose: () => void;
  /** Hand the mini preview to the app MAIN preview: plays `timeSec` (VOD
   *  absolute). `chat` carries the chat-range markers selected in the mini
   *  preview's chat panel (null when neither start nor end is set). */
  onHandoffToMain: (
    vod: ExplorePopupVod,
    timeSec: number,
    trim?: { start: number; end: number } | null,
    chat?: ChatMarkers | null,
  ) => void;
  onRegisterSilence: (id: string, silence: () => void) => void;
  onUnregisterSilence: (id: string) => void;
  onBringToFront: () => void;
  /** Open an archive hit in the explore-player flow (App owns the popup stack). */
  onOpenHit: (hit: ArchiveSearchHit, video: ArchiveVideoRow | undefined) => void;
  /** Open a completed context-join output in Gallery for review. */
  onReviewJoinInGallery?: (downloadId: string) => void;
  /** When set, popup is snapped into a frame grid cell (frame mode). */
  frameSnapRect?: FrameRect | null;
  frameMode?: boolean;
  /** Release the popup from its frame cell so a drag can move it freely. */
  onUnsnap?: () => void;
}


function shouldIgnorePlayerKeyEvent(e: KeyboardEvent): boolean {
  if (e.ctrlKey || e.metaKey || e.altKey) return true;
  const el = e.target as HTMLElement;
  if (el.isContentEditable) return true;
  // The in-preview mini editor owns its arrow keys (they nudge the cut's
  // needles, whose role="slider" ARIA promises that to screen readers). Without
  // this the same keypress would also skip the video, so a focused needle would
  // move the cut AND the playhead.
  if (el.closest?.('[data-preview-mini-editor]')) return true;
  const tag = el.tagName;
  if (tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (tag === 'INPUT') {
    const type = (el as HTMLInputElement).type;
    return type !== 'range' && type !== 'checkbox' && type !== 'radio';
  }
  return false;
}

function ChannelExplorePopupInner({
  id,
  vod,
  zIndex,
  stackIndex,
  onClose,
  onHandoffToMain,
  onRegisterSilence,
  onUnregisterSilence,
  onBringToFront,
  onOpenHit,
  onReviewJoinInGallery,
  frameSnapRect = null,
  frameMode = false,
  onUnsnap,
}: ChannelExplorePopupProps) {
  const { t } = useI18n();
  const [playback, setPlayback] = useState<{
    url: string;
    kind: 'hls' | 'progressive';
    variantHeights?: number[];
    qualityLabels?: string[];
    activeHeight?: number;
  } | null>(null);
  const [loading, setLoading] = useState(true);
  const [buffering, setBuffering] = useState(false);
  const [ready, setReady] = useState(false);
  const [youtubeEmbed, setYoutubeEmbed] = useState<string | null>(null);
  const youtubeIframeRef = useRef<HTMLIFrameElement>(null);
  const [playing, setPlaying] = useState(false);
  const [muted, setMuted] = useState(false);
  const [volume, setVolume] = useState(PREVIEW_DEFAULT_VOLUME);
  const [volumeHovered, setVolumeHovered] = useState(false);
  const [qualityMenuOpen, setQualityMenuOpen] = useState(false);
  const [currentTime, setCurrentTime] = useState(0);
  /** Twitch clip editor open — transient notice in the transport row. */
  const [clipNotice, setClipNotice] = useState<{ kind: 'error' | 'ok'; text: string } | null>(null);
  /** Twitch clip mini-preview — opened at the current playhead. */
  const [clipPopup, setClipPopup] = useState<{
    url: string;
    broadcasterLogin: string;
    vodId: string;
    playheadSec: number;
    vodDurationSec: number;
    reuseSession?: { sessionId: string; trimTimeline: boolean } | null;
  } | null>(null);
  const clipNoticeTimerRef = useRef<number | null>(null);
  /** The pointerdown session this mount claimed, and for which url. */
  const earlyClaimRef = useRef<{ url: string; promise: Promise<PreviewSessionResponse> } | null>(null);
  const [mediaDurationSec, setMediaDurationSec] = useState(0);
  const [sessionDurationSec, setSessionDurationSec] = useState(0);
  const [windowHlsMuxEndSec, setWindowHlsMuxEndSec] = useState(0);
  // LONG-VOD WINDOW: the media playlist of an 8 h VOD is a ~60 s WINDOW, but the
  // rail must span the SESSION. Measured 2026-11-11: create answers
  // `duration_sec=28940`, hls.js reports `duration=62`, and the popup's rail went
  // `0-62` while the main player's went `0-28940` - so the seek branch added in
  // §76 could never fire (its guard asks whether the SESSION is longer than the
  // window). This state carries the span the manifest proved.
  const [longVodWindowSpanSec, setLongVodWindowSpanSec] = useState(0);
  const [panelWidth, setPanelWidth] = useState(EXPLORE_PANEL_DEFAULT_W);
  /** Chat-history column alongside the video; the panel reports its footprint.
   *  The container grows to panelWidth + footprint so the video never shrinks
   *  when the chat opens. The explore popup starts collapsed (strip only) so
   *  the mini preview is player-sized by default; the main preview starts
   *  closed too — only its header Chat toggle opens it. */
  const [chatInfo, setChatInfo] = useState<{ open: boolean; width: number }>(() => ({
    open: false,
    width: readPreviewChatPanelWidth(),
  }));
  // GUARDED WRITER - the closing edge of a render loop that React reports as
  // "Maximum update depth exceeded" in this component.
  //
  // The chain, measured by reading both ends rather than guessing:
  //   PreviewChatPanel renders `renderedW = open ? Math.min(width, widthCap) : 0`
  //   -> useEffect(PreviewChatPanel.tsx:1211) calls onLayoutChange({open, width})
  //   -> (raw setChatInfo, a NEW object every call) -> chatInfo
  //   -> chatTotal (line 230) -> containerW -> layoutExplorePopupWindow
  //   -> setPos / setPanelWidth -> maxWidth prop -> widthCap -> renderedW
  //
  // Every hop creates a fresh value, so the effect's deps change on every pass
  // and the cycle never closes. The fix is the SAME guard this file already
  // uses for setPos at line ~1315 (prev?.x === p.x && prev?.y === p.y ? prev :
  // p): return `prev` unchanged when the reported geometry is identical, so an
  // oscillating measurement settles instead of re-rendering. The behaviour is
  // unchanged - a genuinely different width still lands - and the callback is
  // stable, which also keeps it out of the panel's effect deps.
  const handleChatLayoutChange = useCallback((next: { open: boolean; width: number }) => {
    setChatInfo((prev) =>
      prev.open === next.open && prev.width === next.width ? prev : next,
    );
  }, []);
  const chatTotalRef = useRef(0);
  const chatTotal = chatInfo.open ? chatInfo.width + 8 : chatInfo.width; // gap-2 row
  chatTotalRef.current = chatTotal;
  const containerW = panelWidth + chatTotal;
  /** Chat-range markers (start/end) selected in the mini preview's chat
   *  panel — lifted via onMarkersChange so the Download handoff can carry
   *  them to the main preview (the next download writes the chat txt over
   *  [start, end]). */
  const chatMarkersRef = useRef<ChatMarkers>({ start: null, end: null });
  const handleChatMarkersChange = useCallback((markers: ChatMarkers) => {
    chatMarkersRef.current = markers;
  }, []);
  const [videoAspect, setVideoAspect] = useState(EXPLORE_VIDEO_ASPECT_DEFAULT);
  const [pos, setPos] = useState<PanelPos | null>(null);
  const [fullscreen, setFullscreen] = useState(false);
  const [fsControlsVisible, setFsControlsVisible] = useState(true);
  // True while the pointer is ON the transport bar (its heatmap strip
  // included). Owner, 2026-11-24: the hover reveal "ainda deve acontecer, mas
  // nao acontecer isso caso eu esteja com hover nas waves/heatmap" — the bar
  // hid 200 ms after the pointer reached it, `pointer-events-none` then dropped
  // the pointer onto the video, and the next mousemove revealed it again:
  // show/hide/show at mouse speed.
  const fsHoverRef = useRef(false);
  /** Arm the auto-hide, but never while the pointer rests on the bar itself. */
  const armFsHide = useCallback(() => {
    if (fsHideTimerRef.current) window.clearTimeout(fsHideTimerRef.current);
    if (!fullscreen) return;
    const tick = () => {
      if (fsHoverRef.current) {
        fsHideTimerRef.current = window.setTimeout(tick, PREVIEW_FS_CONTROLS_HIDE_MS);
        return;
      }
      setFsControlsVisible(false);
    };
    fsHideTimerRef.current = window.setTimeout(tick, PREVIEW_FS_CONTROLS_HIDE_MS);
  }, [fullscreen]);
  const [error, setError] = useState<string | null>(null);
  /** Docked archive-search panel (SEARCH THIS VIDEO) inside this popup. */
  const [archiveSearchOpen, setArchiveSearchOpen] = useState(false);
  /** Chat column open state — host-controlled (button next to Search), so
   *  the panel renders no collapsed side strip. */
  const [chatOpen, setChatOpen] = useState(false);
  /** Pointer over the seek slider, in strip pixels + seconds. The heatmap strip
   *  is drawn ON that slider and its message popup follows the cursor (owner
   *  order 2026-11-24); the slider keeps its own drag because the strip never
   *  listens to the mouse. */
  const [heatmapHover, setHeatmapHover] = useState<{ x: number; sec: number } | null>(null);
  /** Is the CHAT COLUMN allowed to mount yet?
   *
   *  Measured 2026-11-10 (headless, built bundle, `click→open` from the app's
   *  own timing row): the popup opens 24-36 ms after the click, and the chat
   *  column's mount effects ran INSIDE that segment — child passive effects
   *  flush before this popup's open effect, which is where `markOpen` lives.
   *  The column cannot paint with the frame anyway (it is the second surface
   *  and it renders `null` while closed), so it is armed one commit later:
   *  the first paint carries the player, and the archive fetch + emotes read
   *  still start before the media attaches. Opening chat arms it at once, so
   *  the Chat button never waits a frame. */
  const [chatArmed, setChatArmed] = useState(false);
  /** Experimental AI ask-about-channel. aiEnabled comes from a GET
   *  /api/settings on mount (the feature is off by default); the ask row is
   *  hidden entirely while disabled. */
  const [aiEnabled, setAiEnabled] = useState(false);
  /** "Save subtitles with downloads" (default on) — threaded into the in-preview
   *  mini editor so its cut respects the user's opt-out. */
  const [transcriptSidecar, setTranscriptSidecar] = useState(true);
  const [askOpen, setAskOpen] = useState(false);
  const [askQuestion, setAskQuestion] = useState('');
  const [askScope, setAskScope] = useState<'chat' | 'transcript' | 'all'>('all');
  const [askDays, setAskDays] = useState('');
  const [askLoading, setAskLoading] = useState(false);
  const [askError, setAskError] = useState<string | null>(null);
  const [askResult, setAskResult] = useState<AiAskResponse | null>(null);
  // Per-media preview retry: which single media failed + how many retries
  // already failed, so the overlay's RETRY button escalates stage → full.
  const [previewRetry, setPreviewRetry] = useState<PreviewRetryState | null>(null);
  const previewRetryRef = useRef<PreviewRetryState | null>(null);
  const previewRetryingRef = useRef(false);
  // LATEST duration without being an open-effect DEPENDENCY.
  //
  // `vod.durationSec` used to sit in the session-create effect's dep list, so a
  // duration that arrived a few ms after the click (the VOD row's metadata
  // landing after the popup opened) RESTARTED the whole open: measured in the
  // owner's own session 2026-10-31, `preview_open` click→open=75 ms, then
  // `retry` at open_ms=9, and `session_ready` only at open_ms=10402 — the first
  // create was thrown away and the second one paid the full resolve. A duration
  // is display + a trim hint; it is never a reason to re-create a session.
  const vodDurationRef = useRef(vod.durationSec);
  vodDurationRef.current = vod.durationSec;
  // Bumping these re-runs the session-create / playback-attach effects.
  const [sessionRetryTick, setSessionRetryTick] = useState(0);
  const [attachRetryTick, setAttachRetryTick] = useState(0);
  const setPreviewRetryBoth = useCallback((s: PreviewRetryState | null) => {
    previewRetryRef.current = s;
    setPreviewRetry(s);
  }, []);

  /** Record which stage failed for this popup's media, keeping the per-media
   *  retry count so the NEXT RETRY click escalates stage retry → full pipeline. */
  const markPreviewError = useCallback((stage: PreviewRetryStage) => {
    const wasRetry = previewRetryingRef.current;
    previewRetryingRef.current = false;
    setPreviewRetryBoth(previewRetryAfterError(previewRetryRef.current, vod.url, stage, wasRetry));
  }, [vod.url, setPreviewRetryBoth]);

  const videoRef = useRef<HTMLVideoElement>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  /** Hard bound for the 'Starting…' phase — see PreviewStartTimeout. */
  const previewStartTimeoutRef = useRef<PreviewStartTimeout | null>(null);
  const hlsRef = useRef<Hls | null>(null);
  // Reset on VOD change — hook manages the runtime copies, but the
  // setup effect needs to clear these before initialising a new preview.
  // keep in sync with hook's internal requestedHeightRef + appliedHeightRef
  const requestedHeightRef = useRef(0);
  const appliedHeightRef = useRef(0);
  const sessionIdRef = useRef<string | null>(null);
  const extractSourceRef = useRef('');
  const clipRelativeRef = useRef(false);
  const trimTimelineRef = useRef(false);
  const windowHlsMuxStartRef = useRef(0);
  const windowHlsMuxEndRef = useRef(0);
  const seekInflightRef = useRef(0);
  const seekLockedRef = useRef(false);
  const bufferingClearRef = useRef<(() => void) | null>(null);
  const sessionMetaRef = useRef<{
    variantHeights: number[];
    qualityLabels?: string[];
    activeHeight: number;
    /** Quality policy: YouTube session resolved without user auth — 360p only. */
    anonymous?: boolean;
    /** True for create_live_session sessions — YouTube live tiers allowed. */
    isLive?: boolean;
  } | null>(null);
  const fsHideTimerRef = useRef<number | null>(null);
  const initialPlayDoneRef = useRef(false);
  const panelWidthRef = useRef(EXPLORE_PANEL_DEFAULT_W);
  const videoAspectRef = useRef(EXPLORE_VIDEO_ASPECT_DEFAULT);
  const posRef = useRef<PanelPos | null>(null);
  const chromeHRef = useRef(EXPLORE_PANEL_CHROME_H_EST);
  // Bumped whenever the measured chrome height changes, so the snap-pin
  // layout effect re-runs and keeps the popup centered after late chrome
  // growth (error banner, subtitle row, etc.). chromeHRef alone is invisible
  // to React.
  const [chromeHVersion, setChromeHVersion] = useState(0);
  const videoWrapRef = useRef<HTMLDivElement>(null);
  const videoPointerRef = useRef<{ x: number; y: number; moved: boolean } | null>(null);
  /** Player column (video + chrome + optional archive-search dock). Its
   *  content height bounds the row, so the self-stretching chat column can
   *  never inflate the popup to the unbounded chat list height (~112k px). */
  const playerColRef = useRef<HTMLDivElement>(null);
  const playerRowRef = useRef<HTMLDivElement>(null);
  const fullscreenRef = useRef(false);
  fullscreenRef.current = fullscreen;
  const frameSnapRectRef = useRef(false);
  frameSnapRectRef.current = Boolean(frameSnapRect);
  /** Pinned row height (px); 0 = pre-measure (row auto-sized for one frame). */
  const playerColHRef = useRef(0);
  const volumeRef = useRef(PREVIEW_DEFAULT_VOLUME);
  /** This pane's audio-focus callback: MUTES, never pauses (see
   *  previewPlaybackBus). Registered with the shared bus AND with the App's
   *  explore map, so a new preview can make this one quiet without stopping it. */
  const silenceRef = useRef<() => void>(() => {});
  useEffect(() => {
    const silence = () => {
      const video = videoRef.current;
      if (!video || video.muted) return;
      video.muted = true;
      setMuted(true);
    };
    silenceRef.current = silence;
    const unregister = registerPreviewPlayback(silence);
    onRegisterSilence(id, silence);
    // OPENING a preview takes the sound. This fires in click order, so the pane
    // the user clicked last is the one they hear - a slow load of an earlier
    // pane can never take the sound back (see claimAudioFocusIfNewest).
    claimAudioFocus(silence);
    return () => {
      unregister();
      onUnregisterSilence(id);
    };
  }, [id, onRegisterSilence, onUnregisterSilence]);
  /** Experimental AI flag (off by default) + "save subtitles with
   *  downloads" (on by default) — read in ONE request, not two.
   *
   *  These were two independent useEffects, each firing its own
   *  GET /api/settings on mount. Measured 2026-10-14 by counting in-flight
   *  /api/ requests at the instant the preview session POST left the browser:
   *
   *    rep1  [/panel?limit=20000, /chat/emotes, /settings, /settings, /timing] = 5
   *    rep2  [/session/cookies/status, /panel?limit=20000, /settings, /settings, /timing] = 5
   *    rep3-5 [/panel?limit=20000, /settings, /settings, /timing] = 4
   *
   *  A browser allows 6 connections per HTTP/1.1 origin, and the session POST
   *  was the 6th: it sat in the queue behind /api/preview/panel (the chat
   *  fetch) instead of going out. The app own timing shows the server doing
   *  172 ms of the work while the client waited 10,470 ms.
   *
   *  One read instead of two frees a slot and removes a duplicate round-trip.
   *  The two flags are independent, so one failure keeps both defaults. */
  useEffect(() => {
    let alive = true;
    apiGet<{
      experimental_ai_enabled?: boolean;
      download_transcript_sidecar?: boolean;
    }>('/api/settings')
      .then((s) => {
        if (!alive) return;
        setAiEnabled(s.experimental_ai_enabled === true);
        setTranscriptSidecar(s.download_transcript_sidecar !== false);
      })
      .catch(() => { /* backend unreachable → AI hidden, sidecar keeps its default */ });
    return () => { alive = false; };
  }, []);
  /** One RAG question: local archive search + one LLM call (backend). */
  const askAi = async () => {
    const question = askQuestion.trim();
    if (!question || askLoading) return;
    setAskLoading(true);
    setAskError(null);
    try {
      const daysRaw = askDays.trim();
      const daysNum = daysRaw === '' ? null : Number(daysRaw);
      const days = daysNum !== null && Number.isFinite(daysNum) && daysNum >= 1
        ? Math.floor(daysNum)
        : null;
      const res = await apiPost<AiAskResponse>('/api/ai/ask', {
        channel: vod.channel ?? '',
        platform: vod.platform,
        question,
        scope: askScope,
        days,
      });
      setAskResult(res);
    } catch (err) {
      setAskError(err instanceof Error ? err.message : String(err));
      setAskResult(null);
    } finally {
      setAskLoading(false);
    }
  };
  const seekDebounceRef = useRef<number | null>(null);
  const playbackKindRef = useRef<'hls' | 'progressive'>('progressive');
  const pendingSeekSecRef = useRef<number | null>(null);
  /** One-shot seek-on-open (archive search): target + whether it was applied. */
  const initialSeekRef = useRef<{ target: number; consumed: boolean } | null>(null);
  const seekTargetRef = useRef<number | null>(null);
  const cachedProgressiveRef = useRef(false);
  const previewTimingRef = useRef<PreviewTiming | null>(null);
  const suppressPlayRef = useRef(false);
  /** Load start of the current preview — any user unpause at/after this
   *  timestamp suppresses the load-complete auto-pause (mini preview open
   *  and loading rule). */
  const loadingSinceRef = useRef(0);
  const platform = explorePlatformKey(vod.platform);
  useEffect(() => {
    playbackKindRef.current = playback?.kind ?? 'progressive';
  }, [playback?.kind]);

  // Height explosion guard: the row's height is content-driven and
  // PreviewChatPanel's `self-stretch` column grows to the unbounded
  // virtualized chat list (~112k px for a long VOD → whole popup becomes an
  // invisible overlay). Pin the row to the player column's content height.
  // `items-start` on the row keeps the video column at its natural content
  // height (never squeezed), while the chat panel's `self-stretch` re-engages
  // and matches the pinned row exactly. Direct style writes (not state) so the
  // position layout effect below reads the pinned height in the same commit.
  useLayoutEffect(() => {
    const row = playerRowRef.current;
    const col = playerColRef.current;
    if (!row || !col) return;
    if (fullscreen) {
      row.style.height = '';
      return;
    }
    // A SNAPPED window is bounded by its cell: the row must take the height the
    // chrome leaves, not its content height. Pinning the content height here is
    // what pushed the transport row past the cell border (measured 2026-11-24:
    // column 356 px inside a 259 px row, control row painted outside the case).
    if (frameSnapRect) {
      row.style.height = '';
      return;
    }
    const h = col.offsetHeight;
    if (h > 0) {
      playerColHRef.current = h;
      row.style.height = `${h}px`;
    }
  }, [fullscreen]);

  // Keep the pin exact as the column's content height changes (video aspect
  // resolves, chat opens/narrows the video, archive-search dock toggles,
  // viewport resize). Skipped while fullscreen so exiting fullscreen never
  // flashes a viewport-tall row.
  useEffect(() => {
    const col = playerColRef.current;
    if (!col) return;
    const ro = new ResizeObserver(() => {
      if (fullscreenRef.current) return;
      // A snapped window fits its cell instead of its content (see the guard above).
      if (frameSnapRectRef.current) return;
      const row = playerRowRef.current;
      const h = col.offsetHeight;
      if (row && h > 0 && h !== playerColHRef.current) {
        playerColHRef.current = h;
        row.style.height = `${h}px`;
      }
    });
    ro.observe(col);
    return () => ro.disconnect();
  }, []);

  // vaft midroll rotation — inert unless the player is a Twitch live session
  // (only Twitch live playlists contain 'stitched' segments). The backend
  // swaps the session's usher master to the next player type in place and the
  // same proxied URL serves the rotated stream; failure keeps stripping.
  const onAdRotation = useMemo(
    () => createTwitchAdRotationHandler({
      getSessionId: () => sessionIdRef.current,
      getHls: () => hlsRef.current,
      getVideo: () => videoRef.current,
      requestRotation: (sid) =>
        apiPost<{ ok?: boolean; master_url?: string }>(`/api/preview/live/rotate/${sid}`, {}),
    }),
    [],
  );

  const sessionHandoffRefs = {
    trimTimelineRef,
    windowHlsMuxStartRef,
    windowHlsMuxEndRef,
    extractSourceRef,
    pendingSeekSecRef,
    cachedProgressiveRef,
    sessionMetaRef,
  };

  const applySessionRefresh = useCallback((res: PreviewSessionResponse) => (
    previewSessionRefreshHandoff(
      vod.url,
      res,
      sessionHandoffRefs,
      setPlayback,
      () => videoRef.current?.currentTime ?? 0,
    )
  ), [vod.url]);

  const {
    previewLevels,
    qualityLevel,
    syncPlaybackToViewport,
    applyQuality,
    setPreviewLevels,
    setQualityLevel,
    setHlsRef,
    syncHlsLevels,
  } = usePreviewPlayer({
    videoRef,
    playback,
    sessionId: sessionIdRef.current,
    isClipPreview: vod.isClip,
    isYoutubePreview: platform === 'youtube',
    containerRef,
    trimTimelineRef: trimTimelineRef,
    onPreviewError: (msg) => {
      if (msg) {
        setError(msg);
        previewStartTimeoutRef.current?.settle();
        markPreviewError('playback');
      }
    },
  });

  // Instant preview: play the local 6s clip while the mini session boots.
  // The mini preview always opens at offset 0, so the clip window always applies.
  const instantPreview = useInstantPreview({
    url: vod.url,
    active: true,
    remoteReady: ready,
    startSec: 0,
  });


  const postYoutubeCommand = useCallback((func: string, args: unknown[] = []) => {
    youtubeIframeCommand(youtubeIframeRef.current, func, args);
  }, []);

  // Click-outside: close the quality menu on ANY mousedown outside
  // its own [data-quality-menu] wrapper.
  useEffect(() => {
    if (!qualityMenuOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      const target = e.target as HTMLElement;
      if (target.closest('[data-quality-menu]')) return;
      setQualityMenuOpen(false);
    };
    document.addEventListener('mousedown', onPointerDown);
    return () => document.removeEventListener('mousedown', onPointerDown);
  }, [qualityMenuOpen]);

  // ARM THE CHAT COLUMN — declared BEFORE the open effect on purpose.
  //
  // Child passive effects flush before the parent's, and the open effect below
  // is where the popup reports `click→open`. Mounting the column in the first
  // render put its mount effects (the archive panel fetch, the emotes read, the
  // resize callback) inside that measured segment; arming it here schedules the
  // mount for the commit that follows this flush, so the click pays only the
  // player. `chatOpen` in the render gate keeps the Chat button instant.
  useEffect(() => {
    setChatArmed(true);
  }, []);

  useEffect(() => {
    let cancelled = false;
    initialPlayDoneRef.current = false;
    setPlayback(null);
    setYoutubeEmbed(null);
    setLoading(true);
    setBuffering(false);
    setReady(false);
    setError(null);
    // Auto-pause guard: any user unpause at/after this instant suppresses
    // the load-complete pause when the mini preview finishes loading.
    loadingSinceRef.current = Date.now();
    // Synthetic watchdog ids (chat capture without an extracted videoId) have
    // no video — show the honest state instead of booting a 404 preview
    // session (watch?v=<synthetic> does not exist on YouTube).
    const syntheticVidMatch = /[?&]v=([^&/?#]+)/.exec(vod.url);
    if (platform === 'youtube' && syntheticVidMatch
        && isSyntheticArchiveId(decodeURIComponent(syntheticVidMatch[1]))) {
      setLoading(false);
      setError('Live chat capture — no video');
      return;
    }
    // Archive search seek-to-moment: position the fresh session at the hit
    // offset. HLS/progressive consume this via pendingSeekSecRef when the
    // media attaches; window-HLS (YouTube trim timeline) skips that and the
    // ready-fallback below re-seeks through the full remux path.
    initialSeekRef.current = vod.initialTimeSec != null && vod.initialTimeSec > 0
      ? { target: vod.initialTimeSec, consumed: false }
      : null;
    pendingSeekSecRef.current = vod.initialTimeSec ?? null;
    // A manual open (or new media) starts a fresh retry budget; a
    // RETRY-triggered run keeps it so a repeated failure escalates.
    if (!previewRetryingRef.current) {
      setPreviewRetryBoth(null);
    }
    setMediaDurationSec(0);
    setSessionDurationSec(0);
    setWindowHlsMuxEndSec(0);
    setLongVodWindowSpanSec(0);
    if (vodDurationRef.current > 0) {
      setSessionDurationSec(Math.floor(vodDurationRef.current));
      setMediaDurationSec(vodDurationRef.current);
    }
    trimTimelineRef.current = false;
    setPreviewLevels(NO_PREVIEW_LEVELS);
    setQualityLevel(0);
    setQualityMenuOpen(false);
    requestedHeightRef.current = 0;
    appliedHeightRef.current = 0;
    // A retry re-runs this effect (sessionRetryTick is a dep). See
    // PreviewTiming.isRetryOf: restarting the clock there made a retried open
    // look FASTER than the click the user actually made, and reported
    // click→open=-1 because the gesture had already been consumed.
    const openKey = vod.url.slice(0, 80);
    const priorTiming = previewTimingRef.current;
    const timing = priorTiming?.isRetryOf(openKey)
      ? priorTiming
      : new PreviewTiming(platform ?? 'unknown', 'explore');
    previewTimingRef.current = timing;
    if (timing.isRetryOf(openKey)) timing.mark('retry');
    else timing.markOpen(openKey);

    // Hard bound on the 'Starting…' phase: from here until canplay (or a
    // terminal error). A hung session-create or playback that never starts
    // would otherwise spin the loading overlay forever — surface the RETRY
    // UI instead. Mirrors the main-preview guard in App.tsx.
    const armedGen = sessionRetryTick;
    const guard = new PreviewStartTimeout(vod.url, {
      onTimeout: (_url, stage) => {
        if (armedGen !== sessionRetryTick) return false;
        // Same guard as App.tsx: the 'Starting' phase never reached canplay, so
        // the deadline was spent before first output in both stages.
        const deadline = previewDeadlineVerdict({ stage, firstOutputArrived: false });
        setError(t(deadline.messageKey));
        markPreviewError(stage);
        // Terminal timing event. Without one the log's last word was the fast
        // preview_open line, so a click that hung and then failed read as a
        // success in the very log kept to catch it.
        timing.markFailed(`start_timeout:${stage}`);
        hlsRef.current?.destroy();
        hlsRef.current = null;
        setLoading(false);
        setBuffering(false);
        return true;
      },
    });
    previewStartTimeoutRef.current = guard;
    guard.start();

    // Never embed youtube.com: controls=0 cannot suppress every native overlay.
    // Use the same proxied media pipeline as every other platform so only the
    // application's controls receive pointer/keyboard input.
    (async () => {
      try {
        const playerCap = measurePlayerHeightCap(videoWrapRef.current, videoAspectRef.current);
        const preferHeight = initialPreviewPreferHeight(vod.isClip, playerCap, {
          youtube: platform === 'youtube',
        });
        // CLIP QUALITY LABELS ARE NOT FETCHED HERE AT ALL. This used to be one
        // arm of `await Promise.all([clipInfoPromise, sessionPromise])`, so a
        // preview that was already resolved waited for a request that only
        // supplies quality LABELS. MEASURED 2026-11-23 on the owner's own
        // YouTube short (shorts/bQ63Ww5uu0A): the session resolved on the
        // server in 33 ms with all six heights, `/api/info/clip?…shorts…`
        // answered in 25 766 ms (a Short is not a clip; the route falls through
        // to the whole long-form `get_video_info`), and `session_ready` was
        // 25 720 ms — the picture waited on a label fetch 780× longer than the
        // resolve it was merged into. The labels this popup actually renders
        // come from `resolveProgressivePreviewLevelsAsync` (below), which is
        // already asynchronous and already merges them into the session meta.
        // start the session create immediately with crop_end=0
        // (backend falls back to extract duration) — don't block the click on
        // /api/info/video which can take 30-60s on a cold YouTube URL. Fire
        // the info fetch in parallel; if it returns a real duration, send a
        // seek to clamp the trim window.
        const knownDuration = vodDurationRef.current;
        // A session started at POINTERDOWN is already in flight (or answered):
        // claim it instead of asking again. The claim is exclusive, so the popup
        // that opens is the session's only owner — no duplicate POST, no orphan.
        // A row opened by any other route (archive search, drag-drop) has no
        // early entry and takes the unchanged create path below.
        //
        // CLAIM ONCE PER MOUNT. StrictMode runs this effect twice on the same
        // instance; the first run consumed the entry, so the second found null
        // and POSTed — MEASURED 2026-11-09 (probe-click-lane.mjs): a warm
        // YouTube click made the 8 ms disk GET *and* a 94 ms POST for the same
        // row. The ref holds the claim for this url; a rejected claim is
        // dropped so a retry starts fresh.
        const heldClaim = earlyClaimRef.current;
        let early: Promise<PreviewSessionResponse> | null;
        if (heldClaim && heldClaim.url === vod.url) {
          early = heldClaim.promise;
        } else {
          early = takeEarlyPreviewSession(vod.url);
          if (early) {
            const claimed = early;
            earlyClaimRef.current = { url: vod.url, promise: claimed };
            claimed.catch(() => {
              if (earlyClaimRef.current?.promise === claimed) earlyClaimRef.current = null;
            });
          }
        }
        const sessionPromise = early ?? createPreviewSessionWithRetry(
          previewSessionCreateBody(vod.url, knownDuration, preferHeight),
          guard.signal ?? undefined,
        );
        // The CLIP-LABEL fetch is gone from this path (see above): the session
        // alone decides when the picture starts.
        const created = await sessionPromise;
        if (cancelled) {
          // StrictMode runs this effect twice. The in-flight dedup
          // in createPreviewSessionWithRetry ensures both runs share the SAME
          // underlying POST and receive the same session_id. The guard below
          // still correctly identifies orphans: the ref is the session_id
          // that the effect applied, and if this run was cancelled its session
          // is the orphan. Remove the guard only if the dedup contract changes.
          const orphanSid = created.session_id;
          setTimeout(() => {
            if (sessionIdRef.current !== orphanSid) {
              void apiDelete(`/api/preview/session/${orphanSid}`).catch(() => {});
            }
          }, 5000);
          return;
        }
        // INSTANT CREATE: the POST answers before the upstream resolve finishes,
        // so this body holds placeholders (`kind=hls`, no variants,
        // `trim_timeline=false`, duration 0). Attaching the shell paints
        // nothing: measured 2026-11-11, a Twitch clip clicked from this popup
        // got `session_created kind=hls resolving=true`, attached the empty
        // master, and died at `preview_failed open_ms=60880
        // reason=start_timeout:playback` while the resolved progressive MP4 was
        // ready seconds earlier. The poll returns the RESOLVED body — the same
        // contract App.tsx's openPreview uses.
        let res = created;
        if (created.resolving === true) {
          timing.mark('session_pending');
          const resolved = await waitForPreviewSessionReady(created.session_id, apiGet);
          if (cancelled) return;
          if (!resolved.ok || !resolved.session) {
            timing.mark('session_resolve_failed');
            // An ANSWER is not silence — map the server reason, keep the
            // deadline wording for a poll that received nothing.
            throw new Error(t(resolved.outcome === 'answered' && resolved.error
              ? previewResolveErrorKey(resolved.error, vod.url)
              : previewDeadlineVerdict({ stage: 'session', firstOutputArrived: false }).messageKey));
          }
          res = resolved.session;
        }
        // res.duration_sec comes from the extract — prefer it over
        // the channel-list hint (which is 0 for YouTube RSS rows).
        guard.markCreateResolved();
        if (res.duration_sec && res.duration_sec > 0) {
          setSessionDurationSec(Math.floor(res.duration_sec));
        }
        trimTimelineRef.current = res.trim_timeline === true;
        windowHlsMuxStartRef.current = res.window_hls_mux_start ?? 0;
        windowHlsMuxEndRef.current = res.window_hls_mux_end ?? 0;
        cachedProgressiveRef.current = res.cached_progressive === true;
        setWindowHlsMuxEndSec(res.window_hls_mux_end ?? 0);
        const resolved = resolvePreviewPlayback(vod.url, res);
        // No pre-warm here: see the App.tsx note (measured 2026-11-09, it cost
        // more than it saved and the run-to-run noise exceeds the effect).
        const mergedQualityLabels = res.quality_labels?.length ? res.quality_labels : undefined;
        const activeHeight = res.active_height ?? preferHeight;
        sessionMetaRef.current = {
          variantHeights: res.variant_heights ?? [],
          qualityLabels: mergedQualityLabels,
          activeHeight,
          anonymous: res.anonymous === true,
          isLive: res.is_live === true,
        };
        sessionIdRef.current = res.session_id;
        timing.setSessionId(res.session_id);
        timing.mark('session_ready', `kind=${res.kind} trim=${res.trim_timeline === true}`);
        extractSourceRef.current = res.extract_source ?? '';
        console.info('[VOD.RIP preview] resolve_ms=', Math.round(res.resolve_ms ?? 0));
        if (extractSourceRef.current) {
          console.info('[VOD.RIP preview] extract_source=', extractSourceRef.current);
        }
        setPlayback({
          ...resolved,
          variantHeights: res.variant_heights ?? [],
          qualityLabels: mergedQualityLabels,
          activeHeight,
        });
      } catch (err: unknown) {
        if (!cancelled) {
          const msg = err instanceof Error ? err.message : 'Could not start player';
          setError(msg);
          setLoading(false);
          guard.settle();
          markPreviewError('session');
          timing.markFailed(`session: ${msg}`.slice(0, 160));
        }
      }
    })();

    return () => {
      cancelled = true;
      // Invalidate any in-flight seek so its async callbacks become no-ops.
      seekInflightRef.current += 1;
      seekTargetRef.current = null;
      seekLockedRef.current = false;
      pendingSeekSecRef.current = null;
      bufferingClearRef.current = null;
      if (seekDebounceRef.current != null) {
        window.clearTimeout(seekDebounceRef.current);
        seekDebounceRef.current = null;
      }
      const hls = hlsRef.current;
      if (hls) {
        try {
          hls.stopLoad();
          hls.detachMedia();
          hls.destroy();
        } catch {
          /* ignore */
        }
        hlsRef.current = null;
      }
      const video = videoRef.current;
      if (video) {
        detachProgressivePreview(video);
      }
      if (document.fullscreenElement === containerRef.current) {
        void document.exitFullscreen().catch(() => {});
      }
      setYoutubeEmbed(null);
      const sid = sessionIdRef.current;
      sessionIdRef.current = null;
      sessionMetaRef.current = null;
      if (sid) {
        void apiDelete(`/api/preview/session/${sid}`).catch(() => {});
      }
      previewStartTimeoutRef.current?.settle();
    };
  }, [vod.url, sessionRetryTick]);

  /**
   * RETRY button for THIS popup's media only. First click re-runs just the
   * failed stage; after a failed retry the next click runs the full pipeline
   * end-to-end for this media (drop stale session + force fresh backend
   * extract — never touches other popups or channel rows).
   */
  const retryPreview = useCallback(() => {
    const ctx = previewRetryRef.current;
    if (!ctx) return;
    setError(null);
    previewRetryingRef.current = true;
    const mode = previewRetryMode(ctx);
    void (async () => {
      try {
        if (mode === 'full') {
          const sid = sessionIdRef.current;
          if (sid) {
            try { await apiDelete(`/api/preview/session/${sid}`); } catch { /* ignore */ }
          }
          // Clear the backend's per-URL caches (fatal/negative extract caches
          // live 30-300s) so the fresh POST re-extracts instead of re-raising.
          try { await apiPost('/api/preview/invalidate', { url: ctx.url }); } catch { /* ignore */ }
        }
        if (mode === 'stage' && ctx.stage === 'playback') {
          // Stage retry: re-attach playback to the SAME session — the attach
          // effect reports success (canplay clears the context) or failure
          // (markPreviewError escalates attempts). No new session.
          setAttachRetryTick((t) => t + 1);
          return;
        }
        // Session-stage retry and full retries both re-run create + attach.
        setSessionRetryTick((t) => t + 1);
      } catch { /* no-op */ }
    })();
  }, []);










  const togglePlay = useCallback(() => {
    if (youtubeEmbed) {
      if (!ready) return;
      if (playing) {
        postYoutubeCommand('pauseVideo');
        setPlaying(false);
      } else {
        postYoutubeCommand('setVolume', [Math.round(volumeRef.current * 100)]);
        postYoutubeCommand(muted ? 'mute' : 'unMute');
        postYoutubeCommand('playVideo');
        setPlaying(true);
        noteUserUnpause();
        claimAudioFocus(silenceRef.current);
      }
      return;
    }
    const video = videoRef.current;
    if (!video || !ready) return;
    if (!video.paused && video.muted) {
      // A pane playing muted because another preview owns the sound: the first
      // click TAKES the sound (this is what the user means by clicking a
      // playing pane). A second click pauses it.
      unlockPreviewAudioFromGesture(video, setMuted, volumeRef.current);
      noteUserUnpause();
      claimAudioFocus(silenceRef.current);
      return;
    }
    if (video.paused) {
      unlockPreviewAudioFromGesture(video, setMuted, volumeRef.current);
      noteUserUnpause();
      claimAudioFocus(silenceRef.current);
      void playPreviewWithAudio(video, setMuted, volumeRef.current).then(() => {
        setPlaying(!video.paused);
      });
    } else {
      video.pause();
      setPlaying(false);
    }
  }, [ready, playing, youtubeEmbed, postYoutubeCommand]);

  const setVolumeLevel = useCallback((level: number) => {
    const v = Math.max(0, Math.min(1, level));
    if (youtubeEmbed) {
      postYoutubeCommand('setVolume', [Math.round(v * 100)]);
      if (v > 0) volumeRef.current = v;
      setVolume(v);
      postYoutubeCommand(v <= 0 ? 'mute' : 'unMute');
      setMuted(v <= 0);
      if (v > 0) {
        noteUserUnpause();
        claimAudioFocus(silenceRef.current);
      }
      return;
    }
    const video = videoRef.current;
    if (!video) return;
    video.volume = v;
    if (v > 0) volumeRef.current = v;
    setVolume(v);
    if (v <= 0) {
      video.muted = true;
      setMuted(true);
    } else {
      video.muted = false;
      setMuted(false);
      // An explicit unmute is the user choosing this pane as the audible one;
      // every other preview goes quiet but keeps playing.
      noteUserUnpause();
      claimAudioFocus(silenceRef.current);
    }
  }, [youtubeEmbed, postYoutubeCommand]);

  useEffect(() => {
    if (!youtubeEmbed) return;
    const onMessage = (event: MessageEvent) => {
      // YouTube's IFrame API delivers `infoDelivery` events with `currentTime`
      // via postMessage. Match by `event.source` against the iframe's
      // contentWindow — origin alone is unreliable for YT embeds.
      const iframe = youtubeIframeRef.current;
      if (!iframe || event.source !== iframe.contentWindow) {
        if (event.origin !== 'https://www.youtube.com') return;
      }
      let data: any;
      try { data = typeof event.data === 'string' ? JSON.parse(event.data) : event.data; } catch { return; }
      if (!data || data.event !== 'infoDelivery') return;
      const state = Number(data?.info?.playerState);
      if (state === 1) setPlaying(true);
      else if (state === 2 || state === 0) setPlaying(false);
      const t = Number(data?.info?.currentTime);
      if (Number.isFinite(t)) {
        const target = seekTargetRef.current;
        if (target != null) {
          if (Math.abs(t - target) > 1.5) return;
          seekTargetRef.current = null;
        }
        setCurrentTime(t);
      }
    };
    youtubeIframeListen(youtubeIframeRef.current);
    const poll = window.setInterval(() => {
      // Same reason as App.tsx's bridge tick: hidden tabs do not need it, and
      // this interval is multiplied by every stacked explore popup.
      if (document.hidden) return;
      youtubeIframeListen(youtubeIframeRef.current);
      postYoutubeCommand('getCurrentTime');
    }, 250);
    window.addEventListener('message', onMessage);
    return () => {
      window.clearInterval(poll);
      window.removeEventListener('message', onMessage);
    };
  }, [youtubeEmbed, postYoutubeCommand]);

  const vodSpanSec = sessionDurationSec > 0 ? sessionDurationSec : vod.durationSec;
  const effectiveDurationSec = resolvePreviewDurationSec(
    mediaDurationSec,
    vodSpanSec,
    isYoutubeWindowHlsPreview(
      platform === 'youtube',
      playback?.kind ?? 'progressive',
      windowHlsMuxEndSec,
    )
      // A long-VOD WINDOW is not a short video: the timeline is the VOD's, the
      // same rule the main player applies (`previewTrimTimelineRef`).
      || (platform !== 'youtube' && longVodWindowOwnsTimeline(vodSpanSec, longVodWindowSpanSec)),
  );

  const windowHlsTimeline = trimTimelineRef.current
    || isYoutubeWindowHlsPreview(
      platform === 'youtube',
      playback?.kind ?? 'progressive',
      windowHlsMuxEndSec,
    );

  const seekVideo = useCallback((sec: number) => {
    const t = Math.max(0, Math.min(sec, effectiveDurationSec));
    if (youtubeEmbed) {
      if (!ready) return;
      // Ignore delayed pre-seek infoDelivery events until the iframe reaches
      // this position; otherwise the controlled timeline visibly rewinds.
      seekTargetRef.current = t;
      setCurrentTime(t);
      previewTimingRef.current?.markSeekStart(t);
      postYoutubeCommand('seekTo', [t, true]);
      return;
    }
    const video = videoRef.current;
    if (!video || !ready) return;
    pinHlsToLowestLevel(hlsRef.current);
    const windowHlsSeek = trimTimelineRef.current
      || isYoutubeWindowHlsPreview(
        platform === 'youtube',
        playbackKindRef.current,
        windowHlsMuxEndRef.current,
      );
    seekTargetRef.current = t;
    const optimistic = previewSeekOptimisticUi(
      platform === 'youtube',
      trimTimelineRef.current,
      playbackKindRef.current,
    );
    if (optimistic) setCurrentTime(t);
    previewTimingRef.current?.markSeekStart(t);

    const applyLocal = (videoTime: number) => {
      if (Math.abs(video.currentTime - videoTime) > 0.2) {
        video.currentTime = videoTime;
      }
    };

    const finishSeek = () => {
      seekTargetRef.current = null;
      setCurrentTime(t);
    };

    const sid = sessionIdRef.current;
    // LONG-VOD WINDOW (Kick/Twitch) - the same rule the main preview follows,
    // and this popup was missing it entirely. A Kick/Twitch long VOD is served
    // as a ~60 s WINDOW of a 2 000+ entry playlist, placed on the recording's own
    // timeline; a local `currentTime` write outside that window lands nowhere
    // (the audit measured 2026-11-11: `applyLocal(t)` at the bottom of this
    // function was the only path a Kick/Twitch seek could take). Inside the
    // window it is a local seek; outside it, the SERVER window must move.
    {
      const hlsWindow = hlsRef.current;
      const windowDetails = (hlsWindow?.levels?.[0] as { details?: LongVodLevelDetails } | undefined)
        ?.details;
      if (
        sid
        && hlsWindow
        && platform !== 'youtube'
        && isLongVodWindowPlaylist(windowDetails, vodSpanSec)
      ) {
        const win = longVodWindowState(windowDetails);
        if (win) {
          const seekId = ++seekInflightRef.current;
          const resumePlay = !video.paused;
          const sessionId = sid;
          const winStart = win.startSec;
          const winEnd = winStart + win.spanSec;
          seekLockedRef.current = true;
          if (t >= winStart - 0.5 && t <= winEnd + 0.5) {
            // Already in the served window: a local seek on the VOD timeline.
            void applyVideoLocalSeek(video, t)
              .then(() => {
                if (seekId !== seekInflightRef.current) return;
                seekLockedRef.current = false;
                finishSeek();
                bufferingClearRef.current?.();
                setBuffering(false);
                waitVideoPlayable(
                  video,
                  previewTimingRef.current ?? new PreviewTiming(platform ?? 'unknown', 'explore'),
                  30_000,
                  t,
                );
                if (resumePlay) void video.play().then(() => setPlaying(true)).catch(() => {});
              })
              .catch(() => {
                if (seekId !== seekInflightRef.current) return;
                seekTargetRef.current = null;
                seekLockedRef.current = false;
                setBuffering(false);
              });
            return;
          }
          video.pause();
          setPlaying(false);
          setBuffering(true);
          shieldPreviewBuffering(45_000);
          void slideLongVodWindowHls(hlsWindow, sessionId, video, t, effectiveDurationSec)
            .then((moved) => {
              if (seekId !== seekInflightRef.current) return;
              seekLockedRef.current = false;
              finishSeek();
              bufferingClearRef.current?.();
              setBuffering(false);
              if (moved) {
                windowHlsMuxStartRef.current = moved.offsetSec;
                windowHlsMuxEndRef.current = moved.offsetSec + moved.spanSec;
              }
              waitVideoPlayable(
                video,
                previewTimingRef.current ?? new PreviewTiming(platform ?? 'unknown', 'explore'),
                30_000,
                t,
              );
              if (resumePlay) void video.play().then(() => setPlaying(true)).catch(() => {});
            })
            .catch((err: unknown) => {
              if (seekId !== seekInflightRef.current) return;
              const reason = err instanceof Error ? err.message : String(err);
              previewTimingRef.current?.mark('long_vod_window_failed', reason);
              setError(reason || 'Seek failed');
              seekTargetRef.current = null;
              seekLockedRef.current = false;
              setBuffering(false);
            });
          return;
        }
      }
    }
    if (windowHlsSeek && sid && platform === 'youtube') {
      // Invalidate any previous seek before starting the next one so callbacks
      // for the old one become no-ops and cannot leak the timeline lock.
      const seekId = ++seekInflightRef.current;
      const clearLockIfCurrent = () => {
        if (seekId === seekInflightRef.current) {
          seekLockedRef.current = false;
          setBuffering(false);
        }
      };
      const muxStart = windowHlsMuxStartRef.current;
      const muxEnd = windowHlsMuxEndRef.current;
      const resumePlay = !video.paused;
      if (isPositionInWindowHlsMux(t, muxStart, muxEnd)) {
        seekLockedRef.current = true;
        // The slider already jumped optimistically in seekVideoDebounced.
        // applyVideoLocalSeek pauses during the seek so the decoder does not
        // play forward from the previous keyframe to the target.
        void applyVideoLocalSeek(video, windowHlsVideoTimeSec(t, muxStart))
          .then(() => {
            if (seekId !== seekInflightRef.current) return;
            seekLockedRef.current = false;
            finishSeek();
            bufferingClearRef.current?.();
            setBuffering(false);
            if (resumePlay) void video.play().then(() => setPlaying(true)).catch(() => {});
          })
          .catch(() => {
            if (seekId !== seekInflightRef.current) return;
            seekTargetRef.current = null;
            clearLockIfCurrent();
          });
        return;
      }
      // Out-of-window seek: keep the slider at the target (already set
      // optimistically) and wait for the backend remux. Do not touch
      // video.currentTime until the new chunk is ready — the old window does
      // not contain the target, so any local seek would snap to the wrong frame.
      seekLockedRef.current = true;
      video.pause();
      setPlaying(false);
      shieldPreviewBuffering(120_000);
      // Show loading immediately so the user knows the requested frame is being
      // prepared while the backend remuxes.
      setBuffering(true);
      let slowSpinner: number | undefined;
      void (async () => {
        try {
          slowSpinner = window.setTimeout(() => setBuffering(true), 800);
          const { muxStart: newStart, muxEnd: newEnd, remuxed } = await seekYoutubeWindowHls(sid, t, apiPost, apiGet, 12_000);
          if (seekId !== seekInflightRef.current) return;
          windowHlsMuxStartRef.current = newStart;
          windowHlsMuxEndRef.current = newEnd;
          setWindowHlsMuxEndSec(newEnd);
          const videoTime = windowHlsVideoTimeSec(t, newStart);
          if (remuxed && hlsRef.current) {
            await reloadWindowHlsAtPosition(
              hlsRef.current,
              sid,
              video,
              videoTime,
            );
          } else {
            await applyVideoLocalSeek(video, videoTime);
          }
          if (seekId !== seekInflightRef.current) return;
          seekLockedRef.current = false;
          finishSeek();
          bufferingClearRef.current?.();
          waitVideoPlayable(video, previewTimingRef.current ?? new PreviewTiming(platform, 'explore'));
          if (resumePlay) void video.play().then(() => setPlaying(true)).catch(() => {});
        } catch (err: unknown) {
          if (seekId === seekInflightRef.current) {
            setError(err instanceof Error ? err.message : 'Seek failed');
            seekTargetRef.current = null;
          }
        } finally {
          if (slowSpinner !== undefined) window.clearTimeout(slowSpinner);
          clearLockIfCurrent();
        }
      })();
      return;
    }

    if (
      platform === 'youtube'
      && !trimTimelineRef.current
      && playbackKindRef.current === 'progressive'
      && !cachedProgressiveRef.current
      && sid
      && t > 60
      // Same rule as App.tsx: the element seeks its own resource natively;
      // only a windowed encode (`seekable` ending before the target) needs the
      // server to hand back another window.
      && previewSeekNeedsServerWindow(video.seekable, t)
    ) {
      // Show a teaser frame at the target immediately while /refresh resolves
      // the full-window progressive URL in the background.
      applyLocal(t);
      pendingSeekSecRef.current = t;
      setBuffering(true);
      void apiPost<PreviewSessionResponse>(`/api/preview/session/${sid}/refresh`, {})
        .then((res) => {
          // The element already played ~0.5s past t while the refresh was in
          // flight. Resume the handoff from the LIVE position — re-seeking to
          // the original t would visibly replay the same half second.
          pendingSeekSecRef.current = video.currentTime;
          if (applySessionRefresh(res)) {
            finishSeek();
            setBuffering(false);
            return;
          }
          // No handoff: same progressive stream, element is already at/past
          // the target — do NOT re-seek (that was the seek-repeat glitch).
          waitVideoPlayable(
            video,
            previewTimingRef.current ?? new PreviewTiming(platform ?? 'unknown', 'explore'),
          );
          finishSeek();
        })
        .catch(() => {
          waitVideoPlayable(
            video,
            previewTimingRef.current ?? new PreviewTiming(platform ?? 'unknown', 'explore'),
          );
          finishSeek();
        })
        .finally(() => setBuffering(false));
      return;
    }

    applyLocal(t);
    waitVideoPlayable(
      video,
      previewTimingRef.current ?? new PreviewTiming(platform ?? 'unknown', 'explore'),
    );
    finishSeek();
  }, [ready, effectiveDurationSec, platform, applySessionRefresh, youtubeEmbed, postYoutubeCommand]);

  const seekVideoDebounced = useCallback((sec: number) => {
    const clamped = Math.max(0, Math.min(sec, effectiveDurationSec));
    seekTargetRef.current = clamped;
    if (previewSeekOptimisticUi(
      platform === 'youtube',
      trimTimelineRef.current,
      playbackKindRef.current,
    )) {
      setCurrentTime(clamped);
    }
    if (seekDebounceRef.current != null) {
      window.clearTimeout(seekDebounceRef.current);
    }
    seekDebounceRef.current = window.setTimeout(() => {
      seekDebounceRef.current = null;
      seekVideo(sec);
    }, PREVIEW_SEEK_DEBOUNCE_MS);
  }, [effectiveDurationSec, seekVideo]);

  const skip = useCallback((deltaSec: number) => {
    if (!ready) return;
    const video = videoRef.current;
    if (!video) return;
    const windowHlsSeek = trimTimelineRef.current
      || isYoutubeWindowHlsPreview(
        platform === 'youtube',
        playbackKindRef.current,
        windowHlsMuxEndRef.current,
      );
    const base = windowHlsSeek
      ? windowHlsMuxStartRef.current + video.currentTime
      : video.currentTime;
    seekVideo(base + deltaSec);
  }, [ready, seekVideo]);

  const focusPlayer = useCallback(() => {
    containerRef.current?.focus();
  }, []);

  // Spawned windows take focus (shared raise-to-front contract) — the popup
  // is the active surface the moment it opens.
  useEffect(() => {
    containerRef.current?.focus({ preventScroll: true });
  }, []);

  const onPanelResize = useCallback((e: ReactPointerEvent<HTMLDivElement>, edge: ResizeEdge) => {
    if (frameSnapRect) return;
    startExplorePanelWidthResize(e, edge, panelWidthRef, setPanelWidth, {
      panelEl: containerRef.current,
      aspect: videoAspectRef.current,
      posRef,
      setPos,
      // The drag resizes the video; the container is video + chat footprint.
      // Floor at the panel minimum (60 was below EXPLORE_PANEL_MIN_W and let
      // the player column collapse to a few px — buttons wrapped into the
      // chat panel).
      clampWidth: (w) =>
        Math.max(EXPLORE_PANEL_MIN_W, clampExplorePanelWidth(w + chatTotal, chromeHRef.current, videoAspectRef.current) - chatTotal),
    });
  }, [chatTotal, frameSnapRect]);

  const onPopupDrag = useCallback((e: ReactPointerEvent<HTMLElement>) => {
    if (fullscreen) return;
    // Dragging the body of a popup snapped into a frame cell releases it from
    // the cell so the same gesture can move it freely (a snapped popup would
    // otherwise be re-pinned to the cell by the layout effect).
    if (frameSnapRect) onUnsnap?.();
    const t = e.target as HTMLElement;
    if (t.closest('button, input, select, textarea, a, [role="slider"], [data-player-menu], [data-preview-chat-panel]')) return;
    const el = containerRef.current;
    if (!el) return;
    if (!posRef.current) {
      posRef.current = layoutExplorePopupWindow(el, panelWidthRef.current + chatTotal, posRef, stackIndex);
      setPos(posRef.current);
    }
    // No arm event here on purpose: FrameOverlay reads the window key off the
    // `data-frame-window` attribute on the pointerdown target (capture phase,
    // before this handler runs). The old bespoke 'explore-frame-arm' dispatch
    // had to stay in lockstep with FrameOverlay's own disarm handler or the
    // snap silently died — that ordering coupling is what made this fragile.
    startFloatingPanelDrag(e, posRef, setPos, el);
  }, [fullscreen, stackIndex, frameSnapRect, onUnsnap]);

  const fsGateRef = useRef<FullscreenGate | null>(null);
  if (fsGateRef.current === null) {
    fsGateRef.current = createFullscreenGate();
  }

  const toggleFullscreen = useCallback(() => {
    const container = containerRef.current;
    if (!container || !ready) return;
    // Gate: single in-flight transition, direction from the current fullscreen element.
    const dir = fsGateRef.current?.toggle(container);
    if (dir === 'enter') {
      // Optimistic state: unmount the chat column and apply the fullscreen
      // layout BEFORE the browser transition, so the chat can never be
      // captured inside the fullscreening container during the
      // fullscreenchange state-lag window (the 'chat swaps the whole screen'
      // flash). A recovery effect below reverts if the request is denied.
      setFullscreen(true);
      setFsControlsVisible(true);
      applyExplorePopupFullscreenPosition(container);
    }
  }, [ready]);

  const handleKeyDown = useCallback((e: KeyboardEvent) => {
    if (!ready) return;
    if (shouldIgnorePlayerKeyEvent(e)) return;
    const { key } = e;
    if (
      ![' ', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(key)
      && key.toLowerCase() !== 'f'
    ) {
      return;
    }
    e.preventDefault();
    e.stopPropagation();
    if (key === ' ') { togglePlay(); return; }
    if (key === 'ArrowLeft') { skip(-PREVIEW_KEY_SKIP_SEC); return; }
    if (key === 'ArrowRight') { skip(PREVIEW_KEY_SKIP_SEC); return; }
    if (key === 'ArrowUp') { setVolumeLevel(volumeRef.current + 0.1); return; }
    if (key === 'ArrowDown') { setVolumeLevel(volumeRef.current - 0.1); return; }
    if (key.toLowerCase() === 'f') { void toggleFullscreen(); }
  }, [ready, togglePlay, skip, setVolumeLevel, toggleFullscreen]);

  const bumpFsControls = useCallback(() => {
    setFsControlsVisible(true);
    armFsHide();
  }, [armFsHide]);

  useEffect(() => {
    const onFullscreenChange = () => {
      fsGateRef.current?.sync();
      const fs = document.fullscreenElement === containerRef.current;
      setFullscreen(fs);
      // Show the transport on enter and on exit; on enter, arm the auto-hide
      // so idle fullscreen still clears the overlay (mirrors App.tsx main
      // preview — the old `!fs` hid controls the instant fullscreen began,
      // leaving a fullscreen player with no exit, which felt like the app
      // "locked you out of doing anything").
      setFsControlsVisible(true);
      if (fsHideTimerRef.current) {
        window.clearTimeout(fsHideTimerRef.current);
        fsHideTimerRef.current = null;
      }
      if (fs) {
        fsHideTimerRef.current = window.setTimeout(() => {
          setFsControlsVisible(false);
        }, PREVIEW_FS_CONTROLS_HIDE_MS);
      }
      const el = containerRef.current;
      if (!el) return;
      if (fs) {
        applyExplorePopupFullscreenPosition(el);
      } else if (posRef.current) {
        // Store the clamped result: exiting fullscreen must not restore a
        // cached position the clamp rejects.
        const p = applyExplorePopupWindowPosition(el, posRef.current);
        posRef.current = p;
        setPos(p);
      } else {
        const p = layoutExplorePopupWindow(el, panelWidthRef.current + chatTotal, posRef, stackIndex);
        setPos(p);
      }
      void syncPlaybackToViewport(fs);
    };
    document.addEventListener('fullscreenchange', onFullscreenChange);
    return () => document.removeEventListener('fullscreenchange', onFullscreenChange);
  }, [stackIndex, syncPlaybackToViewport]);

  useEffect(() => {
    if (!ready || fullscreen) return;
    void syncPlaybackToViewport();
  }, [ready, fullscreen, panelWidth, videoAspect, chatTotal, syncPlaybackToViewport]);

  // Recovery for the optimistic fullscreen enter: if the browser denied the
  // request (no fullscreenchange fires), revert to the windowed layout
  // instead of leaving the popup stuck as a fullscreen overlay.
  useEffect(() => {
    if (!fullscreen) return;
    const t = window.setTimeout(() => {
      if (document.fullscreenElement !== containerRef.current) {
        setFullscreen(false);
        setFsControlsVisible(true);
      }
    }, FULLSCREEN_SETTLE_FALLBACK_MS + 100);
    return () => window.clearTimeout(t);
  }, [fullscreen]);

  // Frame snap pin — the shared placement math (see src/frameSnap.ts). This
  // popup used to inline it, which is why no other window family could snap.
  // `repinKey` carries only REAL geometry changes (measured chrome height,
  // stream aspect, chat column width); the cell rect itself is memoized in
  // App, so a timeupdate / chat tick / quality change no longer re-pins and
  // springs the window back.
  useFrameSnapPin({
    el: containerRef.current,
    rect: fullscreen ? null : frameSnapRect,
    posRef,
    setPos,
    fit: (inner) => {
      // FILL the cell. The panel used to cap its video at 92% of the cell and
      // derive its height from the video aspect, so a snapped panel was always
      // visibly smaller than the layout it was dropped into. The chat column
      // keeps its width; the video takes what is left and letterboxes inside it
      // (aspect preserved by the player, not by shrinking the window).
      const videoW = exploreSnapVideoWidth(inner.w, chatTotal);
      panelWidthRef.current = videoW;
      return { w: inner.w, h: inner.h };
    },
    // From the SAME number the ref holds - deriving it here as inner.w -
    // chatTotal is what went negative on a cell narrower than the chat column.
    onPin: () => setPanelWidth(panelWidthRef.current),
    repinKey: fullscreen ? null : `${chromeHVersion}|${videoAspect}|${chatTotal}`,
  });

  useLayoutEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    if (fullscreen) {
      applyExplorePopupFullscreenPosition(el);
      return;
    }
    if (frameSnapRect) return; // owned by useFrameSnapPin above
    const p = layoutExplorePopupWindow(el, containerW, posRef, stackIndex);
    setPos((prev) => (prev?.x === p.x && prev?.y === p.y ? prev : p));
  }, [fullscreen, containerW, videoAspect, stackIndex, frameSnapRect, chatTotal, chromeHVersion]);

  useEffect(() => {
    if (fullscreen || frameSnapRect) return;
    const fit = () => {
      // Clamp the total (video + chat) to the viewport budget; the video
      // keeps the remainder (60px floor while the chat is open).
      const totalW = clampExplorePanelWidth(
        panelWidthRef.current + chatTotalRef.current,
        chromeHRef.current,
        videoAspectRef.current,
      );
      const clampedW = Math.max(EXPLORE_PANEL_MIN_W, totalW - chatTotalRef.current);
      panelWidthRef.current = clampedW;
      setPanelWidth(clampedW);
      const el = containerRef.current;
      if (!el) return;
      const p = layoutExplorePopupWindow(el, totalW, posRef, stackIndex);
      setPos(p);
    };
    window.addEventListener('resize', fit);
    return () => window.removeEventListener('resize', fit);
  }, [fullscreen, stackIndex, frameSnapRect]);

  // The mini editor is inside the chrome (below videoWrapRef), so expanding it
  // changes the popup's chrome height. This feeds the measurement effect below
  // so the frame-mode snap pin re-centres instead of drifting.
  const [editorOpen, setEditorOpen] = useState(false);
  useEffect(() => {
    if (fullscreen || !containerRef.current || !videoWrapRef.current) return;
    const chromeH = containerRef.current.offsetHeight - videoWrapRef.current.offsetHeight;
    if (chromeH > 0 && Math.abs(chromeH - chromeHRef.current) >= 1) {
      chromeHRef.current = chromeH;
      setChromeHVersion((v) => v + 1);
    }
  }, [fullscreen, panelWidth, videoAspect, ready, error, editorOpen]);

  useEffect(() => {
    if (!playback?.url) return;
    let cancelled = false;
    let cleanup: (() => void) | undefined;
    let detachBuffering: (() => void) | undefined;

    const setup = () => {
      if (cancelled) return;
      const video = videoRef.current;
      if (!video) {
        requestAnimationFrame(setup);
        return;
      }
      // Live gets one segment plus a margin instead of 180 ms: a live-edge
      // `waiting` (playlist refresh, level switch, live-sync nudge) is not a
      // stall, and painting "Buffering…" over a picture that never stopped is
      // the owner's complaint. Same rule as App.tsx and LivePlayerPopup.
      const bufferingHandle = attachPreviewBufferingListeners(video, (stalling) => {
        if (!cancelled) setBuffering(stalling);
      }, bufferingPaintMsFor(sessionMetaRef.current?.isLive === true));
      bufferingClearRef.current = bufferingHandle.clearStall;
      detachBuffering = bufferingHandle.detach;
      const { url: playbackUrl, kind: playbackKind } = playback;
      // Per-attach: one 409->progressive switch, and a bounded reload budget for
      // any other manifest-level network fatal (see onError below).
      let flippedToProgressive = false;
      let networkReloads = 0;
      const reloadStartedAt = performance.now();

    setLoading(true);
    setBuffering(false);
    setReady(false);

    const onCanPlay = () => {
      // Playback genuinely started — any in-flight retry succeeded.
      previewRetryingRef.current = false;
      setPreviewRetryBoth(null);
      setReady(true);
      setBuffering(false);
      setLoading(false);
      previewStartTimeoutRef.current?.markReady();
      previewTimingRef.current?.mark('canplay');
      video.volume = PREVIEW_DEFAULT_VOLUME;
      volumeRef.current = PREVIEW_DEFAULT_VOLUME;
      setVolume(PREVIEW_DEFAULT_VOLUME);
      if (!initialPlayDoneRef.current && video.paused) {
        initialPlayDoneRef.current = true;
        // Take the SOUND only if nothing opened/resumed since this load began;
        // the other panes keep playing, muted (see claimAudioFocusIfNewest).
        claimAudioFocusIfNewest(silenceRef.current, loadingSinceRef.current);
        void startPreviewPlayback(video, setMuted, PREVIEW_DEFAULT_VOLUME).then(() => {
          setPlaying(!video.paused);
          // `startPreviewPlayback` unmUTES asynchronously, after another pane
          // may already have taken the sound. Measured 2026-11-15, 3 panes
          // opened 150 ms apart: all three ended rs=4 playing muted=true,
          // because each pane's late unmute beat the next pane's claim. The
          // ownership test is re-run here, once the sound is actually up.
          if (!ownsAudioFocus(silenceRef.current)) silenceRef.current();
          if (video.readyState >= 3 && !video.paused && video.currentTime > 0.02) {
            previewTimingRef.current?.markFirstPlayable('canplay_already_playing');
          }
        });
      }
    };

    const clearStallUi = () => {
      if (cancelled) return;
      setLoading(false);
      setBuffering(false);
    };
    video.addEventListener('playing', clearStallUi);
    video.addEventListener('playing', () => {
      previewTimingRef.current?.markFirstPlayable();
    }, { once: true });

    if (playbackKind === 'progressive') {
      const meta = sessionMetaRef.current;
      const activeH = meta?.activeHeight
        ?? playback.activeHeight
        ?? PREVIEW_CLIP_DEFAULT_HEIGHT;
      const syncProgressiveLevels = (
        mapped: PreviewLevelOption[],
        defaultIndex: number,
      ) => {
        if (cancelled) return;
        setPreviewLevels(mapped);
        setQualityLevel(defaultIndex);
        const picked = mapped[defaultIndex];
        if (picked?.height) requestedHeightRef.current = picked.height;
      };
      const levelOpts = {
        variantHeights: meta?.variantHeights ?? playback.variantHeights,
        qualityLabels: meta?.qualityLabels ?? playback.qualityLabels,
        initialHeight: activeH,
        allowHeights: vod.platform === 'youtube'
          ? youtubePreviewAllowHeights({
            isLive: meta?.isLive ?? false,
            anonymous: meta?.anonymous ?? false,
          })
          : undefined,
      };
      const immediate = resolveProgressivePreviewLevels(levelOpts);
      syncProgressiveLevels(immediate.mapped, immediate.defaultIndex);
      void resolveProgressivePreviewLevelsAsync(
        vod.url,
        levelOpts,
        async (clipUrl) => {
          const info = await apiGet<{ qualities?: string[] }>(
            `/api/info/clip?id=${encodeURIComponent(clipUrl)}`,
          );
          return info.qualities;
        },
      ).then(({ mapped, defaultIndex, qualityLabels: resolvedLabels }) => {
        if (resolvedLabels?.length && meta) {
          sessionMetaRef.current = { ...meta, qualityLabels: resolvedLabels };
        }
        if (mapped.length !== immediate.mapped.length) {
          syncProgressiveLevels(mapped, defaultIndex);
        }
      }).catch(() => { /* keep immediate levels */ });
      const onVideoError = () => {
        setError('Preview interrupted — try again');
        setLoading(false);
        previewStartTimeoutRef.current?.settle();
        markPreviewError('playback');
      };
      appliedHeightRef.current = activeH;
      const onLoadedMeta = () => {
        if (Number.isFinite(video.duration) && video.duration > 0) {
          setMediaDurationSec(Math.round(video.duration));
          clipRelativeRef.current = isClipRelativePreviewDuration(
            video.duration,
            vod.durationSec,
            vod.durationSec,
          );
        }
        // Archive seek-to-moment: progressive streams have no startPosition,
        // so land the initial offset on first metadata instead.
        const pending = pendingSeekSecRef.current;
        if (pending != null && pending > 0) {
          pendingSeekSecRef.current = null;
          seekTargetRef.current = pending;
          setCurrentTime(pending);
          video.currentTime = pending;
          const init = initialSeekRef.current;
          if (init) init.consumed = true;
        }
      };
      attachProgressivePreview(video, playbackUrl);
      const cleanupRecovery = bindProgressivePreviewRecovery({
        video,
        playbackUrl,
        getSessionId: () => sessionIdRef.current,
        youtube: platform === 'youtube',
        extractSource: extractSourceRef.current,
        getResumeSec: () => seekTargetRef.current ?? video.currentTime,
        apiPost,
        onRefreshing: () => setBuffering(true),
        onFatal: onVideoError,
        onSessionRefresh: (res) => {
          pendingSeekSecRef.current = seekTargetRef.current ?? video.currentTime;
          const ok = applySessionRefresh(res as PreviewSessionResponse);
          if (ok) setBuffering(false);
          return ok;
        },
      });
      video.addEventListener('loadedmetadata', onLoadedMeta, { once: true });
      video.addEventListener('canplay', onCanPlay, { once: true });
      cleanup = () => {
        video.removeEventListener('loadedmetadata', onLoadedMeta);
        video.removeEventListener('canplay', onCanPlay);
        video.removeEventListener('playing', clearStallUi);
        cleanupRecovery();
        detachProgressivePreview(video);
      };
      return;
    }

    if (Hls.isSupported()) {
      const dashSegTimeline = trimTimelineRef.current;
      const hlsConfig: Partial<Hls['config']> = {
        // Play-first: start playback once ~3 s are buffered instead of waiting
        // for 20 s (6 s delayed first frame on slow Twitch CDN fetches).
        // Window-HLS keeps a larger buffer because the chunk is muxed.
        maxBufferLength: dashSegTimeline ? 60 : 3,
        maxMaxBufferLength: dashSegTimeline ? 180 : 6,
        capLevelToPlayerSize: platform !== 'youtube',
        fragLoadingTimeOut: dashSegTimeline ? 90000 : 20000,
        manifestLoadingTimeOut: 10000,
        // THE AD-STRIPPING LOADER IS TWITCH-ONLY. It rewrites Twitch playlists
        // and rotates Twitch ad breaks; off-Twitch it is a plain pLoader that
        // swallowed the manifest's HTTP status (a thrown Error carries no
        // `response.code`), so the 409 recovery below could not see it.
        ...(platform === 'twitch' ? twitchAdBlockHlsConfig({ onAdRotation }) : {}),
        startPosition: trimTimelineRef.current ? 0 : (pendingSeekSecRef.current ?? 0),
        // START AT THE LOWEST LEVEL.
        //
        // CORRECTION, 2026-10-14. The comment that used to sit here claimed
        // hls.js "defaults to the first level" and that reordering the master to
        // lowest-first would fix a 5.7 MB first segment. The sizes are real but
        // the causal half is FALSE: hls.js sorts levels by bitrate internally,
        // so it already starts on the lowest level whatever the listing order.
        //
        // A/B over 10 browser reps with the same harness, on this VOD:
        //   master highest-first (extract order) -> median 2.74s, 4/10 <= 3s
        //   master lowest-first  (my "fix")       -> median 8.23s, 1/10 <= 3s
        // Reverted in f5f35ee. Reordering did not move the start level; it
        // cost 3x.
        //
        // What IS true: per-level first segments differ 12.6x (1080p 5,779,496 B
        // vs 160p 458,720 B), so the lowest level is the one that matters for a
        // first frame - and hls.js already picks it.
        //
        // Where the time actually goes, measured in the API log of the same
        // session: session_created server_ms=172, session_ready open_ms=10470.
        // The server does its work in 172 ms. The overshoot is NOT the session,
        // NOT the proxy (bypassing it did not help) and NOT the first-segment
        // size. It is between the click and the server, and it is still open.
        //
        // Kept because it matches LivePlayerPopup.tsx:1195 and
        // TwitchClipPopup.tsx:441 and is harmless. Do NOT read it as the fix
        // for the latency - it is not.
        startLevel: 0,
      };
      const playerCap = measurePlayerHeightCap(videoWrapRef.current, videoAspectRef.current);
      const meta = sessionMetaRef.current;
      const fallbackHeights = mergeVariantHeights(playback.variantHeights);
      const initialHlsHeight = resolveInitialHlsPreviewHeight(vod.isClip, playerCap, {
        youtube: platform === 'youtube',
        variantHeights: fallbackHeights,
        activeHeight: meta?.activeHeight ?? playback.activeHeight,
      });
      // Quality policy: YouTube VOD/anonymous previews cap the menu at 360p;
      // live sessions with user cookies may raise to 1080p.
      const allowHeights = platform === 'youtube'
        ? youtubePreviewAllowHeights({
          isLive: meta?.isLive ?? false,
          anonymous: meta?.anonymous ?? false,
        })
        : undefined;
      const player = createPreviewHlsPlayer({
        video,
        url: playbackUrl,
        config: hlsConfig,
        levels: {
          initialHeight: initialHlsHeight,
          fallbackHeights,
          allowHeights,
          pinLoadLevel: true,
          // The popup only pins a rung the manifest can measure.
          pinOnlyKnownHeight: true,
          onLevels: setPreviewLevels,
          onPinned: syncHlsLevels,
        },
        onManifestParsed: (hls) => {
          const pending = pendingSeekSecRef.current;
          if (pending != null && pending > 0 && !trimTimelineRef.current) {
            pendingSeekSecRef.current = null;
            seekTargetRef.current = null;
            setCurrentTime(pending);
            hls.startLoad(pending);
            const init = initialSeekRef.current;
            if (init) init.consumed = true;
          }
          if (!trimTimelineRef.current && Number.isFinite(video.duration) && video.duration > 0) {
            setMediaDurationSec(Math.round(video.duration));
          }
          // The window's span comes from the LEVEL's own details, not from the
          // element: `duration` is the window (62 s) and the rail needs the VOD.
          const levelDetails = (hls.levels?.[0] as { details?: LongVodLevelDetails } | undefined)?.details;
          const windowState = longVodWindowState(levelDetails);
          setLongVodWindowSpanSec(windowState?.spanSec ?? 0);
        },
        onError: (data, hlsPlayer) => {
          // A 409 ON OUR OWN MASTER MEANS "THIS SESSION IS PROGRESSIVE — USE
          // stream.mp4". It is not a transient network error, and the branch
          // below used to re-loadSource() it with no backoff and no cap:
          // measured 2026-11-08 on the owner's screen, 1 435-1 622 consecutive
          // `409 .../master.m3u8` in 15 s while the spinner never ended — the
          // owner's "youtube keeps loading forever, kick and twitch work".
          // Switch the source instead of retrying a route that cannot answer.
          const code = (data as { response?: { code?: number } })?.response?.code;
          if (code === 409 && sessionIdRef.current) {
            if (flippedToProgressive) return;
            flippedToProgressive = true;
            const sid = sessionIdRef.current;
            hlsPlayer.destroy();
            hlsRef.current = null;
            // NO RE-READ. The 409 IS the instruction: that route exists only to
            // tell a client "this session is progressive, use stream.mp4". Asking
            // the body back was a race - the body said `hls` while the master
            // route already refused it - and it cost the one switch we allow.
            setPlayback((p) => (p
              ? { ...p, url: directApiUrl(`/api/preview/hls/${sid}/stream.mp4`), kind: 'progressive' }
              : p));
            return;
          }
          if (!data.fatal) return;
          switch (data.type) {
            case Hls.ErrorTypes.NETWORK_ERROR: {
              // BOUNDED BY TIME, NOT BY COUNT. A manifest that answers the same
              // error forever is a spin (the 409 loop above), but a window-HLS
              // VOD legitimately needs several reloads while its mux fills and
              // its segment URLs go stale - a count of 3 killed those previews
              // in a couple of seconds ("plays a moment, then playback failed",
              // owner report 2026-11-08). Ride it out for 30 s with a growing
              // delay between attempts, and only then surface the error.
              const waitedMs = performance.now() - reloadStartedAt;
              if (waitedMs > 30_000) {
                setError('Playback failed — try again');
                setLoading(false);
                markPreviewError('playback');
                hlsPlayer.destroy();
                hlsRef.current = null;
                break;
              }
              networkReloads += 1;
              // A 404 ON OUR OWN MASTER IS "NOT REGISTERED YET", NOT A NETWORK
              // PROBLEM. Measured 2026-11-08 in `tmp/devall.log` on this box:
              // every preview's first master fetch answered 404 four times
              // (`0bf5c2e1…` at access-log lines 164591/95/98/602) and only the
              // FIFTH returned 200 - the POST /api/preview/session that minted
              // that id had already answered 200. The exponential backoff below
              // spent 250+500+750+1000 ms waiting for a session the backend was
              // about to publish, which is the bulk of the 2 121 ms measured
              // `open→playable`. Poll the same URL tightly instead: the record
              // appears in tens of milliseconds.
              const notRegisteredYet = code === 404 && sessionIdRef.current
                && networkReloads <= 30; // 1.2 s of tight polls, then back off
              const delay = notRegisteredYet
                ? 40
                : Math.min(250 * networkReloads, 2_000);
              window.setTimeout(() => {
                // The instance may have been replaced (a new source, a close).
                if (hlsRef.current !== hlsPlayer.hls) return;
                // startLoad() alone is a no-op after a fatal manifest error
                // (levels empty) - re-loadSource forces a fresh manifest fetch.
                hlsPlayer.hls.loadSource(playbackUrl);
                hlsPlayer.hls.startLoad();
              }, delay);
              break;
            }
            case Hls.ErrorTypes.MEDIA_ERROR:
              hlsPlayer.hls.recoverMediaError();
              break;
            default:
              setError('Playback failed — try again');
              setLoading(false);
              markPreviewError('playback');
              hlsPlayer.destroy();
              hlsRef.current = null;
              break;
          }
        },
      });
      hlsRef.current = player.hls;
      setHlsRef(player.hls);
      video.addEventListener('canplay', onCanPlay, { once: true });
      cleanup = () => {
        video.removeEventListener('canplay', onCanPlay);
        video.removeEventListener('playing', clearStallUi);
        player.destroy();
        hlsRef.current = null;
        setHlsRef(null);
      };
      return;
    }

    if (video.canPlayType('application/vnd.apple.mpegurl')) {
      if (!isValidPreviewUrl(playbackUrl)) {
        setError('Invalid playback URL');
        setLoading(false);
        previewStartTimeoutRef.current?.settle();
        markPreviewError('playback');
        return;
      }
      video.src = playbackUrl;
      video.addEventListener('canplay', onCanPlay, { once: true });
      cleanup = () => {
        video.removeEventListener('canplay', onCanPlay);
        video.removeEventListener('playing', clearStallUi);
        video.removeAttribute('src');
        video.load();
      };
      return;
    }

    setError('HLS playback is not supported in this browser');
    setLoading(false);
    previewStartTimeoutRef.current?.settle();
    markPreviewError('playback');
    };

    setup();
    return () => {
      cancelled = true;
      bufferingClearRef.current = null;
      detachBuffering?.();
      cleanup?.();
    };
  }, [playback, vod.isClip, attachRetryTick]);

  useEffect(() => {
    if (!ready) return;
    // Archive seek-to-moment fallback: window-HLS (YouTube trim timeline)
    // skips the pending-start fast path, so re-seek through the full
    // machinery once playback is genuinely ready (remuxes when the hit is
    // outside the current mux window). Guarded so the fast path is not
    // re-applied on top of itself.
    const init = initialSeekRef.current;
    if (init && !init.consumed) {
      init.consumed = true;
      seekVideo(init.target);
    }
    const t = window.setTimeout(() => focusPlayer(), 0);
    return () => window.clearTimeout(t);
  }, [ready, focusPlayer, seekVideo]);

  // Declared BEFORE timelineUi because the in-preview mini editor (rendered
  // inside it) reports through the same notice row — reusing the popup's
  // existing notice instead of growing a second one.
  const showClipNotice = useCallback((kind: 'error' | 'ok', text: string) => {
    if (clipNoticeTimerRef.current) window.clearTimeout(clipNoticeTimerRef.current);
    setClipNotice({ kind, text });
    clipNoticeTimerRef.current = window.setTimeout(() => setClipNotice(null), 4000);
  }, []);

  const ctrlBtn = (fs: boolean) => platformPreviewCtrlBtn(platform, fs);

  const fsCtrlBtn = platformPreviewCtrlBtn(platform, true);

  // Plugin gates — src/lib/plugins.tsx mirrors backend/services/plugin_registry.py.
  // A plugin that is OFF takes its surface out of THIS window entirely: the
  // owner's rule is that the thing disappears from the screen, not that it
  // leaves a dead control behind. 'channel-explore' gates the whole window
  // and is read by the default-export wrapper at the bottom of this file.
  // Declared BEFORE timelineUi: that value is built eagerly during render,
  // so reading a plugin flag after it would be a use-before-declaration.
  const clipEditorOn = usePlugin('clip-editor');
  const aiAskOn = usePlugin('ai-ask');
  const liveChatOn = usePlugin('live-chat');

  const timelineUi = (
    <>
    {/* One line, never wrapped: the heatmap strip made this row taller, and
        `flex-wrap` pushed the two time labels onto separate lines in a narrow
        popup (measured 2026-11-24, 200 px window: "00:00:47" above
        "00:30:13"). */}
    <div className="flex items-center gap-1.5 w-full shrink-0">
      <span className={`text-[9px] font-mono w-10 shrink-0 ${fullscreen ? 'text-zinc-300/90' : 'text-zinc-400'}`}>
        {formatHmsFull(currentTime)}
      </span>
      {/* The heatmap lives ON this slider (owner order 2026-11-24: "should be
          there", in the actual seek). The slider keeps the pointer — the strip
          is `pointer-events-none` — and the message popup follows the cursor. */}
      <div
        data-seek-heat
        className="relative flex-1 min-w-0 flex flex-col justify-center"
        onMouseMove={(e) => {
          const rect = e.currentTarget.getBoundingClientRect();
          if (rect.width <= 0 || effectiveDurationSec <= 0) return;
          const x = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
          setHeatmapHover({ x, sec: (x / rect.width) * effectiveDurationSec });
        }}
        onMouseLeave={() => setHeatmapHover(null)}
      >
        <div className="relative w-full h-11">
          <VodHeatmap
            platform={platform}
            videoId={vod.videoId ?? archiveVideoIdFromUrl(vod.url) ?? null}
            durationSec={effectiveDurationSec}
            hover={heatmapHover}
            height={44}
            onSeek={seekVideo}
          />
        </div>
        <input
          type="range"
          min={0}
          max={effectiveDurationSec}
          step={0.25}
          value={Math.min(currentTime, effectiveDurationSec)}
          disabled={!ready}
          onChange={(e) => seekVideoDebounced(parseFloat(e.target.value))}
          className="w-full accent-white disabled:opacity-40 h-1 min-w-0"
        />
      </div>
      <span className={`text-[9px] font-mono w-10 shrink-0 text-right ${fullscreen ? 'text-zinc-400/80' : 'text-zinc-500'}`}>
        {formatHmsFull(effectiveDurationSec)}
      </span>
    </div>
    {/* The in-preview MINI EDITOR: pick a range, then clip it to Twitch or cut
        and download it without leaving this window. Rendered inside timelineUi
        so it appears in BOTH the normal and the fullscreen preview. */}
    {clipEditorOn && (
    <PreviewMiniEditor
      url={vod.url}
      title={vod.title}
      platform={platform}
      channel={vod.channel}
      videoId={vod.videoId ?? archiveVideoIdFromUrl(vod.url) ?? null}
      durationSec={effectiveDurationSec}
      playheadSec={currentTime}
      chatMarkers={
        chatMarkersRef.current.start != null || chatMarkersRef.current.end != null
          ? chatMarkersRef.current
          : null
      }
      onNotice={showClipNotice}
      onOpenChange={setEditorOpen}
      includeTranscript={transcriptSidecar}
      fullscreen={fullscreen}
    />
    )}
    </>
  );

  const volumeUi = (fs: boolean) => (
    <div
      className="relative"
      data-volume-menu
      onMouseEnter={() => setVolumeHovered(true)}
      onMouseLeave={() => setVolumeHovered(false)}
    >
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          if (muted) {
            setVolumeLevel(volumeRef.current || PREVIEW_DEFAULT_VOLUME);
          } else {
            setVolumeLevel(0);
          }
        }}
        className={fs ? fsCtrlBtn : ctrlBtn(false)}
        title={muted ? t('Unmute') : t('Mute')}
      >
        {muted || volume <= 0 ? <VolumeX size={18} /> : <Volume2 size={18} />}
      </button>
      {volumeHovered && (
        <div
          className={`absolute left-full bottom-0 ml-1.5 z-30 flex items-center gap-2 px-2.5 py-2 shadow-lg ${
            fs ? 'border border-white/20 bg-black/85 backdrop-blur-sm' : 'border-2 border-zinc-600 bg-zinc-950'
          }`}
          onClick={(e) => e.stopPropagation()}
          onMouseEnter={() => setVolumeHovered(true)}
          onMouseLeave={() => setVolumeHovered(false)}
        >
          <input
            type="range"
            min={0}
            max={1}
            step={0.05}
            value={muted ? 0 : volume}
            disabled={!ready}
            onChange={(e) => setVolumeLevel(parseFloat(e.target.value))}
            className={`w-24 accent-white ${fs ? 'h-1' : 'h-1.5'}`}
          />
        </div>
      )}
    </div>
  );

  const qualityUi = (fs: boolean) => (
    <PreviewQualityMenu
      levels={previewLevels}
      currentLevel={qualityLevel}
      menuOpen={qualityMenuOpen}
      setMenuOpen={setQualityMenuOpen}
      onSelect={(idx: number) => {
        void applyQuality(idx);
        setQualityMenuOpen(false);
      }}
      disabled={!ready}
      buttonClassName={fs ? fsCtrlBtn : ctrlBtn(false)}
      iconSize={18}
      onMenuOpen={() => {}}
      popoverClassName={fs
        ? 'border border-white/20 bg-black/85 backdrop-blur-sm'
        : 'border-2 border-zinc-600 bg-zinc-950'}
      popoverPlacement="up"
    />
  );

  /**
   * Open the Twitch clip mini-preview at the current playhead (120s window,
   * user trims there and creates the clip). Fixes the old direct-open call,
   * which sent offsetSec without durationSec — the backend 422'd every VOD.
   */
  const openExploreTwitchClip = useCallback(() => {
    const login = (vod.channel || '').trim();
    const vodId = vod.videoId ?? archiveVideoIdFromUrl(vod.url) ?? undefined;
    if (!login) {
      showClipNotice('error', 'Channel login missing — cannot open the Twitch editor');
      return;
    }
    if (!vodId) {
      showClipNotice('error', t('Not a Twitch VOD URL'));
      return;
    }
    // This pane stops (the user is leaving it for the clip editor); the OTHER
    // previews keep playing and the clip popup claims the sound when it mounts.
    try { videoRef.current?.pause(); } catch { /* ignore */ }
    setClipPopup({
      url: vod.url,
      broadcasterLogin: login,
      vodId,
      playheadSec: currentTime,
      vodDurationSec: vod.durationSec,
      reuseSession: sessionIdRef.current
        ? { sessionId: sessionIdRef.current, trimTimeline: trimTimelineRef.current }
        : null,
    });
  }, [vod.channel, vod.videoId, vod.url, vod.durationSec, currentTime, showClipNotice]);

  const exploreClipBtn = (fs: boolean) => {
    const clipLabel = !vod.channel?.trim()
      ? t('Channel login missing — cannot open the Twitch editor')
      : t('Open the Twitch clip mini-preview at the playhead');
    return (
      <button
        type="button"
        onClick={() => void openExploreTwitchClip()}
        disabled={!vod.channel?.trim()}
        className={fs ? fsCtrlBtn : ctrlBtn(false)}
        title={clipLabel}
        aria-label={clipLabel}
      >
        <TwitchLogoIcon size={16} className="shrink-0" />
      </button>
    );
  };

  const clipNoticeUi = (
    <div className={`flex items-center gap-1.5 text-[9px] font-mono uppercase tracking-wider px-1 ${
      clipNotice?.kind === 'error' ? 'text-red-400' : 'text-[#53fc18]'
    }`}>
      <AlertCircle size={11} className="shrink-0" />
      <span className="truncate">{clipNotice?.text}</span>
    </div>
  );

  const showClipButton = platform === 'twitch' && !vod.isClip;

  return (
    <div
      ref={containerRef}
      tabIndex={0}
      role="application"
      aria-label={vod.isClip ? t('Channel clip explore player') : t('Channel VOD explore player')}
      onKeyDown={handleKeyDown}
      onPointerDownCapture={(e) => {
        onBringToFront();
        if (!fullscreen && frameMode && videoWrapRef.current?.contains(e.target as Node)) {
          videoPointerRef.current = { x: e.clientX, y: e.clientY, moved: false };
        } else {
          videoPointerRef.current = null;
        }
      }}
      onClick={(e) => {
        const videoPointer = videoPointerRef.current;
        videoPointerRef.current = null;
        if (
          frameMode
          && !fullscreen
          && videoPointer
          && !videoPointer.moved
          && videoWrapRef.current?.contains(e.target as Node)
        ) {
          if (ready) {
            const video = videoRef.current;
            if (video) unlockPreviewAudioFromGesture(video, setMuted, volumeRef.current);
            togglePlay();
          }
        }
        focusPlayer();
      }}
      onPointerMove={frameMode && !fullscreen ? (e) => {
        const videoPointer = videoPointerRef.current;
        if (videoPointer && Math.hypot(e.clientX - videoPointer.x, e.clientY - videoPointer.y) > 4) {
          videoPointer.moved = true;
        }
      } : undefined}
      className={`explore-frame-popup group outline-none focus:ring-2 focus:ring-white/25 flex flex-col bg-zinc-950 @container ${
        // A SNAPPED window is bounded by its frame cell: resize handles and
        // volume/quality popovers must not paint into the neighbouring cell
        // (owner, 2026-11-24: stray buttons beside a snapped preview). The
        // free-floating window keeps `overflow-visible` because those popovers
        // anchor outside the border on purpose.
        frameSnapRect ? 'overflow-hidden' : 'overflow-visible'
      } ${
        fullscreen
          ? 'explore-fs-host min-h-0 p-0 gap-0 border-0 shadow-none'
          : `p-3 gap-2 border-2 border-white ${platformCardShadow(platform)}`
      }`}
      // Carrying this attribute IS the snap contract: FrameOverlay arms from
      // it on pointerdown, so this window cannot "forget to arm".
      data-frame-window={frameWindowKey('explore', id)}
      style={fullscreen ? {
        position: 'fixed',
        top: 0,
        left: 0,
        right: 0,
        bottom: 0,
        zIndex,
        width: '100vw',
        height: '100vh',
      } : {
        position: 'fixed',
        zIndex,
        // Clamped here because React re-writes this style on every render and
        // would otherwise repaint a width the imperative layout had capped
        // (`layoutExplorePopupWindow`). At a normal viewport the cap is above
        // any panel width, so this is a no-op there.
        width: clampPopupWidthToViewport(containerW, { w: window.innerWidth, h: window.innerHeight }),
        ...(pos
          ? { top: pos.y, left: pos.x, right: 'auto', bottom: 'auto' }
          : {
            top: 'auto',
            left: 'auto',
            bottom: VIEWPORT_EDGE_LOCK - stackIndex * 28,
            right: VIEWPORT_EDGE_LOCK - stackIndex * 28,
          }),
      }}
      onMouseMove={fullscreen ? bumpFsControls : undefined}
      >
      {/* ONE close control for the window AND fullscreen (owner order
          2026-11-24: "precisamos do botao de fechar padronizado, sempre
          naquele lugar") — top-right corner, NEUTRAL zinc like every other
          window close (owner report 2026-11-24: "o botao de x ta vermelho
          quando deveria ser preto/cinza"), never inside the toolbar row where
          it used to sit next to CHAT. */}
      <button
        type="button"
        onClick={(e) => { e.stopPropagation(); onClose(); }}
        onPointerDown={(e) => e.stopPropagation()}
        draggable={false}
        data-popup-close=""
        className="absolute top-1.5 right-1.5 z-30 text-zinc-400 hover:text-white p-1 leading-none"
        title={t('Close player')}
        aria-label={t('Close player')}
      >
        <X size={18} />
      </button>
      <div
        className={`flex flex-col ${fullscreen ? 'relative h-full min-h-0 w-full gap-0' : `gap-2 relative cursor-grab active:cursor-grabbing select-none ${frameSnapRect ? 'min-h-0 overflow-y-auto' : ''}`}`}
        style={fullscreen ? undefined : { transition: 'none' }}
        onPointerDown={fullscreen ? undefined : onPopupDrag}
      >
        {!fullscreen && (
          <div
            className="flex items-start justify-between gap-2 shrink-0 min-w-0 pr-6 flex-wrap @max-[360px]:flex-col @max-[360px]:items-stretch"
            // ONE drag mechanism for the whole window: the free pointer drag
            // the body already uses. This header used to run its own HTML5
            // drag (draggable + onDragStart), and that is why grabbing the
            // title froze the window in place until release — Chromium shows
            // a static drag image and only moves on drop. It also made every
            // button inside a draggable ancestor, where a mousedown starts a
            // drag instead of a click, which is why Close could not be
            // clicked while docked.
            //
            // A header drag of a SNAPPED popup must still release the cell
            // itself: the container's own handler does it too, but it used to
            // be swallowed here, leaving a stale frameCellContents entry and
            // a double-occupancy in the layout.
            onPointerDown={frameMode && !fullscreen ? () => {
              if (frameSnapRect) onUnsnap?.();
            } : undefined}
          >
            <div className="min-w-0 flex items-start gap-1.5 flex-1 @max-[360px]:w-full @max-[360px]:flex-none">
              <span
                className="shrink-0 w-5 text-center text-[11px] font-mono font-bold tabular-nums leading-tight pt-0.5"
                style={{ color: platformAccentColor(platform ?? 'kick') }}
                title={`${vod.platform} #${vod.platformListIndex}`}
              >
                {vod.platformListIndex}
              </span>
              <div className="min-w-0 flex-1">
                <span className="text-[8px] font-mono uppercase tracking-widest text-zinc-500 block">
                  {vod.isClip ? t('Channel clip explore') : t('Channel VOD explore')}
                </span>
                <p className="text-[10px] font-bold uppercase truncate text-zinc-200 leading-tight">
                  {vod.title}
                </p>
                <p className="text-[9px] font-mono text-zinc-500 truncate leading-tight mt-0.5">
                  {channelVodSubline(vod)}
                  {vod.channel_language ? (
                    <span
                      className="ml-1 border border-zinc-700 px-1 py-px text-[7px] font-bold uppercase tracking-wider text-zinc-400"
                      title={t('Channel language: {lang}', { lang: vod.channel_language })}
                    >
                      {vod.channel_language}
                    </span>
                  ) : null}
                </p>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-1 justify-end min-w-0 shrink @max-[360px]:justify-start">
              {vod.videoId && platform && (
                <button
                  type="button"
                  onClick={() => setArchiveSearchOpen((o) => !o)}
                  aria-pressed={archiveSearchOpen}
                  title={t('Search the local archive for this video only')}
                  className={`flex items-center gap-1 whitespace-nowrap border px-1.5 py-0.5 text-[8px] font-mono uppercase tracking-widest font-bold transition-colors ${
                    archiveSearchOpen
                      ? 'bg-white text-black border-white'
                      : 'border-zinc-700 text-zinc-400 hover:text-white hover:border-white'
                  }`}
                >
                  <Search size={10} className="shrink-0" />
                  {t('Search this video')}
                </button>
              )}
              {vod.videoId && (
              <button
                type="button"
                onClick={() => setChatOpen((o) => !o)}
                aria-pressed={chatOpen}
                title={chatOpen ? t('Close preview chat panel') : t('Open preview chat panel')}
                className={`flex items-center gap-1 whitespace-nowrap border px-1.5 py-0.5 text-[8px] font-mono uppercase tracking-widest font-bold transition-colors ${
                  chatOpen
                    ? 'bg-white text-black border-white'
                    : 'border-zinc-700 text-zinc-400 hover:text-white hover:border-white'
                }`}
              >
                <MessageSquare size={10} className="shrink-0" />
                {chatOpen ? t('Close chat') : t('Chat')}
              </button>
              )}
              {/* Owner order 2026-11-24: "quero um botao de abrir na plataforma,
                  a live/preview que to vendo". The URL is exactly the row's own
                  address, so this is a plain external open — no resolve. */}
              <button
                type="button"
                onClick={() => {
                  const target = (vod.url || '').trim();
                  if (target) window.open(target, '_blank', 'noopener,noreferrer');
                }}
                disabled={!vod.url}
                title={t('Open on the platform')}
                aria-label={t('Open on the platform')}
                className="flex items-center gap-1 whitespace-nowrap border border-zinc-700 px-1.5 py-0.5 text-[8px] font-mono uppercase tracking-widest font-bold text-zinc-400 hover:text-white hover:border-white transition-colors disabled:opacity-40"
              >
                <ExternalLink size={10} className="shrink-0" />
                {t('Platform')}
              </button>
              {/* Owner sketch 2026-11-24: the pop-out square sits right after
                  CHAT, in the same button row. Document PiP keeps THIS <video>
                  playing in a floating window; the video is moved, not cloned,
                  so the HLS buffer survives. */}
              <button
                type="button"
                data-preview-popout=""
                onClick={() => {
                  const video = videoRef.current;
                  if (!video) return;
                  void openPreviewPopout(video, vod.title).then((ok) => {
                    if (!ok) showClipNotice('error', t('This browser cannot open a pop-up player'));
                  });
                }}
                disabled={!ready}
                title={t('Pop out the player')}
                aria-label={t('Pop out the player')}
                className="p-0.5 shrink-0 border border-zinc-700 text-zinc-400 hover:text-white hover:border-white transition-colors disabled:opacity-40"
              >
                <SquareArrowOutUpRight size={12} />
              </button>
            </div>
          </div>
        )}
        {!fullscreen && aiEnabled && vod.channel && aiAskOn ? (
          <div className="shrink-0 border-2 border-zinc-800 bg-zinc-950/60">
            <button
              type="button"
              onClick={() => setAskOpen((o) => !o)}
              aria-expanded={askOpen}
              className="w-full flex items-center gap-1.5 px-2 py-1 text-left"
            >
              <Sparkles size={10} className="text-amber-300 shrink-0" />
              <span className="text-[8px] font-mono uppercase tracking-widest font-bold text-zinc-400 truncate">
                {t('Ask about this channel')}
              </span>
              <ChevronDown
                size={10}
                className={`ml-auto shrink-0 transition-transform text-zinc-500 ${askOpen ? 'rotate-180' : ''}`}
              />
            </button>
            {askOpen ? (
              <div className="p-2 flex flex-col gap-2 border-t-2 border-zinc-800">
                <input
                  type="text"
                  value={askQuestion}
                  onChange={(e) => setAskQuestion(e.target.value)}
                  onKeyDown={(e) => { if (e.key === 'Enter') void askAi(); }}
                  maxLength={500}
                  placeholder={t('Ask about this channel…')}
                  aria-label="ai ask question"
                  className="w-full bg-zinc-950 border-2 border-zinc-800 text-white font-mono py-1.5 px-2 text-[11px] focus:outline-none focus:border-white"
                />
                <div className="flex items-center gap-1.5 flex-wrap">
                  <select
                    value={askScope}
                    onChange={(e) => setAskScope(e.target.value as 'chat' | 'transcript' | 'all')}
                    aria-label="ai ask scope"
                    className="bg-zinc-950 border-2 border-zinc-800 text-zinc-200 font-mono py-1 px-1.5 text-[10px] focus:outline-none focus:border-white"
                  >
                    <option value="all">{t('All')}</option>
                    <option value="chat">{t('Chat')}</option>
                    <option value="transcript">{t('Transcript')}</option>
                  </select>
                  <input
                    type="number"
                    min={1}
                    value={askDays}
                    onChange={(e) => setAskDays(e.target.value)}
                    placeholder={t('Days')}
                    title={t('Days (blank = entire history)')}
                    aria-label="ai ask days"
                    className="w-16 bg-zinc-950 border-2 border-zinc-800 text-white font-mono py-1 px-1.5 text-[10px] focus:outline-none focus:border-white"
                  />
                  <button
                    type="button"
                    onClick={() => void askAi()}
                    disabled={askLoading || !askQuestion.trim()}
                    className="flex items-center gap-1 border px-2 py-1 text-[8px] font-mono uppercase tracking-widest font-bold transition-colors border-zinc-700 text-zinc-300 hover:text-white hover:border-white disabled:opacity-40"
                  >
                    {askLoading ? <Loader2 size={10} className="animate-spin" /> : <Sparkles size={10} />}
                    {askLoading ? t('Asking…') : t('Ask')}
                  </button>
                </div>
                {askError ? (
                  <p className="text-[10px] font-mono text-red-400" role="alert">{askError}</p>
                ) : null}
                {askResult ? (
                  <div className="flex flex-col gap-1.5">
                    <p className="text-[11px] text-zinc-200 whitespace-pre-wrap leading-relaxed">
                      {askResult.answer}
                    </p>
                    {askResult.sources.length > 0 ? (
                      <div className="flex flex-col gap-1">
                        <span className="text-[8px] font-mono uppercase tracking-widest text-zinc-500 font-bold">
                          {t('Sources')}
                        </span>
                        {askResult.sources.map((s, i) => (
                          <span
                            key={i}
                            className="text-[9px] font-mono text-zinc-500 truncate"
                            title={s.matched_text}
                          >
                            {s.video_title}
                            {s.created_at ? ` · ${fmtDate(s.created_at)}` : ''}
                          </span>
                        ))}
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>
        ) : null}
        {/* ai-ask OFF: the owner rule is that a button needing a plugin must SAY
            so ("botoes que necessitam de plugins pra fazer algo, deve aparecer
            uma mensagem pedindo pra habilitar o plugin"). The panel above leaves
            the screen; this replaces it with the prompt, naming the cost. */}
        {!fullscreen && aiEnabled && vod.channel && !aiAskOn ? (
          <div className="shrink-0">
            <EnablePluginPrompt pluginId="ai-ask" variant="strip" />
          </div>
        ) : null}
        <div
          ref={playerRowRef}
          // Height is pinned by the height-explosion guard via direct style
          // write (see useLayoutEffect above) so the chat column self-stretches
          // to exactly the player column height.
          className={fullscreen ? 'relative flex flex-col gap-0 min-w-0 flex-1 min-h-0 w-full' : `flex flex-row gap-2 min-w-0 min-h-0 ${frameSnapRect ? 'flex-1 items-stretch' : 'items-start'}`}
        >
          <div
            ref={playerColRef}
            className={`relative flex flex-col ${fullscreen ? 'h-full min-h-0 gap-0 w-full' : `gap-2 min-w-0 flex-1 ${frameSnapRect ? 'h-full min-h-0' : ''}`}`}
          >
        <div
          ref={videoWrapRef}
          className={`relative bg-black overflow-hidden w-full cursor-pointer ${
            fullscreen
              ? 'absolute inset-0 z-0 border-0'
              // Snapped: the window IS the cell (fit() returns inner.w/inner.h),
              // so the player column takes what is LEFT after the chrome and the
              // video letterboxes inside it. `shrink-0` here kept this row at the
              // video's intrinsic aspect height, which pushed the control bar —
              // fullscreen and close included — out of the cell. That is the
              // measured "buttons end up outside the div" and the reason
              // fullscreen could not be clicked while docked: the click target
              // was not where the case was.
              : frameSnapRect
                ? 'border-2 border-zinc-700 min-h-0 flex-1'
                : 'border-2 border-zinc-700 shrink-0'
          }`}
          style={
            fullscreen || frameSnapRect
              ? undefined
              : { aspectRatio: videoAspect, maxHeight: videoAspect < 1 ? '80vh' : undefined, transition: 'max-height 0.3s ease' }
          }
          onPointerDown={frameMode && !fullscreen ? undefined : (e) => e.stopPropagation()}
          onClick={frameMode && !fullscreen ? undefined : () => {
            if (!ready) return;
            const video = videoRef.current;
            if (video) unlockPreviewAudioFromGesture(video, setMuted, volumeRef.current);
            togglePlay();
          }}
        >
          {youtubeEmbed ? (
            <>
              <iframe
                ref={youtubeIframeRef}
                className="youtube-embed-frame pointer-events-none"
                src={youtubeEmbed}
                title={t('YouTube mini preview')}
                allow="autoplay; encrypted-media; picture-in-picture; fullscreen"
                allowFullScreen
                onLoad={() => {
                  setReady(true);
                  setLoading(false);
                  previewStartTimeoutRef.current?.markReady();
                  youtubeIframeListen(youtubeIframeRef.current);
                  postYoutubeCommand('setVolume', [Math.round(volumeRef.current * 100)]);
                }}
              />
              <div className="absolute inset-0 z-[1]" aria-hidden="true" />
            </>
          ) : (
          <video
            ref={videoRef}
            className="w-full h-full object-contain pointer-events-none"
            // Chromium makes media natively draggable: a drag started here
            // carries a URL payload, not `vodrip-frame:<id>`, so
            // handleDropCell found no match and returned silently — the drop
            // looked like it did nothing. Frame dragging is ours.
            draggable={false}
            muted={muted}
            playsInline
            poster={resolveVideoThumbnail(vod.thumbnailUrl ?? null, 640, 360) || undefined}
            onLoadedMetadata={() => {
              const video = videoRef.current;
              if (!video?.videoWidth || !video?.videoHeight) return;
              const aspect = video.videoWidth / video.videoHeight;
              if (
                !trimTimelineRef.current
                && Number.isFinite(video.duration)
                && video.duration > 0
              ) {
                setMediaDurationSec(Math.round(video.duration));
              }
              videoAspectRef.current = aspect;
              setVideoAspect(aspect);
              const totalW = clampExplorePanelWidth(
                panelWidthRef.current + chatTotalRef.current,
                chromeHRef.current,
                aspect,
              );
              const clampedW = Math.max(EXPLORE_PANEL_MIN_W, totalW - chatTotalRef.current);
              panelWidthRef.current = clampedW;
              setPanelWidth(clampedW);
            }}
            onTimeUpdate={() => {
              const video = videoRef.current;
              if (!video) return;
              // During an out-of-chunk remux the HLS loader briefly reports
              // positions near the new chunk's mux start while we wait for
              // FRAG_BUFFERED to land the explicit seek. Ignore those reports
              // so the slider doesn't bounce.
              if (seekLockedRef.current) return;
              // While a user seek is in flight (optimistic UI already shows the
              // target), ignore timeupdate reports at the old position so the
              // controlled slider doesn't snap back before the seek lands.
              if (seekTargetRef.current != null) return;
              if (windowHlsTimeline) {
                setCurrentTime(windowHlsVodTimeSec(video.currentTime, windowHlsMuxStartRef.current));
              } else {
                setCurrentTime(video.currentTime);
              }
            }}
            onPlay={() => {
              if (suppressPlayRef.current) {
                videoRef.current?.pause();
                return;
              }
              setPlaying(true);
            }}
            onPause={() => setPlaying(false)}
          />
          )}
          {!youtubeEmbed && instantPreview.show && instantPreview.matched && (
            <video
              ref={instantPreview.videoRef}
              className="absolute inset-0 w-full h-full object-contain pointer-events-none z-30"
              draggable={false}
              src={instantPreview.matched.media_url}
              autoPlay
              muted
              playsInline
              preload="auto"
              onEnded={instantPreview.onOverlayEnded}
              onError={instantPreview.onOverlayError}
            />
          )}
          {loading && !ready && (
            <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-black/40 z-20">
              <Loader2 size={28} className="animate-spin text-zinc-300" />
              <span className="text-zinc-300 text-[10px] font-mono">
                {platform === 'youtube' ? 'Starting YouTube preview…' : 'Preparing preview…'}
              </span>
            </div>
          )}
          {buffering && ready && !loading && (
            <div className="absolute inset-0 flex items-center justify-center bg-black/35 z-20 pointer-events-none">
              <Loader2 size={24} className="animate-spin text-zinc-200/90" />
            </div>
          )}
          {error && (
            <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-black/80 z-20 p-3">
              <p className="text-red-400 text-[10px] font-mono text-center">{error}</p>
              {previewRetry && (
                <button
                  type="button"
                  onClick={retryPreview}
                  title={t('Retry this preview only')}
                  className="flex items-center gap-1 border border-red-400/50 hover:border-red-300 hover:bg-red-500/20 px-2 py-1 text-[10px] font-bold uppercase tracking-wider text-red-300"
                >
                  <RefreshCw size={12} />
                  Retry
                </button>
              )}
            </div>
          )}
        </div>
        {!fullscreen && archiveSearchOpen && vod.videoId && platform && (
          <ArchiveSearchPopup
            zIndex={zIndex + 50}
            onClose={() => setArchiveSearchOpen(false)}
            onOpenHit={onOpenHit}
            onSeekHit={(hit) => seekVideo(hit.offset_sec)}
            onSeekOffset={(sec) => seekVideo(sec)}
            onReviewJoinInGallery={onReviewJoinInGallery}
            scope={{ videoId: vod.videoId, title: vod.title, platform }}
          />
        )}
        {!fullscreen && (
          <>
            {timelineUi}
            <p className="text-[8px] font-mono text-zinc-600 uppercase tracking-wider text-center shrink-0">
              Fullscreen to explore
            </p>
            <div data-player-controls="" className="flex items-center justify-between gap-2 gap-y-1 shrink-0 flex-wrap min-w-0 w-full">
              <div className="flex items-center gap-1.5 min-w-0 flex-wrap">
                <button type="button" onClick={togglePlay} disabled={!ready} className={`${ctrlBtn(false)} shrink-0`}>
                  {playing ? <Pause size={18} /> : <Play size={18} />}
                </button>
                {volumeUi(false)}
                {showClipButton && exploreClipBtn(false)}
                <button
                  type="button"
                  onClick={() => onHandoffToMain(
                    vod,
                    currentTime,
                    null,
                    chatMarkersRef.current.start != null || chatMarkersRef.current.end != null
                      ? chatMarkersRef.current
                      : null,
                  )}
                  className="border-2 border-zinc-600 text-zinc-200 hover:border-white hover:text-white px-2 py-2 shrink-0 disabled:opacity-40"
                  title={t('Open in main preview to download')}
                  aria-label={t('Open in main preview to download')}
                >
                  <Download size={14} />
                </button>
              </div>
              <div className="flex items-center gap-1.5 ml-auto min-w-0 flex-wrap">
                {qualityUi(false)}
                <button
                  type="button"
                  onClick={() => void toggleFullscreen()}
                  disabled={!ready}
                  className={`${platformPreviewCtrlBtn(platform, false)} shrink-0`}
                  title={t('Fullscreen')}
                >
                  <Maximize2 size={18} />
                </button>
              </div>
            </div>
            {clipNotice && clipNoticeUi}
          </>
        )}
          </div>
          {!fullscreen && liveChatOn && (chatArmed || chatOpen) && (
            <PreviewChatPanel
              platform={platform}
              videoId={vod.videoId ?? null}
              currentTime={currentTime}
              // Channel-scoped custom emotes (BTTV/FFZ/7TV) for twitch rows.
              channel={vod.channel}
              // Host-controlled: opens from the Chat button next to Search
              // this video (no collapsed side strip).
              open={chatOpen}
              onOpenChange={setChatOpen}
              // Click-to-seek: rows/caption seek this popup's own player
              // (seekVideo clamps to the effective duration and no-ops
              // until ready).
              onSeek={seekVideo}
              onLayoutChange={handleChatLayoutChange}
              onMarkersChange={handleChatMarkersChange}
            />
          )}
        </div>
        {fullscreen && (
          <>
            <div
              data-player-controls
              className={`absolute bottom-0 left-0 right-0 z-10 flex flex-col gap-1.5 px-3 pb-3 pt-2 bg-gradient-to-t from-black/90 to-black/75 transition-opacity duration-150 ${
                fsControlsVisible ? 'opacity-100' : 'opacity-0 pointer-events-none'
              }`}
              onClick={(e) => e.stopPropagation()}
              onPointerDown={(e) => e.stopPropagation()}
              onPointerUp={(e) => e.stopPropagation()}
              onPointerEnter={() => { fsHoverRef.current = true; setFsControlsVisible(true); }}
              onPointerLeave={() => { fsHoverRef.current = false; armFsHide(); }}
              onMouseMove={bumpFsControls}
            >
              {timelineUi}
              <div className="flex flex-wrap items-center gap-2 gap-y-1 justify-between min-w-0 w-full">
                <div className="flex items-center gap-2 min-w-0 flex-wrap">
                  <button type="button" onClick={togglePlay} disabled={!ready} className={`${fsCtrlBtn} shrink-0`}>
                    {playing ? <Pause size={18} /> : <Play size={18} />}
                  </button>
                  {volumeUi(true)}
                  {showClipButton && exploreClipBtn(true)}
                  <button
                    type="button"
                    onClick={() => onHandoffToMain(
                    vod,
                    currentTime,
                    null,
                    chatMarkersRef.current.start != null || chatMarkersRef.current.end != null
                      ? chatMarkersRef.current
                      : null,
                  )}
                    className="border border-white/20 bg-black/25 text-zinc-100 px-2 py-2 backdrop-blur-[1px]"
                    title={t('Open in main preview to download')}
                    aria-label={t('Open in main preview to download')}
                  >
                    <Download size={14} />
                  </button>
                </div>
                <div className="flex items-center gap-1.5 ml-auto min-w-0 flex-wrap">
                  {qualityUi(true)}
                  <button
                    type="button"
                    onClick={() => void toggleFullscreen()}
                    disabled={!ready}
                    className={`${platformPreviewCtrlBtn(platform, false)} shrink-0`}
                    title={t('Exit fullscreen')}
                  >
                    <Minimize2 size={18} />
                  </button>
                </div>
              </div>
              {clipNotice && clipNoticeUi}
            </div>
          </>
        )}
      </div>
      {!fullscreen && (
        <PanelResizeHandles onPointerDown={onPanelResize} />
      )}
      {clipPopup && (
        <TwitchClipPopup
          url={clipPopup.url}
          broadcasterLogin={clipPopup.broadcasterLogin}
          vodId={clipPopup.vodId}
          playheadSec={clipPopup.playheadSec}
          vodDurationSec={clipPopup.vodDurationSec}
          reuseSession={clipPopup.reuseSession}
          // The clip title defaults to the VOD's title (user-mandated:
          // the clip keeps the ORIGINAL title) — sent as vodrip_title so
          // the extension fills the editor's required field.
          vodTitle={vod.title}
          // Ladder-derived: parent's shared-ladder rank + 50 headroom — at
          // spawn this is above every other window (search panel included).
          // 50+ new ranks while this popup is open could overtake
          // it; upgrade path is a ladder rank of its own via App.
          zIndex={zIndex + 50}
          initialVolume={PREVIEW_DEFAULT_VOLUME}
          onClose={() => setClipPopup(null)}
        />
      )}
    </div>
  );
}

/**
 * Plugin gate for the whole window: 'Explorar canais' OFF → nothing mounts
 * at all — no player, no preview session, no fetches. The inner component
 * keeps every hook it already had; only the default export wraps it, so the
 * hook order inside is untouched.
 *
 * RED ARM: make this return the inner component unconditionally and
 * "does not open at all while 'channel-explore' is off" in
 * ChannelExplorePopup.test.tsx fails.
 */
export default function ChannelExplorePopup(props: ChannelExplorePopupProps) {
  const channelExploreOn = usePlugin('channel-explore');
  return channelExploreOn ? <ChannelExplorePopupInner {...props} /> : null;
}
