/**
 * The resolve poll has TWO different failures and they must never share one
 * string.
 *
 * MEASURED DEFECT this exists for (2026-11-26): `https://www.twitch.tv/videos/1`
 * answered the create in 94 ms and the first poll came back `resolving=false`
 * with `resolve_error="TwitchVodUnavailable: Twitch VOD 1 is unavailable —
 * Twitch reports no playable source for it..."`; Kick answered
 * `"KickNotFound: ... not found"`. Both were rendered as the deadline wording
 * ("Sem resposta do servidor" / "No response from server") — a sentence that
 * says the server was SILENT while it had in fact answered with the exact
 * reason. That mislabel is why searching the logs for silence never found it.
 *
 * So the split is by EVIDENCE, not by wording:
 *
 *   answered  the server delivered `resolve_error` — the upstream said no.
 *             The user gets the mapped, jargon-free verdict below, and the
 *             RAW reason goes to the diagnostic ring (`previewDiag`) where the
 *             timing ledger carries it.
 *   silent    nothing came back inside the poll budget (timeout / network).
 *             ONLY this case may use the 'No response from server' key — that
 *             key's meaning is now exactly "the server did not answer".
 *
 * Classification reads the backend's own exception NAME prefix
 * (`"TwitchVodUnavailable: ..."`, written by `preview/session.py`'s resolve
 * thread) — the same typed contract `services/preview/upstream.py:terminal_reason`
 * keys on — never free-form English prose.
 */
import { detectUrlPlatform } from './channelUtils';

/** Twitch answered: no playback path worked (removed / expired / sub-only / geo). */
export const TWITCH_VOD_UNAVAILABLE_KEY =
  'This VOD is unavailable on Twitch — removed, expired, subscriber-only, or region-locked';

/** Kick answered 404 / no playable source for this video. */
export const KICK_VOD_UNAVAILABLE_KEY =
  'This VOD is unavailable on Kick — it does not exist or was removed';

/** The server answered, but not with a verdict we can name. Still an answer. */
export const RESOLVE_FAILED_KEY =
  'The server could not resolve this video — check the link and try again';

/** Output never arrived, which is a timeout, not silence from the server. */
const TOO_SLOW_KEY = 'Preview took too long — try again';

/** The backend's exception-name prefix, or '' when the reason is untyped. */
function resolveErrorName(rawReason: string): string {
  const m = /^\s*([A-Za-z][A-Za-z0-9_]*)\s*:/.exec(rawReason ?? '');
  return m ? m[1] : '';
}

/**
 * The i18n KEY for a reason the SERVER delivered. Pass it to `t()`.
 *
 * `url` is only a fallback: a namespaced reason is authoritative (a Kick
 * error on a Kick URL stays Kick even if the URL box moved on), and the
 * platform lookup covers an untyped reason on a known URL.
 */
export function previewResolveErrorKey(rawReason: string, url: string): string {
  switch (resolveErrorName(rawReason)) {
    case 'TwitchVodUnavailable':
      return TWITCH_VOD_UNAVAILABLE_KEY;
    case 'KickNotFound':
    case 'KickVideoUnavailable':
      return KICK_VOD_UNAVAILABLE_KEY;
    case 'PreviewNoOutput':
      // The server's own first-output ceiling: the upstream produced nothing.
      // That is a timeout on our side of the wire, never silence from it.
      return TOO_SLOW_KEY;
    default:
      break;
  }
  const platform = detectUrlPlatform(url ?? '');
  if (platform === 'twitch') return TWITCH_VOD_UNAVAILABLE_KEY;
  if (platform === 'kick') return KICK_VOD_UNAVAILABLE_KEY;
  return RESOLVE_FAILED_KEY;
}
