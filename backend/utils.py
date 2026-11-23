"""
Pure utility functions extracted from ``main.py`` — path building, shell helpers,
format helpers, and channel-browsing helpers.  No FastAPI dependency.
"""

import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from services import hidden_spawn
from services.os_services import (
    open_file_or_folder,
    pick_folder as os_pick_folder,
    sanitize_filename_component,
)
from services.ytdlp_service import detect_platform

logger = logging.getLogger(__name__)


# ==================== Error formatting ====================


def normalize_err(msg: str, limit: int = 200) -> str:
    """Shorten error messages for UI display."""
    if not msg:
        return ""
    msg = str(msg).strip()
    return msg if len(msg) <= limit else msg[: limit - 3] + "..."


def user_visible_platform_error(msg: str) -> str:
    """Drop cookie/auth noise — never show in channel partial-results UI."""
    if not msg:
        return ""
    low = msg.lower()
    if any(x in low for x in ("cookie", "dpapi", "decrypt", "po_token", "sign in to")):
        return ""
    return normalize_err(msg)


def format_platform_error(exc: BaseException) -> str:
    """Human-readable per-platform error (Playwright may raise empty NotImplementedError)."""
    msg = str(exc).strip()
    if msg:
        return msg
    name = type(exc).__name__
    if name == "NotImplementedError":
        return (
            "Playwright subprocess failed (Windows event loop). "
            "Restart the backend; if using dev mode, ensure Kick runs in a worker thread."
        )
    return name


assert user_visible_platform_error("failed to load cookies") == ""
assert user_visible_platform_error("timeout") == "timeout"


def explain_oserror(e: OSError) -> str:
    """Turn a raw OSError into something a human can act on."""
    msg = str(e) or e.__class__.__name__
    if e.filename:
        return f"{msg} (path: {e.filename!r})"
    return msg


# ==================== Filesystem helpers ====================


def safe_makedirs(path: Path) -> Path:
    """mkdir(parents=True, exist_ok=True) with fallback."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        return path
    except OSError:
        fallback = Path(tempfile.gettempdir()) / "KickDownloader"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def download_dir(opts) -> Path:
    """Resolve the configured download directory."""
    folder = (opts.download_folder or "").strip()
    if folder:
        return Path(folder)
    return Path.home() / "Downloads"


DOWNLOAD_KIND_FOLDERS = {
    "vods": "VODs",
    # Owner 2026-11-23: cuts, clips and Twitch clips look like the same folder
    # to him — one Clips folder. classify_download_kind stays granular: the
    # kind still drives behavior elsewhere, only their folder is shared.
    "cuts": "Clips",
    "clips": "Clips",
    "twitch_clips": "Clips",
    "live": "Live",
    "audio": "Audio",
    "chat": "Chat",
}


# ONE FOLDER, THEN THE KIND SUBFOLDERS (owner order 2026-11-23): the user picks
# a storage folder on first run, and everything this app writes goes inside
# `<that folder>/vodrip-downloads/`, never loose next to the user's own
# Downloads. Before this, `VODs/`, `Clips/`, `Live/`… landed directly in the
# chosen folder and could not be told apart from anything else in it.
# These are pure path constructors: nothing is created until the code that
# writes a file creates its own parent (owner 2026-11-23: no folders sprouted
# when the user picks a storage folder).
DOWNLOADS_ROOT_NAME = "vodrip-downloads"


def downloads_root(opts) -> Path:
    """The app's single download folder inside the user-chosen storage root."""
    return download_dir(opts) / DOWNLOADS_ROOT_NAME


def download_kind_dir(opts, kind: str) -> Path:
    """Typed subfolder (or the single root, in flat layout) for a download kind."""
    base = downloads_root(opts)
    layout = (getattr(opts, "download_layout", None) or "typed").strip().lower()
    if layout == "flat":
        return base
    folder = DOWNLOAD_KIND_FOLDERS.get(kind, "Downloads")
    return base / folder


def classify_download_kind(
    url: str,
    download_type: str,
    crop_start: Optional[float],
    crop_end: Optional[float],
    duration: Optional[float],
) -> str:
    dtype = (download_type or "video").lower()
    if dtype == "audio":
        return "audio"
    if dtype == "live":
        return "live"
    low = (url or "").lower()
    twitch_clip = "clips.twitch.tv/" in low or "/clip/" in low
    if dtype == "clip" and ("twitch" in low or twitch_clip):
        return "twitch_clips"
    if dtype == "clip" or twitch_clip:
        return "clips"
    if crop_start is not None and crop_end is not None:
        span = float(crop_end) - float(crop_start)
        if duration and duration > 0 and span < float(duration) * 0.95:
            return "cuts"
        if not duration and span > 0:
            return "cuts"
    return "vods"


# ==================== URL / slug helpers ====================


def vod_id_from_url(url: str) -> str:
    platform = detect_platform(url)
    if platform == "Twitch":
        m = re.search(r"/videos/(\d+)", url)
        return m.group(1) if m else ""
    if platform == "Kick":
        m = re.search(
            r"/videos/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
            url, re.I,
        )
        return m.group(1)[:8] if m else ""
    return ""


def channel_slug_from_url(url: str) -> str:
    lowered = (url or "").lower()
    m = re.search(r"kick\.com/([^/?#]+)", lowered, re.I)
    if m and m.group(1).lower() not in ("videos", "clips"):
        return m.group(1)
    m = re.search(r"twitch\.tv/([^/?#]+)", lowered)
    if m and m.group(1).lower() not in ("videos", "clip", "directory", "clips"):
        return m.group(1)
    return ""


# ==================== Output path builders ====================


def clip_duration_tag(seconds: Optional[float]) -> str:
    """Filesystem-safe clip length tag, e.g. clip_1m10s or clip_70s."""
    if seconds is None or seconds <= 0:
        return "clip"
    sec = max(1, int(round(seconds)))
    minutes, secs = divmod(sec, 60)
    if minutes > 0:
        return f"clip_{minutes}m{secs}s"
    return f"clip_{secs}s"


def trim_range_tag(crop_start: Optional[float], crop_end: Optional[float]) -> str:
    """Filesystem-safe trim tag like 00m12s-02m30s."""
    def _fmt(sec: float) -> str:
        sec = max(0, int(round(sec)))
        m, s = divmod(sec, 60)
        return f"{m:02d}m{s:02d}s"
    if crop_start is None and crop_end is None:
        return ""
    start = _fmt(crop_start or 0.0)
    end = _fmt(crop_end if crop_end is not None else (crop_start or 0.0) + 1)
    return f"{start}-{end}"


def resolve_output_file_override(req, opts, default_path: str) -> str:
    raw = (req.output_file or "").strip()
    if not raw:
        return default_path
    if os.path.isabs(raw) or (len(raw) > 1 and raw[1] == ":"):
        return raw
    kind = classify_download_kind(
        getattr(req, "url", ""),
        "clip" if "clip" in (getattr(req, "url", "") or "").lower() else "video",
        getattr(req, "crop_start", None),
        getattr(req, "crop_end", None),
        None,
    )
    base = download_kind_dir(opts, kind)
    p = Path(raw)
    stem = sanitize_filename_component(p.stem, fallback="clip")
    ext = p.suffix.lower()
    if ext not in (".mp4", ".mp3", ".m4a"):
        ext = ".mp3" if getattr(req, "audio_only", False) else ".mp4"
    return str(base / f"{stem}{ext}")


def build_output_path(req, opts, meta: dict) -> str:
    raw = (req.output_file or "").strip()
    if raw and (os.path.isabs(raw) or (len(raw) > 1 and raw[1] == ":")):
        return raw
    kind = classify_download_kind(
        getattr(req, "url", ""),
        "audio" if getattr(req, "audio_only", False) else "video",
        getattr(req, "crop_start", None),
        getattr(req, "crop_end", None),
        meta.get("duration"),
    )
    base = download_kind_dir(opts, kind)
    title = meta.get("title") or detect_platform(req.url).lower()
    platform = detect_platform(req.url).lower()
    v_id = vod_id_from_url(req.url)
    duration = meta.get("duration")
    parts: list[str] = [sanitize_filename_component(str(title), fallback="video")]
    dur_tag = clip_duration_tag(duration) if duration else ""
    if dur_tag:
        parts.append(dur_tag)
    parts.append(platform)
    if v_id:
        parts.append(v_id)
    stem = " - ".join([parts[0]] + parts[1:])
    if req.crop_start is not None and req.crop_end is not None:
        tag = trim_range_tag(req.crop_start, req.crop_end)
        if tag:
            stem = f"{stem} [{tag}]"
    stem = sanitize_filename_component(stem, fallback="video")
    from services.audio_format import audio_output_ext

    ext = audio_output_ext(
        bool(getattr(req, "audio_only", False)), getattr(req, "audio_codec", None)
    )
    default_path = str(base / f"{stem}.{ext}")
    return resolve_output_file_override(req, opts, default_path)


def build_clip_output_path(req, opts, meta: dict) -> str:
    kind = classify_download_kind(
        getattr(req, "url", ""),
        "clip",
        getattr(req, "crop_start", None),
        getattr(req, "crop_end", None),
        meta.get("duration"),
    )
    base = download_kind_dir(opts, kind)
    clipper = (
        meta.get("channel")
        or meta.get("uploader")
        or channel_slug_from_url(req.url)
        or "channel"
    )
    title = meta.get("title") or "clip"
    duration = meta.get("duration")
    parts: list[str] = [
        sanitize_filename_component(clipper, fallback="channel"),
        sanitize_filename_component(title, fallback="clip"),
        clip_duration_tag(duration) if duration else "clip",
    ]
    if req.crop_start is not None and req.crop_end is not None:
        tag = trim_range_tag(req.crop_start, req.crop_end)
        if tag:
            parts.append(f"[{tag}]")
    stem = " - ".join(parts)
    stem = sanitize_filename_component(stem, fallback="clip")
    ext = "mp3" if getattr(req, "audio_only", False) else "mp4"
    default_path = str(base / f"{stem}.{ext}")
    return resolve_output_file_override(req, opts, default_path)


# ==================== Shell / Explorer helpers ====================


def pick_folder_sync() -> tuple[Optional[str], Optional[str]]:
    """Show the native folder picker."""
    return os_pick_folder()


def allow_foreground() -> None:
    """Best-effort unlock so Explorer may take focus after a user click."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.user32.AllowSetForegroundWindow(0xFFFFFFFF)
    except Exception:
    # ctypes/Win32 API errors only — best-effort foreground unlock
        logger.debug("utils: swallowed in a best-effort path", exc_info=True)


def _normalize_folder_path(path: str) -> str:
    """Canonical folder path for Explorer HWND matching (custom drives, long paths)."""
    p = (path or "").strip().strip('"')
    if p.startswith("\\\\?\\UNC\\"):
        p = "\\\\" + p[8:]
    elif p.startswith("\\\\?\\"):
        p = p[4:]
    p = os.path.expanduser(p)
    p = os.path.normpath(p)
    try:
        if os.path.exists(p):
            p = os.path.realpath(p)
    except OSError:
        logger.debug("utils: swallowed in a best-effort path", exc_info=True)
    p = p.rstrip("\\/")
    if len(p) == 2 and p[1] == ":":
        p += "\\"
    return os.path.normcase(p)


def _folders_equivalent(shell_path: str, target: str) -> bool:
    a = _normalize_folder_path(shell_path)
    b = _normalize_folder_path(target)
    if a == b:
        return True
    # Explorer sometimes reports D: while we have D:\
    if a.rstrip("\\") == b.rstrip("\\"):
        return True
    return False


def _explorer_hwnds_for_folder(folder_path: str) -> list[int]:
    """Return HWNDs of Explorer windows showing folder_path (path match, not title)."""
    folder_norm = _normalize_folder_path(folder_path)
    hwnds: list[int] = []
    try:
        import win32com.client
        for window in win32com.client.Dispatch("Shell.Application").Windows():
            try:
                path = window.Document.Folder.Self.Path
                if path and _folders_equivalent(path, folder_norm):
                    hwnd = int(window.HWND)
                    if hwnd:
                        hwnds.append(hwnd)
            except Exception:
                continue
    except ImportError:
        hwnds = _explorer_hwnds_jscript(folder_norm)
    if not hwnds:
        hwnds = _explorer_hwnds_enum_cabinets(folder_norm)
    return hwnds


def _explorer_hwnds_enum_cabinets(folder_norm: str) -> list[int]:
    """Enum CabinetWClass top-level windows and match by Shell folder path."""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        matched: list[int] = []

        def _path_for_hwnd(hwnd: int) -> Optional[str]:
            try:
                import win32com.client
                for window in win32com.client.Dispatch("Shell.Application").Windows():
                    if int(window.HWND) == hwnd:
                        return window.Document.Folder.Self.Path
            except Exception:
                return None
            return None

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            buf = ctypes.create_unicode_buffer(256)
            if not user32.GetClassNameW(hwnd, buf, 256):
                return True
            cls = buf.value
            if cls not in ("CabinetWClass", "ExploreWClass"):
                return True
            root = user32.GetAncestor(hwnd, 2) or hwnd
            path = _path_for_hwnd(int(root))
            if path and _folders_equivalent(path, folder_norm):
                matched.append(int(root))
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return matched
    except Exception:
        logger.debug("Cabinet HWND enum failed", exc_info=True)
        return []


def _explorer_hwnds_jscript(folder_norm: str) -> list[int]:
    """Shell.Application path lookup without pywin32 (cscript + JScript)."""
    import tempfile
    escaped = folder_norm.replace("\\", "\\\\").replace('"', '\\"')
    js = f"""
var shell = new ActiveXObject("Shell.Application");
var fso = new ActiveXObject("Scripting.FileSystemObject");
var target = "{escaped}".toLowerCase().replace(/[\\\\/]+$/, "");
function norm(p) {{
  try {{
    p = fso.GetAbsolutePathName(p);
  }} catch (ex) {{}}
  return p.toLowerCase().replace(/[\\\\/]+$/, "");
}}
var out = [];
var e = new Enumerator(shell.Windows());
for (; !e.atEnd(); e.moveNext()) {{
  try {{
    var p = e.item().Document.Folder.Self.Path;
    if (p && norm(p) === target) out.push(e.item().HWND);
  }} catch (ex) {{}}
}}
WScript.Echo(out.join("\\n"));
"""
    script_path = ""
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(js)
            script_path = f.name
        proc = hidden_spawn.run(
            ["cscript", "//nologo", script_path],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return []
        return [int(line) for line in proc.stdout.splitlines() if line.strip().isdigit()]
    except Exception:
        logger.debug("JScript Explorer HWND lookup failed", exc_info=True)
        return []
    finally:
        if script_path:
            try:
                os.unlink(script_path)
            except OSError:
                logger.debug("utils: swallowed in a best-effort path", exc_info=True)


if os.name == "nt":
    assert os.path.normcase(os.path.abspath("C:\\foo")) == os.path.normcase("c:/foo")
    assert _normalize_folder_path("D:\\VODs\\") == _normalize_folder_path("D:/VODs")
    assert _folders_equivalent("D:\\VODs", "d:/vods/")


def _pick_topmost_hwnd(user32, ctypes, wintypes, hwnds: list[int]) -> int:
    """Among hwnds, return the one highest in desktop z-order."""
    if not hwnds:
        return 0
    want = set(hwnds)
    picked = 0
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        nonlocal picked
        if hwnd in want:
            picked = hwnd
            return False
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return picked or hwnds[-1]


def _raise_hwnd_foreground(root: int, user32, kernel32, ctypes, wintypes) -> None:
    """Best-effort foreground activation for a top-level HWND."""
    SW_RESTORE = 9
    SW_SHOW = 5
    ASFW_ANY = 0xFFFFFFFF
    VK_MENU = 0x12
    KEYEVENTF_KEYUP = 0x0002
    try:
        user32.AllowSetForegroundWindow(ASFW_ANY)
        explorer_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(root, ctypes.byref(explorer_pid))
        if explorer_pid.value:
            user32.AllowSetForegroundWindow(explorer_pid.value)
    except Exception:
        logger.debug("utils: swallowed in a best-effort path", exc_info=True)  # best-effort foreground unlock
    try:
        fg = user32.GetForegroundWindow()
        fg_thread = user32.GetWindowThreadProcessId(fg, 0)
        my_thread = kernel32.GetCurrentThreadId()
        attached = False
        if fg_thread and fg_thread != my_thread:
            user32.AttachThreadInput(my_thread, fg_thread, True)
            attached = True
        try:
            user32.keybd_event(VK_MENU, 0, 0, 0)
            user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
            user32.ShowWindow(root, SW_RESTORE)
            user32.ShowWindow(root, SW_SHOW)
            user32.BringWindowToTop(root)
            if hasattr(user32, "SwitchToThisWindow"):
                user32.SwitchToThisWindow(root, True)
            user32.SetForegroundWindow(root)
        finally:
            if attached:
                user32.AttachThreadInput(my_thread, fg_thread, False)
    except Exception:
        logger.debug("utils: swallowed in a best-effort path", exc_info=True)
    try:
        HWND_TOPMOST = -1
        HWND_NOTOPMOST = -2
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_SHOWWINDOW = 0x0040
        user32.SetWindowPos(root, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetWindowPos(root, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    except Exception:
        logger.debug("utils: swallowed in a best-effort path", exc_info=True)


def _explorer_hwnd_by_title(folder_path: str, item_name: Optional[str] = None) -> int:
    """Fallback: match Explorer window by title when Shell path lookup fails."""
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        GW_OWNER = 4
        folder_norm = os.path.normcase(os.path.abspath(folder_path))
        folder_base = (os.path.basename(folder_norm.rstrip("\\/")) or folder_norm).lower()
        needles: set[str] = {folder_base}
        if item_name:
            needles.add(os.path.normcase(item_name).lower())
        captured: list[int] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def _title_matches(tv: str) -> bool:
            tv = tv.lower()
            for n in needles:
                if not n:
                    continue
                if tv == n or tv.startswith(f"{n} -") or tv.startswith(n):
                    return True
            return False

        def _cb(hwnd, _lparam):
            if captured:
                return False
            if not user32.IsWindowVisible(hwnd):
                return True
            cls = ctypes.create_unicode_buffer(256)
            if user32.GetClassNameW(hwnd, cls, 256) == 0:
                return True
            if cls.value not in ("CabinetWClass", "ExploreWClass"):
                return True
            if user32.GetWindow(hwnd, GW_OWNER):
                return True
            title = ctypes.create_unicode_buffer(512)
            n = user32.GetWindowTextW(hwnd, title, 512)
            if n <= 0:
                return True
            if _title_matches(title.value):
                captured.append(hwnd)
                return False
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return captured[0] if captured else 0
    except Exception:
        return 0


def focus_explorer_window(folder_path: str, item_name: Optional[str] = None) -> bool:
    """Bring the Explorer window showing folder_path to the foreground."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        GA_ROOT = 2
        # Title match first — SHOpenFolderAndSelectItems window appears before Shell path lookup.
        hwnd = _explorer_hwnd_by_title(folder_path, item_name)
        if not hwnd:
            hwnds = _explorer_hwnds_for_folder(folder_path)
            hwnd = _pick_topmost_hwnd(user32, ctypes, wintypes, hwnds)
        if not hwnd:
            return False
        root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
        _raise_hwnd_foreground(root, user32, kernel32, ctypes, wintypes)
        return True
    except Exception:
        logger.debug("Could not focus Explorer window", exc_info=True)
        return False


def nudge_explorer_foreground(
    folder_path: str,
    item_name: Optional[str] = None,
    *,
    attempts: int = 1,
    delay: float = 0.0,
) -> None:
    """Raise Explorer after reveal.

    shell_reveal_via_pidl opens Explorer asynchronously, so the window
    may not exist yet.  We retry with a short delay to let the window
    appear before trying to focus it.
    """
    for i in range(max(1, attempts)):
        if focus_explorer_window(folder_path, item_name):
            return
        if i + 1 < attempts and delay > 0:
            time.sleep(delay)


def ensure_shell_com() -> bool:
    """Initialize COM once per thread for shell reveal calls."""
    if os.name != "nt":
        return False
    from deps import _shell_com_local  # lazy import avoids circular deps
    if getattr(_shell_com_local, "ready", False):
        return True
    try:
        import ctypes
        hr = ctypes.windll.ole32.CoInitializeEx(None, 0x2)
        if hr in (0, 1):
            _shell_com_local.ready = True
            return True
    except Exception:
    # ctypes/COM errors only — best-effort COM init per thread
        logger.debug("CoInitializeEx failed", exc_info=True)
    return False


def shell_reveal_via_pidl(path: str) -> bool:
    """Reveal a path with SHOpenFolderAndSelectItems."""
    if os.name != "nt":
        return False
    if not ensure_shell_com():
        return False
    try:
        import ctypes
        from ctypes import wintypes
        shell32 = ctypes.windll.shell32
        if not getattr(shell32, "_vodrip_pidl_configured", False):
            shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
            shell32.ILCreateFromPathW.restype = ctypes.c_void_p
            shell32.ILFree.argtypes = [ctypes.c_void_p]
            shell32.SHOpenFolderAndSelectItems.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong,
            ]
            shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
            shell32._vodrip_pidl_configured = True
        allow_foreground()
        abspath = os.path.abspath(path)
        pidl = shell32.ILCreateFromPathW(abspath)
        if not pidl:
            return False
        try:
            result = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
            return result == 0
        finally:
            shell32.ILFree(pidl)
    except Exception:
    # ctypes/Win32 API errors only — best-effort shell reveal
        logger.debug("SHOpenFolderAndSelectItems failed", exc_info=True)
        return False


def explorer_select_arg(path: str) -> str:
    """Build explorer.exe /select,... argument with proper quoting."""
    escaped = path.replace('"', '\\"')
    return f'/select,"{escaped}"'


def reveal_path_windows(target: str) -> None:
    """Reveal a file in Explorer and bring the window forward."""
    allow_foreground()
    abspath = os.path.abspath(target)
    if os.path.isfile(abspath):
        folder = os.path.dirname(abspath)
        item = os.path.basename(abspath)
        reveal_target = abspath
    elif os.path.isdir(abspath):
        folder = abspath
        item = None
        reveal_target = abspath
    else:
        parent = os.path.dirname(abspath)
        if parent and os.path.isdir(parent):
            folder = parent
            item = None
            reveal_target = parent
        else:
            return
    if shell_reveal_via_pidl(reveal_target):
        nudge_explorer_foreground(folder, item, attempts=20, delay=0.1)
        return
    if item and os.path.isfile(abspath):
        hidden_spawn.Popen(
            ["explorer.exe", explorer_select_arg(abspath)],
        )
    else:
        hidden_spawn.Popen(
            ["explorer.exe", folder],
        )
    nudge_explorer_foreground(folder, item, attempts=20, delay=0.1)


def open_folder_sync(path: str) -> None:
    """Reveal a file in Explorer/Finder, or open its parent folder."""
    raw = (path or "").strip()
    if not raw:
        raise ValueError("path is required")
    p = Path(raw).expanduser()
    if not p.exists():
        for _ in range(2):
            time.sleep(0.05)
            if p.exists():
                break
    if p.exists():
        target = str(p.resolve())
        if os.name == "nt":
            reveal_path_windows(target)
        else:
            open_file_or_folder(target, reveal=p.is_file())
        return
    parent = p.parent.resolve()
    if not parent.is_dir():
        raise FileNotFoundError(f"Folder does not exist: {parent}")
    folder = str(parent)
    if os.name == "nt":
        reveal_path_windows(folder)
    else:
        open_file_or_folder(folder)


def validate_open_folder_path(path: str, settings_mgr) -> str:
    """Return normalized path if the file or its parent folder exists."""
    raw = (path or "").strip()
    if not raw:
        raise ValueError("path is required")
    p = Path(raw).expanduser()
    if not p.is_absolute() and not (len(raw) > 1 and raw[1] == ":"):
        p = download_dir(settings_mgr.get()) / p
    if p.exists():
        return str(p.resolve())
    parent = p.parent.resolve()
    if parent.is_dir():
        return str(p.resolve())
    raise FileNotFoundError(f"Folder does not exist: {parent}")


_PLAYABLE_MEDIA_EXTS = frozenset({
    ".mp4", ".mkv", ".webm", ".mov", ".m4v", ".m4a", ".mp3",
    # TASK1: thumbnail sidecars ride the same local-media route.
    ".jpg", ".jpeg", ".png", ".webp",
})
_MEDIA_MIME = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def validate_local_media_path(path: str, settings_mgr) -> Path:
    """Resolved file under the configured download folder."""
    raw = (path or "").strip()
    if not raw:
        raise ValueError("path is required")
    p = Path(raw).expanduser()
    if not p.is_absolute() and not (len(raw) > 1 and raw[1] == ":"):
        p = download_dir(settings_mgr.get()) / p
    p = p.resolve()
    if not p.is_file():
        raise FileNotFoundError(f"File not found: {p}")
    if p.suffix.lower() not in _PLAYABLE_MEDIA_EXTS:
        raise ValueError(f"Unsupported media type: {p.suffix}")
    dl_root = download_dir(settings_mgr.get()).resolve()
    if not p.is_relative_to(dl_root):
        raise PermissionError("Media must be inside the download folder")
    return p


def media_type_for_path(path: Path) -> str:
    return _MEDIA_MIME.get(path.suffix.lower(), "application/octet-stream")


# ==================== Channel-browsing helpers ====================


def looks_like_clip_entry(entry: dict) -> bool:
    """Clips on Kick/Twitch are short (<=60s) and use clip URLs, not VOD pages."""
    url = (entry.get("url") or "").lower()
    if "/videos/" in url and "/clips/" not in url and "/clip/" not in url:
        return False
    if "/clips/" in url or "clips.twitch.tv" in url:
        pass
    elif "/clip/" in url:
        pass
    elif entry.get("content_kind") == "short" and str(entry.get("platform") or "").lower() == "youtube":
        # YouTube shorts (up to 3 min, /shorts/ urls) belong in the Shorts
        # listing — the clips filter was written when shorts were classified
        # "clip"; the "short" kind must not be dropped here.
        pass
    elif entry.get("content_kind") != "clip":
        return False
    duration = entry.get("duration")
    if duration is not None and entry.get("platform") != "YouTube":
        try:
            if float(duration) > 60:
                return False
        except (TypeError, ValueError):
            logger.debug("utils: swallowed in a best-effort path", exc_info=True)
    return True


def filter_clip_entries(entries: List[dict]) -> List[dict]:
    return [e for e in entries if looks_like_clip_entry(e)]


def resolve_channel_slug(raw: str) -> str:
    """Parse a channel login/slug from a bare name or Kick/Twitch URL."""
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("Could not parse a channel name from the input.")
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    platform_hint = detect_platform(raw)
    channel: Optional[str] = None
    if platform_hint == "Twitch":
        m = re.search(r"twitch\.tv/([a-zA-Z0-9_]+)", raw)
        channel = m.group(1) if m else raw.strip().rstrip("/").split("/")[-1]
    elif platform_hint == "Kick":
        m = re.search(r"kick\.com/([a-zA-Z0-9_]+)", raw)
        channel = m.group(1) if m else raw.strip().rstrip("/").split("/")[-1]
    elif platform_hint == "YouTube":
        m = re.search(r"youtube\.com/@([^/?#]+)", raw, re.I)
        if m:
            channel = m.group(1)
        else:
            m = re.search(r"youtube\.com/channel/([^/?#]+)", raw, re.I)
            channel = m.group(1) if m else raw.strip().rstrip("/").split("/")[-1]
    else:
        channel = raw.strip().rstrip("/").split("/")[-1] or raw.strip()
        if channel.startswith(("http://", "https://")):
            from urllib.parse import urlparse
            channel = urlparse(channel).path.strip("/").split("/")[0] or channel
    if not channel:
        raise ValueError("Could not parse a channel name from the input.")
    return channel


def parse_wanted_platforms(platforms: str) -> List[str]:
    if not platforms or not platforms.strip():
        return ["Twitch", "Kick"]
    return [p.strip() for p in platforms.split(",") if p.strip()]


def parse_video_date(value) -> Optional[datetime]:
    """Best-effort parse of a video's created_at into an aware datetime."""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    if re.match(r"^\d{8}$", s):
        try:
            return datetime.strptime(s, "%Y%m%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", s):
        s = s.replace(" ", "T") + "+00:00"
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def filter_videos_recent_or_all(videos: List[dict], days: int) -> tuple[List[dict], int]:
    """Keep items from the last `days`; if none qualify, return the full list (effective days=0)."""
    if days <= 0 or not videos:
        return videos, max(0, days)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    recent: List[dict] = []
    for v in videos:
        dt = parse_video_date(v.get("created_at"))
        if dt is None or dt >= cutoff:
            recent.append(v)
    if recent:
        return recent, days
    # 14-day window empty — show older uploads from the same fetch
    return videos, 0


def filter_clips_by_age_window(clips: List[dict], min_days: int, days: int) -> List[dict]:
    """Keep clips whose age falls inside [min_days, days] — an era window, not "last N days".

    The clips Range UI means "from <previous step> to <selected step> ago"
    (e.g. 1mo shows clips 14–30 days old). days <= 0 means All (no window).
    Clips with unparseable dates are kept — hiding them would make sparse
    platforms look empty.
    """
    if days <= 0 or not clips:
        return clips
    now = datetime.now(timezone.utc)
    newest_edge = now - timedelta(days=max(0, min_days))
    oldest_edge = now - timedelta(days=days)
    out: List[dict] = []
    for v in clips:
        dt = parse_video_date(v.get("created_at"))
        if dt is None or oldest_edge <= dt <= newest_edge:
            out.append(v)
    return out


_w10 = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
_w2 = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
_w40 = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
assert len(filter_clips_by_age_window([{"created_at": _w10}], 7, 30)) == 1   # inside [7,30]
assert len(filter_clips_by_age_window([{"created_at": _w2}], 7, 30)) == 0    # too new
assert len(filter_clips_by_age_window([{"created_at": _w40}], 7, 30)) == 0   # too old
assert len(filter_clips_by_age_window([{"created_at": _w2}], 0, 1)) == 0     # Today window excludes 2d-old
assert len(filter_clips_by_age_window([{"created_at": _w10}], 0, 30)) == 1   # min 0 = up to 30d old
assert len(filter_clips_by_age_window([{"created_at": _w2}], 0, 0)) == 1     # All = no window


def filter_videos_recent_or_all_by_platform(videos: List[dict], days: int) -> tuple[List[dict], int]:
    """Per-platform 14-day filter with unlimited fallback when a platform has no recent items."""
    if days <= 0 or not videos:
        return videos, max(0, days)
    by_plat: Dict[str, List[dict]] = {}
    for v in videos:
        by_plat.setdefault(str(v.get("platform") or ""), []).append(v)
    out: List[dict] = []
    effective = days
    for plat_vids in by_plat.values():
        chunk, eff = filter_videos_recent_or_all(plat_vids, days)
        out.extend(chunk)
        if eff == 0:
            effective = 0
    return out, effective


_old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
_new = datetime.now(timezone.utc).isoformat()
assert len(filter_videos_recent_or_all([{"created_at": _old}], 14)[0]) == 1
assert len(filter_videos_recent_or_all([{"created_at": _new}, {"created_at": _old}], 14)[0]) == 1


# ==================== Download helpers ====================


def require_hls_crop(req, platform: str) -> None:
    """Validate that crop_start/crop_end are provided for HLS downloads.

    Full-VOD downloads (both None) are allowed — the HLS path will
    download the entire stream.  Partial trim (one provided, one missing)
    is rejected.
    """
    from services.ytdlp_service import is_clip_url
    if is_clip_url(req.url):
        return
    if platform not in ("Twitch", "Kick"):
        return
    # Both None = full VOD download — allowed
    if req.crop_start is None and req.crop_end is None:
        return
    if req.crop_start is None or req.crop_end is None:
        from fastapi import HTTPException
        raise HTTPException(
            status_code=400,
            detail="crop_start and crop_end are required for trimmed downloads",
        )
    if req.crop_end <= req.crop_start:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="crop_end must be after crop_start")


async def fetch_queue_meta(url: str, platform: str) -> dict:
    """Best-effort metadata fetch so the queue UI can show VOD info."""
    import asyncio
    from services.kick_api_service import get_clip_info_sync as kick_clip, get_video_info_sync as kick_video
    from services.twitch_gql_service import get_clip_info_sync as twitch_clip, get_video_info_sync as twitch_video
    from services.ytdlp_service import get_video_info, is_clip_url
    from deps import INFO_EXECUTOR
    try:
        loop = asyncio.get_running_loop()
        if is_clip_url(url):
            if platform == "Kick":
                info = await loop.run_in_executor(INFO_EXECUTOR, kick_clip, url)
            elif platform == "Twitch":
                info = await loop.run_in_executor(INFO_EXECUTOR, twitch_clip, url)
            else:
                info = await get_video_info(url)
        elif platform == "Kick":
            info = await loop.run_in_executor(INFO_EXECUTOR, kick_video, url)
        elif platform == "Twitch":
            info = await loop.run_in_executor(INFO_EXECUTOR, twitch_video, url)
        else:
            info = await get_video_info(url)
        if info is None:
            return {}
        if hasattr(info, "model_dump"):
            info = info.model_dump()
        elif not isinstance(info, dict):
            return {}
        return {
            "title": info.get("title"),
            "channel": info.get("channel") or info.get("uploader"),
            "thumbnail": info.get("thumbnail"),
            "duration": info.get("duration"),
            "duration_string": info.get("duration_string"),
            "estimated_bytes": info.get("estimated_bytes"),
            "size_by_quality": info.get("size_by_quality"),
        }
    except Exception:
    # network/metadata errors only — returns empty dict on failure
        return {}


def download_func_for_entry(entry: dict):
    from services.ytdlp_service import detect_platform
    platform = detect_platform(entry["url"])
    dtype = entry.get("type", entry.get("download_type", "video"))
    if platform == "Kick" and dtype in ("video", "clip"):
        from services.kick_api_service import download_vod_sync as kick_download_vod
        return kick_download_vod
    return None


def remove_download_history(download_id: str, download_mgr):
    from fastapi import HTTPException
    if not download_mgr.discard_from_queue(download_id):
        raise HTTPException(status_code=404, detail="Download not found")
    return {"removed": True}
