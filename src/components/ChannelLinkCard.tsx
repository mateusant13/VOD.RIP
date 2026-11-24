import { useEffect, useId, useRef } from 'react';
import { X } from 'lucide-react';
import PlatformVodIcon from './PlatformVodIcon';
import { useI18n } from '../i18n';
import {
  type ChannelLinkDraft,
  type ChannelLinkPlatform,
  channelLinkWillAddSummary,
  channelLinkDraftValid,
  normalizeChannelLinkSlug,
} from '../channelUtils';
import { KICK_COLOR, TWITCH_COLOR, YOUTUBE_COLOR, vodCheckboxStyle } from '../platformColors';

type PlatformKey = 'Kick' | 'Twitch' | 'YouTube';

const ROWS: {
  platform: PlatformKey;
  key: ChannelLinkPlatform;
  enabledKey: keyof Pick<ChannelLinkDraft, 'kickEnabled' | 'twitchEnabled' | 'youtubeEnabled'>;
  slugKey: keyof Pick<ChannelLinkDraft, 'kickSlug' | 'twitchSlug' | 'youtubeSlug'>;
  accent: string;
  focusBorder: string;
  placeholder: string;
}[] = [
  {
    platform: 'Kick',
    key: 'kick',
    enabledKey: 'kickEnabled',
    slugKey: 'kickSlug',
    accent: KICK_COLOR,
    focusBorder: 'focus:border-[#53fc18]',
    placeholder: 'channel name',
  },
  {
    platform: 'Twitch',
    key: 'twitch',
    enabledKey: 'twitchEnabled',
    slugKey: 'twitchSlug',
    accent: TWITCH_COLOR,
    focusBorder: 'focus:border-[#9146FF]',
    placeholder: 'channel name',
  },
  {
    platform: 'YouTube',
    key: 'youtube',
    enabledKey: 'youtubeEnabled',
    slugKey: 'youtubeSlug',
    accent: YOUTUBE_COLOR,
    focusBorder: 'focus:border-[#F03030]',
    placeholder: '@handle or channel id',
  },
];

type Props = {
  draft: ChannelLinkDraft;
  onChange: (draft: ChannelLinkDraft) => void;
  onConfirm: () => void;
  onCancel: () => void;
  duplicateMessage?: string | null;
  className?: string;
  /** 'add' = new-channel flow (default); 'edit' = relink an existing channel. */
  mode?: 'add' | 'edit';
};

export default function ChannelLinkCard({
  draft,
  onChange,
  onConfirm,
  onCancel,
  duplicateMessage,
  className = '',
  mode = 'add',
}: Props) {
  const titleId = useId();
  const firstInputRef = useRef<HTMLInputElement>(null);
  const { t } = useI18n();
  const summary = channelLinkWillAddSummary(draft);
  const canSubmit = channelLinkDraftValid(draft) && !duplicateMessage;

  const showGuessHint = draft.detectedFrom === 'youtube'
    && draft.kickEnabled
    && draft.twitchEnabled
    && draft.kickSlug.trim()
    && draft.twitchSlug.trim()
    && draft.kickSlug.trim() === draft.twitchSlug.trim();

  useEffect(() => {
    firstInputRef.current?.focus();
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onCancel();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onCancel]);

  const patchRow = (
    _row: typeof ROWS[number],
    patch: Partial<Pick<ChannelLinkDraft, 'kickEnabled' | 'twitchEnabled' | 'youtubeEnabled' | 'kickSlug' | 'twitchSlug' | 'youtubeSlug'>>,
  ) => onChange({ ...draft, ...patch });

  return (
    <div
      role="dialog"
      aria-labelledby={titleId}
      className={`border border-zinc-700 bg-zinc-900/95 p-2.5 flex flex-col gap-2 ${className}`}
    >
      <div>
        <div className="flex items-start justify-between gap-2">
          <p id={titleId} className="text-[11px] font-black uppercase text-white tracking-wide">
            {mode === 'edit' ? t('Edit channel') : t('Link channel')}
          </p>
          <button
            type="button"
            onClick={onCancel}
            title={t('Close')}
            aria-label={t('Close')}
            className="text-zinc-500 hover:text-white transition-colors shrink-0 -mt-0.5 -mr-0.5"
          >
            <X size={13} />
          </button>
        </div>
        <p className="text-[10px] font-mono text-zinc-500 leading-snug mt-0.5">
          {t('Usernames can be different on each platform. Edit them before adding.')}
        </p>
        {draft.detectedFrom ? (
          <p className="text-[9px] font-mono text-zinc-600 mt-1">
            {t('Detected from {platform}', { platform: draft.detectedFrom === 'kick' ? 'Kick' : draft.detectedFrom === 'twitch' ? 'Twitch' : 'YouTube' })}
          </p>
        ) : null}
        {showGuessHint ? (
          <p className="text-[9px] font-mono text-zinc-600 mt-0.5">
            {t('Kick and Twitch were prefilled from the YouTube handle — edit or turn off if different.')}
          </p>
        ) : null}
      </div>

      <div className="flex flex-col gap-1.5">
        {ROWS.map((row, index) => {
          const enabled = draft[row.enabledKey];
          const slug = draft[row.slugKey];
          const isDetected = draft.detectedFrom === row.key;
          return (
            <div
              key={row.platform}
              className="flex items-center gap-2 min-w-0"
            >
              <label className="flex items-center gap-1.5 shrink-0 cursor-pointer">
                <input
                  type="checkbox"
                  checked={enabled}
                  onChange={(e) => patchRow(row, { [row.enabledKey]: e.target.checked })}
                  className="vod-cb-sm"
                  style={vodCheckboxStyle(row.accent)}
                />
                <PlatformVodIcon platform={row.platform} className="w-3.5 h-3.5" />
                <span className="text-[9px] font-mono uppercase text-zinc-400 w-12">{row.platform}</span>
              </label>
              {/* NEVER disabled: measured 2026-11-24 on the built UI — an
                  existing channel opened in "Editar canal" shows its unlinked
                  rows as greyed, disabled inputs, so adding a platform looked
                  impossible (owner: "the edit button on the channels should
                  let me add readd the channel and other plataforms"). Typing
                  here ticks the row on (onChange); the checkbox still clears it. */}
              <input
                ref={index === 0 ? firstInputRef : undefined}
                type="text"
                value={slug}
                placeholder={t(row.placeholder)}
                onChange={(e) => patchRow(row, { [row.slugKey]: e.target.value, [row.enabledKey]: true })}
                onFocus={() => {
                  if (!enabled) patchRow(row, { [row.enabledKey]: true });
                }}
                onBlur={(e) => {
                  const normalized = normalizeChannelLinkSlug(row.key, e.target.value);
                  if (normalized !== slug) patchRow(row, { [row.slugKey]: normalized });
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && canSubmit) {
                    e.preventDefault();
                    onConfirm();
                  }
                }}
                className={`flex-1 min-w-0 bg-zinc-950 border border-zinc-800 font-mono px-2 py-1 text-[10px] focus:outline-none ${row.focusBorder} ${
                  enabled ? 'text-white' : 'text-zinc-500 placeholder:text-zinc-600'
                }`}
              />
              {isDetected && enabled ? (
                <span className="text-[8px] font-mono text-zinc-600 shrink-0 hidden sm:inline">{t('from URL')}</span>
              ) : (
                <span className="text-[8px] font-mono text-zinc-700 shrink-0 hidden sm:inline w-12" aria-hidden />
              )}
            </div>
          );
        })}
      </div>

      {summary ? (
        <p className="text-[9px] font-mono text-zinc-500">
          {mode === 'edit' ? t('Will update: {summary}', { summary }) : t('Will add: {summary}', { summary })}
        </p>
      ) : (
        <p className="text-[9px] font-mono text-zinc-600">{t('Select at least one platform with a username.')}</p>
      )}

      {duplicateMessage ? (
        <p className="text-[9px] font-mono text-amber-400">{duplicateMessage}</p>
      ) : null}

      <div className="flex gap-2 pt-0.5">
        <button
          type="button"
          onClick={onConfirm}
          disabled={!canSubmit}
          className="flex-1 bg-white text-black font-black uppercase py-1.5 text-[10px] border-2 border-white disabled:opacity-40"
        >
          {mode === 'edit' ? t('Save') : t('Add channel')}
        </button>
        <button
          type="button"
          onClick={onCancel}
          className="flex-1 border border-zinc-600 text-zinc-400 font-mono uppercase py-1.5 text-[10px] hover:text-white hover:border-zinc-500"
        >
          {t('Cancel')}
        </button>
      </div>
    </div>
  );
}
