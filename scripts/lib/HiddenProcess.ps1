<#
  scripts/lib/HiddenProcess.ps1 - the ONE way a script in this repo starts a
  native program.

  WHY (owner complaint 2026-11-07, third of the day): a console program started
  from a host that has no console - a scheduled task, a `pythonw.exe`, an agent
  shell - gets a brand new console, and a console is a WINDOW on the owner's
  desktop. Measured: `cmd /c G:\Temp\rht-*.cmd` under a `pythonw.exe` host flashed
  an `Xaml_WindowedPopupClass` window for 4.09 s.

  `CreateNoWindow = $true` + `UseShellExecute = $false` is the flag that forbids
  it. Doing that once, here, is the difference between a rule and a habit: a
  per-call-site flag drifts (this repo already had one script doing it correctly
  and four that did not).

  Deliberately no `Invoke-Expression`, no `cmd /c`, no string command line the
  caller builds: `ConvertTo-WinArgList` quotes the argv the way
  CreateProcess/CommandLineToArgvW expect, so a path with a space
  ("...\Nova pasta (3)\...") survives without a shell in the middle.

  Usage (dot-source from the script's own directory):
      . (Join-Path $PSScriptRoot 'lib/HiddenProcess.ps1')
      $r = Invoke-HiddenNative -FilePath 'schtasks.exe' -Arguments @('/Query','/TN',$name)
      if ($r.Exit -ne 0) { ... }

  Returns [pscustomobject]@{ Exit; Out; Err; TimedOut; Error } - always; never
  throws on a non-zero exit, because every caller in this repo judges $Exit.
#>

function ConvertTo-WinArgList {
    param([string[]]$Arguments = @())
    $sb = New-Object System.Text.StringBuilder
    $first = $true
    foreach ($a in $Arguments) {
        if ($null -eq $a) { $a = '' }
        if (-not $first) { [void]$sb.Append(' ') }
        $first = $false
        if ($a -ne '' -and $a -notmatch '[\s"]') { [void]$sb.Append($a); continue }
        [void]$sb.Append('"')
        $backslashes = 0
        foreach ($c in $a.ToCharArray()) {
            if ($c -eq '\') { $backslashes++; continue }
            if ($c -eq '"') {
                [void]$sb.Append(('\' * (2 * $backslashes + 1)) + '"')
                $backslashes = 0
                continue
            }
            if ($backslashes -gt 0) { [void]$sb.Append('\' * $backslashes); $backslashes = 0 }
            [void]$sb.Append($c)
        }
        if ($backslashes -gt 0) { [void]$sb.Append('\' * (2 * $backslashes)) }
        [void]$sb.Append('"')
    }
    $sb.ToString()
}

function Invoke-HiddenNative {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [string]$WorkingDirectory,
        # 0 = wait forever. Anything else kills the tree at the deadline and
        # reports TimedOut (never a fabricated exit code).
        [int]$TimeoutMs = 0,
        # Stream the child's output straight to this console instead of capturing
        # it. Same suppression of a new window; for long builds, where buffering
        # five minutes of progress and printing it at the end is not a trade
        # anyone wants.
        [switch]$InheritIO
    )

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.Arguments = ConvertTo-WinArgList -Arguments $Arguments
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    if (-not $InheritIO) {
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.RedirectStandardInput = $true
    }
    if ($WorkingDirectory) { $psi.WorkingDirectory = $WorkingDirectory }

    try {
        $proc = [System.Diagnostics.Process]::Start($psi)
    } catch {
        return [pscustomobject]@{ Exit = -1; Out = ''; Err = "$($_.Exception.Message)"; TimedOut = $false; Error = $true }
    }

    # Both streams must be drained CONCURRENTLY: reading one to the end while the
    # other fills its 4 KB pipe buffer deadlocks the child, which then looks like
    # a hung program instead of a full log.
    $outTask = $null
    $errTask = $null
    if (-not $InheritIO) {
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
    }
    $timedOut = $false
    if ($TimeoutMs -gt 0) {
        if (-not $proc.WaitForExit($TimeoutMs)) {
            $timedOut = $true
            try { $proc.Kill($true) } catch { }
            try { $proc.WaitForExit(2000) | Out-Null } catch { }
        }
    } else {
        $proc.WaitForExit()
    }
    $exit = if ($timedOut) { -1 } else { $proc.ExitCode }
    return [pscustomobject]@{
        Exit     = $exit
        Out      = $(if ($outTask -and $outTask.Wait(5000)) { $outTask.Result } else { '' })
        Err      = $(if ($errTask -and $errTask.Wait(5000)) { $errTask.Result } else { '' })
        TimedOut = $timedOut
        Error    = $false
    }
}

function Invoke-HiddenBatch {
    <#
      Run a command LINE through cmd.exe - needed for the .cmd shims on PATH
      (npm.cmd, npx.cmd, tsc.cmd): CreateProcess cannot start a batch file, so
      the only way to run one is via cmd.exe.

      This is the exact shape of the incident this file exists for
      (`cmd /c G:\Temp\rht-*.cmd` under a `pythonw.exe` host, 4 s of painted
      window), and it stays safe for ONE reason: the cmd.exe started here gets
      `CreateNoWindow`, so it has no window to show. Never call `cmd /c` any
      other way.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$CommandLine,
        [string]$WorkingDirectory,
        [int]$TimeoutMs = 0,
        [switch]$InheritIO
    )
    $comspec = if ($env:ComSpec) { $env:ComSpec } else { 'cmd.exe' }
    return Invoke-HiddenNative -FilePath $comspec -Arguments @('/d', '/s', '/c', $CommandLine) `
        -WorkingDirectory $WorkingDirectory -TimeoutMs $TimeoutMs -InheritIO:$InheritIO
}
