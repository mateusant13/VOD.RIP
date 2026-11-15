import { describe, expect, it } from 'vitest';
import { channelContentTabs } from './channelContentFilter';

/**
 * Owner, verbatim (2026-11-15):
 *   "should have section for REAL vods from youtube, and section for videos.
 *    with videos being the left most one, since its the most searched by users"
 *   "when ONLY youtube selected, should not have a section of 'clips'"
 */
describe('channel content tabs', () => {
  it('YouTube-only offers Videos FIRST, then VODs, then Shorts', () => {
    expect(channelContentTabs(true).map((t) => t.label)).toEqual([
      'Videos',
      'VODs',
      'Shorts',
    ]);
  });

  it('NEGATIVE: YouTube-only never offers Clips', () => {
    const keys = channelContentTabs(true).map((t) => t.key);
    expect(keys).not.toContain('clips');
  });

  it('YouTube-only separates REAL VODs (streams) from Videos (vods)', () => {
    const keys = channelContentTabs(true).map((t) => t.key);
    expect(keys).toContain('streams');
    expect(keys).toContain('vods');
    // Videos is left-most, so `vods` must not be the stream tab.
    expect(keys[0]).toBe('vods');
  });

  it('multi-platform keeps VODs/Shorts/Clips and gains no streams button', () => {
    const tabs = channelContentTabs(false);
    expect(tabs.map((t) => t.key)).toEqual(['vods', 'shorts', 'clips']);
    expect(tabs.map((t) => t.key)).not.toContain('streams');
  });
});
