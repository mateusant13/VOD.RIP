"""Owner order 2026-11-30: `scripts/angles-harness.py` scratch must never land on C:.

The COLD audit found the harness's six `tempfile.mkdtemp/TemporaryDirectory`
calls with no `dir=`, so every one fell through to %TEMP% (C: on this box).
`scripts/angles-live-preview.py` ships `scratch_root()`, but its candidates
include TEMP/TMP/gettempdir, so it cannot guarantee an off-C root.

This test is the RED/GREEN proof of the contract:

* the harness exposes ONE bounded resolver, `angles_scratch_root`, that prefers an
  explicit `VODRIP_ANGLES_SCRATCH`, then the H:/G: roots, and REFUSES with a typed
  `CannotMeasure` (verdict CANNOT-MEASURE) when no off-C writable root exists;
* every tempfile call in the harness passes `dir=` that root;
* with a fake C: %TEMP% plus a real off-C scratch root, every temp path the
  harness actually uses is off C:.

No product code is mocked: the resolver, the call sites, and `run()` are real.
"""
from __future__ import annotations

import ast
import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HARNESS_PATH = ROOT / "scripts" / "angles-harness.py"


def _load_harness():
    """Load `scripts/angles-harness.py` by path: `scripts/` is not a package."""
    spec = importlib.util.spec_from_file_location("angles_harness", HARNESS_PATH)
    assert spec and spec.loader, HARNESS_PATH
    module = importlib.util.module_from_spec(spec)
    sys.modules["angles_harness"] = module
    spec.loader.exec_module(module)
    return module


harness = _load_harness()


def _off_c_scratch_dir() -> Path:
    """A real, writable scratch directory guaranteed off C:.

    Derived from the repo's own volume (the lane pool lives on I:/H:/G:), so the
    proof never has to create a single byte of scratch on C:.
    """
    if os.name != "nt":
        return Path(tempfile.mkdtemp(prefix="angles-off-c-"))
    drive = os.path.splitdrive(str(Path(__file__).resolve()))[0]
    assert drive and drive.upper() != "C:", f"test must run off C:, got {drive}"
    return Path(tempfile.mkdtemp(prefix="angles-off-c-", dir=drive + os.sep))


@pytest.fixture()
def off_c_scratch():
    root = _off_c_scratch_dir()
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture()
def fake_c_temp(monkeypatch):
    """%TEMP%/%TMP%/%TMPDIR% all claim C:, so a resolver that trusts them is caught."""
    fake = "C:\\angles-red-temp-must-not-be-used"
    for key in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(key, fake)
    return fake


def _temp_calls(tree):
    """Every `tempfile.mkdtemp(...)`/`tempfile.TemporaryDirectory(...)` call."""
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        func = node.func
        if (isinstance(func.value, ast.Name) and func.value.id == "tempfile"
                and func.attr in ("mkdtemp", "TemporaryDirectory")):
            calls.append(node)
    return calls


def test_every_tempfile_call_passes_the_bounded_dir():
    """All six harness temp call sites name `dir=` -- none fall through to %TEMP%."""
    tree = ast.parse(HARNESS_PATH.read_text(encoding="utf-8"))
    calls = _temp_calls(tree)
    assert len(calls) >= 6, "expected at least the six harness scratch call sites"
    missing = []
    for node in calls:
        if not any(kw.arg == "dir" for kw in node.keywords):
            missing.append(f"line {node.lineno}: tempfile.{node.func.attr}(...) without dir=")
    assert not missing, "tempfile calls that silently land on %TEMP% (C:):\n" + "\n".join(missing)


def test_resolver_prefers_explicit_off_c_root(fake_c_temp, off_c_scratch, monkeypatch):
    """An explicit VODRIP_ANGLES_SCRATCH wins and is off C:, even with a C: %TEMP%."""
    monkeypatch.setenv(harness.SCRATCH_ROOT_ENV, str(off_c_scratch))
    root = Path(harness.angles_scratch_root())
    assert os.path.normcase(str(root)) == os.path.normcase(str(off_c_scratch)), root
    assert harness._is_off_c(root), f"resolver returned a C: root: {root}"
    assert root.drive.upper() != "C:"


def test_resolver_uses_off_c_roots_not_temp(fake_c_temp, monkeypatch):
    """With no explicit env, the resolver still never returns a C: root."""
    monkeypatch.delenv(harness.SCRATCH_ROOT_ENV, raising=False)
    root = Path(harness.angles_scratch_root())
    assert harness._is_off_c(root), f"resolver fell through to %TEMP% on C:: {root}"
    assert root.drive.upper() != "C:"


def test_resolver_refuses_typed_when_no_off_c_root(monkeypatch):
    """No off-C writable root -> typed CANNOT-MEASURE, never a silent C: fallback."""
    monkeypatch.delenv(harness.SCRATCH_ROOT_ENV, raising=False)
    with pytest.raises(harness.CannotMeasure) as exc:
        harness.angles_scratch_root(environ={}, drives=())
    assert exc.value.verdict == "CANNOT-MEASURE"


def test_explicit_c_root_is_a_loud_refusal():
    """An explicit env pointing at C: is a misconfiguration, never honored."""
    with pytest.raises(harness.CannotMeasure) as exc:
        harness.angles_scratch_root(
            environ={harness.SCRATCH_ROOT_ENV: "C:\\nope"}, drives=())
    assert exc.value.verdict == "CANNOT-MEASURE"


def test_run_creates_every_temp_path_off_c(fake_c_temp, off_c_scratch, monkeypatch):
    """`run()` is the real mkdtemp consumer; every temp dir it makes is off C:.

    A spy records the kwargs `run()` (and the resolver's own writability probe)
    hand to `tempfile.mkdtemp`. When a call forgets `dir=` the spy fabricates a
    C: path -- creating nothing -- so the assertion below is RED on unmodified
    code without ever writing scratch to C:.
    """
    monkeypatch.setenv(harness.SCRATCH_ROOT_ENV, str(off_c_scratch))
    real_mkdtemp = tempfile.mkdtemp
    real_TemporaryDirectory = tempfile.TemporaryDirectory
    calls = []

    def spy(*args, **kwargs):
        calls.append(dict(kwargs))
        if "dir" not in kwargs:
            return os.path.join("C:\\angles-red-temp-must-not-be-used", "angles-run-fake")
        return real_mkdtemp(*args, **kwargs)

    fake_tempfile = type(sys)("tempfile_spy")
    fake_tempfile.mkdtemp = spy
    fake_tempfile.TemporaryDirectory = real_TemporaryDirectory
    monkeypatch.setattr(harness, "tempfile", fake_tempfile)

    harness.run("py -3 -c \"print(42)\"", 30.0)

    assert calls, "run() created no temp dir"
    assert all("dir" in c for c in calls), f"a temp call omitted dir= (lands on %TEMP%/C:): {calls}"
    assert all(harness._is_off_c(c["dir"]) for c in calls), \
        f"a temp call named a C: dir: {calls}"
