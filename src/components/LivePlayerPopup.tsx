import React, { useCallback, useEffect, useMemo, useRef, useState, type MutableRefObject, type PointerEvent as ReactPointerEvent } from 'react';
import { createPortal } from 'react-dom';
import { Captions, Disc, ExternalLink, Languages, Loader2, Maximize2, Minimize2, MessageSquareText, Pause, Play, Search, Type, Volume2, VolumeX, RefreshCw, X } from 'lucide-react';
import { apiDelete, apiGet, apiPost } from '../hooks/useApiClient';
import { archiveVideoIdFromUrl } from '../archiveScope';
import { livePrefetchKey, livePrefetchUsable, type LivePrefetchMap } from '../livePrefetch';
import { buildVodUrl } from '../channelUtils';
import { useI18n } from '../i18n';
import type { PanelSize, PreviewSessionResponse, SavedChannel } from '../types';
import ArchiveSearchPopup from './ArchiveSearchPopup';
import type { ArchiveSearchHit, ArchiveVideoRow } from '../archiveSearchUtils';
import {
  PanelResizeHandles,
  startFloatingPanelDrag,
  type ResizeEdge,
} from '../explorePopupUtils';
import { frameWindowKey, type FrameRect } from '../frameLayout';
import { useFrameSnapPin } from '../frameSnap';
import {
  LIVE_PANEL_MAX_H,
  LIVE_PANEL_MAX_W,
  LIVE_PANEL_MIN_H,
  LIVE_PANEL_MIN_W,
  LIVE_POPUP_ACTIVE_Z,
  PREVIEW_KEY_SKIP_SEC,
  PREVIEW_VIDEO_ASPECT_DEFAULT,
  panelPosAfterResize,
  startPanelResizeDrag,
} from '../layoutUtils';
import { shouldIgnorePlayerKeyEvent } from '../keyboardUtils';
import PreviewQualityMenu from '../PreviewQualityMenu';
import {
  TRIM_ZOOM_STEP,
  type TrimViewWindow,
  maxTrimZoomForDuration,
  secToFrac,
  zoomTrimViewAround,
  zoomWindowFromView,
} from '../trimUtils';
import { platformPreviewCtrlBtn, type PlatformStyleKey } from '../platformStyles';
import { createTwitchAdRotationHandler } from '../twitchAdBlock';
import { LIVE_BACK_BUFFER_SEC, buildLiveHlsConfig } from '../liveHlsConfig';
import {
  attachLiveStallRecovery,
  liveIsStarvedWithBuffer,
  liveNoMediaRetryAllowed,
  liveRecoveryAllowed,
  liveStallRecoveryTarget,
  type LiveRange,
  type LiveStallMedia,
} from '../liveStallRecovery';
import {
  filterLiveLevels,
  isSmallPreview,
  liveBroadcastPositionSec,
  liveChatSlugFromUrl,
  liveDelay,
  liveDelayAimSec,
  liveDelayCorrection,
  liveStartPlacement,
  liveStartReady,
  liveStartSnap,
  liveDelayLabel,
  liveDelayHudSec,
  LIVE_DELAY_HUD_WINDOW,
  forwardBufferAheadSec,
  LIVE_DELAY_CEILING_SEC,
  LIVE_DELAY_HUD_MS,
  livePanelSizeFromAspect,
  liveChatDockFits,
  liveWatchPanelSizeFromChatOnly,
  parsePlaylistTotalSec,
  qualityLevelForPolicy,
  replaySeekTarget,
  type LivePanelAspectClamp,
} from '../livePlayerLevels';
import LiveChatPanel, { LIVE_CHAT_PANEL_W } from './LiveChatPanel';
import { usePlugin } from '../lib/plugins';
import { directApiUrl } from '../lib/directApi';
import { EnablePluginPrompt } from './EnablePluginPrompt';
import TwitchLogoIcon from './TwitchLogoIcon';
import TwitchClipPopup from './TwitchClipPopup';
import { previewRetryAfterError, previewDeadlineVerdict, type PreviewRetryState } from '../previewRetry';
import { attachPreviewBufferingListeners, bufferingPaintMsFor, isPermanentPreviewFailure, type PreviewBufferingHandle } from '../previewPlayerUtils';
import { noteDiag } from '../previewDiag';
import { PreviewTiming } from '../previewTiming';
import { claimAudioFocus, noteUserUnpause, registerPreviewPlayback } from '../previewPlaybackBus';
import { nextLiveEntry } from '../liveEntryFallback';
import { liveRailScale, type LiveRailKind, type LiveRailScale } from '../liveRailScale';
import { subscribeLive } from '../lib/liveEvents';
import { fmtDuration } from '../formatters';
import { createFullscreenGate, nativeFullscreenAdapter, type FullscreenGate } from '../utils/fullscreenGate';
// hls.js is ~900KB and the original file deliberately code-splits it out of the
// main bundle; a static import would pull it into the initial chunk.
import type Hls from 'hls.js';

interface LiveEntry {
  url: string;
  title?: string;
  platform?: string;
  headers?: Record<string, string>;
}

interface LivePlayerPopupProps {
  entry: LiveEntry;
  /** All of the channel's live entries (the badge list) — the popup
   *  auto-advances to the next one when the opened entry's session fails or
   *  stalls. Defaults to just `entry` when omitted. */
  entries?: LiveEntry[];
  channelName: string;
  onClose: () => void;
  /** Platform slug for the open-channel button (twitchSlug/kickSlug/youtubeSlug). */
  channelSlug?: string;
  /** Saved channel — its kick/twitch/youtube slugs resolve multi-chat rooms
   *  when the channel is live on more than one platform. */
  channel?: SavedChannel | null;
  /** Channel's current (in-progress) VOD URL — DVR REPLAY archive source. */
  vodUrl?: string;
  /** Open an archive hit in the explore-player flow (App owns the popup stack). */
  onOpenHit: (hit: ArchiveSearchHit, video: ArchiveVideoRow | undefined) => void;
  /** Confirmed-missing Kick/YouTube channel (live master 404): the popup swaps
   *  the player for a centered channel-name input, and the submitted name is
   *  handed up so App can open the add-channel editor. */
  onNotFoundChannel?: (name: string) => void;
  /** Optional saved channels (App state) — unioned into the channel dropdown. */
  savedChannels?: SavedChannel[];
  /** Position cascade offset — 0 = default corner; each sibling steps 28px. */
  cascadeIndex?: number;
  /** Shared floating-player z-ladder rank (App owns the monotonic counter).
   *  Omitted → falls back to LIVE_POPUP_ACTIVE_Z. */
  zIndex?: number;
  /** App raises this popup's ladder rank on pointer-down (drag to front). */
  onBringToFront?: () => void;
  /** Pre-warmed live sessions, keyed by master URL — consumed on mount so the
   *  click joins work already on the wire instead of issuing a second create.
   *
   *  Measured 2026-11-23 on the owner's dev app: the strip warms three tiles at
   *  boot, and a click landing a second later started a FOURTH create. Four
   *  concurrent creates cost the server 2.16 s in total (measured, pure HTTP)
   *  but the browser paid 5.7-6.4 s per request — the creates were serialized
   *  on sockets, and the click was the slowest of them. It is the same work, so
   *  the click must consume it, not repeat it.
   *
   *  A promise value means the create is still on the wire; a session means it
   *  already resolved. Entries older than LIVE_PREFETCH_TTL_MS are dropped —
   *  their signed master has expired and would never paint. */
  liveSessionPrefetchRef?: MutableRefObject<LivePrefetchMap>;
  /** Stable id of this popup window (App's livePopupIdRef counter). Namespaces
   *  the frame-cell key so a live popup and an explore popup never collide. */
  popupId?: string | number;
  /** Frame tiling mode is on — the popup participates in the snap grid. */
  frameMode?: boolean;
  /** Cell to pin into, or null when floating. Memoized by App (never a fresh
   *  object per render) so the pin does not re-run on unrelated re-renders. */
  frameSnapRect?: FrameRect | null;
  /** Release this popup from its frame cell (a drag started). */
  onUnsnap?: () => void;
  /** Start recording the live stream to disk via POST /api/download/live.
   *  Absent → the record button is not rendered (the popup stays usable in
   *  hosts that have no download manager wired). */
  onRecordLive?: (entry: LiveEntry) => void | Promise<void>;
  /** Opened from a tile's CHAT button: dock the live chat and do NOT start
   *  playback. The player is armed by the panel's own PLAY button, and App
   *  arms it directly when the tile thumbnail is clicked on the same stream
   *  (owner order 2026-11-23: "abrir o chat ao vivo nao necessariamente vai dar
   *  play na stream... se o chat tiver aberto, e eu clicar na stream, ja abre o
   *  mini player/preview com o chat aberto acoplado"). */
  chatOnly?: boolean;
  /** Start with the chat docked open (the thumbnail-click path in the strip). */
  initialChatOpen?: boolean;
}

interface LevelInfo {
  index: number;
  label: string;
  height: number;
}

const POPUP_WIDTH = 480;
const POPUP_HEIGHT = 320;
/** Chat-only window (a tile's CHAT button): the chat is the whole stage, so the
 *  window opens PORTRAIT and taller than wide — owner order 2026-11-24: "o botao
 *  de abrir o chat ao vivo ... deveria abrir o chat mais vertical que
 *  horizontal". A 480x320 box gave a chat column 320 px tall; this gives 640. */
const CHAT_ONLY_WIDTH = 380;
const CHAT_ONLY_HEIGHT = 640;
const RESIZE_MARGIN = 32; // keep at least 16px of the popup on screen while resizing
/** Live preview chat stays CLOSED by default — the header toggle opens it
 *  (the popup then grows to fit the docked panel). */
const INITIAL_CHAT_OPEN = false;
/** Fallback header height for the aspect-lock math when the header has not
 *  been measured yet (drag starts before the first paint). */
const POPUP_HEADER_EST = 52;

/** One live-caption block: the wall-clock window in epoch seconds (PDT-
 *  anchored from the media playlist) + the backend's pipeline latency (wall
 *  ms since the window's audio completed; absent without a PDT anchor).
 *  `words` (broadcast-relative seconds) is an optional cue refinement from
 *  the server's in-memory ring; a cached/replayed block may omit it. */
interface CaptionBlock {
  text: string;
  start: number;
  end: number;
  latencyMs?: number;
  /** Backend may use the snake_case wire name. */
  latency_ms?: number;
  words?: [number, number, string][];
}

/** A revealed cue: wall-epoch window + word-level anchors for the overlay. */
export interface CaptionWordCue { start: number; end: number; text: string }
export interface CaptionCue {
  key: string;
  start: number;
  end: number;
  text: string;
  words: CaptionWordCue[];
}

/**
 * Nemotron-style reveal (owner brief 2026-11-24): the ASR text is backdated
 * to when the audio was spoken — `late_s = clamp(now − tap_time, 0..3s)` —
 * and the reveal clock is the VIDEO clock, never the arrival time. Backend
 * windows already date the AUDIO, so the latency only shifts the no-PDT
 * fallback calibration; it is capped at 3 s so a slow pipeline cannot
 * paint text the viewer has not heard yet.
 */
export const CAPTION_BACKDATE_MAX_SEC = 3;
/** A shown cue is held briefly past its window before it disappears. */
export const CAPTION_EXIT_SEC = 0.45;
/** Interpolated word spacing (Sotto/Nemotron): min gap, max drift, 8 s
 *  sentence boundary, newest three rows (two + one rollup). */
export const CAPTION_WORD_GAP_SEC = 0.24;
export const CAPTION_WORD_MAX_LAG_SEC = 0.36;
export const CAPTION_SENTENCE_GAP_SEC = 8;
export const CAPTION_MAX_LINES = 3;

export function captionLatencySec(block: CaptionBlock): number {
  const raw = block.latencyMs ?? block.latency_ms;
  return typeof raw === 'number' && Number.isFinite(raw) ? Math.min(CAPTION_BACKDATE_MAX_SEC, Math.max(0, raw / 1000)) : 0;
}

/**
 * Word anchors for one block. The backend's `words` are broadcast-relative
 * seconds with `block.start == wall(first word t0)`, so the mapping is a pure
 * shift by the first word's t0. Without words (older/cached blocks) the text
 * is split proportionally across the window — same shape, no invented model
 * token timings. Word starts are kept monotonic with the 0.24 s gap and the
 * 0.36 s max lag of the interpolation used when no word times exist.
 */
export function captionWordCues(block: CaptionBlock): CaptionWordCue[] {
  const span = Math.max(0, block.end - block.start);
  const raw = Array.isArray(block.words)
    ? block.words.filter((w) => Array.isArray(w) && w.length >= 3
      && Number.isFinite(w[0]) && Number.isFinite(w[1]) && typeof w[2] === 'string')
    : [];
  const first = raw.length > 0 ? raw[0][0] : 0;
  const items = raw.length > 0
    ? raw.map((w) => ({ start: block.start + (w[0] - first), end: block.start + (w[1] - first), text: w[2] }))
    : block.text.trim().split(/\s+/).filter(Boolean).map((word, i, all) => ({
      start: block.start + span * i / all.length,
      end: block.start + span * (i + 1) / all.length,
      text: word,
    }));
  const out: CaptionWordCue[] = [];
  let prev = Number.NaN;
  const cap = block.end + CAPTION_EXIT_SEC;
  for (const it of items) {
    let start = it.start;
    if (Number.isFinite(prev)) {
      start = Math.max(start, prev + CAPTION_WORD_GAP_SEC);
      start = Math.min(start, prev + CAPTION_WORD_MAX_LAG_SEC);
    }
    start = Math.min(start, cap);
    const end = Math.min(Math.max(it.end, start + 0.01), cap);
    out.push({ start, end, text: it.text });
    prev = start;
  }
  return out;
}

export function captionCueOf(block: CaptionBlock): CaptionCue {
  return {
    key: `${block.start}:${block.end}`,
    start: block.start,
    end: block.end,
    text: block.text,
    words: captionWordCues(block),
  };
}

/** Reveal only the words whose audio time the video clock has reached. */
export function captionRevealedText(cue: CaptionCue, epoch: number): string {
  if (cue.words.length === 0) return cue.text;
  const shown = cue.words.filter((w) => w.start <= epoch);
  if (shown.length === cue.words.length) return cue.text;
  return shown.map((w) => w.text).join(' ');
}

/** Hold a cue through `end + EXIT_S`; never show a future cue. */
export function captionVisibleLines(lines: CaptionCue[], epoch: number): string[] {
  const visible = lines.filter((l) => l.start <= epoch && l.end + CAPTION_EXIT_SEC >= epoch);
  const newest = visible.length - 1;
  return visible.slice(-CAPTION_MAX_LINES).map((l, i) => (
    i + Math.max(0, visible.length - CAPTION_MAX_LINES) === newest
      ? captionRevealedText(l, epoch)
      : l.text
  ));
}

/** Append due cues, dropping the old rollup at a sentence gap. */
export function captionMergeLines(prev: CaptionCue[], due: CaptionCue[]): CaptionCue[] {
  let lines = prev;
  for (const cue of due) {
    const last = lines[lines.length - 1];
    if (last && cue.start - last.end > CAPTION_SENTENCE_GAP_SEC) lines = [];
    if (lines.some((l) => l.key === cue.key)) continue;
    lines = [...lines, cue].slice(-CAPTION_MAX_LINES);
  }
  return lines;
}
/** Re-snapshot the archive playlist while parked in REPLAY (grows while live). */
const REPLAY_RESNAPSHOT_MS = 30_000;
/** Live popup start ceiling, including session creation and first frame. */
const FIRST_FRAME_STALL_MS = 60_000;
/** LIVE EDGE FLOOR — seconds of real stream the playhead must keep between
 *  itself and the live edge. The governor only enforces a LATENCY CEILING, so
 *  it never slows down: measured 2026-11-27 the playhead walked from 4 s to
 *  0.04 s from the edge, `buffered` ended exactly at the playhead, and the
 *  clock froze for 12 s although the publisher was at 1.06x and the loader
 *  had a playlist. `hls.startLoad(currentTime)` did not fetch again. Slow down
 *  BEFORE the dry point so the loader can extend the buffer; recover with
 *  0.5 s of hysteresis so the rate cannot chatter at the threshold. */
const LIVE_EDGE_FLOOR_SEC = 4;
const LIVE_EDGE_NEAR_RATE = 0.75;
/** LIVE FREEZE WATCHDOG — hls.js may drop every buffered range mid-playback
 *  (a full SourceBuffer flush) without emitting an ERROR the stall recovery
 *  listens to. Measured 2026-11-27: `buffered 40s -> -1` between two 100ms
 *  ticks, rs 4 -> 2, clock stuck for 30s, no seeks and no hls errors. When a
 *  dry element stays dry this long, restart the loader AT the playhead so the
 *  fragment tracker re-fetches instead of waiting for a fragment it believes
 *  it already appended. A rebuffer that refills clears the timer first. */
const LIVE_FREEZE_RESTART_MS = 1500;
const LIVE_FREEZE_RESTART_GAP_MS = 5_000;
/** Owner rule (2026-10-20): "o preview é sempre pequeno... pode ser 480p. DE
 *  QUALQUER FORMA, assim que o preview de verdade começar, deve ser 1080p".
 *  The predicate and its width live in livePlayerLevels.ts (unit-tested there);
 *  this component only feeds it the measured video width. */
/** Live session POST stall budget per attempt — after this the attempt is
 *  aborted and the next retry (or fallback entry) takes over. 15s covers
 *  cold-backend wake + transcode ramp without pinning the spinner. */
const SESSION_STALL_MS = 15_000;
/** Maximum retries for the session creation POST before giving up.
 *
 *  WAS 3 (2026-10-31, measured with the create forced to 503): the retry loop
 *  is 4 attempts at 1s + 2s + 4s backoff, and each attempt also waits on
 *  `apiFetch`'s own retries for a THROWN request (0.4s + 0.8s, `useApiClient`),
 *  so a hanging create kept a black <video> on screen for ~21s with no error
 *  overlay (role=alert painted at 2.7s once the budget was cut).
 *
 *  TWO retries = 3 attempts, backoff 1s + 2s: the full silent window is ~4.5s
 *  even when every attempt also burns both apiFetch retries, and a 5xx that
 *  clears within ~3s still recovers. A 5xx RESPONSE is not retried by
 *  `apiFetch` (only a thrown fetch is) - so a plain 500 gets 3 POSTs, not 9. */
const LIVE_SESSION_MAX_RETRIES = 2;
/** Inactivity fade for the transport + header ('rapido' per the user) — the
 *  App fullscreen pattern is 200ms; the live popup watches at 2500ms so a
 *  paused read of the rail/menus never flickers. */
const LIVE_CONTROLS_HIDE_MS = 2_500;
/** The rail's painted bands, by kind (see `liveRailSegments`). `plain` is the
 *  no-VOD rail: ONE neutral band, no red/green/cyan split. */
const RAIL_SEGMENT_CLASS: Record<LiveRailKind, string> = {
  plain: 'absolute inset-y-0 bg-zinc-500/60',
  vod: 'absolute inset-y-0 bg-cyan-400/70',
  recording: 'absolute inset-y-0 bg-emerald-400',
  gap: 'absolute inset-y-0 bg-red-500',
};
/** Never land the back-buffer arrow seek ON the live edge — stay a hair below
 *  it (hls.js's own sync target rides ~liveSyncDuration behind the edge). */
const LIVE_EDGE_SEEK_SAFETY_SEC = 0.75;
/** How far below the newest seekable second a clamped drag lands. The newest
 *  second is half-playable by definition (the platform is mid-publish), so the
 *  clamp steps back one segment edge rather than onto it. */
const LIVE_RAIL_CLAMP_BACK_SEC = 0.5;

/** A drag on the live rail resolved to what playback can actually do. */
export interface LiveRailSeekTarget {
  /** Rail second to play: whole seconds from the VOD's first second. */
  sec: number;
  /** Which replay source serves that second — our recording ('dvr') or the
   *  platform VOD ('archive'). */
  source: 'archive' | 'dvr';
  /** Offset to hand to that source. The archive snapshot is 0-based on the VOD,
   *  so it takes the rail second as-is; our recording is 0-based on its own
   *  first second, so it takes the rail second shifted by where green starts. */
  playSec: number;
  /** The drag landed in the unseekable sliver and was pulled back to the newest
   *  second that exists. */
  clamped: boolean;
}

/**
 * The rail second → what playback does with it. Private: the rail's public
 * mapping is the ratio pair below, and both go through this one answer.
 *
 * Nothing past the newest SEEKABLE second can play yet: a drag into the red
 * sliver clamps to its left edge instead of jumping or going dead. Inside the
 * green zone our own recording wins even when the VOD also covers that second —
 * it is the newer, cheaper source, and it is the only source on a channel with
 * no platform VOD.
 */
function resolveRailSecond(scale: LiveRailScale, sec: number): LiveRailSeekTarget {
  const wanted = Number.isFinite(sec) ? sec : 0;
  const newest = scale.seekableEndSec;
  const clamped = newest > 0 && wanted > newest;
  // The rail's own resolution is its finest step (0.1 s, zoomed), so a position
  // rounded to it is the same position — and it keeps a ratio → seconds → ratio
  // round trip from landing on 1199.9999999999998 where the user asked for 1200.
  const at = Math.round((clamped
    ? Math.max(scale.seekableStartSec, newest - LIVE_RAIL_CLAMP_BACK_SEC)
    : wanted) * 10) / 10;
  const green = scale.green;
  const source: 'archive' | 'dvr' = green != null && at >= green.startSec && at <= green.endSec
    ? 'dvr'
    : 'archive';
  return {
    sec: at,
    source,
    playSec: source === 'dvr' ? Math.max(0, at - (green?.startSec ?? 0)) : at,
    clamped,
  };
}

/**
 * Rail position ratio (0..1 of the whole rail) → the second a drag plays.
 *
 * The rail's scale is `liveRailScale` (see src/liveRailScale.ts), so this is
 * the SAME mapping the drawn zones use — one authority for "where is the VOD,
 * where is our recording, where does a seek land". The inverse is
 * `liveRailRatio`, and the rail's own drag handler goes through both.
 */
export function liveRailSeekTarget(scale: LiveRailScale, ratio: number): LiveRailSeekTarget {
  const r = Number.isFinite(ratio) ? Math.min(1, Math.max(0, ratio)) : 0;
  return resolveRailSecond(scale, r * scale.durationSec);
}

/**
 * Inverse of `liveRailSeekTarget`: the rail second → its position ratio (clamped
 * into the rail). Round-trips every seekable second, which is what keeps a
 * playhead, a zone edge and a drag on the same number line.
 */
export function liveRailRatio(scale: LiveRailScale, sec: number): number {
  if (!(scale.durationSec > 0) || !Number.isFinite(sec)) return 0;
  return Math.min(1, Math.max(0, sec / scale.durationSec));
}

// ---------------------------------------------------------------------------
// Live captions clock anchor
// ---------------------------------------------------------------------------
//
// The backend streams caption blocks with WALL-CLOCK window times (start/end
// in epoch seconds, PDT-anchored from the media playlist). Rendering on
// arrival drifts: the transcript trails the audio by the transcribe latency
// AND the player lags the live edge, so "arrival time" means different wall
// times on different machines. Instead the overlay is anchored to the VIDEO
// clock: FRAG_BUFFERED frags carry their program date time, giving a 1:1
// currentTime → wall-epoch map; a block is shown once the mapped epoch
// reaches its window and skipped if the player already live-synced past it.
// The offset is then SELF-ADAPTIVE per machine — stalls freeze the video
// clock and pause the overlay automatically, no configuration.
/** A block shows when the video clock reaches end − lead (a hair before its
 *  window finishes, so the text is on screen as the speech completes). */
// How long a fatal may sit unproven before the overlay claims the preview
// failed. Measured 2026-11-01: the session recreate is back in 404-824 ms, so a
// paint inside 1.2 s lands on a stream that has already recovered.
const ERROR_PAINT_DELAY_MS = 1200;
/** A block whose window ended more than this long before the video clock is
 *  stale (the player live-synced/seeked past it) — dropped, never shown. */
const CAPTION_STALE_SKIP_SEC = 1.0;
/** Newest (pos → pdt) frag anchors kept for the currentTime→wall map. */
const CAPTION_MAX_PDT_ANCHORS = 16;
/** Caption-box resize is MOUSE-DRAG ONLY (the old A−/A+ buttons are gone):
 *  the overlay's corner grip maps vertical drag distance onto this font-size
 *  clamp; the choice persists under the same key the buttons used. */
const CAPTION_FONT_MIN_PX = 14;
const CAPTION_FONT_MAX_PX = 48;
const CAPTION_FONT_STORAGE_KEY = 'vodrip.live.captionFontSize';
/** Per-session caption translate-target override — the in-player selector
 *  (pt-BR / English / Español) sends ?lang= on the caption SSE so the
 *  backend NLLB target follows the selection; null = follow the app
 *  language (backend default). Persisted like the font size. */
const CAPTION_LANG_OPTIONS = [
  { value: 'pt', label: 'pt-BR' },
  { value: 'en', label: 'English' },
  { value: 'es', label: 'Español' },
] as const;
type CaptionLang = (typeof CAPTION_LANG_OPTIONS)[number]['value'];
const CAPTION_LANG_STORAGE_KEY = 'vodrip.live.captionLang';
/** Caption SSE reconnect budget — bounded backoff (1.5s/3s/6s) so a
 *  recovered ASR/translate pipeline resumes captions WITHOUT user action,
 *  but a truly dead stream (channel offline, engine gone) gives up and hides
 *  the CC cluster instead of hammering the backend forever. */
const CAPTION_RECONNECT_MAX = 3;
const CAPTION_RECONNECT_BASE_MS = 1500;
/** Quality-pin gate: the fixed policy level is applied only after the player
 *  buffered a safe cushion ahead of the playhead (see armQualityPin). */
const QUALITY_PIN_BUFFER_SEC = 8;
/** Safety timer — pin the policy level even if the buffer never crosses the
 *  cushion (slow network) so the multi-player cap still lands. */
const QUALITY_PIN_SAFETY_MS = 15_000;
/** Tolerance matching the cached VOD's created_at to the current session
 *  start (fast-clip guard): the CURRENT broadcast's VOD row is created at
 *  stream start; a PREVIOUS broadcast is hours older. ±5 min absorbs clock
 *  skew / cache-probe latency without ever matching an older broadcast. */
const LIVE_VOD_SESSION_MATCH_SEC = 5 * 60;


/** Wall epoch seconds of a frag's PROGRAM-DATE-TIME, with the backend's
 *  _parse_iso_epoch semantics: an explicit zone offset is honored, a NAIVE
 *  value (no offset) is UTC. hls.js's own programDateTime is
 *  Date.parse(raw), which reads naive values as LOCAL time — on a naive-PDT
 *  stream that would put the anchor clock hours off the backend's caption
 *  clock (start/end/latency_ms are UTC epochs), the prime drift suspect. */
function parsePdtEpochSec(raw: string | null | undefined, ms: number | null | undefined): number {
  if (typeof raw === 'string' && raw.trim()) {
    let v = raw.trim();
    // Mirror the backend's _parse_iso_epoch: Z and explicit offsets parse
    // as-is; a NAIVE value (no zone suffix) defaults to UTC.
    if (/[zZ]$/.test(v)) v = v.slice(0, -1) + '+00:00';
    else if (!/[+-]\d{2}:?\d{2}$/.test(v)) v = v + '+00:00';
    const t = Date.parse(v);
    if (Number.isFinite(t)) return t / 1000;
  }
  return typeof ms === 'number' && Number.isFinite(ms) ? ms / 1000 : Number.NaN;
}

/** Forward buffer the governor gates the catch-up rate on, read from the media
 *  element's own `buffered` ranges. See forwardBufferAheadSec for the rule. */
function forwardBufferSec(video: HTMLVideoElement | null): number | null {
  if (!video) return null;
  try {
    const b = video.buffered;
    const ranges: { start: number; end: number }[] = [];
    for (let i = 0; i < b.length; i++) ranges.push({ start: b.start(i), end: b.end(i) });
    return forwardBufferAheadSec(ranges, video.currentTime);
  } catch {
    return null;
  }
}

/** The playhead's own buffered ranges, as plain values for the pure decision. */
function bufferedRanges(video: HTMLVideoElement): LiveRange[] {
  const out: LiveRange[] = [];
  try {
    const b = video.buffered;
    for (let i = 0; i < b.length; i += 1) out.push({ start: b.start(i), end: b.end(i) });
  } catch { /* detached element */ }
  return out;
}

/** hls.js types `media` as protected, but its runtime value is the binding
 *  that decides whether any segment can be requested at all. */
type LiveHlsWithMedia = { media: HTMLMediaElement | null };

/** Whether the live hls instance is bound to the popup's OWN <video>. A
 *  session can resolve and then lose its element (chat→watch hand-off, an
 *  unmount during the POST, a detach on recreate); hls.js then runs with
 *  `media === null`, requests nothing and ends in the failure overlay. */
function liveMediaBound(hls: Hls | null, video: HTMLVideoElement | null): boolean {
  if (!hls || !video) return false;
  const bound: LiveHlsWithMedia = hls as unknown as LiveHlsWithMedia;
  return bound.media === video;
}

// ---------------------------------------------------------------------------
// Live quality policy registry (module-scope — a plain counter +
// subscriber Set, no store dependency; the whole policy is one number).
//
// Every open live popup registers on mount and unregisters on unmount. The
// count drives each player's fixed quality (see qualityLevelForPolicy):
// ONE player → SOURCE (highest quality); MULTIPLE players → the ≤480p ladder.
// Subscribers are notified with the NEW count on every register/unregister so
// ALL registered players re-apply their policy immediately — opening a second
// live caps every player, closing one restores the rest to source.
// ---------------------------------------------------------------------------
const liveQualitySubscribers = new Set<(count: number) => void>();
let liveQualityCount = 0;

/** Register a live player; returns the unregister function. The subscriber
 *  fires synchronously on register (count includes this player). */
export function registerLivePlayer(subscriber: (count: number) => void): () => void {
  liveQualitySubscribers.add(subscriber);
  liveQualityCount += 1;
  for (const sub of liveQualitySubscribers) sub(liveQualityCount);
  return () => {
    // Idempotent: a second unregister (StrictMode cleanup double-invoke,
    // defensive consumer calls) must not decrement again — the count drives
    // every other player's quality.
    if (!liveQualitySubscribers.delete(subscriber)) return;
    liveQualityCount = Math.max(0, liveQualityCount - 1);
    for (const sub of liveQualitySubscribers) sub(liveQualityCount);
  };
}

/** Current number of registered live players — the policy's multi input. */
export function liveQualityCountNow(): number {
  return liveQualityCount;
}

/** Test hook — reset the module-level registry between tests. */
export function __resetLivePlayerRegistryForTests(): void {
  liveQualitySubscribers.clear();
  liveQualityCount = 0;
}

/**
 * Plugin gate for `live-preview`.
 *
 * A DISABLED plugin removes the PLAYER from the screen, but not the knowledge
 * that the feature exists: the wrapper returns an EnablePluginPrompt instead,
 * so the user can switch it on from where they tried to use it. Returning
 * early from the WRAPPER (never from inside the body) is what keeps the body
 * UNMOUNTED while the plugin is off — none of its effects run: no HLS session
 * POST, no caption SSE, no chat EventSource, no live-quality registry slot.
 * Splitting it also keeps the hook order legal: the wrapper always calls
 * exactly one hook, so switching the plugin back on mounts a fresh body
 * instead of adding hooks to an existing render.
 */
export function LivePlayerPopup(props: LivePlayerPopupProps) {
  if (!usePlugin('live-preview')) {
    return createPortal(
      <div
        className="fixed left-1/2 top-24 -translate-x-1/2"
        style={{ zIndex: props.zIndex ?? LIVE_POPUP_ACTIVE_Z }}
      >
        <EnablePluginPrompt
          pluginId="live-preview"
          onDismiss={props.onClose}
          className="w-[320px] max-w-[90vw]"
        />
      </div>,
      document.body,
    );
  }
  return <LivePlayerPopupBody {...props} />;
}

function LivePlayerPopupBody({ entry, entries, channelName, onClose, channelSlug, channel, vodUrl, onOpenHit, onNotFoundChannel, savedChannels, cascadeIndex = 0, zIndex, onBringToFront, liveSessionPrefetchRef, popupId, frameMode = false, frameSnapRect = null, onUnsnap, onRecordLive, chatOnly = false, initialChatOpen }: LivePlayerPopupProps) {
  const { t } = useI18n();
  // Plugin gates for the two surfaces INSIDE the player. Each one removes its
  // control from the screen when its plugin is off (the owner's "plugin
  // desligado = a coisa some da tela", never a greyed-out button). Declared
  // here, next to the other state, so they stay unconditional hooks.
  const liveChatOn = usePlugin('live-chat');
  const liveSubtitlesOn = usePlugin('live-subtitles');
  const videoRef = useRef<HTMLVideoElement>(null);
  const popupRef = useRef<HTMLDivElement>(null);
  const railRef = useRef<HTMLInputElement>(null);
  // CLIENT TIMELINE, first mark: the popup exists in the DOM. Paired with
  // `vodrip:preview:manifest`, `:frag` (hls events) and `:frame` (below).
  useEffect(() => {
    performance.mark('vodrip:preview:mount');
  }, []);
  // Spawned windows take focus (shared raise-to-front contract) — the popup
  // is the active surface the moment it opens.
  useEffect(() => {
    popupRef.current?.focus({ preventScroll: true });
  }, []);
  // Join the shared preview AUDIO-FOCUS bus: opening a live silences every
  // other preview (they keep playing), and a preview opened elsewhere silences
  // this one. It is registered as a SILENCE callback - a live can no longer
  // PAUSE another preview, which is what made 3 open previews render as one
  // moving picture (owner report, 2026-11-15).
  const silenceRef = useRef<() => void>(() => {});
  useEffect(() => {
    const silence = () => {
      const video = videoRef.current;
      if (!video || video.muted) return;
      video.muted = true;
      setMuted(true);
    };
    silenceRef.current = silence;
    return registerPreviewPlayback(silence);
  }, []);
  const hlsRef = useRef<Hls | null>(null);
  const hlsCtorRef = useRef<typeof Hls | null>(null);
  const sessionIdRef = useRef<string | null>(null);
  // Bumped when a session is created or torn down: `sessionIdRef` is a ref, and the
  // recording poller needs a render-visible trigger to re-arm on the new session.
  const [sessionTick, setSessionTick] = useState(0);
  /** Chat-only open (a tile's CHAT button) fetches NO video until playback is
   *  asked for — neither the session POST nor hls.js. Arming also happens from
   *  outside: App clears `chatOnly` when the tile thumbnail is clicked, so the
   *  same popup becomes the playing preview with chat docked. */
  const [armed, setArmed] = useState(!chatOnly);
  const armedRef = useRef(armed);
  // A CHAT-first open is portrait. The first arm re-fits the box for a real
  // video stage (see armPlayback below); App can also arm by clearing chatOnly.
  const chatOnlyRef = useRef(chatOnly);
  /** Portrait box the chat→watch re-fit started from. Kept until the video
   *  reports its real dimensions: a chat-only header wraps, so the first
   *  header/aspect estimate is too tall for the final stage. */
  const chatOnlyStartRef = useRef<PanelSize | null>(null);
  const sessionRef = useRef<PreviewSessionResponse | null>(null);
  // Fallback chain: the popup opens on entries[0]; on session failure it
  // advances through the rest, one attempt each (see nextLiveEntry). The
  // index lives in a ref so late hls.js error callbacks read the CURRENT
  // entry, not the one captured when the callback was created.
  const allEntries = useMemo<LiveEntry[]>(
    () => (entries && entries.length > 0 ? entries : [entry]),
    [entries, entry],
  );
  const [entryIndex, setEntryIndex] = useState(0);
  /** True while the POST is in flight OR a recording this popup started is
   *  still running. The button is disabled meanwhile so a double-click cannot
   *  start two recorders on one stream (that writes two files). */
  const [recording, setRecording] = useState(false);
  const recordArmedRef = useRef(false);

  /** Ask App to start the recording. The App owns the folder prompt and the
   *  queue, so this is a hand-off, not an API call from here. */
  const handleRecord = useCallback(async () => {
    if (!onRecordLive || recordArmedRef.current) return;
    recordArmedRef.current = true;
    setRecording(true);
    try {
      await onRecordLive(entry);
    } finally {
      // The recording itself runs server-side and outlives this popup; the
      // button re-arms once the POST settled so a second recording can be
      // started after the user cancels the first in the queue.
      recordArmedRef.current = false;
      setRecording(false);
    }
  }, [entry, onRecordLive]);
  const entryIndexRef = useRef(0);
  /** The entry this popup is currently playing (== `entry` until a fallback). */
  const activeEntry = allEntries[entryIndex] ?? entry;
  /** Quality policy: platform drives the live level ladder (youtube →
   *  360/720/1080 or 360-anon; twitch/kick → up to source). */
  const sessionPlatformRef = useRef((activeEntry.platform || '').toLowerCase());
  // First-frame timing marker (fast-start verification hook).
  const firstFrameTimerRef = useRef<number | null>(null);
  const firstFrameStartRef = useRef<number>(performance.now());
  /**
   * THE LIVE SURFACE HAD NO LEDGER ROWS AT ALL (measured 2026-11-12).
   *
   * `state/preview-timing.jsonl` carries `preview_open` → `session_ready` →
   * `first_playable` for the main panel, the explore popup and the clip popup,
   * and NOTHING for a live click: the chain read `mount:0, manifest:1304` in the
   * marks and then vanished, so the owner's "when I click a live it buffers"
   * could not be answered from the log at all. One instance per open, opened on
   * mount and closed by the first frame or the first-frame watchdog.
   */
  const timingRef = useRef<PreviewTiming | null>(null);
  // Open the ledger row for THIS live click. `entryIndex` moves when the
  // platform-fallback chain advances, so each attempt gets its own row.
  useEffect(() => {
    const t = new PreviewTiming(
      String(activeEntry.platform || 'live').toLowerCase(),
      'main',
    );
    timingRef.current = t;
    t.markOpen(activeEntry.url || '');
    return () => { timingRef.current = null; };
  }, [activeEntry.platform, activeEntry.url]);
  const firstFrameLoggedRef = useRef(false);
  // §145: the invisible recreate is the one recovery path with no timing
  // surface — the fatal that triggers it also ends `first-frame`'s one-shot.
  // Stamped here so the NEXT first frame after a recreate reports the swap's
  // real cost (delete + re-POST + re-attach + decode) instead of a guess.
  const recreateStartRef = useRef<number>(0);
  const sizeRef = useRef<PanelSize>({
    w: chatOnly ? Math.min(window.innerWidth - RESIZE_MARGIN, CHAT_ONLY_WIDTH) : POPUP_WIDTH,
    h: chatOnly ? Math.min(window.innerHeight - RESIZE_MARGIN, CHAT_ONLY_HEIGHT) : POPUP_HEIGHT,
  });
  // Header height + video aspect, captured at drag start / media load so the
  // aspect-lock math uses real geometry (no re-layout mid-drag).
  const headerRef = useRef<HTMLDivElement>(null);
  const videoAspectRef = useRef<number>(PREVIEW_VIDEO_ASPECT_DEFAULT);
  // Live chat docks right of the video — open by default so the feature is
  // visible; the popup opens wide enough that the video keeps 480px.
  const [chatOpen, setChatOpen] = useState(chatOnly ? true : (initialChatOpen ?? INITIAL_CHAT_OPEN));
  const chatOpenRef = useRef(chatOnly ? true : (initialChatOpen ?? INITIAL_CHAT_OPEN));
  useEffect(() => { chatOpenRef.current = chatOpen; }, [chatOpen]);
  // A DOCK IS A COLUMN ONLY WHILE THE WINDOW CAN GIVE THE VIDEO A STAGE.
  // Owner report 2026-11-24: in a narrow window (485x802 capture ≈ 412 px
  // viewport) the 260 px dock left a 380 px box with a 120 px video column,
  // the loading label wrapped through it. Below `LIVE_PANEL_MIN_W` of stage
  // the chat floats OVER the video instead of stealing its width, and arming
  // playback closes it so the stream owns the box.
  const [viewportW, setViewportW] = useState(() => window.innerWidth);
  useEffect(() => {
    const onResize = () => setViewportW(window.innerWidth);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);
  const liveClamp: LivePanelAspectClamp = {
    minW: LIVE_PANEL_MIN_W,
    minH: LIVE_PANEL_MIN_H,
    maxW: LIVE_PANEL_MAX_W,
    maxH: LIVE_PANEL_MAX_H,
  };
  const chatDocked = liveChatDockFits(viewportW, LIVE_CHAT_PANEL_W, liveClamp);
  const chatDockedRef = useRef(chatDocked);
  useEffect(() => { chatDockedRef.current = chatDocked; }, [chatDocked]);
  /** Width the docked column takes from the stage — 0 when closed or floating. */
  const chatDockW = chatOpen && chatDocked ? LIVE_CHAT_PANEL_W : 0;
  // A window that narrows under a docked panel must not leave the box wider
  // than the viewport: the dock becomes an overlay and the box gives back its
  // column, so the video keeps the same pixels it had.
  useEffect(() => {
    if (chatDocked) return;
    setSize((prev) => {
      const maxW = Math.max(LIVE_PANEL_MIN_W, Math.min(window.innerWidth - RESIZE_MARGIN, LIVE_PANEL_MAX_W));
      if (prev.w <= maxW) return prev;
      const w = maxW;
      const stageW = Math.max(0, w);
      const h = Math.round(Math.min(LIVE_PANEL_MAX_H, Math.max(LIVE_PANEL_MIN_H,
        (headerRef.current?.offsetHeight || POPUP_HEADER_EST) + stageW / Math.max(0.01, videoAspectRef.current))));
      sizeRef.current = { w, h };
      return { w, h };
    });
  }, [chatDocked]);
  /** Twitch clip mini-preview — opened at the live playhead (120s window,
   *  user trims there and creates the clip). Mirrors the preview clip popup
   *  state (ChannelExplorePopup). */
  const [clipPopup, setClipPopup] = useState<{
    url: string;
    broadcasterLogin: string;
    vodId: string;
    playheadSec: number;
    vodDurationSec: number;
    reuseSession?: { sessionId: string; trimTimeline: boolean } | null;
  } | null>(null);
  // Transient clip notice (VOD guard feedback).
  const [clipNotice, setClipNotice] = useState<string | null>(null);
  const clipNoticeTimerRef = useRef<number | null>(null);
  const [position, setPosition] = useState(() => {
    const baseW = chatOnly ? Math.min(window.innerWidth - RESIZE_MARGIN, CHAT_ONLY_WIDTH) : POPUP_WIDTH + (INITIAL_CHAT_OPEN ? LIVE_CHAT_PANEL_W : 0);
    const w = Math.min(window.innerWidth - RESIZE_MARGIN, baseW);
    return {
      x: Math.max(8, window.innerWidth - w - 24 - cascadeIndex * 28),
      y: 80 + cascadeIndex * 28,
    };
  });
  const posRef = useRef(position);
  const [size, setSize] = useState<PanelSize>({
    // Chat open by default → the popup is wider; clamp so a small viewport
    // never spawns an off-screen popup (resize re-clamps the same way).
    w: Math.min(window.innerWidth - RESIZE_MARGIN, chatOnly ? CHAT_ONLY_WIDTH : POPUP_WIDTH + (INITIAL_CHAT_OPEN ? LIVE_CHAT_PANEL_W : 0)),
    h: Math.min(window.innerHeight - RESIZE_MARGIN, chatOnly ? CHAT_ONLY_HEIGHT : POPUP_HEIGHT),
  });

  /**
   * CHAT → WATCH. The chat-only open is a portrait box with chat as its whole
   * body. Arming must re-fit the window for a real video stage and keep the
   * transport row horizontal (compact buttons at narrow widths), otherwise
   * the video becomes a narrow column and the buttons stack bottom-left —
   * the owner's 2026-11-24 report. App takes the same path when it clears
   * `chatOnly` because the tile thumbnail was clicked.
   */
  const armPlayback = useCallback(() => {
    if (armedRef.current) return;
    armedRef.current = true;
    setArmed(true);
    if (!chatOnlyRef.current) return;
    chatOnlyRef.current = false;
    chatOnlyStartRef.current = sizeRef.current;
    // Arming IS the video intent: a chat that cannot dock (narrow window)
    // would otherwise open as an overlay covering the stream the owner just
    // asked for. The toggle reopens it as the overlay.
    if (chatOpenRef.current && !chatDockedRef.current) {
      chatOpenRef.current = false;
      setChatOpen(false);
    }
    const chatW = chatOpenRef.current && chatDockedRef.current ? LIVE_CHAT_PANEL_W : 0;
    const clamp: LivePanelAspectClamp = {
      minW: LIVE_PANEL_MIN_W,
      minH: LIVE_PANEL_MIN_H,
      maxW: LIVE_PANEL_MAX_W,
      maxH: LIVE_PANEL_MAX_H,
    };
    const next = liveWatchPanelSizeFromChatOnly(
      sizeRef.current,
      { w: window.innerWidth, h: window.innerHeight },
      videoAspectRef.current,
      headerRef.current?.offsetHeight || POPUP_HEADER_EST,
      chatW,
      clamp,
      POPUP_WIDTH,
    );
    sizeRef.current = next;
    setSize(next);
    // Widening toward the right edge must not push the window off screen.
    const p = posRef.current;
    const x = Math.max(8, Math.min(p.x, window.innerWidth - next.w - 8));
    posRef.current = { ...p, x };
    setPosition({ ...p, x });
  }, []);
  useEffect(() => { armedRef.current = armed; }, [armed]);
  useEffect(() => { if (!chatOnly) armPlayback(); }, [chatOnly, armPlayback]);
  // Chat-only open creates NO session, so it must not paint the loading
  // spinner: measured 2026-11-23 on a clean page, clicking a tile's CHAT left
  // "Carregando transmissão ao vivo…" over a source-less <video> forever and
  // the owner read that as "the broadcast opened".
  const [loading, setLoading] = useState(!chatOnly);
  // Loading can outlive the session POST while the first media frame arrives;
  // only an unresolved session request blocks auto-hide.
  const sessionPendingRef = useRef(true);
  const [error, setError] = useState<string | null>(null);
  // Clock position at the previous timeupdate, for the overlay-clearing proof
  // below. A NUMBER, because a terminal error must survive a re-render.
  // When the clock last MOVED, and to what. The error handler asks this before
  // it paints, so a message can never be raised over a stream that is playing.
  const lastAdvanceRef = useRef<{ ct: number; at: number }>({ ct: 0, at: 0 });
  const errorPaintTimerRef = useRef<number | null>(null);
  // Confirmed-missing Kick/YouTube channel (live master 404): swaps the player
  // for a centered channel-name input until the user submits a correction.
  const [notFound, setNotFound] = useState(false);
  const [missingName, setMissingName] = useState('');
  // Seed the not-found input with the current channel name each time the
  // state activates (the name differs per entry in the fallback chain).
  useEffect(() => {
    if (notFound) setMissingName(channelName);
  }, [notFound, channelName]);
  // Per-media retry state — the live pipeline is a single stage (session
  // create + attach happen together), so every retry re-runs it end-to-end.
  const [previewRetry, setPreviewRetry] = useState<PreviewRetryState | null>(null);
  const previewRetryRef = useRef<PreviewRetryState | null>(null);
  const previewRetryingRef = useRef(false);
  /** ONE invisible session recreate per popup (fatal NETWORK_ERROR): the first
   *  fatal error re-creates the backend session (fresh usher/master tokens)
   *  before the startLoad retries — a stale session's startLoad cannot recover. */
  const silentRecreateDoneRef = useRef(false);
  /** True while the mount effect is re-running as that invisible recreate —
   *  the effect then skips the loading swap (keeps the last frame visible). */
  const invisibleRecreateRef = useRef(false);
  const [retryTick, setRetryTick] = useState(0);
  const clearRetry = useCallback(() => {
    previewRetryingRef.current = false;
    previewRetryRef.current = null;
    setPreviewRetry(null);
  }, []);
  const markPreviewError = useCallback(() => {
    const wasRetry = previewRetryingRef.current;
    previewRetryingRef.current = false;
    setPreviewRetry(previewRetryAfterError(previewRetryRef.current, activeEntry.url, 'session', wasRetry));
  }, [activeEntry.url]);
  /** Advance to the next live entry; false when the chain is exhausted (the
   *  caller then surfaces the error as usual). Deleting the stale session
   *  mirrors retryPreview — a failed session must not linger on the backend. */
  const tryAdvanceEntry = useCallback((): boolean => {
    const next = nextLiveEntry(allEntries, entryIndexRef.current);
    if (!next) return false;
    const sid = sessionIdRef.current;
    if (sid) {
      void apiDelete(`/api/preview/session/${sid}`).catch(() => {});
      sessionIdRef.current = null;
    }
    sessionRef.current = null;
    entryIndexRef.current += 1;
    setEntryIndex(entryIndexRef.current);
    return true;
  }, [allEntries]);
  // Transport state
  const [paused, setPaused] = useState(false);
  const [muted, setMuted] = useState(true);
  const [volume, setVolume] = useState(1);
  const [volumeMenuOpen, setVolumeMenuOpen] = useState(false);
  const [isFullscreen, setIsFullscreen] = useState(false);
  /** Docked archive-search panel (global search — live has no archive identity). */
  const [searchOpen, setSearchOpen] = useState(false);

  // Quality state
  const [levels, setLevels] = useState<LevelInfo[]>([]);
  const [currentLevel, setCurrentLevel] = useState(-1);
  const [qualityMenuOpen, setQualityMenuOpen] = useState(false);
  const [abortRef] = useState(() => new AbortController());

  // Buffering UX (mirrors the mini preview player's waiting→spinner debounce)
  const [buffering, setBuffering] = useState(false);
  const bufferingHandleRef = useRef<PreviewBufferingHandle | null>(null);
  // Freeze watchdog: one pending restart per dry episode, rate-limited so a
  // dead stream cannot turn it into a request loop.
  const freezeTimerRef = useRef<number | null>(null);
  const lastFreezeRestartRef = useRef(0);
  // Reload hooks owned by the createHlsPlayer closure (`src` + live instance).
  // `starved` re-fetches the playlist when the clock freezes WITH buffered
  // data; `noMedia` is the bounded NO MEDIA retry used before an error overlay.
  const reloadPlaylistRef = useRef<((reason: string, at: number) => void) | null>(null);
  const noMediaReloadRef = useRef<((reason: string) => boolean) | null>(null);
  /** True once the video has started playing at least once (playing/canplay
   *  fired). The buffering overlay is suppressed during the initial load
   *  spinner and only shows after playback has started then stalled. */
  const hasPlayedOnceRef = useRef(false);

  /** A `waiting` event is NOT a stall while the element is still decoding a
   *  frame or has a real forward runway. Live playlists emit `waiting` on
   *  their own cadence (level switch, live-sync nudge, playlist refresh) and
   *  hls.js recovers inside one segment; painting an opaque overlay while the
   *  picture is still moving is the owner's "buffers for several seconds".
   *  Both the clock proof (lastAdvanceRef) and the media element's own buffer
   *  are read here, never a timer: a recovering stream clears itself the
   *  moment data arrives. */
  const livePlaybackHealthy = useCallback(() => {
    const video = videoRef.current;
    // HAVE_CURRENT_DATA (2) still has a decoded frame on screen; with a real
    // forward runway it is an edge churn `waiting`, not a blanked picture.
    if (!video || video.paused || video.ended || video.readyState < 2) return false;
    const adv = lastAdvanceRef.current;
    const clockMoving = adv.ct > 0
      && Math.abs(video.currentTime - adv.ct) <= 1.5
      && Date.now() - adv.at < 1500;
    const ahead = forwardBufferSec(video);
    return clockMoving || (ahead !== null && ahead > 1);
  }, []);

  /** STARVED WITH DATA IN HAND — the clock, not `buffered`, is the authority.
   *  MEASURED 2026-11-27 on guest :7897: 7 s frozen with 34 s buffered and
   *  zero segment requests; `ahead > 1` was read as "playback healthy", so
   *  every recovery path returned early. `lastAdvanceRef.at` is stamped only
   *  when the clock actually moves (onTimeRecover), so the delta is the real
   *  elapsed stall — not a debounce timer a frozen element never ticks. */
  const liveStarvedSnapshot = useCallback(() => {
    const v = videoRef.current;
    if (!v || v.paused || v.ended) return null;
    const adv = lastAdvanceRef.current;
    if (!(adv.ct > 0) || !(adv.at > 0)) return null;
    const frozenMs = Date.now() - adv.at;
    const bufferSec = forwardBufferSec(v);
    if (!liveIsStarvedWithBuffer({ bufferSec, frozenMs })) return null;
    return { bufferSec: bufferSec as number, frozenMs, readyState: v.readyState };
  }, []);
  const pendingReplaySeekRef = useRef<number | null>(null);
  // True when the user paused (togglePlay) — unexpected pauses (e.g. the
  // play() promise aborting on a live-sync seek) auto-resume instead.
  const userPausedRef = useRef(false);

  // Inactivity auto-hide for the transport + header: a ref-backed timer
  // hides ~2.5s after the last interaction; any mousemove/keydown/pointerdown/
  // touchstart bumps it back. The timer only ARMS when a hide-block is clear —
  // paused, an unresolved session, errors, or open menus keep the controls up.
  const [controlsVisible, setControlsVisible] = useState(true);
  const controlsHideTimerRef = useRef<number | null>(null);

  // DVR state — LIVE (default, live master) vs REPLAY (ENDLIST snapshot of the
  // channel's in-progress VOD). Mode switches recreate the hls instance so a
  // seek never breaks the other mode's playback.
  const [mode, setMode] = useState<'live' | 'replay'>('live');
  const modeRef = useRef<'live' | 'replay'>('live');
  // THE ONE AUTHORITY for how long the broadcast's platform VOD is (owner order
  // 2026-11-19): the backend's EXTINF sum, stamped with the wall instant it was
  // measured. Three scales used to compete here and every zone was derived on
  // whichever had won — including `video.duration`, which while playing OUR
  // temporary recording is the RECORDING's length, collapsing the rail to a
  // sliver. That write is gone; this is the only source of the VOD's length.
  // While the broadcast runs the VOD grows 1 s/s, so the rail's length is this
  // measurement plus the wall time since it (see railScale below).
  // `atWall` is stamped from SERVER time (the 2 s timeline poll's `now`) whenever
  // that clock is known, and only a SERVER stamp may be extrapolated: a tab whose
  // clock runs a minute fast used to draw a rail a minute longer than the VOD.
  // Before the first poll there is only the browser clock, which dates the rail's
  // zero (a static number) but is never used to grow it.
  const [vodMeasured, setVodMeasured] = useState<{ sec: number; atWall: number; server: boolean } | null>(null);
  /** The VOD's first second — the rail's zero. Prefer the REAL anchor captured
   *  from the archive replay's PDT map (`vodStartAnchorWall`); otherwise the
   *  first measurement's own start (`atWall - sec`), which the measurement
   *  advances in lockstep so the zero never slides under the user. */
  const [vodStartAnchorWall, setVodStartAnchorWall] = useState<number | null>(null);
  /** Latest server wall clock from the timeline poll — the only clock the rail
   *  is allowed to grow by. */
  const serverNowRef = useRef<number | null>(null);
  /** `server - local` in seconds, refreshed by each timeline poll. The REF
   *  above lands once per 2 s poll, so a HUD that read it directly froze its
   *  clock between polls: `trueDelaySec` fell smoothly for ~2 s and then jumped
   *  back the same 2 s on the next poll. Owner report 2026-11-23: "the seconds
   *  behind keep changing the number up and down. does not make sense to me."
   *  The offset, applied to `Date.now()` every tick, is continuous. */
  const serverClockOffsetRef = useRef<number | null>(null);
  const archiveReadyRef = useRef(false); // lazy archive resolved (replay rail usable)
  const [archiveReady, setArchiveReady] = useState(false);
  const [snapshotDuration, setSnapshotDuration] = useState(0); // replay: video.duration
  const [railTime, setRailTime] = useState(0);
  // Wheel-zoom on the replay rail — same precision UX as the main preview
  // trim rail: (zoom, anchorFrac) fully describes the visible window.
  const [railZoom, setRailZoom] = useState(1);
  const [railAnchorFrac, setRailAnchorFrac] = useState(0.5);
  // Mirror railTime for the window keydown/wheel listeners — reattaching on
  // every timeupdate (4 Hz) would churn the listeners for no reason.
  const railTimeRef = useRef(0);
  const replayTimerRef = useRef<number | null>(null);

  // Keep refs in sync with state (drag/resize use the latest size without re-subscribing)
  useEffect(() => { sizeRef.current = size; }, [size]);
  useEffect(() => { posRef.current = position; }, [position]);
  useEffect(() => { modeRef.current = mode; }, [mode]);
  useEffect(() => { railTimeRef.current = railTime; }, [railTime]);

  /** Cache-busted archive snapshot URL — each new URL forces a fresh ENDLIST snapshot. */
  const replaySnapshotUrl = useCallback((sid: string) => {
    return directApiUrl(`/api/preview/hls/${sid}/resource?id=replay-playlist&t=${Date.now()}`);
  }, []);

  /** Replay of the TEMPORARY recording this session made of the live (owner order
   *  2026-11-19): the fragments the player was actually shown, rebuilt as a
   *  finished playlist by the backend. Distinct from `replaySnapshotUrl`, which is
   *  the platform VOD of the same broadcast. */
  const dvrReplayUrl = useCallback((sid: string) => {
    return directApiUrl(`/api/preview/session/${sid}/dvr.m3u8?t=${Date.now()}`);
  }, []);
  // Which source the current REPLAY is playing — the re-snapshot timer must
  // reload the SAME one, or a rail drag inside the green zone would silently
  // jump to the platform VOD a few seconds later.
  const replaySourceRef = useRef<'archive' | 'dvr'>('archive');
  // Render-visible state cannot be read from handlers defined ABOVE it without a
  // temporal-dead-zone error, so the rail's ONE scale (and the recording's
  // coverage) are mirrored into refs the seek handlers can read at event time.
  const railScaleRef = useRef<LiveRailScale | null>(null);
  const dvrCovRef = useRef<{ start_wall: number | null; end_wall: number | null; segments: number } | null>(null);
  /** Coverage of our own recording, wall-clock epoch seconds (backend truth). */
  const [dvrCov, setDvrCov] = useState<{
    start_wall: number | null;
    end_wall: number | null;
    segments: number;
  } | null>(null);
  /** Wall instant of the live edge, from the player's own PDT anchors. */
  const [liveEdgeWall, setLiveEdgeWall] = useState<number | null>(null);
  /** Server wall clock and liveness from the same 2 s timeline poll: the rail's
   *  clock while the player is parked in the replay (the PDT tick is LIVE-only,
   *  so without this the rail would freeze the moment the user seeks back). */
  const [timelineNow, setTimelineNow] = useState<number | null>(null);
  const [timelineLive, setTimelineLive] = useState(true);

  /** Record the platform VOD's current length — the backend's EXTINF truth, from
   *  session creation, the lazy rail probe, or an archive snapshot the player
   *  loaded. A later, LARGER measurement grows the rail; a smaller one is the
   *  same VOD seen through a shorter snapshot and is dropped.
   *
   *  Each measurement is stamped with the wall instant it was taken: the server's
   *  clock when a poll has reported one, otherwise this browser's — flagged, so
   *  the rail may date its zero from it but never extrapolate growth from it.
   *  The zero is derived per render as `atWall - sec`, and a bigger `sec` one
   *  stamp later yields the same zero, so growth extends the rail's right edge
   *  and never drags second 0 under a parked user. */
  const markVodLength = useCallback((sec: number) => {
    if (!(sec > 0) || !Number.isFinite(sec)) return;
    const server = serverNowRef.current;
    setVodMeasured((prev) => {
      if (prev != null && prev.sec >= sec) return prev;
      return {
        sec,
        // Carry a known stamp forward: a re-measure between two polls keeps the
        // rail growing from the last real clock rather than resetting it.
        atWall: server ?? prev?.atWall ?? Date.now() / 1000,
        server: server != null || prev?.server === true,
      };
    });
  }, []);

  const channelUrl = useMemo(() => {
    const plat = (activeEntry.platform || '').toLowerCase();
    if (!channelSlug) return null;
    if (plat === 'youtube') return `https://www.youtube.com/@${channelSlug}`;
    if (plat === 'kick') return `https://kick.com/${channelSlug}`;
    return `https://www.twitch.tv/${channelSlug}`;
  }, [activeEntry.platform, channelSlug]);

  // Live chat rooms — ONE merged source per distinct platform the channel is
  // live on (multi-stream → multi-chat with filter chips). Each slug prefers
  // the playing entry's URL (fallback chain can advance to a different
  // channel), then the channel's own slug for that platform, then the
  // archive-context slug. Single-platform streams produce one source and the
  // panel shows no filters (original behavior).
  const chatSources = useMemo(() => {
    const order = { kick: 0, twitch: 1, youtube: 2 } as Record<string, number>;
    const byPlatform = new Map<string, string>();
    for (const e of allEntries) {
      const plat = (e.platform || '').toLowerCase();
      if (!plat || byPlatform.has(plat)) continue;
      const saved = plat === 'kick' ? channel?.kickSlug
        : plat === 'twitch' ? channel?.twitchSlug
        : channel?.youtubeSlug;
      const slug = liveChatSlugFromUrl(e.url, plat) ?? saved ?? channelSlug;
      if (slug) byPlatform.set(plat, slug);
    }
    return [...byPlatform.entries()]
      .sort((a, b) => (order[a[0]] ?? 9) - (order[b[0]] ?? 9))
      .map(([platform, slug]) => ({ platform, slug }));
  }, [allEntries, channel, channelSlug]);

  // --- Real-time live captions (CC overlay) ---
  // The backend runs ONE captioner per (platform, channel) — audio-only HLS
  // rendition, ~2s windows, parakeet ASR — and streams caption blocks over
  // SSE. The popup probes /available once per playing entry (the parakeet
  // gate 503s otherwise) and only then shows the CC toggle; the overlay
  // shows words whose AUDIO time the VIDEO clock reached (frag PDT map —
  // see captionClockSync below). Captions are ON by default when available;
  // the CC toggle hides only the overlay, keeping the worker warm.
  // the transcript is the feature; the CC toggle only hides the overlay.
  const captionSource = useMemo(() => {
    const plat = (activeEntry.platform || '').toLowerCase();
    if (plat !== 'twitch' && plat !== 'kick' && plat !== 'youtube') return null;
    const saved = plat === 'kick' ? channel?.kickSlug
      : plat === 'twitch' ? channel?.twitchSlug
      : channel?.youtubeSlug;
    const slug = liveChatSlugFromUrl(activeEntry.url, plat) ?? saved ?? channelSlug;
    return slug ? { platform: plat, channel: slug } : null;
  }, [activeEntry.url, activeEntry.platform, channel, channelSlug]);
  const [captionsAvailable, setCaptionsAvailable] = useState(false);
  const [captionsEnabled, setCaptionsEnabled] = useState(true);
  /** Alt+C toggles the caption overlay — the shortcut the owner reaches for
   *  while the player has focus somewhere else in the popup. Bound to the
   *  window (the popup owns no focus by default) and inert while a text field
   *  is focused: on a layout with dead keys Alt+C types ©, and a shortcut that
   *  eats a character is worse than none. A no-op when the gate says captions
   *  are unavailable — there is nothing to switch on. */
  useEffect(() => {
    if (!captionsAvailable) return;
    const onKey = (e: KeyboardEvent) => {
      if (!e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
      if (e.key !== 'c' && e.key !== 'C') return;
      const el = document.activeElement;
      if (
        el instanceof HTMLElement
        && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable)
      ) return;
      e.preventDefault();
      setCaptionsEnabled((on) => !on);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [captionsAvailable]);
  // Backend NLLB translate gate — the /available contract exposes
  // translation_available (false in the slim frozen base). When false the
  // in-player language selector is disabled (captions still stream in the
  // source language).
  const [captionTranslationAvailable, setCaptionTranslationAvailable] = useState(false);
  // Overlay font size (px) — seeded from localStorage; the overlay's corner
  // drag grip (mouse-drag resize only, no A−/A+ buttons) steps it within the
  // clamp; the save effect below writes every change back so the user's
  // preference survives reopen (storage blocked → keep the default).
  const [captionFontSize, setCaptionFontSize] = useState<number>(() => {
    try {
      const n = Number(localStorage.getItem(CAPTION_FONT_STORAGE_KEY));
      if (Number.isInteger(n) && n >= CAPTION_FONT_MIN_PX && n <= CAPTION_FONT_MAX_PX) return n;
    } catch {
      /* storage unavailable */
    }
    return CAPTION_FONT_MIN_PX;
  });
  useEffect(() => {
    try {
      localStorage.setItem(CAPTION_FONT_STORAGE_KEY, String(captionFontSize));
    } catch {
      /* storage blocked — the preference simply won't persist */
    }
  }, [captionFontSize]);
  // Caption translate-target override — the in-player selector (pt-BR /
  // English / Español) reconnects the caption SSE with ?lang= so the backend
  // NLLB target follows the selection; null = follow the app language.
  const [captionLang, setCaptionLang] = useState<CaptionLang | null>(() => {
    try {
      const v = localStorage.getItem(CAPTION_LANG_STORAGE_KEY);
      if (v === 'pt' || v === 'en' || v === 'es') return v;
    } catch {
      /* storage unavailable */
    }
    return null;
  });
  useEffect(() => {
    try {
      if (captionLang) localStorage.setItem(CAPTION_LANG_STORAGE_KEY, captionLang);
      else localStorage.removeItem(CAPTION_LANG_STORAGE_KEY);
    } catch {
      /* storage blocked — the choice simply won't persist */
    }
  }, [captionLang]);
  const [captionLangMenuOpen, setCaptionLangMenuOpen] = useState(false);
  const [captionFontSizeMenuOpen, setCaptionFontSizeMenuOpen] = useState(false);
  /** True once at least one caption was received via SSE — controls the
   *  overlay visibility independently of captionsAvailable (the /available
   *  probe result). Show captions as soon as text arrives, even while the
   *  probe is still resolving. */
  const [captionsHeard, setCaptionsHeard] = useState(false);
  // Delay SSE creation by one render cycle to avoid React 19 StrictMode
  // double-mount creating two EventSource instances. The probe runs in
  // parallel; the SSE opens before the probe resolves (~50-200ms fetch).
  const [sseReady, setSseReady] = useState(false);
  useEffect(() => { setSseReady(true); }, []);
  /** Active cues (newest three), revealed from the VIDEO clock — not from
   *  SSE arrival. Kept while CC is hidden so the subscription/model stays
   *  warm; the toggle only hides the overlay. */
  const [captionLines, setCaptionLines] = useState<CaptionCue[]>([]);
  // Caption clock anchor state — refs (mutated by hls events + SSE, read by
  const pdtAnchorsRef = useRef<{ pos: number; pdt: number; dur?: number }[]>([]);
  const captionOriginRef = useRef<number | null>(null);
  const pendingCaptionsRef = useRef<CaptionBlock[]>([]);
  /** Client-side cache of already-processed blocks, keyed by media second
   *  (derived from captionEpochOf at arrival). A backward seek replays these
   *  from memory and asks the backend for the rest of the wall window — it
   *  never re-transcribes text the captioner already produced. */
  const captionCacheRef = useRef<{ block: CaptionBlock; mediaSec: number }[]>([]);
  const captionNeedCacheRef = useRef<{ mediaSec: number } | null>(null);
  const lastCaptionVideoSecRef = useRef(0);
  const lastAudioEndRef = useRef(0);
  // Stall guard: first fatal BUFFER_STALLED_ERROR nudges to liveSyncPosition;
  // only a second fatal within the window or a stall persisting >2s advances
  // to the next fallback entry (prevents hopping channel on transient jitter).
  const stallGuardRef = useRef<{ at: number; count: number }>({ at: 0, count: 0 });
  // Caption SSE reconnect budget — survives effect cleanups so the bounded
  // backoff spans reconnects (a cleanup-per-tick reset would unbounded the
  // retries); resets on a healthy caption or a stream change.
  const captionRetryRef = useRef<{ attempt: number; timer: number | null }>({ attempt: 0, timer: null });
  // Bumping re-opens the caption EventSource (see the SSE effect).
  const [captionSseTick, setCaptionSseTick] = useState(0);
  // Cold-start fallback:
  // inside the video area (not the OS desktop). Offset in pixels from the
  // default bottom-center position; resets on stream change.
  const captionOverlayDragRef = useRef<{ offsetX: number; offsetY: number }>({ offsetX: 0, offsetY: 0 });
  const [captionOverlayOffset, setCaptionOverlayOffset] = useState({ x: 0, y: 0 });
  const captionOverlayDragStartRef = useRef<{ pointerX: number; pointerY: number; offsetX: number; offsetY: number } | null>(null);
  const captionEdgeRef = useRef(0);
  const archiveDurationRef = useRef(0);
  /** Epoch at broadcast second 0, captured when leaving LIVE for REPLAY.
   *  A DVR/recording replay may carry no PDT anchor at all — this is the
   *  only wall clock that lets a backward seek ask the backend for cached
   *  caption blocks instead of waiting for a new (live-only) transcription. */
  const replayEpochOriginRef = useRef(Number.NaN);

  /** Map the video's timeline position to the wall-clock epoch the backend's
   *  caption times live on. Primary: the nearest frag (pos → pdt) anchor
   *  from FRAG_BUFFERED — a 1:1 timeline→wall map (Twitch/Kick live
   *  playlists carry PROGRAM-DATE-TIME). Fallback (no anchors yet / no-PDT
   *  stream): broadcast-relative seconds + an origin calibrated from the
   *  first caption's window (the video sits at the block's due point when it
   *  arrives — the transcript trails the video by design). NaN = unmapped —
   *  callers degrade to show-on-arrival. */
  const captionEpochOf = useCallback((currentTime: number): number => {
    const anchors = pdtAnchorsRef.current;
    if (anchors.length > 0) {
      let best = anchors[0];
      let bestDist = Math.abs(best.pos - currentTime);
      for (const a of anchors) {
        const d = Math.abs(a.pos - currentTime);
        if (d < bestDist) {
          best = a;
          bestDist = d;
        }
      }
      return best.pdt + (currentTime - best.pos);
    }
    const origin = captionOriginRef.current;
    if (origin === null) return Number.NaN;
    return origin + liveBroadcastPositionSec(
      archiveDurationRef.current,
      captionEdgeRef.current,
      currentTime,
    );
  }, []);

  /** Wall-clock epoch (UTC seconds) when the CURRENT broadcast started —
   *  frag PDT anchors map any buffered position to wall time (pdt − pos is
   *  constant across a session); the caption fallback origin is the epoch at
   *  broadcast position 0. NaN while neither clock exists yet. */
  const liveSessionStartEpoch = useCallback((): number => {
    const anchors = pdtAnchorsRef.current;
    if (anchors.length > 0) {
      const newest = anchors[anchors.length - 1]; // newest frag — least drift
      return newest.pdt - newest.pos;
    }
    return captionOriginRef.current ?? Number.NaN;
  }, []);

  /** Promote pending captions whose window the video clock has reached, drop
   *  stale ones, and hide a shown caption the clock ran far past (live-sync
   *  seek / resume after a stall). Runs on every timeupdate + caption
   *  arrival — stalls freeze the clock, so the overlay pauses automatically
   *  and the queued blocks catch up when playback resumes. */
  /** Fetch already-transcribed blocks for a wall window after a backward
   *  seek. Pure HTTP + the page's caption source; the backend answers from
   *  its in-memory ring, so text already processed is NEVER re-transcribed.
   *  Each block is cached by media second (the inverse of captionEpochOf). */
  const fetchCaptionCache = useCallback(async (from: number, to: number, epochAtMedia?: number) => {
    if (!captionSource) return;
    const q = new URLSearchParams({
      platform: captionSource.platform,
      channel: captionSource.channel,
      from: String(Math.floor(from)),
      to: String(Math.ceil(to)),
    });
    try {
      const res = await fetch(`/api/live/captions/blocks?${q.toString()}`);
      if (!res.ok) return;
      const body = await res.json() as { blocks?: CaptionBlock[] };
      const blocks = Array.isArray(body?.blocks) ? body.blocks : [];
      const video = videoRef.current;
      const atMedia = video?.currentTime ?? 0;
      const atEpoch = epochAtMedia ?? (video ? captionEpochOf(atMedia) : Number.NaN);
      for (const b of blocks) {
        if (!b || typeof b.text !== 'string' || !Number.isFinite(b.start) || !Number.isFinite(b.end)) continue;
        if (captionCacheRef.current.some((e) => (
          e.block.start === b.start && e.block.end === b.end && e.block.text === b.text
        ))) continue;
        const mediaSec = Number.isFinite(atEpoch) ? atMedia + (b.start - atEpoch) : Number.NaN;
        captionCacheRef.current.push({ block: b, mediaSec });
        pendingCaptionsRef.current.push(b);
      }
      pendingCaptionsRef.current.sort((a, b) => a.start - b.start);
      if (captionCacheRef.current.length > 600) {
        captionCacheRef.current.splice(0, captionCacheRef.current.length - 600);
      }
    } catch {
      // A cache miss is not a failure: live SSE keeps feeding new text.
    }
  }, [captionSource, captionEpochOf]);
  const captionSyncRef = useRef<() => void>(() => {});

  /**
   * Reveal words whose AUDIO time the video clock has reached; hold the line
   * 0.45 s past its window; drop stale blocks a live-sync seek ran past.
   * Stalls freeze the clock, so the overlay freezes with the picture and the
   * queued blocks catch up when playback resumes.
   */
  const captionClockSync = useCallback(() => {
    const video = videoRef.current;
    if (!video) return;
    const epoch = captionEpochOf(video.currentTime);
    const pending = pendingCaptionsRef.current;
    if (!Number.isFinite(epoch)) {
      // No clock map yet (pre-first-fragment / pre-first-caption): show the
      // newest arrival rather than nothing (graceful degradation).
      // A DVR replay often has NO PDT anchor at all: still serve the seek's
      // cached window, dating it from the broadcast origin captured at the
      // live→replay switch. Waiting for an anchor that never comes would
      // re-transcribe nothing and leave the replay without captions.
      const need = captionNeedCacheRef.current;
      if (need && modeRef.current === 'replay'
        && Number.isFinite(replayEpochOriginRef.current)) {
        captionNeedCacheRef.current = null;
        const wallStart = replayEpochOriginRef.current + need.mediaSec;
        void fetchCaptionCache(wallStart - 3, wallStart + 20, wallStart)
          .then(() => captionSyncRef.current());
        const atMedia = video.currentTime;
        const replayed = captionCacheRef.current
          .filter((e) => Number.isFinite(e.mediaSec)
            && e.mediaSec >= atMedia - 3 && e.mediaSec <= atMedia + 20)
          .map((e) => e.block);
        for (const b of replayed) {
          if (!pending.some((p) => p.start === b.start && p.end === b.end && p.text === b.text)) {
            pending.push(b);
          }
        }
        pending.sort((a, b) => a.start - b.start);
      }
      if (pending.length > 0) {
        const cues = pending.splice(0).map(captionCueOf);
        setCaptionLines((prev) => captionMergeLines(prev, cues));
      }
      return;
    }
    // A backward seek / replay entry waiting for a clock map asks for its
    // cached window as soon as the map exists (never pin to the old origin).
    if (captionNeedCacheRef.current) {
      const target = captionNeedCacheRef.current.mediaSec;
      captionNeedCacheRef.current = null;
      void fetchCaptionCache(epoch - 3, epoch + 20).then(() => captionSyncRef.current());
      // Cached blocks already held for this media window are fed first.
      const replayed = captionCacheRef.current
        .filter((e) => Number.isFinite(e.mediaSec)
          && e.mediaSec >= target - 3 && e.mediaSec <= target + 20)
        .map((e) => e.block);
      for (const b of replayed) {
        if (!pending.some((p) => p.start === b.start && p.end === b.end && p.text === b.text)) {
          pending.push(b);
        }
      }
      pending.sort((a, b) => a.start - b.start);
      void target;
    }
    // Stale head: blocks the video already played past (stall recovery/seek).
    while (pending.length > 0 && pending[0].end < epoch - CAPTION_STALE_SKIP_SEC) pending.shift();
    const due: CaptionCue[] = [];
    while (pending.length > 0 && pending[0].start <= epoch) due.push(captionCueOf(pending.shift()!));
    if (due.length > 0) {
      setCaptionLines((prev) => captionMergeLines(prev, due));
    } else {
      setCaptionLines((prev) => prev.filter((l) => l.start <= epoch && l.end + CAPTION_EXIT_SEC >= epoch));
    }
  }, [captionEpochOf, fetchCaptionCache]);
  captionSyncRef.current = captionClockSync;

  /** A backward seek starts a FRESH caption timeline: no old floor, no old
   *  queue, and (without PDT anchors) a new fallback origin from the next
   *  arrival. The media window is replayed from the client cache + backend. */
  const captionResetForSeek = useCallback((mediaSec: number) => {
    pendingCaptionsRef.current = [];
    setCaptionLines([]);
    lastAudioEndRef.current = 0;
    if (pdtAnchorsRef.current.length === 0) captionOriginRef.current = null;
    captionNeedCacheRef.current = { mediaSec };
    captionClockSync();
  }, [captionClockSync]);

  useEffect(() => {
    setCaptionLines([]); // a new stream starts with a clean overlay
    captionCacheRef.current = []; // …and a clean client-side replay cache
    captionNeedCacheRef.current = null;
    lastAudioEndRef.current = 0;
    setCaptionsAvailable(false); // …and a clean availability (per-stream)
    setCaptionTranslationAvailable(false); // …and a clean translate gate (per-stream)
    setCaptionsHeard(false); // …and a clean heard-state (per-stream)
    const st = captionRetryRef.current;
    if (st.timer != null) window.clearTimeout(st.timer);
    captionRetryRef.current = { attempt: 0, timer: null }; // fresh stream — fresh retry budget
    if (!captionSource) return;
    let cancelled = false;
    let probeAttempt = 0;
    const probe = () => {
      fetch(`/api/live/captions/available?${new URLSearchParams(captionSource)}`)
        .then((r) => (r.ok ? r.json() : null))
        .then((body) => {
          if (cancelled) return;
          // available = runtime + parakeet ready; pending = runtime exists but
          // the model downloads on first caption use. BOTH permit an explicit
          // caption stream, so the CC toggle shows in either case (the SSE
          // opens regardless of the gate — see the caption SSE effect).
          if (body?.available === true || body?.pending === true) {
            setCaptionsAvailable(true);
            setCaptionTranslationAvailable(body?.translation_available === true);
            return;
          }
          // Unavailable (models missing) or empty — bounded re-probe: the
          // parakeet gate can flip mid-session (model install), and a
          // transient failure at open must not leave the CC cluster dead
          // (captions "not activating" until manual interaction). After the
          // budget the stream simply has no captions.
          probeAttempt += 1;
          if (probeAttempt < CAPTION_RECONNECT_MAX) {
            st.timer = window.setTimeout(probe, CAPTION_RECONNECT_BASE_MS * 2 ** (probeAttempt - 1));
          }
        })
        .catch(() => {
          if (cancelled) return;
          probeAttempt += 1;
          if (probeAttempt < CAPTION_RECONNECT_MAX) {
            st.timer = window.setTimeout(probe, CAPTION_RECONNECT_BASE_MS * 2 ** (probeAttempt - 1));
          }
        });
    };
    probe();
    return () => {
      cancelled = true;
      if (st.timer != null) {
        window.clearTimeout(st.timer);
        st.timer = null;
      }
    };
  }, [captionSource]);

  useEffect(() => {
    // Keep the caption subscription WARM while this popup is open: CC only
    // hides the overlay. Unsubscribing here used to stop the worker/model,
    // so re-enabling paid a cold start (owner contract 2026-11-24).
    // Don't wait for the /available probe — captions arrive immediately via
    // SSE while the probe is still resolving. sseReady delays creation by one
    // render cycle to avoid StrictMode double-mount creating two sources.
    if (!captionSource || !sseReady) return;
    // jsdom has no EventSource — the chat panel degrades the same way; the
    // tests stub it and drive the handlers directly.
    if (typeof EventSource === 'undefined') return;
    // Captions ride the page's single multiplexed live stream: one EventSource
    // for every popup's chat+captions. A per-popup stream per channel held an
    // HTTP/1.1 socket open forever and three popups starved the origin
    // (measured 2026-11-19 — see src/lib/liveEvents.ts).
    const offLive = subscribeLive(
      {
        kind: 'caption',
        platform: captionSource.platform,
        channel: captionSource.channel,
        // Per-session translate-target override — the backend captioner
        // follows the selector's family instead of the app language.
        lang: captionLang || null,
      },
      (event, frame) => {
        if (frame.platform !== captionSource.platform || frame.channel !== captionSource.channel) return;
        if (event === 'caption' && frame.block) {
          setCaptionsHeard(true);
          captionRetryRef.current.attempt = 0; // healthy frame — reset the retry budget
          const data = frame.block as unknown as CaptionBlock;
          const video = videoRef.current;
          // First block on a no-anchor LIVE timeline calibrates the fallback
          // origin. Backdate it by the pipeline latency capped at 3 s: the
          // reveal clock follows the AUDIO the viewer heard, not the instant
          // ASR returned the text. Replay is excluded — a dragged snapshot
          // carries its own PDT / timeline map.
          if (video && modeRef.current === 'live'
            && pdtAnchorsRef.current.length === 0 && captionOriginRef.current === null) {
            const b = liveBroadcastPositionSec(
              archiveDurationRef.current,
              captionEdgeRef.current,
              video.currentTime,
            );
            if (Number.isFinite(b)) captionOriginRef.current = data.end - captionLatencySec(data) - b;
          }
          // Out-of-order fragment from a finished window: the backend's own
          // stale guard (fragmentEnd < lastAudioEnd − 2s) mirrored client-side.
          if (data.end < lastAudioEndRef.current - 2) return;
          lastAudioEndRef.current = Math.max(lastAudioEndRef.current, data.end);
          const epoch = video ? captionEpochOf(video.currentTime) : Number.NaN;
          if (Number.isFinite(epoch)) {
            // The player already live-synced past the window — skip the stale
            // block (never render text the video has finished).
            if (data.end < epoch - CAPTION_STALE_SKIP_SEC) return;
          }
          // Cache by media second for replays, then hold until the video clock
          // reaches the word windows (captionClockSync reveals them).
          const mediaSec = video && Number.isFinite(epoch)
            ? video.currentTime + (data.start - epoch)
            : Number.NaN;
          captionCacheRef.current.push({ block: data, mediaSec });
          if (captionCacheRef.current.length > 600) captionCacheRef.current.shift();
          pendingCaptionsRef.current.push(data);
          captionClockSync();
          return;
        }
        if (event === 'offline' || event === 'sub-error') {
          // Pipeline failure (ASR crash / confirmed offline / translate break)
          // or a gate refusal — reconnect with backoff. The mux DROPS the dead
          // sub, so the resend below builds a fresh captioner instead of a
          // diff-to-nothing against the dead one. Bounded budget: never an
          // endless reconnect storm.
          offLive();
          armReconnect();
        }
      },
    );
    /** Bounded backoff reconnect: re-subscribing the topic makes the mux
     *  build a fresh captioner worker (the dead sub was dropped), so an ASR /
     *  translate pipeline failure self-heals WITHOUT user action. After the
     *  budget is exhausted the stream is truly dead → hide the CC cluster. */
    const armReconnect = () => {
      const st = captionRetryRef.current;
      if (st.timer != null) return;
      if (st.attempt >= CAPTION_RECONNECT_MAX) {
        setCaptionsAvailable(false);
        return;
      }
      st.attempt += 1;
      st.timer = window.setTimeout(() => {
        st.timer = null;
        // Re-probe the parakeet gate (models may be gone) before re-opening.
        fetch(`/api/live/captions/available?${new URLSearchParams(captionSource)}`)
          .then((r) => (r.ok ? r.json() : null))
          .then((body) => {
            // Same gate as the startup probe: pending still allows a stream.
            if (body?.available === true || body?.pending === true) {
              setCaptionTranslationAvailable(body?.translation_available === true);
              setCaptionSseTick((n) => n + 1);
            } else {
              // Gate says no: release the subscription now, and let the tick
              // re-open it if the gate flips later.
              setCaptionsAvailable(false);
              offLive();
            }
          })
          .catch(() => setCaptionSseTick((n) => n + 1)); // transient probe failure — still retry
      }, CAPTION_RECONNECT_BASE_MS * 2 ** (st.attempt - 1));
    };
    return () => {
      offLive();
      const st = captionRetryRef.current;
      if (st.timer != null) {
        window.clearTimeout(st.timer);
        st.timer = null;
      }
      // NOTE: attempt is NOT reset here — the bounded budget spans
      // reconnects (a cleanup-per-tick reset would make retries unbounded).
      // It resets on a healthy caption or a stream change (probe effect).
      // A stream change or a reconnect must not inherit the previous queue;
      // a CC toggle no longer reaches this effect (the subscription stays up).
      pendingCaptionsRef.current = [];
      lastAudioEndRef.current = 0;
      // Reset drag offset — a new stream's overlay starts at default position.
      captionOverlayDragRef.current = { offsetX: 0, offsetY: 0 };
      setCaptionOverlayOffset({ x: 0, y: 0 });
    };
  }, [captionSource, sseReady, captionEpochOf, captionClockSync, captionLang, captionSseTick]);

  // Handle level selection (original hls.levels indices)
  const handleQualitySelect = useCallback((index: number) => {
    if (modeRef.current === 'replay') return; // snapshot is single-level — no switching
    if (hlsRef.current) {
      // A manual level choice must not drop the live buffer either: in hls.js
      // 1.7.3 `currentLevel` = immediateLevelSwitch -> flushMainBuffer(0, Inf).
      hlsRef.current.nextLevel = index;
      setCurrentLevel(index);
    }
    setQualityMenuOpen(false);
  }, []);

  // Live quality policy — apply the FIXED level the open-player count demands
  // (single → SOURCE, multiple → ≤480p ladder). Runs on MANIFEST_PARSED and on
  // every registry count change. A pinned currentLevel disables ABR: hls.js's
  // autoLevelEnabled is a getter-only (manualLevel !== -1 ⇒ false) — assigning
  // it directly would throw in strict mode, and it stays off for the session
  // (the hls instance is destroyed on unmount, so there is no auto-level state
  // to restore). The quality menu can still override — the next count change
  // re-applies the policy on top.
  // Quality-pin gate: the policy level is applied only once the player has
  // buffered a safe cushion ahead of the playhead. Pinning at MANIFEST_PARSED
  // switched levels while the live-edge buffer was ~1-2s deep (targetLatency
  // 0) — the SOURCE-level fragment fetch (high bitrate, proxied) underran it
  // and playback stalled ~3s in, right after the <1s start (user report).
  // ABR stays on the fast low level during warm-up; armQualityPin lands the
  // pin once the forward buffer crosses QUALITY_PIN_BUFFER_SEC.
  const qualityPinArmedRef = useRef(false);
  const qualityPinTimerRef = useRef<number | null>(null);
  /** The last level this session PLAYED in live mode (index + height). A short
   *  replay round-trip must return to it, not to the lowest rung and then a
   *  slow up-switch: owner report 2026-11-23 — "se eu volto uns 3 segundos,
   *  depois volto ao vivo de novo, ele renderiza na resolucao mais baixa
   *  primeiro, pra depois trocar... eu nao quero que o ao vivo seja
   *  descartado". Height is the durable identity (a fresh manifest may reorder
   *  the ladder); the index is the fallback. */
  const lastLiveLevelRef = useRef<{ idx: number; height: number } | null>(null);
  // A different broadcast is a different ladder: drop the remembered level when
  // the popup switches channel/stream (a replay round-trip does NOT change the
  // entry, which is exactly what must keep it).
  useEffect(() => {
    lastLiveLevelRef.current = null;
  }, [entry.url]);
  /** True while the VIDEO area is "the small preview" (see
   *  SMALL_PREVIEW_MAX_VIDEO_W). Read inside applyQualityPolicy through a ref so
   *  the callback stays reference-stable — it is in createHlsPlayer's dep list,
   *  and a new identity there destroys and rebuilds the player (the CC-toggle
   *  cascade this file already has a comment about). */
  const smallPreviewRef = useRef(true);
  const applyQualityPolicy = useCallback(() => {
    if (!qualityPinArmedRef.current) return; // warm-up — never switch on a shallow buffer
    const hls = hlsRef.current;
    if (!hls || modeRef.current !== 'live' || !hls.levels || hls.levels.length === 0) return;
    // A small docked preview is a multi-player-shaped demand on the box even
    // when it is the only popup open: the owner asked for 480p there and
    // 1080p only once the preview is expanded. Same ladder, one predicate.
    const multi = liveQualityCountNow() > 1 || smallPreviewRef.current;
    const idx = qualityLevelForPolicy(hls.levels, multi);
    if (idx < 0) return;
    // INVARIANT (2026-11-27 FIRM-FAIL): a LIVE level change must NEVER use
    // `currentLevel`. hls.js 1.7.3's setter calls immediateLevelSwitch() ->
    // flushMainBuffer(0, Infinity); the measured trace dropped 40 s of buffer
    // between two ticks, rs 4 -> 2, no further request and a 30 s frozen
    // clock. `nextLevel` sets the same fixed manual level (ABR stays off) but
    // switches at the next fragment without throwing away played media.
    hls.nextLevel = idx;
    setCurrentLevel(idx);
    lastLiveLevelRef.current = { idx, height: hls.levels[idx]?.height || 0 };
  }, []);

  /**
   * Owner order 2026-11-23: the live stream stays WARM in the background at
   * the level it was playing. Nothing in this file tears down the session or
   * the hls.js instance on `visibilitychange` — the only teardown paths are
   * unmount, a fatal error and an explicit REPLAY/rail switch — so HIDING
   * must not POST, destroy or loadSource either. Chromium can suspend a
   * hidden tab's `play()` promise; on return, resume the SAME element and
   * re-assert the remembered level (height first, index fallback) without
   * rebuilding the player.
   */
  useEffect(() => {
    const onVisibility = () => {
      if (document.hidden || modeRef.current !== 'live') return;
      const video = videoRef.current;
      const hls = hlsRef.current;
      if (!video || !hls || !sessionIdRef.current) return;
      if (video.paused && !userPausedRef.current) void video.play().catch(() => {});
      const remembered = lastLiveLevelRef.current;
      if (!remembered || !hls.levels.length) return;
      const idx = remembered.height > 0
        ? hls.levels.findIndex((l) => (l.height || 0) === remembered.height)
        : remembered.idx;
      if (idx >= 0 && hls.nextLevel !== idx) {
        hls.nextLevel = idx;
        setCurrentLevel(idx);
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => document.removeEventListener('visibilitychange', onVisibility);
  }, []);

  /** Arm + apply the quality-policy level. Called from FRAG_BUFFERED once
   *  the forward buffer crosses the cushion (and from a safety timer) —
   *  NEVER from MANIFEST_PARSED, where the switch would drain the shallow
   *  live-edge buffer and stall playback. */
  const armQualityPin = useCallback(() => {
    if (qualityPinArmedRef.current) return;
    qualityPinArmedRef.current = true;
    if (qualityPinTimerRef.current != null) {
      window.clearTimeout(qualityPinTimerRef.current);
      qualityPinTimerRef.current = null;
    }
    applyQualityPolicy();
  }, [applyQualityPolicy]);

  /** Expansion is the owner's 480p→1080p trigger: resizing the popup past the
   *  small-video width, or entering fullscreen, must land SOURCE without a
   *  pause. The switch rides the SAME armed-buffer gate every other level
   *  change uses (a pin on a shallow live-edge buffer is what made playback
   *  stall 3s in), and only runs when "small" actually flips, so a drag across
   *  the threshold is one switch, not a level thrash. */
  useEffect(() => {
    const videoW = size.w - chatDockW;
    const small = isSmallPreview(videoW, isFullscreen);
    if (smallPreviewRef.current === small) return;
    smallPreviewRef.current = small;
    applyQualityPolicy();
  }, [size.w, chatDockW, isFullscreen, applyQualityPolicy]);

  // Registry membership: register on mount (notifies every player — this one
  // no-ops until its manifest parses), unregister on unmount (reverts the
  // remaining players to their policy for the lower count).
  useEffect(() => registerLivePlayer(() => { applyQualityPolicy(); }), [applyQualityPolicy]);
  /** The last time the governor moved the playhead. A seek is a discontinuity
   *  (it drops the buffer), so it is rare and spaced — see
   *  LIVE_DELAY_SEEK_MIN_GAP_MS. */
  const lastSeekMsRef = useRef(0);
  /** The rate the governor applied last, and when — see LIVE_DELAY_RATE_HOLD_MS. */
  const rateHoldRef = useRef<{ rate: number; at: number }>({ rate: 1, at: 0 });
  const edgeFloorActiveRef = useRef(false);
  /** Rate-limits backward recovery seeks: one per 4 s, so a healthy stream is
   *  never walked backwards while a fragment is merely in flight. */
  const lastBackwardSeekMsRef = useRef(0);
  // When the CURRENT freeze began, so a recovery that did not end it can be
  // retried on the shorter gap instead of waiting out the full rate limit.
  const freezeStartedAtRef = useRef<number | null>(null);
  const [liveDelaySec, setLiveDelaySec] = useState<number | null>(null);
  /** How stale the playlist itself is (`edgeAgeSec`) — the floor the governor
   *  cannot beat, so the HUD does not colour the source's hold-back as our miss. */
  const [liveEdgeAgeSec, setLiveEdgeAgeSec] = useState<number | null>(null);
  /** The last few raw delay samples, so the HUD prints their median: the raw
   *  value ratchets on every segment publish and would otherwise flicker
   *  between two numbers a second apart. See `liveDelayHudSec`. */
  const delaySamplesRef = useRef<number[]>([]);

  /** Every live-delay instrument, read from the state the player already holds
   *  (frag PDT anchors + hls.js level details). Cheap enough for a HUD tick. */
  const readLiveDelay = useCallback(() => {
    const hls = hlsRef.current;
    const video = videoRef.current;
    if (!hls || !video) return null;
    const details = hls.latestLevelDetails;
    return liveDelay({
      edge: typeof details?.edge === 'number' ? details.edge : null,
      age: typeof details?.age === 'number' ? details.age : null,
      anchors: pdtAnchorsRef.current,
      currentTime: video.currentTime,
      // The SERVER clock, not the desktop one. `trueDelaySec` compares a wall
      // clock against the stream's PDT epoch, and the rail already refuses the
      // desktop clock for exactly this reason (`timelineNow ?? Date.now()` at
      // :3052, `marktVodLength`'s `serverNowRef` preference at :783-796).
      // MEASURED 2026-11-21: a desktop clock ~47 min off printed
      // `LIVE 2839.8s behind` on a live playing at the edge, with no `(aim …)`
      // suffix, while every other surface of the app agreed.
      //
      // The OFFSET advances with the local monotonic-ish clock between polls:
      // reading the last poll's absolute value froze it for 2 s, which is the
      // number that "kept changing up and down".
      nowMs: (() => {
        const offset = serverClockOffsetRef.current;
        if (offset != null) return (Date.now() / 1000 + offset) * 1000;
        return (serverNowRef.current ?? Date.now() / 1000) * 1000;
      })(),
    });
  }, []);

  /** HOLD THE PLAYHEAD NEAR THE LIVE EDGE — WITHOUT TOUCHING THE CLOCK.
   *
   * Owner report 2026-11-19: "a livestream da stutter/mini time skips. talvez
   * ela sempre avanca meio segundo."
   *
   * MEASURED on a live Twitch popup, 60 s, `currentTime` every 250 ms:
   * 8 forward `seeking` events of ~+1 s, 8 backward ones of ~-1 s, and 43
   * `playbackRate` writes with 36 distinct values. Every forward seek drops the
   * buffered range, so playback refills and the clock jumps: that IS the
   * stutter, and it is the correction itself doing it.
   *
   * So this applies `liveDelayCorrection` — a rate STEP for small drift and a
   * rare, rate-limited seek only for a real discontinuity (a stall) — and writes
   * `playbackRate` ONLY when the value actually changes. Nothing here runs while
   * the user is parked in replay or paused, and nothing here re-fires a pending
   * rail seek.
   */
  const correctLiveDelay = useCallback(() => {
    const hls = hlsRef.current;
    const video = videoRef.current;
    if (!hls || !video || modeRef.current !== 'live' || video.paused || userPausedRef.current) return;
    // A rail drag/replay switch in flight owns the clock — never race it.
    if (pendingReplaySeekRef.current != null) return;
    const d = readLiveDelay();
    if (!d) return;
    const delay = d.trueDelaySec ?? d.playerDelaySec;
    if (delay == null) return;
    let seekableEnd: number | null = null;
    try {
      const s = video.seekable;
      seekableEnd = s && s.length ? s.end(s.length - 1) : null;
    } catch {
      seekableEnd = null;
    }
    const fromEdge = seekableEnd != null ? seekableEnd - video.currentTime : Number.POSITIVE_INFINITY;
    const nearEdge = seekableEnd != null
      && (fromEdge < LIVE_EDGE_FLOOR_SEC
        || (edgeFloorActiveRef.current && fromEdge < LIVE_EDGE_FLOOR_SEC + 0.5));

    // MEASURED 2026-11-27 (:7961): at the edge floor the playhead sat 0.08 s
    // from the buffer end, the next fragment was aborted, and every existing
    // candidate was forward-only — 30 s of no progress. Restore a decode
    // cushion by seeking INTO buffered media, rate-limited and only when dry.
    const aheadSec = forwardBufferSec(video);
    if (nearEdge && aheadSec != null && aheadSec <= 0.25 && aheadSec > 0
      && liveRecoveryAllowed({
        now: performance.now(),
        movedAt: lastBackwardSeekMsRef.current,
        strikeAt: freezeStartedAtRef.current,
      })) {
      const recovery = liveStallRecoveryTarget({
        currentTime: video.currentTime,
        buffered: bufferedRanges(video),
        seekableEnd,
        recoverBackwardWhenDry: true,
      });
      if (recovery != null && recovery < video.currentTime) {
        lastBackwardSeekMsRef.current = performance.now();
        lastSeekMsRef.current = Date.now();
        noteDiag('live', `dry-backward ct=${video.currentTime.toFixed(2)} -> ${recovery.toFixed(2)} ahead=${aheadSec.toFixed(2)}`);
        video.currentTime = recovery;
        return;
      }
    }

    const held = rateHoldRef.current;
    const { rate, seekTo } = liveDelayCorrection({
      trueDelaySec: delay,
      ceilingSec: LIVE_DELAY_CEILING_SEC,
      currentTime: video.currentTime,
      seekableEnd,
      msSinceLastSeek: Date.now() - lastSeekMsRef.current,
      edgeAgeSec: d.edgeAgeSec,
      currentRate: video.playbackRate,
      msSinceLastRateChange: held.rate === video.playbackRate ? Date.now() - held.at : Infinity,
      // The buffer the playhead actually has ahead of it. MEASURED 2026-11-20:
      // without it the governor held 1.1x on a 1.99 s buffer (one segment) and
      // every segment boundary was a dry `waiting`.
      forwardBufferSec: aheadSec,
    });
    // INVARIANT: never let the playhead reach the live frontier at 1x. The
    // loader stops at the edge too, so there is no fragment left to append
    // and the element stalls with media "in hand" but none ahead.
    const appliedRate = nearEdge ? Math.min(rate, LIVE_EDGE_NEAR_RATE) : rate;
    if (Math.abs(video.playbackRate - appliedRate) > 0.001) {
      video.playbackRate = appliedRate;
      rateHoldRef.current = { rate: appliedRate, at: Date.now() };
    }
    edgeFloorActiveRef.current = nearEdge;
    if (seekTo != null) {
      video.currentTime = seekTo;
      lastSeekMsRef.current = Date.now();
    }
  }, [readLiveDelay]);

  // One tick drives the HUD and the governor. 500 ms is finer than the 1 s HUD
  // and cheap: it reads state the player already has (no network, no DOM walk).
  useEffect(() => {
    if (mode !== 'live') return;
    const timer = window.setInterval(() => {
      const d = readLiveDelay();
      const delay = d ? (d.trueDelaySec ?? d.playerDelaySec) : null;
      if (delay != null && Number.isFinite(delay)) {
        const ring = delaySamplesRef.current;
        ring.push(delay);
        if (ring.length > LIVE_DELAY_HUD_WINDOW) ring.shift();
      }
      setLiveDelaySec(liveDelayHudSec(delaySamplesRef.current));
      setLiveEdgeAgeSec(d ? d.edgeAgeSec : null);
      // The rail's right edge IS the live edge; this is the wall instant it
      // corresponds to, which is how the recorded/gap zones are placed on it.
      if (d && typeof d.liveEdgeEpochSec === 'number' && isFinite(d.liveEdgeEpochSec)) {
        setLiveEdgeWall(d.liveEdgeEpochSec);
      }
      correctLiveDelay();
    }, LIVE_DELAY_HUD_MS / 2);
    return () => window.clearInterval(timer);
  }, [mode, readLiveDelay, correctLiveDelay]);





  // vaft midroll rotation: after repeated stitched segments the backend swaps
  // this session's usher master to the next player type in place — reloading
  // the same proxied URL serves the rotated stream. Failure = keep stripping.
  const onAdRotation = React.useMemo(
    () => createTwitchAdRotationHandler({
      getSessionId: () => sessionIdRef.current,
      getHls: () => hlsRef.current,
      getVideo: () => videoRef.current,
      requestRotation: async (sid) => {
        const r = await apiPost<{ ok?: boolean; master_url?: string }>(
          `/api/preview/live/rotate/${sid}`,
          {},
        );
        // `loadSource` swaps the MediaSource and restarts the element clock at
        // 0, but this path does NOT go through `destroyHls()`, so the PDT
        // anchors of the OLD timeline survive. The nearest-anchor lookup then
        // dates `currentTime ≈ 0` to the old timeline's zero and the chip
        // reports the broadcast's whole age as our delay.
        if (r?.ok && r.master_url) {
          pdtAnchorsRef.current = [];
          captionOriginRef.current = null;
        }
        return r;
      },
    }),
    [],
  );

  // Close menus on outside click: a menu stays open only while the pointerdown
  // lands inside its own layout (wrapper + toggle button). Any other click —
  // other player buttons included — closes it. Re-registers as the open state
  // flips so the closure sees the current menu set.
  useEffect(() => {
    if (!qualityMenuOpen && !volumeMenuOpen && !captionLangMenuOpen && !captionFontSizeMenuOpen) return;
    const handler = (e: MouseEvent) => {
      const target = e.target as HTMLElement;
      if (volumeMenuOpen && target.closest('[data-volume-menu]')) return;
      if (qualityMenuOpen && target.closest('[data-quality-menu]')) return;
      if (captionLangMenuOpen && target.closest('[data-caption-lang-menu]')) return;
      if (captionFontSizeMenuOpen && target.closest('[data-caption-font-size-menu]')) return;
      setQualityMenuOpen(false);
      setVolumeMenuOpen(false);
      setCaptionLangMenuOpen(false);
      setCaptionFontSizeMenuOpen(false);
    };
    window.addEventListener('mousedown', handler);
    return () => window.removeEventListener('mousedown', handler);
  }, [qualityMenuOpen, volumeMenuOpen, captionLangMenuOpen, captionFontSizeMenuOpen]);

  // --- Auto-hide: bump + hide-block rules ---
  // This build has no clip-seconds POPOVER (the seconds field is inline in
  // the transport); the focused-text-input check below covers the equivalent
  // pause: while the user is actively editing the field the controls stay up.
  const isTransportTextFocused = () => {
    const el = document.activeElement;
    return el instanceof HTMLElement
      && el.closest('[data-live-transport]') !== null
      && el.tagName === 'INPUT'
      && (el as HTMLInputElement).type === 'text';
  };
  const hideBlocked = paused || (loading && sessionPendingRef.current) || error !== null
    || qualityMenuOpen || captionLangMenuOpen || captionFontSizeMenuOpen || isTransportTextFocused();
  const hideBlockedRef = useRef(hideBlocked);
  hideBlockedRef.current = hideBlocked;
  const controlsHidden = !controlsVisible && !hideBlocked;

  /** Interaction anywhere in the popup — show the controls and restart the
   *  inactivity countdown (same bump-on-interaction UX as App's fullscreen
   *  player, just a longer window). */
  const bumpControls = useCallback(() => {
    setControlsVisible(true);
    if (controlsHideTimerRef.current != null) {
      window.clearTimeout(controlsHideTimerRef.current);
      controlsHideTimerRef.current = null;
    }
    if (hideBlockedRef.current) return;
    controlsHideTimerRef.current = window.setTimeout(() => {
      controlsHideTimerRef.current = null;
      setControlsVisible(false);
    }, LIVE_CONTROLS_HIDE_MS);
  }, []);

  // Block flips cancel the countdown (a pause/menu must not hide on a stale
  // timer); clearing a block — or bump() re-showing — re-arms it so the fade
  // always restarts from the LAST interaction.
  useEffect(() => {
    if (hideBlocked) {
      if (controlsHideTimerRef.current != null) {
        window.clearTimeout(controlsHideTimerRef.current);
        controlsHideTimerRef.current = null;
      }
      return;
    }
    if (!controlsVisible || controlsHideTimerRef.current != null) return;
    controlsHideTimerRef.current = window.setTimeout(() => {
      controlsHideTimerRef.current = null;
      setControlsVisible(false);
    }, LIVE_CONTROLS_HIDE_MS);
  }, [hideBlocked, controlsVisible]);

  const destroyHls = useCallback(() => {
    if (replayTimerRef.current != null) {
      window.clearInterval(replayTimerRef.current);
      replayTimerRef.current = null;
    }
    if (pendingReplaySeekRef.current != null) {
      window.clearTimeout(pendingReplaySeekRef.current);
      pendingReplaySeekRef.current = null;
    }
    bufferingHandleRef.current?.clearStall();
    setBuffering(false);
    if (hlsRef.current) {
      try {
        hlsRef.current.destroy();
      } catch {
        /* ignore */
      }
      hlsRef.current = null;
    }
    // A destroyed instance must never be reloaded by a late watchdog tick.
    reloadPlaylistRef.current = null;
    noMediaReloadRef.current = null;
    // The caption clock map belongs to the OLD timeline — a new hls instance
    // (mode switch / session recreate) starts from a fresh anchor set.
    pdtAnchorsRef.current = [];
    captionOriginRef.current = null;
    // A new instance re-arms the quality pin from its own MANIFEST_PARSED.
    if (qualityPinTimerRef.current != null) {
      window.clearTimeout(qualityPinTimerRef.current);
      qualityPinTimerRef.current = null;
    }
    qualityPinArmedRef.current = false;
    // Reset stall guard across sessions so a previous channel's state
    // doesn't cause the next channel to hop to fallback on first jitter.
    stallGuardRef.current = { at: 0, count: 0 };
  }, []);

  const clearFirstFrameWatchdog = useCallback(() => {
    if (firstFrameTimerRef.current != null) {
      window.clearTimeout(firstFrameTimerRef.current);
      firstFrameTimerRef.current = null;
    }
  }, []);

  const failFirstFrameWatchdog = useCallback((serverReason?: string) => {
    clearFirstFrameWatchdog();
    // NO MEDIA arm: no element bound is not proof of a dead stream — retry
    // the playlist load a bounded number of times before claiming failure.
    if (!liveMediaBound(hlsRef.current, videoRef.current)
      && noMediaReloadRef.current?.('first_frame_watchdog')) return;
    // The verdict without its evidence was the defect (see previewDiag's
    // header): record the media state that made the watchdog fire.
    noteDiag('note', `first_frame_watchdog${serverReason ? ` reason=${serverReason}` : ''}`
      + ` rs=${videoRef.current?.readyState ?? '-'}`
      + ` net=${videoRef.current?.networkState ?? '-'}`
      + ` paused=${videoRef.current?.paused ?? '-'}`
      + ` ct=${(videoRef.current?.currentTime ?? 0).toFixed(2)}`
      + ` buf=${(() => {
        try {
          const b = videoRef.current?.buffered;
          return b && b.length ? b.end(b.length - 1).toFixed(1) : '-';
        } catch { return '-'; }
      })()}`);
    // A SERVER SENTENCE IS NOT A DEAD PICTURE.
    //
    // Measured 2026-11-26 on the live lane (YouTube live @lofigirl): the frame
    // arrived at 288 ms, then the popup painted the error overlay at +3703 ms
    // with NO hls.js error in its own diag ring — nothing was wrong with the
    // player. The cause was this watchdog: `/status` reported a background
    // prewarm failure (`live_upstream_error`, written by a warm that is not the
    // session the viewer is watching) and the watchdog tore the player down
    // without asking whether the clock was moving. The paint a viewer reads is
    // a claim about the MEDIA, so it needs the same proof the fatal-NETWORK
    // ladder already trusts, not a status string.
    if (livePlaybackHealthy()) {
      noteDiag('note', `first_frame_watchdog suppressed - playback healthy${serverReason ? ` (${serverReason})` : ''}`);
      console.warn('[live-player] server reported a failure but playback is healthy - overlay suppressed', serverReason);
      return;
    }
    destroyHls();
    // A failed live open lands as a ledger row with the trace under it, the
    // same shape the clip/preview surfaces emit.
    timingRef.current?.markFailed(serverReason ? `first_frame_watchdog:${serverReason}` : 'first_frame_watchdog');
    noteDiag('note', 'overlay=first_frame_watchdog');
    timingRef.current?.mark('overlay_paint', 'first_frame_watchdog');
    const base = t('Live playback failed — try again');
    setError(serverReason ? `${base} — ${serverReason}` : base);
    setLoading(false);
    markPreviewError();
  }, [clearFirstFrameWatchdog, destroyHls, livePlaybackHealthy, markPreviewError, t]);


  /** ONE invisible session recreate per popup — the first fatal NETWORK_ERROR
   *  deletes the stale session and re-runs the mount effect (re-POST + re-
   *  attach) with NO error UI: the frame stays up and the buffering overlay
   *  covers the swap. Subsequent fatals fall back to the startLoad retries. */
  const recreateSessionInvisible = useCallback(() => {
    recreateStartRef.current = performance.now();
    invisibleRecreateRef.current = true;
    setError(null);
    const sid = sessionIdRef.current;
    if (sid) {
      void apiDelete(`/api/preview/session/${sid}`).catch(() => {});
      sessionIdRef.current = null;
    }
    sessionRef.current = null;
    setRetryTick((t) => t + 1);
  }, []);

  /**
   * THE SESSION CAN VANISH MID-PLAYBACK, AND hls.js RAISES NO FATAL FOR IT.
   *
   * Measured 2026-11-05 with a real fault injection (tmp/fatal-recover-probe.mjs):
   * `DELETE /api/preview/session/<sid>` while `currentTime` was advancing at
   * 41.5 s - the popup asked for nothing for the next 30 s. hls.js keeps
   * re-requesting the dead playlist silently, so the FATAL handler (the only
   * caller of `recreateSessionInvisible`) never ran and the picture just froze;
   * `/status` was only ever read until the session was READY.
   *
   * One cheap GET every 5 s (`/status` is 56 ms median server-side) supplies the
   * observation the recovery was missing. The recreate is the SAME one-per-popup
   * budget the fatal path uses, so a flapping backend cannot turn this into a loop.
   */
  useEffect(() => {
    const iv = window.setInterval(() => {
      const sid = sessionIdRef.current;
      if (!sid) return;
      void fetch(`/api/preview/session/${sid}/status`, { cache: 'no-store' })
        .then((r) => {
          if (r.status === 404 || r.status === 410) {
            if (silentRecreateDoneRef.current) {
              console.warn('[live-player] session gone but the recreate was already spent', r.status);
              return;
            }
            console.warn('[live-player] session vanished mid-playback', r.status, '- recreating');
            silentRecreateDoneRef.current = true;
            recreateSessionInvisible();
          }
        })
        .catch(() => { /* a network blip is not a dead session */ });
    }, 5000);
    return () => window.clearInterval(iv);
  }, [recreateSessionInvisible]);

  /** Create an hls.js instance for *src*; live mode applies the quality policy after parse. */
  const createHlsPlayer = useCallback(async (src: string, startPos: number): Promise<any | null> => {
    const video = videoRef.current;
    if (!video) return null;
    if (!hlsCtorRef.current) {
      try {
        hlsCtorRef.current = (await import('hls.js')).default;
      } catch (err: unknown) {
        // Every realistic failure of this one-line dynamic import is a chunk
        // load failure (dead temp dir / network hiccup); its raw message is
        // technical English with an internal asset URL — not actionable. Keep
        // it in the console only; the user gets the friendly reload hint.
        console.warn('[live-player] hls.js chunk load failed', err);
        setError(t('Failed to load the player module — reload the page'));
        setLoading(false);
        markPreviewError();
        return null;
      }
    }
    const Hls = hlsCtorRef.current;
    if (!Hls || !Hls.isSupported()) {
      if (video.canPlayType('application/vnd.apple.mpegurl')) {
        video.src = src;
        video.addEventListener('loadedmetadata', () => { setLoading(false); clearRetry(); }, { once: true });
        video.play().catch(() => {});
        return null;
      }
      setError(t('HLS not supported in this browser'));
      setLoading(false);
      markPreviewError();
      return null;
    }
    destroyHls();
    const replay = modeRef.current === 'replay';
    // Replay: autoStartLoad off — the position is applied in MANIFEST_PARSED
    // (startLoad before the manifest parses is a no-op, which would start the
    // snapshot at 0 instead of the dragged time).
    // hls.js surface mirrors the mini preview player (App.tsx) except the
    // buffer/live-sync geometry (see the config below): enableWorker,
    // lowLatencyMode on (LL-HLS part handling), long timeouts, the adblock
    // pLoader, and the live sync knobs. capLevelToPlayerSize is DELIBERATELY
    // absent — the mini preview caps to its panel size, the live popup must
    // keep the stream's source resolution.
    // startLevel: 0 = the LOWEST manifest level — hls.js 1.6.2 sorts levels
    // ascending (dist/hls.mjs: "sort levels from lowest to highest"), so
    // index 0 is the smallest fragment → fastest first frame. MANIFEST_PARSED
    // then pins currentLevel to the quality policy (SOURCE alone, ≤480p ladder
    // with multiple open players) — see applyQualityPolicy.
    const hls = new Hls(buildLiveHlsConfig({ replay, onAdRotation }) as any);
    hlsRef.current = hls;
    // e2e probe hook (same convention as window.__vodripAdSegmentsStripped).
    (window as unknown as { __livePopupHls?: Hls }).__livePopupHls = hls;
    hls.loadSource(src);
    hls.attachMedia(video);
    // hls.js aborts an in-flight fragment inside loadSource(): stopLoad() ->
    // fragmentLoader.abort() (dist/hls.mjs:40363, 10452). The starved watchdog
    // can fire while the quality-pin rung's 3 MB segment is still downloading, which is
    // NOT the zero-request shape that gate exists to repair. Track it so the
    // reload never cuts off the media that is already on its way.
    let fragmentInFlight = false;
    hls.on(Hls.Events.FRAG_LOADING, () => { fragmentInFlight = true; });
    hls.on(Hls.Events.FRAG_LOADED, () => { fragmentInFlight = false; });
    hls.on(Hls.Events.FRAG_BUFFERED, () => { fragmentInFlight = false; });
    hls.on(Hls.Events.ERROR, () => { fragmentInFlight = false; });
    // Reload hooks live in this closure: only it owns `src` and the live hls
    // instance. The freeze watchdog calls the first when the clock freezes
    // WITH buffered data; the fatal/overlay path calls the second when no
    // media element is bound.
    reloadPlaylistRef.current = (reason, at) => {
      if (hlsRef.current !== hls) return;
      if (reason === 'starved' && fragmentInFlight) {
        noteDiag('live', `starved reload skipped: fragment in flight at=${at.toFixed(2)}`);
        return;
      }
      noteDiag('live', `playlist_reload reason=${reason} at=${at.toFixed(2)}`);
      hls.loadSource(src);
      if (at > 0) hls.startLoad(at);
    };
    let noMediaReloads = 0;
    noMediaReloadRef.current = (reason) => {
      if (!liveNoMediaRetryAllowed(noMediaReloads)) {
        noteDiag('live', `no_media_reload exhausted reason=${reason}`);
        return false;
      }
      noMediaReloads += 1;
      noteDiag('live', `no_media_reload #${noMediaReloads} reason=${reason}`);
      const bound = videoRef.current;
      if (bound && hlsRef.current === hls) {
        try { hls.attachMedia(bound); } catch { /* detached element */ }
      }
      hls.loadSource(src);
      return true;
    };
    let networkRetries = 0;
    let mediaRetries = 0;
    // A FATAL LEVEL/MANIFEST LOAD IS NOT A DEAD SESSION, IT IS A STALE URL.
    //
    // hls.js has already exhausted `playlistLoadPolicy` retries when it calls
    // this fatal, and `startLoad()` resumes with the SAME manifest — i.e. the
    // same level URIs. Measured 2026-11-26 (guest lane, YouTube live
    // `@lofigirl`): the player polled level id `49d0e8bf911867b9` and got 502
    // at 18:48:48, 18:49:16 and 18:49:18 while a re-resolved id served the same
    // playlist 622 B in 438 ms. The only client action that picks up the fresh
    // signature is re-fetching the master (`loadSource`), so the ladder below
    // spends its first two moves there instead of on `startLoad`.
    let manifestReloads = 0;
    // STALL RECOVERY, REGISTERED BEFORE ANY BUFFER EXISTS. hls.js raises
    // `bufferStalledError` NON-fatal once per stall period (BufferController
    // ._reportStall, after `detectStallWithCurrentTimeMs` 1 250 ms of an
    // unmoving clock) and only escalates to `fatal` after its own nudge ladder
    // (3 x 0.1 s) fails — seconds of frozen picture later. The popup's ERROR
    // switch below returns early on every non-fatal event, so that first,
    // cheap signal had NO recovery on this path; the only reaction was the
    // fatal, which sought to `hls.liveSyncPosition` = `edge - targetduration`
    // ≈ 6 s BACKWARDS. This handle reacts to the stall when hls.js names it
    // and lands FORWARD, keeping the cushion the next fetch needs.
    const stallRecovery = attachLiveStallRecovery(hls as unknown as {
      on(e: string, l: (e: string, d: { fatal?: boolean; details?: string }) => void): void;
      off(e: string, l: (e: string, d: { fatal?: boolean; details?: string }) => void): void;
    }, {
      getMedia: () => videoRef.current as unknown as LiveStallMedia | null,
      isUserPaused: () => userPausedRef.current,
      onRecovered: (info) => {
        // The recovery owns the clock now: stamp the governor's seek spacing so
        // its next tick cannot immediately seek again, and clear the fatal
        // escalation window (a recovery IS the successful recovery).
        lastSeekMsRef.current = Date.now();
        stallGuardRef.current = { at: 0, count: 0 };
        noteDiag('note', `stall_recovery ${info.detail} fatal=${info.fatal}`
          + ` ${info.fromSec.toFixed(2)}->${info.toSec.toFixed(2)} (+${info.gainedSec.toFixed(2)}s)`);
        console.info('[live] stall-recovery', info.detail, info.fromSec.toFixed(2), '->', info.toSec.toFixed(2));
      },
    });
    // One-shot live-start edge placement (see liveStartPlacement): hls.js
    // starts at `edge - TARGETDURATION`, and these playlists advertise 6 s
    // while their segments are 2 s.
    let startPlaced = startPos >= 0;

    hls.on(Hls.Events.MANIFEST_PARSED, () => {
      // CLIENT TIMELINE (measured 2026-11-11, §190.3/§190.5): the server's own
      // lines account for ~1 s of a 2.7 s live `meta` on Kick, so the remaining
      // 1.7 s can only be named from inside the popup. Marks, not logs: a mark
      // costs microseconds and the e2e harness reads them back with
      // `performance.getEntriesByType('mark')`.
      performance.mark('vodrip:preview:manifest');
      if (modeRef.current === 'live') {
        // Quality: keep ORIGINAL hls.levels indices. Twitch/Kick live go up
        // to source (highest manifest level — may exceed 1080p); YouTube live
        // offers exactly the policy ladder 360/720/1080, or 360-only when the
        // session is anonymous (no user cookies).
        // The MENU offers the filterLiveLevels set (YouTube allowHeights
        // policy, 360 floor) while PLAYBACK pins the open-player-count policy:
        // one popup → SOURCE (highest bitrate), several → ≤480p ladder
        // (see qualityLevelForPolicy). startLevel: 0 already picked the lowest
        // level for the first fragment; the policy is a fixed nextLevel pin
        // (autoLevelEnabled off) from here on.
        const isYoutube = sessionPlatformRef.current === 'youtube';
        const { levels: filtered } = filterLiveLevels(
          hls.levels.map((l, i) => ({
            index: i,
            height: l.height || 0,
            bitrate: l.bitrate || 0,
          })),
          isYoutube
            ? { allowHeights: sessionRef.current?.anonymous ? [360] : [360, 720, 1080] }
            : undefined,
        );
        setLevels(filtered.map((l) => ({
          index: l.index,
          // height 0 = the lone source-level media playlist (Twitch usher
          // media playlists carry no RESOLUTION) — label it Auto like the
          // mini preview's previewLevelLabel rather than "0p".
          label: l.height > 0 ? `${l.height}p` : 'Auto',
          height: l.height,
        })));
        // DEFERRED quality pin — see armQualityPin: applying the policy
        // level here switches while the live-edge buffer is ~1-2s deep and
        // stalls playback ~3s in. The FRAG_BUFFERED handler applies it once
        // the forward buffer is deep; the safety timer covers slow networks.
        //
        // EXCEPT when this session already PLAYED a live level a moment ago (a
        // short replay round-trip): restore it right here. Waiting for the
        // deferred pin means the first frames render at the LOWEST rung and
        // then up-switch, which is the jump the owner reported. The level is
        // known-good for this broadcast, so it is not the risky cold switch the
        // deferral exists for.
        const remembered = lastLiveLevelRef.current;
        let restore = -1;
        if (remembered && hls.levels.length > 0) {
          if (remembered.height > 0) {
            restore = hls.levels.findIndex((l) => (l.height || 0) === remembered.height);
          }
          if (restore < 0 && remembered.idx >= 0 && remembered.idx < hls.levels.length) {
            restore = remembered.idx;
          }
        }
        if (qualityPinTimerRef.current != null) {
          window.clearTimeout(qualityPinTimerRef.current);
          qualityPinTimerRef.current = null;
        }
        if (restore >= 0) {
          hls.nextLevel = restore;
          setCurrentLevel(restore);
          qualityPinArmedRef.current = true;
        } else {
          qualityPinArmedRef.current = false;
          qualityPinTimerRef.current = window.setTimeout(armQualityPin, QUALITY_PIN_SAFETY_MS);
        }
      } else {
        // REPLAY: single-level ENDLIST snapshot — hls.js reports the duration.
        if (Number.isFinite(video.duration)) {
          setSnapshotDuration(video.duration);
          // The snapshot is the platform VOD ONLY when it is the archive source.
          // While it is OUR recording, this duration is the recording's length —
          // it must never touch the rail's scale (that write is what collapsed
          // the slider to a sliver on any channel without a platform VOD).
          if (replaySourceRef.current === 'archive') markVodLength(video.duration);
        }
        if (startPos >= 0) {
          hls.stopLoad();
          hls.startLoad(startPos);
        }
      }
    });

    hls.on(Hls.Events.LEVEL_SWITCHED, (_e, data) => {
      // Guard -1 (auto): ABR switches report -1 and would highlight nothing.
      if (modeRef.current === 'replay') return;
      if (typeof data?.level === 'number' && data.level >= 0) {
        setCurrentLevel(data.level);
        lastLiveLevelRef.current = {
          idx: data.level,
          height: hls.levels[data.level]?.height || 0,
        };
      }
    });

    // Caption clock anchor: every buffered fragment carries its program date
    // time (wall epoch ms) — keep a small (pos → pdt) map so the overlay can
    // be shown against the VIDEO clock instead of on arrival (see
    // captionEpochOf). Frags re-buffer on live-sync seeks / level switches;
    // dedupe by position and cap the list to the newest frags.
    hls.on(Hls.Events.FRAG_BUFFERED, (_e, data) => {
      const frag = data?.frag;
      if (!frag) return;
      if (!performance.getEntriesByName('vodrip:preview:frag', 'mark').length) {
        performance.mark('vodrip:preview:frag');
      }
      // FRESH LIVE START, ONE PLACEMENT: trust the BUFFER, not the playlist's
      // advertised TARGETDURATION. MEASURED 2026-11-24: IVS and Twitch both
      // advertise 6 s and publish 2 s segments, so hls.js's own start sits 6 s
      // back while 2 s of runway is all playback needs — the owner reads that
      // as "16 s behind instead of 5". This fires on the first FRAG_BUFFERED
      // that leaves `minBuffer` seconds of REAL buffered media ahead, so the
      // seek never lands on a dry playhead.
      if (!startPlaced && modeRef.current === 'live') {
        const v = videoRef.current;
        if (v) {
          let seekEnd: number | null = null;
          try {
            const s = v.seekable;
            seekEnd = s && s.length ? s.end(s.length - 1) : null;
          } catch {
            seekEnd = null;
          }
          const target = liveStartPlacement({
            currentTime: v.currentTime,
            forwardBufferSec: forwardBufferSec(v),
            seekableEnd: seekEnd,
          });
          if (target != null) {
            startPlaced = true;
            console.info('[live] start-placement', Math.round((target - v.currentTime) * 1000) / 1000);
            v.currentTime = target;
            lastSeekMsRef.current = Date.now();
          }
        }
      }
      const pos = frag.start;
      // Deferred quality-pin arming (live only): once the forward buffer
      // crosses the safety cushion, the policy level can switch without
      // stalling the live edge (see armQualityPin). Runs even without a PDT
      // anchor (the anchor path below may skip the frag).
      if (modeRef.current === 'live' && typeof pos === 'number' && Number.isFinite(pos)) {
        const v = videoRef.current;
        const dur = typeof frag.duration === 'number' ? frag.duration : 0;
        if (v && !qualityPinArmedRef.current && pos + dur - v.currentTime >= QUALITY_PIN_BUFFER_SEC) {
          armQualityPin();
        }
      }
      // Re-parse the raw PDT tag (UTC-default, same base as the backend's
      // caption times) instead of trusting hls.js's local-zone Date.parse
      // — naive PDTs would drift the anchor clock by the user's UTC offset.
      const pdt = parsePdtEpochSec(
        frag.rawProgramDateTime,
        typeof frag.programDateTime === 'number' ? frag.programDateTime : null,
      );
      if (typeof pos !== 'number' || !Number.isFinite(pos) || !Number.isFinite(pdt)) return;
      const anchors = pdtAnchorsRef.current;
      const existing = anchors.findIndex((a) => a.pos === pos);
      // `dur` is what dates the NEWEST PUBLISHED segment end — the protocol
      // floor the 5 s ceiling is measured against (see liveDelay).
      const dur = typeof frag.duration === 'number' && frag.duration > 0 ? frag.duration : 0;
      if (existing >= 0) anchors[existing] = { pos, pdt, dur };
      else anchors.push({ pos, pdt, dur });
      if (anchors.length > CAPTION_MAX_PDT_ANCHORS) {
        anchors.splice(0, anchors.length - CAPTION_MAX_PDT_ANCHORS);
      }
    });

    // DO NOT PAINT AN ERROR OVER A STREAM THAT IS PLAYING.
    //
    // Measured 2026-11-01 (tmp/soak-live2.mjs, 40 s, Twitch live tile): with
    // §142's clear-on-timeupdate in place the banner paints, clears on the next
    // advance, and PAINTS AGAIN on the next fatal 5188 ERR / 7237 clear / 8259
    // ERR - a red flash the user reads as "this preview keeps failing" while
    // the video plays under it. The clear is the wrong place to be tolerant:
    // the message itself is a claim that playback is broken, so it must not be
    // made while the clock is moving. A stall, a black element or a paused one
    // still gets the message, because that is the case where it is true.
    //
    // AND AN ERROR THAT SELF-HEALS IN UNDER A SECOND MUST NOT BE SHOWN AT ALL.
    //
    // The fatal is raised when a segment fetch dies, but hls.js then retries
    // and the picture is back in 400-800 ms (the measured session recreate:
    // worst black 404-824 ms across eight runs). Painting on the fatal itself
    // showed a red banner over a stream that recovered, so the claim is
    // DEBOUNCED: if the clock has not moved within ERROR_PAINT_DELAY_MS, the
    // playback really is stuck and the message is true; if it moves first, the
    // timeupdate proof cancels the pending paint and the user never sees it.
    const isAdvancingNow = () => {
      const v = videoRef.current;
      const adv = lastAdvanceRef.current;
      return !!v && !v.paused && v.readyState >= 2
        && adv.ct > 0 && Math.abs(v.currentTime - adv.ct) <= 1.5
        && Date.now() - adv.at < 1500;
    };
    const paintPlaybackError = () => {
      // The first-frame watchdog is about a preview that never started; that
      // question is answered now, not 1.2 s from now.
      clearFirstFrameWatchdog();
      if (isAdvancingNow()) {
        console.warn('[live-player] fatal while playback advances - overlay suppressed');
        return;
      }
      if (errorPaintTimerRef.current != null) window.clearTimeout(errorPaintTimerRef.current);
      errorPaintTimerRef.current = window.setTimeout(() => {
        errorPaintTimerRef.current = null;
        if (isAdvancingNow()) {
          console.warn('[live-player] fatal self-healed inside the paint delay - overlay suppressed');
          return;
        }
        // NO MEDIA arm: a session with no element bound is not a dead stream.
        // Re-fetch the playlist a bounded number of times instead of telling
        // the viewer playback failed on the first fatal.
        if (!liveMediaBound(hlsRef.current, videoRef.current)
          && noMediaReloadRef.current?.('hls_fatal')) return;
        noteDiag('note', 'overlay=hls_fatal');
        timingRef.current?.mark('overlay_paint', 'hls_fatal');
        setError(t('Live playback failed — try again'));
        setLoading(false);
        markPreviewError();
      }, ERROR_PAINT_DELAY_MS);
    };
    hls.on(Hls.Events.ERROR, (_e, data) => {
      // THE LIVE PATH HAD NO TRACE AT ALL (measured 2026-11-12): App.tsx, the
      // api client and previewPlayerUtils all call noteDiag, but this popup —
      // the one surface that owns the live hls.js instance — did not. So a
      // live "buffering"/"failed" click left `preview_failed open_ms=60003`
      // and nothing under it, which is exactly the owner's complaint ("this
      // ALL should be in our LOGS so you make sure what happened"). Record
      // every hls.js error, fatal or not, with the fields needed to name it.
      noteDiag(
        data?.type === Hls.ErrorTypes.MEDIA_ERROR ? 'media_error' : 'hls_error',
        `${data?.fatal ? 'FATAL ' : ''}${data?.type || '?'}/${data?.details || '?'}`
          + ` http=${(data?.response as { code?: number } | undefined)?.code ?? '-'}`
          + ` url=${String(data?.url || data?.frag?.url || '').slice(0, 70)}`
          + ` buf=${(() => {
            try {
              const b = videoRef.current?.buffered;
              return b && b.length ? `${b.start(b.length - 1).toFixed(1)}-${b.end(b.length - 1).toFixed(1)}` : '-';
            } catch { return '-'; }
          })()}`,
      );
      // THE OPTIONAL REPLAY SNAPSHOT IS NOT MEDIA. The popup probes this URL
      // itself after the first frame; a channel with no in-progress archive
      // answers 404 BY CONTRACT and the rail stays off. An hls.js error that
      // carries this id must never enter the fatal ladder: it is not a
      // segment, so it must not paint "Live playback failed" or offer Retry
      // while the live clock keeps advancing.
      if (String(data?.url || data?.frag?.url || '').includes('id=replay-playlist')) {
        noteDiag('note', 'replay snapshot error - rail off, not a playback fatal');
        return;
      }
      // Confirmed-missing channel (Kick/YouTube): the live master URL proxies
      // to a 404 when the channel id/slug has no playable stream — the channel
      // doesn't exist, not a transient blip. Surface the centered channel-name
      // input instead of advancing the fallback chain or showing retry.
      if (modeRef.current === 'live'
        && data?.type === Hls.ErrorTypes.NETWORK_ERROR
        && (data.response as { code?: number } | undefined)?.code === 404
        && (sessionPlatformRef.current === 'kick' || sessionPlatformRef.current === 'youtube')) {
        setNotFound(true);
        setLoading(false);
        setError(null);
        markPreviewError();
        return;
      }
      // Stall guard (live only): hls.js 1.6.2 reports a stall as
      // BUFFER_STALLED_ERROR — NON-fatal once per stall period (hls.js
      // nudges and retries first), then fatal if the nudges fail. A
      // transient <1s jitter must NOT advance to the next entry (that
      // deletes the session, kills the player, and restarts a different
      // channel at its live edge).
      //
      // THE FORWARD RECOVERY IS THE FIRST MOVE, AND IT RUNS ON THE NON-FATAL
      // SIGNAL TOO (see the attachLiveStallRecovery wiring above). This branch
      // therefore no longer seeks to `hls.liveSyncPosition`: that value is
      // `edge - targetduration` ≈ 6 s BEHIND the playhead, i.e. into the very
      // region that just stalled, and the seek itself drops whatever buffer was
      // left. `recover()` is idempotent inside its own minimum gap, so a fatal
      // that arrives right after the non-fatal recovery is a no-op here rather
      // than a second, backward jump. Only a stall that CANNOT be moved out of
      // (no buffered hole, no seekable runway — the stream really is dead)
      // escalates, and only on the repeat inside the window.
      if (modeRef.current === 'live' && data?.fatal === true
        && data?.details === Hls.ErrorDetails.BUFFER_STALLED_ERROR) {
        const now = Date.now();
        // A user pause is not a stall: never move the clock under a frozen
        // picture and never hop entry while it is deliberately frozen.
        if (videoRef.current?.paused && userPausedRef.current) return;
        const g = stallGuardRef.current;
        const withinWindow = now - g.at < 2000;
        if (stallRecovery.recover(String(data?.details || 'bufferStalledError'), true)) return;
        if (withinWindow && g.count >= 1) {
          if (tryAdvanceEntry()) return;
        } else if (withinWindow) {
          stallGuardRef.current = { at: now, count: g.count + 1 };
          if (tryAdvanceEntry()) return;
        } else {
          stallGuardRef.current = { at: now, count: 1 };
          return;
        }
      }
      const liveStallNetwork = modeRef.current === 'live' && data?.fatal === true
        && data?.type === Hls.ErrorTypes.NETWORK_ERROR;
      // A fatal segment fetch does NOT mean the picture stopped: the element
      // keeps decoding buffered media while hls.js retries. The old immediate
      // tryAdvanceEntry() deleted this session and rebuilt the player for a
      // gap the viewer never saw. A still-decoding stream returns here; a
      // genuinely dead one falls through to the bounded retry ladder, whose
      // last resort (below) advances the entry.
      if (liveStallNetwork && livePlaybackHealthy() && !liveStarvedSnapshot()) return;
      // A NON-FATAL ERROR IS HLS.JS'S OWN BUSINESS, AND REACTING TO IT COSTS A
      // FULL SESSION RECREATE.
      //
      // Measured 2026-11-01 (temporary diagnostic on the handler, 32 s soak):
      // every error reaching this switch carried `fatal=false`
      // (`networkError/aborted` and `mediaError/bufferStalledError`, both
      // recoverable and both retried INSIDE hls.js), and the retry counters
      // below escalated them anyway:
      //
      //   7224 fatal=false netR=0   -> startLoad
      //   7532 fatal=false netR=1   -> startLoad
      //   7532 fatal=false bufferStalled
      //   7536 fatal=false netR=2   -> recreateSessionInvisible (new blob)
      //
      // The recreate cost 3.4 s of frozen picture with an EMPTY buffer
      // (`STALL3S buf=[]`), which is the owner's "+25 s frozen forever" shape.
      // Only `data.fatal` means "hls.js has given up"; the rest is handled by
      // the library and by the stall guard, so it returns here.
      if (data?.fatal === false) return;
      // Same retry wiring as the mini preview player: bounded network retries
      // (resume near the current position), media error recovery, then error.
      switch (data.type) {
        case Hls.ErrorTypes.NETWORK_ERROR:
          // CHEAP RETRY FIRST, THEN the invisible session recreate.
          //
          // This used to recreate on the FIRST fatal network error, because a
          // stale usher/master token cannot be fixed by startLoad. But most
          // fatals on a live preview are ONE segment/playlist fetch failing
          // under load, and a recreate is a full teardown: measured 2026-10-31
          // against @Mandiocaa/live, a single fatal at +15.5 s blacked the
          // player out for ~1 s and resumed 3.4 s BEHIND the live position
          // (session re-resolve + new manifest + first frame). Two quick
          // startLoad retries cost ~300-600 ms, keep the same session and the
          // same position, and still escalate to the recreate when the token
          // really is dead - which is what the second fatal proves.
          if (networkRetries < 2) {
            networkRetries += 1;
            // A MANIFEST RELOAD IS STRICTLY BETTER THAN `startLoad` FOR A
            // *PLAYLIST* FAILURE: it re-fetches the master, so the level URIs
            // are the ones the backend just re-signed, while `startLoad` asks
            // for the URIs that already failed. The debounced paint is what
            // makes this safe — a reload that lands inside ERROR_PAINT_DELAY_MS
            // never paints.
            if (manifestReloads < 2) {
              manifestReloads += 1;
              const at = videoRef.current?.currentTime ?? 0;
              window.setTimeout(() => {
                if (hlsRef.current !== hls) return;
                noteDiag('reload', `manifest_reload #${manifestReloads} after ${data?.details || '?'}`);
                hls.loadSource(src);
                if (at > 0) hls.startLoad(at);
              }, networkRetries * 300);
              break;
            }
            window.setTimeout(() => {
              if (hlsRef.current !== hls) return;
              const t = videoRef.current?.currentTime;
              hls.startLoad(t && t > 0 ? t : -1);
            }, networkRetries * 300);
            break;
          }
          if (modeRef.current === 'live' && !silentRecreateDoneRef.current) {
            silentRecreateDoneRef.current = true;
            recreateSessionInvisible();
            break;
          }
          if (networkRetries < 4) {
            networkRetries += 1;
            window.setTimeout(() => {
              if (hlsRef.current !== hls) return;
              const t = videoRef.current?.currentTime;
              hls.startLoad(t && t > 0 ? t : -1);
            }, networkRetries * 1000);
            break;
          }
          // Only after the cheap retries AND the one per-popup session
          // recreate are spent is this entry really dead. A transient gap
          // must never swap channels (that POSTs a new session at a different
          // live edge and is what the owner reads as a rebuild/freeze).
          if (modeRef.current === 'live' && tryAdvanceEntry()) break;
          paintPlaybackError();
          break;
        case Hls.ErrorTypes.MEDIA_ERROR:
          if (mediaRetries < 1) {
            mediaRetries += 1;
            hls.recoverMediaError();
            break;
          }
          paintPlaybackError();
          break;
        default:
          paintPlaybackError();
          break;
      }
    });

    if (startPos >= 0 && modeRef.current !== 'replay') hls.startLoad(startPos);
    else if (modeRef.current !== 'replay') hls.startLoad();
  }, [destroyHls, onAdRotation, clearRetry, clearFirstFrameWatchdog, markPreviewError, tryAdvanceEntry, recreateSessionInvisible, armQualityPin, livePlaybackHealthy]); // maybeTuneCaptionLiveSync removed — only called from a separate useEffect, never inside createHlsPlayer; including it caused CC toggle to cascade into HLS player destroy/recreate

  // Cleanup player on unmount
  const cleanup = useCallback(() => {
    if (clipNoticeTimerRef.current != null) {
      window.clearTimeout(clipNoticeTimerRef.current);
      clipNoticeTimerRef.current = null;
    }
    if (controlsHideTimerRef.current != null) {
      window.clearTimeout(controlsHideTimerRef.current);
      controlsHideTimerRef.current = null;
    }
    abortRef.abort();
    destroyHls();
    const sid = sessionIdRef.current;
    if (sid) {
      apiDelete(`/api/preview/session/${sid}`).catch(() => {});
      sessionIdRef.current = null;
    }
    sessionRef.current = null;
    if (videoRef.current) {
      videoRef.current.src = '';
      videoRef.current.load();
    }
  }, [abortRef, destroyHls]);

  // Close handler
  const handleClose = useCallback(() => {
    cleanup();
    onClose();
  }, [cleanup, onClose]);

  /** RETRY this live stream only — delete any stale session and re-run the
   *  mount effect end-to-end (live has a single stage: create + attach). */
  const retryPreview = useCallback(() => {
    const ctx = previewRetryRef.current;
    if (!ctx) return;
    setError(null);
    setNotFound(false);
    previewRetryingRef.current = true;
    const sid = sessionIdRef.current;
    if (sid) {
      void apiDelete(`/api/preview/session/${sid}`).catch(() => {});
      sessionIdRef.current = null;
    }
    setRetryTick((t) => t + 1);
  }, []);

  // Create preview session on mount — one run per entry: advancing a fallback
  // changes activeEntry.url, which re-runs this effect; cleanup aborts the
  // in-flight POST and destroys the hls instance, so the switch never leaks.
  // Retries up to LIVE_SESSION_MAX_RETRIES with exponential backoff on any
  // error (not just AbortError), and consumes a pre-warmed session from
  // liveSessionPrefetchRef when available.
  useEffect(() => {
    // Chat-only open: no session, no hls.js, no bytes — the popup is a chat
    // window until playback is requested (see `armed`).
    if (!armed) return;
    let cancelled = false;
    // Start the hls.js chunk load in parallel with the session POST — the
    // ~900KB dynamic import used to sit on the playback critical path
    // (App.tsx also preloads it when the Channels tab renders; this covers
    // any other open path and makes the two fetches overlap instead of
    // chaining).
    void import('hls.js').catch(() => {});

    (async () => {
      sessionPendingRef.current = true;
      // Pre-loop setup: invisible recreate / loading state, body construction
      if (invisibleRecreateRef.current) {
        invisibleRecreateRef.current = false;
      } else {
        setLoading(true);
      }
      setError(null);
      setNotFound(false);
      const body: {
        url: string;
        is_live: boolean;
        headers?: Record<string, string>;
        platform?: string;
        vod_url?: string;
      } = { url: activeEntry.url, is_live: true };
      if (activeEntry.headers) body.headers = activeEntry.headers;
      if (activeEntry.platform) body.platform = activeEntry.platform;
      // The DVR rail needs a KICK.COM URL to learn the channel slug from: Kick
      // serves live video from `playback.live-video.net`, so the master URL
      // carries no slug and the backend answered "no archive" for every Kick
      // channel (measured 2026-11-15). `vodUrl` is only present when the
      // channel's list already enumerated a VOD; otherwise the channel page is
      // the right thing to send — the backend treats a non-VOD URL as "resolve
      // by slug" rather than failing.
      const archiveHint = vodUrl ?? channelSlug ?? undefined;
      if (archiveHint) body.vod_url = archiveHint;

      // Consume a pre-warmed session (strip warm or channel hover) for this
      // URL and skip the entire retry loop — the create is already resolved or
      // on the wire, so the click pays only its remaining time.
      const prefetchKey = livePrefetchKey(activeEntry.url);
      const slot = liveSessionPrefetchRef?.current.get(prefetchKey);
      if (slot !== undefined) {
        liveSessionPrefetchRef!.current.delete(prefetchKey);
        if (!livePrefetchUsable(slot)) {
          // Older than the TTL: the signed master inside it has expired, and
          // hls.js would attach it and never paint (measured 2026-11-23:
          // readyState 0 + NETWORK_LOADING for 15 s with no error). Release the
          // server slot and create fresh — the click's own create is the
          // expensive-but-working path.
          const stale = slot.value;
          if (!(stale instanceof Promise)) {
            apiDelete(`/api/preview/session/${stale.session_id}`).catch(() => {});
          }
        } else {
          let prefetched: PreviewSessionResponse | null = null;
          try {
            prefetched = slot.value instanceof Promise ? await slot.value : slot.value;
          } catch {
            prefetched = null;
          }
          if (cancelled) return;
          if (prefetched) {
            try {
              await handleLiveSessionSuccess(prefetched, cancelled);
            } catch (err) {
              if (cancelled) return;
              setError(err instanceof Error ? err.message : t('Failed to start live stream'));
              setLoading(false);
              markPreviewError();
            }
            return;
          }
          // The warm failed or was cancelled: fall through to the normal create.
        }
      }

      // Normal flow: POST /api/preview/live with per-attempt stall guard
      // and exponential backoff on failure.
      for (let attempt = 0; attempt <= LIVE_SESSION_MAX_RETRIES; attempt++) {
        if (cancelled) return;
        const controller = new AbortController();
        const stallTimer = window.setTimeout(() => controller.abort(), SESSION_STALL_MS);
        try {
          const res = await apiPost<PreviewSessionResponse>('/api/preview/live', body, { signal: controller.signal });
          window.clearTimeout(stallTimer);
          if (cancelled) {
            if (res?.session_id) apiDelete(`/api/preview/session/${res.session_id}`).catch(() => {});
            return;
          }
          if (!res) {
            if (tryAdvanceEntry()) return;
            // Live create never answered: the deadline was spent before first
            // output, session stage. The wording comes from the table.
            const deadline = previewDeadlineVerdict({ stage: 'session', firstOutputArrived: false });
            setError(t(deadline.messageKey));
            setLoading(false);
            markPreviewError();
            return;
          }
          await handleLiveSessionSuccess(res, cancelled);
          return; // success — exit the loop
        } catch (err) {
          window.clearTimeout(stallTimer);
          if (cancelled) return;
          // A permanent verdict (404/403/410, removed/members-only text) will
          // never succeed on a retry - and retrying it is what kept the black
          // box on screen. Fail fast with the real message.
          if (attempt < LIVE_SESSION_MAX_RETRIES && !isPermanentPreviewFailure(err)) {
            // Delete stale session if one was created
            if (sessionIdRef.current) {
              void apiDelete(`/api/preview/session/${sessionIdRef.current}`).catch(() => {});
              sessionIdRef.current = null;
            }
            await new Promise((r) => setTimeout(r, Math.pow(2, attempt) * 1000));
            continue;
          }
          // All retries exhausted
          if (tryAdvanceEntry()) return;
          const stalled = err instanceof DOMException && err.name === 'AbortError';
          setError(stalled
            ? t('Live session is taking too long to start')
            : (err instanceof Error ? err.message : t('Failed to start live stream')));
          setLoading(false);
          markPreviewError();
          return;
        }
      }
    })();

    /** Shared success path: set session state, warm rail, attach player. */
    async function handleLiveSessionSuccess(
      res: PreviewSessionResponse,
      isCancelled: boolean,
    ): Promise<void> {
      sessionPendingRef.current = false;
      if (isCancelled) {
        if (res?.session_id) apiDelete(`/api/preview/session/${res.session_id}`).catch(() => {});
        return;
      }
      if (!res) {
        if (tryAdvanceEntry()) return;
        // Same stall as the live create loop: no response, session stage, spent
        // before first output. Identical text through the same table.
        const deadline = previewDeadlineVerdict({ stage: 'session', firstOutputArrived: false });
        setError(t(deadline.messageKey));
        setLoading(false);
        markPreviewError();
        return;
      }

      sessionIdRef.current = res.session_id;
      sessionRef.current = res;
      setSessionTick((t) => t + 1);
      sessionPlatformRef.current = (activeEntry.platform || '').toLowerCase();
      // A new session is a new broadcast: the rail's scale starts over, and the
      // body's own archive length is its first (authoritative) measurement.
      // The previous session's server clock is not this broadcast's clock.
      setVodMeasured(null);
      setVodStartAnchorWall(null);
      serverNowRef.current = null;
      serverClockOffsetRef.current = null;
      delaySamplesRef.current = [];
      markVodLength(res.archive_duration ?? 0);

      // Warm the LIVE rail: the backend resolves the DVR archive lazily on
      // this snapshot request (off the playback critical path), so fetch it
      // unconditionally and sum its EXTINF durations — the rail then spans
      // the whole broadcast from the start instead of sitting at 1s until
      // the first REPLAY switch. No archive → the request 404s and the rail
      // stays off (same as a live stream with no DVR).
      // MEASURED 2026-10-26 (real browser, own network timeline): with no DVR
      // archive this request costs 2,756 ms to return 404 - the most expensive
      // single request on the click path, more than preview/live (1,464 ms) or
      // master.m3u8 (1,993 ms) - because the backend resolves the archive
      // UPSTREAM only to discover there is none. It used to fire before the
      // player attached, inside the exact window the owner waits in. It now
      // runs after playback actually starts (or 4s later if it never does), so
      // a negative answer can no longer queue ahead of the first frame.
      let archiveProbeStarted = false;
      const probeLiveArchive = () => {
        if (archiveProbeStarted || isCancelled) return;
        archiveProbeStarted = true;
        fetch(replaySnapshotUrl(res.session_id))
          .then((r) => { noteDiag('note', `replay_probe http=${r.status}`); return r.ok ? r.text() : ''; })
          .then((text) => {
            if (isCancelled) return;
            const total = parsePlaylistTotalSec(text);
            if (total > 0) {
              markVodLength(total);
              archiveReadyRef.current = true;
              setArchiveReady(true);
            }
          })
          .catch(() => {});
      };

      const src = directApiUrl(res.master_url || res.playback_url);
      // Attach player to video element
      const video = videoRef.current;
      if (!video) {
        // NO MEDIA arm (2026-11-27 live#2): the session resolved but there is
        // no element to bind yet (chat→watch hand-off / unmount during POST).
        // The old `setLoading(false); return;` left a source-less element and
        // then the fatal overlay. Re-run the playlist load on a BOUNDED
        // schedule instead of giving up on the first miss.
        let attempts = 0;
        const reattachWhenBound = () => {
          if (isCancelled) return;
          if (!videoRef.current) {
            attempts += 1;
            if (!liveNoMediaRetryAllowed(attempts)) {
              noteDiag('live', 'no_media_reload exhausted reason=session_success');
              setLoading(false);
              return;
            }
            window.setTimeout(reattachWhenBound, 120);
            return;
          }
          noteDiag('live', `no_media_reload #${attempts + 1} reason=session_success`);
          void createHlsPlayer(src, -1);
        };
        window.setTimeout(reattachWhenBound, 120);
        return;
      }
      // The archive probe rides the first real playback, never the click.
      video.addEventListener('playing', probeLiveArchive, { once: true });
      window.setTimeout(probeLiveArchive, 4000);
      // Live sessions return playback_url == master_url (both .m3u8) — decide by kind, not presence.
      const isHls = res.kind === 'hls' || !!src && src.includes('.m3u8');
      if (src && !isHls) {
        // Progressive stream
        video.src = src;
        video.addEventListener('loadedmetadata', () => { setLoading(false); clearRetry(); }, { once: true });
        video.play().catch(() => {});
      } else if (src) {
        await createHlsPlayer(src, -1);
      } else {
        setLoading(false);
      }

      // STARTUP CUSHION: hls.js places the playhead 0.28 s inside the last
      // buffered fragment, so an immediate play() drains that runway on the
      // first 841 ms fetch and stalls (measured 2026-11-20, KAICENAT: rate 1.1x
      // on a 0.28->0.09 s buffer, then a dry `waiting` at ct 26.00). Wait for
      // a real runway, bounded by LIVE_START_MAX_WAIT_MS so a dead CDN shows a
      // spinner for 4 s, never forever.
      const playFrom = performance.now();
      const playWhenCushioned = () => {
        if (isCancelled || !videoRef.current) return;
        const ahead = forwardBufferSec(video);
        if (liveStartReady({ forwardSec: ahead, msSinceStart: performance.now() - playFrom })) {
          if (userPausedRef.current) return;
          video.play().catch(() => {});
          return;
        }
        // DATA IS HERE, THE PLAYHEAD IS IN A HOLE — WAITING BUYS NOTHING.
        // MEASURED 2026-11-26 (`live_no_frame_5s`): `rs=1 net=2 paused=false
        // buf=4-8s`, i.e. seconds of media appended while
        // `forwardBufferAheadSec` reads 0 because the playhead sits in the gap
        // BEFORE the first buffered range. The old code polled this to the 4 s
        // ceiling. A snap onto the range start is free (already appended) and
        // starts the clock, which is what makes the element decode a frame.
        const snap = !userPausedRef.current ? liveStartSnap({
          currentTime: video.currentTime,
          buffered: (() => {
            try {
              const b = video.buffered;
              const ranges: { start: number; end: number }[] = [];
              for (let i = 0; i < b.length; i += 1) ranges.push({ start: b.start(i), end: b.end(i) });
              return ranges;
            } catch { return []; }
          })(),
        }) : null;
        if (snap != null) {
          noteDiag('note', `live_start_snap ${video.currentTime.toFixed(2)}->${snap.toFixed(2)}`
            + ` rs=${video.readyState} buf=${(() => {
              try {
                const b = video.buffered;
                return b && b.length ? `${b.start(0).toFixed(1)}-${b.end(b.length - 1).toFixed(1)}` : '-';
              } catch { return '-'; }
            })()}`);
          video.currentTime = snap;
          video.play().catch(() => {});
          return;
        }
        window.setTimeout(playWhenCushioned, 120);
      };
      playWhenCushioned();
    }

    return () => {
      cancelled = true;
      // Drop this URL's warm entry when the effect did not consume it, so a
      // later open rebuilds instead of awaiting a dead promise.
      liveSessionPrefetchRef?.current.delete(livePrefetchKey(activeEntry.url));
      destroyHls();
    };
  }, [activeEntry.url, activeEntry.headers, activeEntry.platform, vodUrl, abortRef, createHlsPlayer, destroyHls, retryTick, markPreviewError, clearRetry, tryAdvanceEntry, liveSessionPrefetchRef, markVodLength, armed]);

  // Sync transport state from the video element
  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    const bufferingHandle = attachPreviewBufferingListeners(video, (stalling) => {
      // PAUSE IS AUTHORITATIVE (owner report 2026-11-24): a user pause is not
      // a stall. `waiting` still fires on a paused element during a live-sync
      // nudge; the old code painted "Buffering…" over a deliberately frozen
      // picture and the live-sync watchdog then jumped back to the edge.
      if (userPausedRef.current && video.paused) {
        // Never call handle.clearStall() here: it invokes THIS callback with
        // stalling=false → infinite recursion. A late timer lands here too
        // and never paints a spinner while the picture is frozen.
        setBuffering(false);
        return;
      }
      if (stalling && !hasPlayedOnceRef.current) return;
      if (stalling && livePlaybackHealthy()) {
        // The edge's own cadence fired `waiting`, but a frame is still
        // decoded or a real runway is buffered. Clear the pending timer so a
        // late timer cannot blank a healthy picture several seconds later.
        bufferingHandleRef.current?.clearStall();
        setBuffering(false);
        return;
      }
      setBuffering(stalling);
    }, bufferingPaintMsFor(true));
    bufferingHandleRef.current = bufferingHandle;
    const onTimeClearBuffer = () => {
      if (!hasPlayedOnceRef.current) return;
      if (video.readyState >= 3 && !video.paused && video.buffered.length) {
        const ahead = video.buffered.end(video.buffered.length - 1) - video.currentTime;
        if (ahead > 0.15) bufferingHandle.clearStall();
      }
    };
    const onPlay = () => { setPaused(false); userPausedRef.current = false; };
    const onPause = () => {
      setPaused(true);
      // Not user-initiated (live-sync seek interrupted an autoplay promise
      // while buffering, e.g. in a background tab) — resume once data is
      // available, bounded retries.
      if (!userPausedRef.current && hlsRef.current && !video.ended) {
        const resume = (attempt: number) => {
          const v = videoRef.current;
          if (!v || !hlsRef.current || v.ended || userPausedRef.current) return;
          if (v.paused) {
            void v.play().catch(() => {
              if (attempt < 2) window.setTimeout(() => resume(attempt + 1), 400);
            });
          }
        };
        window.setTimeout(() => resume(0), 250);
      }
    };
    const onVolumeChange = () => { setMuted(video.muted); setVolume(video.volume); };
    const onTime = () => {
      // Rail second = seconds from the VOD's first second (see liveRailScale).
      // The ARCHIVE snapshot is 0-based on the platform VOD, so its currentTime
      // already IS a rail second; OUR recording's snapshot is 0-based on its own
      // first second, so it is shifted by where the green zone starts.
      const recStartSec = railScaleRef.current?.green?.startSec ?? 0;
      const fromRecording = modeRef.current === 'replay' && replaySourceRef.current === 'dvr';
      setRailTime(fromRecording ? recStartSec + video.currentTime : video.currentTime);
      // While the VOD replay is loaded its timeline is 0-based on the VOD and
      // its PDT anchors date that second 0 — the ONE real anchor for where the
      // rail starts. Without it the rail's zero is the first measurement's own
      // start (markVodLength), which is the same model minus the publish lag.
      if (modeRef.current === 'replay' && replaySourceRef.current === 'archive') {
        const startWall = liveSessionStartEpoch();
        if (Number.isFinite(startWall)) {
          setVodStartAnchorWall((prev) => (prev != null && Math.abs(prev - startWall) < 2 ? prev : startWall));
        }
      }
      // Caption clock — reveal words from the VIDEO clock. A jump >2 s BACK
      // starts a fresh timeline (no old origin/floor) and replays cached text
      // from the media window instead of re-transcribing it.
      const prevSec = lastCaptionVideoSecRef.current;
      const nowSec = video.currentTime;
      lastCaptionVideoSecRef.current = nowSec;
      if (prevSec > 0 && prevSec - nowSec > 2) captionResetForSeek(nowSec);
      captionClockSync();
    };
    const onDuration = () => {
      if (modeRef.current === 'replay' && Number.isFinite(video.duration)) {
        setSnapshotDuration(video.duration);
        // The archive snapshot's duration IS the VOD's length — the same
        // quantity markVodLength owns. Our recording's duration is not.
        if (replaySourceRef.current === 'archive') markVodLength(video.duration);
      }
    };
    // First-frame timing marker — logs ms from popup open to the first
    // decodable frame (readyState >= 3, unpaused, past t=0). One-shot; the
    // `playing`/`timeupdate` pair covers both the initial start and resume
    // paths without polling.
    const onFirstFrame = () => {
      // §145: report the recreate's own cost BEFORE the popup-wide one-shot
      // below suppresses it — a recreate ends `firstFrameLoggedRef`'s session.
      if (recreateStartRef.current > 0) {
        const rv = videoRef.current;
        if (rv && rv.readyState >= 3 && !rv.paused && rv.currentTime > 0) {
          console.info('[live] recreate-first-frame', Math.round(performance.now() - recreateStartRef.current));
          recreateStartRef.current = 0;
        }
      }
      if (firstFrameLoggedRef.current) return;
      const v = videoRef.current;
      if (!v || v.readyState < 3 || v.paused || !(v.currentTime > 0)) return;
      // CLIENT TIMELINE, last mark: first painted frame (see the mount mark).
      performance.mark('vodrip:preview:frame');
      // THE SPINNER ENDS HERE TOO. `onLoadedData` is the documented clear, but
      // MEASURED 2026-11-24 (owner: "a live demora mais de 3 s"; headless 90 s
      // arm): the element reached rs=4 and advanced while `loading` stayed
      // true, the overlay never came down and the 62 s first-frame watchdog
      // then declared a failure on a playing stream. A decoded, advancing frame
      // is the strongest proof of playback this component has, so it clears the
      // overlay and disarms the watchdog on the spot.
      setLoading(false);
      clearFirstFrameWatchdog();
      firstFrameLoggedRef.current = true;
      console.info('[live] first-frame', Math.round(performance.now() - firstFrameStartRef.current));
      // Ledger row: the click is answered. Carries the diag trace, so a live
      // that took 9 s says WHERE the 9 s went without a reproduction.
      timingRef.current?.markFirstPlayable(
        `live open→frame=${Math.round(performance.now() - firstFrameStartRef.current)}ms`,
      );
    };
    // MANIFEST_PARSED no longer ends the spinner: a manifest is just the
    // playlist facade and its bytes arrive before any decodable frame — a dead
    // upstream thus showed a black player instead of the spinner. Spinner ends
    // on the first DECODED frame (loadeddata) instead.
    const onLoadedData = () => {
      clearFirstFrameWatchdog();
      setLoading(false);
      clearRetry();
    };
    const onMediaError = () => {
      if (!sessionPendingRef.current) failFirstFrameWatchdog();
    };
    const onPlayingMarkPlayed = () => { hasPlayedOnceRef.current = true; };
    // AN ERROR OVERLAY ON A PLAYING VIDEO IS A LIE.
    //
    // Measured 2026-11-01 (tmp/soak-live2.mjs, a Twitch live tile, real
    // Chromium, 45 s): the hls fatal painted "Live playback failed — try
    // again" at +6.8 s and NEVER took it down, while the same popup kept
    // fetching segments every 2 s and its clock advanced for the rest of the
    // run. Whatever recovered the stream (the network retry, hls.js itself)
    // had no way to clear the message, so the user is told the preview failed
    // while they are watching it.
    //
    // Clear it on PROOF of playback — the same predicate the gate uses: not
    // paused, decoding, and the clock ADVANCED since the previous sample. A
    // terminal error cannot coexist with an advancing clock, so this can never
    // hide a real failure; a paused video keeps its message.
    const onTimeRecover = () => {
      const v = videoRef.current;
      if (!v || v.paused || v.readyState < 2) return;
      const ct = v.currentTime;
      const last = lastAdvanceRef.current;
      // `at: 0` marks a BASELINE sample: the clock was seen, but it had not
      // moved yet. Only a real movement (>= 20 ms) counts as proof, so a paused
      // element that reports one timeupdate never looks like playback.
      if (last.ct === 0) {
        lastAdvanceRef.current = { ct, at: 0 };
        return;
      }
      if (ct <= last.ct + 0.02) {
        lastAdvanceRef.current = { ct, at: last.at };
        return;
      }
      lastAdvanceRef.current = { ct, at: Date.now() };
      // PROOF OF PLAYBACK CANCELS A PAINT THAT HAS NOT HAPPENED YET, then takes
      // down one that has. The claim is the same in both directions.
      if (errorPaintTimerRef.current != null) {
        window.clearTimeout(errorPaintTimerRef.current);
        errorPaintTimerRef.current = null;
      }
      setError((current) => (current ? null : current));
      clearRetry();
    };

    // A frozen element stops firing timeupdate, so waiting only for the clock
    // to clear an already-painted overlay leaves it up for the whole stall.
    // `progress` fires when the segment lands, before the next decoded frame.
    const onProgressClearBuffer = () => {
      if (hasPlayedOnceRef.current && livePlaybackHealthy()) bufferingHandle.clearStall();
    };
    const clearFreezeWatchdog = () => {
      if (freezeTimerRef.current != null) {
        window.clearTimeout(freezeTimerRef.current);
        freezeTimerRef.current = null;
      }
    };
    const armFreezeWatchdog = (delayMs = LIVE_FREEZE_RESTART_MS) => {
      if (freezeTimerRef.current != null || modeRef.current !== 'live' || !hasPlayedOnceRef.current) return;
      if (userPausedRef.current && video.paused) return;
      freezeTimerRef.current = window.setTimeout(() => {
        freezeTimerRef.current = null;
        const v = videoRef.current;
        const hls = hlsRef.current;
        if (!v || !hls || modeRef.current !== 'live' || v.paused || userPausedRef.current) return;
        const ahead = forwardBufferSec(v);
        const starved = liveStarvedSnapshot();
        // BUFFERED DATA IS NOT PROOF OF PLAYBACK. The owner's freeze had 34 s
        // buffered and zero requests: hls.js stopped at its load frontier
        // while the element never decoded what it held. Only a MOVING clock
        // clears this watchdog; a frozen one re-fetches the playlist.
        if (ahead != null && ahead > 0.25 && !starved) return;
        if (starved) {
          noteDiag('live', `starved buf=${starved.bufferSec.toFixed(1)}s`
            + ` rs=${starved.readyState} stalled=${starved.frozenMs}ms`);
          reloadPlaylistRef.current?.('starved', v.currentTime);
        }
        // The callback cleared its timer at entry. `waiting` fires once per
        // freeze, so returning here leaves a starved session with NO scheduled
        // request while the element still reports loading. Arm the next check
        // for the rest of the gap - never more often than the restart budget.
        const waitMs = LIVE_FREEZE_RESTART_GAP_MS - (Date.now() - lastFreezeRestartRef.current);
        if (waitMs > 0) {
          armFreezeWatchdog(waitMs);
          return;
        }
        lastFreezeRestartRef.current = Date.now();
        const at = v.currentTime;
        // `startLoad(at)` at a dry playhead is a no-op: hls.js is already
        // loading there. Move INTO buffered media so the next fragment has
        // time to append while the playhead still has frames to decode.
        const seekable = v.seekable;
        const nowMs = performance.now();
        const recovery = liveStallRecoveryTarget({
          currentTime: at,
          buffered: bufferedRanges(v),
          seekableEnd: seekable && seekable.length ? seekable.end(seekable.length - 1) : null,
          recoverBackwardWhenDry: true,
        });
        const strikeAt = freezeStartedAtRef.current;
        if (recovery !== null && recovery < at
          && liveRecoveryAllowed({ now: nowMs, movedAt: lastBackwardSeekMsRef.current, strikeAt })) {
          lastBackwardSeekMsRef.current = nowMs;
          noteDiag('live', `freeze-backward ct=${at.toFixed(2)} -> ${recovery.toFixed(2)} rs=${v.readyState}`);
          try { v.currentTime = recovery; } catch { /* detached element */ }
        }
        noteDiag('note', `live_freeze_recovery restart@${at.toFixed(2)} rs=${v.readyState}`);
        hls.startLoad(v.currentTime);
      }, delayMs);
    };
    const onFreezeWait = () => {
      // A strike begins when the picture stops; the recovery gate reads this to
      // decide whether the previous move already failed at this same freeze.
      if (freezeStartedAtRef.current == null) {
        freezeStartedAtRef.current = performance.now();
      }
      armFreezeWatchdog();
    };
    const onFreezeProgress = () => {
      const v = videoRef.current;
      if (!v) return;
      const ahead = forwardBufferSec(v);
      const starved = liveStarvedSnapshot();
      const adv = lastAdvanceRef.current;
      const moving = adv.ct > 0 && Math.abs(v.currentTime - adv.ct) < 1.5 && Date.now() - adv.at < 1500;
      // A frozen clock with data in hand is NOT progress — clearing the
      // strike here is what left the 34 s-buffered freeze unrepaired.
      if (!starved && ((ahead != null && ahead > 0.25) || moving)) {
        // Media is flowing: the strike is over, so the next one is not a retry
        // of this one and must respect the full rate limit again.
        freezeStartedAtRef.current = null;
        clearFreezeWatchdog();
      }
    };
    video.addEventListener('play', onPlay);
    video.addEventListener('pause', onPause);
    video.addEventListener('volumechange', onVolumeChange);
    video.addEventListener('timeupdate', onTime);
    video.addEventListener('durationchange', onDuration);
    video.addEventListener('timeupdate', onTimeClearBuffer);
    video.addEventListener('progress', onProgressClearBuffer);
    video.addEventListener('timeupdate', onTimeRecover);
    video.addEventListener('playing', onPlayingMarkPlayed);
    video.addEventListener('error', onMediaError);
    video.addEventListener('playing', onFirstFrame);
    video.addEventListener('timeupdate', onFirstFrame);
    video.addEventListener('canplay', onPlayingMarkPlayed);
    video.addEventListener('waiting', onFreezeWait);
    video.addEventListener('stalled', onFreezeWait);
    video.addEventListener('progress', onFreezeProgress);
    video.addEventListener('timeupdate', onFreezeProgress);
    video.addEventListener('playing', onFreezeProgress);
    video.addEventListener('loadeddata', onLoadedData);
    return () => {
      bufferingHandle.detach();
      clearFreezeWatchdog();
      bufferingHandleRef.current = null;
      video.removeEventListener('play', onPlay);
      video.removeEventListener('pause', onPause);
      video.removeEventListener('volumechange', onVolumeChange);
      video.removeEventListener('timeupdate', onTime);
      video.removeEventListener('durationchange', onDuration);
      video.removeEventListener('playing', onPlayingMarkPlayed);
      video.removeEventListener('playing', onFirstFrame);
      video.removeEventListener('error', onMediaError);
      video.removeEventListener('timeupdate', onFirstFrame);
      video.removeEventListener('timeupdate', onTimeClearBuffer);
      video.removeEventListener('timeupdate', onTimeRecover);
      video.removeEventListener('progress', onProgressClearBuffer);
      video.removeEventListener('canplay', onPlayingMarkPlayed);
      video.removeEventListener('loadeddata', onLoadedData);
      video.removeEventListener('waiting', onFreezeWait);
      video.removeEventListener('stalled', onFreezeWait);
      video.removeEventListener('progress', onFreezeProgress);
      video.removeEventListener('timeupdate', onFreezeProgress);
      video.removeEventListener('playing', onFreezeProgress);
    };
  }, [captionClockSync, captionResetForSeek, clearFirstFrameWatchdog, clearRetry, failFirstFrameWatchdog, liveSessionStartEpoch, markVodLength, livePlaybackHealthy]);

  useEffect(() => {
    clearFirstFrameWatchdog();
    if (!loading) return;
    firstFrameTimerRef.current = window.setTimeout(failFirstFrameWatchdog, FIRST_FRAME_STALL_MS);
    // A SPINNER THAT NEVER PAINTS MUST SAY SO WHILE IT IS STILL SPINNING.
    //
    // Measured 2026-11-12 on the owner's Chrome: a live click wrote
    // `preview_open plat=kick` at 16:07:33 and then NOTHING for the next 60 s,
    // because the only ledger rows were the first frame (never reached) and the
    // 60 s watchdog. A stall that has not resolved by 5 s is already the user's
    // complaint, so record the media state at that point instead of waiting for
    // the verdict — bounded, one row per attempt.
    const interim = window.setTimeout(() => {
      const v = videoRef.current;
      timingRef.current?.mark(
        'live_no_frame_5s',
        `rs=${v?.readyState ?? '-'} net=${v?.networkState ?? '-'}`
          + ` paused=${v?.paused ?? '-'} buf=${(() => {
            try {
              const b = v?.buffered;
              return b && b.length ? `${b.start(b.length - 1).toFixed(1)}-${b.end(b.length - 1).toFixed(1)}` : '-';
            } catch { return '-'; }
          })()}`,
      );
    }, 5_000);
    return () => {
      window.clearTimeout(interim);
      clearFirstFrameWatchdog();
    };
  }, [activeEntry.url, clearFirstFrameWatchdog, failFirstFrameWatchdog, loading, retryTick]);

  /**
   * Ask the server WHY, while the spinner is still up.
   *
   * `FIRST_FRAME_STALL_MS` is 60 s and it was the ONLY way out of the spinner,
   * even when the backend already knew the session could never play: for a live
   * tile whose stream ended inside the cache TTL the prewarm records
   * `live_upstream_error` (403 master / "not currently live" / no output) and
   * `/status` reports it from the first second. Measured 2026-11-01 in the
   * gate: the `live#1` arm sat at "NO MEDIA within 30 s" on exactly such a
   * channel, i.e. 30 s of spinner for an answer the server had already given.
   * Now the popup stops waiting as soon as the server names the cause and shows
   * that sentence in the error UI.
   */
  useEffect(() => {
    if (!loading) return;
    let cancelled = false;
    const timer = window.setInterval(async () => {
      if (cancelled) return;
      const sid = sessionIdRef.current;
      if (!sid) return;
      try {
        const st = await apiGet<{ live_upstream_error?: string; resolve_error?: string }>(
          `/api/preview/session/${sid}/status`,
        );
        const why = (st.live_upstream_error || st.resolve_error || '').trim();
        if (!why || cancelled) return;
        window.clearInterval(timer);
        failFirstFrameWatchdog(why);
      } catch {
        /* a status read that fails is not evidence: keep watching */
      }
    }, 500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [failFirstFrameWatchdog, loading, retryTick]);

  // Track fullscreen state — element-equality like App.tsx and
  // ChannelExplorePopup: this popup only claims fullscreen when IT is the
  // fullscreen element. The old `!!document.fullscreenElement` made the icon
  // and toggle lie whenever the main preview (or another popup) was
  // fullscreen: the button showed "Exit" and clicking exited THAT surface.
  useEffect(() => {
    const onFsChange = () => {
      fsGateRef.current?.sync();
      setIsFullscreen(document.fullscreenElement === popupRef.current);
    };
    document.addEventListener('fullscreenchange', onFsChange);
    return () => document.removeEventListener('fullscreenchange', onFsChange);
  }, []);

  // --- Transport handlers ---
  const togglePlay = useCallback(() => {
    const video = videoRef.current;
    if (!video) return;
    if (video.paused) {
      userPausedRef.current = false;
      noteUserUnpause();
      claimAudioFocus(silenceRef.current);
      video.play().catch(() => {});
    } else {
      userPausedRef.current = true;
      video.pause();
    }
  }, []);

  const toggleMute = useCallback(() => {
    const video = videoRef.current;
    if (!video) return;
    video.muted = !video.muted;
    setMuted(video.muted);
    if (!video.muted) {
      // Unmuting picks this live as the audible preview; the others go quiet.
      noteUserUnpause();
      claimAudioFocus(silenceRef.current);
    }
    if (!video.muted && video.paused && !userPausedRef.current) video.play().catch(() => {});
  }, []);

  const onVolumeChange = useCallback((next: number) => {
    const video = videoRef.current;
    if (!video) return;
    video.volume = next;
    video.muted = next === 0;
    setVolume(next);
    setMuted(next === 0);
    if (next > 0) {
      noteUserUnpause();
      claimAudioFocus(silenceRef.current);
    }
    if (next > 0 && video.paused && !userPausedRef.current) video.play().catch(() => {});
  }, []);

  const snapToLiveEdge = useCallback(() => {
    const hls = hlsRef.current;
    const video = videoRef.current;
    if (!video) return;
    // MEASURED 2026-11-15, the bug behind "the LIVE button does not send me to
    // real time": `hls.liveSyncPosition` is `(edge + age) - liveSyncDuration`
    // and hls.js clamps it to `edge - targetduration` (6 s on Twitch/Kick), so
    // the button landed ~6 s behind a playlist that is itself ~3-5 s stale —
    // 9-19 s of real delay, which is exactly the 20 s the owner compared against
    // Twitch. Real time is the NEWEST PLAYABLE MOMENT: the seekable end.
    // (`seekToLiveEdge` was removed in hls.js 1.6.2; `liveSyncPosition` exists
    // but is a serving target, not the edge.)
    let target: number | null = null;
    try {
      const s = video.seekable;
      if (s && s.length > 0) target = s.end(s.length - 1);
    } catch {
      target = null;
    }
    if (target == null) {
      const livePos = hls?.liveSyncPosition;
      if (typeof livePos === 'number' && isFinite(livePos)) target = livePos;
    }
    if (target == null || !isFinite(target)) return;
    // Land a hair inside the last frame rather than exactly on the boundary,
    // which some media stacks resolve to an unbuffered position and stall on.
    video.currentTime = Math.max(0, target - LIVE_EDGE_SEEK_SAFETY_SEC);
    // A manual snap supersedes the governor's own spacing, so a press is always
    // honoured instead of waiting out LIVE_DELAY_SEEK_MIN_GAP_MS.
    lastSeekMsRef.current = Date.now();
    // Real time means real-time speed: a manual snap is not a catch-up, and an
    // explicit press re-arms the rate hold (a user action outranks the ladder).
    if (video.playbackRate !== 1) video.playbackRate = 1;
    rateHoldRef.current = { rate: 1, at: Date.now() };
  }, []);

  // --- DVR mode switching ---
  const switchToReplay = useCallback((sec: number, source: 'archive' | 'dvr' = 'archive') => {
    // defensive guard — clear stale timer from a previous switchToReplay
    // call that didn't reach the interval setup (e.g. early return on !archiveReadyRef).
    if (replayTimerRef.current != null) {
      window.clearInterval(replayTimerRef.current);
      replayTimerRef.current = null;
    }
    if (pendingReplaySeekRef.current != null) {
      window.clearTimeout(pendingReplaySeekRef.current);
      pendingReplaySeekRef.current = null;
    }
    const sid = sessionIdRef.current;
    const video = videoRef.current;
    if (!sid || !video) return;
    // The green zone is OUR recording, which exists even when the channel has no
    // platform VOD to replay; the cyan zone needs that archive.
    if (source === 'dvr' ? !(dvrCovRef.current?.segments) : !archiveReadyRef.current) return;
    replaySourceRef.current = source;
    // A replay is watched at 1x: the live governor's catch-up rate must not
    // leak into it (it would keep "catching up" a snapshot with no live edge).
    if (video.playbackRate !== 1) video.playbackRate = 1;
    rateHoldRef.current = { rate: 1, at: Date.now() };
    // Set the ref synchronously — createHlsPlayer reads modeRef.current and
    // the state effect would not have flushed by the time it runs.
    modeRef.current = 'replay';
    setMode('replay');
    // Keep the live clock for the caption cache: a DVR snapshot has no PDT
    // anchor, so without this the seek cannot ask the backend for the text
    // already transcribed before the jump.
    const liveOrigin = liveSessionStartEpoch();
    replayEpochOriginRef.current = Number.isFinite(liveOrigin)
      ? liveOrigin : Date.now() / 1000 - archiveDurationRef.current;
    // LIVE frag PDT anchors date a different timeline than the 0-based VOD
    // snapshot. Drop them; the replay's own anchors (or a fresh fallback)
    // re-map the clock, and the seek window is served from the caption cache.
    pdtAnchorsRef.current = [];
    captionOriginRef.current = null;
    captionNeedCacheRef.current = { mediaSec: sec };
    setLoading(true);
    setError(null);
    void createHlsPlayer(
      source === 'dvr' ? dvrReplayUrl(sid) : replaySnapshotUrl(sid),
      // The rail speaks VOD seconds. The ARCHIVE snapshot is 0-based on the VOD,
      // so it takes the rail second as-is; OUR recording's snapshot is 0-based
      // on its own first second, so the rail second is shifted by where the
      // green zone starts. Without this a drag inside green played the wrong
      // part of the recording by however far into the broadcast it started.
      Math.max(0, source === 'dvr' ? sec - (railScaleRef.current?.green?.startSec ?? 0) : sec),
    );
    video.play().catch(() => {});
    // Re-snapshot while parked so the rail keeps growing with the broadcast.
    // Lightweight path: reload the snapshot URL on the EXISTING HLS instance
    // instead of destroyHls + createHlsPlayer (which caused a 1-2s stall
    // every 30s). hls.loadSource() re-fetches the manifest and re-parses it
    // without tearing down the player, buffer, or event handlers. The
    // MANIFEST_PARSED handler re-applies replay positioning via startLoad().
    if (replayTimerRef.current != null) window.clearInterval(replayTimerRef.current);
    replayTimerRef.current = window.setInterval(() => {
      const v = videoRef.current;
      const hls = hlsRef.current;
      if (!v || !hls || modeRef.current !== 'replay') return;
      // A user seek is in flight (250ms debounce) — skip this tick or the
      // resnapshot would race against the seek's own loadSource.
      if (pendingReplaySeekRef.current != null) return;
      const sid = sessionIdRef.current;
      if (!sid) return;
      const src: 'archive' | 'dvr' = replaySourceRef.current;
      if (src === 'dvr' ? !(dvrCovRef.current?.segments) : !archiveReadyRef.current) return;
      const pos = Math.max(0, v.currentTime);
      // Cache-bust forces a fresh snapshot: the platform VOD, or the recording
      // that keeps growing while it plays.
      hls.loadSource(src === 'dvr' ? dvrReplayUrl(sid) : replaySnapshotUrl(sid));
      // The MANIFEST_PARSED handler calls startLoad(startPos) with the
      // closure-captured startPos from the INITIAL createHlsPlayer call.
      // For resnapshots we need the CURRENT position — override after parse.
      const HlsCtor = hlsCtorRef.current;
      if (HlsCtor) {
        let landed = false;
        const onParsed = () => {
          if (landed) return;
          landed = true;
          window.clearTimeout(safety);
          hls.off(HlsCtor.Events.MANIFEST_PARSED, onParsed);
          hls.startLoad(pos);
        };
        const safety = window.setTimeout(() => {
          if (!landed) {
            landed = true;
            hls.off(HlsCtor.Events.MANIFEST_PARSED, onParsed);
          }
        }, 10_000);
        hls.on(HlsCtor.Events.MANIFEST_PARSED, onParsed);
      }
    }, REPLAY_RESNAPSHOT_MS);
  }, [createHlsPlayer, replaySnapshotUrl, dvrReplayUrl, liveSessionStartEpoch]);

  const switchToLive = useCallback(() => {
    if (pendingReplaySeekRef.current != null) {
      window.clearTimeout(pendingReplaySeekRef.current);
      pendingReplaySeekRef.current = null;
    }
    const sid = sessionIdRef.current;
    const video = videoRef.current;
    const sess = sessionRef.current;
    if (!sid || !video || !sess) return;
    modeRef.current = 'live';
    setMode('live');
    // Returning from REPLAY is a new caption timeline: the replay's 0-based
    // anchors must not date the live edge.
    pdtAnchorsRef.current = [];
    captionOriginRef.current = null;
    replayEpochOriginRef.current = Number.NaN;
    pendingCaptionsRef.current = [];
    setCaptionLines([]);
    setLoading(true);
    setError(null);
    const src = directApiUrl(sess.master_url || sess.playback_url);
    if (!src) { setLoading(false); return; }
    // NO manual currentTime write here: hls.js already starts a live stream at
    // `liveSyncPosition` (= liveSyncDuration, our 5 s ceiling) and a write this
    // early — before the manifest parses — lands on an empty seekable range and
    // stalls. The governor closes the rest by rate, so switching back to LIVE
    // costs no jump at all.
    lastSeekMsRef.current = Date.now();
    void createHlsPlayer(src, -1);
    video.play().catch(() => {});
  }, [createHlsPlayer]);

  /**
   * DVR seek (rail drag) into a past part of the stream: debounce so a drag
   * does not recreate the hls player on every mousemove, then restart the
   * ENDLIST snapshot load at the target — the smallest robust fast-seek: the
   * snapshot timeline is VOD, hls.js lands on the fragment containing the
   * target (Twitch segments start with keyframes) and only a small buffer
   * (maxBufferLength 6) is fetched before playback resumes.
   */
  const scheduleReplaySwitch = useCallback((sec: number, source: 'archive' | 'dvr' = 'archive') => {
    if (pendingReplaySeekRef.current != null) {
      window.clearTimeout(pendingReplaySeekRef.current);
    }
    pendingReplaySeekRef.current = window.setTimeout(() => {
      pendingReplaySeekRef.current = null;
      switchToReplay(sec, source);
    }, 250);
  }, [switchToReplay]);

  const handleRailChange = useCallback((next: number) => {
    // One scale (see liveRailScale): the rail second is a VOD second, and
    // `liveRailSeekTarget` is the only place that decides what a drag plays —
    // which second, which source, and whether the drag had to be clamped out of
    // the not-yet-published sliver.
    const scale = railScaleRef.current;
    if (!scale) return;
    // The range input already speaks rail seconds; resolveRailSecond is the one
    // place that turns any rail position into what playback does with it.
    const target = resolveRailSecond(scale, next);
    if (mode === 'live') {
      // Dragging back in LIVE mode switches to REPLAY at the dragged position:
      // inside the green zone that is OUR recording, otherwise the platform VOD.
      scheduleReplaySwitch(target.sec, target.source);
      return;
    }
    // A drag inside the zone we are already replaying stays on THIS source
    // (our recording only covers the green range; the VOD covers the rest).
    const wantSource: 'archive' | 'dvr' = replaySourceRef.current === 'dvr' ? 'dvr' : 'archive';
    if (target.source !== wantSource) {
      scheduleReplaySwitch(target.sec, target.source);
      return;
    }
    if (wantSource === 'dvr') {
      // Our recording's snapshot is 0-based on its own first second — inside
      // the loaded snapshot the target can be seeked natively.
      const green = scale.green;
      const recLen = green ? green.endSec - green.startSec : 0;
      if (videoRef.current && target.playSec <= recLen - LIVE_RAIL_CLAMP_BACK_SEC) {
        videoRef.current.currentTime = target.playSec;
      } else {
        scheduleReplaySwitch(target.sec, 'dvr');
      }
      return;
    }
    const { inSnapshot } = replaySeekTarget(target.sec, snapshotDuration);
    if (inSnapshot && videoRef.current) {
      // The archive snapshot is 0-based on the VOD, so the rail second IS the
      // snapshot second — no shift.
      videoRef.current.currentTime = Math.max(0, target.playSec);
    } else {
      scheduleReplaySwitch(target.sec, 'archive'); // past the snapshot edge — re-snapshot and land there
    }
  }, [mode, snapshotDuration, scheduleReplaySwitch]);

  // Element-equality, matching App.tsx / ChannelExplorePopup (the gate's
  // default `(active, el) => active === el`). The old `active != null` exited
  // ANY element's fullscreen: with the main preview fullscreen, the popup's
  // button exited the PREVIEW instead of entering its own fullscreen — the
  // "second click acts like a different fullscreen type" off-by-one.
  const fsGateRef = useRef<FullscreenGate | null>(null);
  if (fsGateRef.current === null) {
    fsGateRef.current = createFullscreenGate(nativeFullscreenAdapter);
  }

  const toggleFullscreen = useCallback(() => {
    const el = popupRef.current;
    if (!el) return;
    fsGateRef.current?.toggle(el);
  }, []);

  // --- Live chat dock toggle ---
  const toggleChat = useCallback(() => {
    // Pinned: the CELL owns the window box and `repinKey` flips on this toggle.
    // Without the guard, closing chat first subtracts the panel width from the
    // size state and the re-pin writes the cell size straight back — one
    // visible shrink/grow per click (the owner's grow/shrink loop).
    if (frameSnapRect) return;
    const next = !chatOpenRef.current;
    chatOpenRef.current = next;
    setChatOpen(next);
    // A floating chat costs the video NOTHING: in a narrow window it overlays
    // the stage, so the box keeps its width.
    if (!chatDockedRef.current) return;
    // Keep the VIDEO at its current width: growing/shrinking the popup by
    // the chat panel width, never stealing pixels from the video area.
    const s = sizeRef.current;
    const maxW = Math.min(window.innerWidth - RESIZE_MARGIN, LIVE_PANEL_MAX_W);
    const w = next
      ? Math.min(maxW, s.w + LIVE_CHAT_PANEL_W)
      : Math.max(LIVE_PANEL_MIN_W, s.w - LIVE_CHAT_PANEL_W);
    if (w !== s.w) {
      // Video width unchanged → aspect height unchanged (aspect-lock holds).
      setSize({ w, h: s.h });
    }
  }, [frameSnapRect]);

  // --- Twitch clip mini-preview (identical to the preview clip buttons) ---
  const showClipNotice = useCallback((msg: string) => {
    setClipNotice(msg);
    if (clipNoticeTimerRef.current != null) window.clearTimeout(clipNoticeTimerRef.current);
    clipNoticeTimerRef.current = window.setTimeout(() => setClipNotice(null), 3500);
  }, []);

  // --- Resize: aspect-locked (video keeps the stream's aspect; chat docks
  //     right of the video, so the video area = popup − chat panel width) ---
  const handleResize = useCallback((e: React.PointerEvent<HTMLDivElement>, edge: ResizeEdge) => {
    // Pinned into a frame cell: the pin owns this window's size, so a resize
    // would immediately be overwritten. The dimmed gutters (frame.css) are the
    // visible reason.
    if (frameSnapRect) return;
    const startSize = { ...sizeRef.current };
    const startPos = { ...posRef.current };
    const viewport = { w: window.innerWidth, h: window.innerHeight };
    const headerH = headerRef.current?.offsetHeight || POPUP_HEADER_EST;
    const chatW = chatOpenRef.current && chatDockedRef.current ? LIVE_CHAT_PANEL_W : 0;
    const maxW = Math.min(viewport.w - RESIZE_MARGIN, LIVE_PANEL_MAX_W);
    const maxH = Math.min(viewport.h - RESIZE_MARGIN, LIVE_PANEL_MAX_H);
    const clamp: LivePanelAspectClamp = {
      minW: LIVE_PANEL_MIN_W,
      minH: LIVE_PANEL_MIN_H,
      maxW,
      maxH,
    };
    const applyPos = (next: PanelSize) => {
      const p = panelPosAfterResize(edge, startPos, startSize, next, viewport);
      posRef.current = p;
      setPosition(p);
    };
    startPanelResizeDrag(e, edge, sizeRef, setSize, {
      panelEl: popupRef.current,
      maxW,
      maxH,
      clampSize: (s) =>
        livePanelSizeFromAspect(edge, startSize, s, videoAspectRef.current, headerH, chatW, clamp),
      onResizeMove: (next) => applyPos(next),
      onResizeEnd: () => applyPos(sizeRef.current),
    });
  }, []);

  // --- Dragging (shared floating-panel primitive) ---
  // Was a bespoke mousedown -> setState -> window mousemove/mouseup path, which
  // is a different mechanism from every other floating window: no pointer
  // capture, a setState per move event, and no way for the frame grid to arm
  // (the grid arms on pointerdown). startFloatingPanelDrag is the repo's
  // shared primitive (pointer capture + rAF-coalesced direct DOM writes +
  // transitions suspended for the gesture), and FrameOverlay now arms from the
  // `data-frame-window` attribute on this root, so body AND header drags snap.
  const dragPointerRef = useRef<{ x: number; y: number; moved: boolean } | null>(null);
  const beginDrag = useCallback((e: ReactPointerEvent<HTMLElement>) => {
    if (isFullscreen) return;
    const t = e.target as HTMLElement;
    if (t.closest('button, input, select, textarea, a, [role="slider"], .live-popup-link, .live-popup-search')) return;
    const el = popupRef.current;
    if (!el) return;
    // A snapped window is released by the same gesture that moves it.
    if (frameSnapRect) onUnsnap?.();
    if (!posRef.current) posRef.current = { x: position.x, y: position.y };
    // Track movement so the click that ends a real drag does not also toggle
    // play/pause (same guard the explore popup uses for its video).
    dragPointerRef.current = { x: e.clientX, y: e.clientY, moved: false };
    const onMove = (ev: PointerEvent) => {
      const p = dragPointerRef.current;
      if (p && Math.hypot(ev.clientX - p.x, ev.clientY - p.y) > 4) p.moved = true;
    };
    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
    // margin 8 = the frame grid's own outer padding, so a window unsnapped
    // from a cell can be placed back anywhere the grid can reach. The live
    // position state is non-nullable, so the helper's null is dropped.
    startFloatingPanelDrag(e, posRef, (p) => { if (p) setPosition(p); }, el, { margin: 8 });
  }, [isFullscreen, frameSnapRect, onUnsnap, position.x, position.y]);

  // Frame snap pin — same shared placement math the explore popup uses. The
  // popup's own left/top/width/height are React-controlled, so the pinned
  // size is written to state too; max-width/max-height land as direct DOM
  // writes that survive re-render.
  useFrameSnapPin({
    el: popupRef.current,
    rect: isFullscreen ? null : frameSnapRect,
    posRef,
    setPos: setPosition,
    fit: (inner) => {
      // FILL the cell. This used to be Math.min(inner.w, sizeRef.current.w),
      // i.e. a window smaller than the cell stayed smaller than the cell - which
      // is exactly the report "dragging a panel into a frame layout should make
      // it the size of the whole layout". The window box is not the video box:
      // the <video> keeps its own aspect inside it, so filling the cell cannot
      // distort the picture.
      return { w: Math.max(1, inner.w), h: Math.max(1, inner.h) };
    },
    // React bails out on Object.is, so a fresh {w,h} is a NEW state even when
    // the cell did not change: every re-pin re-rendered the popup and rewrote
    // its geometry, which is the visible grow/shrink churn. Keep the previous
    // object when the numbers are equal.
    onPin: (next) => setSize((prev) => (
      prev.w === next.w && prev.h === next.h ? prev : next
    )),
    // The pin only depends on the CELL and on the fit math, and `fit` fills the
    // cell outright — so the header's measured height must NOT be part of this
    // key. It used to be `headerRef.current?.offsetHeight`, read during render:
    // the delay chip's text changes every second, a height change re-pinned the
    // window, the new width re-wrapped the header, and the popup grew and
    // shrank forever ("the player keeps growing the size and coming back"). The
    // key now changes only when the shape of the content does.
    repinKey: isFullscreen ? null : chatOpen ? 'chat' : 'solo',
  });

  // Leaving a cell restores a free-floating size: the pin wrote the cell-fit
  // size into state, which would otherwise leave a cell-sized window behind.
  const wasSnappedRef = useRef(false);
  useEffect(() => {
    if (frameSnapRect) {
      wasSnappedRef.current = true;
      return;
    }
    if (!wasSnappedRef.current) return;
    wasSnappedRef.current = false;
    setSize((prev) => {
      const w = Math.max(prev.w, Math.min(POPUP_WIDTH + (chatOpenRef.current ? LIVE_CHAT_PANEL_W : 0), window.innerWidth - RESIZE_MARGIN));
      return { w, h: Math.max(prev.h, Math.min(POPUP_HEIGHT, window.innerHeight - RESIZE_MARGIN)) };
    });
  }, [frameSnapRect]);

  // Transport buttons match the main preview player (platform accent when
  // docked, glass when the popup is fullscreen).
  const ctrlPlatform = (activeEntry.platform ?? 'kick') as PlatformStyleKey;
  const transportBtn = platformPreviewCtrlBtn(ctrlPlatform, isFullscreen, false);
  // A chat→watch re-fit (or a small viewport) leaves a narrow video stage.
  // Compact the transport instead of letting the buttons stack vertically.
  const compactTransport = size.w - chatDockW < 640;
  /** Narrow player chrome: the header's labeled action buttons wrap into a
   *  button wall that eats the stage. Keep the icons (title/aria-label carry
   *  the meaning) and drop the text below this width. */
  const compactChrome = size.w < 620;
  // CC is a STATE toggle, not a Twitch-brand control: ON is the same opaque
  // white inverted chrome as SEARCH/CHAT when active (never a transparent or
  // purple tint), OFF is a dim NEUTRAL outline — no platform colour even in
  // its offset shadow (owner report 2026-11-24). Purple stays only on the
  // Twitch logo/brand controls.
  const ccBtnLit = 'border-2 border-white bg-white text-black p-1.5 hover:bg-zinc-200 hover:text-black';
  const ccBtnDim = 'border-2 border-white bg-black text-white p-1.5 hover:bg-white hover:text-black disabled:opacity-40 opacity-40';
  /** Render-time reveal: the video clock is the only caption clock (live and
   *  replay). It freezes on pause and follows a seek; timeupdate re-renders
   *  the rail, so this value stays in step with the picture. */
  const shownCaptionLines = captionVisibleLines(
    captionLines,
    captionEpochOf(videoRef.current?.currentTime ?? 0),
  );

  const archiveAvailable = archiveReady;  // Live rail: pinned at the VOD edge; dragging back opens REPLAY.
  // THE rail's scale (see src/liveRailScale.ts). One origin — the broadcast's
  // FIRST second — and one length — the platform VOD up to the live edge.
  // `archiveDuration` is the last measured VOD length; it is the ONLY authority
  // (markVodLength is fed by session creation, the lazy rail probe and an
  // archive snapshot the player loaded — never by our recording's duration).
  const archiveDuration = vodMeasured?.sec ?? 0;
  const railScale = useMemo(() => {
    // MEASURED DEFECT (2026-11-19): a 1 h VOD re-measured 5 min later made the
    // rail claim 3 599 s instead of 3 900, because growth was `Date.now()` —
    // fractional — minus a stamp taken from the same `Date.now()`, so 300 s of
    // growth lost its fraction under the floor in `railMax`. Growth now comes
    // from the SERVER clock alone (the 2 s timeline poll's `now`) and only while
    // the broadcast is live: whole seconds on both sides of the subtraction, the
    // same answer wherever this tab runs, and a stream that has ended keeps the
    // length it ended at.
    const grownSec = vodMeasured == null
      ? 0
      : vodMeasured.server && timelineLive && timelineNow != null
        ? vodMeasured.sec + Math.max(0, timelineNow - vodMeasured.atWall)
        : vodMeasured.sec;
    const nowWall = timelineNow ?? Date.now() / 1000;
    // The rail's zero is the VOD's FIRST second. The real anchor — the archive
    // replay's PDT map — wins; otherwise the measurement dates it. It uses the
    // MEASURED length, never the grown one, so growth extends the rail's right
    // edge and never moves second 0 under the user.
    const vodStartWall = vodStartAnchorWall
      ?? (vodMeasured == null ? null : vodMeasured.atWall - vodMeasured.sec);
    return liveRailScale({
      vodStartWall,
      vodEndWall: vodStartWall != null && grownSec > 0 ? vodStartWall + grownSec : null,
      // The rail's right edge IS the live edge: the player's PDT map when it has
      // one, otherwise the wall clock.
      liveEdgeWall: timelineLive ? Math.max(liveEdgeWall ?? 0, nowWall) : liveEdgeWall,
      recStartWall: dvrCov?.start_wall ?? null,
      recEndWall: dvrCov?.end_wall ?? null,
      now: nowWall,
    });
  }, [vodMeasured, vodStartAnchorWall, timelineLive, timelineNow, liveEdgeWall, dvrCov]);
  // Whole seconds: the rail's max is a slider bound, and a 2 s poll tick must
  // not resize the track by fractions of a pixel.
  const railMax = Math.max(1, Math.floor(railScale.durationSec));
  // OUR recording is a replay source too: a channel with no platform DVR still
  // gets a usable rail once the green zone exists (owner order 2026-11-19).
  const railDisabled = mode === 'live' && !archiveAvailable && !(dvrCov?.segments);
  const railValue = mode === 'replay'
    ? Math.min(Math.max(0, railTime), railMax)
    : railMax;

  // Poll the session's own recording while the popup is open. 2 s is the live
  // playlist cadence, so the green zone grows a fragment at a time and the red
  // sliver shrinks as the broadcast is published — in real time, whichever mode
  // the player is in (a user parked in the VOD keeps watching the rail grow).
  useEffect(() => {
    const sid = sessionIdRef.current;
    if (!sid) return;
    let cancelled = false;
    const tick = async () => {
      try {
        const res = await fetch(directApiUrl(`/api/preview/session/${sid}/timeline`), { cache: 'no-store' });
        if (!res.ok || cancelled) return;
        const data = await res.json();
        if (cancelled) return;
        setDvrCov(data.dvr ?? null);
        const serverNow = typeof data.now === 'number' && Number.isFinite(data.now) ? data.now : null;
        if (serverNow != null) {
          serverNowRef.current = serverNow;
          serverClockOffsetRef.current = serverNow - Date.now() / 1000;
          setTimelineNow(serverNow);
          // A measurement taken before this poll (session creation) carries only
          // the browser's stamp. The poll runs the moment the session exists, so
          // dating that measurement NOW is accurate to that sub-second gap — and
          // it replaces the browser's clock outright, which is what removes the
          // skew. A measurement older than this window is left unstamped rather
          // than dated by a poll that has nothing to do with it: the rail then
          // shows the measured length and never invents the difference.
          setVodMeasured((prev) => (prev != null && !prev.server
            && Date.now() / 1000 - prev.atWall <= 30
            ? { ...prev, atWall: serverNow, server: true }
            : prev));
        }
        setTimelineLive(data.is_live !== false);
      } catch {
        /* recording is an enhancement; a failed poll changes nothing */
      }
    };
    void tick();
    const timer = window.setInterval(tick, 2000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
    // Re-arms when a new session is created: sessionIdRef is set by the create
    // path, so the popup's own `sessionId` state is the trigger that exists.
  }, [sessionTick]);

  // Latest-value refs, assigned in the render body (same pattern as
  // `captionEdgeRef`): an effect runs a tick late, and a rail drag in that gap
  // read a null scale and replayed the wrong source.
  railScaleRef.current = railScale;
  dvrCovRef.current = dvrCov;

  // Live edge on the player timeline (liveSyncPosition is real stream time;
  // add the configured sync lag for the true edge). Falls back to the
  // seekable end. Used to map currentTime to broadcast-relative seconds AND
  // to clamp the back-buffer arrow seek (no-archive live) below.
  // The sync lag mirrors hls.js's LiveSyncController.targetLatency: hls.js
  // writes the computed target into config.liveSyncDuration at runtime; until
  // then (and for the count-based config) it is liveSyncDurationCount × the
  // level's targetduration — 0 × 2s = 0 with the zero-count target, so the
  // true edge IS liveSyncPosition (the sub-second part clamp is hls.js's
  // liveSyncPosition, not part of the edge lag).
  const computeLiveEdgeSec = useCallback((): number => {
    const h = hlsRef.current;
    if (h) {
      const pos = typeof h.liveSyncPosition === 'number' ? h.liveSyncPosition : Number.NaN;
      if (Number.isFinite(pos) && pos > 0) {
        const c = h.config;
        let lag = typeof c.liveSyncDuration === 'number' && Number.isFinite(c.liveSyncDuration)
          ? c.liveSyncDuration
          : Number.NaN;
        if (!Number.isFinite(lag)) {
          const count = typeof c.liveSyncDurationCount === 'number' ? c.liveSyncDurationCount : 3;
          const level = h.levels?.[h.loadLevel];
          const td = level?.details?.targetduration;
          lag = count * (typeof td === 'number' && td > 0 ? td : 2);
        }
        return pos + lag;
      }
    }
    const v = videoRef.current;
    const s = v?.seekable;
    return s && s.length > 0 ? s.end(s.length - 1) : 0;
  }, []);
  const liveEdgeSec = computeLiveEdgeSec();
  // Render-scope mirrors for the caption clock anchor (refs keep the SSE +
  // timeupdate listeners on stable callbacks).
  captionEdgeRef.current = liveEdgeSec;
  archiveDurationRef.current = archiveDuration;
  // Timestamps (current / total) — ONE scale, the same one the rail is drawn on
  // (seconds from the VOD's first second), so the numbers and the slider agree.
  const totalSec = railScale.durationSec > 0 ? railScale.durationSec : archiveDuration;
  const currentSec = mode === 'replay'
    ? railTime
    : liveBroadcastPositionSec(totalSec, liveEdgeSec, railTime);
  // The live edge lags the playhead between playlist refreshes — never show
  // a total smaller than the current position.
  const displayTotal = Math.max(totalSec, currentSec);

  /**
   * Open the Twitch clip mini-preview at the live playhead (120s window, user
   * trims there and creates the clip) — same flow as the preview clip buttons
   * (App.openPreviewTwitchClip / ChannelExplorePopup.openExploreTwitchClip).
   * Requires a DVR VOD URL (vodUrl, resolved by App.liveArchiveContext); the
   * channel page alone has no VOD timeline to select from.
   */
  /** P1-1: vodUrl is the channel's newest PUBLIC cached VOD — it only carries
   *  the CURRENT broadcast's timeline when that broadcast is the cached one
   *  (live + cached, or DVR replay). When the current broadcast is not cached
   *  yet (stream live minutes ago) or is members-only, vodUrl points at a
   *  PREVIOUS broadcast: applying the live playhead to its timeline would
   *  clip the wrong content. Verify the cached VOD row's created_at matches
   *  the current session start. Fail closed while the clock is unmapped. */
  const isVodForCurrentSession = useCallback((url: string): boolean => {
    const sessionStart = liveSessionStartEpoch();
    if (!Number.isFinite(sessionStart)) return false;
    const vod = (channel?.vodVideos ?? []).find((v) => buildVodUrl(v) === url);
    const created = vod?.created_at ? Date.parse(vod.created_at) / 1000 : Number.NaN;
    return Number.isFinite(created)
      && Math.abs(created - sessionStart) <= LIVE_VOD_SESSION_MATCH_SEC;
  }, [channel?.vodVideos, liveSessionStartEpoch]);

  const handleFastClip = useCallback(() => {
    const platform = (activeEntry.platform || '').toLowerCase();
    // Twitch path: slug from the playing entry's URL or channel.
    // Kick/YouTube path: the channel's twitchSlug resolves the twin VOD.
    const twitchSlug = channel?.twitchSlug;
    const slug = platform === 'twitch'
      ? (liveChatSlugFromUrl(activeEntry.url, platform) ?? channelSlug ?? '')
      : (twitchSlug ?? '');
    if (!slug) {
      showClipNotice(t('Channel login missing — cannot open the Twitch editor'));
      return;
    }
    // Twitch platform: use vodUrl (existing behavior).
    if (platform === 'twitch') {
      const url = vodUrl ?? activeEntry.url;
      const vodId = archiveVideoIdFromUrl(url);
      if (!vodId) {
        showClipNotice(t('Not a Twitch VOD URL'));
        return;
      }
      if (vodUrl && !isVodForCurrentSession(url)) {
        showClipNotice(t('Not a Twitch VOD URL'));
        return;
      }
      // This live stops (the user is leaving it for the clip editor); the other
      // previews keep playing and the clip popup claims the sound when it mounts.
      try { videoRef.current?.pause(); } catch { /* ignore */ }
      setClipPopup({
        url,
        broadcasterLogin: slug,
        vodId,
        playheadSec: currentSec,
        vodDurationSec: archiveDuration,
        reuseSession: sessionIdRef.current
          ? { sessionId: sessionIdRef.current, trimTimeline: false }
          : null,
      });
      return;
    }
    // Kick/YouTube path: find a matching twitch VOD for the current session.
    if (!twitchSlug) {
      showClipNotice(t('No Twitch VOD for this session'));
      return;
    }
    const twitchVod = (channel?.vodVideos ?? []).find((v) => {
      const plat = (v.platform ?? '').toLowerCase();
      return plat === 'twitch' && v.url && isVodForCurrentSession(buildVodUrl(v));
    });
    if (!twitchVod) {
      showClipNotice(t('No Twitch VOD for this session'));
      return;
    }
    const twitchUrl = buildVodUrl(twitchVod);
    // This live stops; the other previews keep playing (see above).
    try { videoRef.current?.pause(); } catch { /* ignore */ }
    setClipPopup({
      url: twitchUrl,
      broadcasterLogin: twitchSlug,
      vodId: twitchVod.id,
      playheadSec: currentSec,
      vodDurationSec: archiveDuration,
      reuseSession: sessionIdRef.current
        ? { sessionId: sessionIdRef.current, trimTimeline: false }
        : null,
    });
  }, [activeEntry.url, activeEntry.platform, channelSlug, channel, vodUrl, currentSec, archiveDuration, showClipNotice, t, isVodForCurrentSession]);

  // Zoomed rail window — zoom=1 → the full 0..railMax (pixel-identical to
  // the unzoomed rail); otherwise the window anchored at railAnchorFrac.
  const railView: TrimViewWindow = useMemo(
    () => zoomWindowFromView(railZoom, railAnchorFrac, railMax),
    [railZoom, railAnchorFrac, railMax],
  );

  /** Rail second → percentage of the VISIBLE (zoomed) rail window. */
  const railPct = useCallback((sec: number): number => {
    const span = railView.end - railView.start;
    if (!(span > 0)) return 0;
    return Math.max(0, Math.min(100, ((sec - railView.start) / span) * 100));
  }, [railView]);


  // Clamp the zoom when the rail duration shrinks (new session / mode
  // switch): a window wider than the new rail is meaningless — fall back to
  // the full view (zoom 1, anchor reset).
  useEffect(() => {
    const max = maxTrimZoomForDuration(railMax);
    if (railZoom > max) {
      setRailZoom(1);
      setRailAnchorFrac(0.5);
    }
  }, [railZoom, railMax]);

  // Wheel-to-zoom on the replay rail. React's synthetic onWheel is passive at
  // the root, so preventDefault would not stop page scroll — attach a native
  // non-passive listener instead (same pattern as App.tsx's preview trim
  // rail, reattached when the view/window changes).
  useEffect(() => {
    const rail = railRef.current;
    if (!rail || railDisabled || railMax <= 0) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const rect = rail.getBoundingClientRect();
      // Cursor fraction: the pointer position when it is over the rail,
      // else the current rail position (zoom around the playhead).
      const cursorFrac = rect.width > 0 && e.clientX >= rect.left && e.clientX <= rect.right
        ? Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width))
        : secToFrac(
            modeRef.current === 'replay'
              ? Math.min(Math.max(0, railTimeRef.current), railMax)
              : railMax,
            railView,
          );
      const factor = e.deltaY < 0 ? TRIM_ZOOM_STEP : 1 / TRIM_ZOOM_STEP;
      // zoomTrimViewAround clamps the result so the window stays inside
      // [0, railMax] and never narrower than TRIM_MIN_WINDOW_SEC.
      const next = zoomTrimViewAround(railView, cursorFrac, factor, railMax);
      setRailZoom(next.zoom);
      setRailAnchorFrac(next.anchorFrac);
    };
    rail.addEventListener('wheel', onWheel, { passive: false });
    return () => rail.removeEventListener('wheel', onWheel);
  }, [railDisabled, railMax, railView]);

  // ArrowLeft/ArrowRight ±PREVIEW_KEY_SKIP_SEC seek on the live popup.
  // Window-level so the rail needs no focus; Space/ArrowUp/ArrowDown/F stay
  // with the popup's buttons. railTime is read via a ref so the listener
  // does not reattach on every timeupdate. WITHOUT an archive the rail stays
  // disabled/undraggable (user asked for KEYBOARD seek only), so the arrows
  // seek inside the retained ~20s live back-buffer. hls.js retains
  // LIVE_BACK_BUFFER_SEC behind the playhead, and the live timeline stays
  // seekable without a finite end (`liveDurationInfinity: true` publishes
  // `setLiveSeekableRange(fragmentStart, edge)`, so a backward `currentTime`
  // write lands in the retained range instead of the element firing `ended`). The
  // listener is window-level, so it keeps working while the auto-hidden
  // controls are pointer-events-none.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (shouldIgnorePlayerKeyEvent(e as unknown as React.KeyboardEvent)) return;
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      e.stopPropagation();
      if (!railDisabled) {
        // railTimeRef holds the PLAYER clock in LIVE mode, which is not a rail
        // second. When the live edge is known, map it through the rail's right
        // edge so an arrow step lands on the same content it stepped from.
        const edgeSec = modeRef.current === 'live' ? computeLiveEdgeSec() : 0;
        const base = edgeSec > 0
          ? Math.max(0, railMax - (edgeSec - railTimeRef.current))
          : railTimeRef.current;
        if (e.key === 'ArrowLeft') {
          handleRailChange(Math.max(0, base - PREVIEW_KEY_SKIP_SEC));
        } else {
          handleRailChange(Math.min(railMax, base + PREVIEW_KEY_SKIP_SEC));
        }
        return;
      }
      // LIVE without archive — seek within the retained back-buffer, clamped
      // to [max(0, edge − 30), edge − 0.75] so the playhead never lands on
      // (or past) the live edge. No-op before the edge is known (edgeSec 0).
      const video = videoRef.current;
      const edgeSec = computeLiveEdgeSec();
      if (!video || edgeSec <= 0) return;
      const lo = Math.max(0, edgeSec - LIVE_BACK_BUFFER_SEC);
      const hi = edgeSec - LIVE_EDGE_SEEK_SAFETY_SEC;
      if (hi <= lo) return;
      const delta = e.key === 'ArrowLeft' ? -PREVIEW_KEY_SKIP_SEC : PREVIEW_KEY_SKIP_SEC;
      video.currentTime = Math.min(hi, Math.max(lo, video.currentTime + delta));
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [railDisabled, railMax, handleRailChange, computeLiveEdgeSec]);

  return createPortal(
    <div
      ref={popupRef}
      tabIndex={-1}
      className={`group border-2 border-zinc-700 bg-zinc-950 ${frameSnapRect ? 'overflow-hidden' : ''}`}
      data-live-popup
      // Carrying this attribute IS the snap contract: FrameOverlay arms from
      // it on pointerdown, so live players snap exactly like explore popups.
      // Only while frame mode is on — the grid is not mounted otherwise.
      data-frame-window={frameMode ? frameWindowKey('live', popupId ?? channelName) : undefined}
      // Affordance for a silently-disabled resize: the gutters dim while the
      // window is pinned (they are inert then, see handleResize).
      data-frame-snapped={frameSnapRect ? '1' : undefined}
      onPointerDownCapture={onBringToFront}
      // Inactivity auto-hide: any interaction inside the popup (mouse move,
      // click/touch, key — the popup root holds focus, so keydown from a
      // focused descendant bubbles here) bumps the controls back up.
      onMouseMove={bumpControls}
      onPointerDown={bumpControls}
      onTouchStart={bumpControls}
      onKeyDown={bumpControls}
      style={{
        position: 'fixed',
        left: position.x,
        top: position.y,
        width: size.w,
        height: size.h,
        // Rank from the shared floating-player ladder (App assigns at open and
        // re-assigns on pointer-down). Omitted → classic active-state z: above
        // the floating archive search (SEARCH_POPUP_Z); unmount on close
        // restores order.
        zIndex: zIndex ?? LIVE_POPUP_ACTIVE_Z,
        boxShadow: '6px 6px 0px 0px rgba(9,9,11,0.9)',
        display: 'flex',
        flexDirection: 'column',
      }}
    >
      <PanelResizeHandles onPointerDown={handleResize} />

      {/* ONE close control, same place as every other preview window (owner
          order 2026-11-24: "o botao de fechar padronizado, sempre naquele
          lugar") — top-right corner, NEUTRAL like the other controls (no red
          X anywhere), independent of the auto-hiding header so it stays
          reachable. The red LIVE badge/record dot are stream state, not
          chrome, and keep their colour. */}
      <button
        type="button"
        onClick={(e) => { e.stopPropagation(); handleClose(); }}
        onPointerDown={(e) => e.stopPropagation()}
        data-popup-close=""
        className="absolute top-1.5 right-1.5 z-30 text-zinc-400 hover:text-white p-1 leading-none"
        title={t('Close')}
        aria-label={t('Close')}
      >
        <X size={18} />
      </button>

      {/* Header bar — drag handle, same chrome as the mini preview player
          (eyebrow label + title + LIVE badge, labeled SEARCH ARCHIVE button,
          close X). */}
      <div
        ref={headerRef}
        data-live-header
        onPointerDown={beginDrag}
        className={`flex flex-wrap items-start justify-between gap-x-2 gap-y-1 px-2 py-1.5 overflow-hidden bg-zinc-900 border-b-2 border-zinc-800 select-none shrink-0 transition-opacity duration-300 ${
          controlsHidden ? 'opacity-0 pointer-events-none' : 'opacity-100'
        }`}
        style={{ cursor: 'grab' }}
      >
        <div className="flex items-start gap-1.5 min-w-0">
          <div className="min-w-0">
            <span className="text-[8px] font-mono uppercase tracking-widest text-zinc-500 block">
              {mode === 'live' ? t('Live stream') : t('Live replay')}
            </span>
            <p className="text-[10px] font-bold uppercase truncate text-zinc-200 leading-tight">
              {channelName}
              {activeEntry.title ? ` — ${activeEntry.title}` : ''}
            </p>
            {mode === 'live' ? (
              <span className="inline-flex items-center gap-1 mt-0.5">
                <span className="h-1.5 w-1.5 rounded-full bg-red-500 animate-pulse" />
                <span className="text-[10px] font-bold text-red-400">LIVE</span>
                {/* The owner asked to SEE how far behind he is. `liveDelayLabel`
                    prints `6.3s behind`, and appends the aim only when the
                    REACHABLE aim (ceiling raised to the playlist's own staleness)
                    is missed — so Twitch's hold-back never reads as our fault. */}
                {liveDelayLabel(liveDelaySec, LIVE_DELAY_CEILING_SEC, liveEdgeAgeSec) && (
                  <span
                    data-testid="live-delay-hud"
                    title={t(
                      'Seconds this player runs behind the broadcast. Aim {n}s; the playlist itself adds {m}s of unavoidable staleness.',
                      {
                        n: String(LIVE_DELAY_CEILING_SEC),
                        m: liveEdgeAgeSec != null ? liveEdgeAgeSec.toFixed(1) : '0',
                      },
                    )}
                    className={`min-w-0 truncate text-[10px] font-mono tabular-nums ${
                      liveDelaySec != null &&
                      liveDelaySec > liveDelayAimSec(LIVE_DELAY_CEILING_SEC, liveEdgeAgeSec)
                        ? 'text-amber-400'
                        : 'text-zinc-400'
                    }`}
                  >
                    {liveDelayLabel(liveDelaySec, LIVE_DELAY_CEILING_SEC, liveEdgeAgeSec)}
                  </span>
                )}
              </span>
            ) : (
              <span className="inline-flex items-center gap-1 mt-0.5">
                <span className="h-1.5 w-1.5 rounded-full bg-zinc-500" />
                <span className="text-[10px] font-bold text-zinc-400">REPLAY</span>
              </span>
            )}
          </div>
        </div>

        {/* `pr-6` reserves the corner for the standardized close button — it is
            absolute at `top-1 right-1`, and without the reservation it sat on
            top of the last control (record/link/chat) in a narrow window. */}
        <div className="flex min-w-0 flex-wrap items-center justify-end gap-1.5 pr-6">
          {/* RECORD: the only affordance that reaches POST /api/download/live.
              Before this button the endpoint had ZERO callers while README
              line 22 promised "Record live streams" — the feature was shipped
              as an API nothing invoked (2026-11-15 audit, F-4). */}
          {onRecordLive && mode === 'live' && armed && (
            <button
              type="button"
              className={`live-popup-record p-1 shrink-0 transition-colors ${
                recording
                  ? 'text-red-400 hover:text-red-300'
                  : 'text-zinc-500 hover:text-white'
              }`}
              onClick={() => void handleRecord()}
              disabled={recording}
              title={t('Record this live stream to disk')}
              aria-label={t('Record this live stream to disk')}
            >
              {recording ? <Loader2 size={13} className="animate-spin" /> : <Disc size={13} />}
            </button>
          )}
          {channelUrl && armed && (
            <button
              className="live-popup-link text-zinc-500 hover:text-white p-1 shrink-0"
              onClick={() => window.open(channelUrl, '_blank', 'noopener,noreferrer')}
              title={t('Open channel')}
            >
              <ExternalLink size={13} />
            </button>
          )}
          {/* Chat-only popup carries its own way into playback: without it the
              stage is chat and there is no "click the black box" left. */}
          {!armed && (
            <button
              type="button"
              data-live-arm-play
              onClick={armPlayback}
              className="live-popup-play flex max-w-full min-w-0 items-center gap-1 overflow-hidden border-2 border-zinc-700 bg-zinc-800/60 px-1.5 py-0.5 text-[8px] font-mono uppercase tracking-widest font-bold text-zinc-300 hover:border-white hover:text-white"
              title={t('Play stream')}
            >
              <Play size={10} className="shrink-0" />
              <span className="truncate">{t('Play stream')}</span>
            </button>
          )}
          {/* Search affordance is fullscreen-hostile (the docked panel covers
              the video) — remove it while fullscreen, like ChannelExplorePopup
              hides its header. State survives: the panel reopens on exit. */}
          {!isFullscreen && armed && (
            <button
              type="button"
              onClick={() => setSearchOpen((o) => !o)}
              aria-pressed={searchOpen}
              className={`live-popup-search flex max-w-full min-w-0 items-center gap-1 overflow-hidden border-2 px-1.5 py-0.5 text-[8px] font-mono uppercase tracking-widest font-bold transition-colors ${
                searchOpen
                  ? 'bg-white text-black border-white'
                  : 'border-zinc-700 bg-zinc-800/60 text-zinc-300 hover:border-white hover:text-white'
              }`}
              title={t('Search the local archive (transcripts + chat)')}
            >
              <Search size={10} className="shrink-0" />
              {!compactChrome && (
                <span className="truncate">{searchOpen ? t('CLOSE SEARCH') : t('SEARCH ARCHIVE')}</span>
              )}
            </button>
          )}
          {/* ICON-ONLY live chat toggle (owner 2026-11-26: "é pra ter icone,
              e só"). MessageSquareText carries the mid-line inside the bubble
              that bare MessageSquare lacked. Same toggleChat/chatOpen state
              as the docked panel — no second state, no player remount. */}
          {liveChatOn && armed && (
            <button
              type="button"
              data-live-chat-toggle=""
              onClick={toggleChat}
              aria-pressed={chatOpen}
              aria-label={chatOpen ? t('Close live chat') : t('Live chat')}
              title={chatOpen ? t('Close live chat') : t('Live chat')}
              className={`live-popup-chat p-1 shrink-0 transition-colors ${
                chatOpen
                  ? 'text-white hover:text-zinc-200'
                  : 'text-zinc-500 hover:text-white'
              }`}
            >
              <MessageSquareText size={13} className="shrink-0" />
            </button>
          )}
        </div>
      </div>

      {/* Video area + docked live chat — the chat panel takes its own column
          right of the video (same side-dock pattern as the archive preview's
          chat panel), never over the video while fullscreen. A window too
          narrow to leave the video a stage floats the chat OVER the video
          (owner report 2026-11-24) instead of squeezing it to a strip. */}
      <div
        className="flex flex-1 min-h-0 overflow-hidden"
        style={{ minHeight: 0, position: 'relative' }}
        // The body is the natural grab surface (and the one that reaches the
        // video), so it drags too — controls are excluded by beginDrag's
        // closest() guard.
        onPointerDown={beginDrag}
      >
      <div
        style={{
          flex: 1,
          minWidth: 0,
          position: 'relative',
          background: '#000',
          overflow: 'hidden',
        }}
      >
        <div
          data-live-video-area
          className={`absolute inset-0 z-0 ${controlsHidden ? 'cursor-none' : 'cursor-pointer'}`}
          onClick={() => {
            // A drag that ends over the video still delivers a click; without
            // this the popup jumps AND toggles play at the same time.
            if (dragPointerRef.current?.moved) return;
            if (!armed) {
              armPlayback();
              return;
            }
            if (!loading && !error) togglePlay();
          }}
        >
          {!armed && (
            // CHAT opens ONLY the chat (owner, 2026-11-23): the stage becomes
            // the live chat instead of a paused black rectangle with a
            // "PLAY STREAM" mask. Playback is one click away in the transport.
            <div data-live-chat-only className="absolute inset-0 z-[2] flex min-h-0 overflow-hidden bg-black">
              <LiveChatPanel sources={chatSources} onClose={handleClose} fill />
            </div>
          )}
          {armed && (
          <video
            ref={videoRef}
            autoPlay={armed}
            playsInline
            muted
            // Chromium makes media natively draggable; that payload is a URL,
            // not a frame window key, so the drop silently did nothing.
            draggable={false}
            onLoadedMetadata={() => {
              // Lock the resize math to the STREAM's aspect (not the panel's
              // box) — the reason the old free-form resize letterboxed.
              const v = videoRef.current;
              if (!v || v.videoWidth <= 0 || v.videoHeight <= 0) return;
              const aspect = v.videoWidth / v.videoHeight;
              videoAspectRef.current = aspect;
              // Chat-first re-fit used the wrapped chat-only header as its
              // height estimate. Once the stream reports its dimensions, redo
              // the same pure sizing decision with the REAL header and aspect.
              const origin = chatOnlyStartRef.current;
              if (!origin) return;
              chatOnlyStartRef.current = null;
              const next = liveWatchPanelSizeFromChatOnly(
                origin,
                { w: window.innerWidth, h: window.innerHeight },
                aspect,
                headerRef.current?.offsetHeight || POPUP_HEADER_EST,
                chatOpenRef.current && chatDockedRef.current ? LIVE_CHAT_PANEL_W : 0,
                {
                  minW: LIVE_PANEL_MIN_W,
                  minH: LIVE_PANEL_MIN_H,
                  maxW: LIVE_PANEL_MAX_W,
                  maxH: LIVE_PANEL_MAX_H,
                },
                POPUP_WIDTH,
              );
              sizeRef.current = next;
              setSize(next);
              const p = posRef.current;
              const x = Math.max(8, Math.min(p.x, window.innerWidth - next.w - 8));
              if (x !== p.x) {
                posRef.current = { ...p, x };
                setPosition({ ...p, x });
              }
            }}
            style={{ width: '100%', height: '100%', objectFit: 'contain' }}
          />
          )}
        </div>

        {loading && armed && (
          <div className="absolute inset-0 z-[1] flex items-center justify-center bg-black/60 pointer-events-none">
            <Loader2 size={40} className="animate-spin text-zinc-300" />
            <span className="ml-3 text-zinc-300 text-xs font-mono">
              {mode === 'replay' ? t('Loading replay…') : t('Loading live stream…')}
            </span>
          </div>
        )}

        {error && (
          <div
            role="alert"
            data-preview-error=""
            className="absolute inset-0 z-[1] flex flex-col items-center justify-center gap-2.5 bg-black/70 text-red-400 text-xs font-mono text-center px-4"
          >
            <div>{error}</div>
            {previewRetry && (
              <button
                type="button"
                onClick={retryPreview}
                title={t('Retry this live stream')}
                className="flex items-center gap-1.5 text-[10px] font-black uppercase tracking-wider text-red-400 border-2 border-red-800 bg-red-950/30 px-2.5 py-1 hover:border-red-500 hover:text-red-300 cursor-pointer"
              >
                <RefreshCw size={12} />
                Retry
              </button>
            )}
          </div>
        )}

        {notFound && (
          <form
            data-live-not-found
            className="absolute inset-0 z-[2] flex flex-col items-center justify-center gap-3 bg-black/85 text-center px-6"
            onSubmit={(e) => {
              e.preventDefault();
              const name = missingName.trim();
              if (name) onNotFoundChannel?.(name);
            }}
          >
            <div className="flex items-center gap-1.5 text-zinc-400 text-[10px] font-mono uppercase tracking-widest">
              <Search size={12} />
              {t('Channel not found')}
            </div>
            <input
              type="text"
              value={missingName}
              onChange={(e) => setMissingName(e.target.value)}
              placeholder={t('Kick or YouTube name')}
              aria-label={t('Kick or YouTube name')}
              autoFocus
              className="w-full max-w-[240px] rounded-md border-2 border-zinc-700 bg-zinc-900 px-2.5 py-1.5 text-sm text-zinc-100 outline-none focus:border-white"
            />
            <button
              type="submit"
              disabled={!missingName.trim()}
              className="rounded-md border-2 border-zinc-600 bg-zinc-800 px-3 py-1 text-[10px] font-black uppercase tracking-wider text-zinc-200 hover:border-white hover:text-white disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
            >
              {t('Open channel')}
            </button>
          </form>
        )}

        {!loading && !error && buffering && (
          <div
            data-player-buffering="live"
            className="absolute inset-0 z-[1] flex items-center justify-center bg-black/50 text-zinc-300 text-xs font-mono pointer-events-none"
          >
            <Loader2 size={28} className="animate-spin text-zinc-200/90 mr-2" />
            Buffering…
          </div>
        )}

        {/* Floating archive-search popup — standalone window over the
            video (App's floating variant), never embedded in the small
            player. Hidden while this popup is fullscreen; state survives:
            the popup reopens on exit. */}
        {!isFullscreen && searchOpen && (
          <ArchiveSearchPopup
            zIndex={(zIndex ?? LIVE_POPUP_ACTIVE_Z) + 50}
            onClose={() => setSearchOpen(false)}
            onOpenHit={onOpenHit}
            savedChannels={savedChannels}
          />
        )}

        {/* Transport controls — same layout as the mini preview player: a
            timeline row (current/total timestamps + rail) above the transport
            row (play, volume, live-edge, quality, fullscreen). No trim here. */}
        {armed && !error && ((!sessionPendingRef.current && (mode === 'live' || mode === 'replay')) || !loading) && (
          <div
            data-live-transport
            data-compact={compactTransport ? '1' : undefined}
            className={`px-2 py-1.5 bg-gradient-to-t from-black/85 to-black/0 transition-all duration-300 ${
              controlsHidden ? 'opacity-0 translate-y-2 pointer-events-none' : 'opacity-100 translate-y-0'
            }`}
            style={{
              position: 'absolute',
              insetInline: 0,
              bottom: 0,
              zIndex: 10,
            }}
          >
            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
              <span className="w-11 shrink-0 truncate font-mono text-[9px] text-zinc-300">
                {fmtDuration(currentSec)}
              </span>
              <div className="relative flex-1 min-w-0">
                {/* THREE ZONES on the seek rail (owner order 2026-11-19), all in
                    VOD seconds (see src/liveRailScale.ts):
                    cyan  = the platform VOD — exactly the range a seek may target,
                    green = what WE recorded while this popup watched (temporary,
                            and the ONLY seekable range on a channel with no VOD),
                    red   = the sliver between the newest seekable second and the
                            live edge — drawn only when it is really there.
                    They sit UNDER the range track on purpose: a seek inside red
                    clamps to its left edge instead of jumping. */}
                {railScale.durationSec > 0 && (
                  <div
                    className="pointer-events-none absolute inset-x-0 top-1/2 -translate-y-1/2 z-0 h-1.5 overflow-hidden"
                    data-rail-origin={railScale.origin}
                    data-rail-zones={railScale.segments.length}
                  >
                    {railScale.segments.map((seg) => (
                      <div
                        key={seg.kind}
                        className={RAIL_SEGMENT_CLASS[seg.kind]}
                        style={{
                          left: `${railPct(seg.startSec)}%`,
                          width: `${Math.max(0, railPct(seg.endSec) - railPct(seg.startSec))}%`,
                        }}
                        data-zone={seg.kind}
                        title={seg.kind === 'gap'
                          ? t('Not replayable yet — the broadcast is still catching up')
                          : undefined}
                      />
                    ))}
                  </div>
                )}
                <input
                  ref={railRef}
                  type="range"
                  min={railView.start}
                  max={railView.end}
                  step={railZoom > 1 ? 0.1 : 0.5}
                  value={Math.min(railView.end, Math.max(railView.start, railValue))}
                  disabled={railDisabled}
                  onChange={(e) => handleRailChange(parseFloat(e.target.value))}
                  className={`live-rail-range w-full ${railDisabled ? 'opacity-60' : ''}`}
                  aria-label={mode === 'replay' ? t('Seek within replay') : t('Seek back into the broadcast (replay)')}
                  title={
                    (mode === 'replay'
                      ? t('Replay of the current broadcast — drag to seek')
                      : (railDisabled ? t('Replay unavailable for this channel') : t('Drag back to watch the past part of the stream')))
                    + (railScale.origin === 'recording' ? ` — ${t('no platform VOD: only our recording can be seeked')}` : '')
                    + (railZoom > 1 ? ` (${t('Scroll on the rail to zoom')})` : '')
                  }
                />
                {railZoom > 1 && (
                  <span
                    className="pointer-events-none absolute -top-1.5 right-0 font-mono text-[7px] text-zinc-500"
                    title={t('Scroll on the rail to zoom')}
                  >
                    ×{railZoom >= 10 ? Math.round(railZoom) : railZoom.toFixed(1)}
                  </span>
                )}
              </div>
              <span className="w-11 shrink-0 truncate text-right font-mono text-[9px] text-zinc-400">
                {fmtDuration(displayTotal)}
              </span>
            </div>
            <div className="live-transport-actions mt-1 flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1">
              <button
                type="button"
                onClick={togglePlay}
                title={paused ? t('Play') : t('Pause')}
                className={transportBtn}
              >
                {paused ? <Play size={15} /> : <Pause size={15} />}
              </button>

              <div
                className="relative"
                data-player-menu
                data-volume-menu
                onMouseEnter={() => setVolumeMenuOpen(true)}
                onMouseLeave={() => setVolumeMenuOpen(false)}
              >
                <button
                  type="button"
                  onClick={(e) => { e.stopPropagation(); toggleMute(); }}
                  title="Volume"
                  className={transportBtn}
                >
                  {muted || volume === 0 ? <VolumeX size={15} /> : <Volume2 size={15} />}
                </button>
                {volumeMenuOpen && (
                  <div className="absolute left-full bottom-0 z-30 ml-1.5 flex items-center gap-2 border-2 border-zinc-600 bg-zinc-950 px-2.5 py-2 shadow-lg">
                    <input
                      type="range"
                      min={0}
                      max={1}
                      step={0.05}
                      value={muted ? 0 : volume}
                      onChange={(e) => onVolumeChange(parseFloat(e.target.value))}
                      className="h-1.5 w-24 accent-white"
                      aria-label="Volume"
                    />
                  </div>
                )}
              </div>

              {/* Live captions toggle — CC overlay over the video. Rendered
                  when the gate reports available OR pending (both allow an
                  explicit caption stream — pending downloads the model on
                  first use); truly unavailable → no button, no overlay. */}
              {captionsAvailable && (
                <>
                  <button
                    type="button"
                    onClick={() => setCaptionsEnabled((on) => !on)}
                    aria-pressed={captionsEnabled}
                    aria-label={captionsEnabled ? t('Hide captions') : t('Live captions')}
                    title={captionsEnabled ? t('Hide captions') : t('Live captions')}
                    className={captionsEnabled ? ccBtnLit : ccBtnDim}
                  >
                    <Captions size={15} />
                    {/* Working-or-not dot — the owner asked to SEE whether live
                        captions are actually flowing, not just whether the
                        toggle is on. green = a caption block arrived on this
                        stream; red = the toggle is on and the backend has sent
                        nothing yet. `captionsHeard` is reset per caption stream
                        (a reconnect clears it), so red means "this stream", not
                        "this popup". */}
                    <span
                      aria-hidden="true"
                      data-caption-dot={captionsEnabled ? (captionsHeard ? 'live' : 'waiting') : 'off'}
                      className={`h-1.5 w-1.5 rounded-full ${
                        captionsEnabled
                          ? captionsHeard ? 'bg-emerald-400' : 'bg-red-500'
                          : 'bg-zinc-500'
                      }`}
                    />
                  </button>
                  {/* Caption language — per-session translate-target override
                      (pt-BR / English / Español) for the live captions,
                      INSIDE the player next to the CC toggle. ?lang= on the
                      caption SSE makes the backend NLLB target follow the
                      selection; "Auto" = the app language (default). */}
                  <div className="relative" data-caption-lang-menu>
                    <button
                      type="button"
                      onClick={() => setCaptionLangMenuOpen((o) => !o)}
                      aria-haspopup="menu"
                      aria-expanded={captionLangMenuOpen}
                      aria-label={captionTranslationAvailable ? t('Caption language') : t('Caption translation unavailable')}
                      title={captionTranslationAvailable ? t('Caption language') : t('Caption translation unavailable')}
                      disabled={!captionTranslationAvailable}
                      className={`${transportBtn} ${captionTranslationAvailable ? '' : 'opacity-40'}`}
                    >
                      <Languages size={15} aria-hidden />
                    </button>
                    {captionLangMenuOpen && (
                      <div className="absolute bottom-full left-0 z-30 mb-1.5 flex flex-col border-2 border-zinc-600 bg-zinc-950 shadow-lg">
                        {CAPTION_LANG_OPTIONS.map((o) => (
                          <button
                            key={o.value}
                            type="button"
                            onClick={() => { setCaptionLang(o.value); setCaptionLangMenuOpen(false); }}
                            className={`px-2 py-1 text-left text-[10px] font-bold ${captionLang === o.value ? 'bg-white text-black' : 'text-zinc-300 hover:bg-zinc-800'}`}
                          >
                            {o.label}
                          </button>
                        ))}
                        <button
                          type="button"
                          onClick={() => { setCaptionLang(null); setCaptionLangMenuOpen(false); }}
                          className={`px-2 py-1 text-left text-[10px] font-bold ${captionLang === null ? 'bg-white text-black' : 'text-zinc-300 hover:bg-zinc-800'}`}
                        >
                          Auto
                        </button>
                      </div>
                    )}
                  </div>
                  {/* Caption size menu — A−/A+ buttons ±2px clamp,
                      persisted via the same localStorage key. Outside-click
                      handled by the shared mousedown listener. Uses the same
                      Type icon as the quality menu's gear. */}
                  <div className="relative" data-caption-font-size-menu>
                    <button
                      type="button"
                      onClick={() => setCaptionFontSizeMenuOpen((o) => !o)}
                      aria-haspopup="menu"
                      aria-expanded={captionFontSizeMenuOpen}
                      aria-label={t('Caption size')}
                      title={t('Caption size')}
                      className={transportBtn}
                    >
                      <Type size={15} aria-hidden />
                    </button>
                    {captionFontSizeMenuOpen && (
                      <div className="absolute bottom-full right-0 z-30 mb-1.5 flex items-center gap-1 border-2 border-zinc-600 bg-zinc-950 px-2 py-1.5 shadow-lg">
                        <button
                          type="button"
                          onClick={() => setCaptionFontSize((n) => Math.max(CAPTION_FONT_MIN_PX, n - 2))}
                          title={t('Smaller captions')}
                          className="text-[10px] font-bold text-zinc-300 hover:text-white px-1 py-0.5"
                        >
                          A−
                        </button>
                        <span className="font-mono text-[9px] text-zinc-400">{captionFontSize}px</span>
                        <button
                          type="button"
                          onClick={() => setCaptionFontSize((n) => Math.min(CAPTION_FONT_MAX_PX, n + 2))}
                          title={t('Larger captions')}
                          className="text-[10px] font-bold text-zinc-300 hover:text-white px-1 py-0.5"
                        >
                          A+
                        </button>
                      </div>
                    )}
                  </div>
                </>
              )}

              {/* Twitch clip — rightmost of the left-side transport
                  buttons. Opens the in-app mini-preview at the live playhead
                  (120s window, user trims 5..60s, then the Twitch editor).
                  Shows for Twitch platform OR when the channel has a
                  twitchSlug (Kick/YouTube lives with a twin Twitch stream). */}
              {(ctrlPlatform === 'twitch' || !!channel?.twitchSlug) && (
                <button
                  type="button"
                  onClick={handleFastClip}
                  title={t('Open the Twitch clip mini-preview at the playhead')}
                  className={`${transportBtn} flex items-center gap-1.5 min-w-0`}
                >
                  <TwitchLogoIcon size={15} className="shrink-0" />
                  {/* Logo already says Twitch — label stays bare "clip" (user request). */}
                  <span className="text-[9px] font-bold uppercase tracking-wider leading-none truncate">clip</span>
                </button>
              )}

              {clipNotice && (
                <div
                  role="status"
                  className="absolute left-0 right-0 -top-9 mx-2 rounded border-2 border-zinc-700 bg-zinc-950/95 px-2 py-1 text-[9px] font-mono text-zinc-200 shadow-lg"
                >
                  {clipNotice}
                </div>
              )}

              <div className="live-transport-actions ml-auto flex min-w-0 flex-wrap items-center justify-end gap-1.5">
                <button
                  type="button"
                  data-testid="live-snap-button"
                  onClick={() => (mode === 'replay' ? switchToLive() : snapToLiveEdge())}
                  title={mode === 'replay' ? t('Return to live') : t('Snap to live edge')}
                  className="flex items-center gap-1 border-2 border-red-800 bg-red-950/30 px-1.5 py-1 text-[9px] font-bold tracking-wider text-red-400 hover:border-red-500 hover:text-red-300"
                >
                  <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-red-500" />
                  LIVE
                </button>

                <PreviewQualityMenu
                  levels={levels}
                  currentLevel={currentLevel}
                  menuOpen={qualityMenuOpen}
                  setMenuOpen={setQualityMenuOpen}
                  onSelect={handleQualitySelect}
                  disabled={!levels.length || mode === 'replay'}
                  buttonClassName={transportBtn}
                  popoverClassName={isFullscreen
                    ? 'border border-white/20 bg-black/85 backdrop-blur-sm'
                    : 'border-2 border-zinc-600 bg-zinc-950'}
                />

                <button
                  type="button"
                  onClick={toggleFullscreen}
                  title={isFullscreen ? t('Exit fullscreen') : t('Fullscreen')}
                  className={transportBtn}
                >
                  {isFullscreen ? <Minimize2 size={15} /> : <Maximize2 size={15} />}
                </button>
              </div>
            </div>
          </div>
        )}

        {/* 'live-subtitles' OFF: the overlay would vanish, so its own slot
            asks to be enabled instead. NOT gated on `captionsAvailable`: that
            probe answers `available: false` precisely BECAUSE the plugin is
            off, so the prompt could never appear in the one case it exists
            for (measured 2026-11-27 — the owner reported the transcription
            "model" as broken while the ASR chain was healthy and this flag was
            the whole cause). */}
        {!liveSubtitlesOn && (
          <div
            data-live-subtitles-prompt
            className="pointer-events-auto absolute inset-x-0 bottom-16 z-[5] flex justify-center px-4"
          >
            <EnablePluginPrompt pluginId="live-subtitles" variant="strip" className="max-w-[95%]" />
          </div>
        )}

        {/* Live captions overlay — draggable inside the video area. The
            entire overlay is pointer-events-auto for drag; the text
            stopPropagation prevents stealing video click-to-pause. */}
        {liveSubtitlesOn && captionsHeard && captionsEnabled && shownCaptionLines.length > 0 && !error && (
          <div
            data-live-captions-overlay
            className="pointer-events-auto absolute inset-x-0 bottom-16 z-[5] flex justify-center px-4 select-none"
            style={{
              transform: captionOverlayOffset.x !== 0 || captionOverlayOffset.y !== 0
                ? `translate(${captionOverlayOffset.x}px, ${captionOverlayOffset.y}px)`
                : undefined,
            }}
            onPointerDown={(e) => {
              e.stopPropagation();
              captionOverlayDragStartRef.current = {
                pointerX: e.clientX,
                pointerY: e.clientY,
                offsetX: captionOverlayDragRef.current.offsetX,
                offsetY: captionOverlayDragRef.current.offsetY,
              };
              const onMove = (ev: PointerEvent) => {
                const st = captionOverlayDragStartRef.current;
                if (!st) return;
                const dx = ev.clientX - st.pointerX;
                const dy = ev.clientY - st.pointerY;
                const nx = Math.max(-200, Math.min(200, st.offsetX + dx));
                const ny = Math.max(-100, Math.min(100, st.offsetY + dy));
                captionOverlayDragRef.current = { offsetX: nx, offsetY: ny };
                setCaptionOverlayOffset({ x: nx, y: ny });
              };
              const onUp = () => {
                captionOverlayDragStartRef.current = null;
                window.removeEventListener('pointermove', onMove);
                window.removeEventListener('pointerup', onUp);
              };
              window.addEventListener('pointermove', onMove);
              window.addEventListener('pointerup', onUp);
            }}
          >
            {shownCaptionLines.map((line, i) => (
              <p
                key={i}
                className={`${captionFontSize >= 34 ? 'line-clamp-4' : captionFontSize >= 24 ? 'line-clamp-3' : 'line-clamp-2'} max-w-[95%] rounded bg-black/60 px-3 py-1.5 text-center font-semibold leading-snug text-zinc-100 [text-shadow:0_1px_2px_rgba(0,0,0,0.9)] backdrop-blur-[2px] cursor-grab active:cursor-grabbing`}
                style={{ fontSize: captionFontSize }}
                onPointerDown={(e) => e.stopPropagation()}
              >
                {line}
              </p>
            ))}
          </div>
        )}
      </div>
      {/* Live chat — always mounted when chat sources exist (preloads
          EventSource + /api/chat/history on live open); visually hidden when
          chatOpen is false so the EventSource starts immediately. Docked as a
          column only when the stage keeps `LIVE_PANEL_MIN_W`; otherwise it
          floats over the video at the dock width, anchored right. */}
      {armed && liveChatOn && !isFullscreen && chatSources.length > 0 && (
        <div
          data-live-chat-float={chatOpen && !chatDocked ? '1' : undefined}
          className={chatOpen
            ? `flex min-h-0 overflow-hidden shrink max-w-full${chatDocked ? '' : ' absolute top-0 right-0 bottom-0 z-20'}`
            : 'hidden w-0 overflow-hidden'}
          style={chatOpen
            ? chatDocked
              ? { width: LIVE_CHAT_PANEL_W, maxWidth: '100%', minHeight: 0, overflow: 'hidden' }
              : { width: LIVE_CHAT_PANEL_W, maxWidth: '100%', minHeight: 0, overflow: 'hidden', boxShadow: '-2px 0 0 0 #27272a' }
            : { position: 'absolute', height: 0, width: 0, overflow: 'hidden' }}
          aria-hidden={!chatOpen}
        >
          <LiveChatPanel
            sources={chatSources}
            onClose={toggleChat}
          />
        </div>
      )}
      </div>
      {clipPopup && (
        <TwitchClipPopup
          url={clipPopup.url}
          broadcasterLogin={clipPopup.broadcasterLogin}
          vodId={clipPopup.vodId}
          playheadSec={clipPopup.playheadSec}
          vodDurationSec={clipPopup.vodDurationSec}
          reuseSession={clipPopup.reuseSession}
          // The clip title defaults to the VOD's title (user-mandated: the
          // clip keeps the ORIGINAL title) — sent as vodrip_title so the
          // extension fills the editor's required field.
          vodTitle={activeEntry.title ?? ''}
          // Ladder-derived: the live popup's shared-ladder rank + 50 headroom
          // (same pattern as the explore player's clip popup).
          zIndex={(zIndex ?? LIVE_POPUP_ACTIVE_Z) + 50}
          // Inherit the live popup's volume so opening the clip window never
          // resets the user's level.
          initialVolume={volume}
          onClose={() => setClipPopup(null)}
        />
      )}
    </div>,
    // Mount inside #explore-portal with the explore/local-file players so all
    // popups share one DOM subtree (it is a static mount point with no stacking
    // context — see index.css), letting the shared ladder z compete at root
    // level for cross-type bring-to-front (live vs explore vs search panel).
    document.getElementById('explore-portal') ?? document.body,
  );
}
