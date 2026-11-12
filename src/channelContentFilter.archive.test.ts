import { describe, expect, it } from 'vitest';
import { isFullArchive } from './channelContentFilter';

/**
 * The row type decides whether an offset/trim/download is meaningful.
 * Fixtures are the measured shapes: `naguura` 117 ARCHIVE + 180 HIGHLIGHT +
 * 3 UPLOAD, and `gaules`' 141 s row that IS an archive (so duration cannot
 * stand in for the type).
 */
describe('isFullArchive', () => {
  it('accepts a typed ARCHIVE even at highlight length', () => {
    // gaules: 141 s, broadcastType=ARCHIVE — a length test would condemn it.
    expect(isFullArchive({ platform: 'Twitch', broadcast_type: 'ARCHIVE' })).toBe(true);
  });

  it('rejects a typed HIGHLIGHT and a typed UPLOAD', () => {
    expect(isFullArchive({ platform: 'Twitch', broadcast_type: 'HIGHLIGHT' })).toBe(false);
    expect(isFullArchive({ platform: 'Twitch', broadcast_type: 'UPLOAD' })).toBe(false);
  });

  it('normalises case and whitespace on the type', () => {
    expect(isFullArchive({ platform: 'Twitch', broadcast_type: ' archive ' })).toBe(true);
    expect(isFullArchive({ platform: 'Twitch', broadcast_type: 'highlight' })).toBe(false);
  });

  it('refuses a Twitch row whose type was never learned', () => {
    // A pre-broadcast_type index row: unknown is not archive, or a consumer
    // invents an offset for a row nobody classified.
    expect(isFullArchive({ platform: 'Twitch' })).toBe(false);
    expect(isFullArchive({ platform: 'Twitch', broadcast_type: null })).toBe(false);
  });

  it('accepts non-Twitch rows, which never carry the field', () => {
    expect(isFullArchive({ platform: 'Kick' })).toBe(true);
    expect(isFullArchive({ platform: 'YouTube' })).toBe(true);
  });
});
