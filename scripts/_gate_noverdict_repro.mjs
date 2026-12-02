// Defect-15 reproducer — ONE command, kept evidence.
//
//   node scripts/_gate_noverdict_repro.mjs
//
// Defect 15 was: `verify-live-preview-3s.mjs` printed a raw crash trace when
// `page.goto` failed, so an UNREACHABLE app looked like a measurement instead of
// making no claim. The guard is `verify-live-preview-3s.mjs:433`
// (`if (!e || !e.noVerdict) throw e;`) plus `err.noVerdict = true` at `:105`.
//
// This script proves the guard is load-bearing, without anyone having to hand-edit
// a file: it derives a mutant from the SHIPPED file with that one guard removed,
// runs both arms against the SAME dead port, and asserts the opposite outcomes.
//
//   RED   (guard removed) -> rc=1, no NO-VERDICT summary, raw stack trace present
//   GREEN (shipped file)  -> rc=2, NO-VERDICT summary present, no raw stack trace
//
// Exit codes: 0 both arms as expected, 1 an arm did not behave, 2 instrument failure
// (shipped file or anchor missing — i.e. the control could not be built).
// Evidence: runs/evidence/defect15-noverdict-arms.txt (kept, overwritten per run).
import { readFileSync, writeFileSync, mkdirSync, rmSync, existsSync } from "node:fs";
import { hiddenSpawnSync } from "./lib/hidden-exec.mjs";
import { resolve, join } from "node:path";

const gate = resolve("scripts/verify-live-preview-3s.mjs");
const mutant = resolve("scripts/_gate-noverdict-mutant.mjs");
const deadUrl = "http://127.0.0.1:59998/";
const anchor = "if (!e || !e.noVerdict) throw e;";
const evidenceDir = resolve("runs/evidence");
const evidence = join(evidenceDir, "defect15-noverdict-arms.txt");
/* The child goes through the ONE hidden launcher (windowsHide: true): measured
 * 2026-11-07, a console program spawned with windowsHide unset flashed a window on
 * the owner's desktop. The selfcheck answers BEFORE the gate-file checks below, so it
 * needs nothing from the repo and takes no lock, and it prints the env AS KEYS ONLY —
 * printing the inherited environment would leak credential values. */
function spawnOptions() {
  return { env: { ...process.env, VODRIP_UI: deadUrl }, encoding: "utf8", timeout: 120000, windowsHide: true };
}
if (process.argv.includes("--print-launch-options")) {
  const { env, ...shown } = spawnOptions();
  console.log(JSON.stringify({
    script: "_gate_noverdict_repro.mjs",
    spawn: "hiddenSpawnSync",
    executable: process.execPath,
    ...shown,
    env: { VODRIP_UI: env.VODRIP_UI },
  }));
  process.exit(0);
}

if (!existsSync(gate)) {
  console.error(`INSTRUMENT FAILURE: ${gate} does not exist`);
  process.exit(2);
}
const source = readFileSync(gate, "utf8");
const hits = source.split(anchor).length - 1;
if (hits !== 1) {
  console.error(`INSTRUMENT FAILURE: anchor occurs ${hits} time(s), expected exactly 1 — the guard moved`);
  process.exit(2);
}

// RED arm input: the shipped file with ONLY the guard removed.
writeFileSync(mutant, source.replace(anchor, "throw e; // RED ARM: pre-fix behaviour"), "utf8");

function run(file) {
  const r = hiddenSpawnSync(process.execPath, [file], spawnOptions());
  const out = `${r.stdout || ""}${r.stderr || ""}`;
  return {
    file,
    rc: r.status,
    hasSummary: out.includes("NO-VERDICT: the app could not be reached"),
    hasTrace: /at async|node:internal|triggerUncaughtException|^\s+\^\s*$/m.test(out),
    out,
  };
}

let red, green;
try {
  red = run(mutant);
  green = run(gate);
} finally {
  rmSync(mutant, { force: true });
}

const checks = [
  ["RED rc is 1", red.rc === 1, `rc=${red.rc}`],
  ["RED has NO summary line", red.hasSummary === false, `hasSummary=${red.hasSummary}`],
  ["RED has a raw stack trace", red.hasTrace === true, `hasTrace=${red.hasTrace}`],
  ["GREEN rc is 2", green.rc === 2, `rc=${green.rc}`],
  ["GREEN has the summary line", green.hasSummary === true, `hasSummary=${green.hasSummary}`],
  ["GREEN has NO raw stack trace", green.hasTrace === false, `hasTrace=${green.hasTrace}`],
];

const failed = checks.filter(([, ok]) => !ok);

const report = [
  "defect 15 — NO-VERDICT guard (scripts/verify-live-preview-3s.mjs:433, err.noVerdict at :105)",
  `command: node scripts/_gate_noverdict_repro.mjs`,
  `dead url (both arms, identical): ${deadUrl}`,
  `guard anchor found exactly 1x in the shipped file: ${anchor}`,
  "",
  `RED arm   file=${mutant.replace(/\\/g, "/")} (derived from the shipped file, guard removed, deleted after run)`,
  `  rc=${red.rc}  summary=${red.hasSummary}  rawTrace=${red.hasTrace}`,
  `GREEN arm file=${gate.replace(/\\/g, "/")} (shipped, unmodified)`,
  `  rc=${green.rc}  summary=${green.hasSummary}  rawTrace=${green.hasTrace}`,
  "",
  "checks:",
  ...checks.map(([name, ok, got]) => `  ${ok ? "PASS" : "FAIL"}  ${name}  (${got})`),
  "",
  `VERDICT: ${failed.length === 0 ? "the guard is load-bearing — remove it and defect 15 returns" : `CONTROL FAILED (${failed.length})`}`,
  "",
  "=== RED arm output (shipped file with the guard removed) ===",
  red.out.trim(),
  "",
  "=== GREEN arm output (shipped file, unmodified) ===",
  green.out.trim(),
  "",
].join("\n");

mkdirSync(evidenceDir, { recursive: true });
writeFileSync(evidence, report, "utf8");

console.log(checks.map(([name, ok, got]) => `${ok ? "PASS" : "FAIL"}  ${name}  (${got})`).join("\n"));
console.log(`evidence: ${evidence.replace(/\\/g, "/")}  (${report.length} B kept)`);
console.log(failed.length === 0 ? "VERDICT: OK — both arms behaved; the guard is load-bearing." : `VERDICT: CONTROL FAILED (${failed.length})`);
console.log(`mutant removed: ${!existsSync(mutant)}`);
process.exit(failed.length === 0 ? 0 : 1);
