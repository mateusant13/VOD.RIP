"""Verify the circular import fix: shutdown_util never imports the app entry point."""

import inspect
import sys


def test_shutdown_util_no_app_import():
    """shutdown_util must not import app (would create a circular import cycle)."""
    # Simulate a clean import of shutdown_util before app is loaded
    # by removing any cached references. ``app`` may already be in
    # sys.modules from collection of other test modules (e.g.
    # test_youtube_hls_playlist_cap does `from app import app`) — purge it
    # too, otherwise the "not pulled in" property is unobservable and the
    # test fails by order-dependence.
    for mod in list(sys.modules.keys()):
        if "shutdown_util" in mod or "_app_state" in mod:
            del sys.modules[mod]
    sys.modules.pop("app", None)

    # We only care that the module-level import doesn't try to touch app
    import services.shutdown_util  # noqa: F811

    # The module should be importable without app being in sys.modules
    assert "app" not in sys.modules, (
        "importing shutdown_util pulled in app — circular import still exists!"
    )

    # The shared-state helper is the real import; the entry point is not.
    src = inspect.getsource(services.shutdown_util)
    assert "from services._app_state import interrupt_all_downloads" in src, (
        "shutdown_util must read shared state through services._app_state"
    )
    assert "from app import" not in src and "from run import" not in src, (
        "shutdown_util still imports the app entry point — circular import!"
    )
    fn_src = inspect.getsource(services.shutdown_util.shutdown_downloads_and_children)
    assert "interrupt_all_downloads()" in fn_src, (
        "shutdown_downloads_and_children should use the shared-state helper"
    )
