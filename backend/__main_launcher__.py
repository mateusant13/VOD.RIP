
"""
VOD.RIP — Production launch entry point (all platforms).

This module is the single entry point for the packaged application. It is
not imported during development — ``main.py`` is still the dev entry point.

Responsibilities
----------------
1. Set up logging to the platform-appropriate user data directory.
2. Install the global crash handler.
3. Start FastAPI / uvicorn on 127.0.0.1.
4. Wait for the server to be ready.
5. Launch the PyWebView native desktop window with system-tray minimize.
6. If PyWebView is unavailable, fall back to the default browser + tray icon.
7. On Quit: cancel all downloads, kill ffmpeg, exit.
"""

import logging
import logging.handlers
import multiprocessing
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

# Import shared path helper from settings (single source of truth).
from services.os_services import _NO_WINDOW
from services.settings import SettingsManager, _get_appdata_dir

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Subprocess console suppression (Windows only)
# ---------------------------------------------------------------------------
# ytdlp, ffmpeg, ffprobe and friends spawn their own children via
# subprocess.Popen without creationflags. On Windows a console-attached
# process briefly shows a cmd window, even from a windowed PyInstaller
# EXE. Patch Popen to default to CREATE_NO_WINDOW when the caller did
# not pass any creationflags.
#
# IMPORTANT: ``subprocess.Popen`` must stay a *class* — yt-dlp does
# ``class Popen(subprocess.Popen):`` at import time inside
# ``yt_dlp/utils/_utils.py``. Replacing the class with a function
# breaks that subclassing with
# ``TypeError: function() argument 'code' must be code, not str``.
# revert if any child process needs an attached console.

if os.name == "nt":
    _orig_popen = subprocess.Popen

    class _SilentPopen(_orig_popen):  # type: ignore[misc, valid-type]
        """Popen subclass that defaults ``creationflags`` to CREATE_NO_WINDOW.

        Subclassing (instead of replacing with a function) keeps
        ``subprocess.Popen`` a class so libraries that subclass it
        themselves — notably yt-dlp — still import cleanly.
        """

        def __init__(self, args, *p_args, **kwargs):  # type: ignore[no-untyped-def]
            if "creationflags" not in kwargs:
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            super().__init__(args, *p_args, **kwargs)

    subprocess.Popen = _SilentPopen  # type: ignore[assignment,misc]

# ---------------------------------------------------------------------------
# Version (single source of truth)
# ---------------------------------------------------------------------------

try:
    from services._version import __version__
except ImportError:
    __version__ = "1.0.0"

# ---------------------------------------------------------------------------
# Platform helpers
# ---------------------------------------------------------------------------


def _get_install_dir() -> Path:
    """Return the directory containing the executable (or the dev source dir)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    # In development, the launcher lives in backend/__main_launcher__.py
    return Path(__file__).resolve().parent


def _get_resources_dir() -> Path:
    """On macOS, bundled resources live in ``Contents/Resources`` inside the
    .app bundle.  On other platforms the resources are alongside the exe."""
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        candidate = _get_install_dir().parent / "Resources"
        if candidate.is_dir():
            return candidate
    return _get_install_dir()


def _materialize_cookie_extension() -> None:
    """Copy the bundled cookie bridge extension out of a onefile payload.

    vod-rip-onefile.spec bundles ``cookie-extension/src`` as a onefile data
    payload, which PyInstaller extracts to ``sys._MEIPASS`` — a temp dir that
    is deleted on exit. The extension must live NEXT TO the exe (the README
    tells users to drag the folder into chrome://extensions), so copy it out
    once on first run. Onedir builds skip this: the folder is already staged
    beside the exe by scripts/stage-cookie-extension.mjs and ``_MEIPASS``
    does not exist there. Best-effort only — never block startup on a copy
    failure.
    """
    try:
        meipass = getattr(sys, "_MEIPASS", None)
        if not meipass:
            return
        src = Path(meipass) / "cookie-extension" / "src"
        if not src.is_dir():
            return  # onedir layout (or bundle missing the fork) — skip silently
        dest = _get_install_dir() / "cookie-extension" / "src"
        if dest.is_dir():
            return  # already materialized (prior run / staged onedir)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest)
        logging.getLogger("VOD.RIP").info(
            "Materialized cookie extension next to exe: %s", dest
        )
    except Exception as exc:
        # best-effort — a failed copy must never block startup
        logging.getLogger("VOD.RIP").warning(
            "Cookie extension materialize failed: %s", exc
        )

def _materialize_kick_overlay() -> None:
    """Copy the bundled Kick Overlay beside a onefile executable."""
    try:
        meipass = getattr(sys, "_MEIPASS", None)
        if not meipass:
            return
        src = Path(meipass) / "kick-overlay"
        if not (src / "manifest.json").is_file():
            return
        dest = _get_install_dir() / "kick-overlay"
        if dest.is_dir():
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest)
        logging.getLogger("VOD.RIP").info("Materialized Kick Overlay next to exe: %s", dest)
    except Exception as exc:
        # best-effort — a failed copy must never block startup
        logging.getLogger("VOD.RIP").warning("Kick Overlay materialize failed: %s", exc)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def _setup_logging() -> Path:
    """Configure file-based logging and return the path to the log file."""
    app_data = _get_appdata_dir()
    log_dir = app_data / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "app.log"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.handlers.RotatingFileHandler(
                str(log_path), maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
            ),
        ],
    )

    # Suppress chatty dependencies
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("curl_cffi").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)

    logger = logging.getLogger("VOD.RIP")
    logger.info("=== VOD.RIP %s starting ===", __version__)
    logger.info("Platform: %s | Frozen: %s", sys.platform, getattr(sys, "frozen", False))
    logger.info("Install dir: %s", _get_install_dir())
    logger.info("App data dir: %s", app_data)
    logger.info("Log path: %s", log_path)

    # Central ERROR ring/file (latest-500, sanitized) for the frozen build.
    try:
        from services.error_log import install_error_handler

        install_error_handler()
    except Exception:
        logger.debug("__main_launcher__: swallowed in a best-effort path", exc_info=True)

    return log_path


# ---------------------------------------------------------------------------
# Environment setup
# ---------------------------------------------------------------------------


def _enable_windows_dpi_awareness() -> None:
    """Enable per-monitor DPI awareness on Windows (prevents blurry UI on scaled displays)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.shcore.SetProcessDpiAwarenessContext(-4)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        # ctypes/Win32 API errors only — best-effort DPI fallback
        except Exception:
        # ctypes/Win32 API errors only — best-effort DPI fallback
            logger.debug("__main_launcher__: swallowed in a best-effort path", exc_info=True)
    # ctypes/Win32 API errors only — best-effort DPI awareness
    except Exception:
    # best-effort — pass
        logger.debug("__main_launcher__: swallowed in a best-effort path", exc_info=True)


def _setup_environment():
    """Set environment variables needed by the runtime before service imports."""
    os.environ["KICK_SERVE_UI"] = "1"
    _enable_windows_dpi_awareness()


def _check_linux_webkit() -> None:
    """On Linux, check if WebKitGTK is available before PyWebView tries GTK."""
    if not sys.platform.startswith("linux"):
        return
    try:
        import gi  # type: ignore[import-untyped]
        gi.require_version("WebKit2", "4.1")
        from gi.repository import WebKit2  # noqa: F401
        logger = logging.getLogger("VOD.RIP")
        logger.debug("WebKitGTK 4.1 detected")
    except (ImportError, ValueError):
        # Try 4.0 as fallback
        try:
            gi.require_version("WebKit2", "4.0")
            from gi.repository import WebKit2  # noqa: F401
        except (ImportError, ValueError):
            logger = logging.getLogger("VOD.RIP")
            logger.warning(
                "PyGObject or WebKitGTK not found — native window unavailable on Linux. "
                "Install: sudo apt install python3-gi gir1.2-webkit2-4.1 (Debian/Ubuntu) "
                "or sudo dnf install python3-gobject webkit2gtk4.1 (Fedora)"
            )
    except Exception:
    # PyGObject/WebKitGTK import errors only — best-effort detection
        logger.debug("__main_launcher__: swallowed in a best-effort path", exc_info=True)


_WINDOWS_APP_ID = "mateusant13.VODRIP.1"


def _set_windows_app_identity() -> None:
    """Group taskbar / jump-list entries under VOD.RIP with the correct icon."""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(_WINDOWS_APP_ID)
    except Exception as exc:
    # ctypes/Win32 API errors only — best-effort app identity
        logging.getLogger("VOD.RIP").debug("AppUserModelID: %s", exc)


def _resolve_app_icon_path() -> str | None:
    """Return the best icon path for the window, tray, and taskbar.

    On Windows returns ``.ico``, on macOS returns ``.icns`` (or ``.ico``
    fallback), on Linux returns ``.png`` or ``.ico``.
    """
    candidates: list[Path] = []
    install = _get_install_dir()
    resources = _get_resources_dir()
    dev_root = Path(__file__).resolve().parent.parent

    bases = [install, resources, install / "_internal", dev_root]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        # onefile: bundled datas (icon.ico) extract to the temp dir, not
        # beside the EXE — include it so the window/tray keep the icon.
        bases.append(Path(meipass))

    for base in bases:
        candidates.extend([
            base / "icon.ico",
            base / "assets" / "icon.ico",
            base / "icon.png",
            base / "assets" / "icon.png",
        ])
        if sys.platform == "darwin":
            candidates.extend([
                base / "icon.icns",
                base / "assets" / "icon.icns",
            ])

    seen: set[str] = set()
    for path in candidates:
        key = str(path.resolve()) if path.exists() else str(path)
        if key in seen:
            continue
        seen.add(key)
        if path.is_file():
            return str(path.resolve())
    return None


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------


def _start_server(port: int):
    """Import the FastAPI app and run uvicorn (blocking — runs in a thread)."""
    logger = logging.getLogger("VOD.RIP")
    from services.server_lifecycle import register_uvicorn_server, should_stop_supervisor

    if should_stop_supervisor():
        return
    try:
        from app import app
        import uvicorn
    except Exception:
    # import errors only — re-raised so supervisor restarts server
        logger.exception("Server thread failed to import app")
        raise

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_config=None,
        access_log=False,
        ws_max_size=16777216,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    register_uvicorn_server(server)
    try:
        server.run()
    except Exception:
    # uvicorn runtime errors only — re-raised so supervisor restarts server
        logger.exception("Uvicorn server stopped with an error")
        raise


def _server_supervisor(port: int):
    """Keep the FastAPI server alive — restart automatically after crashes."""
    from services.server_lifecycle import should_stop_supervisor

    logger = logging.getLogger("VOD.RIP")
    while not should_stop_supervisor():
        try:
            _start_server(port)
            if should_stop_supervisor():
                break
            logger.error("Uvicorn exited unexpectedly — restarting in 2s")
        except Exception:
        # survival guarantee — supervisor catches server crashes and restarts
            if should_stop_supervisor():
                break
            logger.exception("Server thread crashed — restarting in 2s")
        if should_stop_supervisor():
            break
        time.sleep(2)
    logger.info("API server supervisor stopped")


def _server_health_watchdog(port: int) -> None:
    """Force-restart a HUNG API (alive but unresponsive).

    Waits for the first healthy response, then polls /api/info every 15s.
    Boot is NOT minutes: across 37 real boots the lifespan (startup ->
    "Application startup complete") measured p50 56ms / p90 461ms / max
    1713ms; the dominant boot cost is module import before uvicorn binds
    (~2-4s). Heavy boot work (retention, dedupe, warm-ups) runs on daemon
    threads and never gates readiness. After 3 consecutive misses the API is
    treated as hung — stop uvicorn via server_lifecycle so the supervisor's
    restart path takes over.
    """
    from services.server_lifecycle import should_stop_supervisor, stop_api_server

    logger = logging.getLogger("VOD.RIP")
    miss_interval = 15.0
    max_misses = 3

    def _probe() -> bool:
        try:
            # requests is imported as http_requests in a SIBLING function, so this
            # name was a NameError swallowed by the except below: _probe() always
            # answered False and the launcher watchdog saw a server that never came up.
            import requests as http_requests
            r = http_requests.get(f"http://127.0.0.1:{port}/api/info", timeout=1.0)
            return r.status_code == 200
        except Exception:
            return False

    # Boot grace: wait for the first healthy response (the supervisor's
    # own _wait_for_server governs the boot deadline, not us).
    while not should_stop_supervisor() and not _probe():
        time.sleep(5)
    if should_stop_supervisor():
        return

    misses = 0
    while not should_stop_supervisor():
        time.sleep(miss_interval)
        if _probe():
            misses = 0
            continue
        misses += 1
        if misses >= max_misses:
            logger.error(
                "API unresponsive for %.0fs — treating as hung, restarting",
                miss_interval * max_misses,
            )
            try:
                stop_api_server(port, restart=True)
            except Exception as exc:
                logger.debug("stop_api_server failed: %s", exc)
            misses = 0


def _wait_for_server(port: int, timeout_sec: int = 45) -> bool:
    """Poll the API health endpoint. Returns ``True`` when ready.

    Boot is fast: heavy work (archive retention, chat dedupe, warm-ups) runs
    on daemon threads and does NOT gate readiness. The lifespan measured
    p50 56ms / p90 461ms / max 1713ms across 37 real boots; the dominant
    cost is module import before uvicorn binds (~2-4s dev, more on a frozen
    cold import). 45s is a generous ceiling for the slowest frozen cold start
    while still failing fast enough that a genuinely dead port surfaces
    quickly instead of stalling the UI for a minute and a half.
    """
    import requests as http_requests

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            r = http_requests.get(f"http://127.0.0.1:{port}/api/info", timeout=1)
            if r.status_code == 200:
                return True
        except Exception:
        # network errors only — best-effort polling
            logger.debug("__main_launcher__: swallowed in a best-effort path", exc_info=True)
        time.sleep(0.05)
    return False


# ---------------------------------------------------------------------------
# Window geometry persistence
# ---------------------------------------------------------------------------


def _sanitized_window_geometry(wg: dict) -> dict:
    """Drop saved geometry that would place the window off-screen."""
    if not wg:
        return {}
    out = dict(wg)
    try:
        w = int(out.get("width") or 0)
        h = int(out.get("height") or 0)
        if w < 320 or h < 240:
            out.pop("width", None)
            out.pop("height", None)
        x, y = out.get("x"), out.get("y")
        if x is not None and y is not None:
            xi, yi = int(x), int(y)
            if xi < -8000 or yi < -8000 or xi > 12000 or yi > 12000:
                out.pop("x", None)
                out.pop("y", None)
    except Exception:
    # type/value errors only — malformed geometry returns empty dict
        return {}
    return out


def _make_geometry_saver(settings_mgr: SettingsManager):
    """Return a debounced callback that persists native window geometry."""
    lock = threading.Lock()
    timer: list = [None]

    def _flush():
        from services.app_lifecycle import read_window_geometry

        geom = read_window_geometry()
        if not geom:
            return
        try:
            current = settings_mgr.get()
            current.window_geometry = geom
            settings_mgr.save(current)
        except Exception as exc:
        # settings persistence errors only — best-effort geometry save
            logging.getLogger("VOD.RIP").debug("save window geometry: %s", exc)

    def save():
        with lock:
            if timer[0] is not None:
                timer[0].cancel()
            timer[0] = threading.Timer(0.5, _flush)
            timer[0].daemon = True
            timer[0].start()

    def flush():
        with lock:
            if timer[0] is not None:
                timer[0].cancel()
                timer[0] = None
        _flush()

    return save, flush


# ---------------------------------------------------------------------------
# UI launch
# ---------------------------------------------------------------------------


def _launch_pywebview(port: int, *, start_hidden: bool = False, url: str | None = None) -> bool:
    """Open PyWebView with system-tray minimize-on-close behavior.

    ``url`` overrides the default ``http://127.0.0.1:{port}`` — used by
    dev mode (``VODRIP_DEV_UI_URL``) to point the window at the Vite dev
    server so frontend HMR and backend auto-reload reach the running app
    without a PyInstaller rebuild.

    start_hidden (autostart boot): the window is created hidden and the
    tray is the only entry point — the user opens the UI from the tray
    icon; the backend + background machinery run quietly meanwhile."""
    logger = logging.getLogger("VOD.RIP")
    _set_windows_app_identity()
    icon_path = _resolve_app_icon_path()
    if icon_path:
        logger.info("Using application icon: %s", icon_path)

    try:
        import webview
    except ImportError:
        logger.info("pywebview not installed — cannot open native window")
        return False

    from services.app_lifecycle import (
        on_user_close_attempt,
        register_tray,
        register_window,
        request_app_exit,
        set_flush_geometry_callback,
        set_save_geometry_callback,
        show_window,
    )
    from services.tray_service import TrayService

    debug_mode = os.environ.get("VODRIP_DEBUG", "") == "1"
    app_data = _get_appdata_dir()
    settings_mgr = SettingsManager()
    app_settings = settings_mgr.get()
    save_geometry, flush_geometry = _make_geometry_saver(settings_mgr)

    import inspect
    _create_window_sig = inspect.signature(webview.create_window)
    _create_window_params = set(_create_window_sig.parameters.keys())

    kwargs = dict(
        title="VOD.RIP 🪦",
        url=url or f"http://127.0.0.1:{port}",
        width=1280,
        height=800,
        min_size=(800, 600),
        resizable=True,
        fullscreen=False,
        confirm_close=False,
        text_select=True,
        background_color="#0A0A0A",
    )
    if start_hidden and "hidden" in _create_window_params:
        kwargs["hidden"] = True

    wg = _sanitized_window_geometry(app_settings.window_geometry or {})
    if wg.get("width") and wg.get("height"):
        kwargs["width"] = int(wg["width"])
        kwargs["height"] = int(wg["height"])
    if wg.get("x") is not None and wg.get("y") is not None:
        if "x" in _create_window_params:
            kwargs["x"] = int(wg["x"])
        if "y" in _create_window_params:
            kwargs["y"] = int(wg["y"])

    if "maximized" in _create_window_params and wg.get("maximized", True):
        kwargs["maximized"] = True

    set_save_geometry_callback(save_geometry)
    set_flush_geometry_callback(flush_geometry)

    tray = TrayService(
        port=port,
        shutdown_callback=request_app_exit,
        on_show=show_window,
        downloads_folder=app_settings.download_folder,
        log_path=str(app_data / "logs" / "app.log"),
    )
    register_tray(tray)
    tray_thread = threading.Thread(target=tray.run, daemon=True)
    tray_thread.start()

    if sys.platform == "win32":
        backends = ["edgechromium", "mshtml", None]
    elif sys.platform == "darwin":
        backends = ["cocoa", None]
    else:
        backends = ["gtk", None]
    for backend in backends:
        window = None
        try:
            logger.info("Trying PyWebView backend: %s", backend or "auto")
            window = webview.create_window(**kwargs)
            register_window(window)

            window.events.closing += on_user_close_attempt
            if hasattr(window.events, "resized"):
                window.events.resized += lambda w, h: save_geometry()
            if hasattr(window.events, "moved"):
                window.events.moved += lambda x, y: save_geometry()

            start_kwargs = dict(gui=backend)
            if debug_mode and "debug" in _create_window_params:
                start_kwargs["debug"] = True
            if icon_path:
                start_kwargs["icon"] = icon_path

            webview.start(**start_kwargs)
            logger.info("PyWebView closed normally")
            return True
        except Exception as exc:
        # PyWebView backend errors only — each failure tries the next backend
            logger.warning("PyWebView backend %s failed: %s", backend or "auto", exc)
            try:
                webview._state = type(webview._state)() if hasattr(webview, "_state") else None
            except Exception:
            # survival guarantee — best-effort PyWebView state reset
                logger.debug("__main_launcher__: swallowed in a best-effort path", exc_info=True)
            try:
                webview.windows = []
            except Exception:
            # survival guarantee — best-effort PyWebView windows reset
                logger.debug("__main_launcher__: swallowed in a best-effort path", exc_info=True)
            continue

    logger.error("No PyWebView backend works — cannot open native window")
    return False


def _launch_browser_and_tray(
    port: int, *, webview2_missing: bool = False, open_browser: bool = True, url: str | None = None
):
    """Fallback UI: open the default browser + system tray icon.

    open_browser=False (autostart boot): tray only — a boot-time browser
    popup is hostile; the user opens the UI from the tray when ready.
    ``url`` overrides the default ``http://127.0.0.1:{port}`` (dev mode)."""
    import webbrowser

    logger = logging.getLogger("VOD.RIP")
    if open_browser:
        logger.warning("Native window unavailable — opening in default browser")
    else:
        logger.warning("Native window unavailable — tray only (autostart boot)")

    if open_browser and os.name == "nt" and not webview2_missing:
        try:
            import tkinter as tk
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            messagebox.showwarning(
                "VOD.RIP",
                "Could not open as a native window.\n\n"
                "The Microsoft Edge WebView2 Runtime may be required.\n"
                "Download it from:\n"
                "https://go.microsoft.com/fwlink/p/?LinkId=2124703\n\n"
                "The app will open in your browser instead."
            )
            root.destroy()
        except Exception:
        # tkinter GUI errors only — best-effort WebView2 warning dialog
            logger.debug("__main_launcher__: swallowed in a best-effort path", exc_info=True)

    if open_browser:
        webbrowser.open(url or f"http://127.0.0.1:{port}")

    from services.app_lifecycle import request_app_exit
    from services.tray_service import TrayService

    app_data = _get_appdata_dir()
    settings_mgr = SettingsManager()
    tray = TrayService(
        port=port,
        shutdown_callback=request_app_exit,
        downloads_folder=settings_mgr.get().download_folder,
        log_path=str(app_data / "logs" / "app.log"),
    )
    tray.run()


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------


def _shutdown(port: int = 7897, *, stop_api: bool = True):
    """Cancel active downloads, stop uvicorn, and release the API port.

    ``stop_api=False`` (dev mode): the API on *port* is the ``npm run dev``
    backend — owned by the dev supervisor, not this launcher — so leave it
    running and only close the window.
    """
    logger = logging.getLogger("VOD.RIP")
    if not stop_api:
        logger.info("Dev mode — leaving dev API on :%d running", port)
        return
    from services.server_lifecycle import stop_api_server
    from services.shutdown_util import shutdown_downloads_and_children

    logger.info("Shutting down ...")
    shutdown_downloads_and_children()
    stop_api_server(port)
    logger.info("Shutdown complete")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _detach_child(args: list[str]) -> None:
    """Spawn a detached sibling EXE instance (frozen only) and exit 0,
    orphaning it — the frozen analogue of the dev tree's two-stage python
    launcher (stale parent PID → taskkill /T tree-walks never reach it)."""
    subprocess.Popen(
        [sys.executable] + args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=(
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            if os.name == "nt" else 0
        ),
        close_fds=True,
    )
    sys.exit(0)


def main():
    """Application entry point."""
    multiprocessing.freeze_support()

    # Headless dispatch for the detached background daemon, before the GUI
    # and singleton lock. The optional ASR runtime owns archive-worker and
    # transcription dispatches; the base EXE does not import that stack.
    if "--background-server-launch" in sys.argv:
        _detach_child(["--background-server"])
    if "--background-server" in sys.argv:
        from background_server import main as _background_main

        sys.exit(_background_main())
    port = int(os.environ.get("PORT", 7897))

    # Dev UI mode: point the app window at the Vite dev server and use the
    # already-running `npm run dev` API instead of spawning the bundle's own
    # backend. Frontend edits hot-reload (HMR), backend edits auto-restart
    # the dev API — no PyInstaller rebuild needed while iterating.
    dev_ui_url = os.environ.get("VODRIP_DEV_UI_URL", "").strip() or None

    # Autostart boot (HKCU Run key -> VOD-RIP.exe --autostart): hide the
    # window and mark the process as background so the pacing layer runs
    # quieter (fewer lanes, wider gaps — nobody is at the keyboard yet).
    autostart = "--autostart" in sys.argv
    if autostart:
        os.environ["VODRIP_BACKGROUND"] = "1"

    if getattr(sys, "frozen", False):
        # onefile: bundle the cookie bridge extension out of the temp
        # extract dir so it sits next to the exe for manual install.
        _materialize_cookie_extension()
        _materialize_kick_overlay()

        # Hard process-level singleton. The file lock is held for the
        # lifetime of the first process; a second VOD-RIP.exe cannot
        # acquire it and must exit immediately, even during the first
        # instance's slow cold start when the HTTP API isn't up yet.
        try:
            from services.single_instance import (
                acquire_process_lock,
                try_activate_existing,
            )

            lock_token = acquire_process_lock()
            if lock_token is None:
                # Another VOD.RIP is already running for this user. Try
                # to bring its window forward; if the API isn't ready
                # yet, the launcher exits silently — the first process
                # is the one the user actually sees.
                try_activate_existing(port)
                sys.exit(0)
            # Keep the lock alive for the process lifetime.
            globals()["_SINGLETON_LOCK"] = lock_token
        except Exception:
        # single-instance errors only — best-effort; continues if it fails
            logger.debug("__main_launcher__: swallowed in a best-effort path", exc_info=True)

    log_path = _setup_logging()
    _setup_environment()
    _set_windows_app_identity()

    # Linux: warn early if PyWebView's WebKitGTK runtime is missing
    _check_linux_webkit()

    app_data = _get_appdata_dir()
    try:
        from services.crash_handler import install_crash_handler
        install_crash_handler(app_data)
    except Exception as exc:
    # crash handler install errors only — non-fatal; continues without crash handler
        logging.getLogger("VOD.RIP").warning("Crash handler install failed: %s", exc)

    logger = logging.getLogger("VOD.RIP")

    if autostart:
        logger.info("Autostart boot — hidden to tray, quiet pacing enabled")

    logger.info("Starting FastAPI on 127.0.0.1:%d", port)

    if dev_ui_url:
        # The `npm run dev` API (supervised by dev-all.mjs) is expected to
        # already own the port. Never release it, spawn a competing
        # backend, or run the health watchdog over a foreign process.
        logger.info("Dev UI mode — window at %s, reusing dev API on :%d", dev_ui_url, port)
    else:
        from services.server_lifecycle import release_api_port

        release_api_port(port, skip_pid=os.getpid())

        server_thread = threading.Thread(target=_server_supervisor, args=(port,), daemon=True)
        server_thread.start()
        # Anti-hang watchdog: the supervisor only restarts on crashes (uvicorn
        # exits); a process that is alive but deadlocked (sqlite lock storm,
        # hung executor) would otherwise sit unresponsive forever. Poll the
        # health endpoint; after repeated misses ask uvicorn to stop — the
        # supervisor sees the exit and restarts in 2s.
        threading.Thread(
            target=_server_health_watchdog, args=(port,), daemon=True, name="health-watchdog"
        ).start()

    if not _wait_for_server(port):
        if dev_ui_url:
            logger.critical(
                "Dev UI mode: no VOD.RIP API on :%d — start it first with `npm run dev`",
                port,
            )
        else:
            logger.critical("FastAPI server did not become ready within timeout")
        sys.exit(1)

    logger.info("Server ready — launching UI")

    webview2_ok = True
    if os.name == "nt" and getattr(sys, "frozen", False):
        try:
            from services.webview2_setup import (
                ensure_webview2,
                wait_for_webview2,
                webview2_installed,
            )
            if not webview2_installed():
                logger.info("WebView2 not detected yet — waiting for post-install lag")
                wait_for_webview2(timeout_sec=60.0)
            if not webview2_installed():
                logger.info("WebView2 still missing — setup guide (portable zip path)")
                webview2_ok = ensure_webview2()
        except Exception as exc:
        # WebView2 setup errors only — falls back to browser+tray
            logger.warning("WebView2 setup failed: %s", exc)
            webview2_ok = False

    if webview2_ok and _launch_pywebview(port, start_hidden=autostart, url=dev_ui_url):
        _shutdown(port, stop_api=dev_ui_url is None)
        sys.exit(0)

    if os.name == "nt" and getattr(sys, "frozen", False):
        try:
            from services.webview2_setup import ensure_webview2, webview2_installed
            if not webview2_installed():
                webview2_ok = ensure_webview2()
            if webview2_ok and _launch_pywebview(port, start_hidden=autostart, url=dev_ui_url):
                _shutdown(port, stop_api=dev_ui_url is None)
                sys.exit(0)
        except Exception as exc:
        # best-effort — sys.exit(0)
            logger.warning("WebView2 retry failed: %s", exc)
            webview2_ok = False

    _launch_browser_and_tray(
        port, webview2_missing=not webview2_ok, open_browser=not autostart, url=dev_ui_url
    )
    _shutdown(port, stop_api=dev_ui_url is None)
    sys.exit(0)


if __name__ == "__main__":
    main()
