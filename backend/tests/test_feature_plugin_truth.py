"""Feature/plugin truth — the two registries must never disagree.

MEASURED 2026-11-10 on the owner's own settings.json:

    features: {transcribe-vod: false, live-captions: false, live-preview: false, ...}
    plugins:  {plugin_transcribe: false, plugin_live_preview: TRUE, ...}

The Plugins screen writes only ``plugins``; ``feature_registry`` read only
``features``. Two consequences, both real: ``GET /api/features`` advertised
``live-preview: false`` while the plugin was on, and ``backend/app.py`` gates
the semantic-embed backfill on ``is_enabled("transcribe-vod")``, so the archive's
embeddings stayed frozen at 33.5 % of the corpus with no field saying so.

Contract:
  * a plugin's stored flag is the ONE truth for the legacy feature id it owns;
  * a feature with no owning plugin still reads the legacy map untouched;
  * a feature toggle writes where the app READS it (the plugin key), so the
    next read agrees and the Plugins screen reflects the click;
  * an untoggled plugin (no stored key) does not override anything.

Isolation mirrors tests/test_plugin_registry.py: the settings_mgr singleton is
pointed at a scratch file and the ffmpeg probe neutralised.
"""
from __future__ import annotations

import json
import os

import pytest

from deps import settings_mgr
from models.schemas import AppSettings
from services import feature_registry, plugin_registry


@pytest.fixture(autouse=True)
def _isolated_settings_file():
    original_file = settings_mgr._settings_file
    original_settings = settings_mgr._settings
    original_probe = settings_mgr._ffmpeg_probe_failed
    temp_file = original_file.parent / f"settings_featplug_{os.getpid()}.json"
    temp_file.unlink(missing_ok=True)
    settings_mgr._settings_file = temp_file
    settings_mgr._settings = AppSettings()
    settings_mgr._ffmpeg_probe_failed = True
    settings_mgr.save(settings_mgr.get())
    feature_registry.invalidate_enabled_cache()
    yield temp_file
    settings_mgr._settings_file = original_file
    settings_mgr._settings = original_settings
    settings_mgr._ffmpeg_probe_failed = original_probe
    feature_registry.invalidate_enabled_cache()
    temp_file.unlink(missing_ok=True)


def _write_settings(payload: dict) -> None:
    """Write a raw settings.json and reload the manager from it."""
    settings_mgr._settings_file.write_text(json.dumps(payload), encoding="utf-8")
    settings_mgr._settings = settings_mgr._load()
    feature_registry.invalidate_enabled_cache()


# ── the prod state, exactly ────────────────────────────────────────────────

def test_plugin_flag_beats_the_legacy_feature_flag() -> None:
    """plugin true + feature false -> the feature reads TRUE.

    This is the measured production pair. Reading only the legacy map is what
    made /api/features deny a plugin the owner had switched on.
    """
    _write_settings({
        "features": {"live-preview": False, "transcribe-vod": False},
        "plugins": {"plugin_live_preview": True},
    })
    assert feature_registry.is_enabled("live-preview") is True
    assert feature_registry.get_enabled_map()["live-preview"] is True
    # The one with no stored plugin choice still answers the legacy flag.
    assert feature_registry.is_enabled("transcribe-vod") is False


def test_plugin_off_beats_a_legacy_true() -> None:
    """plugin false + feature true -> FALSE: the plugin map wins both ways."""
    _write_settings({
        "features": {"transcribe-vod": True},
        "plugins": {"plugin_transcribe": False},
    })
    assert feature_registry.is_enabled("transcribe-vod") is False


def test_unaliased_feature_reads_the_legacy_map() -> None:
    """core-download / chat-live have no owning plugin: unchanged."""
    _write_settings({
        "features": {"core-download": False, "chat-live": False},
        "plugins": {"plugin_live_preview": True},
    })
    assert feature_registry.is_enabled("core-download") is False
    assert feature_registry.is_enabled("chat-live") is False


def test_no_stored_plugin_key_does_not_override() -> None:
    """A settings.json with no "plugins" object keeps the legacy resolution."""
    _write_settings({"features": {"live-preview": True}})
    assert plugin_registry.feature_flag("live-preview") is None
    assert feature_registry.is_enabled("live-preview") is True


# ── the write path keeps them in sync ──────────────────────────────────────

def test_setting_an_aliased_feature_writes_the_plugin_key() -> None:
    """PUT /api/settings/features must land where the app reads it."""
    _write_settings({"features": {}, "plugins": {}})
    updated = feature_registry.set_feature("live-preview", True)
    assert updated["live-preview"] is True
    on_disk = json.loads(settings_mgr._settings_file.read_text(encoding="utf-8"))
    assert on_disk["plugins"]["plugin_live_preview"] is True
    # and the Plugins screen agrees, because it reads the same key
    assert plugin_registry.enabled_map()["live-preview"] is True


def test_setting_an_unaliased_feature_does_not_touch_plugins() -> None:
    _write_settings({"features": {}, "plugins": {"plugin_transcribe": True}})
    feature_registry.set_features_bulk({"core-download": False})
    on_disk = json.loads(settings_mgr._settings_file.read_text(encoding="utf-8"))
    assert on_disk["features"]["core-download"] is False
    assert on_disk["plugins"] == {"plugin_transcribe": True}


def test_a_plugin_toggle_is_visible_to_the_feature_reader() -> None:
    """The 2026-11-10 defect end to end: toggle the plugin, read the feature."""
    _write_settings({"features": {"transcribe-vod": False}, "plugins": {}})
    assert feature_registry.is_enabled("transcribe-vod") is False
    plugin_registry.set_plugin("transcribe", True)
    feature_registry.invalidate_enabled_cache()
    assert feature_registry.is_enabled("transcribe-vod") is True
