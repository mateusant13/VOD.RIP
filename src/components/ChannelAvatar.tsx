/**
 * Real channel avatar for every surface that names a channel.
 *
 * A URL here is NEVER derived from a slug: it comes from a real platform
 * payload already in flight (Kick user.profile_pic, Twitch GQL profileImageURL,
 * YouTube channel thumbnails) and is stored by backend/services/archive_db.
 * Without an explicit payload the shared store batches all mounts into one
 * request; initials are reserved for a confirmed miss or a broken image.
 */
import { memo, useEffect, useReducer, useState } from 'react';
import {
  channelAvatarKey,
  getChannelAvatarState,
  requestChannelAvatar,
  subscribeChannelAvatars,
  type ChannelAvatarMap,
} from '../channelAvatars';

type AvatarPlatform = 'twitch' | 'kick' | 'youtube';

const ORDER: AvatarPlatform[] = ['twitch', 'kick', 'youtube'];
const AVATAR_HUES = [24, 150, 200, 265, 330];

function initialsFor(channel: string): string {
  const parts = channel.replace(/^@/, '').split(/[\s_-]+/).filter(Boolean);
  if (parts.length === 0) return '?';
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return (parts[0][0] + parts[1][0]).toUpperCase();
}

function hueFor(channel: string): number {
  let hash = 0;
  for (let i = 0; i < channel.length; i += 1) hash = (hash * 31 + channel.charCodeAt(i)) | 0;
  return AVATAR_HUES[Math.abs(hash) % AVATAR_HUES.length];
}

export const ChannelAvatar = memo(function ChannelAvatar({
  channel,
  size = 18,
  avatars,
  platform,
}: {
  channel?: string | null;
  size?: number;
  /** Optional explicit payload; without it the component fetches via the
   *  shared, batched store. */
  avatars?: ChannelAvatarMap;
  /** Preferred photo when the caller knows which platform the row is about. */
  platform?: AvatarPlatform;
}) {
  const key = channelAvatarKey(channel);
  const external = avatars !== undefined;
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  useEffect(() => {
    if (external || !key) return;
    const unsubscribe = subscribeChannelAvatars(rerender);
    requestChannelAvatar(key);
    return unsubscribe;
  }, [key, external]);

  const [brokenUrl, setBrokenUrl] = useState<string | null>(null);
  const name = (channel ?? '').trim();
  if (!name) return null;

  const state = external
    ? { avatars, status: 'settled' as const }
    : getChannelAvatarState(key);
  const photos = state?.avatars ?? undefined;
  const pending = !external && (!state || state.status === 'pending');
  const hue = hueFor(name.toLowerCase());
  const chosen = (platform && photos?.[platform] ? platform : null)
    ?? ORDER.find((p) => Boolean(photos?.[p]))
    ?? null;
  const url = chosen ? photos?.[chosen] ?? null : null;
  const showImage = Boolean(url && brokenUrl !== url);

  const initials = (
    <span
      data-channel-avatar={key}
      aria-label={name}
      className="inline-flex shrink-0 items-center justify-center rounded-full border border-white/20 font-mono font-bold leading-none text-white/90"
      style={{
        width: size, height: size, fontSize: Math.max(7, Math.round(size * 0.42)),
        backgroundColor: `hsl(${hue} 45% 28%)`,
      }}
    >
      {initialsFor(name)}
    </span>
  );

  const body = showImage ? (
    <img
      src={url ?? undefined}
      alt={name}
      loading="lazy"
      width={size}
      height={size}
      data-channel-avatar-platform={chosen ?? undefined}
      className="shrink-0 rounded-full border border-white/20 object-cover"
      style={{ width: size, height: size }}
      onError={() => setBrokenUrl(url)}
    />
  ) : pending ? (
    <span
      data-channel-avatar-pending={key}
      aria-hidden="true"
      className="inline-block shrink-0 rounded-full border border-white/10 bg-white/5"
      style={{ width: size, height: size }}
    />
  ) : initials;

  return body;
});
