/**
 * Channel avatar slot for archive-search sections and rows.
 *
 * A URL here is NEVER derived from a slug: it comes from a real payload the
 * app already fetched (Kick user.profile_pic, Twitch GQL profileImageURL,
 * YouTube channel-tab thumbnails) and is stored by backend/services/archive_db.
 * With one URL we render it; with two or more the same slot becomes a button
 * that cycles platforms. With no URL (or a broken one) the deterministic
 * initials path is unchanged.
 */
import { memo, useState } from 'react';

type AvatarPlatform = 'twitch' | 'kick' | 'youtube';
type Avatars = Partial<Record<AvatarPlatform, string>>;

const ORDER: AvatarPlatform[] = ['twitch', 'kick', 'youtube'];
const LABEL: Record<AvatarPlatform, string> = {
  twitch: 'Twitch',
  kick: 'Kick',
  youtube: 'YouTube',
};
const TICK: Record<AvatarPlatform, string> = { twitch: 'T', kick: 'K', youtube: 'Y' };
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
}: {
  channel?: string | null;
  size?: number;
  avatars?: Avatars;
}) {
  const [index, setIndex] = useState(0);
  const [brokenUrl, setBrokenUrl] = useState<string | null>(null);
  const name = (channel ?? '').trim();
  if (!name) return null;

  const hue = hueFor(name.toLowerCase());
  const key = name.toLowerCase();
  const available = ORDER.filter((p) => Boolean(avatars?.[p]));
  const platform = available.length ? available[index % available.length] : null;
  const url = platform ? avatars?.[platform] ?? null : null;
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
      data-channel-avatar-platform={platform ?? undefined}
      className="shrink-0 rounded-full border border-white/20 object-cover"
      style={{ width: size, height: size }}
      onError={() => setBrokenUrl(url)}
    />
  ) : initials;

  if (available.length < 2) return body;

  const next = ORDER[(ORDER.indexOf(platform ?? 'twitch') + 1) % ORDER.length];
  const nextPlatform = available.includes(next) ? next : available[0];
  return (
    <button
      type="button"
      onClick={() => setIndex((i) => (i + 1) % available.length)}
      title={`Switch to ${LABEL[nextPlatform]} photo`}
      aria-label={`Switch to ${LABEL[nextPlatform]} photo for ${name}`}
      className="relative inline-flex shrink-0 items-center justify-center rounded-full focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-400"
      style={{ width: size, height: size }}
    >
      {body}
      <span
        aria-hidden="true"
        className="absolute -bottom-0.5 -right-0.5 flex h-2.5 w-2.5 items-center justify-center rounded-full bg-slate-900 text-[7px] font-bold leading-none text-white ring-1 ring-white/30"
      >
        {TICK[platform ?? 'twitch']}
      </span>
    </button>
  );
});
