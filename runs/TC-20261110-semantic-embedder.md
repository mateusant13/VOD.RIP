# Semantic search: the embedder, the snapshot, and the 3 GB that was never needed

Measured 2026-11-10 on this box (20 cores, 47.7 GB RAM, 51.2 GB commit limit),
archive `H:\VOD.RIP-data\archive.db` 12.78 GB, 5 875 032 transcripts,
1 963 817 stored vectors (33.4 %).

## 1. The embedder was absent, so "semantic" was a different product

`G:\VOD.RIP-models\embed-models\e5-small-int8\` did not exist. The API logged the
degradation on every boot:

```
semantic search DEGRADED to lexical: embedder e5-small-int8 could not load
(NoSuchFile: Load model from G:\VOD.RIP-models\embed-models\e5-small-int8\model.onnx
failed: File doesn't exist)
```

Installed `Xenova/multilingual-e5-small` `onnx/model_quantized.onnx`
(118 308 185 B) + `tokenizer.json` (17 082 730 B), which is the export the
module's own contract describes (mean-pooled `last_hidden_state`, BERT-style
`input_ids`/`attention_mask`). Loaded in a bare process:

```
shape (2, 384)   cos("gato no telhado", "um felino em cima da casa") = 0.9067
```

`model_available: true` without a restart — `_load()` is not pinned on failure.

## 2. The stored vectors were already in that space, so nothing had to be re-embedded

`semantic_meta.embed_fingerprint` is `dir|file:size:mtime`. The old install is
gone, so the stamp could never agree again, and the pass treated 1.96M vectors
as foreign. The stamp was standing in for a measurement; took it:

|ids sampled (≤ head 2 113 135, written 2026-08-17)|cosine vs the installed model|
|---|---|
|10 random segments|0.9854 … 0.9980|
|newest rows below the head (2 113 132-135)|0.9854 … 0.9921|

Same vector space (quantisation noise only). `scripts/repair-embed-fingerprint.py`
samples, prints the distribution, and re-stamps only when the median is ≥ 0.95;
below that it refuses and says a re-embed is the only correct repair.

## 3. The 3 GB: a matrix "cache" that rebuilt the corpus per query

`_embed_matrix()` keyed on `MAX(transcript_id)`. The embed queue writes vectors
continuously, so the key moved, `_embed_matrix_paths(mx)` never existed, and the
fallback ran:

```python
mat = np.frombuffer(b"".join(r["vec"] for r in rows), dtype="<f4").reshape(len(rows), -1)
mat = np.ascontiguousarray(mat[order])
```

1 964 585 × 384 float32 = **3 013 351 040 B** — exactly the one anonymous region
Windows reported in the API process:

```
private committed regions >= 16 MB: 25 total 3.89 GB
    3016.8 MB prot=0x4     <- the .mat.npy-sized anonymous copy
```

Process state at the DM: **4.81 GB private, 0.24 GB resident** (committed, never
touched), `watcher` commit charge 68 %.

A pair whose head is at or below the current max is a valid snapshot. Fix:
`_newest_matrix_pair_at_or_below(mx)` picks the newest one; ids above its head
are simply scored-out by the scope intersect. After dev-all's reload:

```
api pid 56356   private 1.25 GB   rss 0.63 GB   (was 59316: 4.81 GB / 0.24 GB)
```

## 4. The request path embedded 2 000 segments per query

Phases, measured in-process before the fix:

|phase|time|
|---|---|
|`MAX(transcript_id)` on transcript_embeddings|1.11 s|
|`missing_embedding_segments(128)`|7.30 s|
|`_embed_matrix()`|0.12 s|
|`embed_query` (model already loaded)|1.18 s|
|whole pass|15-35 s → `time_budget_exceeded`|

An interactive query is a read. The inline backfill is gone; the paced
background loop owns embedding. A model stamp that genuinely disagrees now
refuses in one statement (`model_changed_reembed_required`) instead of deleting
the 3 GB cache and re-embedding the same 2 000 rows on every query.

## 5. Result

|surface|before|after|
|---|---|---|
|`GET /api/archive/search?mode=semantic`|503 `time_budget_exceeded`, 15.8-49.3 s|**200, served, real concept hits**|
|cold query|never served|5.85 s (3 GB page-in)|
|warm query|never served|**1.87-1.96 s live**, 0.45-0.59 s in-process|
|quality probe "gato no telhado"|—|`0.886 "cima. Ele gosta de ficar no telhado."`|

Coverage is 33.4 % and climbs at the paced backfill's rate (~20k segments per
boot); semantic results above 33.4 % coverage are honest now instead of a score
of 1.5 on every hit.

## 6. Test arms

`backend/tests/test_archive_semantic_snapshot.py` — 3 arms. On the pre-fix
module (`git stash push backend/services/archive_db.py`): **2 failed**
(`ndarray` rebuild of the matrix; filtered scope degrading on a newer id),
1 passed (the helper did not exist to fail). After: **3 passed**.

Commits: `a535bf9b` (this fix), `254f17d1` (chat backfill ceiling, same session).
