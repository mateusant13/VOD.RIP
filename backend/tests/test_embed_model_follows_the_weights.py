"""A model family's own weights decide its root, not the free-space pick.

WHY (measured 2026-11-11): this box ended up with SPLIT model homes —
`C:\\VOD.RIP-models` held panns/parakeet/photon/translate, `G:\\VOD.RIP-models`
held those PLUS `embed-models/e5-small-int8` (118 MB model.onnx, 17 MB
tokenizer). `whisper_cache_dir()` answered C: (best_model_cache_drive breaks a
speed-tier tie by most free space), so `archive_embed._load()` found no
model.onnx and EVERY semantic search degraded to lexical while the weights sat
1.5 GB away on another drive. `models_root_with()` follows the file.
"""

from pathlib import Path

import pytest

from services import disk_hygiene


def _root(tmp_path: Path, name: str) -> Path:
    r = tmp_path / name
    (r / "VOD.RIP-models" / "embed-models" / "e5-small-int8").mkdir(parents=True)
    return r


def test_the_family_root_is_the_one_that_holds_the_file(tmp_path, monkeypatch):
    empty = _root(tmp_path, "c")
    holder = _root(tmp_path, "g")
    (holder / "VOD.RIP-models" / "embed-models" / "e5-small-int8" / "model.onnx").write_bytes(b"onnx")

    monkeypatch.setattr(
        disk_hygiene, "whisper_cache_dir", lambda: empty / "VOD.RIP-models"
    )
    from services import disk_detect

    monkeypatch.setattr(
        disk_detect,
        "disk_inventory",
        lambda: [
            {"drive": str(empty / ""), "speed_rank": 1, "free_bytes": 10**12},
            {"drive": str(holder / ""), "speed_rank": 1, "free_bytes": 10**11},
        ],
    )
    disk_hygiene.models_root_with.cache_clear()
    got = disk_hygiene.models_root_with("embed-models/e5-small-int8/model.onnx")
    assert Path(got) == holder / "VOD.RIP-models", (
        f"resolved {got}; the model file is under {holder}")


def test_a_populated_base_wins_without_a_drive_walk(tmp_path, monkeypatch):
    base = _root(tmp_path, "c")
    (base / "VOD.RIP-models" / "embed-models" / "e5-small-int8" / "model.onnx").write_bytes(b"onnx")
    monkeypatch.setattr(
        disk_hygiene, "whisper_cache_dir", lambda: base / "VOD.RIP-models"
    )

    def _boom():
        raise AssertionError("disk_inventory walked although the base has the file")

    from services import disk_detect

    monkeypatch.setattr(disk_detect, "disk_inventory", _boom)
    disk_hygiene.models_root_with.cache_clear()
    assert Path(
        disk_hygiene.models_root_with("embed-models/e5-small-int8/model.onnx")
    ) == base / "VOD.RIP-models"


def test_nobody_has_it_so_the_base_is_where_it_would_be_downloaded(tmp_path, monkeypatch):
    base = _root(tmp_path, "c")
    empty = _root(tmp_path, "g")
    monkeypatch.setattr(
        disk_hygiene, "whisper_cache_dir", lambda: base / "VOD.RIP-models"
    )
    from services import disk_detect

    monkeypatch.setattr(
        disk_detect,
        "disk_inventory",
        lambda: [{"drive": str(empty / ""), "speed_rank": 1, "free_bytes": 10**12}],
    )
    disk_hygiene.models_root_with.cache_clear()
    assert Path(
        disk_hygiene.models_root_with("embed-models/e5-small-int8/model.onnx")
    ) == base / "VOD.RIP-models"


def test_the_embedder_resolves_through_the_family_root(tmp_path, monkeypatch):
    """The wiring, not the helper: `_cache_dir()` must be the dir that HAS the
    model, and on this box that was G:, not the C: the picker named."""
    holder = _root(tmp_path, "g")
    (holder / "VOD.RIP-models" / "embed-models" / "e5-small-int8" / "model.onnx").write_bytes(b"onnx")
    monkeypatch.delenv("VODRIP_EMBED_CACHE", raising=False)
    monkeypatch.setattr(
        disk_hygiene, "whisper_cache_dir", lambda: tmp_path / "c" / "VOD.RIP-models"
    )
    monkeypatch.setattr(
        disk_hygiene, "models_root_with",
        lambda rel: str(holder / "VOD.RIP-models"),
    )
    from services import archive_embed

    got = archive_embed._cache_dir()
    assert got == holder / "VOD.RIP-models" / "embed-models"
    assert (got / "e5-small-int8" / "model.onnx").is_file(), (
        "the resolved dir must be the one holding the model file")
