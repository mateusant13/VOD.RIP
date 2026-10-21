import { useEffect, useRef } from 'react';

export type DownloadSseEvent = { type: string; data: unknown };

export type DownloadStreamRow = {
  download_id: string;
  status: string;
  progress: number;
  error: string | null;
};

export function applyDownloadSseEvent<T extends DownloadStreamRow>(
  dl: T,
  event: DownloadSseEvent,
): T {
  switch (event.type) {
    case 'progress': {
      const pct = Number(event.data);
      if (!Number.isFinite(pct)) return dl;
      return {
        ...dl,
        progress: pct,
        status:
          dl.status === 'Paused'
            ? dl.status
            : pct > 0
              ? `Downloading ${pct}%`
              : dl.status,
      };
    }
    case 'status':
      return { ...dl, status: String(event.data) };
    case 'complete':
      return { ...dl, progress: 100, status: 'Completed' };
    case 'error':
      return { ...dl, error: String(event.data), status: 'Error' };
    default:
      return dl;
  }
}

/** Live download progress via SSE (replaces 1 Hz polling). */
export function useDownloadStreams(
  activeIds: string[],
  onEvent: (id: string, event: DownloadSseEvent) => void,
  onTerminal: (id: string) => void,
) {
  const sourcesRef = useRef<Map<string, EventSource>>(new Map());
  const onEventRef = useRef(onEvent);
  const onTerminalRef = useRef(onTerminal);
  onEventRef.current = onEvent;
  onTerminalRef.current = onTerminal;

  const idsKey = JSON.stringify(activeIds.slice().sort());

  useEffect(() => {
    const wanted = new Set<string>(JSON.parse(idsKey) as string[]);
    const sources = sourcesRef.current;
    const reconnectTimers = new Set<number>();
    let active = true;

    const isCurrent = (id: string, es: EventSource) =>
      active && wanted.has(id) && sources.get(id) === es;

    for (const [id, es] of [...sources.entries()]) {
      if (!wanted.has(id)) {
        es.close();
        sources.delete(id);
      }
    }

    const connect = (id: string) => {
      if (!active || !wanted.has(id)) return;
      if (sources.has(id)) return;
      const es = new EventSource(`/api/download/${encodeURIComponent(id)}/stream`);
      es.onmessage = (msg) => {
        if (!isCurrent(id, es)) return;
        let event: DownloadSseEvent;
        try {
          event = JSON.parse(msg.data) as DownloadSseEvent;
        } catch (error) {
          /* malformed SSE payload */
          console.error('Invalid download SSE payload', error);
          return;
        }

        const terminal = event.type === 'complete' || event.type === 'error';
        if (terminal) {
          es.close();
          if (sources.get(id) === es) sources.delete(id);
        }

        try {
          onEventRef.current(id, event);
        } catch (error) {
          console.error('Download SSE event callback failed', error);
        }

        if (terminal) {
          try {
            onTerminalRef.current(id);
          } catch (error) {
            console.error('Download SSE terminal callback failed', error);
          }
        }
      };
      es.onerror = () => {
        if (!isCurrent(id, es)) return;
        es.close();
        if (sources.get(id) === es) sources.delete(id);
        const timer = window.setTimeout(() => {
          reconnectTimers.delete(timer);
          if (active && wanted.has(id) && !sources.has(id)) connect(id);
        }, 2000);
        reconnectTimers.add(timer);
      };
      sources.set(id, es);
    };

    for (const id of wanted) {
      connect(id);
    }

    return () => {
      active = false;
      for (const timer of reconnectTimers) window.clearTimeout(timer);
      reconnectTimers.clear();
      for (const es of sources.values()) es.close();
      sources.clear();
    };
  }, [idsKey]);
}
