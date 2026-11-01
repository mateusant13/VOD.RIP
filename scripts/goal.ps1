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
    $pwsh = Get-Command pwsh -ErrorAction SilentlyContinue
    if ($pwsh) {
        & $pwsh.Source -NoProfile -File $canonical @args
    }
    else {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $canonical @args
    }
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
