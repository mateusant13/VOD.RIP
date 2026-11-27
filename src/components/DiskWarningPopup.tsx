/**
 * Slow-disk warning (owner order 2026-11-23).
 *
 * His `I:` is an HDD: when VOD.RIP keeps it busy he feels the whole volume
 * crawl and — in his words — "a normal user would never guess that this is the
 * case". So the app says it, once per page load, with the measured numbers and
 * a "don't show again" checkbox that persists (`disk_warning_hidden`, revertible
 * in Settings > General).
 *
 * The decision to warn belongs to the backend (`services/disk_burden.py`): the
 * busy% and latency arms read the VOLUME (the total pressure he notices) and
 * only the attribution arm reads this app. This component never invents a
 * verdict; it renders one.
 */
import { useEffect, useState } from 'react';
import { AlertTriangle, HardDrive } from 'lucide-react';
import { apiGet, apiPost } from '../hooks/useApiClient';
import { useI18n } from '../i18n';
import { MODAL_Z } from '../layoutUtils';

export interface DiskBurdenStatus {
  active: boolean;
  /** Sampler still filling its 30 s window (fresh boot). */
  warming?: boolean;
  drive?: string;
  busy_pct?: number;
  latency_ms?: number;
  our_write_mib_s?: number;
}

export default function DiskWarningPopup({
  hidden,
  onHide,
}: {
  /** Persisted "don't show again". */
  hidden: boolean;
  /** Persist the choice (writes `disk_warning_hidden`). */
  onHide: () => void;
}) {
  const { t } = useI18n();
  const [status, setStatus] = useState<DiskBurdenStatus | null>(null);
  const [dismissed, setDismissed] = useState(false);
  const [dontShow, setDontShow] = useState(false);

  useEffect(() => {
    if (hidden) return;
    let alive = true;
    let timer: number | undefined;
    let attempts = 0;
    // The owner asked for the warning "when reloaded the page". The backend's
    // sampler needs ~30 s of samples, so a reload right after boot would see
    // `warming` and never ask again: retry a BOUNDED number of times (3) and
    // stop. Everything else answers on the first read.
    const ask = () => {
      apiGet<DiskBurdenStatus>('/api/system/disk-burden')
        .then((s) => {
          if (!alive) return;
          if (s?.active) {
            setStatus(s);
            return;
          }
          if (s?.warming && attempts < 3) {
            attempts += 1;
            timer = window.setTimeout(ask, 12_000);
          }
        })
        .catch(() => {
          /* the warning is a nicety; never a boot error */
        });
    };
    ask();
    return () => {
      alive = false;
      if (timer) window.clearTimeout(timer);
    };
  }, [hidden]);

  if (hidden || dismissed || !status?.active) return null;

  const close = () => {
    if (dontShow) {
      onHide();
      // Immediate (the caller asserts the request on click) AND rejection-proof:
      // a test that scraps `fetch` makes the call throw synchronously, and the
      // full suite reported exactly one unhandled rejection from here
      // (measured 2026-11-23) — a red the suite cannot tell from a defect.
      try {
        void apiPost('/api/settings', { disk_warning_hidden: true }).catch(() => {});
      } catch {
        // Best effort: the popup still closes.
      }
    }
    setDismissed(true);
  };

  return (
    <div
      role="alertdialog"
      aria-modal="true"
      aria-labelledby="disk-warning-title"
      className="fixed inset-0 flex items-center justify-center bg-black/70 p-4"
      style={{ zIndex: MODAL_Z }}
    >
      <div className="max-w-md w-full border-2 border-amber-600 bg-zinc-950 p-4 flex flex-col gap-3">
        <div className="flex items-center gap-2">
          <AlertTriangle size={18} className="text-amber-400 shrink-0" />
          <h2 id="disk-warning-title" className="text-sm font-black uppercase tracking-wide text-amber-300">
            {t('Slow disk right now')}
          </h2>
        </div>
        <div className="flex items-start gap-2 text-[12px] leading-snug text-zinc-200">
          <HardDrive size={16} className="text-zinc-400 shrink-0 mt-0.5" />
          <p data-disk-warning-body>
            {t('Disk {drive} is {busy}% busy with {latency} ms latency, and VOD.RIP is writing {rate} MB/s to it. Everything else on that disk will feel slow until this finishes.', {
              drive: status.drive ?? '',
              busy: status.busy_pct ?? 0,
              latency: status.latency_ms ?? 0,
              rate: status.our_write_mib_s ?? 0,
            })}
          </p>
        </div>
        <label className="flex items-center gap-2 text-[11px] text-zinc-300 cursor-pointer select-none">
          <input
            type="checkbox"
            checked={dontShow}
            onChange={(e) => setDontShow(e.target.checked)}
            aria-label="never show disk warning again"
          />
          {t("Don't show this again (Settings can bring it back)")}
        </label>
        <button
          type="button"
          onClick={close}
          className="bg-amber-950 text-amber-200 font-black uppercase py-2 text-xs border-2 border-amber-700 hover:border-amber-400 hover:text-amber-100"
        >
          {t('Got it')}
        </button>
      </div>
    </div>
  );
}
