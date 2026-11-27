#!/usr/bin/env node
/**
 * build-ui.mjs — build the UI only when the SOURCE changed, and always through the heavy lock.
 *
 * WHY (measured 2026-11-27, dm-bcf46593450bcc0c66b1): three `npm run build-copy` runs in
 * 25 minutes — one per landing, each a full vite build — while `heavy-lock.mjs` was
 * bypassed because the build was launched directly. esbuild.exe became the watcher's top
 * measured disk pressure (I: q_avg 7.47, lat 22.58 ms) for a bundle that was byte-identical
 * to the one already on disk twice out of three times. Rebuilding identical source is the
 * work the optimization ladder says to remove FIRST, before any cap.
 *
 * USAGE
 *   node scripts/build-ui.mjs            build if `src/` differs from the current stamp
 *   node scripts/build-ui.mjs --force    build unconditionally
 *
 * BEHAVIOUR
 *   - Holds `heavy-lock` for the whole build, so a build never overlaps a suite, a verifier
 *     or another lane's build. The lock is the same one every other heavy check uses.
 *   - Skips when the stamp's `src_digest` equals the digest of `src/` computed right now,
 *     printing both digests so a skip is never mistaken for a build.
 *   - A skip is exit 0 with `build-ui: up to date` — the caller cannot mistake it for a
 *     failed build, and `--force` is the explicit way to pay for a rebuild anyway.
 *
 * Exit codes: 0 built or up to date, 1 the build failed, 2 could not read the stamp/source.
 */
import { createHash } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const force = process.argv.includes('--force');
const SRC_EXT = /\.(tsx?|css)$/;
const STAMP = path.join(repo, 'backend', 'static', 'build-stamp.json');

/** Digest of every source file, computed EXACTLY as scripts/build-stamp.mjs does. */
function srcDigest(root) {
  const files = {};
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, e.name);
      if (e.isDirectory()) walk(full);
      else if (SRC_EXT.test(e.name)) {
        const rel = path.relative(repo, full).replace(/\\/g, '/');
        files[rel] = createHash('sha256').update(fs.readFileSync(full)).digest('hex').slice(0, 16);
      }
    }
  };
  walk(root);
  // The stamp hashes `rel\0<file-sha16>\0` pairs in sorted order, NOT the raw bytes.
  // Computing it any other way makes a byte-identical tree look changed, which is the
  // exact false-STALE class build-stamp.mjs was written to end.
  const h = createHash('sha256');
  for (const rel of Object.keys(files).sort()) h.update(`${rel}\0${files[rel]}\0`);
  return h.digest('hex').slice(0, 16);
}

let current;
try {
  current = srcDigest(path.join(repo, 'src'));
} catch (e) {
  console.error(`build-ui: cannot read src/: ${e.message}`);
  process.exit(2);
}

let stamped = null;
try {
  stamped = JSON.parse(fs.readFileSync(STAMP, 'utf8')).src_digest || null;
} catch {
  stamped = null; // no stamp yet is a build, not an error
}

if (!force && stamped === current) {
  console.log(`build-ui: up to date (src_digest ${current}, bundle already built from it)`);
  process.exit(0);
}

console.log(
  `build-ui: building (src ${current}, bundle from ${stamped ?? 'nothing yet'})` +
    (force ? ' [--force]' : ''),
);

// The build itself, under the same fleet-wide lock every heavy check uses.
// `shell: true` is NOT used: it re-parses the node path and breaks on the space in
// "C:\Program Files\...". npm is invoked through its own CLI entry instead.
const npmCli = path.join(path.dirname(process.execPath), 'node_modules', 'npm', 'bin', 'npm-cli.js');
const buildCmd = fs.existsSync(npmCli)
  ? [process.execPath, [npmCli, 'run', 'build-copy']]
  : [process.platform === 'win32' ? 'npm.cmd' : 'npm', ['run', 'build-copy']];
const r = spawnSync(
  process.execPath,
  [path.join(repo, 'scripts', 'heavy-lock.mjs'), '--timeout', '900', '--',
   buildCmd[0], ...buildCmd[1]],
  { cwd: repo, stdio: 'inherit', windowsHide: true, timeout: 1_800_000 },
);
process.exit(r.status === null ? 1 : r.status);
