/**
 * Which archive.db is live — by the product's own resolution ORDER, never by mtime.
 *
 * The defect this replaces: facts.mjs picked the single candidate with the newest
 * `mtime` and silently dropped the others. Sorting by mtime is a claim the tool
 * cannot prove from `stat()` — it is how an ORPHANED predecessor gets named as the
 * archive while the live file's real state never appears at all. Two separate wrong
 * reports this project has had came from reading an orphan
 * (`docs/workspace.md:220-225`, `scripts/observability/probe.py:101-102`), and this
 * box has carried that exact shape (an `H:` sidecar-only pair plus a newer-mtime
 * `G:` orphan), so the same rule the rest of the repo obeys is enforced here:
 *
 *   VODRIP_ARCHIVE_DB (an explicit override) wins.
 *   Then VODRIP_DATA_DIR, the portable data-root knob (services.archive_db._db_path
 *   resolves `data_dir()/archive.db`).
 *   Then the fixed drive candidates, in order.
 *
 * mtime ranks nothing. Sorting by mtime is what renamed an orphan as live, and a
 * rename is a claim the tool cannot prove from stat().
 *
 * Read-only: existsSync + statSync, no open, no write, no browser.
 */
import { existsSync, statSync } from "node:fs";

const MB = 1048576;

/**
 * The fixed drive candidates, in the order the app resolves them.
 * `${APPDATA}` is substituted from the environment at resolution time.
 */
export const DRIVE_CANDIDATES = [
  "H:\\VOD.RIP-data\\archive.db",
  "G:\\VOD.RIP-data\\archive.db",
];

/**
 * Every candidate path, in the product's resolution order, de-duplicated.
 *
 * @param {Record<string, string | undefined>} [env]
 * @param {{drive_candidates?: string[]}} [opts]
 *        `drive_candidates` are the fixed paths appended after the env tiers.
 *        The default is this product's drive list. It also reads
 *        `VODRIP_ARCHIVE_DRIVE_CANDIDATES` (a `;`-separated path list): an EMPTY
 *        value drops the drive fallbacks entirely, which is how an arm tests a
 *        scratch tree without the real `H:`/`G:` archives leaking into it. The env
 *        var exists for that seam only — the app never sets it.
 * @returns {string[]}
 */
export function archiveCandidates(env = process.env, opts = {}) {
  const out = [];
  const override = (env.VODRIP_ARCHIVE_DB || "").trim();
  const dataDir = (env.VODRIP_DATA_DIR || "").trim();
  if (override) out.push(override);
  if (dataDir) out.push(`${trimTrailingSlash(dataDir)}\\archive.db`);
  let drives = opts.drive_candidates ?? DRIVE_CANDIDATES;
  if ("VODRIP_ARCHIVE_DRIVE_CANDIDATES" in env) {
    const raw = (env.VODRIP_ARCHIVE_DRIVE_CANDIDATES || "").trim();
    drives = raw ? raw.split(";").map((s) => s.trim()).filter(Boolean) : [];
  }
  for (const c of drives) out.push(c);
  // The app-data legacy stub is the FALLBACK tier, never an early one:
  // `%APPDATA%\VOD.RIP\archive.db` is a 24 576 B orphan left by an earlier
  // migration (docs/workspace.md:220-225), and resolving it before the fixed
  // drives would name that stub as the live archive while the real 305 MB one on
  // H: is labelled an orphan. It goes last, next to the drive fallbacks.
  const appdata = (env.APPDATA || "").trim();
  if (appdata) out.push(`${trimTrailingSlash(appdata)}\\VOD.RIP\\archive.db`);
  return [...new Set(out.filter(Boolean))];
}

function trimTrailingSlash(p) {
  return p.replace(/[\\/]+$/, "");
}

/**
 * One row per candidate. A candidate with a surviving `-wal`/`-shm` and no main
 * file is `sidecar-only`, which is a real state of its own and is neither
 * `missing` (the bytes are still on disk) nor `live` (there is no file to open).
 *
 * @param {string} path
 * @param {{existsSync?: (p: string) => boolean, statSync?: (p: string) => {size: number, mtime: Date}}} io
 * @returns {{path: string, main_exists: boolean, status: string, mb: number|null, mtime: string|null, wal_bytes: number|null, wal_bytes_readable: boolean}}
 */
export function candidateRow(path, io = { existsSync, statSync }) {
  const exists = io.existsSync || existsSync;
  const stat = io.statSync || statSync;
  const row = {
    path,
    main_exists: false,
    status: "missing",
    mb: null,
    mtime: null,
    sidecars: [],
  };
  if (exists(path)) {
    const s = stat(path);
    row.main_exists = true;
    row.mb = +(s.size / MB).toFixed(1);
    row.mtime = s.mtime.toISOString();
    return row;
  }
  row.sidecars = sidecarBytes(path, exists, stat);
  row.status = row.sidecars.length ? "sidecar-only" : "missing";
  return row;
}

/**
 * @returns {{path: string, bytes: number|null}[]}
 */
function sidecarBytes(path, exists, stat) {
  const out = [];
  for (const suffix of ["-wal", "-shm"]) {
    const p = `${path}${suffix}`;
    if (!exists(p)) continue;
    let bytes = null;
    try {
      bytes = stat(p).size;
    } catch {
      bytes = null;
    }
    out.push({ path: p, bytes });
  }
  return out;
}

/**
 * Every candidate with the status that names what it is. Exactly one row per
 * candidate, in resolution order; `live` is the resolved winner and every other
 * existing file is an `orphan` — never the other way round.
 *
 * @param {Record<string, string | undefined>} [env]
 * @param {{existsSync?: Function, statSync?: Function, drive_candidates?: string[]}} [io]
 * @returns {{path: string, status: string, mb: number|null, mtime: string|null, sidecars?: {path: string, bytes: number|null}[]}[]}
 */
export function archiveRows(env = process.env, io = { existsSync, statSync }) {
  const candidates = archiveCandidates(env, io);
  const rows = candidates.map((p) => candidateRow(p, io));
  const override = (env.VODRIP_ARCHIVE_DB || "").trim();
  // An explicit override means "use exactly this file" (archive_db._db_path:418),
  // so it is the live path whether or not it exists.
  const livePath = override
    ? candidates[0]
    : rows.find((r) => r.main_exists)?.path ?? null;
  return rows.map((r) => ({
    path: r.path,
    status: livePath ? (r.path === livePath ? "live" : (r.main_exists ? "orphan" : r.status)) : r.status,
    mb: r.mb,
    mtime: r.mtime,
    sidecars: r.sidecars,
  }));
}

/** The `live` row, or null when no candidate's main file exists. */
export function liveArchiveRow(rows) {
  return rows.find((r) => r.status === "live") || null;
}

/**
 * The one-line enumeration facts.mjs prints beside `archive.db`, so every
 * candidate and its status appears in a single fact instead of being dropped.
 *
 * @param {{path: string, status: string, mb: number|null, mtime: string|null, wal_bytes?: number|null, sidecars?: {path: string, bytes: number|null}[]}[]} rows
 * @returns {string}
 */
export function summariseArchiveRows(rows) {
  if (!rows.length) return "no candidate on this box";
  return rows
    .map((r) => {
      let s = `${r.status}:${r.path}`;
      if (r.mb != null) s += ` ${r.mb} MB`;
      if (r.mtime) s += ` mtime=${r.mtime}`;
      // A sidecar-only candidate is a REAL state: the surviving sidecar paths and
      // their bytes are the only numbers that file has, so they are named here
      // rather than dropped.
      if (r.sidecars && r.sidecars.length) {
        s += ` sidecars=${r.sidecars
          .map((x) => `${x.path} ${x.bytes == null ? "size-unreadable" : `${x.bytes} B`}`)
          .join(", ")}`;
      }
      return s;
    })
    .join("; ");
}