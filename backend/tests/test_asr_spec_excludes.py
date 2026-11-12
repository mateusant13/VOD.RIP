"""Packaging invariant: `vod-rip-asr.spec` must not exclude a module the ASR
engines import at MODULE scope.

Measured 2026-11-07 on the frozen runtime (``py -3 -m PyInstaller
vod-rip-asr.spec``, then ``dist/VOD-RIP-ASR/VOD-RIP-ASR.exe --health``):

* ``matplotlib`` was excluded while ``panns_inference/inference.py:5`` does
  ``import matplotlib.pyplot`` at module scope -> ``--health`` exited 1 with
  ``"panns_inference": "missing: ModuleNotFoundError: No module named
  'matplotlib'"``, so the packaged events stage (default ON) could never load.
* ``scipy`` was excluded while ``librosa/core/audio.py:13`` does ``import
  scipy`` at module scope -> ``archive_events.detect_events`` died on
  ``librosa.resample`` (16k -> 32k for the SED model).

Neither shows up in the build log: PyInstaller collects ``panns_inference`` and
``librosa.core.audio`` happily and the excludes only remove their deps from the
archive. This test reads the spec's own ``excludes`` list and every engine's
module-scope imports, so re-adding either (or any future module-scope dep) is
RED before a bundle is built.

Run from the backend directory:
    py -3 -m pytest tests/test_asr_spec_excludes.py -q -p no:cacheprovider
"""

from __future__ import annotations

import ast
import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SPEC = ROOT / "vod-rip-asr.spec"

# Submodules, not just packages: the module-scope imports that broke the bundle
# live in `panns_inference/inference.py` and `librosa/core/audio.py`, which the
# package __init__ only pulls in through a relative import this walk does not
# follow (correctly - a relative sibling cannot be excluded by name).
ENGINES = (
    "panns_inference.inference",
    "librosa.core.audio",
    "silero_vad.model",
)


def _analysis_keyword(name: str) -> ast.expr:
    """The `Analysis(...)` keyword value called `name` from the ASR spec."""
    tree = ast.parse(SPEC.read_text(encoding="utf-8", errors="replace"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Analysis":
            for kw in node.keywords:
                if kw.arg == name:
                    return kw.value
    raise AssertionError(f"Analysis({name}=...) not found in {SPEC.name}")


def _excludes() -> set[str]:
    node = _analysis_keyword("excludes")
    assert isinstance(node, ast.List), "vod-rip-asr.spec: excludes must be a literal list"
    return {elt.value for elt in node.elts if isinstance(elt, ast.Constant)}


def _module_source(module_name: str) -> pathlib.Path:
    """Path of an installed module's source WITHOUT importing it.

    Importing `panns_inference` executes `config.py`, which needs the
    downloaded AudioSet label table in `~/panns_data` - so on a box without it
    (any fresh CI runner, and this dev box's dangling junction) an import-based
    lookup would `skip`, i.e. report a vacuous green for the exact invariant
    this test guards.
    """
    top = module_name.split(".")[0]
    spec = importlib.util.find_spec(top)  # resolves the path, executes nothing
    if spec is None or not spec.submodule_search_locations:
        pytest.skip(f"{top} is not installed here")
    root = pathlib.Path(list(spec.submodule_search_locations)[0])
    parts = module_name.split(".")[1:]
    for candidate in (root.joinpath(*parts).with_suffix(".py"),
                      root.joinpath(*parts, "__init__.py")):
        if candidate.is_file():
            return candidate
    pytest.skip(f"{module_name} source not found under {root}")


def _module_scope_imports(module_name: str) -> set[str]:
    """Top-level (not nested) absolute imports of an installed module."""
    tree = ast.parse(_module_source(module_name).read_text(encoding="utf-8", errors="replace"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    return names


def test_asr_excludes_keep_every_module_scope_engine_import() -> None:
    excludes = _excludes()
    offenders = []
    for engine in ENGINES:
        for name in sorted(_module_scope_imports(engine)):
            if name in excludes:
                offenders.append(f"{name} (imported at module scope by {engine})")
    assert not offenders, (
        "vod-rip-asr.spec excludes modules the ASR runtime imports on load: "
        + ", ".join(offenders)
    )


def test_asr_spec_ships_the_photon_sidecar_script() -> None:
    """`services.photon_asr.runner_path()` is `Path(__file__).parent /
    "photon_runner.py"`; frozen, `__file__` is `<_MEIPASS>/services/`, so the
    script must be collected as a data file next to it."""
    node = _analysis_keyword("datas")
    found = [
        elt.value
        for elt in ast.walk(node)
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
    ]
    assert any("photon_runner.py" in value for value in found), (
        "vod-rip-asr.spec datas must collect services/photon_runner.py"
    )
