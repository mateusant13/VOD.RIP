/** Download folder layout: one app root, then typed subfolders.

 * Owner order 2026-11-23: everything this app writes lives under ONE folder
 * inside the storage root the user picked — `<root>/vodrip-downloads/` — and
 * the clip-ish kinds share a single `Clips` folder ("as subpastas clip e cuts
 * parece a mesma coisa pra mim, entao faz merge. twitch clips tambem").
 * The backend's `utils.download_kind_dir` is the authority; this module only
 * draws the same tree in the settings preview.
 */

export type DownloadLayout = 'flat' | 'typed';

/** The single folder the app owns inside the user's storage root. */
export const DOWNLOADS_ROOT_NAME = 'vodrip-downloads';

export const DOWNLOAD_SUBDIRS = {
  vods: 'VODs',
  clips: 'Clips',
  live: 'Live',
  audio: 'Audio',
  chat: 'Chat',
} as const;

export function previewDownloadTree(root: string, layout: DownloadLayout): string[] {
  const base = (root || 'Downloads').replace(/[\\/]+$/, '');
  const sep = base.includes('\\') ? '\\' : '/';
  const appRoot = [...[base], ...DOWNLOADS_ROOT_NAME.split('/')].join(sep);
  const join = (...parts: string[]) => [appRoot, ...parts].join(sep);
  if (layout === 'flat') {
    return [
      join('full-vod.mp4'),
      join('full-vod.txt'),
      join('trim-cut.mp4'),
      join('clip.mp4'),
      join('twitch-clip.mp4'),
      join('live-stream.mp4'),
      join('audio.mp3'),
      join('vod.chat.txt'),
    ];
  }
  return [
    join(DOWNLOAD_SUBDIRS.vods, 'full-vod.mp4'),
    join(DOWNLOAD_SUBDIRS.vods, 'full-vod.txt'),
    join(DOWNLOAD_SUBDIRS.clips, 'trim-cut.mp4'),
    join(DOWNLOAD_SUBDIRS.clips, 'clip.mp4'),
    join(DOWNLOAD_SUBDIRS.clips, 'twitch-clip.mp4'),
    join(DOWNLOAD_SUBDIRS.live, 'live-stream.mp4'),
    join(DOWNLOAD_SUBDIRS.audio, 'audio.mp3'),
    join(DOWNLOAD_SUBDIRS.chat, 'vod.chat.txt'),
  ];
}
