<#
  scripts/agent-elevated-kill-broker.ps1 - the elevated half of agent process reaping.

  Runs ONLY as the Task Scheduler action of `VodripAgentKill` (created by
  scripts/install-agent-elevation.ps1 with /RL HIGHEST). Task Scheduler starts it elevated without a
  UAC prompt, which is the whole point: a non-elevated agent shell cannot terminate a process that a
  user started from an elevated terminal (measured 2026-10-26: `taskkill /F /PID 31700` ->
  "Acesso negado" while the caller was medium integrity and the target high integrity).

  DELIBERATE LIMIT - this broker can do exactly ONE thing: terminate a PID. It is not a general
  command runner. A queue file is data, and data cannot be argued with, so the blast radius has to be
  structural: no arguments beyond a pid, no shell, no script path, nothing that could be composed
  into something else. Anyone who can write a request file can kill a process as this user - that is
  the granted capability, stated plainly rather than hidden.

  Protocol (all under <repo>/state/elevation):
    queue/<nonce>.json    {nonce, pid, reason, requested_by, at}   written by scripts/agent-kill.ps1
    results/<nonce>.json  {nonce, pid, ok, name, error, at}        written here, one per request
    log.jsonl             append-only: every request and its outcome
#>
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$queueDir = Join-Path $root 'state\elevation\queue'
$resultDir = Join-Path $root 'state\elevation\results'
$logPath = Join-Path $root 'state\elevation\log.jsonl'
foreach ($d in @($queueDir, $resultDir)) {
    New-Item -ItemType Directory -Force -Path $d | Out-Null
}

function Write-Result($nonce, $payload) {
    $tmp = Join-Path $resultDir (".$nonce.tmp")
    $final = Join-Path $resultDir ("$nonce.json")
    $payload | ConvertTo-Json -Depth 5 | Set-Content -Path $tmp -Encoding UTF8
    Move-Item -Path $tmp -Destination $final -Force
}

function Write-Log($entry) {
    $line = ($entry | ConvertTo-Json -Compress -Depth 5)
    Add-Content -Path $logPath -Value $line -Encoding UTF8
}

# Only one broker at a time: a second trigger while the first is running must not fight it.
$mutex = New-Object System.Threading.Mutex($false, 'Global\VodripAgentKillBroker')
if (-not $mutex.WaitOne(5000)) {
    Write-Log @{ at = (Get-Date).ToUniversalTime().ToString('o'); event = 'broker-busy' }
    exit 0
}

try {
    $requests = @(Get-ChildItem -Path $queueDir -Filter '*.json' -File -ErrorAction SilentlyContinue |
                 Sort-Object LastWriteTimeUtc)
    foreach ($req in $requests) {
        $payload = $null
        try {
            $payload = Get-Content -Path $req.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
        } catch {
            Write-Result ([IO.Path]::GetFileNameWithoutExtension($req.Name)) @{
                ok = $false; error = 'unreadable-request'; at = (Get-Date).ToUniversalTime().ToString('o')
            }
            Remove-Item $req.FullName -Force -ErrorAction SilentlyContinue
            continue
        }

        # Structural validation: a positive integer pid and nothing else is taken on faith.
        $pidValue = 0
        if (-not [int]::TryParse([string]$payload.pid, [ref]$pidValue) -or $pidValue -le 4) {
            Write-Result ([string]$payload.nonce) @{
                ok = $false; pid = $payload.pid; error = 'invalid-pid'; at = (Get-Date).ToUniversalTime().ToString('o')
            }
            Write-Log @{ at = (Get-Date).ToUniversalTime().ToString('o'); event = 'rejected'; pid = $payload.pid; reason = $payload.reason }
            Remove-Item $req.FullName -Force -ErrorAction SilentlyContinue
            continue
        }

        $name = $null; $ok = $false; $errorText = $null
        try {
            $proc = Get-Process -Id $pidValue -ErrorAction Stop
            $name = $proc.ProcessName
            Stop-Process -Id $pidValue -Force -ErrorAction Stop
            $ok = $true
        } catch {
            $errorText = $_.Exception.Message
        }

        $at = (Get-Date).ToUniversalTime().ToString('o')
        Write-Result ([string]$payload.nonce) @{ ok = $ok; pid = $pidValue; name = $name; error = $errorText; at = $at }
        Write-Log @{
            at = $at; event = 'kill'; pid = $pidValue; name = $name; ok = $ok; error = $errorText
            reason = $payload.reason; requested_by = $payload.requested_by
        }
        Remove-Item $req.FullName -Force -ErrorAction SilentlyContinue
    }
} finally {
    $mutex.ReleaseMutex() | Out-Null
    $mutex.Dispose()
}
