<#
.SYNOPSIS
  VOD.RIP verification gate. ONE command, ONE honest exit code.

.DESCRIPTION
  Runs the whole gate and exits with a real code:
    0. the task-record gate (`scripts/task-resolver-gate.py`): every task
       receipt dated on/after 2026-10-25 carries its performance-gate reading,
       and every MECHANICAL acceptance row names an executable gate plus an
       EXPECTED-RED control
    1. the live liveness/latency probe verdict (real URLs, real video id)
    2. tsc --noEmit
    3. vitest run
    4. the probe's own unit tests
    5. the backend pytest suite, ONLY when no other pytest is live  # fail-fast-ok: a text mention of pytest, not a pytest invocation
    6. the law suite: every declared law run TWICE, clean and mutated red

  THE RULES THIS ENFORCES, each one bought with a real false green in this repo:

  * Never pipe a native command when you need its exit code. Every native call
    here goes through Invoke-HiddenNative (scripts/lib/HiddenProcess.ps1), which
    returns the child's real exit code AND creates no window; its output is
    written to the same log file it always was. A `cmd | Select-Object -First N`
    masks the code and has already produced two false "green" results here.

  * node_modules can exist and be EMPTY. It is counted before tsc/vitest are
    trusted. A previous agent reported "884 FE tests passed" against an empty
    tree.

  * ONE pytest suite at a time. The guard below is the house rule verbatim; a  # fail-fast-ok: a text mention of pytest, not a pytest invocation
    live pytest makes the backend suite not_measured with that reason, and the  # fail-fast-ok: a text mention of pytest, not a pytest invocation
    gate does NOT fail for it.

  * A law is only a law if it can fail. Each one is run twice by the law
    runner - once clean, once with a mutation that must break it - and a law
    whose red arm does not fail is ruled unearned, not passed. An arm that
    declines to verdict at all is not a reproduction.

  * An unmeasured check is never a pass. It prints as NOT_MEASURED, it is listed
    in the verdict file, and -Strict turns it into exit 3.

  * Step 0 exists because a rule that lives only in prose is not enforced.
    AGENTS.md told every lane to record the performance-gate reading in its
    receipt, and nothing read the receipts. The record gate is read-only and
    costs about 0.2s, so it runs FIRST and fails fast: a receipt that cannot
    say which machine state it was measured under is not evidence.

.PARAMETER SkipRecords
  Do not run the task-record gate. That step becomes not_measured - it is NOT
  a pass, and -Strict turns it into exit 3.

.PARAMETER E2e
  Also run the e2e budget tier (the 3 s live/VOD journey and the metric journeys).
  Off by default because it drives a real browser for ~4 minutes; every landing still
  runs the CI require-list (budgets:basic,feature_map,angles) and prints the other
  rails' verdicts. -E2e adds budgets:e2e, a registered rail with three measured rows
  from benchmarks/budgets.json, to that list. Measured 2026-11-26: the e2e rows used to parse the
  harness's own wall time against a 600 000 ms ceiling, so nothing ever ran them and
  the headline claim had no gate. They now read the journey number.

.PARAMETER Strict
  not_measured exits 3 instead of 0.

.PARAMETER Fast
  Skip every pytest step (probe + tsc + vitest, measured at about 56s). Only  # fail-fast-ok: a text mention of pytest, not a pytest invocation
  pytest is skipped: a half-run gate is not a green one. The law suite is NOT  # fail-fast-ok: a text mention of pytest, not a pytest invocation
  skipped by -Fast - it measured 13s, which is cheap enough that dropping it
  would buy nothing and cost the only step that can catch a guard that can
  no longer fail. Use -SkipLaws for that, and read what it costs: a skipped
  law is a not_measured law, never a passed one.

.PARAMETER SkipProbe
  Do not call the live app. The probe becomes not_measured - it is NOT a pass.

.PARAMETER SkipLaws
  Do not run the law suite. The law steps become not_measured - they are NOT
  passes. -Fast does NOT skip it (it now runs the laws on purpose, see
  .PARAMETER Fast); a gate half-run is not a green one.

.EXAMPLE
  pwsh -NoProfile -File scripts/verify.ps1

.EXAMPLE
  pwsh -NoProfile -File scripts/verify.ps1 -Strict

.NOTES
  Exit codes: 0 all pass · 1 something failed · 3 -Strict and something
  not_measured · 4 the runner itself could not run.
#>
[CmdletBinding()]
param(
  [switch]$Strict,
  [switch]$Fast,
  [switch]$SkipProbe,
  [switch]$SkipLaws,
  [switch]$SkipRecords,
  [switch]$SkipRevival,
  [switch]$E2e,
  [string]$Repo = '',
  [string]$Verdict = '',
  [string]$Api = 'http://127.0.0.1:7897',
  [double]$HealthBudgetMs = 1000,
  [double]$PreviewBudgetMs = 3000,
  # 1 minute, not 30: the gate takes ONE fresh sample per check and then grades
  # the window, so a 30-minute window folds in samples from PREVIOUS runs. That
  # is measured, not theoretical - a 4282ms sample taken while this box was busy
  # (vitest + a browser) failed a quiet run 20 minutes later, and the 1424s gap
  # between the two runs was reported as an "unreachable window" (over the 900s
  # floor) even though the app answered 200 throughout. The daemon keeps its own
  # 30-minute default; the gate grades what it just measured. Pass
  # -WindowMinutes 30 for the old behaviour.
  [double]$WindowMinutes = 1
)

$ErrorActionPreference = 'Stop'

$here = Split-Path -Parent $MyInvocation.MyCommand.Path

# Every native program this gate runs (python.exe, twice) goes through the one
# hidden launcher - a console program started from a host with no console
# allocates a VISIBLE one, which is the owner's "console windows keep painting".
. (Join-Path $here 'lib\HiddenProcess.ps1')

# Resolve the two caller-supplied paths to ABSOLUTE paths before anything reads
# them. A relative -Verdict used to depend on the caller's CWD, so the gate could
# write its verdict - and read node_modules - somewhere the caller never meant.
# ($here is already absolute: it comes from MyInvocation.)
function Resolve-AbsolutePath([string]$Path) {
  if ([System.IO.Path]::IsPathRooted($Path)) { return [System.IO.Path]::GetFullPath($Path) }
  return [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $Path))
}
$repoRoot = if ($Repo) { Resolve-AbsolutePath $Repo } else { Split-Path -Parent $here }
$verdictFile = if ($Verdict) { Resolve-AbsolutePath $Verdict } else { Join-Path $repoRoot 'tmp\verify-verdict.json' }
$python = 'C:\Program Files\Python311\python.exe'
if (-not (Test-Path $python)) {
  $python = (Get-Command python -ErrorAction SilentlyContinue).Source
}
if (-not $python) {
  Write-Output 'FATAL: no python interpreter found (looked for C:\Program Files\Python311\python.exe then PATH)'
  exit 4
}

# --------------------------------------------------------------------------
# PRECHECK 1 - one pytest at a time. The house rule, verbatim.
# --------------------------------------------------------------------------
$livePytest = @(Get-CimInstance Win32_Process -Filter "Name like '%python%'" |
  Where-Object { $_.CommandLine -match 'pytest' })  # fail-fast-ok: a text mention of pytest, not a pytest invocation
$livePytestExcludingSelf = @($livePytest | Where-Object {
  $_.CommandLine -notmatch 'verify_gate\.py|verify\.ps1'
})
$env:VODRIP_LIVE_PYTEST = $livePytestExcludingSelf.Count
Write-Output ("PRECHECK live pytest processes (excluding this gate): {0}" -f $livePytestExcludingSelf.Count)  # fail-fast-ok: a text mention of pytest, not a pytest invocation
foreach ($p in $livePytestExcludingSelf) {
  # Bounded output, and NOT via a pipe into a truncating cmdlet: a truncated
  # list here would hide the very process the guard exists to notice.
  $cmd = $p.CommandLine
  if ($cmd.Length -gt 160) { $cmd = $cmd.Substring(0, 160) + ' ...' }
  Write-Output ("  pid {0}  {1}  {2}" -f $p.ProcessId, $p.CreationDate, $cmd)
}
if ($livePytestExcludingSelf.Count -gt 0) {
  Write-Output 'PRECHECK backend suite will be NOT_MEASURED (skipped: another pytest is live). The gate does not fail for this.'  # fail-fast-ok: a text mention of pytest, not a pytest invocation
}

# --------------------------------------------------------------------------
# PRECHECK 2 - node_modules can exist and be empty.
# --------------------------------------------------------------------------
$nmPath = Join-Path $repoRoot 'node_modules'
$nmFiles = -1
if (Test-Path $nmPath) {
  # Counted, not probed. A directory that merely exists proves nothing: a prior
  # lane reported "884 FE tests passed" against an empty node_modules.
  $nmFiles = @(Get-ChildItem -LiteralPath $nmPath -Recurse -File -ErrorAction SilentlyContinue).Count
  Write-Output ("PRECHECK node_modules files: {0}" -f $nmFiles)
  if ($nmFiles -lt 500) {
    Write-Output 'PRECHECK node_modules looks empty; tsc and vitest will be NOT_MEASURED, not passes.'
  }
} else {
  Write-Output 'PRECHECK node_modules missing; tsc and vitest will be NOT_MEASURED, not passes.'
}
$env:VODRIP_NODE_MODULE_FILES = $nmFiles

# --------------------------------------------------------------------------
# STEP 0 - the task-record gate. Read-only, ~0.2s, and it runs FIRST: a receipt
# that cannot name the machine state it was measured under, or a MECHANICAL
# acceptance row with no runnable gate and no EXPECTED-RED control, is refused
# before any expensive step is allowed to lend it credibility.
# --------------------------------------------------------------------------
$recordsNotMeasured = $false
if ($SkipRecords) {
  Write-Output 'STEP 0 task-record gate: NOT_MEASURED (-SkipRecords). A skipped step is not a pass.'
  $recordsNotMeasured = $true
} else {
  $recordsGate = Join-Path $here 'task-resolver-gate.py'
  if (-not (Test-Path $recordsGate)) {
    Write-Output 'STEP 0 task-record gate: NOT_MEASURED (scripts/task-resolver-gate.py is missing).'
    $recordsNotMeasured = $true
  } else {
    $recordsLog = Join-Path (Split-Path -Parent $verdictFile) 'task-resolver-gate.out'
    # Native programs run through the one hidden launcher: `python.exe` is a
    # console program, and from a host without a console (agent shell, scheduled
    # task) it would allocate a visible one on the owner's desktop.
    $recordsRun = Invoke-HiddenNative -FilePath $python -Arguments @($recordsGate, '--repo', $repoRoot)
    Set-Content -LiteralPath $recordsLog -Value (@($recordsRun.Out, $recordsRun.Err) -join "`n") -Encoding UTF8
    $recordsExit = $recordsRun.Exit
    Get-Content $recordsLog
    if ($recordsExit -eq 0) {
      Write-Output 'STEP 0 task-record gate: PASS'
    } elseif ($recordsExit -eq 1) {
      Write-Output ("STEP 0 task-record gate: RED - a receipt cannot be closed (log {0})" -f $recordsLog)
      exit 1
    } else {
      Write-Output ("STEP 0 task-record gate: NOT_MEASURED (rc={0}, it could not judge the records; log {1})." -f $recordsExit, $recordsLog)
      $recordsNotMeasured = $true
    }
  }
}

# --------------------------------------------------------------------------
# STEP 1 - the revival rails. metric budgets (basic + subsystem), the feature
# map, the loop-friction ledger, the codeintel balance. AGENTS.md has claimed
# since 2026-11-26 that "the project gate runs metric budgets, blast-radius
# checks and feature_map_sync --gate", and until this block NOTHING invoked
# them: `rg -n 'feature_map_sync|metric-gate|budget-probe|revival-gate'
# scripts/verify.ps1` answered 0. A prose gate is the false green the owner's
# rules forbid, so the rails now run HERE, before the expensive gate, and a
# breach exits 2 without spending the preview probe.
# --------------------------------------------------------------------------
$revivalNotMeasured = $false
if ($SkipRevival) {
  Write-Output 'STEP 1 revival rails: NOT_MEASURED (-SkipRevival). A skipped step is not a pass.'
  $revivalNotMeasured = $true
} else {
  $revivalGate = Join-Path $here 'revival-gate.py'
  if (-not (Test-Path $revivalGate)) {
    Write-Output 'STEP 1 revival rails: NOT_MEASURED (scripts/revival-gate.py is missing).'
    $revivalNotMeasured = $true
  } else {
    $revivalLog = Join-Path (Split-Path -Parent $verdictFile) 'revival-gate.out'
    # CI require-list: the three rails a fresh runner can always judge. The other
    # rails still run and print their own verdict; a red/CANNOT non-required rail
    # is NOT-APPLICABLE, never PASS. -E2e adds the measured journeys rail.
    $revivalArgs = @($revivalGate, '--repo', $repoRoot,
                     '--require', 'budgets:basic,feature_map,angles')
    if ($E2e) { $revivalArgs += @('--add', 'budgets:e2e') }
    $revivalRun = Invoke-HiddenNative -FilePath $python -Arguments $revivalArgs
    Set-Content -LiteralPath $revivalLog -Value (@($revivalRun.Out, $revivalRun.Err) -join "`n") -Encoding UTF8
    $revivalExit = $revivalRun.Exit
    Get-Content $revivalLog
    if ($revivalExit -eq 0) {
      Write-Output 'STEP 1 revival rails: PASS'
    } elseif ($revivalExit -eq 2) {
      Write-Output ("STEP 1 revival rails: RED - a rail is red (log {0})" -f $revivalLog)
      exit 2
    } else {
      Write-Output ("STEP 1 revival rails: NOT_MEASURED (rc={0}, a rail could not be judged; log {1})." -f $revivalExit, $revivalLog)
      $revivalNotMeasured = $true
    }
  }
}

# --------------------------------------------------------------------------
# RUN the gate. Output to a file, exit code from the helper. Never pipe.
# --------------------------------------------------------------------------
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $verdictFile) | Out-Null
$stdoutLog = Join-Path (Split-Path -Parent $verdictFile) 'verify-gate.out'
$stderrLog = Join-Path (Split-Path -Parent $verdictFile) 'verify-gate.err'

$gateArgs = @(
  (Join-Path $here 'observability\verify_gate.py'),
  '--repo', $repoRoot,
  '--verdict', $verdictFile,
  '--api', $Api,
  '--health-budget-ms', $HealthBudgetMs,
  '--preview-budget-ms', $PreviewBudgetMs,
  '--window-minutes', $WindowMinutes
)
if ($Strict)    { $gateArgs += '--strict' }
if ($Fast)      { $gateArgs += '--fast' }
if ($SkipProbe) { $gateArgs += '--skip-probe' }
# --skip-laws: the law suite becomes not_measured. Never pass a skipped law.
if ($SkipLaws)  { $gateArgs += '--skip-laws' }

$gateRun = Invoke-HiddenNative -FilePath $python -Arguments $gateArgs
Set-Content -LiteralPath $stdoutLog -Value $gateRun.Out -Encoding UTF8
Set-Content -LiteralPath $stderrLog -Value $gateRun.Err -Encoding UTF8
$gateExit = $gateRun.Exit
Get-Content $stdoutLog
$errText = Get-Content $stderrLog -Raw -ErrorAction SilentlyContinue
if ($errText -and $errText.Trim().Length -gt 0) {
  Write-Output ''
  Write-Output '--- gate stderr ---'
  Write-Output $errText.Trim()
}
Write-Output ''
Write-Output ("verify.ps1: gate exit code {0} (stdout {1}, stderr {2})" -f $gateExit, $stdoutLog, $stderrLog)

# A not_measured record gate is never a pass. -Strict turns it into exit 3, the
# same code every other not_measured step produces.
if ($Strict -and ($recordsNotMeasured -or $revivalNotMeasured) -and $gateExit -eq 0) {
  Write-Output 'verify.ps1: NOT_MEASURED - a step did not judge its surface (task records or revival rails); -Strict exits 3.'
  exit 3
}

# Propagate the real code. This is the only exit path.
exit $gateExit
