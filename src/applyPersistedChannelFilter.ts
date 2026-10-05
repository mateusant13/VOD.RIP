/**
 * One place that decides what a persisted channel filter does to the UI.
 *
 * WHY THIS EXISTS: there are two persistence paths for the channel content
 * filter and they had drifted apart.
 *   - localStorage `vodrip_channel_ui`, read at module scope through
 *     `loadStoredChannelUi()` -> `normalizeChannelContentFilter`.
 *   - the `channel_content_filter` SETTING, read asynchronously in App's
 *     loadSettings() after `/api/settings` resolves.
 *
 * The settings path is the one that was never covered end-to-end: its guard
 * lived inline inside a ~200-line useEffect that mounts the entire App, so no
 * test could reach it without a full mount, and the reload defect it guards
 * against (a value silently reverting) is precisely the kind that only shows
 * up on a real reload. Extracting the guard makes it a unit, which is what
 * turns "the filter reverts after a reload" from an untestable claim into a
 * failing assertion.
 *
 * The two paths deliberately differ, and this file is where that difference is
 * stated instead of left to be rediscovered:
 *   - localStorage is read BEFORE first paint, so an unknown stored value is
 *     COERCED to the default (a usable UI beats no filter).
 *   - the setting arrives after paint and only overrides what the UI already
 *     shows, so an unknown value is IGNORED rather than coerced - overriding a
 *     working default with 'vods' because the server sent something new would
 *     silently undo the user's choice.
 */
import {
  isChannelContentFilter,
  normalizeChannelContentFilter,
  type ChannelContentFilter,
} from './channelContentFilter';

/** Persisted localStorage blob shape (a subset of what the UI stores).
 *  `content` is `unknown`, NOT `string`: this value comes out of JSON.parse and
 *  is untrusted, so the type must admit the junk that actually arrives or the
 *  caller has to cast before it can be tested. */
export type StoredChannelUi = {
  kick?: boolean;
  twitch?: boolean;
  youtube?: boolean;
  content?: unknown;
};

/**
 * First-paint filter from the localStorage blob. Coerces junk to the default.
 */
export function channelFilterFromStoredUi(stored: StoredChannelUi): ChannelContentFilter {
  return normalizeChannelContentFilter(stored.content);
}

/**
 * The filter the `/api/settings` payload asks for, or null when it must be
 * left alone.
 *
 * Returning null rather than a default is the point: App only calls
 * setChannelContentFilter on a non-null result, so a missing, malformed or
 * future value cannot move the UI off a filter the user can already see.
 */
export function channelFilterFromSettings(settings: {
  channel_content_filter?: unknown;
}): ChannelContentFilter | null {
  // Ignore-and-leave-alone. See channelFilterFromStoredUi for why this path
  // deliberately differs: it runs after first paint, so an unknown value must
  // not override a filter the user can already see.
  return isChannelContentFilter(settings.channel_content_filter)
    ? settings.channel_content_filter
    : null;
}