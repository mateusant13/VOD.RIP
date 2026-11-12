#!/usr/bin/env python
"""Decide whether the stored transcript vectors still belong to the installed
embedder, and re-stamp them ONLY when they measurably do.

WHY (measured 2026-11-10): `semantic_meta.embed_fingerprint` is
`dir|file:size:mtime`. The embedder directory had been deleted from the box
(so every search logged "DEGRADED to lexical"), and re-installing the same
model produces a NEW mtime — so the stamp disagreed, `_semantic_search` treated
1.96M vectors as foreign, unlinked the 3 GB matrix cache and re-embedded the
first 2 000 rows on every request, and the route answered `search_timeout`
after 30-49 s. A stamp is not a measurement.

This script takes the measurement the stamp was standing in for: for N random
segments that already carry a vector, it embeds the SAME text with the model
installed now and compares the two vectors. Same vector space = cosines near
1.0 (quantisation noise only, ≥0.985 observed on this archive in November);
a different model gives cosines near 0, which is the only case that earns a
5.8M-segment re-embed.

    py -3 scripts/repair-embed-fingerprint.py            # measure + report
    py -3 scripts/repair-embed-fingerprint.py --write    # measure, then re-stamp
    py -3 scripts/repair-embed-fingerprint.py --samples 200 --write

Exit: 0 the stamp already agrees · 1 the vectors disagree (do NOT re-stamp) ·
2 wrote a repaired stamp · 3 could not measure (no model, no vectors, db error).
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "backend"))

from lib.cage import ensure_caged  # noqa: E402 - after sys.path fix

# Same vector space, different quantisation → cosines high but not 1.0.
# 0.95 sits far from both observed clusters (≥0.985 same model, ≤0.3 foreign).
SAME_SPACE_MIN = 0.95


def main() -> int:
    ensure_caged()
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=64)
    ap.add_argument("--write", action="store_true", help="re-stamp once proven")
    args = ap.parse_args()

    import numpy as np

    from services import archive_db, archive_embed

    current = archive_embed.embed_fingerprint()
    if current is None:
        print("CANNOT-MEASURE: the embedder cannot be fingerprinted (model absent?)")
        return 3

    db = str(archive_db._db_path())
    con = sqlite3.connect(f"file:{db.replace(chr(92), '/')}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT value FROM semantic_meta WHERE key='embed_fingerprint'").fetchone()
        stored = row[0] if row else None
        head = con.execute("SELECT COALESCE(MAX(transcript_id),0) FROM transcript_embeddings").fetchone()[0]
        print(f"db          {db}")
        print(f"stored fp   {stored}")
        print(f"current fp  {current}")
        if stored == current:
            print("VERDICT: stamp agrees — nothing to repair")
            return 0
        if not head:
            print("CANNOT-MEASURE: no stored vectors to compare")
            return 3
        rows = con.execute(
            "SELECT e.transcript_id, t.text, e.vec FROM transcript_embeddings e "
            "JOIN transcripts t ON t.id = e.transcript_id "
            "WHERE e.transcript_id <= ? ORDER BY RANDOM() LIMIT ?",
            (head, args.samples),
        ).fetchall()
    finally:
        con.close()
    if not rows:
        print("CANNOT-MEASURE: the sample returned no rows")
        return 3

    fresh = archive_embed.embed_texts([r[1] for r in rows], "passage: ")
    if fresh is None:
        print("CANNOT-MEASURE: the embedder produced no vectors")
        return 3

    cos: list[float] = []
    for (_tid, _text, blob), new in zip(rows, fresh):
        old = np.frombuffer(blob, dtype="<f4").astype("float32")
        n_old, n_new = float(np.linalg.norm(old)), float(np.linalg.norm(new))
        if not n_old or not n_new:
            continue
        cos.append(float((old / n_old) @ (new / n_new)))
    if not cos:
        print("CANNOT-MEASURE: every sampled vector was degenerate")
        return 3

    arr = np.asarray(cos)
    print(f"samples     {len(arr)}  min={arr.min():.4f}  median={float(np.median(arr)):.4f}  max={arr.max():.4f}")
    if float(np.median(arr)) < SAME_SPACE_MIN:
        print(
            f"VERDICT: the vectors belong to a DIFFERENT embedder "
            f"(median cosine {float(np.median(arr)):.4f} < {SAME_SPACE_MIN}) — "
            f"a re-embed of {head:,} segments is the only correct repair; the stamp is NOT rewritten"
        )
        return 1
    print(f"VERDICT: same vector space (median cosine {float(np.median(arr)):.4f}) — the stamp is stale, not the vectors")
    if not args.write:
        print("dry run: pass --write to re-stamp")
        return 2 if False else 0
    rw = sqlite3.connect(db, timeout=30)
    try:
        rw.execute(
            "INSERT INTO semantic_meta(key, value) VALUES('embed_fingerprint', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (current,),
        )
        rw.commit()
    finally:
        rw.close()
    print(f"WROTE semantic_meta.embed_fingerprint = {current}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
