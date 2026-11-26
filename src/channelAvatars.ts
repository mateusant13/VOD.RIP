/**
 * Real channel avatars for every channel surface in the app.
 *
 * A URL here is NEVER derived from a slug: it comes from a real platform
 * payload already in flight, cached in archive_db.channel_avatars. Mounting a
 * ChannelAvatar requests its key here; all mounts in the same paint coalesce
 * into one batched API call, and a confirmed miss is cached as such. A channel
 * with no captured URL is a letter only AFTER that call settles.
 */
import { apiDelete, apiGet } from './hooks/useApiClient';

export type AvatarPlatform = 'twitch' | 'kick' | 'youtube';
export type ChannelAvatarMap = Partial<Record<AvatarPlatform, string>>;

export interface ChannelAvatarItem {
  channel: string;
  avatars: ChannelAvatarMap;
}

/** The key both sides use for an avatar lookup. A tile can name a channel by
 *  handle (`@CellbitLives`), composite display name (`cellbit / cellbitlives`)
 *  or full YouTube ref (`youtube.com/@cellbitlives/videos`); the archive stores
 *  one lowercase handle per platform. Normalise on the client so the item the
 *  server returns is the key the tile will look up again. */
export function channelAvatarKey(raw: string | null | undefined): string {
  const value = (raw ?? '').trim().toLowerCase();
  if (!value) return '';
  const ref = value.match(/(?:^|[/?=])@([a-z0-9._-]+)/);
  if (ref) return ref[1];
  return value.split(' / ')[0].replace(/^@/, '').trim();
}

export const CHANNEL_AVATARS_PER_REQUEST = 60;

interface AvatarResponse {
  items?: ChannelAvatarItem[];
}

/** Split into backend-sized requests without duplicating channel names. */
export function chunkChannelAvatars(
  channels: readonly string[],
  size = CHANNEL_AVATARS_PER_REQUEST,
): string[][] {
  const names = new Map<string, string>();
  for (const raw of channels) {
    const key = channelAvatarKey(raw);
    if (key && !names.has(key)) names.set(key, key);
  }
  const unique = [...names.keys()];
  const chunks: string[][] = [];
  for (let i = 0; i < unique.length; i += size) chunks.push(unique.slice(i, i + size));
  return chunks;
}

export async function fetchChannelAvatars(channels: readonly string[]): Promise<ChannelAvatarItem[]> {
  const chunks = chunkChannelAvatars(channels);
  if (!chunks.length) return [];
  const pages = await Promise.all(
    chunks.map((chunk) =>
      apiGet<AvatarResponse>(
        `/api/archive/channel-avatars?channels=${encodeURIComponent(chunk.join(','))}`,
      ),
    ),
  );
  return pages.flatMap((page) =>
    (page.items ?? []).map((item) => ({ ...item, channel: channelAvatarKey(item.channel) })),
  );
}

// --- mount-driven cache ---------------------------------------------------
// One store for the whole app: the Channels grid, live strip, queue rows,
// notifications and the archive popup all share a single in-flight request.
export type AvatarFetchStatus = 'pending' | 'settled';

export interface ChannelAvatarState {
  /** null is a CONFIRMED miss (or a failed fetch), not an unknown value. */
  avatars: ChannelAvatarMap | null;
  status: AvatarFetchStatus;
}

const avatarStore = new Map<string, ChannelAvatarState>();
const avatarListeners = new Set<() => void>();
let avatarQueue = new Set<string>();
// Bumped on invalidation so a GET already in flight cannot republish the
// photo of a slug the user just replaced (see invalidateChannelAvatars).
const avatarGenerations = new Map<string, number>();
let flushScheduled = false;

function notifyAvatarListeners(): void {
  for (const listener of [...avatarListeners]) listener();
}

function flushAvatarQueue(): void {
  flushScheduled = false;
  const keys = [...avatarQueue];
  avatarQueue = new Set();
  if (!keys.length) return;
  for (const key of keys) {
    if (!avatarStore.has(key)) avatarStore.set(key, { avatars: null, status: 'pending' });
  }
  notifyAvatarListeners();
  const snapshot = new Map(keys.map((key) => [key, avatarGenerations.get(key) ?? 0]));
  const stillCurrent = (key: string) => (avatarGenerations.get(key) ?? 0) === snapshot.get(key);
  fetchChannelAvatars(keys)
    .then((items) => {
      const found = new Map(items.map((item) => [channelAvatarKey(item.channel), item.avatars]));
      for (const key of keys) {
        if (stillCurrent(key)) {
          avatarStore.set(key, { avatars: found.get(key) ?? null, status: 'settled' });
        }
      }
    })
    .catch(() => {
      // A failed fetch is a confirmed miss, never an endless empty slot.
      for (const key of keys) {
        if (stillCurrent(key)) avatarStore.set(key, { avatars: null, status: 'settled' });
      }
    })
    .finally(notifyAvatarListeners);
}

/** Ask for one channel's real photos. Repeated mounts are free. */
export function requestChannelAvatar(raw: string | null | undefined): void {
  const key = channelAvatarKey(raw);
  if (!key || avatarStore.has(key) || avatarQueue.has(key)) return;
  avatarQueue.add(key);
  if (!flushScheduled) {
    flushScheduled = true;
    queueMicrotask(flushAvatarQueue);
  }
}

export function getChannelAvatarState(raw: string | null | undefined): ChannelAvatarState | undefined {
  return avatarStore.get(channelAvatarKey(raw));
}

export function subscribeChannelAvatars(listener: () => void): () => void {
  avatarListeners.add(listener);
  return () => avatarListeners.delete(listener);
}
/**
 * Forget these channel refs after a slug edit/unlink, then ask for them
 * again. The generation bump makes any GET already in flight for an old
 * ref a no-op, so its response cannot republish the replaced photo.
 */
export function invalidateChannelAvatars(refs: readonly string[]): void {
  const keys = [...new Set(refs.map(channelAvatarKey).filter(Boolean))];
  if (!keys.length) return;
  for (const key of keys) {
    avatarGenerations.set(key, (avatarGenerations.get(key) ?? 0) + 1);
    avatarStore.delete(key);
    avatarQueue.delete(key);
  }
  notifyAvatarListeners();
  for (const key of keys) requestChannelAvatar(key);
}

/**
 * The full slug-edit eviction: delete the OLD handle's rows in the archive,
 * then drop and re-request the client keys. Deleting first means a re-fetch
 * cannot land before the row it must not read is gone.
 */
export async function forgetChannelAvatars(
  refs: readonly string[],
  platform?: AvatarPlatform,
): Promise<void> {
  const names = [...new Set(refs.map((ref) => String(ref ?? '').trim()).filter(Boolean))];
  if (!names.length) return;
  try {
    await apiDelete('/api/archive/channel-avatars', { channels: names, platform }, {
      signal: AbortSignal.timeout(3000),
    });
  } catch { /* avatar storage is best-effort; the client cache still has to go */ }
  invalidateChannelAvatars(names);
}

/** Test seam: a new page/stack must not inherit another run's cache. */
export function resetChannelAvatarStore(): void {
  avatarStore.clear();
  avatarQueue = new Set();
  flushScheduled = false;
  avatarGenerations.clear();
}
