import type { FormEvent, PointerEvent as ReactPointerEvent, ReactNode } from 'react';
import { useMemo } from 'react';
import { Clock, Database, Eye, Info, Link2, Loader2, Play, X } from 'lucide-react';
import { useI18n } from '../i18n';
import { fmtDateAndAgo, fmtDuration, fmtViews, formatBytes, sourceQualityOptionLabel } from '../formatters';
import { formatHmsFull } from '../utils';
import { maxQualityLabelFromList } from '../previewPlayerUtils';
import { platformAccentColor, vodCheckboxStyle } from '../platformColors';
import { estimateDownloadBytes, type ChannelLinkDraft } from '../channelUtils';
import ChannelLinkCard from '../components/ChannelLinkCard';
import ClipDurationAdjustButtons from '../components/ClipDurationAdjustButtons';
import EditableHmsTime from '../components/EditableHmsTime';
import { ChannelAvatar } from '../components/ChannelAvatar';
import type { VideoInfo } from '../types';

/**
 * The URL tab: paste a VOD/clip link, extract its metadata card, pick quality
 * and trim, then rip it.
 *
 * Extracted from App.tsx (report.md #8) as a props-first component: every input
 * arrives as a prop, every side effect leaves through a callback, and it
 * imports nothing from App. `App` renders it with a single element and keeps
 * the two pieces of logic that are genuinely App state:
 *
 *   • URL input warming (debounced YouTube mux warm, Twitch/Kick resolve warm)
 *   • trim-slider drag bookkeeping (pin refs + pointer position)
 *
 * `onTrimPointer` is the whole drag protocol in one callback: `down` arms the
 * pin refs and shows the fullscreen controls, `move` tracks the cursor, `input`
 * commits a slider value and `up` finishes the drag. The pointer capture /
 * release stays here because it belongs to the element, not to the drag model.
 */

/** Trim endpoint the drag is anchored to. */
export type TrimEndpoint = 'in' | 'out';

/** Step of the trim-slider drag protocol. */
export type TrimPointerKind = 'down' | 'move' | 'input' | 'up';

/** What the panel hands App per step: DOM events never cross the boundary. */
export interface TrimPointerDetail {
  /** Viewport cursor position — `down` and `move` only. */
  client?: { x: number; y: number };
  /** Slider value in seconds — `input` only. */
  value?: number;
}

export interface UrlTabPanelProps {
  url: string;
  /** Basic (post-extract) input styling: metadata is already on screen. */
  urlFetched: boolean;
  extractBtnHoverClass: string;
  loading: boolean;
  /** Past the metadata deadline with no `videoInfo` — offer a preview anyway. */
  urlInfoDeadlinePassed: boolean;
  previewOpen: boolean;
  previewVideoLoading: boolean;
  videoInfo: VideoInfo | null;
  videoInfoThumbSrc: string | null;
  quality: string;
  downloadAsAudio: boolean;
  currentIsClip: boolean;
  activePlatform: 'kick' | 'twitch' | 'youtube' | null;
  /** Seconds the rip covers (trim window, or the whole clip). */
  clipSec: number;
  /** Full source duration; 0 when unknown. */
  fullDur: number;
  pendingAddChannel: ChannelLinkDraft | null;
  channelLinkDuplicate: string | null;
  trimStartSec: number;
  trimEndSec: number;
  vodDurationSec: number;
  urlTrimStartMax: number;
  urlTrimEndMin: number;
  lastUrlTrimEndpoint: TrimEndpoint;
  onUrlChange: (value: string) => void;
  /** Clear button: drops the link only (the extracted metadata stays). */
  onClearUrl: () => void;
  onExtract: (value?: string) => void;
  onOpenPreview: () => void;
  onThumbError: () => void;
  onQualityChange: (value: string) => void;
  onDownloadAsAudioChange: (on: boolean) => void;
  onPendingAddChannelChange: (draft: ChannelLinkDraft | null) => void;
  onConfirmChannelLink: () => void;
  onCancelChannelLink: () => void;
  onAdjustClipDuration: (delta: number) => void;
  onTrimStartChange: (sec: number) => void;
  onTrimEndChange: (sec: number) => void;
  onTrimPointer: (kind: TrimPointerKind, which: TrimEndpoint, detail: TrimPointerDetail) => void;
  /**
   * Rendered INSIDE this card, below the form, filling whatever height is left.
   *
   * Owner, 2026-11-24 (screenshot with a red box over the empty band): *"deveria
   * ficar nessa caixa as lives, nao ali embaixo"*. The live strip used to be a
   * sibling band under the card, so the card's own empty space stayed dead and
   * the lives lived outside it. A flex-1 slot keeps them below the paste box —
   * never over it — and owns its own scrollbar.
   */
  footer?: ReactNode;
}

export default function UrlTabPanel(props: UrlTabPanelProps) {
  const { t } = useI18n();
  const {
    url, urlFetched, extractBtnHoverClass, loading, urlInfoDeadlinePassed,
    previewOpen, previewVideoLoading, videoInfo, videoInfoThumbSrc,
    quality, downloadAsAudio, currentIsClip, activePlatform, clipSec, fullDur,
    pendingAddChannel, channelLinkDuplicate, trimStartSec, trimEndSec, vodDurationSec,
    urlTrimStartMax, urlTrimEndMin, lastUrlTrimEndpoint,
    onUrlChange, onClearUrl, onExtract, onOpenPreview, onThumbError, onQualityChange,
    onDownloadAsAudioChange, onPendingAddChannelChange, onConfirmChannelLink,
    onCancelChannelLink, onAdjustClipDuration, onTrimStartChange, onTrimEndChange,
    onTrimPointer, footer,
  } = props;

  const urlInputClass = urlFetched
    ? 'w-full bg-zinc-950 border border-zinc-800 text-zinc-400 font-mono placeholder:text-zinc-600 pl-7 pr-7 py-1 focus:outline-none focus:border-zinc-500 transition-colors text-[10px] truncate'
    : 'w-full bg-zinc-900 border-2 border-zinc-800 text-white font-mono placeholder:text-zinc-600 pl-10 pr-10 py-3 focus:outline-none focus:border-white transition-colors uppercase text-sm';

  const sourceQualityLabel = useMemo(
    () => sourceQualityOptionLabel(maxQualityLabelFromList(videoInfo?.qualities ?? [])),
    [videoInfo?.qualities],
  );

  const estBytes = estimateDownloadBytes(
    videoInfo,
    quality,
    clipSec,
    fullDur || clipSec,
    downloadAsAudio && Boolean(activePlatform),
  );

  /** Pointer capture belongs to the element; the drag model lives in App. */
  const trimPointerHandlers = (which: TrimEndpoint) => ({
    onPointerDown: (e: ReactPointerEvent<HTMLInputElement>) => {
      e.currentTarget.setPointerCapture(e.pointerId);
      onTrimPointer('down', which, { client: { x: e.clientX, y: e.clientY } });
    },
    onPointerMove: (e: ReactPointerEvent<HTMLInputElement>) =>
      onTrimPointer('move', which, { client: { x: e.clientX, y: e.clientY } }),
    onInput: (e: FormEvent<HTMLInputElement>) =>
      onTrimPointer('input', which, { value: Number((e.target as HTMLInputElement).value) }),
    onPointerUp: (e: ReactPointerEvent<HTMLInputElement>) => {
      try { e.currentTarget.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
      onTrimPointer('up', which, {});
    },
    onPointerCancel: (e: ReactPointerEvent<HTMLInputElement>) => {
      try { e.currentTarget.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
      onTrimPointer('up', which, {});
    },
  });

  return (
    <div className="flex flex-col gap-2 min-h-0 h-full">
      <div className="flex flex-col gap-1 shrink-0">
        <div className="relative group">
          <div className={`absolute inset-y-0 left-0 flex items-center pointer-events-none text-white/40 ${urlFetched ? 'pl-2' : 'pl-3'}`}>
            <Link2 size={urlFetched ? 12 : 18} strokeWidth={urlFetched ? 2 : 3} />
          </div>
          <input
            type="text"
            value={url}
            onChange={(e) => onUrlChange(e.target.value)}
            placeholder={urlFetched ? t('VOD or clip link') : t('PASTE VOD OR CLIP LINK...')}
            onKeyDown={(e) => e.key === 'Enter' && onExtract(e.currentTarget.value)}
            className={urlInputClass}
          />
          {url && (
            <button type="button" onClick={() => onClearUrl()}
              className={`absolute inset-y-0 right-0 flex items-center text-zinc-500 hover:text-white ${urlFetched ? 'pr-2' : 'pr-3'}`}>
              <X size={urlFetched ? 12 : 18} strokeWidth={urlFetched ? 2 : 3} />
            </button>
          )}
        </div>

        {!videoInfo && (
          <button
            onClick={() => onExtract()}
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
            onClick={() => void onOpenPreview()}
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
              {videoInfoThumbSrc ? (
                <img
                  src={videoInfoThumbSrc}
                  alt=""
                  className="w-full h-full object-cover"
                  onError={onThumbError}
                />
              ) : (
                <Play size={12} className="text-zinc-500" />
              )}
            </div>
            <div className="flex flex-col justify-center overflow-hidden w-full min-w-0 gap-0.5">
              <ChannelAvatar channel={videoInfo.uploader || ''} size={14} />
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
              onChange={onPendingAddChannelChange}
              onConfirm={() => void onConfirmChannelLink()}
              onCancel={() => onCancelChannelLink()}
              duplicateMessage={channelLinkDuplicate}
              className="shrink-0"
            />
          )}

          <div className="grid grid-cols-2 gap-2 shrink-0">
            <div className="flex flex-col gap-0.5">
              <span className="text-[8px] font-mono uppercase tracking-wider text-zinc-600">{t('Quality')}</span>
                <select value={quality} onChange={(e) => onQualityChange(e.target.value)}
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
                onChange={(e) => onDownloadAsAudioChange(e.target.checked)}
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
                onAdjust={onAdjustClipDuration}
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
                onChange={(sec) => onTrimStartChange(sec)}
              />
              <EditableHmsTime
                valueSec={trimEndSec}
                minSec={urlTrimEndMin}
                maxSec={vodDurationSec}
                onChange={(sec) => onTrimEndChange(sec)}
                className="text-zinc-500"
              />
            </div>
            <input type="range" min={0} max={vodDurationSec} step={1} value={trimStartSec}
              {...trimPointerHandlers('in')}
              className="url-trim-range w-full accent-zinc-400" />
            <input type="range" min={0} max={vodDurationSec} step={1} value={trimEndSec}
              {...trimPointerHandlers('out')}
              className="url-trim-range w-full accent-zinc-400" />
          </div>
        </div>
      )}
      {footer ? (
        <div
          data-url-footer=""
          className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden custom-scrollbar pr-1 pt-1"
        >
          {footer}
        </div>
      ) : null}
    </div>
  );
}
