import { useEffect, type Dispatch, type SetStateAction } from 'react';
import { Download, Eye, ExternalLink, Loader2, Pencil } from 'lucide-react';
import { useI18n } from '../i18n';
import {
  buildVodUrl,
  channelVideoDurationSec,
  channelVodSubline,
  CHANNEL_EXPAND_STEP,
  hiddenPlatformCounts,
  isMembersOnlyVideo,
  isPublicVideo,
  isSyntheticArchiveId,
  isYoutubePlatformLabel,
} from '../channelUtils';
import { fmtViews } from '../formatters';
import { isClipLikeFilter, isShortsVideo, channelContentTabs, type ChannelContentFilter } from '../channelContentFilter';
import { YOUTUBE_COLOR, platformAccentColor, platformActiveBorder, vodCheckboxStyle } from '../platformColors';
import { platformBulkDownloadBtn, type PlatformStyleKey } from '../platformStyles';
import {
  cancelWarmYoutubePreviewFull,
  channelRowWarmKind,
  initialPreviewPreferHeight,
  measurePlayerHeightCap,
  PREVIEW_FAST_START_HEIGHT,
  seedWarmSessionAvailable,
  startEarlyPreviewSession,
  warmSessionAvailable,
  warmTwitchVodPreview,
  warmYoutubePreview,
  warmYoutubePreviewFull,
} from '../previewPlayerUtils';
import { CHANNEL_WARM_STATUS_BATCH_SIZE, prefetchWarmStatusBatch } from '../previewWarmStatus';
import ChannelClipThumb from '../components/ChannelClipThumb';
import ChannelListIndexBadge from '../components/ChannelListIndexBadge';
import PlatformVodIcon from '../components/PlatformVodIcon';
import { ChannelAvatar } from '../components/ChannelAvatar';
import type { AvatarPlatform } from '../channelAvatars';
import type { ChannelPreviewBadge, ListedChannelVideo, SavedChannel } from '../types';

/**
 * The detail pane of ONE selected channel in the CHANNELS tab: platform chips
 * (with inline slug editing), the hidden-by-filter counts, the SHOW / Range /
 * Sort filters, the live row, the VOD rows and the "+N more" reveal.
 *
 * Extracted from App.tsx (report.md #8) as a props-first component: every
 * input arrives as a prop, every side effect leaves through a callback, and it
 * imports nothing from App. `App` renders it with a single element.
 */

type PlatformName = 'Kick' | 'Twitch' | 'YouTube';

/** Live entry as the batch /channels/live endpoint returns it (the shape the
 *  live-player popup consumes). Kept structural so the panel never reaches
 *  into App for a type. */
export interface LiveEntry {
  platform: string;
  is_live: boolean;
  title: string;
  url: string;
  headers: Record<string, string>;
  type: string;
  /** Live frame the backend emits per platform (2026-11-23). */
  thumbnail?: string;
  thumbnail_url?: string;
  viewers?: number;
  started_at?: string;
  preview_url?: string;
  preview_height?: number;
  audio_url?: string;
  preview_ladder?: Array<{ height: number; url: string; width?: number; tbr?: number; muxed?: boolean }>;
}

/** Metadata carried straight into the preview/trim panel, so a list click does
 *  not wait for /api/info/video. */
export interface VodInfoHint {
  durationSec?: number;
  title?: string;
  thumbnailUrl?: string | null;
  createdAt?: string | null;
  views?: number | null;
  videoId?: string;
  channel?: string | null;
  skipNetwork?: boolean;
}

export interface PlatformFlags {
  kick: boolean;
  twitch: boolean;
  youtube: boolean;
}

interface Props {
  /** The channel this pane belongs to (the row's own record). */
  channel: SavedChannel;
  /** The currently selected channel record (same object; kept separate so the
   *  panel does not have to assume the caller's selection rule). */
  selectedChannel: SavedChannel | null;
  /** Global filters after the per-channel single-platform lock. */
  effectiveFlags: PlatformFlags;
  effectiveKickEnabled: boolean;
  effectiveTwitchEnabled: boolean;
  effectiveYoutubeEnabled: boolean;
  setKickEnabled: Dispatch<SetStateAction<boolean>>;
  setTwitchEnabled: Dispatch<SetStateAction<boolean>>;
  setYoutubeEnabled: Dispatch<SetStateAction<boolean>>;
  /** The single platform in focus for this channel (null = no unique focus). */
  selectedPlatform: AvatarPlatform | null;
  /** A chip click switches the visible rows AND the channel photo to it. */
  onSelectPlatform: (platform: AvatarPlatform) => void;
  youtubePlatformOnly: boolean;
  /** YouTube is among the VISIBLE platforms (the Show row drops Shorts then). */
  youtubeVisible: boolean;
  channelContentFilter: ChannelContentFilter;
  setChannelContentFilter: Dispatch<SetStateAction<ChannelContentFilter>>;
  clipRangeDays: number;
  setClipRangeDays: Dispatch<SetStateAction<number>>;
  /** Per-era clip counts from the ONE month-wide answer; drives the disabled state. */
  clipEraCounts: Record<number, number>;
  /** Which of those counts are a conclusion (the crawl covered the era). */
  clipEraProven: Record<number, boolean>;
  clipSort: 'date' | 'views';
  setClipSort: Dispatch<SetStateAction<'date' | 'views'>>;
  editingSlug: { channelId: string; platform: PlatformName } | null;
  editingSlugValue: string;
  setEditingSlug: Dispatch<SetStateAction<{ channelId: string; platform: PlatformName } | null>>;
  setEditingSlugValue: Dispatch<SetStateAction<string>>;
  startEditPlatformSlug: (channelId: string, platform: PlatformName) => void;
  commitEditPlatformSlug: () => void;
  channelsLoading: boolean;
  visibleChannelVideos: ListedChannelVideo[];
  selectedChannelVodUrls: Set<string>;
  setSelectedChannelVodUrls: Dispatch<SetStateAction<Set<string>>>;
  toggleChannelVodSelection: (vodUrl: string) => void;
  onBulkDownloadSelected: () => void;
  bulkDownloadPlatform: PlatformStyleKey;
  bulkDownloadPlatforms: Set<PlatformStyleKey>;
  canExpandChannelList: boolean;
  onExpandChannelList: () => void;
  selectedChannelFirstLiveEntry: LiveEntry | null;
  selectedChannelLiveEntries: LiveEntry[];
  onOpenLive: (
    entry: LiveEntry,
    entries: LiveEntry[],
    channelName?: string,
    channel?: SavedChannel | null,
  ) => void;
  onPrefetchLive: (entry: LiveEntry) => void;
  onSelectVod: (vodUrl: string, badge?: ChannelPreviewBadge, hint?: VodInfoHint) => void;
  onOpenExplore: (video: ListedChannelVideo) => void;
  frameMode: boolean;
  url: string;
  previewOpen: boolean;
  appWarmStatusCoversFirstWave: boolean;
}

export default function SelectedChannelPanel({
  channel: ch,
  selectedChannel,
  effectiveFlags,
  effectiveKickEnabled,
  effectiveTwitchEnabled,
  effectiveYoutubeEnabled,
  setKickEnabled,
  setTwitchEnabled,
  setYoutubeEnabled,
  selectedPlatform,
  onSelectPlatform,
  youtubePlatformOnly,
  youtubeVisible,
  channelContentFilter,
  setChannelContentFilter,
  clipRangeDays,
  clipEraCounts,
  clipEraProven,
  setClipRangeDays,
  clipSort,
  setClipSort,
  editingSlug,
  editingSlugValue,
  setEditingSlug,
  setEditingSlugValue,
  startEditPlatformSlug,
  commitEditPlatformSlug,
  channelsLoading,
  visibleChannelVideos,
  selectedChannelVodUrls,
  setSelectedChannelVodUrls,
  toggleChannelVodSelection,
  onBulkDownloadSelected: handleBulkDownloadChannelVods,
  bulkDownloadPlatform,
  bulkDownloadPlatforms,
  canExpandChannelList,
  onExpandChannelList: handleExpandChannelList,
  selectedChannelFirstLiveEntry,
  selectedChannelLiveEntries,
  onOpenLive: openLivePreview,
  onPrefetchLive: prefetchLiveSession,
  onSelectVod: selectVod,
  onOpenExplore: openExplorePlayer,
  frameMode,
  url,
  previewOpen,
  appWarmStatusCoversFirstWave,
}: Props) {
  const { t } = useI18n();
  useEffect(() => {
    if (previewOpen) return;
    // App's first status wave covers the first eight eligible rows. This pane
    // fills only the next bounded page; the batch helper dedupes repeated opens.
    const eligible = visibleChannelVideos
      .filter((v) => isPublicVideo(v) && v.content_kind !== 'clip' && !isSyntheticArchiveId(v.id))
      .map((v) => buildVodUrl(v))
      .filter(Boolean);
    const covered = appWarmStatusCoversFirstWave ? CHANNEL_WARM_STATUS_BATCH_SIZE : 0;
    const probeUrls = eligible.slice(covered, covered + CHANNEL_WARM_STATUS_BATCH_SIZE);
    if (!probeUrls.length) return;
    const timer = window.setTimeout(() => {
      void prefetchWarmStatusBatch(probeUrls, PREVIEW_FAST_START_HEIGHT).then(seedWarmSessionAvailable);
    }, 1_200);
    return () => window.clearTimeout(timer);
  }, [appWarmStatusCoversFirstWave, previewOpen, visibleChannelVideos]);

  // The photo is a READ of the focus, never the switcher: each platform is
  // keyed by its own slug, so Kick's picture is not hidden behind the composite
  // name that starts with the Twitch handle.
  const photoChannel = selectedPlatform === 'kick'
    ? ch.kickSlug
    : selectedPlatform === 'twitch'
      ? ch.twitchSlug
      : selectedPlatform === 'youtube'
        ? ch.youtubeSlug
        : ch.displayName;

  return (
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
        <ChannelAvatar channel={photoChannel || ch.displayName} size={18} platform={selectedPlatform ?? undefined} />
        {(['Kick', 'Twitch', 'YouTube'] as const).map((platform) => {
          const platformKey = platform.toLowerCase() as AvatarPlatform;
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
                  aria-pressed={selectedPlatform === platformKey}
                  data-platform-chip={platformKey}
                  onClick={(e) => {
                    // Plain click = switch. The old enable/disable glyph stays
                    // reachable with a modifier, so no affordance is lost.
                    if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) {
                      if (!chipLocked(enabled)) setEnabled((v) => !v);
                      return;
                    }
                    onSelectPlatform(platformKey);
                  }}
                  onKeyDown={(e) => {
                    if (e.key !== 'Enter' && e.key !== ' ') return;
                    e.preventDefault();
                    if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) {
                      if (!chipLocked(enabled)) setEnabled((v) => !v);
                    } else {
                      onSelectPlatform(platformKey);
                    }
                  }}
                  title={chipLocked(enabled)
                    ? t('At least one platform filter must stay on')
                    : t('Show {platform} — Alt+click to toggle', { platform })}
                  className={`flex items-center gap-1 px-2 py-0.5 border font-mono text-[10px] uppercase font-bold cursor-pointer select-none ${
                    enabled ? '' : 'opacity-40'
                  } ${selectedPlatform === platformKey ? 'ring-1 ring-white/40' : ''}`}
                  style={enabled ? { borderColor: color, color } : { borderColor: '#3f3f46' }}
                >
                  <span className="inline-flex shrink-0" aria-hidden="true">
                    <ChannelAvatar channel={slug} size={12} platform={platformKey} />
                  </span>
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
        {/* SECTION ORDER IS THE OWNER'S, verbatim (2026-11-15): "should have
            section for REAL vods from youtube, and section for videos. with
            videos being the left most one, since its the most searched by
            users." So on a YouTube-only view the first button is Videos (plain
            uploads, `vods`), the second is VODs (past broadcasts, `streams`),
            and Clips is not offered at all — "that one is for twitch and kick".
            Multi-platform keeps its order (VODs, Clips) and gains no
            streams button, because there the streams rows are merged into VODs
            (see selectChannelContent). Shorts is a YouTube-only concept: it is
            offered only where YouTube is the sole visible platform, or on a
            multi-platform view whose YouTube filter is OFF (owner, 2026-11-20). */}
        {(() => {
          // The ORDER is the owner's and it is asserted in
          // src/channelContentTabs.test.ts, not tucked into this JSX: a tab
          // order that only exists as markup cannot fail.
          const tabs = channelContentTabs({ youtubePlatformOnly, youtubeVisible });
          return tabs.map(({ key, label }) => (
            <button
              key={key}
              type="button"
              onClick={() => setChannelContentFilter(key)}
              className={`px-2 py-0.5 border font-bold ${
                channelContentFilter === key
                  ? 'border-white text-white bg-zinc-900'
                  : 'border-zinc-700 text-zinc-500 hover:text-white'
              }`}
            >
              {t(label)}
            </button>
          ));
        })()}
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
          ] as const).map((r) => {
            // "se não tem nada, vai pro próximo filtro" (owner, 2026-11-19): an era
            // whose emptiness the crawl PROVED is disabled, not offered. A zero the
            // crawl never earned — a page that ran out at the era's newer edge —
            // must not gray out a button that has clips behind it (measured
            // 2026-11-19 on jynxzi: 21 clips at 7-14 d behind a page holding only
            // ages 0.7-6.3 d).
            const empty = (clipEraCounts[r.days] ?? 0) === 0 && clipEraProven[r.days] === true;
            const selected = clipRangeDays === r.days;
            return (
              <button
                key={r.label}
                type="button"
                disabled={empty && !selected}
                title={empty ? t('No clips in this range') : undefined}
                onClick={() => setClipRangeDays(r.days)}
                className={`px-1.5 py-0.5 border ${
                  selected
                    ? 'border-white text-white bg-zinc-900'
                    : empty
                      ? 'border-zinc-800 text-zinc-700 cursor-not-allowed'
                      : 'border-zinc-700 text-zinc-500 hover:text-white'
                }`}
              >
                {r.label}
              </button>
            );
          })}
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
              onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); void openLivePreview(selectedChannelFirstLiveEntry, selectedChannelLiveEntries, selectedChannel?.displayName, selectedChannel); } }}
              onMouseEnter={() => void prefetchLiveSession(selectedChannelFirstLiveEntry)}
              className="flex items-center gap-1.5 px-1.5 py-1 rounded border border-red-800/40 bg-zinc-800/20 hover:bg-zinc-800/50 cursor-pointer"
            >
              <span className="h-1.5 w-1.5 rounded-full bg-red-500 animate-pulse shrink-0" />
              <span className="text-[9px] font-bold text-red-400 shrink-0">{t('● LIVE')}</span>
              <span className="text-[10px] text-zinc-300 truncate">{selectedChannelFirstLiveEntry.title}</span>
              <span className="text-[9px] text-zinc-500 shrink-0 ml-auto">{t('LIVE')}</span>
              {selectedChannelFirstLiveEntry.viewers != null && (
                <span
                  className="text-[9px] text-zinc-500 shrink-0 flex items-center gap-0.5"
                  title={`${selectedChannelFirstLiveEntry.viewers}${t(' watching')}`}
                >
                  <Eye size={9} />
                  {fmtViews(selectedChannelFirstLiveEntry.viewers)}
                </span>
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
              onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); void openLivePreview(selectedChannelFirstLiveEntry, selectedChannelLiveEntries, selectedChannel?.displayName, selectedChannel); } }}
              onMouseEnter={() => void prefetchLiveSession(selectedChannelFirstLiveEntry)}
              className="flex items-center gap-1.5 px-1.5 py-1 rounded border border-red-800/40 bg-zinc-800/20 hover:bg-zinc-800/50 cursor-pointer"
            >
              <span className="h-1.5 w-1.5 rounded-full bg-red-500 animate-pulse shrink-0" />
              <span className="text-[9px] font-bold text-red-400 shrink-0">{t('● LIVE')}</span>
              <span className="text-[10px] text-zinc-300 truncate">{selectedChannelFirstLiveEntry.title}</span>
              <span className="text-[9px] text-zinc-500 shrink-0 ml-auto">{t('LIVE')}</span>
              {selectedChannelFirstLiveEntry.viewers != null && (
                <span
                  className="text-[9px] text-zinc-500 shrink-0 flex items-center gap-0.5"
                  title={`${selectedChannelFirstLiveEntry.viewers}${t(' watching')}`}
                >
                  <Eye size={9} />
                  {fmtViews(selectedChannelFirstLiveEntry.viewers)}
                </span>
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
            // THE CLICK'S FIRST REQUEST STARTS HERE, not in the popup's mount
            // effect. `pointerdown` (and `focus`, for the keyboard) precedes
            // `click` on Windows, and the popup is only mounted a state update
            // + render + effect later — measured 2026-11-09: the warm click's
            // session request left the browser 94-483 ms after the click, while
            // the best arms finished in 322-330 ms. The popup claims this
            // session, so the click still creates exactly one.
            const earlyPreviewSession = () => {
              if (isSyntheticYt) return;
              startEarlyPreviewSession({
                url: fullUrl,
                durationSec: durSec ?? 0,
                preferHeight: initialPreviewPreferHeight(
                  isClipItem,
                  measurePlayerHeightCap(null),
                  { youtube: isYoutubePlatformLabel(v.platform) },
                ),
                // The hover warm already asked the backend whether this row's
                // snapshot can serve a session, and cached the answer. Unknown
                // (no hover, non-YouTube, older server) reads as "no disk lane"
                // so the click pays ONE request — the POST.
                sessionAvailable: warmSessionAvailable(fullUrl),
              });
            };
            return (
              <div
                key={`${v.platform}-${v.id}-${i}`}
                role="button"
                tabIndex={isSyntheticYt ? -1 : 0}
                aria-disabled={isSyntheticYt || undefined}
                title={isSyntheticYt ? t('Live chat capture — no video') : undefined}
                data-vod-row="true"
                data-vod-platform={(v.platform || '').toLowerCase()}
                // The instrument has to tell a 13-second item from a VOD (a soak
                // longer than the row is not a freeze) and a clip row from a VOD
                // row; parsing "0:13" out of the row's text is how the picker
                // chose a finished file and the soak blamed the player for it.
                data-vod-duration={durSec ?? undefined}
                data-vod-clip={isClipItem ? 'true' : undefined}
                // A SHORT IS WARMABLE AND USED TO BE THE ONE ROW EXCLUDED HERE.
                // `isShortItem` no longer vetoes: measured 2026-11-15, a cold
                // Short answered `POST /api/preview/session` in p50 17 625 ms
                // and the same id as `/watch?v=` in 20 726 ms — the row was
                // never slower, it was never warmed.
                data-youtube-warm={isYoutubePlatformLabel(v.platform) && !isMembersOnly && !isClipItem ? fullUrl : undefined}
                // THE ROW IS WHAT THE USER PRESSES. `onClick` (selectVod →
                // popup mount) runs a state update + render + effect later;
                // `pointerdown` precedes it on Windows by design, so the
                // session request leaves here. One session per URL: the popup
                // claims it (`takeEarlyPreviewSession`), and an unconsumed one
                // is deleted after 20 s.
                onPointerDown={earlyPreviewSession}
                onFocus={earlyPreviewSession}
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
                  onPointerDown={earlyPreviewSession}
                  onFocus={earlyPreviewSession}
                  onMouseEnter={() => {
                    // Same decision as the row body - one helper, one
                    // spelling rule (the platform is the UI LABEL). `short`
                    // is passed because the two flags disagree on a Short row
                    // (`isClipItem` is true for one, see `isLikelyClip`).
                    const warmKind = channelRowWarmKind(v.platform, {
                      clip: isClipItem,
                      short: isShortItem,
                    });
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
  );
}
