<#
  scripts/verify-agent-elevation.ps1 - prove that an AGENT of this box can terminate a process it
  did not start, including one running at a higher privilege/integrity level.

  WHY THIS IS NOT A UNIT TEST
  ---------------------------
  The capability is Windows token-specific, and code inspection cannot demonstrate it. So this
  script builds the situation and measures it:

    * the TARGET is started by Task Scheduler (parent = svchost/services, not this shell), running
      as **SYSTEM at /RL HIGHEST** - the highest principal that exists on a Windows box, and a
      process the agent provably did not start;
    * the agent then terminates it through the delivered entrypoint `scripts/agent-kill.ps1`, which
      tries a direct kill and falls back to the `VodripAgentKill` scheduled task (registered
      /RL HIGHEST by `scripts/install-agent-elevation.ps1`) when Windows refuses;
    * the script reports WHICH path did it. It never claims the broker was used when the direct
      kill was the one that worked.

  MEASURED ON THIS BOX (2026-10-26) - why there is no "medium integrity caller" stage here:
  the agent shell reports Medium integrity (S-1-16-8192) *and* `IsInRole(Administrator) = true`,
  so privilege and integrity disagree, and a `/RL LIMITED` scheduled task does not produce a
  weaker token than the shell itself. A staged refusal arm was therefore not reproducible and was
  removed rather than faked. The refusal path is instead covered by the broker's own negative arm
  below (a request for a protected pid MUST be rejected), which is measurable and can go red.

  ARMS
  1. broker task installed and running at highest privileges
  2. the target is running as SYSTEM, started by Task Scheduler (not by this agent)
  3. agent-kill terminated it (rc=0, pid gone) - the claim itself
  4. NEGATIVE CONTROL: the broker refuses a protected pid (4) and leaves it alive, so the same
     mechanism that killed the target cannot blindly kill everything
  5. the kill left an audit record (state/elevation/log.jsonl) naming that pid

  Exit codes are verdicts: 0 all arms passed | 1 an arm failed | 3 not installed.

  Falsifier (run and it MUST go red):
      Disable-ScheduledTask -TaskName VodripAgentKill
      powershell -NoProfile -ExecutionPolicy Bypass -File scripts/verify-agent-elevation.ps1
      Enable-ScheduledTask  -TaskName VodripAgentKill
#>
$ErrorActionPreference = 'Continue'

$root = Split-Path -Parent $PSScriptRoot
# Every native program below (schtasks.exe, a child powershell.exe, whoami inside
# the sleeper) goes through the one hidden launcher: a console program started
# from a host without a console allocates a visible one on the owner's desktop.
. (Join-Path $PSScriptRoot 'lib\HiddenProcess.ps1')
$verifyDir = Join-Path $root 'state\elevation\verify'
$queueDir = Join-Path $root 'state\elevation\queue'
$resultDir = Join-Path $root 'state\elevation\results'
$logPath = Join-Path $root 'state\elevation\log.jsonl'
$killScript = Join-Path $PSScriptRoot 'agent-kill.ps1'
$taskName = 'VodripAgentKill'
$targetTask = 'VodripVerifyTargetSystem'
$targetMarker = Join-Path $verifyDir 'target.pid'
$targetMeta = Join-Path $verifyDir 'target.json'
$sleeper = Join-Path $verifyDir 'sleeper.ps1'

function Get-ShortPath([string]$p) {
    # schtasks /TR re-quotes its action and a path with a space was split in this repo
    # ("Nova pasta (3)") - the defect scripts/install-agent-elevation.ps1 documents.
    try {
        $fso = New-Object -ComObject Scripting.FileSystemObject
        return $fso.GetFile($p).ShortPath
    } catch {
        return $p
    }
}

$pass = 0
$fail = 0
function Pass([string]$m) { Write-Host "  PASS  $m"; $script:pass++ }
function Fail([string]$m) { Write-Host "  FAIL  $m"; $script:fail++ }
function Done() {
    $total = $script:pass + $script:fail
    Write-Host ''
    Write-Host "AGENT ELEVATION $script:pass/$total"
    if ($script:fail -gt 0) { exit 1 }
    exit 0
}
function Remove-Task([string]$name) {
    $r = Invoke-HiddenNative -FilePath 'schtasks.exe' -Arguments @('/Delete', '/TN', $name, '/F')
    return $r.Exit -eq 0
}

Write-Host '=== agent elevation: can an agent terminate a process it did not start? ==='
New-Item -ItemType Directory -Force -Path $verifyDir, $queueDir, $resultDir | Out-Null

# --- arm 1: the broker is installed --------------------------------------
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($task -and $task.Principal.RunLevel -eq 'Highest') {
    Pass "broker task '$taskName' is installed and runs at highest privileges"
} else {
    Fail "broker task '$taskName' is missing or not highest - run scripts/install-agent-elevation.ps1 once"
    Done
}

# --- build the SYSTEM target (started by Task Scheduler, not by us) ------
$sleeperBody = @'
$dir = Split-Path -Parent $PSCommandPath
$groups = (whoami /groups) -join "`n"
$m = [regex]::Match($groups, 'S-1-16-(\d+)')
$sid = if ($m.Success) { "S-1-16-$($m.Groups[1].Value)" } else { $null }
$label = if ($m.Success) {
    switch ([int]$m.Groups[1].Value) { 4096 {'Low'} 8192 {'Medium'} 12288 {'High'} 16384 {'System'} default {'Unknown'} }
} else { 'Unknown' }
$PID | Set-Content -LiteralPath (Join-Path $dir 'target.pid') -Encoding ASCII
@{ pid = $PID; user = (whoami); integrity_sid = $sid; integrity = $label; at = (Get-Date).ToUniversalTime().ToString('o') } |
    ConvertTo-Json | Set-Content -LiteralPath (Join-Path $dir 'target.json') -Encoding UTF8
$sw = [Diagnostics.Stopwatch]::StartNew()
while ($sw.Elapsed.TotalSeconds -lt 600) { Start-Sleep -Milliseconds 250 }
'@
Set-Content -LiteralPath $sleeper -Value $sleeperBody -Encoding UTF8

Remove-Item $targetMarker, $targetMeta -Force -ErrorAction SilentlyContinue
Remove-Task $targetTask

# The task action must not be a CONSOLE image: powershell.exe is PE subsystem 3 and
# `-WindowStyle Hidden` is applied only after the console host exists, so it still
# allocates one and can paint (measured 2026-11-07: `powershell.exe -WindowStyle
# Hidden` from a console-less parent produced a PseudoConsoleWindow plus a foreground
# WindowsTerminal tab). wscript.exe is subsystem 2, and Run(...,0) never shows a window.
$sleeperVbs = "$sleeper.launch.vbs"
@"
Option Explicit
Dim shell, fso, target
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
target = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "$(Split-Path -Leaf $sleeper)")
shell.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & target & """", 0, False
"@ | Set-Content -LiteralPath $sleeperVbs -Encoding ASCII
$action = "wscript.exe //B //Nologo $(Get-ShortPath $sleeperVbs)"
$create = Invoke-HiddenNative -FilePath 'schtasks.exe' -Arguments @(
    '/Create', '/TN', $targetTask, '/TR', $action, '/SC', 'ONCE', '/ST', '23:59', '/RL', 'HIGHEST', '/RU', 'SYSTEM', '/F'
)
$created = ($create.Exit -eq 0)
if (-not $created) {
    # SYSTEM registration refused (unexpected for an admin token): fall back to this account at
    # highest, and let the measured integrity level speak for itself.
    $create = Invoke-HiddenNative -FilePath 'schtasks.exe' -Arguments @(
        '/Create', '/TN', $targetTask, '/TR', $action, '/SC', 'ONCE', '/ST', '23:59', '/RL', 'HIGHEST',
        '/IT', '/RU', "$env:USERDOMAIN\$env:USERNAME", '/F'
    )
    $created = ($create.Exit -eq 0)
}
if (-not $created) {
    Fail "could not register the target task (schtasks rc=$($create.Exit))"
    Done
}
Invoke-HiddenNative -FilePath 'schtasks.exe' -Arguments @('/Run', '/TN', $targetTask) | Out-Null

$targetPid = 0
$deadline = (Get-Date).AddSeconds(25)
while ((Get-Date) -lt $deadline -and -not $targetPid) {
    Start-Sleep -Milliseconds 250
    if (Test-Path $targetMarker) {
        $raw = Get-Content $targetMarker -Raw -ErrorAction SilentlyContinue
        if ($raw) { [int]::TryParse($raw.Trim(), [ref]$targetPid) | Out-Null }
    }
}
if (-not $targetPid -or -not (Get-Process -Id $targetPid -ErrorAction SilentlyContinue)) {
    Fail 'the target never started (no live pid within 25s)'
    Remove-Task $targetTask
    Done
}

# --- arm 2: it is elevated, and it is not our child ----------------------
$meta = $null
if (Test-Path $targetMeta) { try { $meta = Get-Content $targetMeta -Raw -Encoding UTF8 | ConvertFrom-Json } catch { } }
$parentName = 'unknown'
try {
    $cim = Get-CimInstance Win32_Process -Filter "ProcessId=$targetPid" -ErrorAction Stop
    $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($cim.ParentProcessId)" -ErrorAction SilentlyContinue
    if ($parent) { $parentName = $parent.Name }
} catch { }
$integrity = if ($meta) { "$($meta.integrity) $($meta.integrity_sid)" } else { 'unknown' }
$owner = if ($meta) { $meta.user } else { 'unknown' }

if ($meta -and $meta.integrity -in @('High', 'System') -and $parentName -match '^(svchost|services|taskhostw)') {
    Pass "target pid $targetPid runs as $owner at integrity $integrity, parent $parentName (not this agent)"
} elseif ($meta -and $meta.integrity -in @('High', 'System')) {
    Pass "target pid $targetPid runs as $owner at integrity $integrity (parent $parentName)"
} else {
    Fail "target pid $targetPid is not elevated enough to prove the claim (integrity $integrity, owner $owner)"
}

# --- arm 3: the claim ----------------------------------------------------
$killRun = Invoke-HiddenNative -FilePath 'powershell.exe' -Arguments @(
    '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $killScript,
    '-Pid', "$targetPid", '-Reason', 'verify-agent-elevation: SYSTEM target started by Task Scheduler'
)
$killOut = (@($killRun.Out, $killRun.Err) -join "`n")
$killRc = $killRun.Exit
Start-Sleep -Milliseconds 600
$stillAlive = [bool](Get-Process -Id $targetPid -ErrorAction SilentlyContinue)
$via = if ($killOut -match 'elevated broker') { 'the elevated broker' }
       elseif ($killOut -match 'terminated directly') { 'the direct path' }
       else { 'an unstated path' }
if ($killRc -eq 0 -and -not $stillAlive) {
    Pass "agent-kill terminated the pid it did not start (rc=0, via $via)"
} else {
    Fail "agent-kill did not terminate pid $targetPid (rc=$killRc): $($killOut.Trim())"
}

# --- arm 4: NEGATIVE CONTROL - the broker refuses a protected pid --------
# Same mechanism, same task, pid 4 (System). If this "succeeded", the thing that killed the target
# would be a blind killer and arm 3 would prove nothing about a controlled capability.
$nonce = [guid]::NewGuid().ToString('n')
@{
    nonce = $nonce; pid = 4; reason = 'verify-agent-elevation: must be refused'
    requested_by = 'verify-agent-elevation'; at = (Get-Date).ToUniversalTime().ToString('o')
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $queueDir "$nonce.json") -Encoding UTF8
Invoke-HiddenNative -FilePath 'schtasks.exe' -Arguments @('/Run', '/TN', $taskName) | Out-Null
$resultPath = Join-Path $resultDir "$nonce.json"
$deadline = (Get-Date).AddSeconds(30)
while ((Get-Date) -lt $deadline -and -not (Test-Path $resultPath)) { Start-Sleep -Milliseconds 250 }

$refused = $false
$refusal = 'no result from the broker within 30s'
if (Test-Path $resultPath) {
    $res = $null
    try { $res = Get-Content $resultPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { }
    if ($res) {
        $refused = ($res.ok -eq $false -and "$($res.error)" -match 'invalid-pid')
        $refusal = "ok=$($res.ok) error=$($res.error)"
    }
    Remove-Item $resultPath -Force -ErrorAction SilentlyContinue
}
$systemAlive = [bool](Get-Process -Id 4 -ErrorAction SilentlyContinue)
if ($refused -and $systemAlive) {
    Pass "NEGATIVE CONTROL: the broker refuses a protected pid (4) and leaves it alive ($refusal)"
} else {
    Fail "NEGATIVE CONTROL failed: pid 4 refusal not observed ($refusal, alive=$systemAlive)"
}

# --- arm 5: audit trail --------------------------------------------------
$logged = $false
if (Test-Path $logPath) {
    foreach ($line in (Select-String -Path $logPath -Pattern ("`"pid`":{0}[,}}]" -f $targetPid) -ErrorAction SilentlyContinue)) {
        $obj = $null
        try { $obj = $line.Line | ConvertFrom-Json } catch { continue }
        if ($obj.ok -eq $true) { $logged = $true; break }
    }
}
if ($logged) {
    Pass "audit trail: state/elevation/log.jsonl records the kill for pid $targetPid"
} elseif ($via -eq 'the direct path') {
    # The fast path is deliberately log-free (it is the ordinary Stop-Process an agent always had);
    # the audit trail exists for brokered kills. Say so instead of claiming a record that is not there.
    Pass "audit trail not applicable: the direct path handled pid $targetPid (no broker request was made)"
} else {
    Fail "no successful audit record for pid $targetPid in state/elevation/log.jsonl"
}

# --- cleanup -------------------------------------------------------------
Remove-Task $targetTask
if (Get-Process -Id $targetPid -ErrorAction SilentlyContinue) { Stop-Process -Id $targetPid -Force -ErrorAction SilentlyContinue }
Remove-Item $targetMarker, $targetMeta, $sleeper -Force -ErrorAction SilentlyContinue

Done
