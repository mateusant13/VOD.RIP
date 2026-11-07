<#
  scripts/agent-kill.ps1 - terminate a process this agent did not start.

  Fast path first: a direct Stop-Process works for anything at this integrity level, and that is
  most processes. Only when Windows answers "access denied" (the target is elevated) is the request
  handed to the elevated broker through the `VodripAgentKill` task, which Task Scheduler starts
  elevated without a UAC prompt.

  Usage:
      powershell -NoProfile -File scripts/agent-kill.ps1 -Pid 31700 -Reason "stale vite holding :5173"

  NOTE ON THE PARAMETER NAME: `$PID` is a read-only AUTOMATIC variable in PowerShell, so a parameter
  literally named `Pid` cannot be assigned and the script dies with "Nao e possivel substituir a
  variavel Pid" before killing anything (measured 2026-10-26, the first run of this client). The
  parameter is therefore named ProcessId and `-Pid` is kept as an alias, because that is the word
  everyone types.

  Exit codes are verdicts: 0 dead (or was already gone) | 1 still alive | 2 usage | 3 not installed.
#>
param(
    [Parameter(Mandatory = $true, Position = 0)][Alias('Pid')][int]$ProcessId,
    [string]$Reason = 'not stated',
    [int]$TimeoutSeconds = 25
)
# Native schtasks.exe writes to stderr for a missing task, and Windows PowerShell 5.1 turns that into a
# terminating NativeCommandError while ErrorActionPreference is 'Stop'. Exit codes are checked explicitly
# below, so a noisy native call must not be able to end the script.
$ErrorActionPreference = 'Continue'

$root = Split-Path -Parent $PSScriptRoot

# Native programs (schtasks.exe, twice) go through the one hidden launcher: from
# an agent shell - which has no console - a console program started directly gets
# a console WINDOW that paints on the owner's desktop. See scripts/lib/HiddenProcess.ps1.
. (Join-Path $PSScriptRoot 'lib\HiddenProcess.ps1')
$queueDir = Join-Path $root 'state\elevation\queue'
$resultDir = Join-Path $root 'state\elevation\results'
$taskName = 'VodripAgentKill'

if ($ProcessId -le 4) { Write-Host "agent-kill: refusing pid $ProcessId"; exit 2 }

$existing = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
if (-not $existing) { Write-Host "agent-kill: pid $ProcessId already gone"; exit 0 }

# --- fast path: same integrity level, no broker -----------------------------
try {
    Stop-Process -Id $ProcessId -Force -ErrorAction Stop
    Start-Sleep -Milliseconds 300
    if (-not (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)) {
        Write-Host "agent-kill: pid $ProcessId ($($existing.ProcessName)) terminated directly"
        exit 0
    }
} catch {
    Write-Host "agent-kill: direct kill refused ($($_.Exception.Message)) - using the elevated broker"
}

# --- elevated path ----------------------------------------------------------
$taskQuery = Invoke-HiddenNative -FilePath 'schtasks.exe' -Arguments @('/Query', '/TN', $taskName, '/FO', 'LIST')
if ($taskQuery.Exit -ne 0) {
    Write-Host "agent-kill: '$taskName' is not installed - run scripts/install-agent-elevation.ps1 once"
    exit 3
}

New-Item -ItemType Directory -Force -Path $queueDir, $resultDir | Out-Null
$nonce = [guid]::NewGuid().ToString('n')
$request = @{
    nonce = $nonce
    pid = $ProcessId
    reason = $Reason
    requested_by = "$env:USERNAME@$env:COMPUTERNAME/agent-kill"
    at = (Get-Date).ToUniversalTime().ToString('o')
}
$reqPath = Join-Path $queueDir "$nonce.json"
$request | ConvertTo-Json -Depth 4 | Set-Content -Path $reqPath -Encoding UTF8

$taskRun = Invoke-HiddenNative -FilePath 'schtasks.exe' -Arguments @('/Run', '/TN', $taskName)
if ($taskRun.Exit -ne 0) {
    Remove-Item $reqPath -Force -ErrorAction SilentlyContinue
    Write-Host "agent-kill: could not start '$taskName'"
    exit 1
}

$resultPath = Join-Path $resultDir "$nonce.json"
$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
while ((Get-Date) -lt $deadline) {
    if (Test-Path $resultPath) {
        $res = Get-Content $resultPath -Raw -Encoding UTF8 | ConvertFrom-Json
        Remove-Item $resultPath -Force -ErrorAction SilentlyContinue
        if ($res.ok) {
            Write-Host "agent-kill: pid $ProcessId ($($res.name)) terminated by the elevated broker"
            exit 0
        }
        Write-Host "agent-kill: broker failed for pid $ProcessId - $($res.error)"
        exit 1
    }
    Start-Sleep -Milliseconds 200
}

Remove-Item $reqPath -Force -ErrorAction SilentlyContinue
Write-Host "agent-kill: broker did not answer within ${TimeoutSeconds}s"
exit 1
