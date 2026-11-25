"""The titles fold map survives a cold process instead of being rebuilt.

The build is 8 466 ms for the 43 623-row archive on a quiet box, and every
fresh process used to pay it again on its first search. This binds the real
reader/writer to three observable properties on a scratch archive:

  * a sidecar written by one "process" (in-memory cache cleared) is LOADED,
    byte-identical to the in-memory build;
  * two callers racing with no sidecar produce ONE build, not two (the boot
    prewarm that was reverted built twice and made the first search 47 s);
  * a stale stamp / corrupt sidecar falls back to a build and the family
    stays bounded to the current stamp.
"""
from __future__ import annotations

import threading

import pytest

from services import archive_db


@pytest.fixture()
def scratch_archive(tmp_path, monkeypatch):
    db_path = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db_path))
    archive_db.close_connections()
    archive_db._titles_fold_cache.clear()
    for sidecar in archive_db._titles_fold_sidecars():
        sidecar.unlink(missing_ok=True)
    for i in range(4):
        archive_db.upsert_video({
            "platform": "kick", "video_id": f"fold-{i}", "channel": "gaveta",
            "title": f"Título com Acentuação {i}",
            "original_title": f"original {i}",
            "started_at": "2026-07-30T12:00:00Z", "kind": "vod",
        })
    yield db_path
    archive_db.close_connections()


def _cold() -> None:
    """Drop the in-memory cache the way a fresh process would."""
    archive_db._titles_fold_cache.clear()


def test_sidecar_load_matches_in_memory_build(scratch_archive):
    built, built_len = archive_db._titles_fold_map()
    first = archive_db._titles_fold_stats_snapshot()
    assert first["last_source"] == "build"
    sidecars = archive_db._titles_fold_sidecars()
    assert len(sidecars) == 1, sidecars
    assert sidecars[0].stat().st_size > 0

    _cold()
    loaded, loaded_len = archive_db._titles_fold_map()
    second = archive_db._titles_fold_stats_snapshot()
    assert second["last_source"] == "load", second
    assert second["loads"] == first["loads"] + 1
    assert loaded == built
    assert loaded_len == built_len
    assert str(sidecars[0]) == second["last_sidecar"]


def test_two_threads_start_only_one_build(scratch_archive):
    for sidecar in archive_db._titles_fold_sidecars():
        sidecar.unlink(missing_ok=True)
    _cold()
    before = archive_db._titles_fold_stats_snapshot()["builds"]
    barrier = threading.Barrier(2)
    results: list[tuple] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            results.append(archive_db._titles_fold_map())
        except BaseException as exc:  # surface thread failures to the assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive(), "a fold caller never returned"

    assert not errors, errors
    after = archive_db._titles_fold_stats_snapshot()["builds"]
    assert after == before + 1, f"{after - before} builds for two callers"
    assert results[0][0] is results[1][0], "callers must reuse the winner's map"
    assert results[0][1] is results[1][1], "callers must reuse the winner's buckets"


def test_corrupt_sidecar_and_superseded_stamp_rebuild(tmp_path, monkeypatch):
    db_path = tmp_path / "archive.db"
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(db_path))
    archive_db.close_connections()
    archive_db._titles_fold_cache.clear()
    for sidecar in archive_db._titles_fold_sidecars():
        sidecar.unlink(missing_ok=True)
    archive_db.upsert_video({
        "platform": "kick", "video_id": "one", "channel": "gaveta",
        "title": "Lubu felino", "started_at": "2026-07-30T12:00:00Z", "kind": "vod",
    })
    good, good_len = archive_db._titles_fold_map()
    sidecar = archive_db._titles_fold_sidecars()[0]
    sidecar.write_bytes(b"not a numpy array")

    _cold()
    rebuilt, rebuilt_len = archive_db._titles_fold_map()
    assert archive_db._titles_fold_stats_snapshot()["last_source"] == "build"
    assert rebuilt == good and rebuilt_len == good_len

    # A videos write bumps the generation; the old stamp must be deleted.
    archive_db.upsert_video({
        "platform": "kick", "video_id": "two", "channel": "gaveta",
        "title": "Outro título", "started_at": "2026-07-30T13:00:00Z", "kind": "vod",
    })
    archive_db._titles_fold_map()
    living = archive_db._titles_fold_sidecars()
    assert len(living) == 1, f"superseded sidecars accumulated: {living}"
    assert living[0] != sidecar
