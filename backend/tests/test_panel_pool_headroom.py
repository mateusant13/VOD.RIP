"""The panel grid must not queue behind itself.

ONE channel selection opens a list per (filter x platform) — six at a time on a
three-platform channel — and each list may wait up to SQLite's 10 s busy timeout.
Measured 2026-11-22 while the owner's 5-popup preview load was running: the
sweep's own `GET /api/channel/videos` hit its 20 s client timeout twice, on rows
whose isolated cost is 0.5-1.1 s, and a probe that filled every worker measured
the next queued panel task starting only after the blockers finished.

The pool is DB-read plus one upstream list fetch, so the assertion is the one
that actually protects a click: with the whole POPUP LOAD busy (5 previews), the
grid's own fan-out still fits.
"""
from __future__ import annotations

import deps


def test_panel_pool_fits_one_channel_selection_plus_the_grid():
    """16 workers: 6 lists for the selected channel, and headroom for the
    neighbouring prefetches the panel issues while the owner clicks."""
    assert deps.PANEL_EXECUTOR._max_workers >= 6 + 6, (
        "the panel pool cannot absorb one channel's fan-out; every additional "
        "list queues behind the previous one and the grid appears frozen"
    )
