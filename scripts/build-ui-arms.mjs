#!/usr/bin/env node
/**
 * build-ui arms — the skip must actually skip, and the build must go through the lock.
 *
 * WHY (measured 2026-11-27, dm-bcf46593450bcc0c66b1): three `npm run build-copy` runs in
 * 25 minutes put esbuild at the top of the watcher's disk pressure (I: q_avg 7.47,
 * lat 22.58 ms) for a bundle that was byte-identical twice out of three times. This arm
 * proves the two properties that stop that from recurring, without running a build:
 *
 *   1. SKIP-DIRECT: with the stamp's own digest on disk and `src/` unchanged, the script
 *      exits 0 and prints "up to date" WITHOUT launching the build (measured by the
 *      absence of the build's own first line and by wall time < 5 s).
 *   2. DIGEST-PARITY: the script's digest equals `build-stamp.mjs`'s for the same tree.
 *      A skip computed with a different algorithm is a false STALE — it would rebuild
 *      identical sources forever, which is the cost this file exists to remove.
 *   3. LOCK-WIRED: the build command it would run is wrapped in heavy-lock.mjs (source
 *      read), so a build can never overlap a suite or another lane's build.
 *
 * Exit 0 all arms pass. Exit 1 an arm failed. No build is launched; no browser; no app.
 */
import { createHash } from 'node:crypto';
import { execFileSync, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SCRIPT = path.join(repo, 'scripts', 'build-ui.mjs');
const fails = [];
const ok = (cond, msg) => (cond ? console.log(`ok   ${msg}`) : fails.push(msg));

// 1. SKIP-DIRECT
const t0 = Date.now();
const skip = spawnSync(process.execPath, [SCRIPT], { cwd: repo, encoding: 'utf8', timeout: 120_000, windowsHide: true });
const skipMs = Date.now() - t0;
ok(skip.status === 0, `skip arm exits 0 (got ${skip.status})`);
ok(/up to date/.test(skip.stdout || ''), `skip arm says "up to date": ${JSON.stringify((skip.stdout || '').trim().slice(0, 90))}`);
ok(!/vite build|verify:install/.test(skip.stdout || ''), 'skip arm did NOT launch the build');
ok(skipMs < 5000, `skip arm is cheap (${skipMs} ms < 5000)`);

// 2. DIGEST-PARITY: recompute with build-stamp's algorithm and compare to the stamp.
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
walk(path.join(repo, 'src'));
const h = createHash('sha256');
for (const rel of Object.keys(files).sort()) h.update(`${rel}\0${files[rel]}\0`);
const expected = h.digest('hex').slice(0, 16);
const stamped = JSON.parse(fs.readFileSync(path.join(repo, 'backend', 'static', 'build-stamp.json'), 'utf8')).src_digest;
ok(expected === stamped, `digest parity: recomputed ${expected} == stamp ${stamped}`);
ok((skip.stdout || '').includes(stamped), `skip arm printed the stamp's digest (${stamped})`);

// 3. LOCK-WIRED
const src = fs.readFileSync(SCRIPT, 'utf8');
ok(/heavy-lock\.mjs/.test(src) && /--timeout/.test(src), 'the build is launched through heavy-lock.mjs with a timeout');
// Strip comments first: the file EXPLAINS why shell:true is wrong, and a check over
// raw source matches its own explanation instead of the call it is guarding.
const code = src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
ok(!/shell:\s*true/.test(code), 'no shell:true in code (it re-parses the node path and breaks on "Program Files")');

if (fails.length) {
  console.error(`\nbuild-ui-arms: FAIL ${fails.length}`);
  for (const f of fails) console.error(`  ! ${f}`);
  process.exit(1);
}
console.log(`\nbuild-ui-arms: PASS (skip ${skipMs} ms, digest ${stamped})`);
