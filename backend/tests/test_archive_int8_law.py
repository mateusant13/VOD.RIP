"""The int8 matrix keeps the ranking — law mirrored against the REAL functions.

The pure law lives in `bend_core/LAWS.bend` (LAW FAMILY 11):

    law no_part_of_a_quantised_snapshot_is_optional:
      for matrix: Bool
      for scales: Bool
      {QuantStore.scannable(quant_store(commit(scales, matrix), matrix, scales))
         == commit(scales, matrix) : Bool}

i.e. a snapshot is scored ONLY with both payload halves and its row set, and the
ids file is the commit marker, so an interrupted save leaves a store the reader
refuses instead of one it can score on half a payload.

This file binds that law to production: `_quantise_matrix` (the ONLY writer of
the on-disk bytes), `_save_embed_matrix` (the three-file write order the law's
commit marker describes), `_dequantise_scores` / `_score_int8` (the real
reader) and `_embed_matrix` (the admission decision). A re-implementation here
would stay green while the shipped path rotted, so every arm calls the module's
own functions.

The ORDER half is not a theorem over Nat (Bend's Nat is unary Peano arithmetic;
LAWS.bend's header says why every quantity there is a Bool), so it is bound
here by MEASUREMENT on the real matrix instead:

  * BOUND  — |exact - recovered| <= s_row * |q|_1 / 2 for every row.
  * ORDER  — for every pair further apart than the bound, `cmp` agrees.
  * MEASURED 2026-11-10 on the live archive (§7 of
    `runs/TC-20261110-semantic-coverage.md`): 50 top-10 slots, 49/50 ids
    agreeing, 2 strict inversions, every top-1 keeping the maximum float32
    score, top-10 score error <= 0.07 %.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from pathlib import Path

import numpy as np
import pytest

_TMP = Path(tempfile.mkdtemp(prefix="archive-int8-"))
_DB = _TMP / "archive.db"
sqlite3.connect(str(_DB)).close()
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

from services import archive_db  # noqa: E402  (env must be set first)

_DIM = 384


def _unit_rows(n: int, seed: int = 7) -> np.ndarray:
    """Deterministic unit-norm rows with the corpus' measured shape.

    Real vectors are L2-normalised with a largest component of 0.093-0.204
    (`§7.3`), i.e. a direction spread over 384 dims, not a corner of the
    simplex. Normalising one Gaussian draw reproduces that shape.
    """
    rng = np.random.default_rng(seed)
    x = rng.standard_normal((n, _DIM)).astype(np.float32)
    x /= np.linalg.norm(x, axis=1, keepdims=True)
    return x


def _unit_query(q: str = "cavalo") -> np.ndarray:
    rng = np.random.default_rng(int(hashlib.md5(q.encode()).hexdigest()[:8], 16))
    v = rng.standard_normal(_DIM).astype(np.float32)
    return v / np.linalg.norm(v)


def _add_corpus(n: int) -> list[int]:
    """`n` real transcript rows (the reader resolves its matrix head from them)."""
    ids: list[int] = []
    for i in range(n):
        vid = f"int8-{i}"
        archive_db.upsert_video({
            "platform": "youtube", "video_id": vid, "channel": "gaveta",
            "title": f"title {vid}", "started_at": "2026-07-30T12:00:00Z", "kind": "vod",
        })
        archive_db.insert_transcript(
            "youtube", vid, [{"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0, "text": f"seg {i}"}]
        )
        ids.append(int(archive_db.query("SELECT MAX(id) AS mx FROM transcripts")[0]["mx"]))
    return ids


@pytest.fixture(autouse=True)
def _clean():
    with archive_db.get_conn():
        archive_db.get_conn().execute("DELETE FROM transcripts")
        archive_db.get_conn().execute("DELETE FROM videos")
    archive_db._embed_matrix_cache = None
    for f in Path(_DB).parent.glob(f".{Path(_DB).name}.embeddings.*"):
        f.unlink(missing_ok=True)
    yield
    archive_db._embed_matrix_cache = None


def test_a_positive_scale_keeps_the_score_order() -> None:
    """The bend law, instantiated on the production quantise/dequantise.

    `_quantise_matrix` produces (int8, scale_row); `_dequantise_scores(dots,
    scales)` recovers `dot * scale_row`, which is `<` iff `dot <` — the law's
    arithmetic with `dot` in the position of the Nat. Both the exact dot and the
    recovered score must order every sufficiently-separated pair the same way.
    """
    rows = _unit_rows(256)
    q = _unit_query()
    exact = rows @ q
    stored, scales = archive_db._quantise_matrix(rows)
    dots = stored.astype(np.float32) @ q
    recovered = archive_db._dequantise_scores(dots, scales)

    # BOUND: s_row * |q|_1 / 2, plus the float32 rounding of the multiply.
    bound = scales * np.float32(np.abs(q).sum()) * np.float32(0.5 + 1e-6)
    err = np.abs(recovered - exact)
    assert bool((err <= bound).all()), (
        f"error {float(err.max()):.6g} exceeded the s*|q|1/2 bound {float(bound.max()):.6g}"
    )
    # ORDER: pairs further apart than the two bounds cannot swap.
    gap_bound = scales[:, None] + scales[None, :]
    separable = np.abs(exact[:, None] - exact[None, :]) > (
        gap_bound * np.float32(np.abs(q).sum())
    )
    i, j = np.nonzero(np.triu(separable, k=1))
    assert len(i) > 100, f"the fixture produced only {len(i)} separable pairs"
    exact_order = np.sign(exact[i] - exact[j])
    rec_order = np.sign(recovered[i] - recovered[j])
    bad = int((exact_order != rec_order).sum())
    assert bad == 0, f"{bad}/{len(i)} separable pairs swapped under quantisation"


def test_the_top_row_of_a_query_survives_quantisation() -> None:
    """The acceptance anyone sees: the first result is the same row."""
    rows = _unit_rows(4096, seed=11)
    q = _unit_query("tartaruga")
    exact = rows @ q
    stored, scales = archive_db._quantise_matrix(rows)
    scores = archive_db._matmul_scores(stored, q, scales=scales)
    assert int(np.argmax(exact)) == int(np.argmax(scores)), "the top-1 row changed"
    top = int(np.argmax(exact))
    rel = abs(float(scores[top]) - float(exact[top])) / max(abs(float(exact[top])), 1e-9)
    assert rel <= 0.02, f"top score drifted {rel * 100:.2f} %"


def test_the_writer_persists_int8_and_its_scales() -> None:
    """`_save_embed_matrix` is the only writer; disk must carry int8 + scale."""
    tids = _add_corpus(1)
    head = tids[0]
    rows = _unit_rows(4, seed=3)
    ids = np.arange(1, 5, dtype=np.int64)
    # The reader takes its stamp from MAX(transcript_id) in the embedding
    # table, so the pair must sit at a head that table actually reaches.
    archive_db.set_transcript_embedding(head, rows[0].astype("<f4").tobytes())
    ids_p, mat_p, scale_p = archive_db._embed_matrix_paths(head)
    archive_db._save_embed_matrix(ids, rows, ids_p, mat_p, scale_p)

    assert np.load(mat_p, mmap_mode="r").dtype == np.int8
    assert np.load(mat_p, mmap_mode="r").shape == rows.shape
    scales = np.load(scale_p, mmap_mode="r")
    assert len(scales) == len(ids) and np.asarray(scales).dtype == np.float32
    # The public reader gets the same numbers back, mmap'd.
    ids_loaded, mat_loaded, scales_loaded = archive_db._embed_matrix()
    assert isinstance(mat_loaded, np.memmap) and mat_loaded.dtype == np.int8
    assert list(np.asarray(ids_loaded)) == list(ids)
    assert len(np.asarray(scales_loaded)) == len(ids)


def test_a_float32_pair_is_migrated_resumably_and_the_old_bytes_go() -> None:
    """Bounded, resumable, verified: `partial` -> `migrated`, same ranking.

    The legacy pair is written the way the pre-int8 code wrote it (float32, no
    scale file), then converted two rows per call so the first call stops on its
    declared budget and the second resumes from the marker.
    """
    tids = _add_corpus(10)
    head = max(tids)
    ids = np.asarray(sorted(tids), dtype=np.int64)
    rows = _unit_rows(len(ids), seed=5)
    archive_db.set_transcript_embedding(head, rows[-1].astype("<f4").tobytes())
    ids_p, mat_p, scale_p = archive_db._embed_matrix_paths(head)
    np.save(ids_p, ids)
    np.save(mat_p, rows)  # legacy on-disk form
    q = _unit_query("girafa")
    before = rows @ q
    marker = mat_p.with_name(mat_p.name.replace(".mat.npy", ".migrate.json"))
    legacy_bytes = mat_p.stat().st_size

    assert archive_db.migrate_matrix_to_int8(chunk_rows=2, pause_s=0, max_chunks=2) == "partial"
    assert marker.exists(), "a budget stop must leave the resume marker"
    assert '"next_row": 4' in marker.read_text(encoding="utf-8")
    assert np.load(mat_p, mmap_mode="r").dtype == np.float32, "the source is untouched mid-migration"

    assert archive_db.migrate_matrix_to_int8(chunk_rows=2, pause_s=0) == "migrated"
    assert not marker.exists(), "a completed migration must drop its marker"
    assert np.load(mat_p, mmap_mode="r").dtype == np.int8
    assert np.load(scale_p, mmap_mode="r").shape == (len(ids),)
    # The old float32 bytes are GONE, replaced in place: ~4x smaller.
    assert mat_p.stat().st_size < legacy_bytes / 3.5

    ids_loaded, mat_loaded, scales_loaded = archive_db._embed_matrix()
    after = archive_db._score_int8(mat_loaded, scales_loaded, q)
    assert list(np.asarray(ids_loaded)) == list(ids)
    assert int(np.argmax(before)) == int(np.argmax(np.asarray(after)))
    bound = float(np.load(scale_p).max() * np.float32(np.abs(q).sum()) * 0.5 + 1e-6)
    assert float(np.abs(np.asarray(after) - before).max()) <= bound


def test_a_half_written_snapshot_is_refused_not_scored() -> None:
    """The law's commit marker, on the real reader.

    A crash between the writer's two `os.replace()`s leaves `.mat.npy` on disk
    with no `.scale.npy` and no `.ids.npy`. The reader must REFUSE that pair and
    rebuild from the blob column — scoring the bare int8 bytes would rank on the
    raw integer dots (the NEGATIVE_QUANT mutant), which returns hits in a
    DIFFERENT order rather than an error a caller could notice.
    """
    tids = _add_corpus(1)
    head = tids[0]
    rows = _unit_rows(1, seed=9)
    ids_p, mat_p, scale_p = archive_db._embed_matrix_paths(head)
    stored, _scales = archive_db._quantise_matrix(rows)
    np.save(mat_p, stored)  # the interrupted save: bytes, no scales, no ids
    assert not ids_p.exists() and not scale_p.exists()
    assert archive_db._newest_matrix_pair_at_or_below(head) is None, (
        "a store with no row set must not be offered as a snapshot"
    )
    archive_db.set_transcript_embedding(head, rows[0].astype("<f4").tobytes())

    ids_loaded, mat_loaded, scales_loaded = archive_db._embed_matrix()

    assert list(np.asarray(ids_loaded)) == [head], "the reader did not rebuild"
    assert mat_loaded.dtype == np.int8 and scales_loaded is not None
    # And it wrote a COMPLETE triple, so the next reader takes the fast path.
    assert ids_p.exists() and scale_p.exists()
    assert archive_db._newest_matrix_pair_at_or_below(head) is not None
