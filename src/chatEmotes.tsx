/**
 * Chatterino-style custom chat emotes (BetterTTV + FrankerFaceZ + 7TV) —
 * render-only. The original message text is NEVER rewritten: the stored /
 * searchable `row.text` stays verbatim (text/semantic search indexes
 * messages.text), the split only happens at render time.
 *
 * Matching mirrors Chatterino: exact CASE-SENSITIVE whole-word lookup — the
 * message splits on whitespace and a token must equal an emote name. A
 * token that matches renders as an inline <img>; every other token stays
 * verbatim text (original whitespace preserved).
 *
 * Emote source: GET /api/chat/emotes?platform={twitch|kick}&slug={login} →
 * {"emotes": [{name, provider ("bttv"|"ffz"|"7tv"|"twitch"), url, global}]},
 * names already deduped server-side by Chatterino priority (FFZ channel >
 * BTTV channel > 7TV channel > FFZ global > BTTV global > 7TV global >
 * Twitch global). slug is REQUIRED (missing → HTTP 400; there is no
 * global-only mode), so the hook skips the call entirely without a login.
 */
import { memo, useEffect, useState } from 'react';

/** Emote name (verbatim token) → emote image URL. */
export type EmoteMap = Map<string, string>;

/** One renderable piece of a chat message: a verbatim text run (including
 *  whitespace separators) or a matched emote token. */
export type EmoteSegment = { text: string } | { emote: string; url: string };

const EMPTY_EMOTES: EmoteMap = new Map();
/** Module-level cache + in-flight dedupe keyed by twitch login. */
const emoteCache = new Map<string, EmoteMap>();
const emoteInflight = new Map<string, Promise<EmoteMap>>();

/** Tokenisation is pure per (message text, emote set), but the panel
 *  re-renders its visible window on every playhead tick — without this the
 *  same ~300 visible messages were re-split ~4×/s. Keyed by the emote-map
 *  identity (a WeakMap, so a swapped/freed channel map drops its own
 *  entries) then by message text; each map is pruned once it passes
 *  SEGMENT_CACHE_MAX so a long session cannot grow it without bound. */
const SEGMENT_CACHE_MAX = 512;
const segmentCache = new WeakMap<EmoteMap, Map<string, EmoteSegment[]>>();

/** Kick's OWN emote wire format rides inside `content`:
 *  `[emote:37232:PeeepoClap]` / `[emote:4148074:HYPERCLAP]` (captured frames
 *  2026-11-19 and 2026-11-24). The id IS the CDN key, so these render without
 *  the custom-emote map at all — before this the panel painted the raw
 *  placeholder, which is the owner's "ta só codigo de emote" (2026-11-24). */
const KICK_EMOTE_TOKEN = /\[emote:(\d+):([^\]]*)\]/g;
const kickEmoteUrl = (id: string) => `https://files.kick.com/emotes/${id}/fullsize`;

function pushTextRun(out: EmoteSegment[], part: string): void {
  if (!part.includes('[emote:')) {
    out.push({ text: part });
    return;
  }
  KICK_EMOTE_TOKEN.lastIndex = 0;
  let last = 0;
  for (let m = KICK_EMOTE_TOKEN.exec(part); m; m = KICK_EMOTE_TOKEN.exec(part)) {
    if (m.index > last) out.push({ text: part.slice(last, m.index) });
    out.push({ emote: m[2] || m[1], url: kickEmoteUrl(m[1]) });
    last = m.index + m[0].length;
  }
  if (last < part.length) out.push({ text: part.slice(last) });
}

function segmentsFor(text: string, emotes: EmoteMap): EmoteSegment[] {
  let byText = segmentCache.get(emotes);
  if (!byText) {
    byText = new Map();
    segmentCache.set(emotes, byText);
  }
  const hit = byText.get(text);
  if (hit) return hit;
  const out: EmoteSegment[] = [];
  for (const part of text.split(/(\s+)/)) {
    if (part === '') continue; // split's leading/trailing empties — nothing to render
    const url = emotes.get(part);
    if (url) out.push({ emote: part, url });
    else if (/^\s+$/.test(part)) out.push({ text: part });
    else pushTextRun(out, part);
  }
  if (byText.size >= SEGMENT_CACHE_MAX) byText.clear();
  byText.set(text, out);
  return out;
}

/**
 * Tokenize a chat message for emote rendering: split on whitespace (keeping
 * separators), exact case-sensitive whole-word match against `emotes`, plus
 * Kick's inline `[emote:<id>:<name>]` wire tokens (rendered from the id, no
 * map needed). Non-matching text (and all whitespace) stays verbatim;
 * concatenating the TEXT segments reproduces the original text exactly, and a
 * Kick placeholder is the one segment that replaces the wire token with its
 * name.
 *
 * Memoised per (text, emote set) — the returned array is the cached instance
 * and MUST be treated as read-only by callers.
 */
export function splitChatEmotes(text: string, emotes: EmoteMap): EmoteSegment[] {
  return segmentsFor(text, emotes);
}

interface EmotesResponse {
  emotes?: Array<{ name?: string; provider?: string; url?: string; global?: boolean }>;
}

async function loadEmotes(platform: string, slug: string): Promise<EmoteMap> {
  const q = new URLSearchParams({ platform, slug });
  const res = await fetch(`/api/chat/emotes?${q.toString()}`);
  if (!res.ok) throw new Error(`emote fetch failed: HTTP ${res.status}`);
  const data = (await res.json()) as EmotesResponse;
  const map: EmoteMap = new Map();
  for (const e of data.emotes ?? []) {
    if (e.name && e.url) map.set(e.name, e.url);
  }
  return map;
}

/**
 * Channel emotes for a chat surface. Twitch/Kick + login → fetches once per
 * (platform, slug) pair (module-level cache; concurrent calls dedupe on one
 * in-flight request). YouTube / unknown platform / missing login → empty map
 * WITHOUT fetching (the API requires a slug and has no global-only mode).
 * Never throws: errors/offline yield the empty map so chat never breaks.
 * no TTL — one fetch per pair per app run; upgrade path: a
 * short-lived cache or re-fetch on panel open if emote sets ever rotate
 * mid-session.
 */
export function useChatEmotes(
  platform: string | null | undefined,
  slug?: string | null,
): EmoteMap {
  const supported = platform === 'twitch' || platform === 'kick';
  const trimmed = supported ? slug?.trim() || null : null;
  const cacheKey = trimmed ? `${platform}:${trimmed}` : null;
  const [emotes, setEmotes] = useState<EmoteMap>(() =>
    cacheKey ? emoteCache.get(cacheKey) ?? EMPTY_EMOTES : EMPTY_EMOTES,
  );
  useEffect(() => {
    if (!cacheKey) {
      // Platform flipped away from twitch/kick (or login dropped) — drop the map.
      setEmotes(EMPTY_EMOTES);
      return;
    }
    const cached = emoteCache.get(cacheKey);
    if (cached) {
      setEmotes(cached);
      return;
    }
    let cancelled = false;
    let p = emoteInflight.get(cacheKey);
    if (!p) {
      // cacheKey is non-null only for twitch/kick, so platform is a string here.
      const plat = platform as string;
      p = loadEmotes(plat, trimmed as string)
        .then((m) => {
          emoteCache.set(cacheKey, m);
          return m;
        })
        .catch(() => EMPTY_EMOTES) // offline/error → plain text, chat never breaks
        .finally(() => {
          emoteInflight.delete(cacheKey);
        });
      emoteInflight.set(cacheKey, p);
    }
    void p.then((m) => {
      if (!cancelled) setEmotes(m);
    });
    return () => {
      cancelled = true;
    };
  }, [cacheKey]);
  return emotes;
}

/** Renders a chat message with emotes: matched tokens become inline <img>s,
 *  everything else stays verbatim text. The message text is never mutated.
 *  Memoised: inside the panel's memoised row set this is the one component
 *  that re-ran its split on every playhead tick. */
export const ChatEmoteText = memo(function ChatEmoteText({
  text,
  emotes,
}: {
  text: string;
  emotes: EmoteMap;
}) {
  if (emotes.size === 0 && !text.includes('[emote:')) {
    // single span when there are no emotes — keeps rows cheap and
    // the DOM text contiguous (tests/copy see the whole message). A Kick
    // placeholder still needs the split: its id is the CDN key.
    return <span>{text}</span>;
  }
  return (
    <>
      {segmentsFor(text, emotes).map((seg, i) =>
        'emote' in seg ? (
          <img
            key={i}
            src={seg.url}
            alt={seg.emote}
            title={seg.emote}
            className="inline-block h-[18px] align-[-4px]"
            loading="lazy"
          />
        ) : (
          <span key={i}>{seg.text}</span>
        ),
      )}
    </>
  );
});
