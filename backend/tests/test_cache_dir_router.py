"""WS-8 cache-dir routing — /api/settings cache_dir round-trip, per-cache
root routing (whisper / yt-dlp / embed; preview follows the DATA disk),
env-override precedence, and the probe-file acceptance (a configured
cache_dir receives new cache writes). Scratch env only: the shared settings
manager is redirected to a tmp file and VODRIP_CACHE_DIR / VODRIP_DATA_DIR
(pinned by conftest) are cleared where the setting itself must win. Real
%APPDATA%/VOD.RIP is never touched.
"""

from __future__ import annotations

import os

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app import app
from deps import settings_mgr
from models.schemas import AppSettings
from services import archive_embed, archive_transcribe, disk_hygiene, ytdlp_cache
from services.preview._state import preview_root


@pytest.fixture(autouse=True)
def _reset_settings(tmp_path):
    """Redirect the shared settings manager to a scratch file (mirrors
    test_whisper_model_settings' reset convention; env restored, not popped)."""
    original_file = settings_mgr._settings_file
    original_dir = settings_mgr._settings_dir
    scratch_dir = tmp_path / "VOD.RIP"
    scratch_dir.mkdir(parents=True, exist_ok=True)
    settings_mgr._settings_dir = scratch_dir
    settings_mgr._settings_file = scratch_dir / "settings.json"
    settings_mgr._settings = AppSettings()
    yield
    settings_mgr._settings_file = original_file
    settings_mgr._settings_dir = original_dir


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


# --- /api/settings round-trip ------------------------------------------------

@pytest.mark.asyncio
async def test_cache_dir_roundtrip(client):
    resp = await client.post("/api/settings", json={"cache_dir": "D:/caches"}, timeout=10.0)
    assert resp.status_code == 200
    assert resp.json()["cache_dir"] == "D:/caches"

    resp = await client.get("/api/settings", timeout=10.0)
    assert resp.status_code == 200
    assert resp.json()["cache_dir"] == "D:/caches"


@pytest.mark.asyncio
async def test_cache_dir_blank_returns_to_auto(client):
    resp = await client.post("/api/settings", json={"cache_dir": "D:/caches"}, timeout=10.0)
    assert resp.status_code == 200
    resp = await client.post("/api/settings", json={"cache_dir": "   "}, timeout=10.0)
    assert resp.status_code == 200
    assert resp.json()["cache_dir"] == "", "whitespace cache_dir means auto"


# --- per-cache routing (setting wins once env is cleared) --------------------

@pytest.mark.asyncio
async def test_whisper_cache_routed_by_own_setting(client, monkeypatch):
    """Whisper models follow whisper_model_cache (own disk choice), NOT the
    heavy cache_dir: the picker writes <drive>\\VOD.RIP-models and the auto
    rule uses best_model_cache_drive()."""
    monkeypatch.delenv("VODRIP_WHISPER_CACHE", raising=False)
    monkeypatch.delenv("VODRIP_CACHE_DIR", raising=False)
    resp = await client.post(
        "/api/settings",
        json={"cache_dir": "D:/caches", "whisper_model_cache": "H:/VOD.RIP-models"},
     timeout=10.0)
    assert resp.status_code == 200
    assert disk_hygiene.whisper_cache_dir() == Path("H:/VOD.RIP-models")
    assert archive_transcribe._cache_dir() == Path("H:/VOD.RIP-models")

    # cache_dir alone must NOT move the whisper cache (falls back to auto).
    monkeypatch.setattr("services.disk_hygiene.best_model_cache_drive", lambda: None)
    # No legacy cache-dir models exist (hermetic: cache_root pinned to None so
    # the auto branch cannot fall back to a real <cache root>/whisper-models).
    monkeypatch.setattr("services.settings.cache_root", lambda: None)
    resp = await client.post(
        "/api/settings", json={"cache_dir": "D:/caches", "whisper_model_cache": ""}
    , timeout=10.0)
    assert resp.status_code == 200
    assert disk_hygiene.whisper_cache_dir() == disk_hygiene._get_appdata_dir() / "whisper-models"


@pytest.mark.asyncio
async def test_ytdlp_cache_routed_through_cache_dir(client, tmp_path, monkeypatch):
    monkeypatch.delenv("VODRIP_CACHE_DIR", raising=False)
    caches = tmp_path / "caches"
    resp = await client.post("/api/settings", json={"cache_dir": str(caches)}, timeout=10.0)
    assert resp.status_code == 200
    assert ytdlp_cache._get_cache_dir() == caches / "yt-dlp-cache"
    assert (caches / "yt-dlp-cache").is_dir()


@pytest.mark.asyncio
async def test_preview_root_routed_through_data_dir(client, monkeypatch):
    """Preview media is 'fetched quickly' data: kd_preview follows the data
    disk (fastest), NOT the heavy cache disk (biggest free)."""
    monkeypatch.delenv("VODRIP_CACHE_DIR", raising=False)
    monkeypatch.delenv("VODRIP_DATA_DIR", raising=False)
    resp = await client.post(
        "/api/settings", json={"cache_dir": "C:/heavy", "data_dir": "D:/data"}
    , timeout=10.0)
    assert resp.status_code == 200
    assert preview_root() == Path("D:/data") / "kd_preview"


def _pin_models_root(monkeypatch, root):
    """Pin the disk probe that decides WHICH drive holds model.onnx.

    `_cache_dir()` asks `models_root_with()` for the root (the 2026-11-11 fix:
    the embedder's own file decides its drive), so on a dev box whose weights
    sit on another drive the un-stubbed probe answers THAT drive and every
    expectation below turns into a fact about the machine. These arms are about
    precedence and migration, so the probe is pinned and the subject stays live.
    """
    def probe(rel, *a, **kw):
        return Path(str(root))
    probe.cache_clear = lambda: None   # cache_dir_changed() clears the real one
    monkeypatch.setattr("services.disk_hygiene.models_root_with", probe)


def test_embed_models_follow_models_folder_not_cache_dir(monkeypatch, tmp_path):
    """Embed ONNX weights follow the AI-models folder (whisper_model_cache),
    NOT the heavy cache_dir — model weights never resolve under the cache
    disk (storage-ownership fix)."""
    monkeypatch.delenv("VODRIP_EMBED_CACHE", raising=False)
    monkeypatch.delenv("VODRIP_WHISPER_CACHE", raising=False)  # env cleared so the setting wins
    monkeypatch.setenv("VODRIP_CACHE_DIR", str(tmp_path / "cache"))
    # models_root_with() prefers the drive that actually HOLDS model.onnx (the
    # 2026-11-11 fix), so on a dev box whose weights sit on another drive the
    # un-stubbed probe answers that drive. Pin the probe to the settings root:
    # this arm is about cache_dir never winning, not about the file search.
    _pin_models_root(monkeypatch, "H:/VOD.RIP-models")
    with patch("deps.settings_mgr") as mgr:
        mgr.get.return_value = SimpleNamespace(
            cache_dir="D:/caches", whisper_model_cache="H:/VOD.RIP-models"
        )
        assert archive_embed._cache_dir() == Path("H:/VOD.RIP-models") / "embed-models"


def test_embed_models_auto_under_models_drive(monkeypatch, tmp_path):
    """Auto (no models setting): embed models resolve under the auto-picked
    models drive, never under cache_dir."""
    monkeypatch.delenv("VODRIP_EMBED_CACHE", raising=False)
    monkeypatch.delenv("VODRIP_WHISPER_CACHE", raising=False)
    monkeypatch.setenv("VODRIP_CACHE_DIR", str(tmp_path / "cache"))
    # The auto-picked models drive is what models_root_with() answers; pin it so
    # "auto" means the models root, not this box's weight location.
    _pin_models_root(monkeypatch, "H:/VOD.RIP-models")
    archive_embed.cache_dir_changed()   # drop the lru from any earlier arm
    with patch("deps.settings_mgr") as mgr:
        mgr.get.return_value = SimpleNamespace(cache_dir="D:/caches", whisper_model_cache="")
        assert archive_embed._cache_dir() == Path("H:\\VOD.RIP-models") / "embed-models"


def test_embed_models_legacy_cache_dir_reused_until_migrated(monkeypatch, tmp_path):
    """Migration: a models folder that holds nothing yet falls back to the
    legacy <cache root>/embed-models (no re-download); a populated models
    folder wins over the legacy location."""
    monkeypatch.delenv("VODRIP_EMBED_CACHE", raising=False)
    monkeypatch.delenv("VODRIP_WHISPER_CACHE", raising=False)
    monkeypatch.setenv("VODRIP_CACHE_DIR", str(tmp_path / "cache"))
    _pin_models_root(monkeypatch, tmp_path / "models")
    archive_embed.cache_dir_changed()
    legacy = tmp_path / "cache" / "embed-models"
    (legacy / "e5-small-int8").mkdir(parents=True)
    with patch("deps.settings_mgr") as mgr:
        mgr.get.return_value = SimpleNamespace(
            cache_dir=str(tmp_path / "cache"), whisper_model_cache=str(tmp_path / "models")
        )
        # primary (models folder) is empty -> legacy reused
        assert archive_embed._cache_dir() == legacy
        # a real model dir in the models folder flips resolution to primary
        (tmp_path / "models" / "embed-models" / "e5-small-int8").mkdir(parents=True)
        assert archive_embed._cache_dir() == tmp_path / "models" / "embed-models"


# --- env overrides still win -------------------------------------------------

def test_whisper_env_beats_cache_dir(monkeypatch):
    monkeypatch.setenv("VODRIP_WHISPER_CACHE", "X:/hub")
    monkeypatch.delenv("VODRIP_CACHE_DIR", raising=False)
    with patch("deps.settings_mgr") as mgr:
        mgr.get.return_value = SimpleNamespace(cache_dir="D:/caches")
        assert disk_hygiene.whisper_cache_dir() == Path("X:/hub")


def test_embed_env_beats_cache_dir(monkeypatch):
    monkeypatch.setenv("VODRIP_EMBED_CACHE", "X:/embed")
    monkeypatch.delenv("VODRIP_CACHE_DIR", raising=False)
    with patch("deps.settings_mgr") as mgr:
        mgr.get.return_value = SimpleNamespace(cache_dir="D:/caches")
        assert archive_embed._cache_dir() == Path("X:/embed")


def test_embed_cache_dir_memoized_per_env(monkeypatch, tmp_path):
    """Latency fix: the drive-probe half of archive_embed._cache_dir() is
    memoized per env/settings key — whisper_cache_dir (and the PowerShell
    disk inventory under it) runs ONCE, never on every semantic request;
    the env override still bypasses it entirely, and cache_dir_changed()
    re-arms the probe explicitly."""
    monkeypatch.delenv("VODRIP_EMBED_CACHE", raising=False)
    monkeypatch.delenv("VODRIP_WHISPER_CACHE", raising=False)
    monkeypatch.setenv("VODRIP_CACHE_DIR", str(tmp_path / "cache"))
    # models_root_with() calls whisper_cache_dir() itself when it is not pinned;
    # counting it here would then measure two consumers, not the memo.
    _pin_models_root(monkeypatch, tmp_path / "models")
    archive_embed.cache_dir_changed()
    calls = {"n": 0}
    real = disk_hygiene.whisper_cache_dir

    def counting_cache_dir():
        calls["n"] += 1
        return real()

    monkeypatch.setattr(disk_hygiene, "whisper_cache_dir", counting_cache_dir)
    with patch("deps.settings_mgr") as mgr:
        mgr.get.return_value = SimpleNamespace(
            cache_dir=str(tmp_path / "cache"), whisper_model_cache=""
        )
        first = archive_embed._cache_dir()
        assert archive_embed._cache_dir() == first
        assert calls["n"] == 1, "repeated _cache_dir() must hit the memo"
        # explicit invalidator re-arms the probe
        archive_embed.cache_dir_changed()
        assert archive_embed._cache_dir() == first
        assert calls["n"] == 2, "cache_dir_changed() must force a re-probe"
    monkeypatch.setenv("VODRIP_EMBED_CACHE", "X:/embed")
    assert archive_embed._cache_dir() == Path("X:/embed")
    assert calls["n"] == 2, "the env override must not touch the ladder"
    archive_embed.cache_dir_changed()  # leave the memo clean for later tests


# --- probe-file acceptance ---------------------------------------------------

@pytest.mark.asyncio
async def test_probe_file_lands_under_whisper_model_cache(client, tmp_path, monkeypatch):
    """Acceptance: with whisper_model_cache persisted in a scratch settings
    file, a new whisper cache write lands under it (env cleared so the
    setting wins)."""
    monkeypatch.delenv("VODRIP_WHISPER_CACHE", raising=False)
    monkeypatch.delenv("VODRIP_CACHE_DIR", raising=False)
    resp = await client.post(
        "/api/settings", json={"whisper_model_cache": str(tmp_path / "caches" / "VOD.RIP-models")}
    , timeout=10.0)
    assert resp.status_code == 200

    cache = disk_hygiene.whisper_cache_dir()
    assert cache == tmp_path / "caches" / "VOD.RIP-models"
    probe = cache / "probe.bin"
    probe.parent.mkdir(parents=True, exist_ok=True)  # the cache consumer creates dirs
    probe.write_bytes(b"probe")
    assert probe.is_file(), "a cache write must land under the configured whisper_model_cache"
    assert (tmp_path / "caches" / "VOD.RIP-models" / "probe.bin").is_file()


# --- yt-dlp cache size walk (UNBOUNDED-WALK finding) --------------------------

def _counted_stats(monkeypatch):
    """Count real Path.stat calls; os.walk yields a whole scandir at once."""
    real_stat = Path.stat
    seen = []

    def counted_stat(self, *args, **kwargs):
        seen.append(self)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", counted_stat)
    return seen


def test_dir_size_exact_below_derived_cap(tmp_path, monkeypatch):
    root = tmp_path / "few"
    root.mkdir()
    for i in range(3):
        (root / f"f{i}.part").write_bytes(b"1234567")
    seen = _counted_stats(monkeypatch)

    # 4 MiB ceiling / 1 MiB minimum accountable fragment = 4-entry walk cap.
    assert ytdlp_cache._dir_size(root, 4 * 1024 * 1024) == 21
    assert len(seen) == 3, "an under-cap tree must be sized exactly"


def test_dir_size_stops_at_entry_cap_and_marks_truncation(tmp_path, monkeypatch):
    root = tmp_path / "many"
    root.mkdir()
    for i in range(10):
        (root / f"f{i}.part").write_bytes(b"x")
    seen = _counted_stats(monkeypatch)

    size = ytdlp_cache._dir_size(root, 4 * 1024 * 1024)
    assert len(seen) == 4, "the walk must stop stat-ing at the ceiling-derived cap"
    assert size == 4 * 1024 * 1024 + 1, "truncation must report 'over ceiling'"


def test_prune_enforces_ceiling_when_a_subtree_walk_truncates(tmp_path):
    cache = tmp_path / "yt-dlp-cache"
    cache.mkdir()
    victim = cache / "victim"
    victim.mkdir()
    for i in range(10):
        (victim / f"f{i}.part").write_bytes(b"x")
    os.utime(victim, (1, 1))  # oldest top-level entry
    small = cache / "small"
    small.mkdir()
    (small / "keep.part").write_bytes(b"12345")
    os.utime(small, (2_000_000_000, 2_000_000_000))

    ytdlp_cache._prune_cache_dir(cache, 4 * 1024 * 1024)

    assert not victim.exists(), "a truncated subtree must still be pruned"
    assert (small / "keep.part").read_bytes() == b"12345", "prune must stop at the ceiling"
