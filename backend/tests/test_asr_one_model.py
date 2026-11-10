"""ONE recognizer, not two: the single-model and per-device caches must adopt.

MEASURED 2026-11-10 (watcher stutter dms dm-e6b5bdd59a83cd42d20a and
dm-3e3a9e0530f99e4df452, `python.exe` archive_transcribe child ranked the box's
top io producer at 6 202-6 473 ops/s): `backend/logs/worker.log` carried TWO
`Parakeet recognizer loaded` lines 6 s apart for the SAME job, both
`provider=cuda` (18:58:54 in 49.1 s, 18:59:00 in 5.0 s), with
`Resume: 1589/4192 chunks already transcribed` between them. The resume scan
takes the single-model path on the main thread (`_parakeet_global`); the pool
then takes the per-device path (`_shared_models[device]`) and, before this fix,
loaded a SECOND copy of the same weights for the same device.

Arms:
  1. single -> multi (same provider): ONE load, the pool adopts the global.
  2. multi -> single (same provider): ONE load, the global adopts the pool's.
  3. DIFFERENT providers: the adoption must NOT fire - two models is correct
     when they are not the same device.
  4. the pre-read reads the model in `_PREFAULT_CHUNK` pieces (operations), not
     page faults, and survives a missing file.

A test that cannot fail is decoration: arm 3 is the negative control for the
adoption predicate, and arm 1 fails on the pre-fix code with two loads.
"""
from __future__ import annotations

import pytest

from services import archive_transcribe as at


@pytest.fixture(autouse=True)
def _clean_model_state():
    """Every arm starts from "nothing loaded" and leaves it that way."""
    at._parakeet_global = None
    at._parakeet_global_provider = None
    at._shared_models.clear()
    at._multi_tls.active = False
    at._multi_tls.pin = None
    yield
    at._parakeet_global = None
    at._parakeet_global_provider = None
    at._shared_models.clear()
    at._multi_tls.active = False
    at._multi_tls.pin = None


class _Rec:
    def __init__(self, provider):
        self.provider = provider


@pytest.fixture
def loads(monkeypatch):
    """Count real loads; the hardware probes answer from the arm's own setting."""
    made: list[_Rec] = []

    def _load(provider: str = "cpu"):
        made.append(_Rec(provider))
        return made[-1]

    monkeypatch.setattr(at, "_load_parakeet", _load)
    monkeypatch.setattr(at, "_thread_pin", lambda: None)
    monkeypatch.setattr(at, "_detect_device", lambda: ("cuda", "slot0"))
    monkeypatch.setattr(at, "_parakeet_cuda_available", lambda: True)
    monkeypatch.setattr(at, "_parakeet_provider", lambda: "cuda")
    return made


def _enter_pool(device: str = "cuda") -> None:
    at._multi_tls.active = True
    at._multi_tls.pin = (device, "slot0")


def test_single_then_multi_loads_once(loads):
    """Arm 1: the resume-scan model is ADOPTED by the pool, not duplicated."""
    first = at._parakeet_model()          # main thread, single-model path
    _enter_pool("cuda")
    second = at._parakeet_model()         # pool thread, per-device path
    assert len(loads) == 1, f"two recognizers loaded for one device: {[r.provider for r in loads]}"
    assert second is first
    assert at._shared_models["cuda"] is first


def test_multi_then_single_loads_once(loads):
    """Arm 2: the mirror order adopts the pool's recognizer."""
    _enter_pool("cuda")
    first = at._parakeet_model()
    at._multi_tls.active = False
    second = at._parakeet_model()
    assert len(loads) == 1, f"two recognizers loaded for one device: {[r.provider for r in loads]}"
    assert second is first
    assert at._parakeet_global is first


def test_different_providers_are_not_adopted(loads, monkeypatch):
    """Arm 3 (negative control): a CPU model must not stand in for a CUDA one."""
    first = at._parakeet_model()          # single path, provider=cuda
    assert first.provider == "cuda"
    monkeypatch.setattr(at, "_parakeet_cuda_available", lambda: False)
    _enter_pool("cuda")                   # the pool's cuda slot degrades to cpu
    second = at._parakeet_model()
    assert len(loads) == 2, "a different provider MUST load its own model"
    assert second is not first
    assert second.provider == "cpu"


def test_prefault_reads_in_chunks(tmp_path, caplog):
    """Arm 4: the pre-read moves the bytes in 4 MiB operations, and skips a missing file."""
    blob = tmp_path / "encoder.onnx"
    size = at._PREFAULT_CHUNK * 3 + 1234
    blob.write_bytes(b"\0" * size)
    reads: list[int] = []
    class _Spy:
        def __init__(self, fh):
            self._fh = fh

        def readinto(self, buf):
            n = self._fh.readinto(buf)
            reads.append(n or 0)
            return n

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._fh.close()
            return False

    import builtins

    real_open = builtins.open
    def _open(path, *a, **k):
        fh = real_open(path, *a, **k)
        return _Spy(fh) if str(path) == str(blob) else fh

    builtins.open = _open
    try:
        with caplog.at_level("INFO", logger=at.logger.name):
            secs = at._prefault_model_files([str(blob), str(tmp_path / "missing.onnx")])
    finally:
        builtins.open = real_open
    assert secs >= 0.0
    assert sum(reads) == size, f"pre-read must consume the whole file, read {sum(reads)} of {size}"
    assert max(reads) <= at._PREFAULT_CHUNK
    assert len([n for n in reads if n]) == 4, f"expected 4 large reads, got {reads}"
    assert any("Model pre-read" in r.message for r in caplog.records), "the pre-read must log its numbers"
