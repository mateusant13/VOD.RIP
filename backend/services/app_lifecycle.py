"""Desktop window lifecycle — PyWebView + system tray integration."""

from __future__ import annotations


import logging
import os
import sys
import threading
import time
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

_logger = logging.getLogger(__name__)

_window: Any = None
_tray: Any = None
_allow_close = False
_show_window_cb: Optional[Callable[[], None]] = None
_save_geometry_cb: Optional[Callable[[], None]] = None
_flush_geometry_cb: Optional[Callable[[], None]] = None

# Window-active runtime policy: controls how VOD.RIP behaves when the window
# is minimized or closed (hidden to tray).
# could be a dataclass/enum, but a dict is enough for three keys
_WINDOW_POLICY: Dict[str, str] = {
    "when_minimized": "normal",   # 'normal' | 'reduced' | 'off'
    "when_closed": "normal",      # 'normal' | 'reduced' | 'off'
}
_WINDOW_POLICY_SYNCED = False


def _sync_window_policy_from_settings() -> None:
    """Load persisted window_policy into the runtime dict (once)."""
    global _WINDOW_POLICY_SYNCED
    if _WINDOW_POLICY_SYNCED:
        return
    _WINDOW_POLICY_SYNCED = True
    try:
        from services.settings import SettingsManager
        saved = SettingsManager().get().window_policy
        if saved:
            _WINDOW_POLICY.update(saved)
    except (ImportError, AttributeError, Exception):
        logger.debug("app_lifecycle: swallowed in a best-effort path", exc_info=True)


def is_window_active() -> bool:
    """True if the VOD.RIP window is the current foreground window.

    Returns False on non-Windows, if no window handle is found, or if
    the platform API call fails."""
    if os.name != "nt":
        return False
    hwnd = _find_vodrip_hwnd_windows()
    if not hwnd:
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        fg = user32.GetForegroundWindow()
        return fg == hwnd
    except OSError:
        return False


def is_window_minimized() -> bool:
    """True if the VOD.RIP window exists but is minimized (iconic).

    Returns False on non-Windows, if no window handle is found, or if
    the platform API call fails."""
    if os.name != "nt":
        return False
    hwnd = _find_vodrip_hwnd_windows()
    if not hwnd:
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        return bool(user32.IsIconic(hwnd))
    except OSError:
        return False


def get_window_policy() -> str:
    """Return the effective policy string for the current window state.

    Priority: when_closed (hidden to tray) > when_minimized (visible but
    iconic) > 'normal'. When no window handle exists the window is treated
    as closed."""
    _sync_window_policy_from_settings()
    hwnd = _find_vodrip_hwnd_windows() if os.name == "nt" else 0
    if not hwnd:
        return _WINDOW_POLICY["when_closed"]
    try:
        import ctypes
        user32 = ctypes.windll.user32
        if user32.IsIconic(hwnd):
            return _WINDOW_POLICY["when_minimized"]
    except OSError:
        logger.debug("app_lifecycle: swallowed in a best-effort path", exc_info=True)
    return "normal"


def register_window(window: Any) -> None:
    global _window
    _window = window


def register_tray(tray: Any) -> None:
    global _tray
    _tray = tray


def set_show_window_callback(cb: Callable[[], None]) -> None:
    global _show_window_cb
    _show_window_cb = cb


def set_save_geometry_callback(cb: Callable[[], None]) -> None:
    global _save_geometry_cb
    _save_geometry_cb = cb


def set_flush_geometry_callback(cb: Callable[[], None]) -> None:
    global _flush_geometry_cb
    _flush_geometry_cb = cb


def _flush_frontend_state(*, fast: bool = False) -> None:
    """Read panel layout from the UI and persist to settings.json before shutdown."""
    if _window is None or not hasattr(_window, "evaluate_js"):
        return
    try:
        import json

        from services.settings import SettingsManager

        raw = _window.evaluate_js(
            "(function(){try{return window.__vodripReadPanelLayout"
            "?JSON.stringify(window.__vodripReadPanelLayout()):null;}catch(e){return null;}})()"
        )
        if raw and raw not in ("null", "undefined"):
            layout = json.loads(raw)
            mgr = SettingsManager()
            current = mgr.get()
            current.panel_layout = layout
            mgr.save(current)
            _logger.info("Panel layout saved on exit")
            return
        if fast:
            return
        _window.evaluate_js(
            "(function(){try{if(window.__vodripFlushPanelLayout)"
            "window.__vodripFlushPanelLayout();}catch(e){}})();"
        )
        time.sleep(0.35)
    except (json.JSONDecodeError, TypeError, ValueError, OSError, RuntimeError, AttributeError) as exc:
        _logger.debug("flush frontend state: %s", exc)


def on_user_close_attempt() -> bool:
    """Intercept window close — hide to tray unless a full exit was requested."""
    global _allow_close
    if _allow_close:
        return True
    # Do not call evaluate_js here — it blocks the WebView UI thread and can
    # freeze or crash Edge Chromium when the user clicks the window X button.
    if _flush_geometry_cb:
        try:
            _flush_geometry_cb()
        except (OSError, RuntimeError) as exc:
            _logger.debug("flush geometry on hide: %s", exc)
    elif _save_geometry_cb:
        try:
            _save_geometry_cb()
        except (OSError, RuntimeError) as exc:
            _logger.debug("save geometry on hide: %s", exc)
    try:
        if _window is not None:
            _window.hide()
    except (OSError, RuntimeError, AttributeError) as exc:
        _logger.debug("hide window: %s", exc)
    return False


def show_window() -> None:
    try:
        if _window is not None:
            _window.show()
            if hasattr(_window, "restore"):
                _window.restore()
            _raise_window_foreground(_window)
        elif _show_window_cb:
            _show_window_cb()
    except (OSError, RuntimeError, AttributeError) as exc:
        _logger.debug("show window: %s", exc)


def _raise_window_foreground(window: Any) -> None:
    """Best-effort bring the native window above other apps (Windows)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        SW_RESTORE = 9
        ASFW_ANY = 0xFFFFFFFF
        GA_ROOT = 2

        try:
            user32.AllowSetForegroundWindow(ASFW_ANY)
        except OSError:
            logger.debug("app_lifecycle: swallowed in a best-effort path", exc_info=True)

        hwnd = 0
        native = getattr(window, "native", None)
        if native is not None:
            hwnd = int(
                getattr(native, "Handle", None)
                or getattr(native, "hwnd", None)
                or native
                or 0
            )
        if not hwnd:
            hwnd = _find_vodrip_hwnd_windows()
        if not hwnd:
            return

        root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
        user32.ShowWindow(root, SW_RESTORE)
        user32.SetForegroundWindow(root)
    except OSError as exc:
        _logger.debug("raise window foreground: %s", exc)


def _find_vodrip_hwnd_windows() -> int:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    found: list[int] = []

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        title = ctypes.create_unicode_buffer(512)
        if user32.GetWindowTextW(hwnd, title, 512) and title.value.startswith("VOD.RIP"):
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found[0] if found else 0


def request_app_exit() -> None:
    """Fully quit the application (tray Quit, Settings exit, /api/exit)."""
    global _allow_close
    _allow_close = True

    def _do_exit() -> None:
        # Hide immediately — user sees the app close without waiting for teardown.
        if _window is not None:
            try:
                _window.hide()
            except (OSError, RuntimeError, AttributeError) as exc:
                _logger.debug("hide window on exit: %s", exc)

        _flush_frontend_state(fast=True)
        if _flush_geometry_cb:
            try:
                _flush_geometry_cb()
            except (OSError, RuntimeError, AttributeError) as exc:
                _logger.debug("flush geometry on exit: %s", exc)

        if _tray is not None:
            try:
                _tray.stop()
            except (OSError, RuntimeError, AttributeError) as exc:
                _logger.debug("stop tray: %s", exc)

        try:
            from services.shutdown_util import shutdown_downloads_and_children

            shutdown_downloads_and_children()
        except Exception as exc:
            _logger.debug("download cleanup failed: %s", exc)
        try:
            from services.entity_watch import stop_entity_watcher

            stop_entity_watcher(timeout=5.0)
        except Exception as exc:
            _logger.debug("entity watcher stop failed: %s", exc)
        try:
            from services.archive_watchdog import stop_archive_watchdog

            stop_archive_watchdog(timeout=10.0)
        except Exception as exc:
            _logger.debug("archive watchdog stop failed: %s", exc)
        try:
            _stop_worker = __import__(
                "services.archive_transcribe", fromlist=["stop_worker"]
            ).stop_worker
            _stop_worker(timeout=6.0)
        except Exception as exc:
            _logger.debug("transcription worker stop failed: %s", exc)

        try:
            import os as _os

            from services.server_lifecycle import stop_api_server

            port = int(_os.environ.get("PORT", 7897))
            # Process is exiting — signal uvicorn but do not wait up to 4s for the port.
            stop_api_server(port, wait_for_port=False)
        # survival guarantee during shutdown — catch all to prevent blocking exit
        except Exception as exc:
        # best-effort — stop_api_server(port, wait_for_port=False)
            _logger.debug("stop api server: %s", exc)

        if _window is not None:
            try:
                _window.destroy()
            except (OSError, RuntimeError, AttributeError) as exc:
                _logger.debug("destroy window: %s", exc)

        # sys.exit() in a non-main thread only kills that thread — the main
        # process keeps running. Use os._exit to actually terminate, since the
        # caller (SettingsTab "Stop Server" / frozen EXE shutdown) expects
        # the process to go away.
        import os as _os
        _os._exit(0)
    # Run teardown off the WebView closing thread so evaluate_js / destroy do not deadlock.
    # Non-daemon so cleanup (flush state, stop tray, kill downloads) completes before exit.
    t = threading.Thread(target=_do_exit, daemon=False, name="app-exit-cleanup")
    t.start()
    # If cleanup gets stuck (e.g. _window.destroy hangs), don't wait forever.
    t.join(timeout=8.0)
    if t.is_alive():
        _logger.warning("Exit cleanup timed out — forcing exit")
        import os as _os
        _os._exit(1)


def read_window_geometry() -> Optional[Dict[str, Any]]:
    """Snapshot current native window size/position for persistence."""
    if _window is None:
        return None
    geom: Dict[str, Any] = {}
    try:
        if hasattr(_window, "width") and _window.width:
            geom["width"] = int(_window.width)
        if hasattr(_window, "height") and _window.height:
            geom["height"] = int(_window.height)
        if hasattr(_window, "x") and _window.x is not None:
            geom["x"] = int(_window.x)
        if hasattr(_window, "y") and _window.y is not None:
            geom["y"] = int(_window.y)
    except (OSError, RuntimeError, AttributeError, ValueError) as exc:
        _logger.debug("read window geometry: %s", exc)
    return geom or None
