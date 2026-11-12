// Server-side settings + app-update lifecycle for the Settings tab.
//
// Cut out of App.tsx (state-owner cut, report.md #8). It owns only the
// "what did the backend say, and how do we write it back" side: the initial
// `/api/settings` load (idle-deferred, one retry), the save round-trip, and the
// version/update probe. The VIEW state it feeds (settings values, channel
// filters, panel widths, saved channels) stays with the caller and is passed in
// both as the live values a save echoes back and as the setters the load seeds.
import { useCallback, useEffect, useRef, useState, type Dispatch, type MutableRefObject, type SetStateAction } from 'react';
import { detectSystemLanguage, langFamily, setLanguage, useI18n, type Lang } from '../i18n';
import { apiGet, apiGetShared, apiPost } from './useApiClient';
import { channelFilterFromSettings } from '../applyPersistedChannelFilter';
import type { ChannelContentFilter } from '../channelContentFilter';
import { normalizeSavedChannel } from '../channelUtils';
import type { AppSettings, PanelSize, PersistedPanelLayout, SavedChannel, Tab, UpdateInfo } from '../types';

export interface UseSettingsSyncOptions {
  /** The Settings tab's live form state — owned by the caller, echoed by save. */
  settings: AppSettings;
  setSettings: Dispatch<SetStateAction<AppSettings>>;
  /** Channel-browse filters the load seeds and the save writes back. */
  kickEnabled: boolean;
  twitchEnabled: boolean;
  youtubeEnabled: boolean;
  channelContentFilter: ChannelContentFilter;
  setKickEnabled: (value: boolean) => void;
  setTwitchEnabled: (value: boolean) => void;
  setYoutubeEnabled: (value: boolean) => void;
  setChannelContentFilter: (value: ChannelContentFilter) => void;
  /** Panel boxes persisted inside `panel_layout`. */
  previewPanelWidth: number;
  urlAsidePanelSize: PanelSize;
  mainPanelSize: PanelSize;
  savedChannels: SavedChannel[];
  /** Restores `panel_layout` from the server payload. */
  restorePanelLayout: (layout: PersistedPanelLayout) => void;
  /** Reconciles the server's indexed channels with localStorage (runs once). */
  hydrateSavedChannelsOnce: (apiChannels?: SavedChannel[] | null) => void;
  /** Gates that open only after the first hydration/persist pass. */
  channelUiPersistReadyRef: MutableRefObject<boolean>;
  panelLayoutPersistReadyRef: MutableRefObject<boolean>;
  /** Changing to 'settings' refreshes the update probe. */
  activeTab: Tab;
  setError: (message: string | null) => void;
}

export interface SettingsSync {
  settingsSaved: boolean;
  appVersion: string | null;
  updateInfo: UpdateInfo | null;
  updateChecking: boolean;
  updateApplying: boolean;
  updateMessage: string | null;
  handleCheckUpdate: () => Promise<void>;
  handleApplyUpdate: () => Promise<void>;
  handleSaveSettings: () => Promise<void>;
}

export function useSettingsSync({
  settings,
  setSettings,
  kickEnabled,
  twitchEnabled,
  youtubeEnabled,
  channelContentFilter,
  setKickEnabled,
  setTwitchEnabled,
  setYoutubeEnabled,
  setChannelContentFilter,
  previewPanelWidth,
  urlAsidePanelSize,
  mainPanelSize,
  savedChannels,
  restorePanelLayout,
  hydrateSavedChannelsOnce,
  channelUiPersistReadyRef,
  panelLayoutPersistReadyRef,
  activeTab,
  setError,
}: UseSettingsSyncOptions): SettingsSync {
  const { t } = useI18n();
  const [settingsSaved, setSettingsSaved] = useState(false);
  const [appVersion, setAppVersion] = useState<string | null>(null);
  const [updateInfo, setUpdateInfo] = useState<UpdateInfo | null>(null);
  const [updateChecking, setUpdateChecking] = useState(false);
  const [updateApplying, setUpdateApplying] = useState(false);
  const [updateMessage, setUpdateMessage] = useState<string | null>(null);
  /** One-shot guard so a failed initial /api/settings schedules exactly one retry. */
  const settingsRetryScheduledRef = useRef(false);

  const loadSettings = useCallback(async () => {
    try {
      const s = await apiGetShared<AppSettings>('/api/settings');
      setSettings(s);
      if (typeof s.channel_kick_enabled === 'boolean') {
        setKickEnabled(s.channel_kick_enabled);
      }
      if (typeof s.channel_twitch_enabled === 'boolean') {
        setTwitchEnabled(s.channel_twitch_enabled);
      }
      if (typeof s.channel_youtube_enabled === 'boolean') {
        setYoutubeEnabled(s.channel_youtube_enabled);
      }
      // Must accept EVERY ChannelContentFilter value, including `shorts`. This
      // used to enumerate clips|vods|streams inline, so a persisted `shorts`
      // was dropped here and the UI silently fell back to `vods` on reload —
      // the filter set fine and then reverted with no visible cause.
      // Extracted so this path is testable: it used to be an inline
      // `isChannelContentFilter(...)` guard buried in this effect, so no test
      // could reach the reload behaviour it exists to protect.
      const persisted = channelFilterFromSettings(s);
      if (persisted) setChannelContentFilter(persisted);
      // ── i18n: honor a saved UI language; on first run (no saved value)
      // seed it from the system language and persist, and seed the caption
      // language (asr_language) from the same family ONLY while it is still
      // the default 'auto' — an explicit user choice is never overridden. ──
      const savedLang = s.ui_language as Lang | '' | undefined;
      if (savedLang === 'en' || savedLang === 'pt-BR' || savedLang === 'es') {
        setLanguage(savedLang);
      } else {
        const detected = detectSystemLanguage();
        setLanguage(detected);
        const seed: Partial<AppSettings> = { ui_language: detected };
        if (!s.asr_language || s.asr_language === 'auto') {
          seed.asr_language = langFamily(detected);
        }
        setSettings((prev) => ({ ...prev, ...seed }));
        void apiPost('/api/settings', seed).catch(() => {});
      }
      hydrateSavedChannelsOnce(
        Array.isArray(s.saved_channels)
          ? s.saved_channels.map((ch) => normalizeSavedChannel(ch as SavedChannel))
          : null,
      );
      if (s.panel_layout) {
        const pl = s.panel_layout as PersistedPanelLayout;
        if (pl.previewPanelWidth && pl.urlAside && pl.main) {
          restorePanelLayout(pl);
        }
      }
    } catch (err: unknown) {
      console.warn('[settings] initial load failed', err);
      if (!settingsRetryScheduledRef.current) {
        // The backend may still be booting when the UI mounts — retry once
        // shortly instead of silently stranding the app on stale settings.
        settingsRetryScheduledRef.current = true;
        window.setTimeout(() => { void loadSettings(); }, 2500);
      } else {
        hydrateSavedChannelsOnce(null);
      }
    } finally {
      channelUiPersistReadyRef.current = true;
      panelLayoutPersistReadyRef.current = true;
    }
  }, [
    setSettings,
    setKickEnabled,
    setTwitchEnabled,
    setYoutubeEnabled,
    setChannelContentFilter,
    hydrateSavedChannelsOnce,
    restorePanelLayout,
    channelUiPersistReadyRef,
    panelLayoutPersistReadyRef,
  ]);

  useEffect(() => {
    // THE 3.3 MB PARSE MUST NOT BLOCK THE FIRST PAINT.
    //
    // `/api/settings` is 3 385 559 bytes on this box (measured 2026-10-27 17:4x:
    // 3 518 KB of it is `saved_channels` carrying each channel's clip/VOD catalog),
    // and `res.json()` parses that on the main thread. The live strip does not read
    // a byte of it — it paints from `/api/channels/live-status` alone, by design —
    // yet it was being held behind the parse: the falsifier's startup arm reported
    // `strip at 1 205 ms` while its own page-side stamp put the strip's render in
    // the 200-300 ms range on an idle API, and the arm's resource marks put
    // `settings` at 270→746 ms in the same window (TC-20261027 §33.2).
    //
    // So the initial load waits for the browser to be idle instead of racing the
    // first paint. Nothing on the start view consumes settings synchronously, and
    // every consumer already renders after the fetch resolves — this only moves the
    // work off the paint the owner actually sees.
    // THE PLAYER MODULE IS ON THE CLICK PATH; THE START VIEW MUST WARM IT TOO.
    //
    // `LivePlayerPopup` starts `import('hls.js')` when it opens, and the Channels
    // grid preloads the ~900 KB chunk while its tab renders — so a click from the
    // GRID resolves from the module cache, but a click on a start-view tile paid
    // the chunk inside its own budget. Measured 2026-10-30 with the falsifier's
    // per-arm FRESH browser context (i.e. what a boot looks like): the same build
    // produced 1 308-1 934 ms in a reused context (tmp/probe_chain.mjs) and
    // 3 026-4 572 ms in a fresh one, and the difference is the chunk.
    //
    // Queued BEFORE the settings load on purpose: 900 KB of player is on the
    // owner's click, 3.2 MB of settings is not on any path they wait for.
    const idle = (
      globalThis as {
        requestIdleCallback?: (cb: () => void, o?: { timeout: number }) => number;
      }
    ).requestIdleCallback;
    if (typeof idle === 'function') {
      idle(() => { void import('hls.js').catch(() => {}); }, { timeout: 600 });
      idle(() => { void loadSettings(); }, { timeout: 1200 });
    } else {
      window.setTimeout(() => { void import('hls.js').catch(() => {}); }, 0);
      window.setTimeout(() => { void loadSettings(); }, 0);
    }
  }, [loadSettings]);

  const loadUpdateStatus = useCallback(async (force = false) => {
    try {
      const [ver, check] = await Promise.all([
        apiGet<{ version: string }>('/api/app/version'),
        apiGet<{ current: string; update: UpdateInfo | null }>(
          `/api/update/check${force ? '?force=true' : ''}`,
        ),
      ]);
      setAppVersion(ver.version);
      setUpdateInfo(check.update);
      if (!check.update && force) {
        setUpdateMessage(t("You're on the latest version (v{version}).", { version: ver.version }));
      }
    } catch {
      /* packaged-only endpoints may be unavailable in dev */
    }
  }, [t]);

  useEffect(() => {
    if (activeTab === 'settings') void loadUpdateStatus();
  }, [activeTab, loadUpdateStatus]);

  const handleCheckUpdate = useCallback(async () => {
    setUpdateChecking(true);
    setUpdateMessage(null);
    try {
      await loadUpdateStatus(true);
    } catch (err: any) {
      setUpdateMessage(err.message || t('Update check failed'));
    } finally {
      setUpdateChecking(false);
    }
  }, [loadUpdateStatus, t]);

  const handleApplyUpdate = useCallback(async () => {
    if (!updateInfo) return;
    const isSetup = (updateInfo.asset_name || '').toLowerCase().includes('setup');
    const prompt = isSetup
      ? t('Install VOD.RIP v{version}? The installer will open and this app will close.', { version: updateInfo.version })
      : t('Download VOD.RIP v{version}? The verified zip will open in Explorer — extract it over your install folder, or use Setup.exe from GitHub.', { version: updateInfo.version });
    if (!window.confirm(prompt)) return;
    setUpdateApplying(true);
    setUpdateMessage(null);
    try {
      const res = await apiPost<{ ok: boolean; message?: string }>('/api/update/apply', {});
      setUpdateMessage(res.message || t('Update started'));
      if (!isSetup) setUpdateApplying(false);
    } catch (err: any) {
      setUpdateMessage(err.message || t('Update failed'));
      setUpdateApplying(false);
    }
  }, [updateInfo, t]);

  const handleSaveSettings = useCallback(async () => {
    if (!settings) return;
    try {
      // The plugin map belongs to POST /api/plugins alone. GET returns it,
      // and a page that echoes it back reverts a toggle made in another tab
      // (measured 2026-11-10: the live-preview plugin turned itself off).
      const { plugins: _stalePlugins, ...owned } = settings as AppSettings & {
        plugins?: Record<string, boolean> | null;
      };
      const payload: AppSettings = {
        ...owned,
        panel_layout: {
          previewPanelWidth,
          urlAside: urlAsidePanelSize,
          main: mainPanelSize,
        },
        saved_channels: savedChannels.map(({ loading: _loading, ...ch }) => ch),
        channel_kick_enabled: kickEnabled,
        channel_twitch_enabled: twitchEnabled,
        channel_youtube_enabled: youtubeEnabled,
        channel_content_filter: channelContentFilter,
      };
      await apiPost('/api/settings', payload);
      setSettingsSaved(true);
      setError(null);
      setTimeout(() => setSettingsSaved(false), 2000);
    } catch (err: any) {
      setError(err.message || t('Failed to save settings'));
    }
  }, [
    settings,
    previewPanelWidth,
    urlAsidePanelSize,
    mainPanelSize,
    savedChannels,
    kickEnabled,
    twitchEnabled,
    youtubeEnabled,
    channelContentFilter,
    setError,
    t,
  ]);

  return {
    settingsSaved,
    appVersion,
    updateInfo,
    updateChecking,
    updateApplying,
    updateMessage,
    handleCheckUpdate,
    handleApplyUpdate,
    handleSaveSettings,
  };
}
