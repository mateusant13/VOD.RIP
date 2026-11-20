import { describe, expect, it } from 'vitest';
import { channelContentTabs } from './channelContentFilter';

/**
 * Owner, verbatim (2026-11-15):
 *   "should have section for REAL vods from youtube, and section for videos.
 *    with videos being the left most one, since its the most searched by users"
 *   "when ONLY youtube selected, should not have a section of 'clips'"
 *
 * Owner, verbatim (2026-11-20), multi-platform live popup:
 *   "EM LIVE COM MAIS DE UMA PLATAFORMA, CASO YOUTUBE NAO ESTEJA FILTRADO,
 *    NAO E PRA TER O FILTRO CHAMADO 'SHORTS'"
 */
const ytOnly = { youtubePlatformOnly: true, youtubeVisible: true };
const multiWithYouTube = { youtubePlatformOnly: false, youtubeVisible: true };
const multiNoYouTube = { youtubePlatformOnly: false, youtubeVisible: false };

describe('channel content tabs', () => {
  it('YouTube-only offers Videos FIRST, then VODs, then Shorts', () => {
    expect(channelContentTabs(ytOnly).map((t) => t.label)).toEqual([
      'Videos',
      'VODs',
      'Shorts',
    ]);
  });

  it('NEGATIVE: YouTube-only never offers Clips', () => {
    const keys = channelContentTabs(ytOnly).map((t) => t.key);
    expect(keys).not.toContain('clips');
  });

  it('YouTube-only separates REAL VODs (streams) from Videos (vods)', () => {
    const keys = channelContentTabs(ytOnly).map((t) => t.key);
    expect(keys).toContain('streams');
    expect(keys).toContain('vods');
    // Videos is left-most, so `vods` must not be the stream tab.
    expect(keys[0]).toBe('vods');
  });

  it('multi-platform WITH YouTube visible offers VODs/Clips and NO Shorts', () => {
    // The owner's report, pinned: a Kick+Twitch+YouTube channel with the
    // YouTube filter on has no "Shorts" button.
    const tabs = channelContentTabs(multiWithYouTube);
    expect(tabs.map((t) => t.key)).toEqual(['vods', 'clips']);
    expect(tabs.map((t) => t.key)).not.toContain('shorts');
    expect(tabs.map((t) => t.key)).not.toContain('streams');
  });

  it('multi-platform WITHOUT YouTube keeps VODs/Shorts/Clips and no streams', () => {
    // Shorts is the only filter that can show those rows when YouTube is the
    // one platform whose rows are excluded from the other tabs, so it survives.
    const tabs = channelContentTabs(multiNoYouTube);
    expect(tabs.map((t) => t.key)).toEqual(['vods', 'shorts', 'clips']);
    expect(tabs.map((t) => t.key)).not.toContain('streams');
  });
});
