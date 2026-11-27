"""Free-space floor for the byte-budgeted preview caches (audit PS18).

Measured 2026-11-05 in this tree: the prefetch root held 916 077 792 B
(873.6 MiB of its 1 200 MiB ``PREFETCH_MAX_BYTES``) — 70 % of the budget — and
the prog_head tier 202 925 423 B of its 256 MiB cap, both on H: (517.0 GiB
total / 80.8 GiB free = 84.40 % used), while C: — the app-data and temp volume —
sat at 285.4 GiB / 14.3 GiB free = 95.00 % used. A flat byte budget cannot see
the volume, so a budget-compliant cache can still be the throughput that fills
the user's disk. Below ``disk_hygiene.CACHE_MIN_FREE_BYTES`` the caches must
refuse to GROW and shrink by the deficit through their existing eviction rule.

The volume probe is ``disk_hygiene.free_space`` (``disk_detect``'s, the one the
Settings > Storage rows use); every test here pins it, so nothing touches a real
disk.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

os.environ["VODRIP_ARCHIVE_DB"] = str(
    Path(tempfile.mkdtemp(prefix="vodrip-cache-floor-")) / "archive.db")
os.environ["VODRIP_APP_DATA"] = str(Path(tempfile.mkdtemp(prefix="vodrip-cache-floor-app-")))
os.environ["VODRIP_DATA_DIR"] = str(Path(tempfile.mkdtemp(prefix="vodrip-cache-floor-data-")))
os.environ["VODRIP_CACHE_DIR"] = str(Path(tempfile.mkdtemp(prefix="vodrip-cache-floor-cache-")))

import pytest  # noqa: E402

from services import disk_hygiene  # noqa: E402
from services import prefetch_cache as pc  # noqa: E402
from services.preview import prog_head  # noqa: E402

_GIB = 1024 ** 3
_NEARLY_FULL_FREE = int(1.9 * _GIB)  # 100 MiB short of the 2 GiB floor


@pytest.fixture
def floor_on(monkeypatch):
    """A volume 100 MiB short of CACHE_MIN_FREE_BYTES, whatever the real disk
    says. Patched on ``disk_hygiene`` — the module ``cache_free_deficit``
    resolves the probe from, so both caches see the same fake volume."""
    assert disk_hygiene.CACHE_MIN_FREE_BYTES == 2 * _GIB
    monkeypatch.setattr(disk_hygiene, "free_space", lambda path: _NEARLY_FULL_FREE)


def _plant(platform: str, video_id: str, size: int, *, last_hit: float | None = None,
           fetched_ago: float = 3600.0) -> Path:
    d = pc._video_dir(platform, video_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "seg_test.bin").write_bytes(b"x" * size)
    man = {"fetched_at": time.time() - fetched_ago}
    if last_hit is not None:
        man["last_hit"] = last_hit
    (d / "manifest.json").write_text(json.dumps(man))
    return d


def test_prefetch_pass_refuses_to_grow_below_floor(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(disk_hygiene, "free_space", lambda path: _NEARLY_FULL_FREE)
    monkeypatch.setattr(pc, "_platform_enabled", lambda channel, platform: platform == "twitch")
    monkeypatch.setattr(
        pc, "_recent_video_rows", lambda platform, channel: [{"video_id": "1111111"}]
    )
    monkeypatch.setattr(pc, "_video_due", lambda platform, video_id: True)
    fetched: list[str] = []
    monkeypatch.setattr(
        pc, "_prefetch_video", lambda p, v, c: fetched.append(v) or True
    )
    caplog.set_level(logging.WARNING, logger=pc.__name__)

    stats = pc.run_prefetch_pass([{"id": "c1", "twitchSlug": "xqc"}])

    assert stats["refused_low_disk"] == 1
    assert stats["attempted"] == 0 and fetched == [], "must not fetch below the floor"
    assert "refusing to grow the cache" in caplog.text, caplog.text
    assert "floor 2.0GB" in caplog.text, caplog.text


def test_floor_eviction_keeps_the_player_held_video(tmp_path, monkeypatch, caplog, floor_on):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    held = _plant("twitch", "held", 2 * 1024 * 1024, last_hit=time.time())
    cold = _plant("twitch", "cold", 2 * 1024 * 1024)
    # Flat budget of 4 MiB is NOT exceeded (4.2 MB of payload would be, so keep
    # the eviction purely the floor's): the deficit alone must shrink it to 0.
    monkeypatch.setattr(pc, "PREFETCH_MAX_BYTES", 8 * 1024 * 1024)
    caplog.set_level(logging.WARNING, logger=pc.__name__)

    totals, _ = pc._enforce_budget()

    assert held.is_dir() and (held / "seg_test.bin").is_file(), "player-held video deleted"
    assert not cold.exists(), "cold video survived a floor-triggered eviction"
    assert "floor 2.0GB" in caplog.text and "shrinking the cache budget" in caplog.text

    # Idempotent: a second sweep finds nothing new to delete and keeps its answer.
    caplog.clear()
    assert pc._enforce_budget()[0] == totals
    assert held.is_dir()


def test_held_video_is_kept_even_when_flat_budget_is_exceeded(tmp_path, monkeypatch, floor_on):
    """The same predicate on the ordinary over-budget path: rank puts a demanded
    video last, and last now means kept."""
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(disk_hygiene, "free_space", lambda path: 50 * _GIB)  # floor fine
    held = _plant("twitch", "held", 2 * 1024 * 1024, last_hit=time.time())
    cold = _plant("twitch", "cold", 2 * 1024 * 1024)
    monkeypatch.setattr(pc, "PREFETCH_MAX_BYTES", 3 * 1024 * 1024)

    pc._enforce_budget()

    assert not cold.exists()
    assert held.is_dir()


def _fake_deps() -> "prog_head.ProgHeadDeps":
    return prog_head.ProgHeadDeps(
        # Keyword-compatible with the real `resolve_stream_info`: `_head_tier`
        # passes `force_fresh=` (the refresher's refresh clock), and a fake that
        # cannot take it turns every call into a TypeError swallowed as False.
        resolve_stream_info=lambda url, prefer_height, **kw: (
            url, {}, "YouTube", [], "progressive",
            {"formats": [{"height": 360, "url": "https://cdn.invalid/x"}]},
        ),
        progressive_variants=lambda info: [{"height": 360, "url": "https://cdn.invalid/x"}],
        pick_variant_by_height=lambda variants, height: variants[0][1],
        merge_cookies=lambda headers, url: {},
        total_from_content_range=lambda value: None,
        open_upstream=lambda *args, **kwargs: None,
        active_height=lambda session: 360,
    )


def test_warm_tier_shrinks_budget_and_refuses_below_floor(tmp_path, monkeypatch, caplog, floor_on):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path))
    heads = tmp_path / "kd_preview" / "prog_head"
    heads.mkdir(parents=True)
    old = heads / "old_360.bin"
    old.write_bytes(b"o" * (1536 * 1024))  # 1.5 MiB: UNDER the flat 2 MiB cap
    (heads / "old_360.json").write_text("{}")
    past_grace = time.time() - (prog_head._PROG_HEAD_MIN_EVICT_AGE_SEC + 60)
    os.utime(old, (past_grace, past_grace))
    fresh = heads / "fresh_360.bin"
    fresh.write_bytes(b"f" * (512 * 1024))
    monkeypatch.setattr(prog_head, "_prog_head_dir", lambda: heads)
    monkeypatch.setattr(prog_head, "_PROG_HEAD_MAX_BYTES", 2 * 1024 * 1024)
    caplog.set_level(logging.WARNING)

    prog_head._prog_head_enforce_budget()

    assert not old.exists(), "flat budget alone would have kept this head"
    assert fresh.exists(), "a head inside the grace window was deleted"
    assert "floor 2.0GB" in caplog.text and "shrinking the warm budget" in caplog.text

    caplog.clear()
    wrote = prog_head._youtube_prog_head_warm(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ", 360, _fake_deps()
    )

    assert wrote is False
    assert "refusing to grow the cache" in caplog.text, caplog.text
    assert not (heads / "dQw4w9WgXcQ_360.bin").exists()
    assert not (heads / "dQw4w9WgXcQ_360.part").exists()
