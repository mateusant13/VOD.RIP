/**
 * "Pop up": keep the preview playing in a floating window while the rest of
 * the app is used (owner order 2026-11-24 — the square-with-arrow drawn in the
 * popup toolbar).
 *
 * Chromium 116+ exposes the Document Picture-in-Picture API, which moves the
 * SAME `<video>` element into a separate always-on-top window. Moving the
 * element (rather than copying its `src`) is what keeps this cheap: the HLS
 * attachment, the decoded buffer and the audio graph all belong to the element,
 * so playback never restarts. The element is put back in its original slot
 * when the window closes.
 *
 * Anything without that API falls back to the native single-button PiP.
 * Returns false when neither is available, so the host can say so instead of
 * leaving a dead control.
 */

type PipDocumentPictureInPicture = {
  requestWindow: (opts: { width: number; height: number; disallowReturnToOpener?: boolean }) => Promise<Window>;
  window: Window | null;
};

function docPip(): PipDocumentPictureInPicture | null {
  const g = globalThis as unknown as { documentPictureInPicture?: PipDocumentPictureInPicture };
  return g.documentPictureInPicture ?? null;
}

export function previewPopoutSupported(): boolean {
  return Boolean(docPip() || typeof HTMLVideoElement !== 'undefined');
}

/** Move `video` into a floating window; resolves true when it is showing there. */
export async function openPreviewPopout(video: HTMLVideoElement, title: string): Promise<boolean> {
  const api = docPip();
  if (api) {
    try {
      const rect = video.getBoundingClientRect();
      const width = Math.round(Math.max(420, Math.min(1280, rect.width || 960)));
      const height = Math.round(Math.max(236, Math.min(720, (rect.height || width * 0.5625))));
      const win = await api.requestWindow({ width, height });
      const doc = win.document;
      // Same look as the app: without the sheet the window paints unstyled and
      // the controls inherit the browser's default 16 px serif.
      for (const node of Array.from(document.querySelectorAll('link[rel="stylesheet"], style'))) {
        doc.head.appendChild(node.cloneNode(true));
      }
      doc.title = title || 'VOD.RIP';
      const host = doc.createElement('div');
      host.style.cssText = 'margin:0;background:#000;width:100vw;height:100vh;display:flex;align-items:center;justify-content:center;overflow:hidden';
      const parent = video.parentElement;
      const slot = doc.createElement('div');
      slot.style.cssText = 'width:100%;height:100%;display:flex;align-items:center;justify-content:center';
      video.removeAttribute('style');
      video.style.cssText = 'width:100%;height:100%;object-fit:contain;background:#000';
      const hadControls = video.controls;
      video.controls = true;
      slot.appendChild(video);
      host.appendChild(slot);
      doc.body.style.cssText = 'margin:0;background:#000';
      doc.body.appendChild(host);
      const restore = () => {
        video.controls = hadControls;
        video.removeAttribute('style');
        if (parent) parent.appendChild(video);
      };
      win.addEventListener('pagehide', restore, { once: true });
      win.addEventListener('unload', restore, { once: true });
      return true;
    } catch {
      // user gesture lost / already open — fall through to native PiP
    }
  }
  try {
    const pip = (video as HTMLVideoElement & { requestPictureInPicture?: () => Promise<unknown> }).requestPictureInPicture;
    if (typeof pip === 'function') {
      await pip.call(video);
      return true;
    }
  } catch {
    /* not supported or refused */
  }
  return false;
}
