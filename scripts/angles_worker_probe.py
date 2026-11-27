#!/usr/bin/env python3
"""Wiring arms for the worker-transcribe/* rows of harness/angulos.tsv."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from angles_wiring_probe import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], "worker"))
