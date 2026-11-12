"""Shared shutdown logic — cancel downloads and kill child processes."""

import logging

from services._app_state import interrupt_all_downloads

_logger = logging.getLogger(__name__)


def shutdown_downloads_and_children() -> None:
    """Stop the workers and kill child processes, but KEEP the partial files.

    This used to call `cancel_all()`, and every dev API reload therefore
    destroyed in-flight downloads: `cancel()` deletes the partial output, the
    temp dirs and the queue row, so a 4 h audio pull became terminal "Cancelled"
    with no cancel request (DM dm-f0946df38bc56d2e511f). A shutdown is not the
    owner's cancel, so the rows are marked Interrupted instead and stay
    resumable."""
    _logger.info("Shutdown: interrupting downloads (partial files kept) and killing ffmpeg children")
    interrupt_all_downloads()
    from services.os_services import kill_child_processes
    kill_child_processes()
    _logger.info("Shutdown: download/ffmpeg cleanup done")
