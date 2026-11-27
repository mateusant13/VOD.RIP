#!/usr/bin/env node
/**
 * wt-remove-safe.mjs — `git worktree remove --force` without deleting THROUGH
 * a lane's `node_modules` junction.
 *
 * Why this exists (measured 2026-11-01)
 * -------------------------------------
 * Lane worktrees link their dependencies back into the main tree:
 *
 *     I:/TEMP/wt-obsv/node_modules -> C:\...\TESTE\VOD.RIP\node_modules
 *
 * `git worktree remove --force` runs a recursive delete over the worktree, and
 * on Windows that follows the link: 40 stale worktrees (~5.5 GB, which is what
 * the cleanup wanted) also emptied the SHARED install — `node_modules` went
 * from 10 781 files to a single `.vite-temp` dir, and `vitest` died with
 * `Cannot find package '@tailwindcss/vite'`. Recovered with `npm ci` (59 s);
 * the worktree bytes were the point, the install never was.
 *
 * This wrapper unlinks each `node_modules` link FIRST (rmdir on a directory
 * reparse point removes the link, never the target), then hands the worktree to
 * git. Nothing is installed, nothing is guessed: a path with no link is passed
 * through untouched.
 *
 * Usage
 *   node scripts/wt-remove-safe.mjs <worktree> [<worktree> ...]
 *   node scripts/wt-remove-safe.mjs --all-merged-clean
 *
 * Exit codes
 *   0  every worktree removed
 *   1  at least one `git worktree remove` failed
 *   2  usage error
 */
import { hiddenSpawnSync as spawnSync } from "./lib/hidden-exec.mjs";
import fs from "node:fs";
import path from "node:path";
import process from "node:process";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname).replace(/^\/([A-Za-z]:)/, "$1"), "..");

function git(args, cwd = ROOT) {
  return spawnSync("git", args, { cwd, encoding: "utf8", windowsHide: true, timeout: 120000 });
}

/** Remove a link itself. `fs.rmdirSync` never follows a directory reparse point. */
function unlinkLink(p) {
  const st = fs.lstatSync(p);
  if (st.isSymbolicLink()) {
    try {
      fs.unlinkSync(p); // file symlink
    } catch {
      fs.rmdirSync(p); // directory symlink / junction
    }
    return true;
  }
  return false;
}

function mergedCleanWorktrees() {
  const merged = new Set(
    (git(["branch", "--merged", "main", "--format=%(refname:short)"]).stdout || "")
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean),
  );
  const porcelain = git(["worktree", "list", "--porcelain"]).stdout || "";
  const out = [];
  for (const block of porcelain.split("\n\n")) {
    if (!block.trim()) continue;
    const lines = block.split("\n");
    const wt = lines.find((l) => l.startsWith("worktree "));
    const br = lines.find((l) => l.startsWith("branch "));
    if (!wt) continue;
    const p = wt.slice(9).trim();
    if (path.resolve(p) === ROOT) continue;
    const branch = br ? br.slice(7).replace("refs/heads/", "").trim() : "";
    if (!merged.has(branch)) continue;
    const dirty = spawnSync("git", ["-C", p, "status", "--porcelain"], { encoding: "utf8", windowsHide: true, timeout: 120000 }).stdout.trim();
    if (dirty) continue;
    out.push(p);
  }
  return out;
}

const argv = process.argv.slice(2);
if (argv.length === 0) {
  console.error("usage: node scripts/wt-remove-safe.mjs <worktree>... | --all-merged-clean");
  process.exit(2);
}
const targets = argv[0] === "--all-merged-clean" ? mergedCleanWorktrees() : argv;

let failed = 0;
for (const p of targets) {
  const nm = path.join(p, "node_modules");
  let unlinked = false;
  if (fs.existsSync(nm) || fs.lstatSync(nm, { throwIfNoEntry: false })) {
    try {
      unlinked = unlinkLink(nm);
    } catch (err) {
      console.error(`refusing ${p}: cannot unlink ${nm}: ${err.message}`);
      failed++;
      continue;
    }
  }
  const r = spawnSync("git", ["worktree", "remove", "--force", p], { cwd: ROOT, encoding: "utf8", windowsHide: true, timeout: 120000 });
  if (r.status !== 0) {
    console.error(`failed ${p}: ${(r.stderr || "").trim().slice(0, 200)}`);
    failed++;
  } else {
    console.log(`removed ${p}${unlinked ? " (unlinked node_modules first)" : ""}`);
  }
}
git(["worktree", "prune"]);
process.exit(failed ? 1 : 0);
