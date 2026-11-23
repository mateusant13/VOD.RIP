/**
 * Real channel avatars for the archive search UI.
 *
 * The backend only returns channels for which a real URL was captured from a
 * platform payload already in flight; a missing item means the initials path
 * in ChannelAvatar owns that channel. Callers do not need to know the route
 * or its 60-channel cap.
 */
import { apiGet } from './hooks/useApiClient';

export type AvatarPlatform = 'twitch' | 'kick' | 'youtube';
export type ChannelAvatarMap = Partial<Record<AvatarPlatform, string>>;

export interface ChannelAvatarItem {
  channel: string;
  avatars: ChannelAvatarMap;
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
  const names = Array.from(new Set(channels.map((c) => c.trim()).filter(Boolean)));
  const chunks: string[][] = [];
  for (let i = 0; i < names.length; i += size) chunks.push(names.slice(i, i + size));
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
  return pages.flatMap((page) => page.items ?? []);
}
