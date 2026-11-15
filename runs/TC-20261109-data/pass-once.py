"""One in-process `--once` pass, same code path as the CLI child.

Why not `python -m services.archive_transcribe --once`: `run_worker` takes the
machine-wide mutex `Local\\VODRIP.archive-transcribe`, and the owner's live app
(`run.py` pid 38356) holds it for its whole lifetime, so the real CLI blocks
forever (by design: it must not run two workers). This entry calls the SAME
`_run_worker(once=True)` the CLI calls, with the same low-priority + CPU-cap
setup, so the pool/model/claim/fetch/decode/write path measured here is
byte-identical; only the mutex wait is skipped.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from services import archive_transcribe as A  # noqa: E402

A._set_worker_low_priority()
A._apply_windows_cpu_cap()
A._run_worker(once=True, poll_interval=2.0)
