export interface LiveEntry {
  platform: string;
  is_live: boolean;
  title: string;
  url: string;
  headers: Record<string, string>;
  type: string;
}

export function LiveBadge({
  entries,
  invisible,
  onClick,
  ariaLabel,
  onMouseEnter,
}: {
  entries: LiveEntry[];
  invisible?: boolean;
  /** When provided the badge itself is the clickable live control (opens the live player). */
  onClick?: (e: React.MouseEvent) => void;
  ariaLabel?: string;
  onMouseEnter?: () => void;
}) {
  if (entries.length === 0 && !invisible) return null;
  const title = entries.map((e) => `${e.platform}: ${e.title}`).join('\n');
  const inner = (
    <>
      <span className="h-1.5 w-1.5 rounded-full bg-red-500 animate-pulse" />
      LIVE
    </>
  );
  const baseClass =
    "flex items-center gap-1 rounded bg-red-900/50 px-1 text-[10px] text-red-200 font-bold shrink-0";
  if (onClick) {
    return (
      <button
        type="button"
        title={title}
        aria-label={ariaLabel}
        onClick={onClick}
        onMouseEnter={onMouseEnter}
        className={`${baseClass} cursor-pointer hover:bg-red-800/70 active:bg-red-800`}
        style={invisible ? { visibility: 'hidden' } : undefined}
      >
        {inner}
      </button>
    );
  }
  return (
    <span
      title={title}
      className={baseClass}
      onMouseEnter={onMouseEnter}
      style={invisible ? { visibility: 'hidden' } : undefined}
    >
      {inner}
    </span>
  );
}

export interface BlockedEntry {
  platform: string;
  reason: string;
  reason_code: string;
  retry_after_sec: number;
}

/**
 * Refused, not offline.
 *
 * A gated platform (Kick Cloudflare/rate-limit) cannot answer, so its channel
 * has no live entry — which used to render as "nothing here, likely offline".
 * This chip is the difference: the API reports `blocked` beside `live` and the
 * row shows WHY the badge is missing. It never turns into a live tile (the
 * backend keeps `is_live: false`), and a genuinely offline channel has no
 * `blocked` entry, so it renders exactly as before.
 */
export function BlockedBadge({
  entries,
  onMouseEnter,
}: {
  entries: BlockedEntry[];
  onMouseEnter?: () => void;
}) {
  if (entries.length === 0) return null;
  // The server reason usually already names the platform ("Kick blocked by …"),
  // so only prefix when it does not — "Kick: Kick blocked by …" reads like a bug.
  const label = (e: BlockedEntry) => (e.reason.startsWith(e.platform) ? e.reason : `${e.platform}: ${e.reason}`);
  const title = entries.map(label).join('\n');
  return (
    <span
      title={title}
      aria-label={entries.map(label).join(' · ')}
      data-testid="blocked-badge"
      onMouseEnter={onMouseEnter}
      className="flex items-center gap-1 rounded border border-amber-800 bg-amber-950/40 px-1 text-[10px] text-amber-300 font-bold shrink-0"
    >
      <span className="h-1.5 w-1.5 rounded-full bg-amber-400" />
      BLOCKED
    </span>
  );
}
