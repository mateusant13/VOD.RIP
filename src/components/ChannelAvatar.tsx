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
  platformChannels,
  cycleLabel,
}: {
  channel?: string | null;
  size?: number;
  /** Optional explicit payload; without it the component fetches via the
   *  shared, batched store. */
  avatars?: ChannelAvatarMap;
  /** Preferred photo when the caller knows which platform the row is about. */
  platform?: AvatarPlatform;
  platformChannels?: ChannelAvatarMap;
  cycleLabel?: string;
}) {
  const key = channelAvatarKey(channel);
  const external = avatars !== undefined;
  const twitchKey = channelAvatarKey(platformChannels?.twitch);
  const kickKey = channelAvatarKey(platformChannels?.kick);
  const youtubeKey = channelAvatarKey(platformChannels?.youtube);
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  useEffect(() => {
    if (external || !key) return;
    const unsubscribe = subscribeChannelAvatars(rerender);
    for (const candidate of new Set([key, twitchKey, kickKey, youtubeKey])) {
      if (candidate) requestChannelAvatar(candidate);
    }
    return unsubscribe;
  }, [key, external, twitchKey, kickKey, youtubeKey]);

  const [brokenUrls, setBrokenUrls] = useState<ReadonlySet<string>>(() => new Set());
  const [selected, setSelected] = useState<AvatarPlatform | null>(null);
  const name = (channel ?? '').trim();
  if (!name) return null;

  const state = external
    ? { avatars, status: 'settled' as const }
    : getChannelAvatarState(key);
  const platformKeys = { twitch: twitchKey, kick: kickKey, youtube: youtubeKey };
  const candidates = ORDER.flatMap((p) => {
    const platformKey = platformKeys[p];
    const url = !external && platformKey
      ? getChannelAvatarState(platformKey)?.avatars?.[p]
      : state?.avatars?.[p];
    const isTwitchPlaceholder = p === 'twitch' && url && /\/(?:default_profile|user-default-pictures)/.test(url);
    return url && !isTwitchPlaceholder && !brokenUrls.has(url) ? [{ platform: p, url }] : [];
  });
  const pending = !external && (!state || state.status === 'pending');
  const hue = hueFor(name.toLowerCase());
  const photo = candidates.find((entry) => entry.platform === (selected ?? platform)) ?? candidates[0];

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

  const body = photo ? (
    <img
      key={photo.url}
      src={photo.url}
      alt={name}
      loading="lazy"
      width={size}
      height={size}
      data-channel-avatar-platform={photo.platform}
      className="shrink-0 rounded-full border border-white/20 object-cover"
      style={{ width: size, height: size }}
      onError={() => setBrokenUrls((previous) => new Set(previous).add(photo.url))}
    />
  ) : pending ? (
    <span
      data-channel-avatar-pending={key}
      aria-hidden="true"
      className="inline-block shrink-0 rounded-full border border-white/10 bg-white/5"
      style={{ width: size, height: size }}
    />
  ) : initials;

  if (!cycleLabel || !photo || candidates.length < 2) return body;
  return (
    <button
      type="button"
      aria-label={cycleLabel}
      title={cycleLabel}
      className="inline-flex shrink-0 rounded-full"
      onClick={() => {
        const next = (candidates.indexOf(photo) + 1) % candidates.length;
        setSelected(candidates[next].platform);
      }}
    >
      {body}
    </button>
  );
});
