import { describe, expect, it } from 'vitest';
import { isCurrentPreviewRequest } from './previewPlayerUtils';

describe('isCurrentPreviewRequest', () => {
  const sid = 'c728aa946f35b8f6';

  it('recognises this preview\'s segment and playlist requests', () => {
    expect(isCurrentPreviewRequest(`/api/preview/hls/${sid}/resource?id=abc`, sid)).toBe(true);
    expect(isCurrentPreviewRequest(`/api/preview/hls/${sid}/master.m3u8`, sid)).toBe(true);
    expect(isCurrentPreviewRequest(`http://127.0.0.1:7897/api/preview/hls/${sid}/resource?id=abc`, sid)).toBe(true);
  });

  it('rejects the session the previous click deleted', () => {
    // the measurement: 649e64cf was the PREVIOUS preview, 404'ing after the new one
    // started; treating it as this preview expiring killed a healthy player.
    expect(isCurrentPreviewRequest('/api/preview/hls/649e64cfc1e28e89/resource?id=b55daa06', sid)).toBe(false);
  });

  it('is case-insensitive about the id, which is hex', () => {
    expect(isCurrentPreviewRequest('/api/preview/hls/C728AA946F35B8F6/resource?id=1', sid)).toBe(true);
  });

  it('still reports a 404 that carries no session, so a real expiry is not hidden', () => {
    expect(isCurrentPreviewRequest('/api/preview/session/c728aa946f35b8f6', sid)).toBe(true);
    expect(isCurrentPreviewRequest('', sid)).toBe(true);
    expect(isCurrentPreviewRequest('/api/other', null)).toBe(true);
  });
});
