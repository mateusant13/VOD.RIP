import { apiGet, apiPost } from '../hooks/useApiClient';

export interface AutoInstallExtensionStatus {
  ok: boolean;
  installed: boolean;
  extension_id: string;
}

export interface AutoInstallStatus {
  state: 'idle' | 'running' | 'done' | 'error';
  installed: boolean;
  extensions?: Record<string, AutoInstallExtensionStatus>;
  error: string | null;
}

export interface AutoInstallResult {
  ok: boolean;
  started?: boolean;
  alreadyInstalled?: boolean;
  error?: string;
}

export interface BridgeStatusWithInstall {
  paired: boolean;
  auto_install?: AutoInstallStatus;
}

const INSTALL_CHECK_DELAY_MS = 1000;
// The installer is a browser-driving subprocess with a 180 s timeout of its own
// (backend/routers/cookie_bridge.py:906). A three-check window (~3 s) answered
// "started" for essentially every real install, so the caller never learned the
// outcome. The loop is bounded by the SAME budget the backend gives the
// subprocess, and by elapsed time rather than a check count.
const INSTALL_SETTLE_BUDGET_MS = 180_000;

export type CookieExtensionInstallState = 'installed' | 'not_installed' | 'unknown';

/**
 * Install state from what the backend actually knows, never from a timer.
 *
 * `paired` is the extension's own token push (a handshake). `auto_install.installed`
 * is the verified installer fact (marker/CDP). A finished or failed driver run
 * is positive evidence of "not installed". Anything else — including a driver
 * still running — is honestly "unknown", not "no cookies yet".
 */
export function detectCookieExtensionInstallState(
  status: BridgeStatusWithInstall,
): CookieExtensionInstallState {
  if (status.paired || status.auto_install?.installed) return 'installed';
  const state = status.auto_install?.state;
  if (state === 'done' || state === 'error') return 'not_installed';
  return 'unknown';
}

/** Silent cookie-extension install — UIA driver, no visible chrome:// flow. */
export async function runSilentCookieExtensionInstall(): Promise<{
  ok: boolean;
  started?: boolean;
  alreadyInstalled?: boolean;
  error?: string;
}> {
  const res = await apiPost<AutoInstallResult>('/api/session/cookies/auto-install', {
    include_kick_overlay: true,
  });
  if (!res.ok) {
    return { ok: false, error: res.error ?? 'install failed' };
  }
  if (res.alreadyInstalled) {
    return { ok: true, alreadyInstalled: true };
  }

  let last: BridgeStatusWithInstall | null = null;
  const deadline = Date.now() + INSTALL_SETTLE_BUDGET_MS;
  for (;;) {
    try {
      last = await apiGet<BridgeStatusWithInstall>('/api/session/cookies/status');
    } catch {
      /* keep the last known state */
    }
    const state = last?.auto_install?.state;
    if (!state || state !== 'running') break;
    if (Date.now() + INSTALL_CHECK_DELAY_MS > deadline) break;
    // executor form — tsconfig lib predates ES2024 Promise.withResolvers
    await new Promise((r) => setTimeout(r, INSTALL_CHECK_DELAY_MS));
  }

  const st = last?.auto_install;
  if (st && (st.state === 'done' || st.installed)) {
    return { ok: true };
  }
  if (st?.state === 'error') {
    return { ok: false, error: st.error ?? 'install failed' };
  }
  // The driver may still be running after the bounded checks. That is not a
  // failure: the detector will report "unknown" until a real signal arrives.
  return { ok: true, started: true };
}
