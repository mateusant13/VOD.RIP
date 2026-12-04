/**
 * Player stage + transport bar for the MAIN preview (App.tsx #8, 2026-11-05).
 *
 * Extracted from App.tsx verbatim: the video/iframe surface, its loading and
 * buffering overlays, the controls slab (timeline + transport), the clip
 * notice, and the floating chat overlay. Props-first, like UrlTabPanel /
 * ChannelList: no App internals, no globals — every effect arrives as a
 * callback and every ref as a prop, so the stage can be rendered (and tested)
 * without the App component around it.
 *
 * The timeline element is passed in (`timeline`) rather than built here: it is
 * PreviewTimelineBar wired to the App's trim/needle refs, and moving that
 * wiring would only relocate it.
 */
import { useState, type KeyboardEventHandler, type ReactNode, type RefObject } from 'react';
import {
  AlertCircle, Loader2, Maximize2, Minimize2, Pause, Play, Volume2, VolumeX,
} from 'lucide-react';
import { useI18n } from '../i18n';
import { platformPreviewCtrlBtn, type PlatformStyleKey } from '../platformStyles';
import PreviewQualityMenu from '../PreviewQualityMenu';
import type { PreviewLevelOption } from '../previewPlayerUtils';
import type { UseInstantPreviewResult } from '../hooks/useInstantPreview';
import type { ChatMarkers } from './ChatRangeMarkers';
import PreviewChatPanelTime from './PreviewChatPanelTime';
import TwitchLogoIcon from './TwitchLogoIcon';
import VideoCaptionOverlay from './VideoCaptionOverlay';

export interface PreviewChatOverlayProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  platform: string | null;
  videoId: string | null;
  /** Channel-scoped custom emotes (BTTV/FFZ/7TV) for twitch rows. */
  channel: string | null;
  /** Age-gated caption park remedy → Settings > Cookie Bridge. */
  onOpenCookieBridge: () => void;
  onSeek: (offsetSec: number) => void;
  maxWidth: number;
  onMarkersChange: (markers: ChatMarkers) => void;
}

export interface PreviewStageProps {
  fullscreen: boolean;
  rowRef: RefObject<HTMLDivElement | null>;
  containerRef: RefObject<HTMLDivElement | null>;
  controlsRef: RefObject<HTMLDivElement | null>;
  /** Player box height in px (inline stage only; fullscreen is flex-sized). */
  containerHeight: number;
  /** Video aspect ratio — a tall source caps the stage at 80vh. */
  aspect: number;
  /** Fullscreen chrome visibility (opacity only; the panel stays mounted). */
  controlsVisible: boolean;
  onKeyDown: KeyboardEventHandler<HTMLDivElement>;
  onFocusPlayer: () => void;
  onTogglePlay: () => void;
  /** Pointer moved over the stage → re-show the fullscreen chrome. */
  onActivity: () => void;
  /** Pointer left the stage → hide the fullscreen chrome after a delay. */
  onIdle: () => void;
  /** YouTube path: the embed iframe replaces the <video>. */
  youtube: {
    src: string;
    iframeRef: RefObject<HTMLIFrameElement | null>;
    onLoad: () => void;
  } | null;
  video: {
    ref: RefObject<HTMLVideoElement | null>;
    muted: boolean;
    poster?: string;
    onLoadedMetadata: () => void;
    onTimeUpdate: () => void;
    onPlay: () => void;
    onPause: () => void;
  };
  /** Local 6s clip covering the surface while the remote session boots. */
  instant: UseInstantPreviewResult;
  ready: boolean;
  loading: boolean;
  buffering: boolean;
  /** A session/playback source exists — the spinner then shows no label. */
  hasPlayback: boolean;
  youtubePlatform: boolean;
  clipNotice: { kind: 'error' | 'ok'; text: string } | null;
  timeline: ReactNode;
  transport: ReactNode;
  chat: PreviewChatOverlayProps;
}

export interface PreviewTransportBarProps {
  platform: PlatformStyleKey;
  fullscreen: boolean;
  playing: boolean;
  videoReady: boolean;
  onTogglePlay: () => void;
  volume: {
    level: number;
    muted: boolean;
    onMuteToggle: () => void;
    onLevelChange: (level: number) => void;
  };
  quality: {
    levels: PreviewLevelOption[];
    currentLevel: number;
    menuOpen: boolean;
    setMenuOpen: (open: boolean | ((prev: boolean) => boolean)) => void;
    onSelect: (levelIndex: number) => void;
  };
  /** Null hides the Twitch clip button (no clip on a live stream / other platform). */
  onOpenTwitchClip: (() => void) | null;
  twitchClipDisabled?: boolean;
  /** Null hides the ● LIVE snap button (VOD preview). */
  onSeekLiveEdge: (() => void) | null;
  onToggleFullscreen: () => void;
  fsCornerExit?: boolean;
}

function VolumeControlPopover(opts: {
  volume: number;
  muted: boolean;
  onMuteToggle: () => void;
  onVolumeChange: (level: number) => void;
  disabled: boolean;
  buttonClassName: string;
  popoverFs?: boolean;
}) {
  const { t } = useI18n();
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

/** Play/pause, volume, Twitch clip, ● LIVE snap, quality menu, fullscreen. */
export function PreviewTransportBar(opts: PreviewTransportBarProps) {
  const { t } = useI18n();
  const { fullscreen, videoReady } = opts;
  const ctrlBtn = (fsOverlay: boolean) => `${platformPreviewCtrlBtn(opts.platform, fsOverlay, true)} shrink-0`;
  return (
    <div className="flex flex-wrap items-center gap-2 gap-y-1 justify-between min-w-0 w-full">
      <div className="flex flex-wrap items-center gap-1.5 min-w-0">
        <button type="button" onClick={opts.onTogglePlay}
          disabled={!videoReady}
          className={ctrlBtn(fullscreen)}>
          {opts.playing ? <Pause size={18} /> : <Play size={18} />}
        </button>
        <VolumeControlPopover
          volume={opts.volume.level}
          muted={opts.volume.muted}
          onMuteToggle={opts.volume.onMuteToggle}
          onVolumeChange={opts.volume.onLevelChange}
          disabled={!videoReady}
          buttonClassName={ctrlBtn(fullscreen)}
          popoverFs={fullscreen}
        />
      </div>
      <div className="flex flex-wrap items-center gap-1.5 ml-auto relative z-20 min-w-0 overflow-visible">
        {opts.onOpenTwitchClip && (
          <button
            type="button"
            onClick={opts.onOpenTwitchClip}
            disabled={opts.twitchClipDisabled}
            className={`${ctrlBtn(fullscreen)} flex items-center gap-1.5 min-w-0`}
            title={
              opts.twitchClipDisabled
                ? t('Extract VOD info first to enable Twitch clip')
                : t('Open the Twitch clip mini-preview at the playhead')
            }
          >
            <TwitchLogoIcon size={15} className="shrink-0" />
            {/* Logo already says Twitch — label stays bare "clip" (user request). */}
            <span className="text-[9px] font-bold uppercase tracking-wider leading-none truncate">clip</span>
          </button>
        )}
        {opts.onSeekLiveEdge && (
          <button
            type="button"
            onClick={opts.onSeekLiveEdge}
            className={ctrlBtn(false)}
            title={t('Real Time — snap to live edge')}
          >
            <span className="text-[9px] font-bold tracking-wider">{t('● LIVE')}</span>
          </button>
        )}
        <PreviewQualityMenu
          levels={opts.quality.levels}
          currentLevel={opts.quality.currentLevel}
          menuOpen={opts.quality.menuOpen}
          setMenuOpen={opts.quality.setMenuOpen}
          onSelect={opts.quality.onSelect}
          disabled={!videoReady}
          buttonClassName={ctrlBtn(fullscreen)}
          iconSize={18}
          onMenuOpen={() => {}}
          popoverPlacement="up"
          popoverClassName={fullscreen
            ? 'border border-white/20 bg-black/85 backdrop-blur-sm'
            : 'border-2 border-zinc-600 bg-zinc-950'}
        />
        {opts.fsCornerExit ? (
          <button type="button" onClick={opts.onToggleFullscreen}
            disabled={!videoReady}
            className={ctrlBtn(false)}
            title={t('Exit fullscreen')}>
            <Minimize2 size={18} />
          </button>
        ) : (
          <button type="button" onClick={opts.onToggleFullscreen}
            disabled={!videoReady}
            className={ctrlBtn(false)}
            title={t('Fullscreen')}>
            <Maximize2 size={18} />
          </button>
        )}
      </div>
    </div>
  );
}

export default function PreviewStage(props: PreviewStageProps) {
  const { t } = useI18n();
  const {
    fullscreen, aspect, youtube, video, instant, ready, loading, buffering,
    hasPlayback, youtubePlatform, clipNotice, timeline, transport, chat,
  } = props;
  return (
    <div ref={props.rowRef} className="flex flex-row gap-2 w-full min-h-0 items-stretch" data-preview-panel>
      <div
        ref={props.containerRef}
        tabIndex={0}
        role="application"
        // STABLE HOOK for the falsifier. The aria-label is localised, so a scope
        // selector built on it matches nothing on a Portuguese build — measured
        // 2026-11-07: `url:card` could not find the preview surface and reported
        // its own ready <video> as "off-surface".
        data-testid="preview-stage"
        aria-label={t('Trim preview player')}
        onKeyDown={props.onKeyDown}
        onMouseMove={fullscreen ? props.onActivity : undefined}
        onMouseLeave={fullscreen ? props.onIdle : undefined}
        onFocus={props.onFocusPlayer}
        className={`preview-fs-host outline-none focus:ring-2 focus:ring-white/30 bg-black overflow-hidden flex flex-col ${
          fullscreen
            ? 'relative flex-1 min-w-0 border-0'
            : 'relative flex-1 min-w-0 shrink-0 border-2 border-zinc-700'
        }`}
        style={!fullscreen ? { height: props.containerHeight, maxHeight: aspect < 1 ? '80vh' : undefined, transition: 'max-height 0.3s ease' } : undefined}
      >
        <div
          className="relative bg-black overflow-hidden cursor-pointer absolute inset-0 z-0"
          onClick={() => {
            props.onFocusPlayer();
            props.onTogglePlay();
          }}
        >
          {youtube ? (
            <>
              <iframe
                ref={youtube.iframeRef}
                className="youtube-embed-frame pointer-events-none"
                data-testid="youtube-preview-frame"
                src={youtube.src}
                title={t('YouTube trim preview')}
                allow="autoplay; encrypted-media; picture-in-picture"
                tabIndex={-1}
                onLoad={youtube.onLoad}
              />
              <div className="absolute inset-0 z-[1]" aria-hidden="true" />
            </>
          ) : (
            <video
              ref={video.ref}
              data-testid="preview-primary-video"
              className="w-full h-full object-contain pointer-events-none"
              muted={video.muted}
              playsInline
              poster={video.poster}
              onLoadedMetadata={video.onLoadedMetadata}
              onTimeUpdate={video.onTimeUpdate}
              onPlay={video.onPlay}
              onPause={video.onPause}
            />
          )}
          {!youtube && instant.show && instant.matched && (
            <video
              ref={instant.videoRef}
              data-testid="instant-preview-overlay"
              className="absolute inset-0 w-full h-full object-contain pointer-events-none z-30"
              src={instant.matched.media_url}
              autoPlay
              muted
              playsInline
              preload="auto"
              onEnded={instant.onOverlayEnded}
              onError={instant.onOverlayError}
            />
          )}
          {loading && !ready && (
            <div data-testid="preview-loading-overlay" className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-black/60 z-20 pointer-events-none">
              <Loader2 size={40} className="animate-spin text-zinc-300" />
              {!hasPlayback && (
                <span className="text-zinc-300 text-xs font-mono">
                  {youtubePlatform ? t('Starting YouTube preview…') : t('Preparing preview…')}
                </span>
              )}
            </div>
          )}
          {buffering && ready && !loading && (
            <div data-testid="preview-buffering-overlay" className="absolute inset-0 flex items-center justify-center bg-black/35 z-20 pointer-events-none">
              <Loader2 size={32} className="animate-spin text-zinc-200/90" />
            </div>
          )}
          {/* YouTube captions — same overlay/toggle as live transcription.
              Self-gates on the YouTube platform and a published caption track. */}
          <VideoCaptionOverlay platform={chat.platform} videoId={chat.videoId} />
        </div>
        <div
          ref={props.controlsRef}
          data-player-controls
          data-preview-fs-ui={fullscreen ? '' : undefined}

          className={
            fullscreen
              ? `absolute bottom-0 left-0 right-0 z-10 flex flex-col gap-1 px-2 pb-2 pt-2 max-h-[50vh] min-w-0 overflow-x-hidden overflow-y-visible bg-gradient-to-t from-black/90 to-black/75 transition-opacity duration-150 ${
                props.controlsVisible ? 'opacity-100' : 'opacity-0 pointer-events-none'
              }`
              : 'absolute bottom-0 left-0 right-0 z-10 flex flex-col gap-1.5 px-2 pb-2 pt-2 min-w-0 bg-gradient-to-t from-black/80 to-black/50'
          }
          onClick={fullscreen ? (e) => e.stopPropagation() : undefined}
          onPointerDown={fullscreen ? (e) => e.stopPropagation() : undefined}
          onPointerUp={fullscreen ? (e) => e.stopPropagation() : undefined}
          onMouseMove={fullscreen ? props.onActivity : undefined}
        >
          {timeline}
          {transport}
          {clipNotice && (
            <div className={`flex items-center gap-1.5 text-[9px] font-mono uppercase tracking-wider px-1 ${
              clipNotice.kind === 'error' ? 'text-red-400' : 'text-[#53fc18]'
            }`}>
              <AlertCircle size={11} className="shrink-0" />
              <span className="truncate">{clipNotice.text}</span>
            </div>
          )}
        </div>
        {chat.open && (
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
              platform={chat.platform}
              videoId={chat.videoId}
              open={chat.open}
              onOpenChange={chat.onOpenChange}
              // Channel-scoped custom emotes (BTTV/FFZ/7TV) for twitch rows.
              channel={chat.channel}
              // Age-gated caption park: its remedy is a YouTube sign-in,
              // which lives in Settings > Cookie Bridge. Same handler the
              // bot-gate banner uses to send the user there.
              onOpenCookieBridge={chat.onOpenCookieBridge}
              // Click-to-seek: chat/transcript/event rows and the subtitle
              // caption seek the CURRENT preview player. handlePreviewChatSeek
              // widens the trim when the click falls outside it so the jump
              // always lands on the archive-absolute offset (seekPreviewVideo
              // no-ops until the player is ready; the shared seekToTimestamp
              // helper owns the dispatch).
              onSeek={chat.onSeek}
              hidden={fullscreen}
              // Clamp the overlay to the player container's width so a
              // narrow preview never overflows it. Container = card minus
              // p-4(16) and border-2(2) per side = 36. The panel's own
              // PANEL_MIN_W collapse below 220px is handled internally.
              maxWidth={chat.maxWidth}
              // Start/end markers lifted for the next download's chat .txt
              // export (the panel clears them on video switch too).
              onMarkersChange={chat.onMarkersChange}
            />
          </div>
        )}
      </div>
    </div>
  );
}
