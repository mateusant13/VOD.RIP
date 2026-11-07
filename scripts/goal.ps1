<#
  scripts/goal.ps1 - project-local delegate to the canonical goal state machine.

  WHY THIS EXISTS (measured 2026-10-26): `/goal` STEP 0 tells a lane to run

      powershell -NoProfile -ExecutionPolicy Bypass -Command "& 'scripts\goal.ps1' set '<goal>' -DoneWhen @(...)"

  but `scripts\goal.ps1` only exists inside `I:\!manager`. In a project directory the command died with
  "Cannot find scripts\goal.ps1", so every non-manager lane either skipped registration (and the loop
  had nothing to re-prompt) or hard-coded the manager path by hand - which is how a lane ends up
  writing its goal into the wrong tree.

  There is exactly ONE implementation: I:\!manager\scripts\goal.ps1. This file forwards to it with the
  working directory set to this project, so its `-Dir` default (Get-Location) registers the goal HERE.
  An explicit -Dir still wins, because it is forwarded untouched.

  Usage is identical to the canonical script:
      powershell -NoProfile -ExecutionPolicy Bypass -File scripts\goal.ps1 status
      powershell -NoProfile -ExecutionPolicy Bypass -File scripts\goal.ps1 complete
#>
$ErrorActionPreference = 'Stop'

# The ONE launcher for a native child in this repo (CreateNoWindow + no shell in
# the middle). Dot-sourced here, from this script's own directory.
. (Join-Path $PSScriptRoot 'lib/HiddenProcess.ps1')

$canonical = 'I:\!manager\scripts\goal.ps1'
if (-not (Test-Path $canonical)) {
    Write-Error "goal: canonical state machine not found at $canonical - goal mode cannot run without it"
    exit 4
}

$repoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $repoRoot
try {
    # Measured 2026-10-26: a default Windows PowerShell child cannot load ANY
    # script under I:\!manager - it dies with "Falha na verificacao do
    # AuthorizationManager" even though the policy reads Unrestricted, and a
    # brand-new one-line script written to that drive fails identically. So the
    # refusal is the PATH, not this script. Running the canonical entry through
    # pwsh 7 (or Windows PowerShell with an explicit -ExecutionPolicy Bypass)
    # loads it. The override is scoped to this single canonical entry point; it
    # never widens the caller's session policy.
    #
    # Launched through Invoke-HiddenNative (scripts/lib/HiddenProcess.ps1), never
    # `& $exe`: the canonical entry is a console program, and from a host with no
    # console (agent runner, scheduled task, pythonw) it allocates one - which is
    # a window on the owner's desktop.
    $pwsh = Get-Command pwsh -ErrorAction SilentlyContinue
    $hostExe = if ($pwsh) { $pwsh.Source } else { 'powershell.exe' }
    $hostArgs = @('-NoProfile')
    if (-not $pwsh) { $hostArgs += @('-ExecutionPolicy', 'Bypass') }
    $hostArgs += @('-File', $canonical) + @($args)
    $run = Invoke-HiddenNative -FilePath $hostExe -Arguments $hostArgs -WorkingDirectory $repoRoot
    # Re-emitted, not -InheritIO: a .NET Process.Start without redirection does
    # not hand its std handles to the child when they came from a pipe, so the
    # canonical's transcript disappeared for every piped caller (measured: the
    # exit code was forwarded, stdout was empty). Both streams keep their own
    # order; status/complete print summaries, not logs.
    if ($run.Out) { [Console]::Out.Write($run.Out) }
    if ($run.Err) { [Console]::Error.Write($run.Err) }
    exit $run.Exit
}
finally {
    Pop-Location
}
