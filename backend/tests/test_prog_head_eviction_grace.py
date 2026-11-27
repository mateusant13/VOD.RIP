"""Self-check: budget enforcement skips files newer than grace window.

Proves the click\u2192purge race fix: a file written <_PROG_HEAD_MIN_EVICT_AGE_SEC
ago survives purge even when over the byte budget.

Run from anywhere: `python backend/tests/test_prog_head_eviction_grace.py`
"""
import os
import sys
import tempfile
import time

_backend_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
if _backend_root not in sys.path:
    sys.path.insert(0, _backend_root)

import services.preview.prog_head as _prog_head
from services.preview_service import _PROG_HEAD_MIN_EVICT_AGE_SEC

# Spec: grace MUST exceed typical click-to-play latency so a user clicking
# during a wave-completion purge always reaches the cache.
_GRACE_FLOOR_SEC = 5


def test_prog_head_eviction_grace_keeps_fresh_files():
    """A click during a purge must reach a file written inside the grace window."""
    assert _PROG_HEAD_MIN_EVICT_AGE_SEC > _GRACE_FLOOR_SEC, (
        f"grace {_PROG_HEAD_MIN_EVICT_AGE_SEC}s too short — click-to-play latency "
        f"(~{_GRACE_FLOOR_SEC}s) would race"
    )

    # Pin the routed preview/cache root to a scratch dir so the sandbox never
    # touches the real cache drive (works standalone and under pytest).
    os.environ.setdefault("VODRIP_CACHE_DIR", tempfile.mkdtemp(prefix="prog-head-grace-"))
    sandbox = _prog_head._prog_head_dir() / "_eviction_grace_test"
    sandbox.mkdir(parents=True, exist_ok=True)
    try:
        # Two files: fresh (1MB, mtime=now) and old (3MB, mtime far past).
        fresh_bin = sandbox / "fresh.bin"
        fresh_meta = fresh_bin.with_suffix(".json")
        fresh_bin.write_bytes(b"\x00" * (1 * 1024 * 1024))
        fresh_meta.write_text("{}", encoding="utf-8")

        old_bin = sandbox / "old.bin"
        old_meta = old_bin.with_suffix(".json")
        old_bin.write_bytes(b"\x00" * (3 * 1024 * 1024))
        old_meta.write_text("{}", encoding="utf-8")
        old_mtime = time.time() - (_PROG_HEAD_MIN_EVICT_AGE_SEC + 60)
        os.utime(old_bin, (old_mtime, old_mtime))
        os.utime(old_meta, (old_mtime, old_mtime))

        # Redirect real production function to sandbox with tightened cap.
        original_dir = _prog_head._prog_head_dir
        original_max = _prog_head._PROG_HEAD_MAX_BYTES
        _prog_head._prog_head_dir = lambda: sandbox
        _prog_head._PROG_HEAD_MAX_BYTES = 1024 * 1024
        try:
            _prog_head._prog_head_enforce_budget()
        finally:
            _prog_head._prog_head_dir = original_dir
            _prog_head._PROG_HEAD_MAX_BYTES = original_max

        assert fresh_bin.exists(), (
            f"fresh.bin was purged (within grace {_PROG_HEAD_MIN_EVICT_AGE_SEC}s)"
        )
        assert not old_bin.exists(), (
            "old.bin survived (past grace and over the byte budget)"
        )
    finally:
        for p in sandbox.glob("*"):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            sandbox.rmdir()
        except OSError:
            pass


if __name__ == "__main__":
    test_prog_head_eviction_grace_keeps_fresh_files()
    print("✅ prog head eviction grace self-check passed")
