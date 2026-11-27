import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { Bell, CheckCircle2, CircleAlert, Loader2, Pause, Play, Star, XCircle } from 'lucide-react';
import PlatformVodIcon from './PlatformVodIcon';
import { canControlJob, isRetryJob, type ArchiveJobRow, type JobPriorityTier } from '../types';
import { useI18n } from '../i18n';

const JOBS_POLL_MS = 3000;
const JOBS_MAX_ROWS = 80;

const PLATFORM_ICON_NAME: Record<string, string> = {
  youtube: 'YouTube',
  twitch: 'Twitch',
  kick: 'Kick',
};

type StatusFilter = 'all' | 'active' | 'done' | 'failed' | 'retrying';
type KindFilter = 'all' | 'transcribe' | 'chat' | 'events' | 'ingest';

/** Why autonomous transcription is on or off. The envelope carries it because
 *  the worst case is the EMPTY list: with the transcribe plugin off nothing is
 *  queued, so a row-level flag had nothing to attach to and the panel showed a
 *  calm "no background jobs" while nothing could ever run. */
type TranscribeGate = {
  enabled: boolean;
  plugin_on: boolean;
  setting_on: boolean;
  reason: 'plugin_off' | 'setting_off' | null;
};

async function fetchJobs(): Promise<{ rows: ArchiveJobRow[]; gate: TranscribeGate | null }> {
  const res = await fetch('/api/archive/jobs?limit=200', { signal: AbortSignal.timeout(8000) });
  if (!res.ok) return { rows: [], gate: null };
  const data = (await res.json().catch(() => null)) as
    { jobs?: ArchiveJobRow[]; transcribe_gate?: TranscribeGate | null } | null;
  return {
    rows: Array.isArray(data?.jobs) ? data.jobs : [],
    gate: data?.transcribe_gate ?? null,
  };
}

/** Pause / resume / cancel / prioritise one job.
 *
 *  A 409 is not an error to shout about: the backend refuses to preempt a
 *  RUNNING job (the executor is mid-decode and killing it would drop the
 *  in-flight chunk), so the poll simply re-reads the truth instead. The
 *  returned boolean drives whether we bother refetching.
 *
 *  'priority' carries the target tier in the body; the other three take no
 *  body. */
async function controlJob(
  id: string,
  action: 'pause' | 'resume' | 'cancel' | 'priority',
  tier?: JobPriorityTier,
): Promise<boolean> {
  const body = tier ? JSON.stringify({ tier }) : undefined;
  const res = await fetch(`/api/archive/jobs/${encodeURIComponent(id)}/${action}`, {
    method: 'POST',
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body,
  }).catch(() => null);
  return Boolean(res?.ok);
}

/** One small control on a job row. Kept as a local component so the four
 *  action buttons share the same shape instead of four near-identical
 *  className strings drifting apart. */
function JobButton({ icon, label, onClick, danger = false }: {
  icon: ReactNode;
  label: string;
  onClick: () => void;
  danger?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      title={label}
      aria-label={label}
      className={`px-1.5 py-0.5 border text-[9px] font-bold uppercase tracking-wider transition-colors flex items-center gap-1 ${
        danger
          ? 'border-zinc-800 text-zinc-500 hover:text-red-400 hover:border-red-700'
          : 'border-zinc-800 text-zinc-400 hover:text-white hover:border-zinc-500'
      }`}
    >
      {icon}
      {label}
    </button>
  );
}

export default function NotificationsPanel() {
  const { t } = useI18n();
  const [jobs, setJobs] = useState<ArchiveJobRow[]>([]);
  const [gate, setGate] = useState<TranscribeGate | null>(null);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all');
  const [kindFilter, setKindFilter] = useState<KindFilter>('all');

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        // Same reason as the live-status batch: no requests for a tab nobody
        // is looking at; the timer keeps the cadence (audit 2026-11-01, P3).
        if (document.hidden) return;
        const { rows, gate: nextGate } = await fetchJobs();
        if (!cancelled) {
          setJobs(rows);
          setGate(nextGate);
        }
      } catch {
        /* next tick */
      } finally {
        if (!cancelled) timer = window.setTimeout(poll, JOBS_POLL_MS);
      }
    };
    void poll();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
  }, []);

  const kindLabel = (kind: string) => {
    switch (kind) {
      case 'transcribe': return t('progress.kind.transcribe');
      case 'chat': return t('progress.kind.chat');
      case 'events': return t('progress.kind.events');
      case 'ingest': return t('progress.kind.ingest');
      default: return kind;
    }
  };
  const statusLabel = (j: ArchiveJobRow) => {
    // Retry (queued with attempts > 0) takes precedence over the queued case.
    if (isRetryJob(j)) return t('progress.status.retrying');
    switch (j.status) {
      case 'queued': return t('progress.status.queued');
      case 'running': return t('progress.status.running');
      case 'paused': return t('progress.status.paused');
      case 'done': return t('progress.status.done');
      case 'failed': return t('progress.status.failed');
      default: return j.status;
    }
  };

  /** Re-read the queue after a control action (the poll would catch up
   *  anyway, but acting on a stale row reads as "the button did nothing"). */
  const refresh = useCallback(() => {
    void fetchJobs()
      .then(({ rows, gate: nextGate }) => {
        setJobs(rows);
        setGate(nextGate);
      })
      .catch(() => {});
  }, []);

  const runAction = useCallback((id: string, action: 'pause' | 'resume' | 'cancel' | 'priority', tier?: JobPriorityTier) => {
    void controlJob(id, action, tier).then(refresh);
  }, [refresh]);

  const filtered = useMemo(() => {
    return jobs.filter((j) => {
      if (kindFilter !== 'all' && j.kind !== kindFilter) return false;
      if (statusFilter === 'active') return j.status === 'queued' || j.status === 'running' || j.status === 'paused';
      if (statusFilter === 'done') return j.status === 'done';
      // 'failed' is FINAL failure only — retries (queued, attempts>0) are not.
      if (statusFilter === 'failed') return j.status === 'failed';
      if (statusFilter === 'retrying') return isRetryJob(j);
      return true;
    }).slice(0, JOBS_MAX_ROWS);
  }, [jobs, kindFilter, statusFilter]);

  const activeCount = jobs.filter((j) => j.status === 'queued' || j.status === 'running').length;
  const doneCount = jobs.filter((j) => j.status === 'done').length;
  const finishedCount = jobs.filter((j) => j.status === 'done' || j.status === 'failed').length;

  const chip = (id: string, label: string, active: boolean, onClick: () => void) => (
    <button
      key={id}
      type="button"
      onClick={onClick}
      className={`px-2 py-0.5 text-[9px] font-bold uppercase tracking-widest border-2 transition-colors ${
        active ? 'border-white bg-white text-black' : 'border-zinc-800 text-zinc-500 hover:text-white hover:border-zinc-500'
      }`}
    >
      {label}
    </button>
  );

  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <Bell size={14} className="text-zinc-400 shrink-0" />
          <span className="text-[9px] font-bold uppercase tracking-widest text-zinc-500">
            {t('Notifications')}
          </span>
        </div>
        <div className="flex items-center gap-2 text-[9px] font-mono text-zinc-500 shrink-0">
          <span className="text-[#53fc18]">{activeCount} {t('in progress')}</span>
          <span>·</span>
          <span>{doneCount} {t('completed')}</span>
          <button
            type="button"
            disabled={finishedCount === 0}
            onClick={() => {
              void fetch('/api/archive/jobs/clear', { method: 'POST' })
                .then(() => fetchJobs())
                .then(({ rows }) => setJobs(rows))
                .catch(() => {});
            }}
            className="ml-2 px-2 py-0.5 border-2 border-zinc-700 text-zinc-400 hover:text-white hover:border-white uppercase tracking-widest font-bold disabled:opacity-40 disabled:hover:text-zinc-400 disabled:hover:border-zinc-700 disabled:cursor-default"
            title={t('Clear notifications')}
          >
            {t('Clear notifications')}
          </button>
        </div>
      </div>

      {gate && !gate.enabled && (
        <div
          data-transcribe-gate={gate.reason}
          data-testid={`transcribe-gate-${gate.reason}`}
          className="border-2 border-amber-700 bg-amber-950/40 px-2 py-1.5 text-[10px] font-mono text-amber-300"
        >
          {gate.reason === 'plugin_off'
            ? t('Transcription is off: the transcribe plugin is disabled, so nothing is queued or consumed.')
            : t('Autonomous transcription is off in settings: finished lives and VODs stay untranscribed.')}
        </div>
      )}
      <div className="flex flex-wrap gap-1.5">
        {chip('s-all', t('All'), statusFilter === 'all', () => setStatusFilter('all'))}
        {chip('s-active', t('In progress'), statusFilter === 'active', () => setStatusFilter('active'))}
        {chip('s-done', t('Completed'), statusFilter === 'done', () => setStatusFilter('done'))}
        {chip('s-fail', t('Failed'), statusFilter === 'failed', () => setStatusFilter('failed'))}
        {chip('s-retry', t('progress.status.retrying'), statusFilter === 'retrying', () => setStatusFilter('retrying'))}
      </div>
      <div className="flex flex-wrap gap-1.5">
        {chip('k-all', t('Any work'), kindFilter === 'all', () => setKindFilter('all'))}
        {chip('k-tr', t('progress.kind.transcribe'), kindFilter === 'transcribe', () => setKindFilter('transcribe'))}
        {chip('k-ch', t('progress.kind.chat'), kindFilter === 'chat', () => setKindFilter('chat'))}
        {chip('k-ev', t('progress.kind.events'), kindFilter === 'events', () => setKindFilter('events'))}
        {chip('k-in', t('progress.kind.ingest'), kindFilter === 'ingest', () => setKindFilter('ingest'))}
      </div>

      {filtered.length === 0 ? (
        <div className="text-center text-zinc-600 font-mono text-xs py-8 border-2 border-dashed border-zinc-800">
          {t('No background jobs match these filters')}
        </div>
      ) : (
        <div className="flex flex-col gap-2">
          {filtered.map((j) => {
            const pct = Math.min(100, Math.max(0, Math.round((j.progress || 0) * 100)));
            const running = j.status === 'running';
            const paused = j.status === 'paused';
            const retrying = isRetryJob(j);
            const jobTs = j.updated_at || j.created_at;
            // Only queued/paused rows are actionable — the backend refuses
            // to preempt a running job, so offering the button would only
            // ever produce a 409.
            const controllable = canControlJob(j);
            const prioritised = (j.priority ?? 0) > 0;
            return (
              <div key={j.id} className={`border-2 bg-zinc-950/80 p-2.5 flex flex-col gap-1.5 ${paused ? 'border-amber-700/60' : 'border-zinc-800'}`}>
                <div className="flex justify-between items-center gap-2">
                  <div className="flex items-center gap-1.5 min-w-0">
                    <PlatformVodIcon platform={PLATFORM_ICON_NAME[j.platform] ?? j.platform} className="w-3.5 h-3.5 shrink-0" />
                    <span className="text-[10px] font-mono text-zinc-400 uppercase tracking-wider shrink-0">
                      {kindLabel(j.kind)}
                    </span>
                    <span className="text-[10px] font-mono text-zinc-300 truncate" title={j.title || j.video_id}>
                      {j.title || j.video_id}
                    </span>
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    {jobTs && (
                      <span className="text-[9px] font-mono text-zinc-600" title={jobTs}>
                        {new Date(jobTs).toLocaleString()}
                      </span>
                    )}
                    <span className={`text-[10px] font-mono shrink-0 flex items-center gap-1 ${
                      j.status === 'running' ? 'text-[#53fc18]' :
                      j.status === 'failed' ? 'text-red-400' :
                      paused ? 'text-amber-400' :
                      retrying ? 'text-amber-400' :
                      j.status === 'done' ? 'text-zinc-400' : 'text-zinc-500'
                    }`}>
                      {j.status === 'running' ? <Loader2 size={11} className="animate-spin" /> : null}
                      {j.status === 'done' ? <CheckCircle2 size={11} /> : null}
                      {j.status === 'failed' ? <CircleAlert size={11} /> : null}
                      {paused ? <Pause size={11} /> : null}
                      {statusLabel(j)}
                    </span>
                  </div>
                </div>
                {running && (
                  <div className="flex items-center gap-2">
                    <div className="h-1.5 flex-1 rounded-sm bg-zinc-800 overflow-hidden" role="progressbar" aria-valuenow={pct}>
                      <div className="h-full bg-[#53fc18] transition-[width] duration-300" style={{ width: `${pct}%` }} />
                    </div>
                    <span className="text-[9px] font-mono text-zinc-500 tabular-nums shrink-0">{pct}%</span>
                  </div>
                )}
                {j.status === 'failed' && j.error && (
                  <span className="text-[10px] text-red-400 font-mono truncate" title={j.error}>{j.error}</span>
                )}
                {retrying && j.error && (
                  <span className="text-[10px] text-amber-300/70 font-mono truncate" title={j.error}>{j.error}</span>
                )}
                {controllable && (
                  <div className="flex items-center gap-1.5 pt-0.5">
                    {paused ? (
                      <JobButton
                        icon={<Play size={11} />}
                        label={t('progress.action.resume')}
                        onClick={() => runAction(j.id, 'resume')}
                      />
                    ) : (
                      <JobButton
                        icon={<Pause size={11} />}
                        label={t('progress.action.pause')}
                        onClick={() => runAction(j.id, 'pause')}
                      />
                    )}
                    <JobButton
                      icon={<Star size={11} />}
                      label={prioritised ? t('progress.action.demote') : t('progress.action.prioritise')}
                      onClick={() => runAction(j.id, 'priority', prioritised ? 'background' : 'focus')}
                    />
                    <JobButton
                      icon={<XCircle size={11} />}
                      label={t('progress.action.cancel')}
                      onClick={() => runAction(j.id, 'cancel')}
                      danger
                    />
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
