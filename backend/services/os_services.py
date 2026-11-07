"""Centralized platform-abstraction layer for VOD.RIP.

Consolidates scattered ``os.name`` / ``sys.platform`` checks into a single
module so cross-platform behaviour is consistent, auditable, and easy to fix.
"""

from __future__ import annotations

import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

from services import hidden_spawn

logger = logging.getLogger(__name__)


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_linux() -> bool:
    return sys.platform.startswith("linux")


# ===================================================================
# BUG 1: Platform-aware path sanitization
# ===================================================================

# Characters Windows rejects in file paths — only stripped on Windows
_WINDOWS_FORBIDDEN_CHARS = re.compile(r'[<>:\"/\\|?*]')
# Control characters (0x00-0x1f) are rejected by *all* platforms
_CONTROL_CHARS = re.compile(r"[\x00-\x1f]")
# Reserved device names on Windows — only checked on Windows
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_filename_component(value: str, fallback: str = "download") -> str:
    """Clean a single filename component for the current OS.

    On Windows, strips ``<>:"/\\|?*`` and rejects reserved device names.
    On macOS and Linux, only strips control characters (``\\x00-\\x1f``).
    Colons (``:``) are only stripped on Windows — they are valid on macOS
    (displayed as ``/`` in Finder) and on Linux.
    """
    if value is None:
        return fallback
    cleaned = _CONTROL_CHARS.sub("_", str(value)).strip(" .")
    if is_windows():
        cleaned = _WINDOWS_FORBIDDEN_CHARS.sub("_", cleaned)
        if not cleaned or cleaned.upper() in _WINDOWS_RESERVED_NAMES:
            return fallback
    if not cleaned:
        return fallback
    return cleaned


# ===================================================================
# BUG 2: macOS GPU detection via system_profiler
# ===================================================================

def _run_text(cmd: list[str], timeout: float = 8.0) -> str:
    try:
        proc = hidden_spawn.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.debug("os_services command failed %s: %s", cmd[:2], e)
        return ""


# Software / IddCx adapters that Win32_VideoController lists first on a
# lot of gaming PCs (Sunshine, Parsec, USB docks, "Virtual Display Driver").
# They are not compute GPUs and must never win vendor / encoder detection
# over a real NVIDIA/AMD/Intel card sitting later in the same list.
_VIRTUAL_DISPLAY_MARKERS = (
    "virtual display",
    "microsoft basic display",
    "microsoft hyper-v",
    "remote display",
    "iddcx",
    "indirect display",
    "parsec virtual",
    "usb display",
    "usb3 display",
    "spacedesk",
    "standard vga",
    "generic pnp monitor",
    "citrix",
    "orayidd",
)


def _is_virtual_display_adapter(name: str) -> bool:
    """True for software / IddCx display adapters (not a compute GPU)."""
    n = (name or "").strip().lower()
    if not n:
        return True
    return any(m in n for m in _VIRTUAL_DISPLAY_MARKERS)


def _gpu_names_nvidia_smi() -> List[str]:
    names: list[str] = []
    if not shutil.which("nvidia-smi"):
        return names
    out = _run_text(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
    for line in out.splitlines():
        line = line.strip()
        if line and line.lower() != "name" and not _is_virtual_display_adapter(line):
            names.append(line)
    return names


def _gpu_names_windows() -> List[str]:
    names: list[str] = []
    ps = (
        "Get-CimInstance Win32_VideoController | "
        "Select-Object -ExpandProperty Name"
    )
    out = _run_text(["powershell", "-NoProfile", "-Command", ps])
    for line in out.splitlines():
        line = line.strip()
        if line:
            names.append(line)
    if not names:
        # wmic fallback (older Windows)
        out = _run_text(["wmic", "path", "win32_VideoController", "get", "name"])
        for line in out.splitlines():
            line = line.strip()
            if line and line.lower() != "name":
                names.append(line)
    return [n for n in names if not _is_virtual_display_adapter(n)]


# ===================================================================
# BUG 3: Linux openers with fallback chain
# ===================================================================

# Ordered list of Linux open commands to try (first-found via shutil.which)
_LINUX_OPENERS = ["xdg-open", "gio", "exo-open", "gnome-open"]


def _find_linux_opener() -> Optional[str]:
    for cmd in _LINUX_OPENERS:
        if shutil.which(cmd):
            return cmd
    return None


def _wsl_windows_path(abspath: str) -> Optional[str]:
    """Map ``/mnt/c/Users/...`` to ``C:\\Users\\...`` for explorer.exe on WSL."""
    normalized = abspath.replace("\\", "/")
    if not normalized.startswith("/mnt/"):
        return None
    parts = [p for p in normalized.split("/") if p]
    if len(parts) < 2:
        return None
    drive = parts[1].upper()
    if len(drive) != 1 or not drive.isalpha():
        return None
    rest = parts[2:]
    if not rest:
        return f"{drive}:\\"
    return f"{drive}:\\" + "\\".join(rest)


def _wsl_explorer_exe() -> Optional[str]:
    for candidate in (
        shutil.which("explorer.exe"),
        "/mnt/c/Windows/explorer.exe",
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def _open_via_wsl_explorer(abspath: str, *, reveal: bool, is_file: bool) -> bool:
    explorer = _wsl_explorer_exe()
    win_path = _wsl_windows_path(abspath)
    if not explorer or not win_path:
        return False
    try:
        if reveal or is_file:
            escaped = win_path.replace('"', '\\"')
            hidden_spawn.Popen([explorer, f'/select,"{escaped}"'])
        else:
            hidden_spawn.Popen([explorer, win_path])
        return True
    except OSError as exc:
        logger.debug("WSL explorer open failed: %s", exc)
        return False


def _run_opener(cmd: list[str]) -> bool:
    try:
        proc = hidden_spawn.run(cmd, capture_output=True, timeout=15)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or b"").decode(errors="replace").strip()
            logger.warning("Opener failed (%s): %s", " ".join(cmd[:2]), err[:200])
            return False
        return True
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Opener failed (%s): %s", cmd[0], exc)
        return False


def open_file_or_folder(
    path: str,
    *,
    select_file: Optional[str] = None,
    reveal: bool = False,
) -> None:
    """Open *path* (file or folder) in the OS file manager.

    On Windows:
      - If *reveal* is True (or the path is a file), opens the parent
        folder and selects/highlights the file.
      - Otherwise opens the folder directly.

    On macOS:
      - If *reveal* or ``select_file``, uses ``open -R`` to reveal in Finder.
      - Otherwise uses ``open``.

    On Linux:
      - Uses the first available opener from: ``xdg-open``, ``gio``,
        ``exo-open``, ``gnome-open`` (checked via ``shutil.which``).
    """
    abspath = os.path.abspath(path)
    is_file = os.path.isfile(abspath)
    p = Path(abspath)

    if is_windows():
        # Windows file/folder opening is handled by main.py directly
        return
    if is_macos():
        cmd: list[str]
        if reveal or select_file or is_file:
            cmd = ["open", "-R", abspath]
        else:
            cmd = ["open", abspath]
        if not _run_opener(cmd):
            logger.warning("Could not open path in Finder: %s", abspath)
    elif is_wsl():
        if not _open_via_wsl_explorer(abspath, reveal=reveal, is_file=is_file):
            opener = _find_linux_opener()
            if opener is None:
                logger.warning(
                    "No file opener on WSL (tried explorer.exe and %s)",
                    ", ".join(_LINUX_OPENERS),
                )
                return
            target = str(p.parent) if (is_file and not reveal) else abspath
            if not _run_opener([opener, target]):
                logger.warning("Could not open path on WSL: %s", abspath)
    else:
        opener = _find_linux_opener()
        if opener is None:
            logger.warning("No file opener found on Linux (tried: %s)", ", ".join(_LINUX_OPENERS))
            return
        target = str(p.parent) if (is_file and not reveal) else abspath
        if not _run_opener([opener, target]):
            logger.warning("Could not open path on Linux: %s", abspath)
# ===================================================================
# Platform detection helpers
# ===================================================================


def is_wsl() -> bool:
    """Detect Windows Subsystem for Linux (WSL1/WSL2).

    WSL runs Linux syscalls on top of a Windows kernel. ``os.name`` is
    ``"posix"`` and ``sys.platform`` is ``"linux"`` on WSL, but the
    filesystem is backed by NTFS and Windows executables (``explorer.exe``)
    are accessible via ``/mnt/c/``. Detecting WSL is important because:

    - ``xdg-open`` is often missing or broken (should use ``explorer.exe``)
    - File paths on ``/mnt/c/`` need Windows-level sanitization
    - ``lspci`` works on WSL2 but not WSL1

    Uses ``/proc/version`` ("Microsoft" string) and ``WSL_DISTRO_NAME``
    environment variable as detection signals.
    """
    if not is_linux():
        return False
    if "WSL_DISTRO_NAME" in os.environ:
        return True
    try:
        version = Path("/proc/version").read_text(encoding="utf-8", errors="replace")
        return "microsoft" in version.lower()
    except OSError:
        return False


def is_cygwin_or_msys() -> bool:
    """Detect Cygwin or MSYS2 environment.

    ``os.name`` is ``"posix"`` but ``sys.platform`` is ``"cygwin"`` or
    ``"msys"``. These environments provide POSIX APIs on Windows but
    lack native Linux tools like ``lspci`` or ``xdg-open``.
    """
    return sys.platform in ("cygwin", "msys")


def is_freebsd() -> bool:
    return sys.platform.startswith("freebsd")


def platform_label() -> str:
    if is_windows():
        return "Windows"
    if is_macos():
        return "macOS"
    if is_wsl():
        return "WSL"
    if is_cygwin_or_msys():
        return sys.platform  # "cygwin" or "msys"
    if is_freebsd():
        return "FreeBSD"
    if is_linux():
        return "Linux"
    return sys.platform


# ===================================================================
# GPU detection
# ===================================================================

def _gpu_names_linux() -> List[str]:
    names: list[str] = []
    if shutil.which("lspci"):
        out = _run_text(["lspci"])
        for line in out.splitlines():
            if re.search(r"vga|3d|display", line, re.I):
                names.append(line.split(":", 2)[-1].strip())
    return names


def _gpu_names_macos() -> List[str]:
    """Fetch GPU names on macOS via ``system_profiler SPDisplaysDataType``."""
    names: list[str] = []
    out = _run_text(["system_profiler", "SPDisplaysDataType"])
    for line in out.splitlines():
        m = re.match(r"\s*Chipset Model:\s*(.+)", line)
        if m:
            names.append(m.group(1).strip())
        m = re.match(r"\s*Metal Family:\s*(.+)", line)
        if m:
            family = m.group(1).strip()
            if family and "Supported" not in family:
                names.append(f"Apple {family}")
    return names


# One adapter probe per 5 minutes, not one per caller.
#
# `list_gpu_names()` is two child processes (nvidia-smi + a powershell
# Get-CimInstance), and it had no cache at all: every caller that wanted a vendor
# name re-spawned both. Measured cadence before this: one powershell.exe and one
# nvidia-smi.exe per CALL (detect_gpu_vendor is not itself cached, unlike
# detect_encoders). A console program spawned per request is a window per request
# on a box whose default terminal host paints consoles.
#
# 300 s because adapters do not change under a running app: the value is only
# wrong for someone hot-plugging a GPU, and the next probe picks it up. The lock
# coalesces concurrent callers onto ONE probe instead of letting a cold start
# spawn a copy per thread.
_GPU_NAMES_TTL_S = 300.0
_gpu_names_lock = threading.Lock()
_gpu_names_cache: Optional[tuple] = None  # (monotonic stamp, names)


def _probe_gpu_names() -> List[str]:
    """Adapter names from the platform, unfiltered one spawn at a time."""
    if is_windows():
        names: List[str] = []
        for name in _gpu_names_nvidia_smi() + _gpu_names_windows():
            if name not in names:
                names.append(name)
        return names
    if is_macos():
        return _gpu_names_macos()
    return _gpu_names_linux()


def list_gpu_names() -> List[str]:
    """Adapter names for vendor/encoder detection, cached for 300 s.

    Compute GPUs from nvidia-smi come FIRST (the real card). WMI names are
    appended after filtering software virtual-display adapters so a
    'Virtual Display Driver' listed first by Windows never shadows an RTX
    sitting next to it.
    """
    global _gpu_names_cache
    with _gpu_names_lock:
        cached = _gpu_names_cache
        if cached is not None and time.monotonic() - cached[0] < _GPU_NAMES_TTL_S:
            return list(cached[1])
        names = [n for n in _probe_gpu_names() if not _is_virtual_display_adapter(n)]
        _gpu_names_cache = (time.monotonic(), names)
        return list(names)


def clear_gpu_names_cache() -> None:
    """Force the next ``list_gpu_names()`` to re-probe (tests, re-detect)."""
    global _gpu_names_cache
    with _gpu_names_lock:
        _gpu_names_cache = None


# ===================================================================
# BUG 5: Kill child processes by tracked PID (not broad taskkill/pkill)
# ===================================================================

# Track ffmpeg child PIDs so shutdown only kills *our* processes.
_CHILD_PIDS: set[int] = set()
_CHILD_PIDS_LOCK = threading.Lock()


def register_child_pid(pid: int) -> None:
    """Track a child process PID for targeted cleanup on shutdown."""
    with _CHILD_PIDS_LOCK:
        _CHILD_PIDS.add(pid)


def unregister_child_pid(pid: int) -> None:
    """Remove a PID from tracking (e.g. normal process exit)."""
    with _CHILD_PIDS_LOCK:
        _CHILD_PIDS.discard(pid)


def _pid_looks_like_ffmpeg(pid: int) -> bool:
    """Best-effort guard against PID reuse killing the wrong process."""
    if pid <= 0:
        return False
    if is_windows():
        out = _run_text(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
        return "ffmpeg" in out.lower()
    try:
        # Linux
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", errors="replace")
        return "ffmpeg" in cmdline.lower()
    except (OSError, FileNotFoundError):
        logger.debug("os_services: swallowed in a best-effort path", exc_info=True)
    try:
        out = _run_text(["ps", "-o", "comm=", "-p", str(pid)])
        return "ffmpeg" in out.lower()
    except (OSError, subprocess.CalledProcessError):
        return False


def _kill_pid(pid: int) -> None:
    """Kill a single process by PID (cross-platform).

    The identity guard always runs: a PID recorded at spawn time can be
    recycled by the OS onto an unrelated process before shutdown/cancel, and
    killing that process (``taskkill /F /T``) would take out someone else's
    work. Tracking the PID is not proof that the PID is still ours.
    """
    if pid <= 0:
        return
    if not _pid_looks_like_ffmpeg(pid):
        logger.warning("Skipping kill pid=%d — process is not ffmpeg", pid)
        return
    try:
        if is_windows():
            hidden_spawn.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=5,
            )
        else:
            os.kill(pid, 9)
    except ProcessLookupError:
        logger.debug("os_services: swallowed in a best-effort path", exc_info=True)  # Already exited
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("kill_pid(%d): %s", pid, exc)


def kill_child_processes() -> None:
    """Kill ffmpeg child processes that we explicitly registered.

    Historically this function also ran ``taskkill /IM ffmpeg.exe`` (image-name
    wildcard) as a fallback for "legacy" ffmpeg processes that hadn't been
    wired into PID tracking. The fallback was removed (F5 in ANTIVIRUS_AUDIT):
    image-name wildcards can match other users' ffmpeg processes, and
    ``taskkill /IM`` is a top-tier EDR heuristic. Every ffmpeg child the
    application launches is now tracked via ``register_child_pid`` at
    ``ytdlp_service._track_ffmpeg_proc`` (and equivalent call sites).
    If a process is somehow not tracked, it will be left running — the user's
    next download will not be harmed, and a phantom kill of another user's
    ffmpeg is the worst-case behaviour we are explicitly avoiding.
    """
    with _CHILD_PIDS_LOCK:
        pids = list(_CHILD_PIDS)
        _CHILD_PIDS.clear()
    for pid in pids:
        logger.info("Killing tracked ffmpeg child pid=%d", pid)
        _kill_pid(pid)


# ===================================================================
# BUG 4: Folder picker with cross-platform fallbacks
# ===================================================================


def pick_folder() -> tuple[Optional[str], Optional[str]]:
    """Show a native folder picker dialog.

    Strategy:
      1. tkinter (works on all platforms with Python Tcl/Tk).
      2. Windows fallback: PowerShell + System.Windows.Forms.
      3. macOS fallback: ``osascript`` (AppleScript).
      4. Linux fallback: ``zenity`` (GNOME) or ``kdialog`` (KDE).

    Returns ``(path, error_message)``.
    """
    err_msg: Optional[str] = None
    result_q: queue.Queue = queue.Queue(maxsize=1)

    def _tk_worker() -> None:
        try:
            path = _tk_pick_folder()
            result_q.put(("ok", path))
        # survival guarantee for daemon thread worker — catch all to report on result queue
        except Exception as exc:
        # best-effort — result_q.put(("ok", path))
            result_q.put(("err", str(exc)))

    t = threading.Thread(target=_tk_worker, daemon=True)
    t.start()
    t.join(timeout=125)
    if not result_q.empty():
        kind, value = result_q.get()
        if kind == "ok" and value:
            return value, None
        if kind == "err":
            err_msg = str(value)

    # Fallbacks per platform
    if err_msg is None:
        err_msg = "Folder picker cancelled or unavailable."

    # Windows fallback handled separately (tkinter on Windows works fine)
    if is_macos():
        path = _pick_folder_macos_fallback()
        if path:
            return path, None
    else:
        path = _pick_folder_linux_fallback()
        if path:
            return path, None

    return None, err_msg


def _tk_pick_folder() -> Optional[str]:
    """Native folder dialog via tkinter."""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    root.update_idletasks()
    try:
        path = filedialog.askdirectory(title="Choose download folder", parent=root)
        return path or None
    finally:
        try:
            root.destroy()
        except (tk.TclError, RuntimeError):
            logger.debug("os_services: swallowed in a best-effort path", exc_info=True)

def _pick_folder_macos_fallback() -> Optional[str]:
    """Use AppleScript to show a native folder picker."""
    script = (
        'tell application "System Events"\n'
        '  activate\n'
        '  set folderPath to choose folder with prompt "Choose download folder"\n'
        '  return POSIX path of folderPath\n'
        'end tell'
    )
    try:
        out = hidden_spawn.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=30,
        )
        path = (out.stdout or "").strip()
        return path if path else None
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        logger.debug("osascript folder picker failed: %s", exc)
        return None


def _pick_folder_linux_fallback() -> Optional[str]:
    """Try zenity (GNOME) or kdialog (KDE) for native folder picker."""
    if shutil.which("zenity"):
        try:
            out = hidden_spawn.run(
                ["zenity", "--file-selection", "--directory",
                 "--title=Choose download folder"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            path = (out.stdout or "").strip()
            return path if path else None
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            logger.debug("zenity folder picker failed: %s", exc)
    if shutil.which("kdialog"):
        try:
            out = hidden_spawn.run(
                ["kdialog", "--getexistingdirectory", "--title=Choose download folder"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            path = (out.stdout or "").strip()
            return path if path else None
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            logger.debug("kdialog folder picker failed: %s", exc)
    return None


assert _wsl_windows_path("/mnt/c/Users/test/file.mp4") == "C:\\Users\\test\\file.mp4"
