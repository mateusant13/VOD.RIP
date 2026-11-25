"""Feature manifest rows are derived from plugin_registry, not hand-maintained.

The old cross-check compared two hand-written copies (backend MANIFEST and
src/lib/featureManifest.ts). The backend copy is gone: costs and defaults now
come from PLUGINS / ALWAYS_ON, so this test asserts the derived rows keep the
/api/settings/features shape and match the plugin catalog exactly. The TS
mirror is a frontend concern, outside this slice.
"""
from services import feature_registry, plugin_registry


def test_manifest_rows_match_the_plugin_catalog() -> None:
    rows = {r["id"]: r for r in feature_registry.get_manifest()}
    assert set(rows) == set(feature_registry.FEATURE_TO_PLUGIN) | feature_registry.ALWAYS_ON_FEATURES
    by_id = {p.id: p for p in plugin_registry.PLUGINS}
    for fid, pid in feature_registry.FEATURE_TO_PLUGIN.items():
        row = rows[fid]
        plugin = by_id[pid]
        assert row["id"] == fid
        assert row["cost"] == (
            "heavy" if (plugin.disk_mb or plugin.vram_mb or plugin.ram_mb) else "light"
        )
        assert row["defaultEnabled"] is plugin.defaultOn
        assert row["description"] == plugin.blurb
    for fid in feature_registry.ALWAYS_ON_FEATURES:
        assert rows[fid]["cost"] == "light"
        assert rows[fid]["defaultEnabled"] is True
        assert rows[fid]["description"]


def test_manifest_shape_is_unchanged() -> None:
    for row in feature_registry.get_manifest():
        assert set(row) == {"id", "cost", "defaultEnabled", "description"}
        assert isinstance(row["defaultEnabled"], bool)
