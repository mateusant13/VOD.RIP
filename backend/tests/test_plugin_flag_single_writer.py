"""A plugin flag has exactly ONE writer, and it is POST /api/plugins.

Measured 2026-11-10 on the owner's box: `plugin_live_preview` was switched ON
mid-session (the app then painted 11 live tiles), and minutes later the file on
disk carried `false` again with **no user action**. The path is the save button:
GET /api/settings RETURNS the plugin map, the page keeps it in its settings
state, and `POST /api/settings` accepted it — so any page holding a snapshot
taken before the toggle echoed the stale value back and reverted it.

`SettingsUpdate` therefore carries no `plugins` field at all: a client that
still sends one is dropped by pydantic, and the stored map is untouched.

The manager here is a PRIVATE instance bound to a scratch file, not the
process-wide singleton: seeding the singleton's plugin map leaks into the next
test's "fresh install" read (measured — it turned
test_plugin_registry::test_is_enabled_resolves_the_stored_plugin_value RED).
"""
from __future__ import annotations

import json
import os

import pytest
from models.schemas import AppSettings, SettingsUpdate
from routers import settings as settings_router
from services.settings import SettingsManager


@pytest.fixture()
def isolated(monkeypatch):
    temp_file = settings_router.settings_mgr._settings_file.parent / f"settings_plugin_writer_{os.getpid()}.json"
    temp_file.unlink(missing_ok=True)
    manager = SettingsManager()
    manager._settings_file = temp_file
    manager._settings = AppSettings(plugins={"plugin_live_preview": True})
    manager._ffmpeg_probe_failed = True
    manager.save(manager.get())
    monkeypatch.setattr(settings_router, "settings_mgr", manager)
    yield temp_file
    temp_file.unlink(missing_ok=True)


def _on_disk(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_the_update_model_does_not_accept_a_plugin_map() -> None:
    """The field is gone, so no settings save can carry a plugin flag."""
    assert "plugins" not in SettingsUpdate.model_fields
    update = SettingsUpdate.model_validate(
        {"plugins": {"plugin_live_preview": False}, "ui_language": "pt-BR"}
    )
    # Dropped, not stored: the stale map is not even visible to the handler.
    assert not hasattr(update, "plugins")
    assert update.ui_language == "pt-BR"


def test_a_stale_plugin_map_in_a_settings_save_cannot_flip_the_flag(isolated) -> None:
    """The measured defect, end to end, through the real handler."""
    assert _on_disk(isolated)["plugins"]["plugin_live_preview"] is True
    update = SettingsUpdate.model_validate(
        {"plugins": {"plugin_live_preview": False}, "download_threads": 6}
    )
    settings_router._apply_settings_update(update)
    assert _on_disk(isolated)["plugins"]["plugin_live_preview"] is True
    # The rest of the save still lands — this is a field exclusion, not a
    # refusal of the request.
    assert _on_disk(isolated)["download_threads"] == 6


def test_the_update_model_does_not_accept_a_features_map() -> None:
    """The legacy features map has one writer too: PUT /api/settings/features.

    Measured 2026-11-10 on the owner's disk: `plugins["plugin_live_preview"]`
    was true while the legacy `features["live-preview"]` was false. The read
    path already prefers the plugin key (`feature_registry.get_enabled_map`),
    but the whole-object save still WROTE the legacy map raw — dead state that
    made two stored maps disagree. pydantic now drops the field.
    """
    assert "features" not in SettingsUpdate.model_fields
    update = SettingsUpdate.model_validate(
        {"features": {"live-preview": False}, "download_threads": 6}
    )
    assert not hasattr(update, "features")
    assert update.download_threads == 6


def test_a_stale_features_map_in_a_settings_save_is_ignored(isolated) -> None:
    """End to end through the real handler: the stored maps are untouched."""
    before = _on_disk(isolated)
    update = SettingsUpdate.model_validate(
        {"features": {"live-preview": False, "transcribe-vod": False}, "download_threads": 5}
    )
    settings_router._apply_settings_update(update)
    after = _on_disk(isolated)
    assert after.get("features") == before.get("features")
    assert after["plugins"]["plugin_live_preview"] is True
    assert after["download_threads"] == 5
