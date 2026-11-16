"""The corpus-matrix cache identity must not move with the embed queue (2026-11-16).

Measured stutter: `_embed_matrix()` keyed its cache on `MAX(transcript_id)`, and the embed queue inserts
a vector every few seconds, so each insert invalidated the cache and the next search re-mapped the
15.7 MB ids index and the 754 MB int8 matrix — bursts of 55-80 MB read at exactly 4 096 bytes per
operation against the H: volume (36 ms/op).

The identity is the SNAPSHOT ON DISK, and the head is in its file name, so these arms pin: a new vector
does NOT invalidate; a NEW pair on disk DOES; the rebuild path still keys on the head. The files are
real (a tmp dir the resolver globs), so the arms exercise the production resolver, not a stub.
"""
import services.archive_db as archive_db
from services import archive_embed


def _pair(tmp_path, head: int):
    for kind, blob in (("ids", b"i" * 64), ("mat", b"m" * 64), ("scale", b"s" * 8)):
        (tmp_path / f".archive.db.embeddings.{head}.{kind}.npy").write_bytes(blob)


def _install(monkeypatch, tmp_path):
    monkeypatch.setattr(archive_db, "_db_path", lambda: str(tmp_path / "archive.db"))
    monkeypatch.setattr(archive_embed, "embed_fingerprint", lambda: "fp-test")


def test_a_new_vector_does_not_invalidate_a_valid_snapshot(monkeypatch, tmp_path):
    """The defect: mx moving with the queue's own inserts must not change the key."""
    _install(monkeypatch, tmp_path)
    _pair(tmp_path, 100)
    first = archive_db._embed_matrix_key(100)
    later = archive_db._embed_matrix_key(101)
    assert first == later, "a new transcript row re-keyed the matrix and forces a 754 MB re-map"
    assert first[1] == "pair"


def test_a_new_pair_on_disk_does_invalidate_the_cache(monkeypatch, tmp_path):
    """Negative control: a re-saved snapshot gets a new head in its name and must be seen."""
    _install(monkeypatch, tmp_path)
    _pair(tmp_path, 100)
    before = archive_db._embed_matrix_key(100)
    _pair(tmp_path, 140)
    after = archive_db._embed_matrix_key(140)
    assert before != after, "a re-saved snapshot was served from the old cache"


def test_the_key_names_the_pair_the_reader_loads(monkeypatch, tmp_path):
    """One resolver: the key cannot name a pair the load never touches."""
    _install(monkeypatch, tmp_path)
    _pair(tmp_path, 100)
    resolved = archive_db._matrix_snapshot(140)
    assert resolved is not None
    assert archive_db._embed_matrix_key(140)[2] == tuple(str(p) for p in resolved)


def test_without_a_pair_the_live_head_is_the_identity(monkeypatch, tmp_path):
    """The rebuild path reads the blob column, so there the head really is the key."""
    _install(monkeypatch, tmp_path)
    assert archive_db._embed_matrix_key(100) != archive_db._embed_matrix_key(101)
    assert archive_db._embed_matrix_key(100)[1] == "rows"
