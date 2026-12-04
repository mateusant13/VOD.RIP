$ErrorActionPreference = 'Stop'
$repo = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$runId = '20261203-r11'
$data = Join-Path $repo "tmp\lane-e2e-$runId"
$artifact = "G:\Temp\vodrip-preview-e2e-r11"
$apiBase = 'http://127.0.0.1:7961/'
$uiBase = 'http://localhost:5174/'
$uiProbe = $uiBase
$appData = Join-Path $data 'appdata'
$scratchTemp = Join-Path $data 'tmp'
$twitchUrl = if ($env:VODRIP_PREVIEW_E2E_TWITCH_URL) { $env:VODRIP_PREVIEW_E2E_TWITCH_URL.Trim() } else { 'https://www.twitch.tv/videos/2943586689' }
$youtubeUrl = if ($env:VODRIP_PREVIEW_E2E_YOUTUBE_URL) { $env:VODRIP_PREVIEW_E2E_YOUTUBE_URL.Trim() } else { 'https://www.youtube.com/watch?v=3cyxosuQGcs' }
$urls = @()
$pythonw = 'H:\Python311\pythonw.exe'
$script:report = [ordered]@{
  budget = 'CPU <=8% machine hard process ceiling; app numeric threads=2 (outer Watcher admission may supply 4); private commit requested envelope <=1536 MiB, actual process peak UNMEASURED before run; I/O very-low; one heavy workload; 900 s overall active-run deadline plus <=45 s graceful cleanup; each CodeIntel trace <=180 s; each warm target <=90 s; scratch <=512 MiB / <=4096 files; cold first frame <3000 ms; warm first frame <=300 ms (operational definition of instant)'
  surface = @{ api=$apiBase; ui=$uiBase; browser='headless Chromium'; urls=$urls }
  readiness = $null
  watcher_before = $null
  owner_api_seat_log_bytes_delta = $null
  verdict = 'CANNOT-MEASURE'
  cold_precondition = $null
  cold_trace = $null
  warm_request = $null
  warm_precondition = $null
  warm_trace = $null
  final_health = $null
  scratch = $null
  cleanup_complete = $false
  errors = [System.Collections.Generic.List[string]]::new()
}
$supervisor = $null
$nodePid = $null
$nodeCreated = $null
$dataCreated = $false
$artifactCreated = $false
$script:runDeadline = $null
$seatLog = Join-Path $repo 'backend\logs\api-seat.log'
$seatBytesBefore = if (Test-Path -LiteralPath $seatLog) { (Get-Item -LiteralPath $seatLog).Length } else { 0 }
try {
  $watcherState = Invoke-RestMethod 'http://127.0.0.1:47891/status?project=vodrip' -TimeoutSec 5
  $watcherNormal = $watcherState.latency.sensors.stalls_per_window.classes.Normal
  $watcherBeforeVolumeI = $watcherState.traffic.volumes.I
  $script:report.watcher_before = @{
    sampled_at_utc=[DateTime]::UtcNow.ToString('o'); mood=$watcherState.mood; gaming=[bool]$watcherState.gaming
    game=$watcherState.game; tick_stale=[bool]$watcherState.tick_stale; tick_age_s=$watcherState.tick_age_s
    wall_multiplier=$watcherState.throttle.wall_multiplier; heavy_cap_pct=$watcherState.throttle.heavy_job_cap_pct
    memory_level=$watcherState.memory_level; interactive_p99_ms=$watcherState.latency.sensors.interactive_p99_ms.p99_ms
    normal_stalls_gt_100ms=$watcherNormal.stalls_gt_deadline; normal_stall_max_ms=$watcherNormal.max_ms
    volume_i_queue_avg=$watcherBeforeVolumeI.queue_avg; volume_i_latency_ms=$watcherBeforeVolumeI.latency_ms
    heavy_queued=$watcherState.traffic.groups.heavy.queued; heavy_granted=$watcherState.traffic.groups.heavy.granted
  }
} catch { $script:report.watcher_before = @{sampled_at_utc=[DateTime]::UtcNow.ToString('o'); status='UNMEASURED'; reason=([string]$_).Substring(0,[Math]::Min(200,([string]$_).Length))} }

function Get-ListenerPids {
  @(Get-NetTCPConnection -State Listen -LocalPort 7961,5174 -ErrorAction SilentlyContinue | ForEach-Object { [int]$_.OwningProcess } | Sort-Object -Unique)
}

function Get-Descendant([int]$child, [int]$ancestor) {
  for ($depth = 0; $depth -lt 12 -and $child -gt 0; $depth++) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$child" -ErrorAction SilentlyContinue
    if (-not $p) { return $false }
    if ([int]$p.ParentProcessId -eq $ancestor) { return $true }
    $child = [int]$p.ParentProcessId
  }
  return $false
}

function Get-WarmStatus {
  $body = @{ urls=$urls; prefer_height=360 } | ConvertTo-Json -Compress
  Invoke-RestMethod -Method Post -Uri ($apiBase + 'api/preview/warm/status/batch') -ContentType 'application/json' -Body $body -TimeoutSec 30
}

function Get-UrlVideoId([string]$url) {
  if ($url -match 'twitch\.tv/videos/(\d+)') { return $Matches[1] }
  if ($url -match '[?&]v=([^&]+)') { return $Matches[1] }
  return ''
}

function Get-ExpectedPlatform([string]$url) {
  if ($url -match 'twitch\.tv/videos/\d+') { return 'Twitch' }
  if ($url -match 'youtube\.com/watch|youtu\.be/') { return 'YouTube' }
  return ''
}

function Test-PreviewStatusShape($status, [string]$expectedPlatform) {
  if (-not $status) { return $false }
  foreach ($name in @('ready','session_available','playlist_cached')) {
    if (-not $status.PSObject.Properties[$name] -or $status.$name -isnot [bool]) { return $false }
  }
  foreach ($name in @('bytes','seconds')) {
    $value = $status.$name
    $numeric = $value -is [byte] -or $value -is [int16] -or $value -is [int32] -or $value -is [int64] -or $value -is [single] -or $value -is [double] -or $value -is [decimal]
    if (-not $status.PSObject.Properties[$name] -or -not $numeric) { return $false }
    if ($value -lt 0) { return $false }
    if ($value -is [double] -and ([double]::IsNaN($value) -or [double]::IsInfinity($value))) { return $false }
  }
  return ($status.PSObject.Properties['platform'] -and [string]$status.platform -ieq $expectedPlatform)
}

function Find-StatusRow([string]$url, $status) {
  $videoId = Get-UrlVideoId $url
  if (-not $videoId) { return $null }
  $matches = @($status.rows | Where-Object { (Get-UrlVideoId ([string]$_.url)) -ceq $videoId })
  if ($matches.Count -ne 1) { return $null }
  return $matches[0]
}

function Test-ColdForAllUrls($status) {
  if (-not $status -or @($status.rows).Count -ne $urls.Count) { return $false }
  foreach ($url in $urls) {
    $row = Find-StatusRow $url $status
    $expectedPlatform = Get-ExpectedPlatform ([string]$url)
    if (-not $row -or -not (Test-PreviewStatusShape $row.status $expectedPlatform)) { return $false }
    $bytes = -1L
    try { $bytes = [long]$row.status.bytes } catch { }
    if ([bool]$row.status.ready -or [bool]$row.status.session_available -or [bool]$row.status.playlist_cached -or $bytes -ne 0) { return $false }
  }
  return $true
}

function Get-PreviewTargetValidity($status) {
  $results = [System.Collections.Generic.List[object]]::new()
  foreach ($url in $urls) {
    $row = Find-StatusRow $url $status
    $reason = $null
    if (-not $row -or -not $row.status) { $reason = 'missing-status-row' }
    elseif (-not (Test-PreviewStatusShape $row.status (Get-ExpectedPlatform ([string]$url)))) { $reason = 'invalid-status-shape' }
    elseif ([string]$row.status.unavailable_reason) { $reason = [string]$row.status.unavailable_reason }
    elseif ([string]$row.status.head_mode -eq 'upstream_unavailable') { $reason = 'upstream-unavailable' }
    $results.Add(@{url=$url; video_id=if($url -match 'twitch\.tv/videos/(\d+)'){$Matches[1]}elseif($url -match '[?&]v=([^&]+)'){$Matches[1]}else{''}; status_shape_valid=($null -eq $reason); source_accessibility='unverified_until_preview_session_resolves'; reason=$reason; head_mode=$row.status.head_mode; status=$row.status})
  }
  return $results
}

function Test-WarmStatusRow([string]$url, $row) {
  $expectedPlatform = Get-ExpectedPlatform $url
  if (-not $row -or -not (Test-PreviewStatusShape $row.status $expectedPlatform)) { return $false }
  $bytes = 0L
  try { $bytes = [long]$row.status.bytes } catch { return $false }
  $platform = [string]$row.status.platform
  $playlistReady = if ($platform -ieq 'Twitch' -or $platform -ieq 'Kick') { [bool]$row.status.playlist_cached } else { -not [bool]$row.status.playlist_cached }
  $warmSeconds = [double]$row.status.seconds
  # A Twitch/Kick warm head is a disk artifact from which create_warm_session
  # rebuilds the one-rung player; it does not have a YouTube-style full shell.
  # The real warm-session POST and session-bound compositor frame below remain
  # mandatory for every platform.
  $sessionReady = if ($platform -ieq 'Twitch' -or $platform -ieq 'Kick') { $true } else { [bool]$row.status.session_available }
  if (-not [bool]$row.status.ready -or -not $sessionReady -or -not $playlistReady -or $bytes -le 0 -or $warmSeconds -lt 5.01 -or [string]$row.status.head_mode -in @('no_progressive','upstream_unavailable')) { return $false }
  if (($platform -ieq 'Twitch' -or $platform -ieq 'Kick') -and ($row.status.height -isnot [int] -and $row.status.height -isnot [long] -or [int]$row.status.height -le 0)) { return $false }
  return $true
}

function Test-WarmForAllUrls($status) {
  if (-not $status -or @($status.rows).Count -ne $urls.Count) { return $false }
  foreach ($url in $urls) {
    if (-not (Test-WarmStatusRow ([string]$url) (Find-StatusRow ([string]$url) $status))) { return $false }
  }
  return $true
}

function Start-Trace([string]$name) {
  $out = Join-Path $artifact "$name.trace.json"
  $err = Join-Path $artifact "$name.trace.stderr.log"
  $verifierOut = Join-Path $artifact "$name.verifier.stdout.log"
  $verifierErr = Join-Path $artifact "$name.verifier.stderr.log"
  $verifierResultPath = Join-Path $artifact "$name.verifier.result.json"
  $limitMs = if ($name -eq 'warm') { 300.0 } else { 3000.0 }
  $inclusive = $name -eq 'warm'
  $comparator = if ($inclusive) { '<=' } else { '<' }
  $env:VODRIP_PREVIEW_LIMIT_MS = [string]$limitMs
  $env:VODRIP_PREVIEW_LIMIT_INCLUSIVE = if ($inclusive) { '1' } else { '0' }
  $env:VODRIP_EXPECT_WARM_SESSION = if ($name -eq 'warm') { '1' } else { '0' }
  $env:VODRIP_PREVIEW_PHASE_TRACE = '1'
  $env:VODRIP_PREVIEW_FRAME_WAIT_MS = '15000'
  $remainingS = if ($script:runDeadline) { ($script:runDeadline - [DateTime]::UtcNow).TotalSeconds } else { 0 }
  if ($remainingS -lt 20) {
    return [ordered]@{ exit_code=124; verdict='CANNOT-MEASURE'; reason='overall-deadline-too-near'; budget_ms=$limitMs; comparator=$comparator; first_playable_ms=$null }
  }
  $traceTimeoutS = [int][Math]::Min(180, [Math]::Floor($remainingS - 10))
  $env:VODRIP_TRACE_CHILD_TIMEOUT_MS = [string][int][Math]::Max(1000, ($traceTimeoutS - 10) * 1000)
  $env:VODRIP_PREVIEW_TRACE_STDOUT = $verifierOut
  $env:VODRIP_PREVIEW_TRACE_STDERR = $verifierErr
  $env:VODRIP_PREVIEW_TRACE_RESULT = $verifierResultPath
  $traceArgs = @('scripts/hidden-py.py','--cpu','8','--io','very-low','-m','codeintel','trace','exec','--focus','boundaries','--no-health-receipt','--timeout',[string]$traceTimeoutS,'--json','--','node','scripts/run-preview-verifier-traced.mjs')
  $p = Start-Process -FilePath $pythonw -ArgumentList $traceArgs -WorkingDirectory $repo -WindowStyle Hidden -PassThru -RedirectStandardOutput $out -RedirectStandardError $err
  $traceStarted = [DateTime]::UtcNow
  while (-not $p.HasExited) {
    [void]$p.WaitForExit(25000)
    $p.Refresh()
    if (-not $p.HasExited) { Write-Output ("CodeIntel trace {0} still running after {1:N0}s; waiting without terminating it." -f $name, ([DateTime]::UtcNow - $traceStarted).TotalSeconds) }
  }
  $p.Refresh()
  $raw = if (Test-Path -LiteralPath $out) { Get-Content -LiteralPath $out -Raw } else { '' }
  $parsed = $null
  $parseError = ''
  try { $parsed = $raw | ConvertFrom-Json -ErrorAction Stop } catch { $parseError = $_.Exception.Message }
  $verifierResult = $null
  if (Test-Path -LiteralPath $verifierResultPath) { try { $verifierResult = Get-Content -LiteralPath $verifierResultPath -Raw | ConvertFrom-Json -ErrorAction Stop } catch { $parseError = "verifier result: $($_.Exception.Message)" } }
  $verifierExit = if ($verifierResult -and $null -ne $verifierResult.exit_code) { [int]$verifierResult.exit_code } else { $null }
  $helperExit = if ($verifierResult -and $null -ne $verifierResult.helper_exit_code) { [int]$verifierResult.helper_exit_code } else { $null }
  $traceExit = if ($parsed -and $null -ne $parsed.exit_code) { [int]$parsed.exit_code } else { $null }
  # The CodeIntel CLI itself writes a trace report and exits 0 even when the
  # measured command exits 124/1/3. Compare the trace's command exit with the
  # helper's recorded exit, never with the CLI wrapper's exit code.
  $traceValid = $parsed -and $parsed.schema -eq 'trace-report/2' -and $null -ne $traceExit -and $null -ne $helperExit -and $traceExit -eq $helperExit
  $budget = if ($verifierResult) { $verifierResult.budget_json } else { $null }
  $budgetShapeValid = $budget -and $budget.PSObject.Properties['first_playable_ms'] -and $budget.PSObject.Properties['first_playable_limit_ms'] -and $budget.PSObject.Properties['first_playable_comparator'] -and $budget.PSObject.Properties['arms_failed'] -and $budget.PSObject.Properties['rc'] -and ($budget.first_playable_ms -is [double] -or $budget.first_playable_ms -is [int] -or $budget.first_playable_ms -is [long]) -and ($budget.first_playable_limit_ms -is [double] -or $budget.first_playable_limit_ms -is [int] -or $budget.first_playable_limit_ms -is [long]) -and ($budget.arms_failed -is [int] -or $budget.arms_failed -is [long]) -and ($budget.rc -is [int] -or $budget.rc -is [long])
  $frameMs = if ($budgetShapeValid) { [double]$budget.first_playable_ms } else { [double]::NaN }
  $frameWithinBudget = $false
  if ($budgetShapeValid -and -not [double]::IsNaN($frameMs) -and -not [double]::IsInfinity($frameMs)) {
    if ($inclusive) { $frameWithinBudget = $frameMs -le $limitMs }
    else { $frameWithinBudget = $frameMs -lt $limitMs }
  }
  $frameArmRows = @()
  if ($budgetShapeValid -and $budget.PSObject.Properties['preview_frame_arms']) {
    $frameArmRows = @($budget.preview_frame_arms)
  }
  $expectedArmNames = @('url:card','url:card:2')
  $expectedVideoIds = @($urls | ForEach-Object { Get-UrlVideoId ([string]$_) })
  $expectedWarmSessionUsed = $name -eq 'warm'
  $frameArmsValid = $frameArmRows.Count -eq $expectedArmNames.Count
  if ($frameArmsValid) {
    for ($frameIndex = 0; $frameIndex -lt $expectedArmNames.Count; $frameIndex++) {
      $frameArm = $frameArmRows[$frameIndex]
      $evidence = $frameArm.frame_evidence
      $frameNumber = $frameArm.first_frame_ms
      $blockersPresentAndClear = $evidence -and $evidence.PSObject.Properties['stage_blockers'] -and @($evidence.stage_blockers).Count -eq 0
      $frameArmValid = $frameArm -and $evidence -and [string]$frameArm.arm -ceq $expectedArmNames[$frameIndex] -and [bool]$frameArm.passed -and ($frameNumber -is [double] -or $frameNumber -is [int] -or $frameNumber -is [long]) -and [string]$evidence.pin_video_id -ceq $expectedVideoIds[$frameIndex] -and [int]$evidence.session_post_count -eq 1 -and [bool]$evidence.session_request_matches_pin -and [bool]$evidence.session_response_ok -and [bool]$evidence.session_response_matches_pin -and [bool]$evidence.session_media_match -and [bool]$evidence.warm_session_matches_test -and ([bool]$evidence.warm_session_used -eq $expectedWarmSessionUsed) -and [bool]$evidence.frame_epoch_after_session -and [bool]$evidence.frame_after_action -and [bool]$evidence.frame_after_visible_stage -and [bool]$evidence.frame_visible -and [bool]$evidence.stage_visible -and $blockersPresentAndClear -and -not [bool]$evidence.source_is_instant_overlay -and [int]$evidence.frame_width -gt 0 -and [int]$evidence.frame_height -gt 0 -and [string]$evidence.frame_kind -ceq 'vodrip-primary-video' -and [string]$evidence.source_class -in @('media-source-blob','remote-or-product-media')
      $frameArmsValid = $frameArmsValid -and $frameArmValid
    }
  }
  $surfaceIsIsolated = [string]$budget.surface -and ([string]$budget.surface).StartsWith("guest-headless chrome at $uiBase", [StringComparison]::OrdinalIgnoreCase)
  $budgetValid = $verifierResult -and [int]$verifierResult.budget_line_count -eq 1 -and $frameWithinBudget -and $frameArmsValid -and $surfaceIsIsolated -and [double]$budget.first_playable_limit_ms -eq $limitMs -and [string]$budget.first_playable_comparator -ceq $comparator -and [int]$budget.arms_failed -eq 0 -and [int]$budget.rc -eq 0
  $timedOut = $verifierResult -and [bool]$verifierResult.timed_out
  $verifierValid = $timedOut -or ($verifierResult -and $null -ne $verifierExit -and $verifierExit -eq [int]$p.ExitCode)
  if ($timedOut) { $verdict = 'CANNOT-MEASURE' }
  elseif (-not $traceValid -or -not $verifierValid) { $verdict = 'INVALID-TRACE' }
  elseif ($verifierExit -eq 0 -and $budgetValid) { $verdict = 'PASS' }
  elseif ($verifierExit -eq 1) { $verdict = 'FAIL' }
  elseif ($verifierExit -eq 2 -or $verifierExit -eq 3) { $verdict = 'CANNOT-MEASURE' }
  else { $verdict = 'INVALID-TRACE' }
  if (-not $traceValid -and -not $parseError) { $parseError = 'missing or inconsistent trace-report/2 JSON' }
  if (-not $verifierResult -and -not $parseError) { $parseError = 'missing verifier result JSON' }
  if ($verifierResult -and -not $budgetValid -and -not $parseError) { $parseError = 'verifier BUDGET_JSON, frame evidence, warm path, isolated surface, or first-frame limit was invalid' }
  return [ordered]@{ exit_code=[int]$p.ExitCode; codeintel_cli_exit_code=[int]$p.ExitCode; trace_exit_code=$traceExit; helper_exit_code=$helperExit; verdict=$verdict; codeintel_trace_valid=[bool]$traceValid; verifier_exit_code=$verifierExit; first_playable_ms=if($budget){$budget.first_playable_ms}else{$null}; frame_arms_valid=[bool]$frameArmsValid; frame_arms=$frameArmRows; budget_ms=$limitMs; comparator=$comparator; timed_out=[bool]$timedOut; stdout_path=$out; stderr_path=$err; verifier_stdout_path=$verifierOut; verifier_stderr_path=$verifierErr; verifier_result_path=$verifierResultPath; json_parse_error=$parseError; trace=$parsed; verifier=$verifierResult }
}

function Stop-PreviewSurface {
  if (-not $supervisor) {
    if ((Get-ListenerPids).Count -eq 0) { $script:report.cleanup_complete = $true }
    return
  }
  if (-not $script:nodePid) {
    $child = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { [int]$_.ParentProcessId -eq [int]$supervisor.Id -and $_.Name -ieq 'node.exe' } | Select-Object -First 1
    if ($child) {
      $script:nodePid = [int]$child.ProcessId
      $script:nodeCreated = [DateTime]$child.CreationDate
    }
  }
  if ($script:nodePid) {
    $node = Get-CimInstance Win32_Process -Filter "ProcessId=$($script:nodePid)" -ErrorAction SilentlyContinue
    if ($node) {
      $actualCreated = [DateTime]$node.CreationDate
      if ([int]$node.ParentProcessId -ne [int]$supervisor.Id -or $actualCreated -ne $script:nodeCreated) {
        $script:report.errors.Add('Refused shutdown signal: dev-all PID identity no longer matches the recorded child.')
        return
      }
      $signalOut = Join-Path $artifact 'shutdown.stdout.log'
      $signalErr = Join-Path $artifact 'shutdown.stderr.log'
      $signal = Start-Process -FilePath $pythonw -ArgumentList @('scripts/hidden-node.py','-e',"process.kill($($script:nodePid),'SIGTERM')") -WorkingDirectory $repo -WindowStyle Hidden -PassThru -RedirectStandardOutput $signalOut -RedirectStandardError $signalErr
      [void]$signal.WaitForExit(15000)
    }
  }
  $deadline = [DateTime]::UtcNow.AddSeconds(45)
  do {
    $node = if ($script:nodePid) { Get-CimInstance Win32_Process -Filter "ProcessId=$($script:nodePid)" -ErrorAction SilentlyContinue } else { $null }
    $listeners = Get-ListenerPids
    $supervisor.Refresh()
    if (-not $node -and $listeners.Count -eq 0 -and $supervisor.HasExited) { $script:report.cleanup_complete = $true; return }
    Start-Sleep -Milliseconds 500
  } while ([DateTime]::UtcNow -lt $deadline)
  $supervisor.Refresh()
  $script:report.errors.Add("Graceful surface cleanup did not finish within 45 s; node_pid=$($script:nodePid), supervisor_pid=$($supervisor.Id), supervisor_exited=$($supervisor.HasExited), listeners=$((Get-ListenerPids) -join ','). No force-kill issued by the runner.")
}

try {
  $script:runDeadline = [DateTime]::UtcNow.AddSeconds(900)
  if (Test-Path -LiteralPath $data) { throw "Refusing to reuse lane data dir: $data" }
  if (Test-Path -LiteralPath $artifact) { throw "Refusing to overwrite prior receipt dir: $artifact" }
  if (-not (Test-Path -LiteralPath $pythonw) -or -not (Test-Path -LiteralPath (Join-Path $repo 'scripts\hidden-py.py'))) { throw 'Hidden Python or CodeIntel trace runner missing.' }
  Remove-Item Env:VODRIP_ATTACH -ErrorAction SilentlyContinue
  Remove-Item Env:VODRIP_PIN_LIVE -ErrorAction SilentlyContinue
  $ports = Get-ListenerPids
  if ($ports.Count -gt 0) { throw "Isolated ports already have listeners: $($ports -join ',')" }
  $lockPath = Join-Path $repo 'tmp\dev-all.lock'
  if (Test-Path -LiteralPath $lockPath) {
    $lockFull = [IO.Path]::GetFullPath($lockPath)
    $lock = Get-Content -LiteralPath $lockFull -Raw | ConvertFrom-Json
    $old = Get-CimInstance Win32_Process -Filter "ProcessId=$([int]$lock.pid)" -ErrorAction SilentlyContinue
    if ($lockFull -ne [IO.Path]::GetFullPath((Join-Path $repo 'tmp\dev-all.lock')) -or $old -or (Get-ListenerPids).Count -gt 0) {
      throw "Refusing to remove dev-all lock without proving its owner is gone: pid=$($lock.pid)"
    }
    Remove-Item -LiteralPath $lockFull
  }
  New-Item -ItemType Directory -Path $data | Out-Null
  $dataCreated = $true
  New-Item -ItemType Directory -Path $appData,$scratchTemp | Out-Null
  $settingsPath = Join-Path $appData 'settings.json'
  [IO.File]::WriteAllText($settingsPath,'{"cookie_bridge_enabled":false,"saved_channels":[]}',[Text.UTF8Encoding]::new($false))
  New-Item -ItemType Directory -Path $artifact | Out-Null
  $artifactCreated = $true
  $env:PORT = '7961'
  $env:VITE_PORT = '5174'
  $env:VODRIP_DATA_DIR = $data
  $env:VODRIP_APP_DATA = $appData
  $env:VODRIP_ARCHIVE_DB = Join-Path $data 'archive.db'
  $env:VODRIP_COOKIE_DB = Join-Path $data 'cookies.db'
  $env:VODRIP_NO_DAEMONS = '1'
  $env:VODRIP_DEVALL_NO_RELOAD = '1'
  $env:VODRIP_UI = $uiBase
  $env:TEMP = $scratchTemp
  $env:TMP = $scratchTemp
  $env:VODRIP_PREVIEW_REPS = '1'
    $env:VODRIP_PREVIEW_LIMIT_MS = '3000'
    $env:VODRIP_PREVIEW_LIMIT_INCLUSIVE = '0'
  $env:OMP_NUM_THREADS = '2'
  $env:OPENBLAS_NUM_THREADS = '2'
  $env:MKL_NUM_THREADS = '2'
  $env:NUMEXPR_NUM_THREADS = '2'
  $env:VECLIB_MAXIMUM_THREADS = '2'
  $out = Join-Path $artifact 'devall.stdout.log'
  $err = Join-Path $artifact 'devall.stderr.log'
  $supervisor = Start-Process -FilePath $pythonw -ArgumentList @('scripts/hidden-node.py','scripts/dev-all.mjs','--no-reload') -WorkingDirectory $repo -WindowStyle Hidden -PassThru -RedirectStandardOutput $out -RedirectStandardError $err
  $deadline = [DateTime]::UtcNow.AddSeconds(75)
  $api = $null
  $vite = $null
  $lastReadiness = [ordered]@{ checks=0; api_status=$null; ui_status=$null; api_error=$null; ui_error=$null }
  while ([DateTime]::UtcNow -lt $deadline) {
    $lastReadiness.checks++
    try {
      $api = Invoke-RestMethod ($apiBase + 'api/health') -TimeoutSec 3
      $lastReadiness.api_status = if ($api.ok) { 200 } else { 503 }
      $lastReadiness.api_error = if ($api.ok) { $null } else { 'API health returned ok=false' }
    } catch { $lastReadiness.api_error = [string]$_ }
    try {
      $vite = Invoke-WebRequest $uiProbe -UseBasicParsing -TimeoutSec 3
      $lastReadiness.ui_status = [int]$vite.StatusCode
      $lastReadiness.ui_error = $null
    } catch { $lastReadiness.ui_error = [string]$_ }
    if ($lastReadiness.api_status -eq 200 -and $lastReadiness.ui_status -eq 200) { break }
    if ($lastReadiness.checks % 10 -eq 0) { Write-Output ("Waiting for isolated API/UI: api={0}, ui={1}." -f $lastReadiness.api_status,$lastReadiness.ui_status) }
    Start-Sleep -Milliseconds 500
  }
  $script:report.readiness = $lastReadiness
  if ($lastReadiness.api_status -ne 200 -or $lastReadiness.ui_status -ne 200) { throw ("Isolated API/UI readiness failed: api={0} ({1}); ui={2} ({3})." -f $lastReadiness.api_status,$lastReadiness.api_error,$lastReadiness.ui_status,$lastReadiness.ui_error) }
  Start-Sleep -Seconds 5
  # Pin one URL per platform. Optional overrides let the run use a target already
  # proven accessible by VOD.RIP without changing the runner's assertions.
  # Disk-only cache status never proves source accessibility; the traced session
  # request and its presented frame remain the actual evidence.
  $urls = @($twitchUrl,$youtubeUrl)
  if ((Get-ExpectedPlatform $twitchUrl) -ne 'Twitch' -or (Get-ExpectedPlatform $youtubeUrl) -ne 'YouTube') {
    throw 'Preview E2E requires one Twitch URL and one YouTube URL; use the matching VODRIP_PREVIEW_E2E_* overrides.'
  }
  $env:VODRIP_URL_PIN = $urls -join ','
  $script:report.surface.urls = $urls
  $script:report.channel_discovery = @{
    source='Local VOD.RIP archive metadata/cache inventory; no provider probe before the isolated session request'
    twitch=@{url=$twitchUrl;video_id=(Get-UrlVideoId $twitchUrl);selected_by=if($env:VODRIP_PREVIEW_E2E_TWITCH_URL){'environment-override'}else{'runner-default'}}
    youtube=@{url=$youtubeUrl;video_id=(Get-UrlVideoId $youtubeUrl);selected_by=if($env:VODRIP_PREVIEW_E2E_YOUTUBE_URL){'environment-override'}else{'runner-default'}}
  }
  $children = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { [int]$_.ParentProcessId -eq [int]$supervisor.Id -and $_.Name -ieq 'node.exe' })
  if ($children.Count -ne 1) { throw "Expected one dev-all Node child under hidden supervisor; found $($children.Count)." }
  $nodePid = [int]$children[0].ProcessId
  $nodeCreated = [DateTime]$children[0].CreationDate
  $listeners = @(Get-NetTCPConnection -State Listen -LocalPort 7961,5174 -ErrorAction SilentlyContinue | Select-Object LocalPort,OwningProcess)
  foreach ($listener in $listeners) { if (-not (Get-Descendant ([int]$listener.OwningProcess) ([int]$supervisor.Id))) { throw "Listener PID $($listener.OwningProcess) on $($listener.LocalPort) is not owned by our hidden dev-all tree." } }
  $proxyHealth = $null
  try { $proxyHealth = Invoke-RestMethod ($uiBase + 'api/health') -TimeoutSec 10 } catch { }
  $script:report.surface += @{ supervisor_pid=$supervisor.Id; devall_node_pid=$nodePid; listeners=$listeners; direct_api_ok=[bool]$api.ok; vite_status=[int]$vite.StatusCode; vite_proxy_health_ok=[bool]($proxyHealth -and $proxyHealth.ok); owner_api_seat_log_bytes_before=$seatBytesBefore }

  $coldStatus = Get-WarmStatus
  $coldReady = Test-ColdForAllUrls $coldStatus
  $targetValidity = @(Get-PreviewTargetValidity $coldStatus)
  $targetsValid = @($targetValidity | Where-Object { -not $_.status_shape_valid }).Count -eq 0
  $script:report.target_validity = @{ all_status_preflight_valid=$targetsValid; source_accessibility='unknown until the traced preview-session resolve'; rows=$targetValidity }
  $script:report.cold_precondition = @{ all_cold_on_disk=$coldReady; rows_returned=@($coldStatus.rows).Count; expected_urls=$urls.Count; status=$coldStatus; resolver_state='fresh isolated dev-all process; no explicit warm request before this probe'; required_fields=@('typed ready=false','bytes=0','seconds numeric','platform matches URL','playlist_cached=false','typed session_available=false') }
  if ($targetsValid -and $script:report.cold_precondition.all_cold_on_disk) {
    $env:VODRIP_PREVIEW_LIMIT_MS = '2999'
    $script:report.cold_trace = Start-Trace 'cold'
    if ($script:report.cold_trace.verdict -ne 'PASS' -or $script:report.cold_trace.exit_code -ne 0) {
      $script:report.errors.Add("Cold verifier did not pass: verdict=$($script:report.cold_trace.verdict), codeintel_cli_exit=$($script:report.cold_trace.codeintel_cli_exit_code), traced_command_exit=$($script:report.cold_trace.trace_exit_code), verifier_exit=$($script:report.cold_trace.verifier_exit_code).")
    }
  } else {
    $script:report.cold_trace = @{ verdict='CANNOT-MEASURE'; reason='cold-precondition-not-met'; status_url='disk-only; no frame readiness implied' }
    $script:report.errors.Add("Cold verifier skipped: status_preflight_valid=$targetsValid, all_cold_on_disk=$coldReady; source access remains unresolved until the real preview-session request.")
  }

  $warmStatus = $null
  $ready = $false
  $warmValidity = $targetsValid
  $warmTerminalReasons = [System.Collections.Generic.List[string]]::new()
  $warmResponses = [System.Collections.Generic.List[object]]::new()
  $warmPolls = 0
  if ($targetsValid) {
    foreach ($url in $urls) {
      $platform = Get-ExpectedPlatform ([string]$url)
      if ($platform -eq 'Twitch') {
        $endpoint = 'api/preview/warm/vod'
        $warmBody = @{ url=[string]$url; platform='twitch'; prefer_height=360 } | ConvertTo-Json -Compress
      } else {
        $endpoint = 'api/preview/warm/batch'
        $warmBody = @{ urls=@([string]$url); prefer_height=360; wave=$true } | ConvertTo-Json -Compress
      }
      try {
        $warmResponse = Invoke-RestMethod -Method Post -Uri ($apiBase + $endpoint) -ContentType 'application/json' -Body $warmBody -TimeoutSec 30
        $warmResponses.Add(@{url=[string]$url; endpoint=$endpoint; response=$warmResponse})
      } catch {
        $warmValidity = $false
        $warmTerminalReasons.Add("warm-request-failed:$platform")
        $warmResponses.Add(@{url=[string]$url; endpoint=$endpoint; error=([string]$_).Substring(0,[Math]::Min(240,([string]$_).Length))})
        continue
      }
      $remainingForTarget = ($script:runDeadline - [DateTime]::UtcNow).TotalSeconds
      $targetDeadline = [DateTime]::UtcNow.AddSeconds([Math]::Min(90, [Math]::Max(0, $remainingForTarget)))
      $targetReady = $false
      $targetTerminal = $null
      while ([DateTime]::UtcNow -lt $targetDeadline) {
        $warmStatus = Get-WarmStatus
        $warmPolls++
        $targetRow = Find-StatusRow ([string]$url) $warmStatus
        if (-not $targetRow -or -not (Test-PreviewStatusShape $targetRow.status $platform)) {
          $targetTerminal = "invalid-warm-status:$platform"
          break
        }
        if ([string]$targetRow.status.head_mode -eq 'no_progressive') { $targetTerminal = 'youtube-has-no-progressive-warm-head'; break }
        if ([string]$targetRow.status.head_mode -eq 'upstream_unavailable' -or [string]$targetRow.status.unavailable_reason) { $targetTerminal = "upstream-unavailable:$platform"; break }
        if (Test-WarmStatusRow ([string]$url) $targetRow) { $targetReady = $true; break }
        if ($warmPolls -gt 0 -and $warmPolls % 15 -eq 0) { Write-Output ("Warm status pending after {0} polls; waiting on the VOD.RIP cache artifact." -f $warmPolls) }
        Start-Sleep -Seconds 2
      }
      if (-not $targetReady) {
        $warmValidity = $false
        $warmTerminalReasons.Add($(if ($targetTerminal) { $targetTerminal } else { "warm-readiness-deadline:$platform" }))
      }
    }
    $script:report.warm_request = @($warmResponses.ToArray())
    if (-not $warmStatus) { $warmStatus = Get-WarmStatus }
    $ready = Test-WarmForAllUrls $warmStatus
  }
  $warmTerminalReason = if ($warmTerminalReasons.Count -gt 0) { $warmTerminalReasons -join ',' } elseif (-not $ready) { 'warm-readiness-deadline' } else { $null }
  $script:report.warm_precondition = @{ ready_for_both=$ready; targets_still_available=$warmValidity; terminal_reason=$warmTerminalReason; polls=$warmPolls; status=$warmStatus; resolver_state='disk-only status proves the platform head; YouTube additionally needs a reusable shell. The traced POST must declare warm_session_used=true and the compositor frame/media must belong to that session for both platforms.'; required_fields=@('typed ready=true','bytes>0','seconds>=5.01 (rounded head coverage)','platform matches URL','Twitch/Kick playlist_cached=true','YouTube synthetic playlist_cached=false and session_available=true','actual frame POST warm_session_used=true for both') }
  if ($ready) {
    $env:VODRIP_PREVIEW_LIMIT_MS = '300'
    $env:VODRIP_PREVIEW_LIMIT_INCLUSIVE = '1'
    $script:report.warm_trace = Start-Trace 'warm'
    if ($script:report.warm_trace.verdict -ne 'PASS' -or $script:report.warm_trace.exit_code -ne 0) {
      $script:report.errors.Add("Warm verifier did not pass: verdict=$($script:report.warm_trace.verdict), codeintel_cli_exit=$($script:report.warm_trace.codeintel_cli_exit_code), traced_command_exit=$($script:report.warm_trace.trace_exit_code), verifier_exit=$($script:report.warm_trace.verifier_exit_code).")
    }
  } else {
    $script:report.warm_trace = @{ verdict='CANNOT-MEASURE'; reason=if($warmTerminalReason){$warmTerminalReason}else{'warm-precondition-not-met'}; status_url='disk-only; no frame readiness implied' }
    $script:report.errors.Add('Warm verifier skipped because readiness was not established for both selected URLs.')
  }
  try {
    $after = Invoke-RestMethod ($apiBase + 'api/health') -TimeoutSec 10
    $script:report.final_health = @{ ok=[bool]$after.ok; error=$null; direct_api_pid=(Get-NetTCPConnection -State Listen -LocalPort 7961 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty OwningProcess); ui_pid=(Get-NetTCPConnection -State Listen -LocalPort 5174 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty OwningProcess) }
  } catch {
    $script:report.final_health = @{ ok=$false; error=[string]$_; direct_api_pid=(Get-NetTCPConnection -State Listen -LocalPort 7961 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty OwningProcess); ui_pid=(Get-NetTCPConnection -State Listen -LocalPort 5174 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty OwningProcess) }
  }
}
catch {
  $script:report.errors.Add($_.Exception.Message)
}
finally {
  Stop-PreviewSurface
  $seatBytesAfter = if (Test-Path -LiteralPath $seatLog) { (Get-Item -LiteralPath $seatLog).Length } else { 0 }
  $script:report.owner_api_seat_log_bytes_delta = $seatBytesAfter - $seatBytesBefore
  if (Test-Path -LiteralPath $data) {
    if (-not $dataCreated) {
      $script:report.scratch = @{ path=$data; removed_after_measurement=$false; preserved_preexisting=true; reason='not-created-by-this-run' }
    } elseif (-not $script:report.cleanup_complete) {
      $script:report.scratch = @{ path=$data; removed_after_measurement=$false; retained_due_to_live_processes=true; reason='cleanup-not-proven' }
    } else {
      $expectedData = [IO.Path]::GetFullPath((Join-Path $repo "tmp\lane-e2e-$runId"))
      $actualData = [IO.Path]::GetFullPath($data)
      $dataItem = Get-Item -LiteralPath $actualData -Force
      $entryCount = 0
      $fileCount = 0
      $bytes = 0L
      $walkComplete = $true
      $reparseFound = [bool]($dataItem.Attributes -band [IO.FileAttributes]::ReparsePoint)
      $pendingDirs = [System.Collections.Generic.Stack[string]]::new()
      if (-not $reparseFound) { $pendingDirs.Push($actualData) }
      while ($pendingDirs.Count -gt 0 -and $walkComplete) {
        $dir = $pendingDirs.Pop()
        $enumerator = $null
        try {
          $enumerator = [IO.Directory]::EnumerateFileSystemEntries($dir).GetEnumerator()
          while ($enumerator.MoveNext()) {
            $entryCount++
            if ($entryCount -gt 4096) { $walkComplete = $false; break }
            $entryPath = [string]$enumerator.Current
            $attributes = [IO.File]::GetAttributes($entryPath)
            if ($attributes -band [IO.FileAttributes]::ReparsePoint) { $reparseFound = $true; $walkComplete = $false; break }
            if ($attributes -band [IO.FileAttributes]::Directory) {
              $pendingDirs.Push($entryPath)
            } else {
              $fileCount++
              $length = [long]([IO.FileInfo]::new($entryPath).Length)
              if ($length -gt 536870912 - $bytes) { $walkComplete = $false; break }
              $bytes += $length
            }
          }
        } catch { $walkComplete = $false }
        finally { if ($enumerator) { $enumerator.Dispose() } }
      }
      $withinBudget = $walkComplete -and -not $reparseFound -and $fileCount -le 4096 -and $bytes -le 536870912
      $script:report.scratch = @{ path=$data; files=$fileCount; entries=$entryCount; bytes=[long]$bytes; within_declared_budget=$withinBudget; removed_after_measurement=$false }
      if (-not $withinBudget) { $script:report.errors.Add("Scratch walk refused cleanup: complete=$walkComplete reparse=$reparseFound entries=$entryCount files=$fileCount bytes=$bytes") }
      if (-not [string]::Equals($actualData, $expectedData, [StringComparison]::OrdinalIgnoreCase) -or $reparseFound) {
        $script:report.errors.Add("Refused scratch cleanup: resolved path is not the exact declared lane dir: $actualData")
        $script:report.cleanup_complete = $false
      } elseif (-not $withinBudget) {
        $script:report.cleanup_complete = $false
      } else {
        try {
          Remove-Item -LiteralPath $actualData -Recurse -Force
          $script:report.scratch.removed_after_measurement = -not (Test-Path -LiteralPath $actualData)
          if (-not $script:report.scratch.removed_after_measurement) { throw 'scratch path still exists after cleanup' }
        } catch {
          $script:report.errors.Add("Scratch cleanup failed: $($_.Exception.Message)")
          $script:report.cleanup_complete = $false
        }
      }
    }
  }
  $arms = @($script:report.cold_trace, $script:report.warm_trace)
  if ($script:report.owner_api_seat_log_bytes_delta -ne 0) { $script:report.errors.Add("Owner API seat log changed during isolated run by $($script:report.owner_api_seat_log_bytes_delta) bytes.") }
  if (-not $script:report.cleanup_complete) { $script:report.errors.Add('Isolated preview surface cleanup was not proven complete.') }
  if ($script:report.errors.Count -eq 0 -and $arms.Count -eq 2 -and @($arms | Where-Object { $_.verdict -ne 'PASS' }).Count -eq 0) {
    $script:report.verdict = 'PASS'
  } elseif (@($arms | Where-Object { $_.verdict -eq 'FAIL' }).Count -gt 0) {
    $script:report.verdict = 'FAIL'
  } else {
    $script:report.verdict = 'CANNOT-MEASURE'
  }
  $json = $script:report | ConvertTo-Json -Depth 15
  if ($artifactCreated) {
    [IO.File]::WriteAllText((Join-Path $artifact 'report.json'),$json,[Text.UTF8Encoding]::new($false))
  }
  [pscustomobject]@{
    verdict = $script:report.verdict
    report = if ($artifactCreated) { Join-Path $artifact 'report.json' } else { $null }
    cold_on_disk = if ($script:report.cold_precondition) { $script:report.cold_precondition.all_cold_on_disk } else { $null }
    cold_trace_exit = if ($script:report.cold_trace) { $script:report.cold_trace.exit_code } else { $null }
    warm_ready = if ($script:report.warm_precondition) { $script:report.warm_precondition.ready_for_both } else { $null }
    warm_trace_exit = if ($script:report.warm_trace) { $script:report.warm_trace.exit_code } else { $null }
    owner_api_seat_log_delta = $script:report.owner_api_seat_log_bytes_delta
    cleanup_complete = $script:report.cleanup_complete
    errors = @($script:report.errors)
  } | ConvertTo-Json -Compress
}
if ($script:report.verdict -ne 'PASS' -or $script:report.errors.Count -gt 0 -or -not $script:report.cleanup_complete -or $script:report.owner_api_seat_log_bytes_delta -ne 0) {
  if ($script:report.verdict -eq 'CANNOT-MEASURE') { exit 3 }
  exit 1
}
