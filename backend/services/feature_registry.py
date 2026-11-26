"""Feature registry — derived view over plugin_registry for legacy feature ids.

The legacy ``features`` map is only an INPUT to plugin_registry's tolerant
migration; it is never a second source of truth. Every read resolves through
plugin_registry, so the two maps cannot disagree (measured 2026-11-25: fresh
settings gave features live-preview=false / live-captions=true beside plugins
live-preview=true / live-subtitles=false).

Only `get_enabled_map()` remains: `/api/info` reports opt-in state with it. The
legacy `/api/settings/features` routes and the manifest/defaults/writer helpers
that served them had zero consumers and are gone.
"""
from __future__ import annotations

from typing import Dict

from services import plugin_registry as _pr

# Legacy feature id -> the plugin that OWNS it. The plugin's stored toggle is
# the only truth for these three ids.
FEATURE_TO_PLUGIN: Dict[str, str] = {
    "transcribe-vod": "transcribe",
    "live-captions": "live-subtitles",
    "live-preview": "live-preview",
}
# link-download and live-chat are ALWAYS_ON in plugin_registry and have no
# toggle, so these legacy ids resolve TRUE regardless of what a stale
# "features" map says.
ALWAYS_ON_FEATURES = {"core-download", "chat-live"}


def get_enabled_map() -> Dict[str, bool]:
    """Current legacy feature map — the plugin map, no separate resolution."""
    enabled = _pr.enabled_map()
    out = {fid: bool(enabled.get(pid, False)) for fid, pid in FEATURE_TO_PLUGIN.items()}
    out.update({fid: True for fid in ALWAYS_ON_FEATURES})
    return out
