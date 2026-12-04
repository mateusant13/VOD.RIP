/**
 * Channel and video utility functions extracted from App.tsx.
 */

import { parseVideoTs, parseHmsDurationString, fmtDuration, fmtDaysAgo, fmtViews, fmtDateAndAgo } from './formatters';
import { isClipLikeFilter, isShortsVideo, normalizeChannelContentFilter, type ChannelContentFilter } from './channelContentFilter';
import type { ChannelVideo, SavedChannel, VideoInfo } from './types';

export function bestAvailableQuality(info: VideoInfo): string {
  if (info.qualities?.length) {
    return info.qualities[0].toLowerCase();
  }
  return 'source';
}

/** WS-4: prefer the original (non-auto-translated) YouTube title.
 * The backend already prefers original_title in its payloads; this helper is
 * the single display-path fallback for the frontend, so every render site
 * that receives both fields shows the PT original instead of the en copy. */
export function displayTitle(v: { title?: string | null; originalTitle?: string | null } | null | undefined): string {
  const original = v?.originalTitle?.trim();
  if (original) return original;
  return v?.title?.trim() || 'Untitled';
}

export function detectUrlPlatform(u: string): 'kick' | 'twitch' | 'youtube' | null {
  const l = u.toLowerCase();
  if (l.includes('kick.com')) return 'kick';
  if (l.includes('twitch.tv')) return 'twitch';
  if (l.includes('youtube.com') || l.includes('youtu.be')) return 'youtube';
  return null;
}

export function isClipUrl(u: string): boolean {
  const l = u.toLowerCase();
  if (l.includes('clips.twitch.tv')) return true;
  if (l.includes('twitch.tv') && l.includes('/clip/')) return true;
  if (l.includes('kick.com') && l.includes('/clips/')) return true;
  // YouTube shorts are not clips — use /api/info/video, /api/download/video paths
  return false;
}

export function channelVideoDurationSec(v: ChannelVodMetaInput): number | null {
  if (v.duration != null && v.duration > 0) return Math.floor(v.duration);
  if (v.duration_string) return parseHmsDurationString(v.duration_string);
  return null;
}

/** Full VOD length for trim sliders — never derived from the current trim end. */

export function videoInfoDurationSec(info: VideoInfo | null | undefined): number {
  if (!info) return 0;
  if (info.duration != null && info.duration > 0) return Math.floor(info.duration);
  const parsed = info.duration_string ? parseHmsDurationString(info.duration_string) : null;
  return parsed != null && parsed > 0 ? parsed : 0;
}

/** Apply backend-extracted VOD length to trim UI (fixes 3600/7200 placeholders). */
export function syncDurationFromPreviewSession(
  durationSec: number | undefined,
  cropStart: number,
  cropEnd: number,
): { start: number; end: number; duration: number } | null {
  if (!durationSec || durationSec <= 0) return null;
  const dur = Math.floor(durationSec);
  let end = cropEnd;
  let start = cropStart;
  if (end > dur || (start === 0 && (end === 3600 || end === 7200))) {
    end = dur;
  }
  if (start >= end) start = 0;
  return { start, end, duration: dur };
}

export const isMembersOnlyVideo = (v: Pick<ChannelVideo, 'availability'>): boolean =>
  v.availability === 'subscriber_only';

export const isPublicVideo = (v: Pick<ChannelVideo, 'availability'>): boolean =>
  !isMembersOnlyVideo(v);

export function isLikelyClip(v: ChannelVideo): boolean {
  // A YouTube Short IS a clip for every purpose here, and this branch comes
  // first because a Short matches none of the patterns below: its kind is
  // "short", not "clip", and a /shorts/ url contains neither "/clips/" nor
  // "/clip/" nor "clips.twitch.tv".
  //
  // It matters that this is first and that it returns before the duration cap.
  // mergeClipLists filters BOTH the incoming payload and the existing cache
  // through this function, so a Short that fell through here was deleted on
  // arrival and re-deleted on the next merge - the Shorts filter then had an
  // empty list to render no matter what the selector did. The cap is skipped
  // for the same reason the backend skips it: YouTube allows shorts up to
  // three minutes, and utils.py looks_like_clip_entry only caps duration for
  // non-YouTube platforms.
  if (isShortsVideo(v)) return true;
  if (v.content_kind === 'clip') {
    if (v.duration != null && v.duration > CLIP_MAX_DURATION_SEC) return false;
    return true;
  }
  if (v.platform === 'Kick' && v.id.toLowerCase().startsWith('clip_')) return true;
  const url = (v.url || '').toLowerCase();
  if (url.includes('/videos/') && !url.includes('/clips/') && !url.includes('/clip/')) {
    return false;
  }
  if (url.includes('/clips/') || url.includes('clips.twitch.tv') || url.includes('/clip/')) {
    if (v.duration != null && v.duration > CLIP_MAX_DURATION_SEC) return false;
    return true;
  }
  // Twitch GQL may return clip pages as twitch.tv/{login}/clip/{slug}
  if (v.platform === 'Twitch' && /\/clip\/[^/]+/i.test(url)) {
    if (v.duration != null && v.duration > CLIP_MAX_DURATION_SEC) return false;
    return true;
  }
  return false;
}

export function channelVideoKey(v: ChannelVideo): string {
  return `${v.platform}:${v.id}`;
}

/**
 * Extract a YouTube video id from a /watch?v=, /shorts/, /embed/, or youtu.be URL.
 * Returns null for non-YouTube URLs.
 */
function youtubeVideoId(url: string): string | null {
  const l = (url || '').toLowerCase();
  if (!l.includes('youtube.com') && !l.includes('youtu.be')) return null;
  const m = l.match(/(?:[?&]v=|\/shorts\/|\/embed\/|youtu\.be\/)([a-z0-9_-]{11})/i);
  return m ? m[1] : null;
}

/** Canonical YouTube URL for a video id — prefer /watch?v= for VODs, /shorts/ if explicitly a short. */
function youtubeCanonicalUrl(id: string, preferShorts: boolean): string {
  return preferShorts
    ? `https://www.youtube.com/shorts/${id}`
    : `https://www.youtube.com/watch?v=${id}`;
}

/**
 * Channel rows arrive with the UI LABEL, not a slug.
 *
 * `/api/channel/videos` sends `"platform": "YouTube"` / `"Twitch"` / `"Kick"`, and
 * this module's own filters compare those labels (`v.platform === 'Kick'` above).
 * App.tsx nevertheless compared `v.platform === 'youtube'` in SIX places, so on a
 * real row every one of them was dead:
 *
 *   * the channel-list YouTube batch warm never selected anything;
 *   * `data-youtube-warm` was never rendered, so the scroll-bound warm bound no
 *     rows;
 *   * the row's own hover took the `else` branch and called the Twitch warm, which
 *     refuses a YouTube URL - so a YouTube VOD row warmed NOTHING.
 *
 * Measured on the wire 2026-10-28 (`backend/routers/channels.py:912`). Same defect
 * class as `pickChannelRowVodToWarm` (§67) - a fixture that agrees with the code
 * instead of with the wire keeps it green, so the predicate is shared and tested
 * with the label spelling.
 */
export function isYoutubePlatformLabel(platform?: string | null): boolean {
  return (platform ?? '').trim().toLowerCase() === 'youtube';
}

export function isTwitchPlatformLabel(platform?: string | null): boolean {
  return (platform ?? '').trim().toLowerCase() === 'twitch';
}

export function mapApiChannelItem(v: ChannelVideo & { thumbnail?: string | null }): ChannelVideo {
  return {
    ...v,
    thumbnail_url: v.thumbnail_url ?? v.thumbnail ?? null,
  };
}

function mergeChannelVideoFields(prev: ChannelVideo | undefined, incoming: ChannelVideo): ChannelVideo {
  const v = mapApiChannelItem(incoming);
  if (!prev) return v;
  return {
    ...prev,
    ...v,
    created_at: v.created_at ?? prev.created_at ?? null,
    views: v.views ?? prev.views ?? null,
    duration: v.duration ?? prev.duration ?? null,
    duration_string: v.duration_string ?? prev.duration_string ?? null,
    thumbnail_url: v.thumbnail_url ?? prev.thumbnail_url ?? null,
  };
}

/** Merge feeds newest-first; incoming wins on duplicate ids (metadata refresh). */

export function mergeVodLists(
  existing: ChannelVideo[],
  incoming: ChannelVideo[],
  opts?: { prunePlatforms?: string[] },
): ChannelVideo[] {
  const map = new Map<string, ChannelVideo>();
  // Watchdog synthetic rows have no real video — never let them into the cache.
  const mappedIncoming = filterSyntheticRows(incoming).map(mapApiChannelItem);
  const incomingKeys = new Set(mappedIncoming.map(channelVideoKey));
  // a platform with zero incoming videos almost always means a soft
  // failed/partial fetch (bot-gate, network). Pruning then wipes the cached list.
  const platformsWithIncoming = new Set(mappedIncoming.map((v) => v.platform));

  for (const v of filterSyntheticRows(existing)) {
    // Always drop cached subscriber-only entries — YouTube API no longer returns them.
    if (v.availability === 'subscriber_only') continue;
    // When a platform was fully refreshed, prune cached entries absent from the fresh list.
    // Only prune platforms that actually have fresh data; empty incoming preserves cache.
    if (opts?.prunePlatforms?.includes(v.platform) && platformsWithIncoming.has(v.platform) && !incomingKeys.has(channelVideoKey(v))) continue;
    map.set(channelVideoKey(v), v);
  }
  for (const v of mappedIncoming) {
    const k = channelVideoKey(v);
    map.set(k, mergeChannelVideoFields(map.get(k), v));
  }
  return Array.from(map.values()).sort(
    (a, b) => parseVideoTs(b.created_at) - parseVideoTs(a.created_at),
  );
}

/** Merge clip feeds; incoming wins on duplicate ids. Sorted by created_at desc (newest first).
 * previously 'by views' was an artifact; all channel surfaces want newest-first
 * consistently with mergeVodLists (8dd6481). */

export function mergeClipLists(
  existing: ChannelVideo[],
  incoming: ChannelVideo[],
  opts?: { prunePlatforms?: string[] },
): ChannelVideo[] {
  const map = new Map<string, ChannelVideo>();
  const mappedIncoming = filterSyntheticRows(incoming).map(mapApiChannelItem).filter(isLikelyClip);
  const incomingKeys = new Set(mappedIncoming.map(channelVideoKey));
  // Empty incoming for a platform means a soft/partial fetch — don't wipe cache.
  const platformsWithIncoming = new Set(mappedIncoming.map((v) => v.platform));

  for (const v of filterSyntheticRows(existing).filter(isLikelyClip)) {
    // Always drop cached subscriber-only entries.
    if (v.availability === 'subscriber_only') continue;
    if (opts?.prunePlatforms?.includes(v.platform) && platformsWithIncoming.has(v.platform) && !incomingKeys.has(channelVideoKey(v))) continue;
    map.set(channelVideoKey(v), v);
  }
  for (const v of mappedIncoming) {
    const k = channelVideoKey(v);
    map.set(k, mergeChannelVideoFields(map.get(k), v));
  }
  // Clips: newest-first
  return Array.from(map.values()).sort(
    (a, b) => parseVideoTs(b.created_at) - parseVideoTs(a.created_at),
  );
}

export function sortChannelVideosByMode(videos: ChannelVideo[], clips: boolean): ChannelVideo[] {
  return [...videos].sort(
    clips
      ? (a, b) => {
          const ta = parseVideoTs(a.created_at);
          const tb = parseVideoTs(b.created_at);
          if (ta === 0 && tb === 0) return 0;
          if (ta === 0) return 1;
          if (tb === 0) return -1;
          return tb - ta;
        }
      : (a, b) => {
          const ta = parseVideoTs(a.created_at);
          const tb = parseVideoTs(b.created_at);
          // Null/empty dates sort to end (never above valid dates)
          if (ta === 0 && tb === 0) return 0;
          if (ta === 0) return 1;
          if (tb === 0) return -1;
          return tb - ta; // newest first
        },
  );
}

function recentChannelVideos(sorted: ChannelVideo[]): ChannelVideo[] {
  const cutoff = Date.now() - CHANNEL_RECENT_DAYS * 86_400_000;
  const recent = sorted.filter((v) => {
    const ts = parseVideoTs(v.created_at);
    return ts === 0 || ts >= cutoff;
  });
  return recent.length > 0 ? recent : sorted;
}

/** Slice a platform list for display — 14-day window first, full cache after Show more. */
export function channelPlatformVisibleSlice(
  videos: ChannelVideo[],
  visibleLimit: number,
  beyondRecent: boolean,
  clips: boolean,
): ChannelVideo[] {
  const sorted = sortChannelVideosByMode(videos, clips);
  if (!beyondRecent && sorted.length > 0) {
    return recentChannelVideos(sorted).slice(0, visibleLimit);
  }
  return sorted.slice(0, visibleLimit);
}

export function channelPlatformCanExpand(
  videos: ChannelVideo[],
  visibleLimit: number,
  beyondRecent: boolean,
  clips: boolean,
  hasMore = false,
): boolean {
  const sorted = sortChannelVideosByMode(videos, clips);
  if (visibleLimit < sorted.length) return true;
  // Backend reported deeper pages past the cached list — the button must
  // stay up so show-more can keep fetching.
  if (hasMore) return true;
  if (!beyondRecent) {
    const recent = recentChannelVideos(sorted);
    if (recent.length > 0 && recent.length < sorted.length) return true;
  }
  return false;
}

/** Next page cursor for a channel list, or undefined when no deeper pages
 * exist (backend has_more=false). */
export function nextChannelPage(hasMore: boolean, current: number | undefined): number | undefined {
  if (!hasMore) return undefined;
  return (current ?? 1) + 1;
}

/** Whether a Show-more page response must be ignored: a NEWER page already
 *  landed (the stored cursor is past this response's page), so merging it
 *  would regress the cursor and interleave rows out of order. A page fetch
 *  never carries a page < 2; an undefined cursor (no page landed yet) is
 *  never stale. */
export function stalePageResponse(pageNum: number, landedPage: number | undefined): boolean {
  return pageNum < (landedPage ?? 1);
}

/** True when revealing the next expand step pierces past the cached rows AND
 * the backend still has deeper pages — i.e. show-more must fetch page N+1. */
export function channelShowMoreNeedsFetch(
  videos: ChannelVideo[],
  visibleLimit: number,
  hasMore: boolean,
  step: number = CHANNEL_EXPAND_STEP,
): boolean {
  return hasMore && visibleLimit + step > videos.length;
}

/** Effective platform filter flags for a channel. A channel with exactly one
 * platform forces that platform ON regardless of the global toggle, so its
 * content can never be hidden (e.g. a Twitch-only channel with the global
 * Twitch filter off). The persisted global flags are never mutated — only the
 * returned copy is adjusted. */
export function effectivePlatformFlags(
  ch: Pick<SavedChannel, 'kickSlug' | 'twitchSlug' | 'youtubeSlug'> | null | undefined,
  flags: { kick: boolean; twitch: boolean; youtube: boolean },
): { kick: boolean; twitch: boolean; youtube: boolean } {
  const hasKick = Boolean(ch?.kickSlug?.trim());
  const hasTwitch = Boolean(ch?.twitchSlug?.trim());
  const hasYoutube = Boolean(ch?.youtubeSlug?.trim());
  if (Number(hasKick) + Number(hasTwitch) + Number(hasYoutube) !== 1) {
    return { kick: flags.kick, twitch: flags.twitch, youtube: flags.youtube };
  }
  return {
    kick: hasKick || flags.kick,
    twitch: hasTwitch || flags.twitch,
    youtube: hasYoutube || flags.youtube,
  };
}

/** Gap 2: rows cached for a platform whose effective filter is OFF. The list
 * silently drops them (e.g. 48 Kick VODs hidden by channel_kick_enabled=false
 * on a multi-platform channel), which reads as "zero VODs". Returns the
 * per-platform hidden counts so the UI can say so instead. */
export function hiddenPlatformCounts(
  ch: Pick<SavedChannel, 'vodVideos' | 'clipVideos'> | null | undefined,
  flags: { kick: boolean; twitch: boolean; youtube: boolean },
  mode: ChannelContentFilter,
): { platform: 'Kick' | 'Twitch' | 'YouTube'; count: number }[] {
  if (!ch) return [];
  // `shorts` reads the clips payload too (see channelContentFilter RULE 2), so
  // it must count rows in the same list the Shorts filter actually shows.
  const list = isClipLikeFilter(mode) ? (ch.clipVideos ?? []) : (ch.vodVideos ?? []);
  const off: { platform: 'Kick' | 'Twitch' | 'YouTube'; count: number }[] = [];
  for (const [platform, on] of [
    ['Kick', flags.kick],
    ['Twitch', flags.twitch],
    ['YouTube', flags.youtube],
  ] as const) {
    if (on) continue;
    const count = list.filter(
      (v) =>
        v.platform === platform &&
        isPublicVideo(v) &&
        // The vods rows drop a Short by the same /shorts/ rule the VODs list
        // uses, so counting by content_kind alone would report a hidden count
        // for rows the VODs tab does not show. Streams are a closed set, and
        // the clip-like modes count the whole clips payload.
        (isClipLikeFilter(mode)
          ? true
          : mode === 'streams'
            ? v.content_kind === 'stream'
            : v.content_kind !== 'clip' && !isShortsVideo(v)),
    ).length;
    if (count > 0) off.push({ platform, count });
  }
  return off;
}

export function channelClipsMissing(
  ch: SavedChannel,
  kickOn: boolean,
  twitchOn: boolean,
  youtubeOn = false,
): boolean {
  const clips = ch.clipVideos ?? [];
  const fetched = ch.clipPlatformsFetched ?? {};
  if (!ch.clipsFetched && clips.length === 0) return true;
  if (kickOn && ch.kickSlug?.trim() && !clips.some((v) => v.platform === 'Kick') && !fetched.Kick) {
    return true;
  }
  if (twitchOn && ch.twitchSlug?.trim() && !clips.some((v) => v.platform === 'Twitch') && !fetched.Twitch) {
    return true;
  }
  if (youtubeOn && ch.youtubeSlug?.trim() && !clips.some((v) => v.platform === 'YouTube') && !fetched.YouTube) {
    return true;
  }
  return false;
}

/** YouTube stream archives (/streams) — stored in vodVideos with content_kind stream. */
export function channelStreamsMissing(
  ch: SavedChannel,
  youtubeOn: boolean,
): boolean {
  if (!youtubeOn || !ch.youtubeSlug?.trim()) return false;
  if (!ch.streamsFetched) return true;
  return false;
}

/** Mirror of `channelClipsMissing` for the VODs cache. */

export function channelVodsMissing(
  ch: SavedChannel,
  kickOn: boolean,
  twitchOn: boolean,
  youtubeOn = false,
): boolean {
  const vods = ch.vodVideos ?? [];
  const fetched = ch.vodPlatformsFetched ?? {};
  if (!ch.updatedAt && vods.length === 0) return true;
  if (kickOn && ch.kickSlug?.trim() && !vods.some((v) => v.platform === 'Kick') && !fetched.Kick) {
    return true;
  }
  if (twitchOn && ch.twitchSlug?.trim() && !vods.some((v) => v.platform === 'Twitch') && !fetched.Twitch) {
    return true;
  }
  if (youtubeOn && ch.youtubeSlug?.trim()
    && !vods.some((v) => v.platform === 'YouTube' && v.content_kind !== 'stream')
    && !fetched.YouTube) {
    return true;
  }
  return false;
}

/** True when the UI can show cached rows for the current platform toggles. */
export function channelHasCachedContent(
  ch: SavedChannel,
  mode: ChannelContentFilter,
  kickOn: boolean,
  twitchOn: boolean,
  youtubeOn: boolean,
): boolean {
  if (mode === 'shorts') {
    // Only a YouTube row can be a Short, so a Kick/Twitch channel legitimately
    // has nothing cached here - reporting the clips cache as a shorts cache
    // would make the empty Shorts tab look like a failed fetch.
    const shorts = (ch.clipVideos ?? []).filter(isShortsVideo);
    return shorts.some((v) => isPublicVideo(v));
  }
  if (mode === 'clips') {
    // A Short is not shown by the Clips filter, so a clips cache holding only
    // Shorts must not read as a populated Clips tab - it would skip the fetch
    // that fills the tab and the user sees an empty list with no spinner.
    const clips = (ch.clipVideos ?? []).filter((v) => !isShortsVideo(v));
    if (kickOn && ch.kickSlug?.trim() && clips.some((v) => v.platform === 'Kick')) return true;
    if (twitchOn && ch.twitchSlug?.trim() && clips.some((v) => v.platform === 'Twitch')) return true;
    if (youtubeOn && ch.youtubeSlug?.trim() && clips.some((v) => v.platform === 'YouTube')) return true;
    return false;
  }
  if (mode === 'streams') {
    return (ch.vodVideos ?? []).some((v) => v.content_kind === 'stream');
  }
  // Same rule the VODs list uses: a Short is not a VOD row, so it must not make
  // this report "cached" for a list that will not show it.
  const vods = (ch.vodVideos ?? []).filter(
    (v) => v.content_kind !== 'stream' && v.content_kind !== 'clip' && !isShortsVideo(v),
  );
  if (kickOn && ch.kickSlug?.trim() && vods.some((v) => v.platform === 'Kick')) return true;
  if (twitchOn && ch.twitchSlug?.trim() && vods.some((v) => v.platform === 'Twitch')) return true;
  if (youtubeOn && ch.youtubeSlug?.trim() && vods.some((v) => v.platform === 'YouTube')) return true;
  return false;
}

/** Order channels for the one-shot incremental sync so channels that never
 * loaded (just added, or a prior fetch errored — `updatedAt` empty) run first,
 * ahead of fully-cached channels. Within each group the saved order is
 * preserved (stable), so the rest of the list is untouched. */
export function orderChannelsForSync(channels: SavedChannel[]): SavedChannel[] {
  return [...channels].sort((a, b) => {
    const aFresh = !(a.updatedAt ?? '');
    const bFresh = !(b.updatedAt ?? '');
    if (aFresh !== bFresh) return aFresh ? -1 : 1;
    return 0;
  });
}

function clipPlatformFetchDone(
  platform: 'Kick' | 'Twitch' | 'YouTube',
  incoming: ChannelVideo[],
  errs: Record<string, string>,
  attempted?: boolean,
): boolean {
  return attempted || incoming.some((v) => v.platform === platform) || Boolean(errs[platform]);
}

/** Mark platforms fetched after a completed API attempt (empty OK; errors count too). */
export function mergeClipPlatformsFetched(
  prev: Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>>,
  ch: Pick<SavedChannel, 'kickSlug' | 'twitchSlug' | 'youtubeSlug'>,
  incoming: ChannelVideo[],
  errs: Record<string, string>,
  attempted: Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>> = {},
): Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>> {
  const out = { ...prev };
  if (ch.kickSlug?.trim() && clipPlatformFetchDone('Kick', incoming, errs, attempted.Kick)) out.Kick = true;
  if (ch.twitchSlug?.trim() && clipPlatformFetchDone('Twitch', incoming, errs, attempted.Twitch)) out.Twitch = true;
  if (ch.youtubeSlug?.trim() && clipPlatformFetchDone('YouTube', incoming, errs, attempted.YouTube)) out.YouTube = true;
  return out;
}

export function mergeVodPlatformsFetched(
  prev: Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>>,
  ch: Pick<SavedChannel, 'kickSlug' | 'twitchSlug' | 'youtubeSlug'>,
  incoming: ChannelVideo[],
  errs: Record<string, string>,
  attempted: Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>> = {},
): Partial<Record<'Kick' | 'Twitch' | 'YouTube', boolean>> {
  const out = { ...prev };
  if (ch.kickSlug?.trim() && clipPlatformFetchDone('Kick', incoming, errs, attempted.Kick)) out.Kick = true;
  if (ch.twitchSlug?.trim() && clipPlatformFetchDone('Twitch', incoming, errs, attempted.Twitch)) out.Twitch = true;
  if (ch.youtubeSlug?.trim() && clipPlatformFetchDone('YouTube', incoming, errs, attempted.YouTube)) out.YouTube = true;
  return out;
}

/** Resolve Twitch/Kick thumbnail templates with width/height placeholders. */
export function resolveVideoThumbnail(
  url: string | null | undefined,
  width = 160,
  height = 90,
): string | null {
  if (!url?.trim()) return null;
  const w = String(width);
  const h = String(height);
  return url
    .replace(/%\{width\}/g, w)
    .replace(/%\{height\}/g, h)
    .replace(/\{width\}/g, w)
    .replace(/\{height\}/g, h);
}

/** Cached channel VOD/clip thumbnail for a URL (buildVodUrl match). */
export function findCachedVideoThumbnail(
  videoUrl: string,
  channels: SavedChannel[],
): string | null {
  const needle = videoUrl.trim().toLowerCase();
  if (!needle) return null;
  for (const ch of channels) {
    const videos = [...(ch.vodVideos ?? []), ...(ch.clipVideos ?? [])];
    for (const v of videos) {
      if (buildVodUrl(v).trim().toLowerCase() === needle) {
        return v.thumbnail_url ?? null;
      }
    }
  }
  return null;
}

/**
 * Watchdog chat-capture rows fall back to a synthetic id
 * (``<platform>-live-<slug>-<epoch-ms>``) when no real YouTube videoId could
 * be extracted at capture time — there is NO video for that id, so preview /
 * download affordances must not build a watch URL from it. Real YouTube ids
 * are 11 chars of [A-Za-z0-9_-]; this shape is unique to the watchdog
 * fallback (backend/services/archive_watchdog.py `_start_capture`).
 */
export function isSyntheticArchiveId(id: string | null | undefined): boolean {
  return /^[a-z]+-live-[a-z0-9_]+-\d+$/.test(id ?? '');
}

/** Drop watchdog synthetic rows from channel vod/clip lists — they have no
 * real video and must never render as cards (WS-5). */
export function filterSyntheticRows(rows: ChannelVideo[]): ChannelVideo[] {
  return rows.filter((v) => !isSyntheticArchiveId(v.id));
}

export function buildVodUrl(v: ChannelVideo): string {
  // Watchdog synthetic ids (<platform>-live-<slug>-<ms>) have no real video
  // on ANY platform — never build a watch URL from them, even when a
  // backend-built URL was persisted next to the row (callers treat '' as
  // "no URL" and drop preview/warm affordances).
  if (isSyntheticArchiveId(v.id)) return '';
  const isTw = v.platform === 'Twitch';
  const isClip = isLikelyClip(v);
  const twitchId = isTw && v.id.startsWith('v') ? v.id.slice(1) : v.id;
  if (v.url) {
    const u = v.url;
    if (!isTw && isClip && u.includes('/videos/') && !u.includes('/clips/')) {
      const slug = v.channel || u.match(/kick\.com\/([^/]+)/i)?.[1] || '';
      return `https://kick.com/${slug}/clips/${v.id}`;
    }
    return u;
  }
  if (isTw) {
    return isClip
      ? `https://clips.twitch.tv/${twitchId}`
      : `https://www.twitch.tv/videos/${twitchId}`;
  }
  if (v.platform === 'YouTube') {
    if (v.url) return v.url;
    return `https://www.youtube.com/watch?v=${v.id}`;
  }
  return isClip
    ? `https://kick.com/${v.channel || ''}/clips/${v.id}`
    : `https://kick.com/${v.channel || ''}/videos/${v.id}`;
}

/** Display name stored on SavedChannel — derived from per-platform slugs. */
export function deriveChannelDisplayName(
  kickSlug: string,
  twitchSlug: string,
  youtubeSlug = '',
): string {
  const parts: string[] = [];
  const seen = new Set<string>();
  for (const raw of [twitchSlug, kickSlug, youtubeSlug]) {
    const s = raw.trim();
    if (!s) continue;
    const key = s.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    parts.push(s);
  }
  return parts.join(' / ');
}

/** Slugs for a VOD/clip URL — Twitch /videos/{id} needs channelLogin from API metadata. */
export function slugFromVideoUrl(
  url: string,
  platform: 'kick' | 'twitch' | 'youtube' | null,
  uploader?: string | null,
  channelLogin?: string | null,
): { kickSlug: string; twitchSlug: string; youtubeSlug: string } {
  const trimmed = url.trim();
  const lower = trimmed.toLowerCase();
  const login = (channelLogin || uploader || '').trim();
  const all = (slug: string) => ({ kickSlug: slug, twitchSlug: slug, youtubeSlug: slug });

  if (platform === 'youtube' || lower.includes('youtube.com') || lower.includes('youtu.be')) {
    const fromUrl = youtubeSlugFromChannelUrl(trimmed);
    if (fromUrl) return { kickSlug: '', twitchSlug: '', youtubeSlug: fromUrl };
    const handle = trimmed.match(/youtube\.com\/@([^/?#]+)/i)?.[1];
    const slug = handle || login;
    if (slug) return all(slug);
    return { kickSlug: '', twitchSlug: '', youtubeSlug: '' };
  }

  if (platform === 'kick' || lower.includes('kick.com')) {
    const path = trimmed.match(/kick\.com\/([^/?#]+)(?:\/([^/?#]+))?/i);
    const seg1 = path?.[1] ?? '';
    const seg2 = (path?.[2] ?? '').toLowerCase();
    if (seg1 && !['videos', 'clips'].includes(seg1.toLowerCase())) {
      if (!seg2 || seg2 === 'videos' || seg2 === 'clips') {
        return all(seg1);
      }
    }
    if (login) return all(login);
    return { kickSlug: '', twitchSlug: '', youtubeSlug: '' };
  }

  if (platform === 'twitch' || lower.includes('twitch.tv')) {
    const loginPath = trimmed.match(/twitch\.tv\/([^/?#]+)\/clip\//i);
    const loginSeg = loginPath?.[1]?.toLowerCase();
    if (loginSeg && !['videos', 'clip', 'directory', 'clips'].includes(loginSeg)) {
      return all(loginPath![1]);
    }
    if (login) return all(login);
    return { kickSlug: '', twitchSlug: '', youtubeSlug: '' };
  }

  if (login) return all(login);
  return { kickSlug: '', twitchSlug: '', youtubeSlug: '' };
}

export function isChannelAlreadySaved(
  kickSlug: string,
  twitchSlug: string,
  channels: SavedChannel[],
  youtubeSlug = '',
): boolean {
  const k = kickSlug.trim().toLowerCase();
  const t = twitchSlug.trim().toLowerCase();
  const y = youtubeSlug.trim().toLowerCase();
  if (!k && !t && !y) return false;
  return channels.some((ch) => {
    const ck = (ch.kickSlug || '').toLowerCase();
    const ct = (ch.twitchSlug || '').toLowerCase();
    const cy = (ch.youtubeSlug || '').toLowerCase();
    for (const slug of [k, t, y]) {
      if (!slug) continue;
      if (slug === ck || slug === ct || slug === cy) return true;
    }
    return false;
  });
}

/**
 * Live entries from the backend poll, filtered to genuinely-live rows and
 * deduplicated by URL. A duplicate stream URL in the `live` list would render
 * duplicate badge rows and duplicate fallback/platform entries in the popup,
 * so it is squashed here — the single chokepoint every consumer reads.
 */
export function dedupeLiveEntries<T extends { url?: string; is_live?: boolean }>(entries: readonly T[]): T[] {
  if (!entries?.length) return [];
  const seen = new Set<string>();
  const out: T[] = [];
  for (const e of entries) {
    if (!e?.is_live || !e.url) continue;
    if (seen.has(e.url)) continue;
    seen.add(e.url);
    out.push(e);
  }
  return out;
}

/** Default watch order. Keep the caller's order within each platform group. */
export function preferReplayLiveEntries<T extends { platform?: string }>(entries: readonly T[]): T[] {
  const replayCapable = (entry: T) => /^(kick|twitch)$/i.test(entry.platform ?? '');
  return [...entries].sort((a, b) => Number(replayCapable(b)) - Number(replayCapable(a)));
}

/** Parse YouTube channel handle/id from a channel URL (not watch/shorts links). */
export function youtubeSlugFromChannelUrl(raw: string): string {
  const trimmed = raw.trim();
  const lower = trimmed.toLowerCase();
  if (!lower.includes('youtube.com') && !lower.includes('youtu.be')) return '';
  const handle = trimmed.match(/youtube\.com\/@([^/?#]+)/i)?.[1];
  if (handle) return handle;
  const channelId = trimmed.match(/youtube\.com\/channel\/(UC[^/?#]+)/i)?.[1];
  if (channelId) return channelId;
  const custom = trimmed.match(/youtube\.com\/c\/([^/?#]+)/i)?.[1];
  if (custom) return custom;
  const user = trimmed.match(/youtube\.com\/user\/([^/?#]+)/i)?.[1];
  if (user) return user;
  return '';
}

export function parseChannelInput(raw: string): {
  displayName: string;
  kickSlug: string;
  twitchSlug: string;
  youtubeSlug: string;
} {
  const trimmed = raw.trim();
  if (!trimmed) return { displayName: '', kickSlug: '', twitchSlug: '', youtubeSlug: '' };
  const lower = trimmed.toLowerCase();
  if (lower.includes('kick.com')) {
    const m = trimmed.match(/kick\.com\/([^/?#]+)/i);
    const slug = m?.[1] || trimmed;
    return { displayName: slug, kickSlug: slug, twitchSlug: '', youtubeSlug: '' };
  }
  if (lower.includes('twitch.tv')) {
    const m = trimmed.match(/twitch\.tv\/([^/?#]+)/i);
    const slug = m?.[1] || trimmed;
    return { displayName: slug, kickSlug: '', twitchSlug: slug, youtubeSlug: '' };
  }
  if (lower.includes('youtube.com') || lower.includes('youtu.be')) {
    const yt = youtubeSlugFromChannelUrl(trimmed);
    if (yt) return { displayName: yt, kickSlug: '', twitchSlug: '', youtubeSlug: yt };
    const tail = trimmed.replace(/^https?:\/\//, '').split('/').pop()?.split('?')[0] || trimmed;
    if (['videos', 'shorts', 'streams', 'featured', 'playlists', 'watch'].includes(tail.toLowerCase())) {
      return { displayName: '', kickSlug: '', twitchSlug: '', youtubeSlug: '' };
    }
    return { displayName: tail, kickSlug: '', twitchSlug: '', youtubeSlug: tail };
  }
  const slug = trimmed.replace(/^https?:\/\//, '').split('/').pop()?.split('?')[0] || trimmed;
  return { displayName: slug, kickSlug: slug, twitchSlug: slug, youtubeSlug: '' };
}

export type ChannelLinkPlatform = 'kick' | 'twitch' | 'youtube';

export type ChannelLinkDraft = {
  kickSlug: string;
  twitchSlug: string;
  youtubeSlug: string;
  kickEnabled: boolean;
  twitchEnabled: boolean;
  youtubeEnabled: boolean;
  detectedFrom: ChannelLinkPlatform | null;
};

export function detectChannelLinkSource(raw: string): ChannelLinkPlatform | null {
  const lower = raw.trim().toLowerCase();
  if (lower.includes('kick.com')) return 'kick';
  if (lower.includes('twitch.tv')) return 'twitch';
  if (lower.includes('youtube.com') || lower.includes('youtu.be')) return 'youtube';
  // A bare @handle is a YouTube handle, not a Kick/Twitch login. Treating it
  // as a generic name cross-fills phantom platforms and makes the channel
  // grid wait for three crawls before painting any row.
  if (lower.startsWith('@')) return 'youtube';
  return null;
}

/** Prefill the platform named by a pasted URL/handle; bare names still cross-fill. */
export function channelLinkDraftFromParsed(
  parsed: ReturnType<typeof parseChannelInput>,
  raw = '',
): ChannelLinkDraft {
  const detectedFrom = detectChannelLinkSource(raw);
  const guess = parsed.displayName || parsed.kickSlug || parsed.twitchSlug || parsed.youtubeSlug;
  if (detectedFrom) {
    // A pasted URL/handle names ONE real account. Guessing the other two
    // from the same string creates channels with bogus Kick/Twitch slugs;
    // the grid then waits for all three crawls before painting any row.
    const slug = parsed[`${detectedFrom}Slug` as const]
      || (detectedFrom === 'youtube'
        ? youtubeSlugFromChannelUrl(raw) || raw.trim().replace(/^@+/, '')
        : '');
    return {
      kickSlug: detectedFrom === 'kick' ? slug : '',
      twitchSlug: detectedFrom === 'twitch' ? slug : '',
      youtubeSlug: detectedFrom === 'youtube' ? slug : '',
      kickEnabled: detectedFrom === 'kick',
      twitchEnabled: detectedFrom === 'twitch',
      youtubeEnabled: detectedFrom === 'youtube',
      detectedFrom,
    };
  }
  return {
    kickSlug: parsed.kickSlug || guess,
    twitchSlug: parsed.twitchSlug || guess,
    youtubeSlug: parsed.youtubeSlug || guess,
    kickEnabled: true,
    twitchEnabled: true,
    youtubeEnabled: true,
    detectedFrom,
  };
}

export function normalizeChannelLinkSlug(platform: ChannelLinkPlatform, value: string): string {
  let s = value.trim();
  if (platform === 'youtube') {
    return youtubeSlugFromChannelUrl(s) || s.replace(/^@+/, '');
  }
  return s.replace(/^@+/, '').toLowerCase();
}

export function channelLinkWillAddSummary(draft: ChannelLinkDraft): string | null {
  const rows: { platform: string; slug: string }[] = [];
  if (draft.kickEnabled && draft.kickSlug.trim()) {
    rows.push({ platform: 'Kick', slug: draft.kickSlug.trim() });
  }
  if (draft.twitchEnabled && draft.twitchSlug.trim()) {
    rows.push({ platform: 'Twitch', slug: draft.twitchSlug.trim() });
  }
  if (draft.youtubeEnabled && draft.youtubeSlug.trim()) {
    rows.push({ platform: 'YouTube', slug: draft.youtubeSlug.trim() });
  }
  if (!rows.length) return null;
  const slugs = rows.map((r) => r.slug.toLowerCase());
  const allSame = slugs.every((s) => s === slugs[0]);
  if (allSame) {
    return `${rows[0].slug} · ${rows.map((r) => r.platform).join(' · ')}`;
  }
  return rows.map((r) => `${r.platform}: ${r.slug}`).join(' · ');
}

export function channelLinkDraftSlugs(draft: ChannelLinkDraft): {
  kick: string;
  twitch: string;
  youtube: string;
} {
  return {
    kick: draft.kickEnabled ? normalizeChannelLinkSlug('kick', draft.kickSlug) : '',
    twitch: draft.twitchEnabled ? normalizeChannelLinkSlug('twitch', draft.twitchSlug) : '',
    youtube: draft.youtubeEnabled ? normalizeChannelLinkSlug('youtube', draft.youtubeSlug) : '',
  };
}

export function channelLinkDraftValid(draft: ChannelLinkDraft): boolean {
  const { kick, twitch, youtube } = channelLinkDraftSlugs(draft);
  return Boolean(kick || twitch || youtube);
}

/** Settings/section captions — not <label> so clicks never focus nearby inputs. */

export function channelPlatformErrors(ch: SavedChannel, mode: 'vods' | 'clips' | 'streams'): Record<string, string> {
  return mode === 'clips' ? (ch.clipErrors ?? {}) : (ch.vodErrors ?? (ch as SavedChannel & { errors?: Record<string, string> }).errors ?? {});
}

/** Channel fetch errors are logged server-side only — never show red banners. */
export function isHiddenChannelPlatformError(_msg: string): boolean {
  return true;
}

/** re-enable selective banners when we have actionable user fixes */
export function formatChannelErrorMessage(
  _ch: SavedChannel,
  _mode: 'vods' | 'clips' | 'streams',
  _kickEnabled: boolean,
  _twitchEnabled: boolean,
  _youtubeEnabled = false,
): string | null {
  return null;
}

/**
 * Drop vodVideos entries whose YouTube id also lives in clipVideos — YouTube
 * shorts and full-length VODs share the same 11-char id, so a single video
 * can land in both lists (shorts tab + /videos tab or /streams tab). The
 * short listing is the canonical one — force its URL to /shorts/<id> and
 * strip the duplicate from vodVideos.
 */
function dedupeYoutubeAgainstClips(vods: ChannelVideo[], clips: ChannelVideo[]): ChannelVideo[] {
  const shortIds = new Set<string>();
  for (const c of clips) {
    if (c.platform !== 'YouTube') continue;
    const id = youtubeVideoId(c.url || '') || c.id;
    if (id) shortIds.add(id);
  }
  if (!shortIds.size) return vods;
  return vods.filter((v) => {
    if (v.platform !== 'YouTube') return true;
    const id = youtubeVideoId(v.url || '') || v.id;
    return !shortIds.has(id);
  });
}
export function normalizeSavedChannel(ch: SavedChannel): SavedChannel {
  const { videos: legacy, ...rest } = ch;
  let vodVideos = ch.vodVideos;
  let clipVideos = ch.clipVideos;
  if (vodVideos === undefined && clipVideos === undefined && Array.isArray(legacy)) {
    vodVideos = legacy.filter((v) => !isLikelyClip(v));
    clipVideos = legacy.filter(isLikelyClip);
  }
  const legacyErrors = (ch as SavedChannel & { errors?: Record<string, string> }).errors ?? {};
  return {
    ...rest,
    youtubeSlug: ch.youtubeSlug ?? '',
    // Scrub watchdog synthetic rows persisted by earlier app versions — they
    // have no real video and must not render as cards on next load (WS-5).
    vodVideos: filterSyntheticRows(dedupeYoutubeAgainstClips(vodVideos ?? [], clipVideos ?? [])),
    clipVideos: filterSyntheticRows((clipVideos ?? []).map((c) => {
      if (c.platform !== 'YouTube') return c;
      const id = youtubeVideoId(c.url || '');
      if (!id || /\/shorts\//i.test(c.url || '')) return c;
      return { ...c, url: youtubeCanonicalUrl(id, true) };
    })),
    vodErrors: ch.vodErrors ?? legacyErrors,
    clipErrors: ch.clipErrors ?? {},
    clipsFetched: ch.clipsFetched ?? (clipVideos?.length ?? 0) > 0,
    streamsFetched: ch.streamsFetched ?? (vodVideos?.some((v) => v.content_kind === 'stream') ?? false),
    vodPlatformsFetched: ch.vodPlatformsFetched ?? {},
    clipPlatformsFetched: ch.clipPlatformsFetched ?? {},
    loading: false,
  };
}

export function loadSavedChannels(): SavedChannel[] {
  try {
    const raw = localStorage.getItem(CHANNELS_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const cache = readChannelVideoCache();
    return dedupeSavedChannels(
      parsed.map((ch) => {
        const row = normalizeSavedChannel(ch as SavedChannel);
        const cached = cache[row.id];
        if (!cached) return row;
        // The list caches live in their OWN key now (see persistChannels):
        // the boot rows carry identity only, so a session that restarts while
        // the cache write was still pending simply refetches one channel.
        return {
          ...row,
          vodVideos: row.vodVideos.length ? row.vodVideos : (cached.vodVideos ?? []),
          clipVideos: row.clipVideos.length ? row.clipVideos : (cached.clipVideos ?? []),
        };
      }),
    );
  } catch {
    return [];
  }
}

/**
 * The channel list's LIST CACHES (`vodVideos` / `clipVideos`) live under their
 * own key and are written on a timer.
 *
 * WHY (measured 2026-11-11 in the owner's own Chrome, 45 channels): storing them
 * in `vodrip_saved_channels` made that key 3 767 366 bytes, and
 * `localStorage.setItem` of it costs **328 ms of BLOCKED MAIN THREAD** (a
 * synchronous 3.7 MB write), while boot's JSON.parse of the same payload costs
 * 37 ms. `persistChannels` runs from a `useEffect` on every change of the
 * channel list — and every channel-list fetch writes its videos into that list,
 * so the whole 3.7 MB was rewritten again and again during startup. Identity
 * rows are ~10 KB: the same write costs ~1 ms.
 */
export const CHANNEL_VIDEO_CACHE_KEY = 'vodrip_channel_video_cache';

interface ChannelVideoCache {
  [channelId: string]: { vodVideos?: ChannelVideo[]; clipVideos?: ChannelVideo[] };
}

let videoCacheTimer: number | null = null;
let videoCachePending: SavedChannel[] | null = null;
let lastVideoCacheRaw = '';

function readChannelVideoCache(): ChannelVideoCache {
  try {
    const raw = localStorage.getItem(CHANNEL_VIDEO_CACHE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? (parsed as ChannelVideoCache) : {};
  } catch {
    return {};
  }
}

function videoCachePayload(channels: SavedChannel[]): string {
  const out: ChannelVideoCache = {};
  for (const ch of channels) {
    const vodVideos = ch.vodVideos?.length ? ch.vodVideos : undefined;
    const clipVideos = ch.clipVideos?.length ? ch.clipVideos : undefined;
    if (vodVideos || clipVideos) out[ch.id] = { ...(vodVideos ? { vodVideos } : {}), ...(clipVideos ? { clipVideos } : {}) };
  }
  return JSON.stringify(out);
}

function flushVideoCache() {
  videoCacheTimer = null;
  const channels = videoCachePending;
  videoCachePending = null;
  if (!channels) return;
  const raw = videoCachePayload(channels);
  // Unchanged cache = no write at all: a poll that only touches `updatedAt`
  // must not re-serialize the lists.
  if (raw === lastVideoCacheRaw) return;
  lastVideoCacheRaw = raw;
  if (raw === '{}') {
    localStorage.removeItem(CHANNEL_VIDEO_CACHE_KEY);
    return;
  }
  try {
    localStorage.setItem(CHANNEL_VIDEO_CACHE_KEY, raw);
  } catch {
    /* quota: the caches are an accelerator, never data the app needs */
  }
}

/** Write the list caches off the interaction path (coalesced: one write per 2 s). */
export function flushChannelVideoCacheNow() {
  if (videoCacheTimer !== null) {
    window.clearTimeout(videoCacheTimer);
  }
  flushVideoCache();
}

/**
 * Merge saved-channel rows that share ANY platform slug (the same identity
 * rule as `isChannelAlreadySaved`): legacy/corrupt storage or an API merge
 * keyed only by id can leave two rows for one creator (e.g. a row created by
 * a stale settings snapshot plus a freshly re-added row). The first row keeps
 * its id/order/display name; the duplicate's slugs are UNIONed in so distinct
 * platforms are never hidden, and its cached videos are merged into the
 * survivor by channel-video key. Rows that share no slug are untouched.
 */
export function dedupeSavedChannels(channels: SavedChannel[]): SavedChannel[] {
  if (channels.length < 2) return channels;
  const out: SavedChannel[] = [];
  for (const ch of channels) {
    const existing = out.find((kept) => {
      const keepSlugs = [kept.kickSlug, kept.twitchSlug, kept.youtubeSlug].map((s) => (s || '').toLowerCase());
      const chSlugs = [ch.kickSlug, ch.twitchSlug, ch.youtubeSlug].map((s) => (s || '').toLowerCase());
      return chSlugs.some((s) => s && keepSlugs.includes(s));
    });
    if (!existing) {
      out.push(ch);
      continue;
    }
    const mergeVideos = (a: ChannelVideo[] | undefined, b: ChannelVideo[] | undefined): ChannelVideo[] => {
      const byKey = new Map(a?.map((v) => [channelVideoKey(v), v]) ?? []);
      for (const v of b ?? []) byKey.set(channelVideoKey(v), v);
      return [...byKey.values()];
    };
    existing.kickSlug = existing.kickSlug || ch.kickSlug;
    existing.twitchSlug = existing.twitchSlug || ch.twitchSlug;
    existing.youtubeSlug = existing.youtubeSlug || ch.youtubeSlug;
    existing.vodVideos = mergeVideos(existing.vodVideos, ch.vodVideos);
    existing.clipVideos = mergeVideos(existing.clipVideos, ch.clipVideos);
    existing.vodPlatformsFetched = { ...existing.vodPlatformsFetched, ...ch.vodPlatformsFetched };
    existing.clipPlatformsFetched = { ...existing.clipPlatformsFetched, ...ch.clipPlatformsFetched };
    existing.clipsFetched = existing.clipsFetched || ch.clipsFetched;
    existing.streamsFetched = existing.streamsFetched || ch.streamsFetched;
  }
  return out;
}

export function persistChannels(channels: SavedChannel[]) {
  const toStore = channels.map(
    ({ loading: _loading, vodVideos: _v, clipVideos: _c, videos: _x, ...ch }) => ch,
  );
  localStorage.setItem(CHANNELS_STORAGE_KEY, JSON.stringify(toStore));
  videoCachePending = channels;
  if (videoCacheTimer !== null) return;
  videoCacheTimer = window.setTimeout(flushVideoCache, 2000);
}

/** Insert-before index (0..rowCount) from pointer Y — stable while the list is not reordered mid-drag. */

export function channelInsertIndex(listEl: HTMLElement, clientY: number): number {
  const rows = [...listEl.querySelectorAll<HTMLElement>('[data-channel-row]')];
  if (!rows.length) return 0;

  let bestIndex = rows.length;
  let bestDist = Infinity;
  for (let i = 0; i <= rows.length; i++) {
    let boundaryY: number;
    if (i === 0) {
      boundaryY = rows[0].getBoundingClientRect().top;
    } else if (i === rows.length) {
      boundaryY = rows[rows.length - 1].getBoundingClientRect().bottom;
    } else {
      const above = rows[i - 1].getBoundingClientRect();
      const below = rows[i].getBoundingClientRect();
      boundaryY = (above.bottom + below.top) / 2;
    }
    const dist = Math.abs(clientY - boundaryY);
    if (dist < bestDist) {
      bestDist = dist;
      bestIndex = i;
    }
  }
  return bestIndex;
}

export function reorderChannelsById(
  channels: SavedChannel[],
  channelId: string,
  insertBefore: number,
): SavedChannel[] {
  const from = channels.findIndex((c) => c.id === channelId);
  if (from < 0) return channels;
  let to = Math.max(0, Math.min(insertBefore, channels.length));
  if (from < to) to -= 1;
  if (from === to) return channels;
  const next = [...channels];
  const [item] = next.splice(from, 1);
  next.splice(to, 0, item);
  return next;
}

export interface ChannelVodMetaInput {
  created_at?: string | null;
  views?: number | null;
  duration?: number | null;
  duration_string?: string | null;
}

export function channelVodSubline(v: ChannelVodMetaInput): string {
  const parts: string[] = [];
  let when = fmtDaysAgo(v.created_at);
  // Fallback: if fmtDaysAgo returned empty but created_at is present, show raw date
  if (!when && v.created_at) {
    when = fmtDateAndAgo(v.created_at);
  }
  if (when) parts.push(when);
  const durSec = channelVideoDurationSec(v);
  if (durSec != null) parts.push(fmtDuration(durSec));
  if (v.views != null && Number(v.views) > 0) {
    parts.push(`${fmtViews(Number(v.views))} views`);
  }
  return parts.join(' · ');
}

export function detectVideoPlatform(info: VideoInfo | null, url: string): 'kick' | 'twitch' | 'youtube' | null {
  const p = info?.platform?.toLowerCase();
  if (p === 'kick') return 'kick';
  if (p === 'twitch') return 'twitch';
  if (p === 'youtube') return 'youtube';
  return detectUrlPlatform(url);
}

export function preferHeightFromQuality(quality: string): number {
  const q = (quality || 'source').toLowerCase();
  if (q === 'source') return 10_000;
  const m = q.match(/(\d+)/);
  return m ? parseInt(m[1], 10) : 1080;
}

export function pickSizeForQuality(
  sizes: Record<string, number>,
  quality: string,
): number | undefined {
  const q = (quality || 'source').toLowerCase();
  if (sizes[quality] || sizes[q]) return sizes[quality] ?? sizes[q];
  const preferH = preferHeightFromQuality(quality);
  let bestKey: string | null = null;
  let bestH = -1;
  for (const key of Object.keys(sizes)) {
    const m = key.match(/(\d+)/);
    const h = m ? parseInt(m[1], 10) : (key.toLowerCase() === 'source' ? 10_000 : 0);
    if (preferH >= 10_000) {
      if (h > bestH) {
        bestH = h;
        bestKey = key;
      }
    } else if (h <= preferH && h > bestH) {
      bestH = h;
      bestKey = key;
    }
  }
  if (bestKey) return sizes[bestKey];
  if (preferH < 10_000) {
    for (const key of Object.keys(sizes)) {
      const m = key.match(/(\d+)/);
      const h = m ? parseInt(m[1], 10) : 0;
      if (h >= preferH) return sizes[key];
    }
  }
  return sizes.source ?? Math.max(...Object.values(sizes));
}

export function estimateDownloadBytes(
  videoInfo: VideoInfo | null,
  quality: string,
  clipSec: number,
  fullDurationSec: number,
  audioOnly = false,
): number {
  if (clipSec <= 0) return 0;
  const fullDur = Math.max(clipSec, fullDurationSec || clipSec);
  let raw = 0;
  const sizes = videoInfo?.size_by_quality;
  if (sizes && Object.keys(sizes).length > 0) {
    const fullBytes = pickSizeForQuality(sizes, quality);
    if (fullBytes && fullBytes > 0) {
      raw = Math.round(fullBytes * (clipSec / fullDur));
    }
  } else if (videoInfo?.estimated_bytes && fullDur > 0) {
    raw = Math.round(videoInfo.estimated_bytes * (clipSec / fullDur));
  } else {
    const mbPerMin = LEGACY_MB_PER_MIN[quality] || 70;
    raw = Math.round((clipSec / 60) * mbPerMin * 1024 * 1024);
  }
  if (audioOnly) {
    // ~128kbps MP3 vs typical 1080p video — rough 8% of video estimate
    raw = Math.round(raw * 0.08);
  }
  return raw > 0 ? Math.round(raw * 0.97) : 0;
}

export function loadStoredChannelUi(): {
  kick: boolean;
  twitch: boolean;
  youtube: boolean;
  content: ChannelContentFilter;
} {
  try {
    const raw = localStorage.getItem(CHANNEL_UI_STORAGE_KEY);
    if (!raw) return { kick: true, twitch: true, youtube: true, content: 'vods' };
    const p = JSON.parse(raw) as {
      kick?: boolean;
      twitch?: boolean;
      youtube?: boolean;
      content?: string;
    };
    // One shared validator: this used to enumerate 'clips'/'streams' inline and
    // silently coerce anything else to 'vods', so the `shorts` filter reverted
    // on every reload even though the button set it correctly.
    const content = normalizeChannelContentFilter(p.content);
    return {
      kick: p.kick !== false,
      twitch: p.twitch !== false,
      youtube: p.youtube !== false,
      content,
    };
  } catch {
    return { kick: true, twitch: true, youtube: true, content: 'vods' };
  }
}

export const CHANNEL_INITIAL_VISIBLE = 50;

export const CHANNEL_EXPAND_STEP = 50;

/** Prefer this window for the first page; Show more pierces into older cached items. */
export const CHANNEL_RECENT_DAYS = 14;

export const CHANNEL_FETCH_LIMIT = 100;
/** Cheap head fetch on page load — merge only ids not already cached. */

export const CHANNEL_INCREMENTAL_LIMIT = 25;
/** Clips page size (backend caps at CHANNEL_CLIP_LIMIT=25). */
export const CHANNEL_CLIP_FETCH_LIMIT = 25;

export const CHANNELS_STORAGE_KEY = 'vodrip_saved_channels';

export const CHANNEL_UI_STORAGE_KEY = 'vodrip_channel_ui';

export const CHANNEL_LIVE_STATUS_STORAGE_KEY = 'vodrip_channel_live_status';

export type StoredLiveEntry = {
 platform: string;
 is_live: boolean;
 title: string;
 url: string;
 type: string;
 viewers?: number;
};

export type StoredChannelLiveStatus = {
 channel_id: string;
 live: StoredLiveEntry[];
 /** Unix ms timestamp when this was fetched. Used to discard stale entries. */
 fetched_at: number;
};

// 24h was way too generous: a "LIVE" badge from yesterday painted on every
// cold open (kingsman showed online hours after going offline). The badge is
// only a first-paint hint — the poll corrects it within seconds — so 30min
// is plenty.
const LIVE_STATUS_LOCAL_TTL_MS = 30 * 60 * 1000;

/** Load last-known live statuses (keyed by channel_id) so the Channels tab
 * paints the LIVE badge immediately on app open, before the first poll
 * round-trip completes. Stale entries (>30min) are dropped. */
export function loadStoredChannelLiveStatuses(): Record<string, StoredChannelLiveStatus> {
 try {
 const raw = localStorage.getItem(CHANNEL_LIVE_STATUS_STORAGE_KEY);
 if (!raw) return {};
 const parsed = JSON.parse(raw) as Record<string, StoredChannelLiveStatus>;
 if (!parsed || typeof parsed !== 'object') return {};
 const now = Date.now();
 const out: Record<string, StoredChannelLiveStatus> = {};
 for (const [cid, status] of Object.entries(parsed)) {
 if (!status || !status.channel_id || !Array.isArray(status.live)) continue;
 if (now - (status.fetched_at || 0) > LIVE_STATUS_LOCAL_TTL_MS) continue;
 out[cid] = status;
 }
 return out;
 } catch {
 return {};
 }
}

/** Persist a snapshot of live statuses (typically after a successful poll). */
export function persistChannelLiveStatuses(
 statuses: Record<string, StoredChannelLiveStatus>,
): void {
 try {
 const slim: Record<string, StoredChannelLiveStatus> = {};
 for (const [cid, status] of Object.entries(statuses)) {
 if (!status || !status.channel_id) continue;
 slim[cid] = {
 channel_id: status.channel_id,
 live: (status.live || []).filter((e) => e && e.is_live).map((e) => ({
 platform: e.platform,
 is_live: true,
 title: e.title || '',
 url: e.url || '',
 type: e.type || 'hls',
 viewers: e.viewers,
 })),
 fetched_at: status.fetched_at || Date.now(),
 };
 }
 localStorage.setItem(
 CHANNEL_LIVE_STATUS_STORAGE_KEY,
 JSON.stringify(slim),
 );
 } catch {
 /* quota / disabled — silently ignore */
 }
}

/** A live-status poll 404 for a channel id only drops it from the poll list
 * when the id is genuinely gone from the saved list. A freshly added channel
 * 404s until the debounced settings POST (2s) teaches the backend about it —
 * dropping it on that add-race would blacklist the id until the next visit. */
export function shouldDropChannelFromLivePoll(
 channelId: string,
 savedChannels: SavedChannel[],
): boolean {
 return !savedChannels.some((ch) => ch.id === channelId);
}

/** Highest quality from API list, or source when none listed (Kick). */

export const CLIP_MAX_DURATION_SEC = 60;


export const LEGACY_MB_PER_MIN: Record<string, number> = {
  source: 112, '1080p60': 112, '1080p': 75,
  '720p60': 44, '720p': 42, '480p': 24, '360p': 14,
};
