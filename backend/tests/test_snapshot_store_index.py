"""`snapshot_store.load_closest` must not parse the whole directory.

The click path asks for the closest height; the old implementation globbed
``{safeid}_*.json`` and ``json.loads``ed EVERY candidate (up to `_MAX_FILES`
= 800) just to answer "closest height". Measured defect: the cost of the
lookup scales with the number of shells on disk, not with the one shell it
serves.

This test pins two facts:

* **Output parity** — for every ``want_height`` the indexed lookup answers
  exactly the same ``(height, snapshot)`` as a brute-force reference copied
  from the pre-index code, including the load-bearing rule that a closer
  height dying (TTL / dead signature / corrupt file) must not hide a live
  shell one rung away.
* **Read-count delta** — the legacy scan reads one file per candidate; the
  indexed lookup reads the index plus the winner.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import time

import pytest

from services.preview import snapshot_store


def _snapshot(**over):
    snap = {
        "session_id": "abc123",
        "cache_dir": "C:/tmp/sess",
        "master_url": "/api/preview/hls/abc123/master.m3u8",
        "entry_url": "https://cdn.example/v.m3u8?expire=9999999999",
        "platform": "YouTube",
        "http_headers": {"User-Agent": "x"},
        "allowed_hosts": {"cdn.example"},
        "kind": "hls",
        "variant_entries": [(480, "https://cdn.example/480.m3u8"),
                            (1080, "https://cdn.example/1080.m3u8")],
        "custom_master": "#EXTM3U",
    }
    snap.update(over)
    return snap


def _use_dir(monkeypatch, path: pathlib.Path) -> None:
    monkeypatch.setattr(snapshot_store, "_dir", lambda: path)


def _legacy_load_closest(vid: str, want_height: int, ttl_sec: float):
    """Verbatim reference: the pre-index body of `load_closest`."""
    import time as _time

    if not vid:
        return None
    try:
        candidates = list(snapshot_store._dir().glob(
            f"{snapshot_store._SAFE_ID.sub('_', vid)}_*.json"))
    except Exception:  # noqa: BLE001
        return None
    want = int(want_height or 0)
    best = None
    for path in candidates:
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            if (_time.time() - float(body.get("saved_at") or 0)) >= ttl_sec:
                path.unlink(missing_ok=True)
                continue
            stored = int(body.get("height") or 0)
            snapshot = body.get("snapshot")
            if not isinstance(snapshot, dict):
                continue
            if snapshot_store.signature_expired(snapshot):
                path.unlink(missing_ok=True)
                continue
        except Exception:  # noqa: BLE001
            continue
        score = (abs(stored - want), 0 if stored <= want else 1)
        if best is None or score < best[0]:
            best = (score, stored, snapshot_store._decode(snapshot))
    if best is None:
        return None
    return best[1], best[2]


# ---------------------------------------------------------------------------
# Building the correctness store: 40 saved shells across heights, duplicates
# at the same height rewritten, one TTL-expired, one whose `expire/` signature
# is in the past, one corrupt `.json`.
# ---------------------------------------------------------------------------

_HEIGHTS = list(range(0, 1440, 36))  # 40 distinct heights


def _build_parity_store(root: pathlib.Path, monkeypatch) -> None:
    _use_dir(monkeypatch, root)
    now = time.time()
    # 40 saves across distinct heights; 720 is later overwritten with a shell
    # whose upstream signature is already dead. The clock is REAL: `save` runs
    # the amortised prune, and a clock in the future would expire every shell.
    for i, h in enumerate(_HEIGHTS):
        snapshot_store.save("vidX", h, _snapshot(
            master_url=f"/api/preview/hls/abc123_{i}/master.m3u8",
            entry_url=f"https://cdn.example/v.m3u8?expire={int(now) + 3600}",
        ))
    # Duplicates at the same height, rewritten: the newest content must win.
    snapshot_store.save("vidX", 360, _snapshot(entry_url="https://cdn.example/rewrite360.m3u8"))
    snapshot_store.save("vidX", 360, _snapshot(entry_url="https://cdn.example/final360.m3u8"))
    # A shell whose `expire/` signature is in the past (28800 = 8h old).
    snapshot_store.save("vidX", 720, _snapshot(
        entry_url=f"https://cdn.example/v.m3u8?expire={int(now) - 28800}"))

    # A TTL-expired shell written by an older process: raw file, old saved_at,
    # NOT in the index. The fallback index build must age it out.
    stale = root / "vidX_1440.json"
    stale.write_text(json.dumps({
        "saved_at": 0, "vid": "vidX", "height": 1440,
        "snapshot": snapshot_store._encode(_snapshot()),
    }), encoding="utf-8")

    # A corrupt shell written by an older process.
    (root / "vidX_1439.json").write_text("{not json", encoding="utf-8")

    # Drop the index so the fallback construction path is exercised too.
    shutil.rmtree(root / "index", ignore_errors=True)


def test_indexed_lookup_matches_the_bruteforce_scan_for_every_height(
        tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    _build_parity_store(source, monkeypatch)

    legacy_dir = tmp_path / "legacy"
    new_dir = tmp_path / "new"
    shutil.copytree(source, legacy_dir)
    shutil.copytree(source, new_dir)

    ttl = 3600
    mismatches = []
    for want in range(0, 1441):
        _use_dir(monkeypatch, legacy_dir)
        expected = _legacy_load_closest("vidX", want, ttl)
        _use_dir(monkeypatch, new_dir)
        got = snapshot_store.load_closest("vidX", want, ttl)
        if expected != got:
            mismatches.append((want, expected[0] if expected else None,
                               got[0] if got else None))
    assert not mismatches, f"{len(mismatches)} height(s) diverge: {mismatches[:10]}"

    # Anchor a couple of exact answers so a both-None collapse cannot pass.
    _use_dir(monkeypatch, new_dir)
    assert snapshot_store.load_closest("vidX", 360, ttl)[0] == 360
    assert snapshot_store.load_closest("vidX", 720, ttl)[0] != 720, (
        "the dead-signature 720 shell must never be served")


# ---------------------------------------------------------------------------
# Read-count delta: legacy reads one file per candidate, index reads 2.
# ---------------------------------------------------------------------------

class _ReadCounter:
    """Bound-method-safe wrapper: `Path.read_text(...)` must still work."""

    def __init__(self, real):
        self.real = real
        self.count = 0
        self.active = False

    def install(self, monkeypatch):
        real, counter = self.real, self

        def counting(path_self, *args, **kwargs):
            if counter.active:
                counter.count += 1
            return real(path_self, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "read_text", counting)


def test_load_closest_reads_index_plus_winner_not_every_candidate(
        tmp_path, monkeypatch):
    _use_dir(monkeypatch, tmp_path)
    now = time.time()
    for h in _HEIGHTS:
        snapshot_store.save("vidX", h, _snapshot(
            entry_url=f"https://cdn.example/v.m3u8?expire={int(now) + 3600}"))
    # One dead-signature rung so the prune arm runs too.
    snapshot_store.save("vidX", 720, _snapshot(
        entry_url=f"https://cdn.example/v.m3u8?expire={int(now) - 3600}"))

    candidates = sorted(tmp_path.glob("vidX_*.json"))
    assert len(candidates) >= 40, f"need 40+ candidates, got {len(candidates)}"

    counter = _ReadCounter(pathlib.Path.read_text)
    counter.install(monkeypatch)

    # Legacy arm: one read per candidate file.
    counter.count, counter.active = 0, True
    _legacy_load_closest("vidX", 240, 3600)
    legacy_reads = counter.count

    # Indexed arm: index + winner only.
    counter.count, counter.active = 0, True
    got = snapshot_store.load_closest("vidX", 240, 3600)
    counter.active = False
    indexed_reads = counter.count

    assert got is not None
    # The legacy arm unlinks the dead rung, so its read count covers all the
    # candidates present when it started: one read per file.
    assert legacy_reads == len(candidates), (
        f"legacy must read every candidate: {legacy_reads} != {len(candidates)}")
    assert indexed_reads <= 3, (
        f"indexed lookup read {indexed_reads} files for {len(candidates)} candidates")
    assert indexed_reads == 2, (
        f"a warm index must read exactly the index plus the winner, got {indexed_reads}")
    assert (tmp_path / "index" / "vidX.json").is_file(), "save must maintain an index"
