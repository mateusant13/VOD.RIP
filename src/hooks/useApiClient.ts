/**
 * Shared API client — extracted from App.tsx, now reusable by ChannelExplorePopup.tsx
 * and any future component that needs backend access.
 *
 * App.tsx and ChannelExplorePopup.tsx had separate apiPost/apiGet/apiDelete
 * with different retry/timeout behaviour. One client, imported everywhere.
 */

// A request failure on the session stage is recorded in the diagnostic trace:
// "sem resposta do servidor" had no status, no path and no attempt number
// anywhere the owner or I could read (measured 2026-11-12).
import { noteDiag } from '../previewDiag';

const API_BASE = '';
const API_TIMEOUT_MS = 60_000;
const API_RETRY_ATTEMPTS = 2;
// Short backoff: two retries sleep 0.4s + 0.8s (was 0.9s + 1.8s) — transient
// failures no longer add ~2.4s of dead wait to a preview open.
const API_RETRY_BACKOFF_MS = 400;

const IS_DEV_UI = import.meta.env.DEV;
const TIMEOUT_HINT = IS_DEV_UI
  ? 'The backend is taking too long. Please wait a moment and try again.'
  : 'The app is taking too long. Please wait a moment and try again.';
const BACKEND_HINT = IS_DEV_UI
  ? 'Backend not running. Start the app with: npm run dev  (API on http://localhost:7897 + UI on :5173).'
  : 'API not reachable. Quit VOD.RIP from the tray and reopen the app.';

function formatApiDetail(detail: unknown): string {
  if (detail == null) return '';
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (item && typeof item === 'object' && 'msg' in item) {
          return String((item as { msg?: string }).msg ?? item);
        }
        return String(item);
      })
      .filter(Boolean)
      .join('; ');
  }
  if (typeof detail === 'object') return JSON.stringify(detail);
  return String(detail);
}

function apiErrorMessage(res: Response, fallback: string, path?: string): string {
  const p = path ?? '';
  // Preview extract failures are 500 with a real message — not a dead backend.
  if ((res.status === 500 || res.status === 503) && p.includes('/api/preview/')) {
    return fallback || 'Preview failed — try again.';
  }
  if (res.status === 500 || res.status === 502 || res.status === 503) {
    // A 5xx the BACKEND produced is a server error, not a dead server: surface
    // its own detail. Telling the owner to restart `npm run dev` because a
    // route raised is the same class of lie as the boot-window one below.
    //
    // Only a 5xx whose body is NOT JSON can be the dev proxy's own error page
    // (vite answers `500 text/plain` when the upstream is not listening), and
    // THAT is what the hint describes.
    const fromBackend = (res.headers.get('content-type') || '').includes('application/json');
    if (fromBackend) return fallback || `HTTP ${res.status}`;
    return IS_DEV_UI
      ? 'Backend not running. Start the app with: npm run dev  (API on http://localhost:7897 + UI on :5173).'
      : 'API not reachable. Quit VOD.RIP from the tray and reopen the app.';
  }
  if (res.status === 404) {
    const p = path ?? '';
    const fb = String(fallback).toLowerCase();
    if (p.includes('/api/channel/clips') || fb === 'not found') {
      return IS_DEV_UI
        ? 'Clips API not on server — restart with npm run dev'
        : 'Clips API unavailable — quit VOD.RIP from the tray and reopen the app';
    }
  }
  if (res.status === 405) {
    return IS_DEV_UI
      ? 'API method not supported — restart with npm run dev'
      : 'API method not supported — reopen VOD.RIP';
  }
  return fallback;
}

/** HTTP failure from apiGet/apiPost/apiDelete: the honest apiErrorMessage text
 *  plus the status code, so callers can tell a terminal 404/410 (resource
 *  gone) from a transient blip. Network/timeout throws stay plain Error. */
export class ApiError extends Error {
  readonly status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  let lastErr: unknown;
  // Retry network failures and our own timeout, but never retry a caller's
  // intentional cancellation. AbortSignal.timeout() throws a distinct
  // TimeoutError, and AbortSignal.any() lets us honour a caller-supplied
  // signal without losing that distinction.
  for (let i = 0; i <= API_RETRY_ATTEMPTS; i++) {
    const startedAt = performance.now();
    const timeoutSignal = AbortSignal.timeout(API_TIMEOUT_MS);
    const signal = init?.signal
      ? AbortSignal.any([init.signal, timeoutSignal])
      : timeoutSignal;
    try {
      const res = await fetch(`${API_BASE}${path}`, { ...init, signal });
      // The session stage is where "sem resposta do servidor" comes from, and
      // its status was never recorded anywhere on the client: measured
      // 2026-11-12, a click that failed at 60 003 ms left no status, no path.
      if (!res.ok) {
        noteDiag('http', `${res.status} ${path.slice(0, 90)}`);
      }
      return res;
    } catch (err: unknown) {
      lastErr = err;
      const name = err instanceof DOMException ? err.name : 'network';
      noteDiag(
        'fetch_fail',
        `${name} after ${Math.round(performance.now() - startedAt)}ms try=${i} ${path.slice(0, 90)}`,
      );
      // Caller-initiated aborts are not retries; surface them immediately.
      if (err instanceof DOMException && err.name === 'AbortError') {
        throw err;
      }
      if (i >= API_RETRY_ATTEMPTS) break;
      await new Promise((resolve) =>
        window.setTimeout(resolve, API_RETRY_BACKOFF_MS * (i + 1))
      );
    }
  }
  const isTimeout =
    lastErr instanceof DOMException && (lastErr as DOMException).name === 'TimeoutError';
  throw new Error(isTimeout ? TIMEOUT_HINT : BACKEND_HINT);
}

export async function apiGet<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await apiFetch(path, init);
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    const detail = formatApiDetail(err.detail) || `HTTP ${res.status}`;
    throw new ApiError(apiErrorMessage(res, detail, path), res.status);
  }
  // A 2xx with a non-JSON body (dead proxy / stale dir serving HTML) must not
  // leak a raw SyntaxError into the 13 surfaced caller catches.
  return res.json().catch(() => {
    throw new ApiError('Invalid JSON response from backend — check it is running and not proxied', res.status);
  });
}

/** Read a batched NDJSON response, invoking `onItem` per line as it arrives.
 *  A JSON body is delivered as one item — the same shape the non-streaming
 *  search route answers, so a proxy that buffers still yields a full page. */
export async function apiStreamNdjson<T>(
  path: string,
  onItem: (item: T) => void,
  init?: RequestInit,
): Promise<void> {
  const res = await apiFetch(path, {
    ...init,
    headers: { Accept: 'application/x-ndjson', ...init?.headers },
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    const detail = formatApiDetail(err.detail) || `HTTP ${res.status}`;
    throw new ApiError(apiErrorMessage(res, detail, path), res.status);
  }
  // Check the content type BEFORE touching res.body: getReader() locks the
  // stream, and a locked body can no longer be consumed by res.json().
  if (!(res.headers.get('content-type') || '').includes('ndjson')) {
    onItem(await res.json() as T);
    return;
  }
  const reader = res.body?.getReader();
  if (!reader) {
    onItem(await res.json() as T);
    return;
  }
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let nl = buffer.indexOf('\n');
      while (nl >= 0) {
        const line = buffer.slice(0, nl).trim();
        buffer = buffer.slice(nl + 1);
        if (line) onItem(JSON.parse(line) as T);
        nl = buffer.indexOf('\n');
      }
    }
    if (buffer.trim()) onItem(JSON.parse(buffer) as T);
  } finally {
    reader.releaseLock();
  }
}

/**
 * One in-flight GET per path, shared by every caller.
 *
 * Measured 2026-11-01 on a cold boot of the built UI: `/api/settings` left the
 * browser TWICE (+2.2 s and +4.1 s) because the channel hydration and the
 * download-folder check each ask for it, and the payload is 3.25 MB — 6.5 MB of
 * JSON parsed on the main thread while the start view is trying to paint.
 * Concurrent callers now share the transfer; the entry is dropped the moment it
 * settles, so a later caller still gets fresh data.
 */
const sharedGets = new Map<string, Promise<unknown>>();

export function apiGetShared<T>(path: string, init?: RequestInit): Promise<T> {
  const inFlight = sharedGets.get(path);
  if (inFlight) return inFlight as Promise<T>;
  const started = apiGet<T>(path, init).finally(() => {
    sharedGets.delete(path);
  });
  sharedGets.set(path, started);
  return started;
}

export async function apiPost<T>(path: string, body: unknown, init?: RequestInit): Promise<T> {
  const res = await apiFetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    ...init,
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    const detail = formatApiDetail(err.detail) || `HTTP ${res.status}`;
    throw new ApiError(apiErrorMessage(res, detail, path), res.status);
  }
  return res.json().catch(() => {
    throw new ApiError('Invalid JSON response from backend — check it is running and not proxied', res.status);
  });
}

export async function apiPut<T>(path: string, body: unknown, init?: RequestInit): Promise<T> {
  const res = await apiFetch(path, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    ...init,
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    const detail = formatApiDetail(err.detail) || `HTTP ${res.status}`;
    throw new ApiError(apiErrorMessage(res, detail, path), res.status);
  }
  return res.json().catch(() => {
    throw new ApiError('Invalid JSON response from backend — check it is running and not proxied', res.status);
  });
}

export async function apiDelete<T = void>(path: string, body?: unknown, init?: RequestInit): Promise<T> {
  const res = await apiFetch(path, {
    method: 'DELETE',
    headers: body !== undefined ? { 'Content-Type': 'application/json' } : undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
    ...init,
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    const detail = formatApiDetail(err.detail) || `HTTP ${res.status}`;
    throw new ApiError(apiErrorMessage(res, detail), res.status);
  }
  return body !== undefined
    ? (res.json() as Promise<T>).catch(() => {
        throw new ApiError('Invalid JSON response from backend — check it is running and not proxied', res.status);
      })
    : (undefined as T);
}
