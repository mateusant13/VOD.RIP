"""The vector-matrix snapshot: reuse a pair at or below the head, never rebuild.

MEASURED 2026-11-10 on the owner's archive (12.78 GB db, 1.96M embedded
segments, 51 GB of commit charge on a 47.7 GB box):

  * `_embed_matrix()` keyed the cache on `MAX(transcript_id)`, so every vector
    the queue wrote moved the key and the persisted pair never matched. The
    fallback then rebuilt 1.96M blobs from SQL — one 3.01 GB anonymous region,
    `np.frombuffer(b"".join(...))` plus `np.ascontiguousarray` — inside the API
    process, and parked it: `watcher` filed a COMMIT DM against the pid
    (4.47 GB private, 0.24 GB resident).
  * The request path also ran `missing_embedding_segments(2000)` inline, which
    cost 7.3 s before a single embedding, so the 12 s budget was gone and the
    route answered `search_timeout` at 30-49 s.

These arms fail on that code and pass on the current one. The fake embedder
keeps ONNX out of the suite; dims and fixtures follow
`test_archive_semantic.py`.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import tempfile
from pathlib import Path

import numpy as np
import pytest

_TMP = Path(tempfile.mkdtemp(prefix="archive-snapshot-"))
_DB = _TMP / "archive.db"
sqlite3.connect(str(_DB)).close()
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

from services import archive_db  # noqa: E402  (env must be set first)

_DIM = 64


def _dim(token: str) -> int:
    return int(hashlib.md5(token.encode()).hexdigest()[:6], 16) % _DIM


def _fake_vec(texts: list[str], prefix: str) -> np.ndarray:
    out = np.zeros((len(texts), _DIM), dtype=np.float32)
    for i, t in enumerate(texts):
        for tok in re.findall(r"[a-z0-9]+", (prefix + t).lower()):
            out[i, _dim(tok)] += 1.0
    norms = np.linalg.norm(out, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return out / norms


@pytest.fixture(scope="module", autouse=True)
def _scratch_db():
    prev = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)
    yield
    if prev is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    with archive_db.get_conn():
        archive_db.get_conn().execute("DELETE FROM transcripts")
        archive_db.get_conn().execute("DELETE FROM videos")
    archive_db._embed_matrix_cache = None
    import services.archive_embed

    monkeypatch.setattr(services.archive_embed, "embed_texts", lambda t, p: _fake_vec(t, p))
    monkeypatch.setattr(services.archive_embed, "embed_query", lambda q: _fake_vec([q], "query: "))
    monkeypatch.setattr(services.archive_embed, "model_available", lambda: True)
    monkeypatch.setattr(services.archive_embed, "embed_fingerprint", lambda: "fake-model")
    for f in Path(_DB).parent.glob(f".{Path(_DB).name}.embeddings.*.npy"):
        f.unlink(missing_ok=True)
    yield
    archive_db._embed_matrix_cache = None


def _add(video_id: str, text: str) -> int:
    archive_db.upsert_video({
        "platform": "youtube", "video_id": video_id, "channel": "gaveta",
        "title": f"title {video_id}", "started_at": "2026-07-30T12:00:00Z", "kind": "vod",
    })
    archive_db.insert_transcript(
        "youtube", video_id,
        [{"seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0, "text": text}],
    )
    return int(archive_db.query("SELECT MAX(id) AS mx FROM transcripts")[0]["mx"])


def _save_pair(head: int, ids: list[int], vecs: np.ndarray) -> tuple[Path, Path, Path]:
    p_ids, p_mat, p_scale = archive_db._embed_matrix_paths(head)
    order = np.argsort(np.asarray(ids))
    # The REAL writer: int8 + per-row scales. A fixture that hand-rolled the
    # bytes could drift from production quantisation without failing.
    archive_db._save_embed_matrix(
        np.asarray(sorted(ids), dtype=np.int64),
        np.ascontiguousarray(vecs[order].astype(np.float32)),
        p_ids, p_mat, p_scale,
    )
    return p_ids, p_mat, p_scale


def test_picks_the_newest_pair_at_or_below_the_head_and_ignores_a_future_one() -> None:
    older = _save_pair(100, [1, 2], np.eye(2, _DIM, dtype=np.float32))
    newer = _save_pair(300, [1, 2], np.eye(2, _DIM, dtype=np.float32))
    assert archive_db._newest_matrix_pair_at_or_below(200) == older
    assert archive_db._newest_matrix_pair_at_or_below(300) == newer
    assert archive_db._newest_matrix_pair_at_or_below(50) is None
    # The stored matrix is int8 and its scale file is the only way back.
    assert np.load(older[1], mmap_mode="r").dtype == np.int8
    assert np.load(older[2], mmap_mode="r").shape == (2,)


def test_a_grown_corpus_mmaps_the_older_pair_instead_of_rebuilding_it() -> None:
    tid = _add("snap-a", "o gato felino corre")
    archive_db.set_transcript_embedding(
        tid, _fake_vec(["o gato felino corre"], "passage: ")[0].astype("<f4").tobytes()
    )
    _save_pair(tid, [tid], _fake_vec(["o gato felino corre"], "passage: "))
    # A vector the queue wrote AFTER that snapshot: MAX(transcript_id) on
    # transcript_embeddings moves to `late`, the persisted pair stays at
    # `tid`. The old code rebuilt both ids and matrix from SQL here.
    late = _add("snap-b", "um cao latiu")
    archive_db.set_transcript_embedding(
        late, _fake_vec(["um cao latiu"], "passage: ")[0].astype("<f4").tobytes()
    )
    p_ids, p_mat, p_scale = archive_db._embed_matrix_paths(tid)
    before = (p_ids.stat().st_mtime_ns, p_mat.stat().st_mtime_ns, p_scale.stat().st_mtime_ns)

    ids, mat, scales = archive_db._embed_matrix()

    assert isinstance(mat, np.memmap), f"a rebuild materialised the matrix in RAM: {type(mat)}"
    assert mat.dtype == np.int8, "the snapshot must be stored quantised"
    assert list(np.asarray(ids)) == [tid], "the snapshot must keep its own id set"
    assert (p_ids.stat().st_mtime_ns, p_mat.stat().st_mtime_ns, p_scale.stat().st_mtime_ns) == before, "the pair was rewritten"
    assert int(archive_db.query("SELECT COALESCE(MAX(transcript_id),0) AS mx FROM transcript_embeddings")[0]["mx"]) >= late


def test_a_filtered_scope_newer_than_the_snapshot_still_serves() -> None:
    tid = _add("snap-c", "o gato felino corre")
    archive_db.set_transcript_embedding(
        tid, _fake_vec(["o gato felino corre"], "passage: ")[0].astype("<f4").tobytes()
    )
    _save_pair(tid, [tid], _fake_vec(["o gato felino corre"], "passage: "))
    late = _add("snap-d", "o gato felino dorme")
    archive_db.set_transcript_embedding(late, _fake_vec(["o gato felino dorme"], "passage: ")[0].astype("<f4").tobytes())
    status: dict = {}
    archive_db._semantic_search(
        "gato felino", 5, platforms=[], video_id=None, channel="gaveta", kinds=[],
        date_from=None, date_to=None, lang=None, status_out=status,
    )
    # The scope JOINS on "has a vector now" and therefore names `late`, which
    # the snapshot cannot score. That must drop the row, not refuse the query.
    assert status.get("reason") != "matrix_scope_mismatch"


# --- the CACHE KEY is the snapshot, not the moving head (measured 2026-11-16) ---
#
# Keying the matrix cache on MAX(transcript_id) meant every vector the queue wrote
# moved the key, so the next search re-mapped the 15.7 MB ids index and the 754 MB
# int8 matrix: bursts of 55-80 MB read at exactly 4 096 bytes per operation every
# ~4 s against `.archive.db.embeddings.<head>.{ids,mat}.npy` on H: (36 ms/op).


def test_a_new_vector_does_not_move_the_matrix_cache_key() -> None:
    tid = _add("key-a", "o gato felino corre")
    _save_pair(tid, [tid], _fake_vec(["o gato felino corre"], "passage: "))
    late = _add("key-b", "um cao latiu")
    archive_db.set_transcript_embedding(
        late, _fake_vec(["um cao latiu"], "passage: ")[0].astype("<f4").tobytes()
    )
    first = archive_db._embed_matrix_key(tid)
    assert first[1] == "pair"
    assert archive_db._embed_matrix_key(late) == first, (
        "a vector the queue wrote re-keyed the matrix and forces a 754 MB re-map"
    )


def test_a_new_pair_on_disk_does_move_the_matrix_cache_key() -> None:
    """Negative control: a re-saved snapshot gets a new head in its NAME."""
    _save_pair(100, [1, 2], np.eye(2, _DIM, dtype=np.float32))
    before = archive_db._embed_matrix_key(100)
    _save_pair(300, [1, 2], np.eye(2, _DIM, dtype=np.float32))
    assert archive_db._embed_matrix_key(300) != before, "a re-saved snapshot was served from the old cache"


def test_the_key_names_the_pair_the_reader_loads() -> None:
    """One resolver: a key can never name a pair the load does not touch."""
    _save_pair(100, [1, 2], np.eye(2, _DIM, dtype=np.float32))
    resolved = archive_db._matrix_snapshot(400)
    assert resolved == archive_db._embed_matrix_paths(100)
    assert archive_db._embed_matrix_key(400)[2] == tuple(str(p) for p in resolved)


def test_without_a_pair_the_live_head_is_the_key() -> None:
    """The rebuild path reads the blob column, so there the head IS the identity."""
    assert archive_db._embed_matrix_key(100)[1] == "rows"
    assert archive_db._embed_matrix_key(100) != archive_db._embed_matrix_key(101)
