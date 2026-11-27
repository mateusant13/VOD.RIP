"""CLI entry point used by harness/angulos.tsv rows.

    py -3 backend/tests/angle_run.py A3          # real surface -> ANGLE-A3-OK
    py -3 backend/tests/angle_run.py A3 break    # broken leaf -> ANGLE-A3-BROKEN
"""
from __future__ import annotations

import sys

from angles_channel_probe import run

if __name__ == "__main__":
    print(run(sys.argv[1], len(sys.argv) > 2))
