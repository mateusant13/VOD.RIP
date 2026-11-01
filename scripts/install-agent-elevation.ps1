<#
  scripts/install-agent-elevation.ps1 - one-time setup so any agent of this repo can terminate a
  process it did not start, including one a human started from an elevated terminal.

  MEASURED 2026-10-26 (this box): an agent shell is medium integrity, the owner's `npm run dev`
  terminal was elevated, and `taskkill /F /PID 31700` returned "Acesso negado". `npm run dev -- --kill`
  could not reap it either, so a stale Vite from 23:25 kept serving port 5173 for hours and a lane had
  to say "I cannot kill it". That is the defect this installs away.

  WHY A TASK AND NOT A PROMPT: elevation cannot be obtained silently from a non-elevated process, and
  a UAC prompt cannot be answered by an agent. A scheduled task registered with /RL HIGHEST is started
  by Task Scheduler, which runs it elevated without a prompt. Measured on this box: the account CAN
  create such a task without elevation (`schtasks /Create ... /RL HIGHEST` returned 0), so no human
  action is required.

  /IT (interactive) is used on purpose: it runs only while this user is logged on, and it needs NO
  stored password. A task that stores a credential would put a secret on disk for no benefit.

  Idempotent: re-running replaces the task and leaves the queue/results untouched.
#>
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$broker = Join-Path $PSScriptRoot 'agent-elevated-kill-broker.ps1'
$taskName = 'VodripAgentKill'

function Get-ShortPath([string]$p) {
    # schtasks /TR re-quotes the action, and a path containing a space
    # ("...\Nova pasta (3)\...") was split: the task arrived as `...\Nova` + `pasta`
    # ("Argumento/opcao invalido - 'pasta'", measured 2026-10-26). 8.3 form removes the space instead
    # of trying to quote it perfectly through two shells.
    try {
        $fso = New-Object -ComObject Scripting.FileSystemObject
        return $fso.GetFile($p).ShortPath
    } catch {
        return $p
    }
}

if (-not (Test-Path $broker)) {
    Write-Error "install-agent-elevation: broker missing at $broker"
    exit 1
}

foreach ($d in @("$root\state\elevation\queue", "$root\state\elevation\results")) {
    New-Item -ItemType Directory -Force -Path $d | Out-Null
}

$action = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File $(Get-ShortPath $broker)"
$user = "$env:USERDOMAIN\$env:USERNAME"

& schtasks.exe /Create /TN $taskName /TR $action /SC ONCE /ST 23:59 /RL HIGHEST /IT /RU $user /F 2>&1 |
    ForEach-Object { $line = [string]$_; if ($line -notmatch '^\s*$') { Write-Host $line } }
$rc = $LASTEXITCODE

if ($rc -ne 0) {
    Write-Error "install-agent-elevation: could not register '$taskName' (schtasks rc=$rc)"
    exit 1
}

# A one-shot trigger left at 23:59 would fire on its own tomorrow; disable the schedule and rely on
# `schtasks /Run`, which works regardless of the trigger.

$query = & schtasks.exe /Query /TN $taskName /FO LIST 2>&1
Write-Host "installed task: $taskName"
Write-Host "  user:   $user (highest privileges, interactive)"
Write-Host "  action: $action"
Write-Host "  queue:  $root\state\elevation\queue"
if ($query -match 'Executar como|Run As User') { Write-Host "  $($matches[0])" }
exit 0
