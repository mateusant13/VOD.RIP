"""`metric-gate.box_load()` must never report an unmeasured load as 0.0.

MEASURED 2026-11-27: `box_load()` returned `0.0` when psutil was missing, and
`0.0` is a CLAIM ("the box is idle"), not a missing reading. The gate then
printed `box load 0% CPU (limit 25%)` and greened a latency claim it never
qualified. Both directions are arms: an unavailable reading is `None` and the
gate refuses with 3, while a real reading still compares against the limit.
"""
import importlib.util
import sys
from pathlib import Path

GATE = Path(__file__).resolve().parents[2] / "scripts" / "metric-gate.py"


def _gate():
    spec = importlib.util.spec_from_file_location("metric_gate_under_test", GATE)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_missing_psutil_is_unknown_not_zero(monkeypatch):
    """A missing probe must not be substituted with the most convenient number."""
    mod = _gate()
    real_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__

    def _no_psutil(name, *a, **k):
        if name == "psutil":
            raise ImportError("psutil unavailable (arm)")
        return real_import(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", _no_psutil)
    assert mod.box_load() is None, "an unavailable reading must be None, never 0.0"


def test_a_throwing_probe_is_unknown_not_zero(monkeypatch):
    """A probe that throws is also 'no reading', and must not read as idle."""
    mod = _gate()
    import types

    fake = types.ModuleType("psutil")

    def _boom(*a, **k):
        raise OSError("counter unavailable")

    fake.cpu_percent = _boom
    monkeypatch.setitem(sys.modules, "psutil", fake)
    assert mod.box_load() is None


def test_a_real_reading_is_returned(monkeypatch):
    """The adverse direction: a working probe must still produce its number."""
    mod = _gate()
    import types

    fake = types.ModuleType("psutil")
    fake.cpu_percent = lambda interval=1.0: 42.5
    monkeypatch.setitem(sys.modules, "psutil", fake)
    assert mod.box_load() == 42.5
