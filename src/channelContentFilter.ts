/**
 * Channel content filter vocabulary - one place that decides what "Shorts"
 * means and which rows belong to it.
 *
 * WHY THIS EXISTS: the channel UI used to present ONE `clips` state under two
 * different labels - "Shorts" when YouTube was the only platform, "Clips" in
 * multi-platform mode - and returned the whole `clipVideos` pile unfiltered in
 * both cases. YouTube shorts and Kick/Twitch clips therefore landed in one
 * list with no way to separate them. The fix is a fourth filter, `shorts`, and
 * this module is where its two rules live.
 *
 * RULE 1 - THE URL IS THE DISCRIMINATOR, AND content_kind IS THE FALLBACK.
 *
 * What the backend actually sends for `content=clips` (backend/routers/
 * channels.py `_gather_channel_clips`): ONE merged list built from three
 * crawls, and the two families carry DIFFERENT kinds today:
 *   - YouTube, via `_fetch_youtube_shorts` -> playlist="shorts". Rows keep the
 *     kind youtube_service assigned them: `_content_kind_for_playlist` returns
 *     "short" for that playlist and `_classify_youtube_video` returns "short"
 *     for any "/shorts/" url - its FIRST rule, commented "URL pattern
 *     (strongest signal for shorts)".
 *   - Twitch and Kick, stamped `content_kind: "clip"` by channels.py itself.
 * They only reach the same list because backend/utils.py `looks_like_clip_entry`
 * has an explicit carve-out for `content_kind == "short"` on YouTube, whose own
 * comment says the clips filter "was written when shorts were classified
 * 'clip'".
 *
 * That comment is the reason the URL outranks the kind, and it is a real
 * disagreement rather than a hypothetical one: a row cached by a backend from
 * before the "short" kind exists carries `/shorts/...` with
 * content_kind "clip". Rows that came through the archive sweep carry whatever
 * `kind` the DB held. content_kind is also OPTIONAL on the wire, so a row can
 * arrive without it. The URL is the one signal every one of those rows agrees
 * on.
 *
 * WHICH SIGNAL WINS, AND WHY:
 *   - `/shorts/` on a YouTube host, whatever content_kind says  -> SHORT.
 *     Content kind 'short' (current backend), 'clip' (pre-'short' backend) and
 *     'vod' (anything an older /videos fetch mis-filed) all mean the same row.
 *   - no `/shorts/` path, content_kind 'clip'                  -> CLIP. This is
 *     every Twitch/Kick clip, and no Twitch or Kick url can ever carry a
 *     YouTube `/shorts/` path, so the URL rule can never pull one into Shorts.
 *   - no `/shorts/` path, anything else                         -> neither.
 *
 * The rule is host-anchored, the same way archiveScope.ts:32 anchors the shorts
 * id (`/^\/(?:shorts|embed)\/([\w-]{6,})/` behind the same youtube.com host
 * check): `youtu.be/<id>` is the short form of a WATCH url, never a shorts url,
 * and a non-YouTube host that merely contains "/shorts/" is not a Short. A row
 * with a missing or unparseable url is NOT a short, so an odd url can never
 * make the Shorts filter quietly drop content - it stays in Clips, which is
 * where it already appeared.
 *
 * RULE 2 - `shorts` IS A CLIENT-SIDE VIEW OVER THE `clips` PAYLOAD.
 * The backend normalises its `content` parameter and only knows three values
 * (backend/routers/channels.py: `is_clips = content_norm == "clips"`, then a
 * `streams` branch, then vods as the fall-through). Sending `content=shorts`
 * would therefore fetch VODS, not shorts. Shorts live in the shorts playlist
 * that the `clips` branch already crawls, so `shorts` asks the backend for
 * `clips` and splits the response here. `backendContentForFilter` is the one
 * place that translation happens, so the vocabulary difference is stated once
 * instead of being re-derived at each call site.
 */

/** Every value the channel content filter can hold. */
export const CHANNEL_CONTENT_FILTERS = ['vods', 'clips', 'streams', 'shorts'] as const;

export type ChannelContentFilter = (typeof CHANNEL_CONTENT_FILTERS)[number];

/** The filter the UI starts on when nothing valid is persisted. */
export const DEFAULT_CHANNEL_CONTENT_FILTER: ChannelContentFilter = 'vods';

/**
 * Type guard for a persisted/untrusted filter value.
 *
 * Both persistence paths feed this: the `channel_content_filter` setting and
 * the `vodrip_channel_ui` localStorage blob. Both previously enumerated their
 * accepted values inline, so adding `shorts` without editing them made the
 * value silently revert to `vods` on reload - a filter that looks like it
 * works and is not persisted at all.
 */
export function isChannelContentFilter(value: unknown): value is ChannelContentFilter {
  return (
    typeof value === 'string' &&
    (CHANNEL_CONTENT_FILTERS as readonly string[]).includes(value)
  );
}

/**
 * Coerce an untrusted persisted value to a real filter, falling back to
 * `vods`. This is what keeps `shorts` (and any future value) across a reload.
 */
export function normalizeChannelContentFilter(value: unknown): ChannelContentFilter {
  return isChannelContentFilter(value) ? value : DEFAULT_CHANNEL_CONTENT_FILTER;
}

/** Path segment that marks a YouTube Short. */
const SHORTS_PATH = '/shorts/';

/** Minimal shape needed to classify - keeps this testable without a full row.
 * content_kind is carried (and deliberately NOT read) because that is the
 * shape production rows actually have: ChannelContentRow is this type
 * intersected with that field, and the classifier is called with rows. The
 * URL outranks it — see RULE 1 for why — so a disagreeing content_kind must
 * change nothing, which is only testable if the parameter accepts the field
 * at all.
 */
export type ShortsCandidate = { url?: string | null; content_kind?: string | null };

/**
 * True when the row is a YouTube Short. See RULE 1 for the signal ranking;
 * this is the whole rule: a YouTube host plus a `/shorts/` path.
 */
export function isShortsVideo(v: ShortsCandidate): boolean {
  const raw = (v.url ?? '').trim();
  if (!raw) return false;
  let u: URL;
  try {
    u = new URL(raw);
  } catch {
    return false;
  }
  const host = u.hostname.toLowerCase();
  const isYouTube = host === 'youtube.com' || host.endsWith('.youtube.com');
  if (!isYouTube) return false;
  return u.pathname.startsWith(SHORTS_PATH);
}

/**
 * Split one cached list into its Shorts and its genuine Clips.
 * The two outputs are disjoint and together cover the input, which is what
 * keeps a Short out of the Clips filter instead of showing it twice.
 */
export function splitShortsAndClips<T extends ShortsCandidate>(list: readonly T[]): {
  shorts: T[];
  clips: T[];
} {
  const shorts: T[] = [];
  const clips: T[] = [];
  for (const item of list) {
    if (isShortsVideo(item)) shorts.push(item);
    else clips.push(item);
  }
  return { shorts, clips };
}

/** The `content` value to send the backend for a given UI filter. */
export type BackendContentFilter = 'vods' | 'clips' | 'streams';

export function backendContentForFilter(filter: ChannelContentFilter): BackendContentFilter {
  // Shorts are served by the clips payload; see RULE 2 above.
  if (filter === 'clips' || filter === 'shorts') return 'clips';
  return filter;
}

/**
 * True for the filters whose rows come from the clips payload and therefore
 * share its fetch, paging, missing-cache and has-more bookkeeping.
 * `streams` is the opposite: its own tab, its own page counter.
 */
export function isClipLikeFilter(filter: ChannelContentFilter): boolean {
  return filter === 'clips' || filter === 'shorts';
}

/** Structural minimum the selector needs. `ChannelVideo` satisfies it. */
export type ChannelContentRow = ShortsCandidate & { content_kind?: string | null };

/**
 * The one place that turns a filter into a row list.
 *
 * This is the body of App's `allChannelVideos` memo, extracted so the Shorts /
 * Clips split is a real unit under test rather than something only reachable by
 * mounting the whole app. The caller passes lists that are ALREADY filtered for
 * public visibility (members-only rows are dropped at the source, see
 * `allChannelVideos`), so this function never re-applies that policy.
 *
 * `keyOf` supplies the dedupe identity for the Shorts union.
 */
export function selectChannelContent<T extends ChannelContentRow>(
  filter: ChannelContentFilter,
  lists: { clipVideos: T[]; vodVideos: T[] },
  opts: { youtubePlatformOnly: boolean; keyOf: (v: T) => string },
): T[] {
  const { clipVideos, vodVideos } = lists;
  if (filter === 'shorts') {
    // Also consider vodVideos: a Short cached by an older /videos fetch would
    // otherwise be invisible on the Shorts tab, which reads as data loss.
    const { shorts: fromClips } = splitShortsAndClips(clipVideos);
    const { shorts: fromVods } = splitShortsAndClips(vodVideos);
    const seen = new Set(fromClips.map(opts.keyOf));
    return [...fromClips, ...fromVods.filter((v) => !seen.has(opts.keyOf(v)))];
  }
  if (filter === 'clips') {
    // Shorts are excluded here, not duplicated: one cached list, two filters.
    return splitShortsAndClips(clipVideos).clips;
  }
  if (filter === 'streams') {
    return vodVideos.filter((v) => v.content_kind === 'stream');
  }
  // Multi-platform UI: recorded YouTube broadcasts (kind 'stream') belong
  // in the channel's VOD list — the /streams tab content is now merged
  // into the vods fetch. YouTube-only mode keeps them out of "Videos"
  // because its dedicated "VODs" tab shows them.
  //
  // A Short is dropped here by the SAME rule the Shorts filter uses, not by
  // its content_kind. That matters: backend/routers/channels.py
  // `_row_to_payload_item` builds a WATCH url for every YouTube archive row
  // and stamps whatever `kind` the DB held, so `kind: "short"` arrives with a
  // /watch/ url. Filtering on the kind would drop that row from the VOD list
  // while `isShortsVideo` put it in no list at all - data loss. Filtering on
  // the url cannot: a row leaves VODs only if it is simultaneously in Shorts.
  return vodVideos.filter((v) =>
    opts.youtubePlatformOnly
      ? v.content_kind !== 'stream' && v.content_kind !== 'clip' && !isShortsVideo(v)
      : v.content_kind !== 'clip' && !isShortsVideo(v),
  );
}


/**
 * Is this row a FULL recorded broadcast — safe to treat as a resume point, a
 * trim window, or a download source?
 *
 * Twitch's channel list is TYPE-AGNOSTIC: `user.videos` mixes ARCHIVE (a
 * recorded broadcast), HIGHLIGHT (a clip-length edit the broadcaster published
 * as a video) and UPLOAD, with no server-side filter. Measured 2026-11-12:
 * `naguura`'s newest 300 rows are 117 ARCHIVE + 180 HIGHLIGHT + 3 UPLOAD, and
 * `towelliee`'s first page mixes 15 ARCHIVE with 10 HIGHLIGHT — so a caller
 * that assumes "a row in the VOD list is a broadcast" is wrong about 60% of
 * that list.
 *
 * DURATION IS NOT A SUBSTITUTE. The intuition is "highlights are short", but
 * `gaules` returns a 141 s row between 47 h broadcasts and that row is itself
 * `broadcastType=ARCHIVE` — a real (if truncated) archive. A length test
 * therefore condemns a genuine archive AND passes a long highlight.
 *
 * Three rules, in order:
 *   - the type says ARCHIVE -> yes;
 *   - the type says HIGHLIGHT/UPLOAD -> no;
 *   - NO type at all -> non-Twitch rows (Kick/YouTube never carry one) are
 *     broadcasts by construction, so yes; a Twitch row with no type is a
 *     pre-`broadcast_type` index row the field was never learned for, and the
 *     honest answer there is NO — the caller must not invent an offset for a
 *     row whose kind nobody knows.
 */
export function isFullArchive(row: {
  platform?: string | null;
  broadcast_type?: string | null;
}): boolean {
  const type = (row.broadcast_type ?? '').trim().toUpperCase();
  if (type === 'ARCHIVE') return true;
  if (type === 'HIGHLIGHT' || type === 'UPLOAD') return false;
  return (row.platform ?? '').trim().toLowerCase() !== 'twitch';
}

/**
 * The content tabs a channel panel offers, in the order it offers them.
 *
 * OWNER, verbatim (2026-11-15): *"should have section for REAL vods from
 * youtube, and section for videos. with videos being the left most one, since
 * its the most searched by users"* and *"when ONLY youtube selected, should not
 * have a section of 'clips'"* — clips are a Twitch/Kick concept.
 *
 * So a YouTube-only view offers Videos (plain uploads, `vods`) FIRST, then VODs
 * (past broadcasts, `streams`), then Shorts — and never Clips. A multi-platform
 * view keeps the original order and gains no streams button, because there the
 * streams rows are merged into VODs (see `selectChannelContent`).
 *
 * Shorts is a YouTube-only concept in this UI. OWNER (2026-11-20), on a live
 * popup for a channel showing Kick + Twitch + YouTube: "EM LIVE COM MAIS DE
 * UMA PLATAFORMA, CASO YOUTUBE NAO ESTEJA FILTRADO, NAO E PRA TER O FILTRO
 * CHAMADO 'SHORTS'" — so whenever YouTube is among the VISIBLE platforms the
 * multi-platform row offers VODs/Clips only. The button survives on a
 * YouTube-only view (branch below) and on a multi-platform row with the
 * YouTube filter off, where Shorts is the only filter that can show those rows.
 *
 * This lives here rather than inline in the panel so the ORDER is an assertion
 * under test instead of a comment nobody can fail.
 */
export type ChannelContentTabOptions = {
  /** Every platform this channel could show is YouTube. */
  youtubePlatformOnly: boolean;
  /** YouTube is among the VISIBLE platforms, even when it is not the only one. */
  youtubeVisible: boolean;
};

export function channelContentTabs(
  opts: ChannelContentTabOptions,
): readonly { key: ChannelContentFilter; label: string }[] {
  const { youtubePlatformOnly, youtubeVisible } = opts;
  if (youtubePlatformOnly) {
    return [
      { key: 'vods', label: 'Videos' },
      { key: 'streams', label: 'VODs' },
      { key: 'shorts', label: 'Shorts' },
    ];
  }
  // Shorts ARE YouTube rows. Showing the button while YouTube is excluded
  // offers a tab that can never hold anything, and it is exactly what the
  // owner rejected (2026-11-20): "EM LIVE COM MAIS DE UMA PLATAFORMA, CASO
  // YOUTUBE NAO ESTEJA FILTRADO, NAO E PRA TER O FILTRO CHAMADO 'SHORTS'".
  // So the button follows YouTube's visibility: present when its rows can
  // appear, absent when they cannot.
  if (!youtubeVisible) {
    return [
      { key: 'vods', label: 'VODs' },
      { key: 'clips', label: 'Clips' },
    ];
  }
  return [
    { key: 'vods', label: 'VODs' },
    { key: 'shorts', label: 'Shorts' },
    { key: 'clips', label: 'Clips' },
  ];
}
