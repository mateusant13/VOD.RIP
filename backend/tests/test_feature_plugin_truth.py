"""Feature/plugin truth — feature_registry is a DERIVED VIEW of plugin_registry.

MEASURED 2026-11-25 on fresh settings, both resolvers in one process:

    features: {live-preview: false, live-captions: true, chat-live: false, ...}
    plugins:  {plugin_live_preview: true, plugin_live_subtitles: false, ...}

/api/settings/features reported the feature map while the UI gated on the
plugin map. There is no independent feature state now: three ids are aliased
to plugins, two are always-on, and an unknown id is False.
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
    yield temp_file
    settings_mgr._settings_file = original_file
    settings_mgr._settings = original_settings
    settings_mgr._ffmpeg_probe_failed = original_probe
    temp_file.unlink(missing_ok=True)


def _write_settings(payload: dict) -> None:
    """Write a raw settings.json and reload the manager from it."""
    settings_mgr._settings_file.write_text(json.dumps(payload), encoding="utf-8")
    settings_mgr._settings = settings_mgr._load()


# ── the two maps agree by construction ────────────────────────────────────

def test_aliased_ids_are_the_plugin_map() -> None:
    """The measured divergence on a scratch settings file, closed end to end."""
    _write_settings({
        "features": {
            "live-preview": False,
            "live-captions": True,
            "transcribe-vod": False,
            "chat-live": False,
        },
        "plugins": {
            "plugin_live_preview": True,
            "plugin_live_subtitles": False,
        },
    })
    features = feature_registry.get_enabled_map()
    plugins = plugin_registry.enabled_map()
    assert features["live-preview"] == plugins["live-preview"] is True
    assert features["live-captions"] == plugins["live-subtitles"] is False
    assert features["transcribe-vod"] == plugins["transcribe"] is False
    # ALWAYS_ON features were never toggleable: a stale false cannot gate them.
    assert features["chat-live"] is True
    assert features["core-download"] is True


def test_plugin_off_beats_a_legacy_true() -> None:
    """plugin false + feature true -> FALSE: the plugin map is the truth."""
    _write_settings({
        "features": {"transcribe-vod": True},
        "plugins": {"plugin_transcribe": False},
    })
    assert feature_registry.is_enabled("transcribe-vod") is False


def test_always_on_features_ignore_a_stale_false() -> None:
    """chat-live and core-download resolve TRUE regardless of stored flags."""
    _write_settings({
        "features": {"core-download": False, "chat-live": False},
        "plugins": {},
    })
    assert feature_registry.is_enabled("core-download") is True
    assert feature_registry.is_enabled("chat-live") is True
    assert plugin_registry.is_enabled("live-chat") is True


def test_no_stored_plugin_key_uses_plugin_migration() -> None:
    """A settings.json with no "plugins" object keeps the legacy choice."""
    _write_settings({"features": {"live-preview": True}})
    assert plugin_registry.feature_flag("live-preview") is None
    assert plugin_registry.enabled_map()["live-preview"] is True
    assert feature_registry.is_enabled("live-preview") is True


def test_unknown_feature_is_false() -> None:
    """Unknown ids stay False on the legacy contract."""
    _write_settings({"features": {}, "plugins": {}})
    assert feature_registry.is_enabled("not-a-feature") is False
    assert "not-a-feature" not in feature_registry.get_enabled_map()


# ── the write path keeps them in sync ──────────────────────────────────────

def test_setting_an_aliased_feature_writes_the_plugin_key() -> None:
    """PUT /api/settings/features must land where the app reads it."""
    _write_settings({"features": {}, "plugins": {}})
    updated = feature_registry.set_feature("live-preview", True)
    assert updated["live-preview"] is True
    on_disk = json.loads(settings_mgr._settings_file.read_text(encoding="utf-8"))
    assert on_disk["plugins"]["plugin_live_preview"] is True
    assert plugin_registry.enabled_map()["live-preview"] is True


def test_setting_an_unaliased_feature_does_not_touch_plugins() -> None:
    _write_settings({"features": {}, "plugins": {"plugin_transcribe": True}})
    feature_registry.set_features_bulk({"core-download": False})
    on_disk = json.loads(settings_mgr._settings_file.read_text(encoding="utf-8"))
    assert on_disk["features"]["core-download"] is False
    assert on_disk["plugins"] == {"plugin_transcribe": True}
    # Always-on: writing the legacy key cannot switch the surface off.
    assert feature_registry.is_enabled("core-download") is True


def test_a_plugin_toggle_is_visible_to_the_feature_reader() -> None:
    """The 2026-11-10 defect end to end: toggle the plugin, read the feature."""
    _write_settings({"features": {"transcribe-vod": False}, "plugins": {}})
    assert feature_registry.is_enabled("transcribe-vod") is False
    plugin_registry.set_plugin("transcribe", True)
    assert feature_registry.is_enabled("transcribe-vod") is True


def test_manifest_rows_carry_the_api_shape_from_plugin_truth() -> None:
    """The /api/settings/features response shape is unchanged; values are not."""
    rows = {r["id"]: r for r in feature_registry.get_manifest()}
    assert set(rows) == set(feature_registry.FEATURE_TO_PLUGIN) | feature_registry.ALWAYS_ON_FEATURES
    for row in rows.values():
        assert set(row) == {"id", "cost", "defaultEnabled", "description"}
        assert isinstance(row["defaultEnabled"], bool)
        assert row["description"]
    assert rows["live-preview"]["defaultEnabled"] is True    # plugin defaultOn
    assert rows["live-captions"]["defaultEnabled"] is False   # live-subtitles
    assert rows["chat-live"]["defaultEnabled"] is True
    assert feature_registry.get_defaults() == {
        fid: row["defaultEnabled"] for fid, row in rows.items()
    }
    assert feature_registry.is_heavy("live-preview") is True
    assert feature_registry.is_heavy("chat-live") is False
    assert feature_registry.is_heavy("not-a-feature") is False
