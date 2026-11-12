<#
.SYNOPSIS
  Merge a finished agent lane back into main and clean up its worktree.

.DESCRIPTION
  Verifies the lane is committed and clean, fast-forwards main onto the lane branch,
  then removes the worktree. Refuses to merge a dirty or uncommitted lane so a
  half-finished agent never lands on main.

.EXAMPLE
  .\scripts\wt-merge.ps1 -lane frame-snap
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)][string]$Lane,
  [string]$Target = 'main',
  [string]$Root = 'I:\TEMP'
)

$ErrorActionPreference = 'Stop'

# Every git call goes through the one hidden launcher: git is a console program,
# and a console program started from a host with no console (agent shell,
# scheduled task) allocates a visible one. See scripts/lib/HiddenProcess.ps1.
. (Join-Path $PSScriptRoot 'lib\HiddenProcess.ps1')

# git helper: runs one argv, throws on a non-zero exit unless -AllowFail.
function Invoke-Git {
  param([string[]]$GitArgs, [string]$WorkDir, [switch]$AllowFail)
  $r = Invoke-HiddenNative -FilePath 'git' -Arguments $GitArgs -WorkingDirectory $WorkDir
  if (-not $AllowFail -and $r.Exit -ne 0) {
    throw "git $($GitArgs -join ' ') failed (rc=$($r.Exit)): $($r.Err.Trim())"
  }
  return $r
}

$safe = ($Lane -replace '[^A-Za-z0-9._-]', '-').ToLower()
$branch = "agent/$safe"
$path = Join-Path $Root "wt-$safe"
$top = Invoke-Git -GitArgs @('rev-parse', '--show-toplevel')
$repo = $top.Out.Trim()

if (-not (Test-Path $path)) { throw "lane worktree not found: $path" }

Push-Location $path
try {
  $dirty = @((Invoke-Git -GitArgs @('status', '--porcelain') -WorkDir $path).Out -split "`r?`n" | Where-Object { $_ -ne '' })
  if ($dirty.Count -gt 0) {
    throw "lane '$safe' has uncommitted changes; agent must commit before merge:`n$($dirty -join "`n")"
  }
  $behind = @((Invoke-Git -GitArgs @('log', '--oneline', "$Target..HEAD") -WorkDir $path).Out -split "`r?`n" | Where-Object { $_ -ne '' })
  if ($behind.Count -eq 0) { Write-Output "NOTHING-TO-MERGE lane=$safe" }
  else {
    Write-Output "COMMITS:`n$($behind -join "`n")"
    $merge = Invoke-HiddenNative -FilePath 'git' -Arguments @('merge', '--ff-only', $branch) -WorkingDirectory $repo
    if ($merge.Exit -ne 0) {
      throw "fast-forward merge failed; resolve on target branch manually: $($merge.Err.Trim())"
    }
    Write-Output "MERGED branch=$branch into $Target"
  }
}
finally { Pop-Location }

Invoke-Git -GitArgs @('-C', $repo, 'worktree', 'remove', $path, '--force') | Out-Null
Invoke-Git -GitArgs @('-C', $repo, 'branch', '-D', $branch) | Out-Null
Write-Output "CLEANED path=$path branch=$branch"
