// A row's platform arrives as the UI LABEL, and for a year three copies of
// `v.platform === 'youtube'` compared it to a lowercase slug. Every one was dead:
// the YouTube branch never ran, and the `else` branch called the Twitch warm,
// which refuses a YouTube URL - so a YouTube VOD row warmed nothing and the click
// paid the full cold resolve.
//
// The fixtures below use the WIRE spelling on purpose. A lowercase fixture is what
// kept the sibling picker (`pickChannelRowVodToWarm`, §67) green while it matched
// nothing on a real row: a test that agrees with the code instead of with the wire
// tests nothing. Each case also accepts the lowercase slug, because a slug spelling
// must not be able to break the warm if the API ever changes.

import { describe, expect, it } from 'vitest';

import { channelRowWarmKind } from './previewPlayerUtils';
import { isTwitchPlatformLabel, isYoutubePlatformLabel } from './channelUtils';

describe('channelRowWarmKind', () => {
  it('warms the YouTube path for the label the API actually sends', () => {
    expect(channelRowWarmKind('YouTube')).toBe('youtube');
    expect(channelRowWarmKind(' youtube ')).toBe('youtube');
  });

  it('warms the resolve path for Twitch and Kick labels', () => {
    expect(channelRowWarmKind('Twitch')).toBe('vod');
    expect(channelRowWarmKind('Kick')).toBe('vod');
  });

  it('warms nothing for a clip or a members-only row, but does warm a Short', () => {
    expect(channelRowWarmKind('YouTube', { clip: true })).toBe('none');
    expect(channelRowWarmKind('YouTube', { membersOnly: true })).toBe('none');
    // A Short IS warmed: it is a plain `/watch?v=` row and measured 20 726 ms
    // cold on the same id, so refusing it was the defect, not the contract.
    expect(channelRowWarmKind('YouTube', { short: true })).toBe('youtube');
    expect(channelRowWarmKind('YouTube', { clip: true, short: true })).toBe('youtube');
    expect(channelRowWarmKind('Twitch', { clip: true })).toBe('none');
  });

  it('warms nothing for a platform it does not recognise', () => {
    expect(channelRowWarmKind(undefined)).toBe('none');
    expect(channelRowWarmKind('')).toBe('none');
    expect(channelRowWarmKind('Rumble')).toBe('none');
  });
});

describe('platform label predicates', () => {
  it('accepts the wire label and the slug, and nothing else', () => {
    expect(isYoutubePlatformLabel('YouTube')).toBe(true);
    expect(isYoutubePlatformLabel('youtube')).toBe(true);
    expect(isYoutubePlatformLabel('YouTube  ')).toBe(true);
    expect(isYoutubePlatformLabel('Youtube')).toBe(true);
    expect(isYoutubePlatformLabel('Twitch')).toBe(false);
    expect(isYoutubePlatformLabel(undefined)).toBe(false);

    expect(isTwitchPlatformLabel('Twitch')).toBe(true);
    expect(isTwitchPlatformLabel('twitch')).toBe(true);
    expect(isTwitchPlatformLabel('YouTube')).toBe(false);
    expect(isTwitchPlatformLabel(null)).toBe(false);
  });
});
