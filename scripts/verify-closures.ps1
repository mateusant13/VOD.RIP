<#
.SYNOPSIS
    Re-execute every closure claim against THIS tree and print a receipt.

.DESCRIPTION
    `.opencode/complaints-closure.md` is only a claim; `closure-gate.mjs` is the
    falsifier — it re-runs the first backticked command of every section and
    requires rc 0 plus the quoted substring.

    Two ways to get a FALSE GREEN, both observed in this repo:

      1. THE CACHE. The gate caches its verdict keyed on the SHA of the closure
         FILE. Meant as a cheap shortcut, it means: edit `backend/run.py` (the
         subject of C6) after a green run, and the next call answers
         "CACHED GREEN" without executing anything — a green that describes a
         tree that no longer exists. (Same class as the manager's 2026-10-22
         finding: CACHED GREEN returned for a file with 5 open items.)
      2. THE QUOTE. A number copied from an earlier run, with no instrument and
         no date, is an opinion with a shelf life.

    So this wrapper always drops the cache, re-executes, and prints the tree it
    ran against (HEAD + worktree fingerprint) next to the verdict. If the
    fingerprint in the receipt does not match your tree, the receipt is older
    than your edits and proves nothing.

    It deliberately does NOT pass --ignore-pause: the owner's pause is a real
    boundary, and a wrapper that bypasses it is how a lane runs tests during a
    freeze. The pause check's rc 7 is reported as PAUSED, not as failure.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts/verify-closures.ps1
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts/verify-closures.ps1 -MaxSeconds 300
#>
param(
    [string]$Dir = (Split-Path -Parent $PSScriptRoot),
    [int]$MaxSeconds = 600
)

$ErrorActionPreference = 'Stop'
# Every native program below (git, node) goes through the one hidden launcher: a
# console program started from a host with no console allocates a visible one.
. (Join-Path $PSScriptRoot 'lib\HiddenProcess.ps1')
$gate = 'I:\!manager\tools\closure-gate.mjs'

if (-not (Test-Path $gate)) {
    # $gate lives in the manager repo (I:/!manager), not in this one, so a
    # checkout or worktree without that drive cannot run the anti-stale-green
    # step at all. Name the missing path AND its owner: an exit that says only
    # "missing" sends the reader looking in the wrong repository.
    Write-Host ("MISSING gate: {0} — it is owned by I:/!manager/tools (not part of this repo); " -f $gate) -NoNewline -ForegroundColor Red
    Write-Host "run this from a host that has the I: drive, or skip the closure check." -ForegroundColor Red
    exit 3
}
$doc = Join-Path $Dir '.opencode/complaints-closure.md'
if (-not (Test-Path $doc)) {
    Write-Host "MISSING closure record: $doc" -ForegroundColor Red
    exit 3
}

# --- the tree the verdict will describe -------------------------------------
$headRun = Invoke-HiddenNative -FilePath 'git' -Arguments @('-C', $Dir, 'rev-parse', '--short', 'HEAD')
$head = $headRun.Out.Trim()
if ($headRun.Exit -ne 0 -or -not $head) { $head = 'no-git' }
$statusRun = Invoke-HiddenNative -FilePath 'git' -Arguments @('-C', $Dir, 'status', '--porcelain=v1')
$status = @($statusRun.Out -split "`r?`n" | Where-Object { $_ -ne '' })
$dirtyCount = ($status | Where-Object { $_ }).Count
$sha = [System.Security.Cryptography.SHA256]::Create()
$fpBytes = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes(($status -join "`n")))
$fp = -join ($fpBytes[0..7] | ForEach-Object { $_.ToString('x2') })
$docHash = (Get-FileHash -Algorithm SHA256 -Path $doc).Hash.Substring(0, 16).ToLower()

# --- always re-execute ------------------------------------------------------
$cache = Join-Path $Dir '.opencode/.closure-gate.json'
$hadCache = Test-Path $cache
if ($hadCache) { Remove-Item $cache -Force -ErrorAction SilentlyContinue }

$sw = [System.Diagnostics.Stopwatch]::StartNew()
$gateRun = Invoke-HiddenNative -FilePath 'node' -Arguments @($gate, '--dir', $Dir, '--max-seconds', "$MaxSeconds")
$output = @((@($gateRun.Out, $gateRun.Err) -join "`n") -split "`r?`n" | Where-Object { $_ -ne '' })
$rc = $gateRun.Exit
$sw.Stop()

$claimsOk = @($output | Where-Object { $_ -match '^RE-RAN OK:' }).Count
$claimsBad = @($output | Where-Object { $_ -match '^\s+- "' }).Count
$verdictLine = $output | Where-Object { $_ -match '^(CLOSED|NOT CLOSED|PAUSED|MISSING|RACING|FORM OK)' } | Select-Object -Last 1

Write-Host ''
Write-Host '================ CLOSURE RECEIPT ================'
Write-Host ("tree        HEAD {0}  worktree {1} ({2} path(s) modified)" -f $head, $fp, $dirtyCount)
Write-Host ("closure     sha256 {0}  (cache {1} before this run)" -f $docHash, $(if ($hadCache) { 'dropped' } else { 'absent' }))
Write-Host ("executed    {0:N1}s, budget {1}s, {2} claim(s) re-ran OK, {3} failed" -f $sw.Elapsed.TotalSeconds, $MaxSeconds, $claimsOk, $claimsBad)
Write-Host ("verdict     rc={0} {1}" -f $rc, $verdictLine)
Write-Host '================================================='
Write-Host ''

if ($rc -eq 7) {
    Write-Host 'PAUSED by the owner (manager-owned PAUSED.json). The claims were NOT re-executed.' -ForegroundColor Yellow
} elseif ($rc -ne 0) {
    $output | Where-Object { $_ -notmatch '^RE-RAN OK:' } | Select-Object -Last 20 | ForEach-Object { Write-Host $_ }
}
exit $rc
