import { useEffect, useRef, useState } from 'react';
import type Hls from 'hls.js';

type Props = {
  sessionId: string | null;
  archiveUrlFor: ((sessionId: string) => string) | null;
  recordingUrlFor: ((sessionId: string) => string) | null;
  onClose: () => void;
  t: (key: string) => string;
};

/** Owns only the replay media element. The live session and player stay attached. */
export default function LiveReplayPane({ sessionId, archiveUrlFor, recordingUrlFor, onClose, t }: Props) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const [snapshot, setSnapshot] = useState<{ url: string; archive: boolean } | null>(null);
  const [failed, setFailed] = useState(false);
  const resumeAt = useRef(0);

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !snapshot) return;
    let cancelled = false;
    let hls: Hls | undefined;
    const restore = () => {
      if (Number.isFinite(video.duration)) {
        video.currentTime = Math.min(resumeAt.current, Math.max(0, video.duration - 0.25));
      }
    };
    const fail = () => setFailed(true);
    video.addEventListener('loadedmetadata', restore);
    video.addEventListener('error', fail);
    if (video.canPlayType('application/vnd.apple.mpegurl')) {
      video.src = snapshot.url;
    } else {
      void import('hls.js').then(({ default: Player }) => {
        if (cancelled) return;
        if (!Player.isSupported()) {
          fail();
          return;
        }
        hls = new Player({ maxBufferLength: 12, maxMaxBufferLength: 24, backBufferLength: 12, capLevelToPlayerSize: true });
        hls.on(Player.Events.ERROR, (_, data) => {
          if (data.fatal) fail();
        });
        hls.loadSource(snapshot.url);
        hls.attachMedia(video);
      }).catch(() => {
        if (!cancelled) fail();
      });
    }
    return () => {
      cancelled = true;
      hls?.destroy();
      video.removeEventListener('loadedmetadata', restore);
      video.removeEventListener('error', fail);
      video.removeAttribute('src');
      video.load();
    };
  }, [snapshot]);

  const initialUrlFor = archiveUrlFor ?? recordingUrlFor;
  useEffect(() => {
    if (snapshot || !sessionId || !initialUrlFor) return;
    setSnapshot({ url: initialUrlFor(sessionId), archive: archiveUrlFor != null });
  }, [snapshot, sessionId, initialUrlFor, archiveUrlFor]);

  const loadReplay = (archive: boolean) => {
    const urlFor = archive ? archiveUrlFor : recordingUrlFor;
    if (!sessionId || !urlFor) return;
    resumeAt.current = snapshot?.archive === archive ? videoRef.current?.currentTime ?? 0 : 0;
    setFailed(false);
    setSnapshot({ url: urlFor(sessionId), archive });
  };

  return (
    <section aria-label={t('Live replay')} className="flex max-h-[45%] shrink-0 flex-col bg-zinc-950 border-b border-zinc-700">
      <div className="flex flex-wrap items-center gap-2 px-2 py-1 text-xs text-zinc-300">
        <span>{t(snapshot ? snapshot.archive ? 'Platform VOD' : 'Session recording' : 'Live replay')}</span>
        {snapshot ? (
          <button type="button" onClick={() => loadReplay(snapshot.archive)} className="underline">
            {t('Refresh replay')}
          </button>
        ) : <span role="status">{t('Waiting for replay')}</span>}
        {snapshot?.archive === false && archiveUrlFor && (
          <button type="button" onClick={() => loadReplay(true)} className="underline">
            {t('Open platform VOD')}
          </button>
        )}
        {snapshot?.archive === true && recordingUrlFor && (
          <button type="button" onClick={() => loadReplay(false)} className="underline">
            {t('Open session recording')}
          </button>
        )}
        {failed && <span role="status">{t('Replay unavailable')}</span>}
        <button type="button" onClick={onClose} className="ml-auto underline">{t('Close replay')}</button>
      </div>
      {snapshot && (
        <video
          ref={videoRef}
          aria-label={t('Live replay')}
          controls
          controlsList="nofullscreen"
          muted
          playsInline
          preload="metadata"
          className="block min-h-0 h-[clamp(72px,20vh,180px)] w-full bg-black"
        />
      )}
    </section>
  );
}
