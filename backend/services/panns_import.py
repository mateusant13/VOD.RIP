"""Import PANNs without its own directory bug."

``panns_inference`` creates its model folder with a bare ``os.mkdir`` at import
time, so it raises ``FileExistsError`` (WinError 183) on any box where
``~/panns_data`` already exists - which is every box after one successful run.
Measured 2026-11-07 on the frozen ASR bundle:
``panns_inference: missing: FileExistsError: [WinError 183] ... 'C:/Users/<user>/panns_data'``
and the health payload went ``degraded``; the events stage can never load.

The guard is scoped to the import: ``os.mkdir`` swallows only ``EACCES``-like
"already exists" for that one directory, and every other mkdir in the process is
the stdlib one again once the import returns.
"""
from __future__ import annotations

import os
from types import ModuleType

_EEXIST = (FileExistsError, PermissionError)

# PANNs fetches this with `wget` at import time, which does not exist on Windows:
# measured 2026-11-07, the frozen bundle raised FileNotFoundError on
# '~/panns_data/class_labels_indices.csv' after the wget call printed
# "'wget' nao e reconhecido". The file is a 12 KB public CSV; fetching it with
# the stdlib removes the external-tool dependency entirely.
_LABELS_URL = (
    "https://storage.googleapis.com/us_audioset/youtube_corpus/v1/csv/"
    "class_labels_indices.csv"
)


def _ensure_labels() -> None:
    """Make sure PANNs' label CSV exists, without ``wget``."""
    import urllib.request
    from pathlib import Path

    target = Path.home() / "panns_data" / "class_labels_indices.csv"
    if target.is_file() and target.stat().st_size > 1000:
        return
    # Path.mkdir(parents=True, exist_ok=True) still raises WinError 183 here when
    # the directory exists with a mixed separator/casing, so the guard is explicit.
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        pass
    with urllib.request.urlopen(_LABELS_URL, timeout=30) as resp:
        data = resp.read()
    if b"index" not in data.splitlines()[0]:  # the header is `index,mid,display_name`
        raise RuntimeError("PANNs label CSV did not look like the expected file")
    target.write_bytes(data)
    if not target.is_file() or target.stat().st_size <= 1000:
        raise RuntimeError(f"PANNs label CSV did not land at {target}")


def import_panns() -> ModuleType:
    """``import panns_inference`` with the pre-existing-directory fault absorbed."""
    import importlib

    real_mkdir, real_makedirs = os.mkdir, os.makedirs

    def _mkdir(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        try:
            return real_mkdir(path, *args, **kwargs)
        except _EEXIST:
            return None

    def _makedirs(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        try:
            return real_makedirs(path, *args, **kwargs)
        except _EEXIST:
            return None

    _ensure_labels()
    os.mkdir, os.makedirs = _mkdir, _makedirs  # type: ignore[assignment]
    try:
        return importlib.import_module("panns_inference")
    finally:
        os.mkdir, os.makedirs = real_mkdir, real_makedirs  # type: ignore[assignment]
