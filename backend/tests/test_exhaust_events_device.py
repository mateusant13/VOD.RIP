#!/usr/bin/env python3
"""GPU-01 exhaust fix: PANNs SED device routing + idle release.

Mock-only tests for services.archive_events:
  - _effective_device() honors the transcribe-lane pin (CPU lane -> cpu,
    GPU lane -> cuda); off-pool it follows the compute-probe default.
  - _sed_model() reloads per lane (a CPU-lane job never runs inference on
    the CUDA copy a GPU lane left behind).
  - _release_sed_on_idle() drops the module singleton on CPU lanes.
"""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

os.environ.setdefault("VODRIP_NO_DAEMONS", "1")
os.environ.pop("VODRIP_EVENTS_DEVICE", None)

from services import archive_events as _ev  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_sed(monkeypatch):
    monkeypatch.delenv("VODRIP_EVENTS_DEVICE", raising=False)
    _ev._sed = None
    _ev._sed_device = None
    yield
    _ev._sed = None
    _ev._sed_device = None


def _patch_pin(monkeypatch, pin):
    monkeypatch.setattr(
        "services.archive_transcribe._thread_pin",
        (lambda: pin) if pin is not None else (lambda: None),
    )


def _patch_detect(monkeypatch, device):
    monkeypatch.setattr(
        "services.archive_transcribe._detect_device",
        lambda: (device, "int8"),
    )


# --- device routing -----------------------------------------------------

def test_effective_device_follows_cpu_lane_pin(monkeypatch):
    """A CPU-pinned events job must never resolve to cuda (RTX is parakeet's)."""
    _patch_pin(monkeypatch, ("cpu", "int8"))
    _patch_detect(monkeypatch, "cuda")
    assert _ev._effective_device() == "cpu"


def test_effective_device_follows_gpu_lane_pin(monkeypatch):
    _patch_pin(monkeypatch, ("cuda", "int8"))
    _patch_detect(monkeypatch, "cpu")
    assert _ev._effective_device() == "cuda"


def test_effective_device_off_pool_uses_compute_probe(monkeypatch):
    """Off-pool (direct API/test call) -> the compute-probe default, which
    ignores Virtual Display Driver adapters."""
    _patch_pin(monkeypatch, None)
    _patch_detect(monkeypatch, "cpu")
    assert _ev._effective_device() == "cpu"
    _patch_detect(monkeypatch, "cuda")
    assert _ev._effective_device() == "cuda"


def test_effective_device_env_override_wins(monkeypatch):
    monkeypatch.setenv("VODRIP_EVENTS_DEVICE", "cuda")
    _patch_pin(monkeypatch, ("cpu", "int8"))
    assert _ev._effective_device() == "cuda"
    monkeypatch.setenv("VODRIP_EVENTS_DEVICE", "cpu")
    _patch_pin(monkeypatch, ("cuda", "int8"))
    assert _ev._effective_device() == "cpu"


# --- per-lane model reload ----------------------------------------------

class _FakeSED:
    instances = []

    def __init__(self, checkpoint_path, device):
        self.checkpoint_path = checkpoint_path
        self.device = device
        self.labels = ["Laughter", "Speech", "Music"]
        _FakeSED.instances.append(self)


@pytest.fixture
def _fake_panns(monkeypatch, tmp_path):
    _FakeSED.instances = []
    mod = types.ModuleType("panns_inference")
    mod.SoundEventDetection = _FakeSED
    monkeypatch.setitem(sys.modules, "panns_inference", mod)
    monkeypatch.setattr(_ev, "_ensure_checkpoint", lambda: str(tmp_path / "ckpt.pth"))
    return _FakeSED


def test_sed_model_reloads_per_lane(_fake_panns, monkeypatch):
    """A CPU lane that finds a CUDA copy reloads on CPU (and vice versa)."""
    _patch_detect(monkeypatch, "cuda")
    _patch_pin(monkeypatch, ("cuda", "int8"))
    m1 = _ev._sed_model()
    assert m1.device == "cuda"
    assert _FakeSED.instances == [m1]

    _patch_pin(monkeypatch, ("cpu", "int8"))
    m2 = _ev._sed_model()
    assert m2 is not m1 and m2.device == "cpu"
    assert len(_FakeSED.instances) == 2

    _patch_pin(monkeypatch, ("cuda", "int8"))
    m3 = _ev._sed_model()
    assert m3 is not m2 and m3.device == "cuda"
    assert len(_FakeSED.instances) == 3


def test_sed_model_reuses_same_lane_copy(_fake_panns, monkeypatch):
    _patch_pin(monkeypatch, ("cpu", "int8"))
    a = _ev._sed_model()
    b = _ev._sed_model()
    assert a is b and len(_FakeSED.instances) == 1


def test_sed_model_off_pool_reuses_compute_probe_copy(_fake_panns, monkeypatch):
    _patch_pin(monkeypatch, None)
    _patch_detect(monkeypatch, "cpu")
    a = _ev._sed_model()
    b = _ev._sed_model()
    assert a is b and a.device == "cpu"


# --- idle release -------------------------------------------------------

def test_release_sed_on_idle_cpu_lane(_fake_panns, monkeypatch):
    """A CPU lane releases the copy when the box is short of memory.

    CONTRACT MOVED 2026-11-15 (audit D3): the release used to fire on EVERY job's
    `finally`, so the next job re-paid 312.3 MiB and 2.5-34.6 s. It is now
    demand-driven, so this arm supplies the demand instead of relying on the pin
    alone — and `test_release_sed_keeps_the_copy_on_a_quiet_box` is its negative
    arm. Without that pair the fix would be unprovable either way.
    """
    _patch_pin(monkeypatch, ("cuda", "int8"))
    _ev._sed_model()
    assert _ev._sed is not None
    _patch_pin(monkeypatch, ("cpu", "int8"))
    monkeypatch.setattr(_ev, "_sed_release_pressure", lambda: "free_vram_mb=120 <= 900")
    _ev._release_sed_on_idle()
    assert _ev._sed is None and _ev._sed_device is None


def test_release_sed_keeps_the_copy_on_a_quiet_box(_fake_panns, monkeypatch):
    """The negative arm of the release: no pressure, no reload cost.

    MEASURED 2026-11-15: keeping the copy is what makes a second CPU-lane job
    cost zero model bytes; `PANNs SED loaded from` appearing 20+ times in one
    `worker.log` is the defect this asserts against.
    """
    _patch_pin(monkeypatch, ("cpu", "int8"))
    _ev._sed_model()
    assert _ev._sed is not None
    monkeypatch.setattr(_ev, "_sed_release_pressure", lambda: None)
    _ev._release_sed_on_idle()
    assert _ev._sed is not None, "a quiet box must keep the copy — reloading costs 312 MiB"


def test_the_pressure_probe_answers_none_when_nothing_is_tight(monkeypatch):
    """`_sed_release_pressure` names a reason only when one is measured."""
    monkeypatch.setattr(_ev, "_SED_RELEASE_VRAM_MB", 900.0)
    monkeypatch.setattr(_ev, "_SED_RELEASE_RSS_MB", 1e9)
    import services.system_pressure as _sp

    monkeypatch.setattr(_sp, "free_vram_mb", lambda: 8000.0)
    assert _ev._sed_release_pressure() is None
    monkeypatch.setattr(_sp, "free_vram_mb", lambda: 400.0)
    assert "free_vram_mb" in (_ev._sed_release_pressure() or "")


def test_release_sed_keeps_gpu_lane_copy(_fake_panns, monkeypatch):
    _patch_pin(monkeypatch, ("cuda", "int8"))
    _ev._sed_model()
    _ev._release_sed_on_idle()
    assert _ev._sed is not None, "the GPU lane owns the card — keep the copy"


def test_release_sed_off_pool_keeps_copy(_fake_panns, monkeypatch):
    _patch_pin(monkeypatch, None)
    _ev._sed_model()
    _ev._release_sed_on_idle()
    assert _ev._sed is not None


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
