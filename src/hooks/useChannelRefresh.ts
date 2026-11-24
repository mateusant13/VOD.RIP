import { useCallback, useRef, type MutableRefObject } from 'react';
import { apiGet } from './useApiClient';
import type { ChannelVideo, SavedChannel } from '../types';
import {
  backendContentForFilter,
  isClipLikeFilter,
  type ChannelContentFilter,
} from '../channelContentFilter';
import { clipEraFetchWindow } from '../clipEra';
import {
  CHANNEL_CLIP_FETCH_LIMIT,
  CHANNEL_FETCH_LIMIT,
  CHANNEL_INCREMENTAL_LIMIT,
  isHiddenChannelPlatformError,
  mapApiChannelItem,
  mergeClipLists,
  mergeClipPlatformsFetched,
  mergeVodLists,
  mergeVodPlatformsFetched,
  stalePageResponse,
} from '../channelUtils';

const IS_DEV_UI = import.meta.env.DEV;

/** Per-try ceiling for a SILENT/background channel fetch (see `apiSignal` below). */
const BACKGROUND_FETCH_TIMEOUT_MS = 20_000;

// An aborted wave request is NOT a channel error: the yield aborts on purpose
// to free browser sockets for the preview, and painting "The user aborted a
// request" into the channel's error strip would be a new lie in place of an old
// one. Callers rethrow, so the wave's own runner swallows it.
function isAbortError(err: unknown): boolean {
  return err instanceof Error && (err.name === 'AbortError' || /aborted/i.test(err.message));
}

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

export type UseChannelRefreshArgs = {
  /**
   * Live `savedChannels` as a ref. `refreshChannel` reads the list at
   * response time, so a long fetch merges into whatever state exists when it
   * lands instead of the snapshot it started with.
   */
  savedChannelsRef: MutableRefObject<SavedChannel[]>;
  /** Patch one channel in App's `savedChannels` state. */
  updateChannel: (id: string, patch: Partial<SavedChannel>) => void;
  /** UI content filter — the default mode for a call that omits `contentMode`. */
  channelContentFilter: ChannelContentFilter;
  /** Clips/Shorts era step (the ladder in `clipEra.ts` derives the request). */
  clipRangeDays: number;
  clipSort: 'date' | 'views';
  /** Called when a non-page, non-silent fetch starts (resets Show-more limits). */
  resetChannelListPaging: () => void;
};

export type UseChannelRefreshResult = {
  /** Fetch one channel's VODs / clips / streams tab and merge it into state. */
  refreshChannel: (
    channelId: string,
    channelOverride?: SavedChannel,
    contentMode?: ChannelContentFilter,
    opts?: { incremental?: boolean; silent?: boolean; force?: boolean; page?: number; signal?: AbortSignal },
  ) => Promise<void>;
  /**
   * Drop the in-flight/dedupe bookkeeping for one channel (all modes, or the
   * backend mode a UI filter maps to) so the next fetch is not deduped behind
   * a request whose result no longer applies.
   */
  clearChannelRefreshFlight: (channelId: string, mode?: ChannelContentFilter) => void;
  /** True while a full (non-page) fetch for this channel+mode is outstanding. */
  isChannelRefreshInFlight: (channelId: string, mode: ChannelContentFilter) => boolean;
};

export function useChannelRefresh({
  savedChannelsRef,
  updateChannel,
  channelContentFilter,
  clipRangeDays,
  clipSort,
  resetChannelListPaging,
}: UseChannelRefreshArgs): UseChannelRefreshResult {
  const channelRefreshInFlightRef = useRef<Set<string>>(new Set());
  const channelRefreshPromisesRef = useRef<Map<string, Promise<void>>>(new Map());
  // One scheduled silent follow-up per (channel, mode): the backend serves
  // a stale index instantly and refreshes in the background; this timer
  // pulls the merged +1 back once the delta lands.
  const channelFollowupRef = useRef<Set<string>>(new Set());
  // How many silent follow-ups a (channel, mode) has already spent — the wait
  // ramps from 700 ms to 8 s instead of a flat 6 s (see the caller).
  const channelFollowupAttemptRef = useRef<Map<string, number>>(new Map());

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

  const isChannelRefreshInFlight = useCallback((channelId: string, mode: ChannelContentFilter) => {
    // Keyed by the BACKEND content, the same way `refreshChannel` keys it, so
    // `shorts` and `clips` are recognised as ONE request in flight.
    return channelRefreshInFlightRef.current.has(`${channelId}:${backendContentForFilter(mode)}`);
  }, []);

  const refreshChannel = useCallback(async (
    channelId: string,
    channelOverride?: SavedChannel,
    contentMode?: ChannelContentFilter,
    opts?: { incremental?: boolean; silent?: boolean; force?: boolean; page?: number; signal?: AbortSignal },
  ) => {
    const ch = channelOverride ?? savedChannelsRef.current.find((c) => c.id === channelId);
    if (!ch) return;
    const mode = contentMode ?? channelContentFilter;
    const incremental = opts?.incremental ?? false;
    // A wave that yields must free its connections NOW, not when the slowest
    // yt-dlp extraction returns: an abort is the only way to give the browser
    // back the socket it is holding (measured 2026-11-07 - the click waited
    // behind 6 of them and took 3 307 ms at a 3-wide wave).
    //
    // A BACKGROUND fetch also needs its own ceiling. `apiFetch` bounds each try
    // at 60 s and retries twice, so a channel fetch that hangs can hold a socket
    // for three minutes; measured 2026-11-09 with the warm gate's `held` cell,
    // three of the origin's six sockets were occupied by channel fetches that
    // were 11 510 / 20 807 / 28 845 ms old when the click landed, and the click's
    // own request then waited `q=292-629 ms`. 20 s a try is generous for a
    // silent grid refresh (its answer is rendered whenever it arrives) and cuts
    // the worst case from 180 s to 60 s.
    const silentFetch = (opts?.silent ?? false) || incremental;
    const apiSignal = (() => {
      const parts: AbortSignal[] = [];
      if (opts?.signal) parts.push(opts.signal);
      if (silentFetch) parts.push(AbortSignal.timeout(BACKGROUND_FETCH_TIMEOUT_MS));
      if (!parts.length) return undefined;
      return { signal: parts.length === 1 ? parts[0] : AbortSignal.any(parts) };
    })();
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
        // ONE request answers the whole month-sized era ladder (Today … 14d–1mo):
        // the frontend filters those eras locally (clipEra.ts), so stepping the
        // Range buttons costs no network. Measured 2026-11-19: a per-era ladder
        // walk took 24-26 s on a channel that had nothing in any window.
        const eraWindow = clipEraFetchWindow(clipRangeDays);
        const params = new URLSearchParams({
          platforms: clipPlatforms.join(','),
          limit: String(CHANNEL_CLIP_FETCH_LIMIT),
          page: String(pageNum),
          days: String(shortsMode ? 0 : eraWindow.days),
          min_days: String(shortsMode ? 0 : eraWindow.minDays),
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
            data = await apiGet<ChannelClipsResponse>(`/api/channel/clips?${params}${cacheBust}`, apiSignal);
          } catch (clipErr: unknown) {
            if (isAbortError(clipErr)) throw clipErr;
            const msg = clipErr instanceof Error ? clipErr.message : '';
            if (!msg.includes('Clips API not on server') && !msg.includes('Clips API unavailable')) {
              throw clipErr;
            }
            params.set('content', 'clips');
            data = await apiGet<ChannelClipsResponse>(`/api/channel/videos?${params}${cacheBust}`, apiSignal);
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
          if (isAbortError(err)) throw err;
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
          const clipPlatformsFetched = mergeClipPlatformsFetched(
            latest.clipPlatformsFetched ?? {},
            ch,
            incoming,
            errs,
            attempted,
          );
          updateChannel(channelId, {
            clipVideos,
            // NOT `{...prevClipErrors, ...errs}`: every platform with a slug is
            // attempted on a full refresh, so a key absent from `errs` IS a
            // platform that just answered. Spreading the previous map kept a
            // transient failure forever, which disabled the era ladder (see the
            // `clipErrors` guard in App.tsx) and painted an error strip on a
            // channel that had since answered fine. The vods branch below
            // already assigns `errs` wholesale for exactly this reason.
            clipErrors: errs,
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
            const data = await apiGet<ChannelVodsResponse>(`/api/channel/videos?${params}${cacheBust}`, apiSignal);
            attempted.YouTube = true;
            incoming.push(...(data.videos ?? []).map(mapApiChannelItem));
            delete errs.YouTube;
            pageHasMore.YouTube = Boolean(data.has_more);
            const pe = data.per_platform_errors?.YouTube;
            if (pe && !isHiddenChannelPlatformError(pe)) errs.YouTube = pe;
          } catch (err: unknown) {
            if (isAbortError(err)) throw err;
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
        // Kept outside each task: every platform paints its own rows as soon
        // as its answer lands, but the accumulator is shared so a later (slow)
        // platform never drops what a fast one already put on screen.
        const baseVideos = savedChannelsRef.current.find((c) => c.id === channelId)?.vodVideos ?? [];
        let paintedVodVideos: ChannelVideo[] | null = null;
        const scheduleRefreshingFollowup = () => {
          const followKey = `${channelId}:${mode}`;
          if (!anyRefreshing) {
            // The warm landed: the next cold channel starts at 700 ms again.
            channelFollowupAttemptRef.current.delete(followKey);
            return;
          }
          if (channelFollowupRef.current.has(followKey)) return;
          channelFollowupRef.current.add(followKey);
          // Owner, 2026-11-24: *"quando eu adiciono um canal novo, demora
          // muito pra checar se o canal ta em live ou os videos"*. The backend
          // answers a cold channel in 2-14 ms with `refreshing: true` and an
          // empty index, and this used to wait a FLAT 6 s before asking again —
          // so a Kick/Twitch warm (under 1 s) still showed an empty card for
          // 6 s, and a cold YouTube needed three or four hops. The first hop is
          // now 700 ms and each miss backs off, capped at 8 s: the card fills as
          // soon as the warm lands, and a slow platform stops costing polls.
          const attempt = channelFollowupAttemptRef.current.get(followKey) ?? 0;
          channelFollowupAttemptRef.current.set(followKey, attempt + 1);
          const waitMs = attempt === 0 ? 700 : Math.min(8000, 700 * 2 ** attempt);
          window.setTimeout(() => {
            channelFollowupRef.current.delete(followKey);
            refreshChannel(channelId, ch, mode, { incremental: true, silent: true }).catch(() => {});
          }, waitMs);
        };
        const commitPaintedRows = () => {
          if (pageFetch) {
            const current = savedChannelsRef.current.find((c) => c.id === channelId) ?? ch;
            if (stalePageResponse(pageNum, current.vodPages)) return;
          }
          const prunePlatforms: string[] = [];
          if (!incremental && !pageFetch) {
            for (const p of ['Kick', 'Twitch', 'YouTube'] as const) {
              if (attempted[p] && !errs[p] && incoming.some((v) => v.platform === p)) prunePlatforms.push(p);
            }
          }
          paintedVodVideos = mergeVodLists(
            paintedVodVideos ?? baseVideos,
            incoming,
            prunePlatforms.length ? { prunePlatforms } : undefined,
          );
          updateChannel(channelId, { vodVideos: paintedVodVideos, updatedAt: new Date().toISOString() });
        };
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
            const data = await apiGet<ChannelVodsResponse>(`/api/channel/videos?${params}${cacheBust}`, apiSignal);
            attempted[platform] = true;
            incoming.push(...(data.videos ?? []).map(mapApiChannelItem));
            delete errs[platform];
            pageHasMore[platform] = Boolean(data.has_more);
            if (data.refreshing) anyRefreshing = true;
            const pe = data.per_platform_errors?.[platform];
            if (pe && !isHiddenChannelPlatformError(pe)) errs[platform] = pe;
            // Paint THIS platform's rows now. The remaining tasks still hold
            // the flight key and `loading`, so the card is neither marked done
            // nor deduped away while the slow source is outstanding.
            commitPaintedRows();
          } catch (err: unknown) {
            if (isAbortError(err)) throw err;
            attempted[platform] = true;
            errs[platform] = err instanceof Error ? err.message : `Failed to fetch ${platform} VODs`;
          }
        };
        if (wantKick) vodTasks.push(fetchVods('Kick', ch.kickSlug));
        if (wantTwitch) vodTasks.push(fetchVods('Twitch', ch.twitchSlug));
        if (wantYoutube) vodTasks.push(fetchVods('YouTube', ch.youtubeSlug));
        await Promise.all(vodTasks);
        const latest = savedChannelsRef.current.find((c) => c.id === channelId) ?? ch;
        const prunePlatforms: string[] = [];
        if (!incremental && !pageFetch) {
          for (const p of ['Kick', 'Twitch', 'YouTube'] as const) {
            if (attempted[p] && !errs[p] && incoming.some((v) => v.platform === p)) prunePlatforms.push(p);
          }
        }
        const vodVideos = paintedVodVideos ?? mergeVodLists(latest.vodVideos ?? [], incoming,
          prunePlatforms.length ? { prunePlatforms } : undefined);
        const anyMore = Object.values(pageHasMore).some(Boolean);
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
  }, [updateChannel, channelContentFilter, clipRangeDays, clipSort, resetChannelListPaging, clearChannelRefreshFlight]);

  return { refreshChannel, clearChannelRefreshFlight, isChannelRefreshInFlight };
}
