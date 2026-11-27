"""The runtime resolver must find a verified install on a drive the ranking missed.

MEASURED 2026-11-27 on this box: the drive ranking answered G:/VOD.RIP-models
(embed, panns, parakeet, translate) while the complete 82 MB runtime sat in
H:/VOD.RIP-models/asr-runtime. captions_available() then said "speech runtime is
not installed" with a verified install one drive over, which reads to the owner
as a broken model.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from services import asr_runtime


def _install(root: Path, name: str = "VOD-RIP-ASR.exe") -> Path:
    d = root / asr_runtime._SUBDIR
    d.mkdir(parents=True)
    (d / name).write_bytes(b"MZ")
    (d / asr_runtime._MARKER).write_text(
        json.dumps({"version": "0", "executable": name}), encoding="utf-8"
    )
    return d


@pytest.fixture
def resolver(monkeypatch):
    def bind(ranked: Path, siblings: list[Path]):
        monkeypatch.setattr(
            "services.disk_hygiene.whisper_cache_dir", lambda: ranked, raising=True
        )
        monkeypatch.setattr(asr_runtime, "_sibling_model_roots", lambda: siblings)
        return asr_runtime._resolve_runtime_dir()

    return bind


def test_the_ranked_drive_wins_when_its_install_is_complete(tmp_path, resolver):
    ranked = tmp_path / "ranked"
    complete = _install(ranked)
    other = tmp_path / "other"
    _install(other, "other.exe")

    assert resolver(ranked, [other]) == complete


def test_a_complete_install_on_a_sibling_drive_is_found(tmp_path, resolver):
    ranked = tmp_path / "ranked"
    (ranked / asr_runtime._SUBDIR).mkdir(parents=True)  # present, no marker
    other = tmp_path / "other"
    complete = _install(other)

    assert resolver(ranked, [ranked, other]) == complete


def test_no_complete_install_anywhere_returns_the_ranked_path(tmp_path, resolver):
    ranked = tmp_path / "ranked"
    other = tmp_path / "other"
    (other / asr_runtime._SUBDIR).mkdir(parents=True)  # markerless sibling

    assert resolver(ranked, [other]) == ranked / asr_runtime._SUBDIR


def test_the_sibling_scan_only_counts_dirs_that_exist(tmp_path, monkeypatch):
    (tmp_path / "VOD.RIP-models" / asr_runtime._SUBDIR).mkdir(parents=True)

    roots = asr_runtime._sibling_model_roots()

    if asr_runtime.os.name != "nt":
        assert roots == []
        return
    assert all((r / asr_runtime._SUBDIR).is_dir() for r in roots), roots
