Report text accumulated while the box is reserved for the owner's measurement. No process was started after the pause order.

## 8. What is left, stated precisely (for whoever resumes)

The only missing number is the *quality* half of the comparison. Everything else
(corpus, labels, labels-support, incumbent vectors, baseline, precision control,
cost of both towers) is done and cached at
`C:/Users/Administrador/AppData/Local/Temp/eg2eval`:

- `corpus_60k.json` — the 60k real segments (deterministic sample).
- `slices/e5_*.npy` — **all 15 slices, 60,000 docs, 384d**, produced with the
  production math (int8 ONNX, `query: `/`passage: `, mean-pool + L2).
- `slices/probe_int8gpu.npy`, `probe_fp32gpu.npy` — 2,000 and 1,000 EG2 docs (768d),
  valid vectors (they ran on the CPU EP after the CUDA provider failed to load).
- `bench_eg2.py`, `embed_slice.py`, `embed_gpu.py`, `queries.py`, `score.py`
  — the harness (library, per-process slice embedder, query/latency side, scorer).

To finish, in a quiet box and through the low-priority runner only:

```
py -3 tools/lowprio.py --cores 2 -- "C:/Program Files/Python311/python.exe" \
    "C:/Users/Administrador/AppData/Local/Temp/eg2eval/embed_gpu.py" int8 <start> <end> \
    "C:/Users/Administrador/AppData/Local/Temp/eg2eval/slices/eg2_<start>.npy"
```

…for `start` in 0,4000,…,56000 (15 runs, ~11 min each at the measured 6 docs/s
throttled), then `queries.py int8` and `score.py`. If the throttled budget is
still too long, drop the sample to the first 20,000 docs (5 EG2 runs, e5 slices
0–16000 already cover it) and re-run `score.py` on that prefix — the directive's
own rule ("lower the sample instead of raising CPU"). The labels' support then
scales by ⅓; en-study (23 → ~8) and pt-laugh (56 → ~19) get thin, so report the
support column with the result rather than pretending it is unchanged.

## 9. Verdict — no ship (not a quality verdict)

**Nothing was implemented, committed or pushed. `git status` still shows only the
parent lane's pre-existing edits; this lane touched zero files outside
`state/research/embeddinggemma2-eval-20261030.md`.**

The adoption gate in §3 requires a **measured** ≥ +0.03 absolute improvement in
nDCG@10 *and* recall@10 on this archive's own data. That measurement does not
exist, so the gate is **not met** — and the contract for this ticket says an
unmet gate means no shipping, with the surface named for a later attempt.

What *is* established, and stands on its own:

1. **Exactly one surface can benefit**: the semantic pass at
   `backend/services/archive_db.py:6751` / `backend/services/archive_embed.py`.
   The other twelve retrieval surfaces never touch an embedding model, so
   "adopt it for search" would be a one-file change or nothing at all.
2. **The incumbent's lexical half is not the thing under test**: FTS5 BM25 scores
   nDCG@10 0.019 / recall@10 0.015 on this query set, so the query set measures the
   concept pass, which is exactly where an embedder swap would have to win.
3. **The text tower is the right (and only sane) artifact for this app** — measured
   271.0M params / 0.54 GB VRAM / 1.5 s cold, against 744.4M / 1.50 GB / 3.6 s for
   the multimodal bundle, with vision/audio weights never downloaded.
4. **Cost risk is real and measured**: throttled to the owner's 2-core budget,
   EG2 text int8 runs at **6.0 docs/s** (4.1 s per 32-doc batch) and fp32 at
   5.2 docs/s, versus **100.7 docs/s** for e5-small int8 on the same corpus. At
   that rate the one-time re-embed of the archive's **1.96M** already-embedded
   segments is ≈ 90 h — far outside the ≤ 3 h gate — and that is *before* the
   precision trade (int8 on the CPU EP) is even considered.
5. **The fast path is blocked by the environment, not by the model**: onnxruntime
   1.30's CUDA provider cannot load here (`cublasLt64_13.dll` missing; it wants
   CUDA 13, the box ships cu128), and torch-GPU needs `transformers >= 5.21`
   while the shared interpreter has 5.15.0 and `qwen-asr` pins `==4.57.6`.
   Torch bf16 on the GPU measured **177.6 docs/s** (0.54 GB VRAM), i.e. ~3 h for
   1.96M segments — still at the gate's edge — but that path needs an environment
   decision the owner has not made.

So the honest one-line verdict: **not adopted — no evidence of a quality win on
this archive, and the measured cost of the text tower is 2 orders of magnitude
above the incumbent on the CPU path this app ships.** If the owner later wants a
second look, the order of experiments is: (a) measure the quality half on a quiet
box with the CPU EP and a reduced sample (as in §8); (b) only if quality clears
+0.03, price the GPU path by resolving the ORT/CUDA-13 or transformers-version
question; (c) treat 256d MRL as the default if it ships, because at 768d the
matrix for 1.96M segments is 6.0 GB (vs 3.0 GB today) and the full corpus is
16 GB at 5.2M segments.

### Published numbers that were deliberately NOT used as evidence

The model card reports MTEB multilingual v2 = 61.36 (768d) / 60.41 (256d) for
EmbeddingGemma 2 and 61.15 for EmbeddingGemma 1. intfloat's card for the incumbent
does not publish a v2 number, so pairing them would compare different suites and
different subsets. No published score appears in the verdict.
