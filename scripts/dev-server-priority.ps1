# Give the dev server the CPU it needs to answer a 5 KB request.
#
# Why this exists: `GET /` on the Vite dev server was measured between 12 ms and
# 49 s for the SAME 5 KB file, while the Vite process burned 0.02 s of CPU over
# 10 s (idle) and a throwaway Node server on the same box answered 10/10 in
# 1-3 ms in the same window. A process that is idle yet cannot answer is not
# doing work - it is being scheduled away. Two Windows mechanisms do that:
#
#   1. Priority class: NORMAL_PRIORITY_CLASS competes with every other normal
#      process; the API's background daemons and the archive workers win.
#   2. EcoQoS / power throttling (PROCESS_POWER_THROTTLING_EXECUTION_SPEED):
#      Windows may run a process at reduced clock while it is "not in the
#      foreground". This is invisible in CPU-time counters because the process
#      simply runs slower per tick.
#
# Both are per-process and both are reversible. Nothing here is persisted and
# nothing outside the given pids is touched.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/dev-server-priority.ps1 -ProcessId 41564
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/dev-server-priority.ps1 -ProcessId 41564 -Restore

param(
    [Parameter(Mandatory = $true)]
    [int[]]$ProcessId,
    [ValidateSet('High', 'AboveNormal', 'Normal', 'BelowNormal')]
    [string]$Priority = 'High',
    [switch]$Restore
)

$ErrorActionPreference = 'Stop'

if (-not ('DevPriority' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class DevPriority
{
    [StructLayout(LayoutKind.Sequential)]
    public struct PROCESS_POWER_THROTTLING_STATE
    {
        public uint Version;
        public uint ControlMask;
        public uint StateMask;
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern IntPtr OpenProcess(uint access, bool inherit, int pid);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool SetPriorityClass(IntPtr handle, uint cls);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool SetProcessInformation(IntPtr handle, int infoClass, ref PROCESS_POWER_THROTTLING_STATE info, int size);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool CloseHandle(IntPtr handle);
}
'@
}

$PROCESS_SET_INFORMATION = 0x0200
$PROCESS_SET_QUOTA = 0x0100
$PROCESS_QUERY_LIMITED = 0x1000
$THROTTLING_VERSION = 1
$EXECUTION_SPEED = 0x1
$ProcessPowerThrottling = 4

$classes = @{ High = 0x80; AboveNormal = 0x8000; Normal = 0x20; BelowNormal = 0x4000 }

foreach ($id in $ProcessId) {
    $p = Get-Process -Id $id -ErrorAction SilentlyContinue
    if (-not $p) { Write-Output "pid $id : not running"; continue }

    $before = try { $p.PriorityClass } catch { 'unknown' }
    $handle = [DevPriority]::OpenProcess($PROCESS_SET_INFORMATION -bor $PROCESS_SET_QUOTA -bor $PROCESS_QUERY_LIMITED, $false, $id)
    if ($handle -eq [IntPtr]::Zero) {
        $err = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
        Write-Output "pid $id : OpenProcess failed (win32 $err)"
        continue
    }

    try {
        $okClass = [DevPriority]::SetPriorityClass($handle, [uint32]$classes[$Priority])
        $state = New-Object 'DevPriority+PROCESS_POWER_THROTTLING_STATE'
        $state.Version = $THROTTLING_VERSION
        if ($Restore.IsPresent) {
            # ControlMask 0 = hand the policy back to Windows
            $state.ControlMask = 0
            $state.StateMask = 0
        } else {
            # ControlMask EXECUTION_SPEED + StateMask 0 = opt OUT of EcoQoS throttling
            $state.ControlMask = $EXECUTION_SPEED
            $state.StateMask = 0
        }
        $size = [Runtime.InteropServices.Marshal]::SizeOf($state)
        $okThrottle = [DevPriority]::SetProcessInformation($handle, $ProcessPowerThrottling, [ref]$state, $size)
    } finally {
        [void][DevPriority]::CloseHandle($handle)
    }

    $after = try { (Get-Process -Id $id).PriorityClass } catch { 'unknown' }
    Write-Output ("pid {0} ({1}): priority {2} -> {3} (ok={4})  power-throttle-set={5}" -f `
            $id, $p.ProcessName, $before, $after, $okClass, $okThrottle)
}
