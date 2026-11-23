/**
 * Settings > Legibilidade (owner order 2026-11-23).
 *
 * The controls are pickers over the app's OWN type ramp and contrast presets:
 * a live change writes four CSS variables on <html> (`src/a11yPrefs.ts`), so
 * the whole app follows without a single component re-render. The preview on
 * the right is the faithful half: it renders the same row markup and the same
 * `data-a11y` hooks the real chat / transcript / search surfaces use, and it
 * applies the DRAFT prefs to its own root — "como está" (saved) beside "como
 * fica" (draft), both live.
 *
 * The sample is the owner's own newest chat message and transcript cue when the
 * archive has them, and a clearly-labelled default otherwise — the preview must
 * never look empty simply because the archive is.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { RotateCcw } from 'lucide-react';
import { useI18n } from '../i18n';
import { ChatPlatformBadge, ChatRoleBadges } from './ChatRowBadges';
import { apiGet } from '../hooks/useApiClient';
import {
  A11Y_MAX,
  A11Y_MIN,
  A11Y_STEP,
  DEFAULT_A11Y,
  a11yPercent,
  applyA11y,
  normalizeA11y,
  type A11yContrast,
  type A11yPrefs,
} from '../a11yPrefs';

interface SampleChat {
  platform?: string;
  username?: string;
  text?: string;
  badges?: string | string[];
}
interface SampleText {
  chat: SampleChat | null;
  transcript: { text?: string; platform?: string } | null;
}

const FALLBACK: { chat: SampleChat; transcript: { text: string } } = {
  chat: {
    platform: 'twitch',
    username: 'exemplo',
    text: 'esse exemplo aparece quando o arquivo ainda não tem chat gravado',
    badges: ['subscriber/6'],
  },
  transcript: { text: 'E aqui vai um trecho de transcrição de exemplo, no mesmo estilo do arquivo.' },
};

function sliderLabel(id: string, text: string) {
  return (
    <span className="text-[11px] font-bold uppercase tracking-wider text-zinc-300" id={id}>
      {text}
    </span>
  );
}

function ScaleSlider({
  id,
  label,
  value,
  onChange,
}: {
  id: string;
  label: string;
  value: number;
  onChange: (v: number) => void;
}) {
  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-center justify-between gap-2">
        {sliderLabel(id, label)}
        <span className="text-[11px] font-mono text-zinc-400" data-a11y-value={id}>
          {a11yPercent(value)}
        </span>
      </div>
      <input
        type="range"
        min={A11Y_MIN}
        max={A11Y_MAX}
        step={A11Y_STEP}
        value={value}
        aria-labelledby={id}
        onChange={(e) => onChange(Number(e.target.value))}
        className="w-full accent-emerald-400"
      />
    </div>
  );
}

/** One preview row set, rendered with the REAL classes and `data-a11y` hooks. */
function PreviewColumn({ prefs, sample, caption }: { prefs: A11yPrefs; sample: SampleText; caption: string }) {
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    applyA11y(prefs, root.current);
  }, [prefs]);
  const chat = sample.chat ?? FALLBACK.chat;
  const transcript = sample.transcript ?? FALLBACK.transcript;
  const badges = Array.isArray(chat.badges) ? chat.badges : chat.badges ?? [];
  return (
    <div className="flex flex-col gap-1.5 min-w-0">
      <span className="text-[10px] font-mono uppercase text-zinc-500">{caption}</span>
      <div ref={root} className="border-2 border-zinc-800 bg-zinc-950/60 p-2 flex flex-col gap-2 min-w-0">
        {/* chat row — same 10px/9px steps and truncation as PreviewChatPanel */}
        <div data-a11y="chat" className="flex items-baseline gap-1 px-1 overflow-hidden whitespace-nowrap">
          <span className="text-zinc-300 font-mono text-[9px] shrink-0">0:42</span>
          <ChatPlatformBadge platform={chat.platform ?? 'twitch'} />
          <span className="font-bold text-[10px] shrink-0 text-emerald-300">{chat.username ?? 'exemplo'}:</span>
          {/* Same component the real chat rows use: the preview can only show
              roles the archive actually stored, in the same order and cap. */}
          <ChatRoleBadges badges={badges} />
          <span className="text-[10px] leading-snug truncate min-w-0">{chat.text}</span>
        </div>
        {/* transcript cue — same ui-xs/ui-sm steps as the cue rows */}
        <div data-a11y="transcript" className="flex items-baseline gap-1.5 px-1 overflow-hidden">
          <span className="text-ui-xs font-mono text-zinc-500 shrink-0">0:43</span>
          <span className="text-ui-sm leading-snug truncate min-w-0">{transcript.text}</span>
        </div>
        {/* search hit — same ui-xs/10px steps as ArchiveSearchPopup rows */}
        <div data-a11y="search" className="flex flex-col gap-0.5 px-1 min-w-0">
          <span className="text-[10px] font-mono text-zinc-500 truncate">
            {chat.platform ?? 'twitch'} · gc_123 · 0:42
          </span>
          <span className="text-ui-xs truncate">{transcript.text}</span>
        </div>
      </div>
    </div>
  );
}

export default function LegibilitySection({
  value,
  saved,
  onChange,
}: {
  value: A11yPrefs;
  saved: A11yPrefs;
  onChange: (next: A11yPrefs) => void;
}) {
  const { t } = useI18n();
  const [sample, setSample] = useState<SampleText>({ chat: null, transcript: null });
  const [sampleIsReal, setSampleIsReal] = useState(false);

  useEffect(() => {
    let alive = true;
    apiGet<SampleText>('/api/archive/sample-text')
      .then((res) => {
        if (!alive) return;
        setSample(res);
        setSampleIsReal(Boolean(res.chat || res.transcript));
      })
      .catch(() => {
        /* no archive -> the labelled default sample below */
      });
    return () => {
      alive = false;
    };
  }, []);

  const contrastOptions: Array<{ id: A11yContrast; label: string }> = useMemo(
    () => [
      { id: 'normal', label: t('Normal') },
      { id: 'high', label: t('High') },
      { id: 'max', label: t('Maximum') },
    ],
    [t],
  );

  return (
    <div className="flex flex-col gap-3">
      <ScaleSlider id="a11y-text" label={t('All text')} value={value.text} onChange={(v) => onChange({ ...value, text: v })} />
      <ScaleSlider id="a11y-chat" label={t('Chat text')} value={value.chat} onChange={(v) => onChange({ ...value, chat: v })} />
      <ScaleSlider
        id="a11y-transcript"
        label={t('Transcription text')}
        value={value.transcript}
        onChange={(v) => onChange({ ...value, transcript: v })}
      />
      <ScaleSlider
        id="a11y-search"
        label={t('Search results text')}
        value={value.search}
        onChange={(v) => onChange({ ...value, search: v })}
      />
      <div className="flex items-center justify-between gap-2">
        <span className="text-[11px] font-bold uppercase tracking-wider text-zinc-300">
          {t('Contrast')}
        </span>
        <div className="flex gap-1">
          {contrastOptions.map((opt) => (
            <button
              key={opt.id}
              type="button"
              aria-pressed={value.contrast === opt.id}
              onClick={() => onChange({ ...value, contrast: opt.id })}
              className={`px-2 py-1 text-[10px] font-bold uppercase border-2 ${
                value.contrast === opt.id
                  ? 'border-emerald-500 text-emerald-300 bg-emerald-950/40'
                  : 'border-zinc-700 text-zinc-400 hover:border-zinc-500'
              }`}
            >
              {opt.label}
            </button>
          ))}
        </div>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2" data-a11y-preview>
        <PreviewColumn prefs={saved} sample={sample} caption={t('Now')} />
        <PreviewColumn prefs={value} sample={sample} caption={t('After the change')} />
      </div>
      <span className="text-[10px] font-mono text-zinc-500" data-a11y-sample-source>
        {sampleIsReal ? t('Preview using your archive') : t('Default sample — your archive has no chat or transcription yet')}
      </span>

      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={() => onChange({ ...DEFAULT_A11Y })}
          disabled={!value || (value.text === 1 && value.chat === 1 && value.transcript === 1 && value.search === 1 && value.contrast === 'normal')}
          className="bg-zinc-900 text-zinc-200 font-black uppercase px-3 py-1.5 text-[11px] border-2 border-zinc-600 hover:border-white hover:text-white disabled:opacity-40 flex items-center gap-1.5"
        >
          <RotateCcw size={12} /> {t('Reset legibility')}
        </button>
      </div>
    </div>
  );
}

/** Read the persisted prefs out of a settings object (tolerant of an older backend). */
export function a11yFromSettings(a11y: unknown): A11yPrefs {
  return normalizeA11y(a11y);
}
