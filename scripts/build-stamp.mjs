#!/usr/bin/env node
/**
 * build-stamp.mjs — record what a frontend build was BUILT FROM, so an instrument can say
 * whether the served bundle describes the current source without guessing from clocks.
 *
 * WHY (measured 2026-11-27): `scripts/verify-live-preview-3s.mjs` compared the newest mtime
 * under `src/` with the bundle's mtime and printed `STALE by 808 s` for a bundle that was
 * BYTE-IDENTICAL to what the same sources produce — a checkout had rewritten every source
 * mtime. Switching to commit times did not fix it either: a cherry-picked commit carries a
 * NEW commit time (09:41) for source that was already inside the 09:25 bundle. Both clocks
 * lie about content; a digest does not.
 *
 * USAGE
 *   node scripts/build-stamp.mjs dist            (after `vite build`)
 *   node scripts/build-stamp.mjs backend/static  (after the copy step)
 *
 * Writes `<outdir>/build-stamp.json`:
 *   {schema, built_at, outdir, src_digest, files: {path: sha256}, head, dirty}
 * `files` costs ~264 short hashes and lets a reader NAME the sources that differ from the
 * build instead of printing a duration.
 *
 * Exit codes: 0 stamped, 2 could not read `src/` or write the stamp.
 */
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const outdir = process.argv[2];
if (!outdir) {
  console.error('build-stamp: usage: node scripts/build-stamp.mjs <outdir>');
  process.exit(2);
}

const SRC_EXT = /\.(tsx?|css)$/;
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

let head = '';
let dirty = false;
try {
  head = execFileSync('git', ['rev-parse', '--short', 'HEAD'], { cwd: repo, encoding: 'utf8', timeout: 10000 }).trim();
  dirty = execFileSync('git', ['status', '--porcelain', '--', 'src'], { cwd: repo, encoding: 'utf8', timeout: 10000 }).trim() !== '';
} catch {
  /* a tree without git still stamps its sources; head/dirty stay empty/false */
}

walk(path.join(repo, 'src'));
const digest = createHash('sha256');
for (const rel of Object.keys(files).sort()) digest.update(`${rel}\0${files[rel]}\0`);

const stamp = {
  schema: 1,
  built_at: new Date().toISOString(),
  outdir,
  src_digest: digest.digest('hex').slice(0, 16),
  files,
  head,
  dirty,
};
const target = path.join(repo, outdir, 'build-stamp.json');
try {
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, `${JSON.stringify(stamp, null, 1)}\n`);
} catch (err) {
  console.error(`build-stamp: cannot write ${target}: ${err.message}`);
  process.exit(2);
}
console.log(`build-stamp: ${outdir} src_digest=${stamp.src_digest} files=${Object.keys(files).length} head=${head || '?'}${dirty ? ' DIRTY' : ''}`);
