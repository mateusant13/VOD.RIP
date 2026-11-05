"""Feature registry — single source of truth for opt-in features.

Mirrored in src/lib/featureManifest.ts (keep in sync). The JSON at
backend/services/feature_manifest.json is NOT needed — the two files
are the canonical source; a future codegen could emit one from the other.
"""
from __future__ import annotations


import logging
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

MANIFEST: List[Dict] = [
    {
        "id": "core-download",
        "cost": "light",
        "defaultEnabled": True,
        "description": "Download videos and clips from Kick, Twitch and YouTube",
    },
    {
        "id": "transcribe-vod",
        "cost": "heavy",
        "defaultEnabled": False,
        "description": "Automatically write out what was said in your saved videos so you can search them",
    },
    {
        "id": "live-captions",
        "cost": "heavy",
        "defaultEnabled": True,
        "description": "Show subtitles live while a stream is happening",
    },
    {
        "id": "live-preview",
        "cost": "heavy",
        "defaultEnabled": False,
        "description": "See at a glance who is live and open a preview instantly",
    },
    {
        "id": "chat-live",
        "cost": "light",
        "defaultEnabled": True,
        "description": "Show live chat next to the video and save it with your download",
    },
]
# Fast lookup of defaults
_DEFAULTS: Dict[str, bool] = {f["id"]: bool(f["defaultEnabled"]) for f in MANIFEST}
_HEAVY_IDS = {f["id"] for f in MANIFEST if f["cost"] == "heavy"}
_ALL_IDS = set(_DEFAULTS)

# Memoized merged view (P2-x audit: get_enabled_map() is called on every
# download/list request; each call re-reads settings.json from disk).
# Invalidated by invalidate_enabled_cache() from SettingsManager.save() and
# from set_feature/set_features_bulk. module global, not a
# threading lock — worst case under a race is one extra recompute.
_ENABLED_CACHE: Optional[Dict[str, bool]] = None


def invalidate_enabled_cache() -> None:
    global _ENABLED_CACHE
    _ENABLED_CACHE = None

# future optimization could lazy-load manifest from a shared JSON;
# upgrade path: generate src/lib/featureManifest.ts from this file at build.


def _get_stored_features() -> Dict[str, bool]:
    try:
        from deps import settings_mgr  # lazy to avoid import cycle at module load

        s = settings_mgr.get()
        stored = getattr(s, "features", None)
        if isinstance(stored, dict):
            return {k: bool(v) for k, v in stored.items() if k in _ALL_IDS}
    except Exception:
        logger.debug("feature_registry: swallowed in a best-effort path", exc_info=True)
    return {}


def get_manifest() -> List[Dict]:
    return [dict(f) for f in MANIFEST]


def get_defaults() -> Dict[str, bool]:
    return dict(_DEFAULTS)


def get_enabled_map() -> Dict[str, bool]:
    """Merged view: stored overrides + defaults for missing keys.

    Memoized; call invalidate_enabled_cache() after any direct mutation of
    the stored features map (SettingsManager.save() already does this)."""
    global _ENABLED_CACHE
    if _ENABLED_CACHE is not None:
        return _ENABLED_CACHE
    stored = _get_stored_features()
    out: Dict[str, bool] = {
        fid: stored.get(fid, d) for fid, d in _DEFAULTS.items()
    }
    _ENABLED_CACHE = out
    return out


def is_enabled(feature_id: str) -> bool:
    if feature_id not in _ALL_IDS:
        return False
    return get_enabled_map().get(feature_id, _DEFAULTS.get(feature_id, False))


def is_heavy(feature_id: str) -> bool:
    return feature_id in _HEAVY_IDS


def all_heavy_disabled() -> bool:
    m = get_enabled_map()
    return all(not m[fid] for fid in _HEAVY_IDS)


def set_feature(feature_id: str, enabled: bool) -> Dict[str, bool]:
    if feature_id not in _ALL_IDS:
        raise ValueError(f"unknown feature {feature_id}")
    from deps import settings_mgr

    s = settings_mgr.get()
    current = dict(getattr(s, "features", None) or {})
    current[feature_id] = bool(enabled)
    # persist via settings manager (atomic JSON write)
    updated = s.model_copy(update={"features": current})
    settings_mgr.save(updated)
    invalidate_enabled_cache()
    return get_enabled_map()


def set_features_bulk(updates: Dict[str, bool]) -> Dict[str, bool]:
    for fid in updates:
        if fid not in _ALL_IDS:
            raise ValueError(f"unknown feature {fid}")
    from deps import settings_mgr

    s = settings_mgr.get()
    current = dict(getattr(s, "features", None) or {})
    for fid, val in updates.items():
        current[fid] = bool(val)
    updated = s.model_copy(update={"features": current})
    settings_mgr.save(updated)
    invalidate_enabled_cache()
    return get_enabled_map()
