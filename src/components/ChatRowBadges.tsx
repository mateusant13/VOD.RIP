/**
 * Compact per-message platform + role chips for archived chat rows.
 *
 * Badge storage is platform-specific (measured on the real archive 2026-11-23):
 * Twitch `["moderator/1","subscriber/3"]`, Kick
 * `[{"name":"level","metadata":{"level":41},...}]`, YouTube
 * `["Moderador"]`, `["Membro (6 meses)"]`. The normalizer below reads all
 * three shapes rather than teaching each row renderer about them.
 */
import { memo } from 'react';
import PlatformVodIcon from './PlatformVodIcon';

const PLATFORM_STYLE: Record<string, { label: string; cls: string }> = {
  kick: { label: 'Kick', cls: 'border-[#53fc18]/50 bg-[#53fc18]/10 text-[#9fff7a]' },
  twitch: { label: 'Twitch', cls: 'border-[#9146FF]/50 bg-[#9146FF]/10 text-[#cbb0ff]' },
  youtube: { label: 'YouTube', cls: 'border-[#F03030]/50 bg-[#F03030]/10 text-[#ff9a9a]' },
};

export const ChatPlatformBadge = memo(function ChatPlatformBadge({
  platform,
}: {
  platform: string | null | undefined;
}) {
  const key = (platform || '').toLowerCase();
  if (!key) return null;
  const info = PLATFORM_STYLE[key] ?? {
    label: platform as string,
    cls: 'border-zinc-600 bg-zinc-800/60 text-zinc-300',
  };
  return (
    <span
      data-platform-badge={key}
      title={info.label}
      className={`inline-flex shrink-0 items-center border px-1 py-px align-middle leading-none ${info.cls}`}
    >
      {/* LOGO, not the word (owner order 2026-11-24: "when i hovered, it was
          written 'twitch' instead of twitch logo, for the chatters"). The
          platform name survives as `title`/aria-label, which is what a
          screen reader and a tooltip need; the row itself stays compact. */}
      <PlatformVodIcon platform={key} className="w-2.5 h-2.5" />
    </span>
  );
});

interface RoleStyle {
  label: string;
  title: string;
  cls: string;
  match: RegExp;
}

const ROLE_STYLES: ReadonlyArray<RoleStyle> = [
  {
    match: /^(?:broadcaster|owner|streamer|host)$/,
    label: 'OWNER', title: 'Broadcaster',
    cls: 'border-orange-500/50 bg-orange-500/10 text-orange-300',
  },
  {
    match: /^(?:lead[_-]?)?moderator$|^moderador$|^mod$|^staff$/,
    label: 'MOD', title: 'Moderator',
    cls: 'border-amber-500/50 bg-amber-500/10 text-amber-300',
  },
  {
    match: /^vip$/,
    label: 'VIP', title: 'VIP',
    cls: 'border-pink-500/50 bg-pink-500/10 text-pink-300',
  },
  {
    match: /^(?:subscriber|sub|premium|founder)$|^(?:member|membro|novo membro)(?:\s|\()/,
    label: 'SUB', title: 'Subscriber / member',
    cls: 'border-sky-500/50 bg-sky-500/10 text-sky-300',
  },
  {
    match: /^(?:verified|verificado)$/,
    label: 'VERIFIED', title: 'Verified',
    cls: 'border-zinc-600 bg-zinc-800/60 text-zinc-300',
  },
];

/** All role labels carried by one stored badge payload; deduped, at most 3. */
export function chatRoleLabels(badges: unknown): RoleStyle[] {
  if (!badges) return [];
  let raw: unknown[];
  if (Array.isArray(badges)) raw = badges;
  else if (typeof badges === 'string') {
    try {
      const parsed: unknown = JSON.parse(badges);
      raw = Array.isArray(parsed) ? parsed : [badges];
    } catch {
      raw = [badges];
    }
  } else return [];

  const tokens: string[] = [];
  for (const item of raw) {
    if (typeof item === 'string') {
      // Twitch also stores Python-dict reprs; pull every setID/name/title
      // before falling back to the plain "set/version" string.
      const dictValues = Array.from(
        item.matchAll(/(?:setid|name|title)['"]?\s*:\s*['"]([^'"]+)['"]/gi),
        (m) => m[1],
      );
      tokens.push(...(dictValues.length ? dictValues : [item]));
    } else if (item && typeof item === 'object') {
      const b = item as Record<string, unknown>;
      const value = b.name ?? b.setID ?? b.setid ?? b.title;
      if (value != null) tokens.push(String(value));
    }
  }
  const labels: RoleStyle[] = [];
  for (const token of tokens) {
    const word = token.split('/')[0].trim().toLowerCase();
    const style = ROLE_STYLES.find((r) => r.match.test(word));
    if (style && !labels.some((r) => r.label === style.label)) labels.push(style);
    if (labels.length === 3) break;
  }
  return labels;
}

export const ChatRoleBadges = memo(function ChatRoleBadges({
  badges,
}: {
  badges: unknown;
}) {
  const labels = chatRoleLabels(badges);
  if (labels.length === 0) return null;
  return (
    <span className="inline-flex shrink-0 items-center gap-0.5 align-middle">
      {labels.map((r) => (
        <span
          key={r.label}
          data-role-badge={r.label}
          title={r.title}
          className={`inline-flex shrink-0 items-center border px-1 py-px align-middle font-mono text-[8px] font-bold uppercase leading-none ${r.cls}`}
        >
          {r.label}
        </span>
      ))}
    </span>
  );
});
