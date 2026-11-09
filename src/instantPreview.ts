/**
 * Instant-preview registry — the backend's local clips for the first
 * PREVIEW_VODS_PER_PLATFORM videos of EVERY platform a saved channel is on
 * (see backend services/instant_preview.py).
 *
 * The UI fetches GET /api/previews/status once on mount, re-reads it every
 * minute (the backend fills the clips in a background pass) and after every
 * channel-list save, caches the map briefly, and matches an opened VOD URL
 * against it — exact `vod_url` first, then `vod_id`/`video_id` extracted from
 * the URL, over the entry AND its cross-platform `aliases` (so a Kick click
 * plays the Twitch clip of the same simulcast). A match lets the preview
 * surface play the local clip instantly while the remote session boots. Every
 * failure degrades to an empty map, so the normal preview flow is never
 * blocked.
 */


export interface InstantPreviewAlias {
  platform: 'twitch' | 'kick' | 'youtube';
  vod_url: string;
  vod_id: string | null;
  video_id: string | null;
  title?: string;
}

export interface InstantPreviewEntry {
  /** File stem of the cached clip (`<channel>__<platform>__<vod>`). */
  clip_id?: string;
  channel_id: string;
  platform: 'twitch' | 'kick' | 'youtube';
  title: string;
  vod_url: string;
  vod_id: string;
  video_id: string | null;
  /** 0 = the channel's newest cached VOD, 7 = the deepest prefetched one. */
  rank?: number;
  generated_at: string;
  /** The SAME stream on other platforms — a Kick click can play the Twitch clip. */
  aliases?: InstantPreviewAlias[];
  /** Local MP4 served with HTTP Range support — absolute or app-relative. */
  media_url: string;
}

export interface InstantPreviewsResponse {
  previews: InstantPreviewEntry[];
}

/** How long a fetched status response is considered fresh. */
export const INSTANT_PREVIEWS_TTL_MS = 30_000;

let entries: InstantPreviewEntry[] = [];
let fetchedAt = 0;
let inflight: Promise<void> | null = null;

function normalizeUrl(url: string): string {
  return (url || '').trim().toLowerCase().replace(/\/+$/, '');
}

/**
 * Platform video id extracted from an opened VOD URL — mirrors the backend's
 * id shapes (Twitch numeric, YouTube 11-char, Kick uuid).
 */
export function videoIdFromOpenedUrl(url: string): string | null {
  const u = (url || '').trim();
  if (!u) return null;
  const twitch = /twitch\.tv\/videos\/(\d+)/i.exec(u) || /^(\d{6,})$/.exec(u);
  if (twitch) return twitch[1];
  const yt =
    /[?&]v=([\w-]{6,})/.exec(u) ||
    /youtu\.be\/([\w-]{6,})/.exec(u) ||
    /\/shorts\/([\w-]{6,})/.exec(u);
  if (yt) return yt[1];
  const kick = /kick\.com\/[^/]+\/videos\/([\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12})/i.exec(u);
  if (kick) return kick[1];
  return null;
}

/**
 * Best match for an opened VOD URL: exact (normalized) `vod_url` first, then
 * `vod_id`/`video_id` when the URL spelling differs (e.g. bare Twitch id,
 * youtu.be short link). The entry's `aliases` are searched the same way, so a
 * Kick VOD whose simulcast copy was cached from Twitch still matches.
 */
export function findInstantPreview(openedUrl: string): InstantPreviewEntry | null {
  const needle = normalizeUrl(openedUrl);
  if (!needle) return null;
  for (const e of entries) {
    if (normalizeUrl(e.vod_url) === needle) return e;
    for (const alias of e.aliases ?? []) {
      if (normalizeUrl(alias.vod_url) === needle) return e;
    }
  }
  const id = videoIdFromOpenedUrl(openedUrl);
  if (id) {
    const needleId = id.toLowerCase();
    for (const e of entries) {
      if (e.vod_id && e.vod_id.toLowerCase() === needleId) return e;
      if (e.video_id && e.video_id.toLowerCase() === needleId) return e;
      for (const alias of e.aliases ?? []) {
        if (alias.vod_id && alias.vod_id.toLowerCase() === needleId) return e;
        if (alias.video_id && alias.video_id.toLowerCase() === needleId) return e;
      }
    }
  }
  return null;
}

/**
 * (Re)fetch the instant-preview status. `force` bypasses the brief TTL — used
 * right after the channel list is saved so freshly generated clips are picked
 * up. Any failure resolves silently to an empty map.
 */
export function refreshInstantPreviews(force = false): Promise<void> {
  const now = Date.now();
  if (!force && fetchedAt && now - fetchedAt < INSTANT_PREVIEWS_TTL_MS) {
    return Promise.resolve();
  }
  if (inflight) return inflight;
  // NOT abortable, on purpose (regression measured 2026-10-30). This list is what
  // makes the first click on a cached VOD show a PLAYING video in ~500 ms — the
  // `useInstantPreview` overlay matches against it. `beginPreviewPriorityWindow`
  // aborts every `backgroundSignal()` request when a preview opens, so a click
  // that landed during this fetch left `entries` EMPTY: every later click on the
  // same page then had no overlay and fell back to the 2-6 s session path
  // (measured: the vod arm's video trace lost the `media` element entirely and
  // the arm went 856 -> 2870 ms). One small GET that the click cannot afford to
  // lose; it still coalesces with `inflight`.
  inflight = fetch('/api/previews/status', { cache: 'no-cache' })
    .then((res) => {
      if (!res.ok) return null;
      return res.json().catch(() => null) as Promise<Partial<InstantPreviewsResponse> | null>;
    })
    .then((body) => {
      const list = Array.isArray(body?.previews) ? body.previews : [];
      entries = list.filter(
        (e) => e && typeof e.channel_id === 'string' && typeof e.media_url === 'string',
      );
      fetchedAt = Date.now();
    })
    .catch(() => {
      // Backend not up yet / endpoint absent — degrade to an empty map.
      entries = [];
      fetchedAt = Date.now();
    })
    .finally(() => {
      inflight = null;
    });
  return inflight;
}

/**
 * Ask the backend to build the clip for THIS opened VOD, right now.
 *
 * The pass fills ranks 0..7 on its own clock and stands down while the app is
 * in use, so a click on a deeper row — or on a channel whose rows changed after
 * the last pass — had no warm clip and waited the full remote session
 * (measured 2026-11-09: the `vod` falsifier arm paid 3 201 ms on exactly that
 * row). One bounded slice of the exact video, single-flighted server-side, so
 * the click paints in 300-900 ms instead.
 *
 * Deliberately NOT abortable: `beginPreviewPriorityWindow` aborts every
 * `backgroundSignal()` request when a preview opens, and this request exists
 * only because a preview just opened. Any failure resolves to null and the
 * normal loading state keeps the surface.
 */
export async function requestInstantClip(url: string): Promise<InstantPreviewEntry | null> {
  const opened = normalizeUrl(url);
  if (!opened) return null;
  try {
    const res = await fetch('/api/previews/clip', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url }),
      cache: 'no-store',
    });
    if (!res.ok) return null;
    const body = (await res.json().catch(() => null)) as { preview?: unknown } | null;
    const raw = body?.preview as Partial<InstantPreviewEntry> | null | undefined;
    if (!raw || typeof raw.media_url !== 'string' || !raw.media_url) return null;
    const entry = raw as InstantPreviewEntry;
    // Remember it: the same row re-opened must match without another round trip.
    if (!entries.some((e) => e.clip_id && e.clip_id === entry.clip_id)) entries.push(entry);
    return entry;
  } catch {
    return null;
  }
}

/** Current registry (test/debug helper; consumers use findInstantPreview). */
export function getInstantPreviews(): InstantPreviewEntry[] {
  return entries;
}

/** Test helper — clears module cache state. */
export function resetInstantPreviewsForTests(): void {
  entries = [];
  fetchedAt = 0;
  inflight = null;
}
