import { describe, expect, it } from 'vitest';
import { DOWNLOADS_ROOT_NAME, previewDownloadTree } from './downloadLayout';

/**
 * Owner order 2026-11-23: ONE app folder inside the chosen storage root, then
 * the kind subfolders, and Clips/Cuts/Twitch clips are the same folder.
 */
describe('previewDownloadTree', () => {
  it('puts the app folder under the chosen root and keeps flat files inside it', () => {
    const rows = previewDownloadTree('D:\\Videos', 'flat');
    const appRoot = `D:\\Videos\\${DOWNLOADS_ROOT_NAME}\\`;
    expect(rows.every((p) => p.startsWith(appRoot))).toBe(true);
    expect(rows.some((p) => p.includes('\\VODs\\'))).toBe(false);
  });

  it('typed layout nests kinds under the single app folder, one clips folder', () => {
    const rows = previewDownloadTree('D:/Videos', 'typed');
    const appRoot = `D:/Videos/${DOWNLOADS_ROOT_NAME}/`;
    expect(rows).toContain(`${appRoot}VODs/full-vod.mp4`);
    expect(rows).toContain(`${appRoot}Clips/trim-cut.mp4`);
    expect(rows).toContain(`${appRoot}Clips/clip.mp4`);
    expect(rows).toContain(`${appRoot}Clips/twitch-clip.mp4`);
    expect(rows.some((p) => p.includes('/Cuts/'))).toBe(false);
    expect(rows.some((p) => p.includes('/Twitch clips/'))).toBe(false);
  });
});
