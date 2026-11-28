"""Semantic-search embeddings: local int8 ONNX model via onnxruntime.

Backend: multilingual-e5-small quantized to int8 (118MB, CPU, ~8ms/query)
for query + passage embeddings. Ranking is the cosine similarity of those
vectors in archive_db's hybrid tiers — no second-stage scoring model sits
on top (two cross-encoders were tried over the years; both ranked worse
than plain e5 cosine order on pt-BR queries, so they were removed).
Tokenization is the `tokenizers` lib — no transformers/torch at runtime.
Vectors stay float32 L2-normalized; only the MODEL is int8.

The model is loaded lazily (first semantic search) so the app boots without
onnxruntime cost; inference stays CPU-only by design (118MB int8, ~8ms/query —
a GPU provider would add driver/VRAM complexity for no measurable gain). The
corpus scan is a numpy BLAS matmul over an mmap'd matrix cache in archive_db.
Vectors are stored per transcript segment in the archive DB
(transcript_embeddings table); no separate vector service.

Any failure (model missing, corrupt file, OOM) returns None and the search
degrades to lexical BM25 — semantic search is an enhancement, never a
blocker. Model dirs live under the AI-models folder (same disk as the
whisper/parakeet weights — the heavy cache disk is ephemeral data only):
<AI-models>/embed-models/e5-small-int8/ (holds model.onnx + tokenizer.json).

full cosine scan over embedded segments is fine well past the
"thousands of hours" target on this hardware with the mmap'd-matrix matmul
(~0.8s at 1.79M rows warm) + RAM matrix cache in archive_db; an ANN index
(sqlite-vec / Qdrant local) is the upgrade path beyond tens of millions of
segments. If ranking precision ever needs another step, any new
second-stage scoring model must be validated end to end on pt-BR before
it may replace cosine order — both previous attempts lost to it.
"""
from __future__ import annotations

import functools
import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Env override selects the embed-model DIRECTORY under the model cache
# (was an HF repo id when this module ran transformers — same env name).
_EMBED_MODEL_DIR = "e5-small-int8"
MODEL_ID = os.environ.get("VODRIP_EMBED_MODEL", _EMBED_MODEL_DIR)
_QUERY_PREFIX = "query: "
_PASSAGE_PREFIX = "passage: "
_BATCH = 128
_MAX_TOKENS = 512
# Pacing for the BACKFILL pass only (never for an interactive query). The
# owner's archive had 3 245 268 of 5 207 085 segments un-embedded on
# 2026-10-30: 25 000 batches of ONNX inference, i.e. hours of every core,
# restarted on each boot by each running server. Two servers did it at once
# and the desktop stuttered continuously. The sleep costs nothing when the
# queue is short (a hop of 150 ms per 128 segments is invisible next to the
# inference itself) and turns a wall of CPU into a background trickle.
_BACKFILL_PACE_S = float(os.environ.get("VODRIP_EMBED_BACKFILL_PACE_MS", "150")) / 1000.0
# Wall-clock ceiling for ONE pass. Without it a pass keeps the GIL busy for
# as long as the backlog lasts; with it the caller re-checks the owner's
# activity between passes (app.py's loop already does) and a click never
# waits behind an unbounded run.
_BACKFILL_PASS_BUDGET_S = float(os.environ.get("VODRIP_EMBED_BACKFILL_BUDGET_S", "20"))
# One backfiller per archive file, across PROCESSES. Measured 2026-10-30: two
# `run.py` instances were alive in the same tree and both ran the backfill, so
# the box paid 2x for work one process could do (py-spy: 3.2 cores + 0.9 cores
# in the same query). The lock is exclusive-create with a staleness steal, so
# a crashed holder never wedges the queue.
_BACKFILL_LOCK_STALE_S = 900.0
# Total work one PROCESS may do, ever. Measured 2026-10-30 on the real archive:
# 5 207 085 transcripts, 1 961 817 embeddings -> a 3 245 268-segment backlog.
# Pacing alone still burned the box (2.8 cores for hours, and the owner felt it
# as desktop stutter); a bounded budget turns the same work into a few minutes
# per boot, after which the queue waits for the next start. Semantic search
# still embeds what a query actually needs (its own inline cap) - the eager
# sweep is a warm-up, not an obligation. 0 disables the cap (previous rule).
_BACKFILL_SESSION_CAP = int(os.environ.get("VODRIP_EMBED_BACKFILL_TOTAL", "20000"))
_backfill_session_done = 0


def _cache_inputs() -> tuple[str, str, str, str]:
    """Cheap observable inputs to the model-root resolution: the two env
    overrides and the two settings fields that whisper_cache_dir()/
    cache_root() consult. All in-memory (os.environ + settings_mgr.get());
    they form the memo key in _resolve_model_roots, so the expensive half
    — the Settings > Disk inventory ladder — only runs when one of them
    actually changes."""
    from deps import settings_mgr  # lazy: deps binds the import-time singletons

    s = settings_mgr.get()
    return (
        os.environ.get("VODRIP_WHISPER_CACHE", "").strip(),
        os.environ.get("VODRIP_CACHE_DIR", "").strip(),
        (getattr(s, "whisper_model_cache", "") or "").strip(),
        (getattr(s, "cache_dir", "") or "").strip(),
    )


# maxsize is a NUMBER, not None: `lru_cache(maxsize=None)` is an unbounded
# process cache, and tools/perf_offenders.py refuses that shape by rule
# (LRU-UNBOUNDED — the finding it reported at this line). The key space is 4
# config strings, so 8 is ~2x the reachable set: it keeps the memo that removes
# the 1.1-1.8 s drive probe from the semantic-request path and cannot grow with
# anything a caller controls.
_MODEL_ROOTS_CACHE_SIZE = 8


@functools.lru_cache(maxsize=_MODEL_ROOTS_CACHE_SIZE)
def _resolve_model_roots(
    whisper_env: str, cache_env: str, whisper_setting: str, cache_setting: str
) -> tuple[Path, Path]:
    """Expensive half of _cache_dir: (AI-models root, legacy embed home).
    whisper_cache_dir() falls through to best_model_cache_drive ->
    disk_inventory -> PowerShell Get-PhysicalDisk when nothing is configured
    — 1.1-1.8s on every 60s layout-TTL expiry, and _cache_dir() used to run
    on EVERY semantic request through this chain. Keyed (not blind) on the
    env/settings inputs, so a Settings > Disk save re-arms naturally;
    mirrors caption_translate._resolve_translate_dir (P2-7)."""
    from services.disk_hygiene import whisper_cache_dir
    from services.settings import _get_appdata_dir, cache_root

    legacy_root = cache_root()
    legacy = (legacy_root or _get_appdata_dir()) / "embed-models"
    return whisper_cache_dir(), legacy


def _cache_dir() -> Path:
    # Precedence: VODRIP_EMBED_CACHE env -> AI-models folder (whisper cache
    # root) /embed-models -> legacy homes <cache root>/embed-models or
    # %APPDATA%/VOD.RIP/embed-models (migration: reuse already-downloaded
    # ONNX weights — no re-download, see disk_hygiene._migrated_model_dir).
    # Model weights never resolve under the cache disk.
    # The drive-probe half is memoized per env/settings key (see
    # _resolve_model_roots); the presence-based legacy-migration flip below
    # stays LIVE (cheap stats), so models moved onto disk are picked up
    # without a restart.
    env = os.environ.get("VODRIP_EMBED_CACHE", "").strip()
    if env:
        return Path(env)
    from services.disk_hygiene import _migrated_model_dir, models_root_with

    primary_root, legacy = _resolve_model_roots(*_cache_inputs())
    # Same families, split homes (measured 2026-11-11): `C:\VOD.RIP-models`
    # held panns/parakeet/photon/translate and `G:\VOD.RIP-models` held those
    # PLUS `embed-models/e5-small-int8`, while `whisper_cache_dir()` named C:
    # — so `_load()` found no model.onnx and the whole feature degraded to
    # lexical. The embedder's own file decides its root; the free-space pick
    # only decides where a NOT-yet-installed model would land.
    root = Path(models_root_with(f"embed-models/{_EMBED_MODEL_DIR}/model.onnx"))
    return _migrated_model_dir(root / "embed-models", legacy, "embed")


def cache_dir_changed() -> None:
    """Drop the memoized model-root resolution. Env/settings edits
    invalidate naturally through the key; this is for out-of-band inputs
    the key cannot see (e.g. free-space shifts flipping the auto drive
    pick) and for tests that re-arm the probe."""
    _resolve_model_roots.cache_clear()
    from services.disk_hygiene import models_root_with

    models_root_with.cache_clear()


_lock = threading.Lock()
_loaded: Optional[tuple] = None  # (session, tokenizer) for the embedder
# Monotonic time of the last _load() hit, so the idle reaper can tell a stack
# that is still serving from one parked in RAM after the last search.
_last_use = 0.0
# How long the pair may sit unused before release() takes it back. MEASURED
# 2026-11-28: it costs 463.8 MB PRIVATE at boot with zero traffic (real
# backend/run.py, archive with vectors: 107.8 MB at health-200 -> 571.6 MB
# one idle minute later) and a semantic search is a deliberate, occasional
# act — the next one pays 1.05-1.48 s, the same load the first query already
# paid. 600 s is longer than any preview/chat/search burst the owner runs
# back to back and short enough that a forgotten tab gives the RAM back.
_EMBED_IDLE_RELEASE_S = float(os.environ.get("VODRIP_EMBED_IDLE_RELEASE_S", "600"))

# ORT's default intra-op pool is ONE THREAD PER LOGICAL CPU (20 here), so the
# embedder alone asked for the whole box: the backfill ran ONNX batches inside
# a process that already holds the GIL for the API's own work, and every other
# ONNX site in this repo caps its threads for the same reason
# (services/asr_onnx.py, services/vad_onnx.py). 2 intra-op / 1 inter-op / ORT_SEQUENTIAL
# is the shape those sites use: e5-small is 118 MB int8 and ~8 ms/query, so the
# extra lanes bought latency for the QUERY at the price of the owner's desktop.
# The backfill is paced (~150 ms hop per 128 segments) and no query needs more
# than two lanes to land inside a click.
_ORT_INTRA_OP_THREADS = 2
_ORT_INTER_OP_THREADS = 1
# MEASURED 2026-11-01 on this box: the model dir was ABSENT
# (G:\VOD.RIP-models\embed-models\e5-small-int8) and `_load()` returned None
# with no log line at all — semantic search had degraded to lexical on every
# request since the feature shipped, and nothing said so. A failure that
# changes what the search CAN do must not be silent (the watcher's own rule,
# docs/DIAGNOSTICS.md: a sensor that fails never stays in log.debug). Warn
# once per process: `_load()` is not pinned on failure, so it re-attempts and
# would otherwise repeat the warning on every request.
_warned_load_failure = False


def _session_options(ort) -> "object":
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = _ORT_INTRA_OP_THREADS
    opts.inter_op_num_threads = _ORT_INTER_OP_THREADS
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    # No scratch arena: it is PARKED private commit, and private commit is this
    # box's hard ceiling (measured 2026-11-11 on the owner's machine by the
    # watcher's commit-pressure DM: the API sat at 710 MB before a semantic
    # query and 1 080 MB after ONE, holding the difference with no work in
    # flight). Without the arena ORT frees the run's scratch buffers when the
    # run ends; one 128-segment batch per few seconds pays a malloc, the box
    # stops paying a parked reservation.
    opts.enable_cpu_mem_arena = False
    return opts


def release() -> float:
    """Drop the (session, tokenizer) pair and return the private MB recovered.

    MEASURED 2026-11-28 (psutil private commit, BLAS pinned, this box):
    deleting the pair returns **258.8 MB** for the tokenizer and **119.3 MB**
    for the ONNX graph — 378.1 MB of a 602.1 MB fully-staged process. The next
    `_load()` costs 1.05-1.48 s (the same first-query cost the process pays
    anyway) and 8 load/release cycles drift only +5.5 MB, so this is a
    reusable pair of handles, not a one-way teardown.

    The tokenizer is the whale because `tokenizers` 0.22.2 keeps its 250 002
    Unigram pieces in 16 MiB Rust allocator segments; deleting the Python
    handle alone returns only 25.7 MB (the allocator retains the segments),
    which is why this drops the SESSION too and lets both go at once.
    """
    global _loaded
    if _loaded is None:
        return 0.0
    import gc

    from services import memory_ceiling  # local: keep module import cheap

    def _mb() -> float:
        return float(memory_ceiling.sample().get("private_mb") or 0.0)

    before = _mb()
    with _lock:
        _loaded = None
    gc.collect()
    return before - _mb()


def _load():
    """Lazy singleton (onnx session, tokenizer). Returns None on any
    failure — callers degrade to lexical search."""
    global _loaded, _last_use
    if _loaded is not None:
        _last_use = time.monotonic()
        return _loaded
    with _lock:
        if _loaded is not None:
            return _loaded
        global _warned_load_failure
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer

            d = _cache_dir() / MODEL_ID
            sess = ort.InferenceSession(
                str(d / "model.onnx"),
                sess_options=_session_options(ort),
                providers=["CPUExecutionProvider"],
            )
            tok = Tokenizer.from_file(str(d / "tokenizer.json"))
            _loaded = (sess, tok)
            logger.info(
                "embed_backfill ONNX session built threads=%d "
                "(intra_op=%d inter_op=%d sequential) model=%s",
                _ORT_INTRA_OP_THREADS,
                _ORT_INTRA_OP_THREADS,
                _ORT_INTER_OP_THREADS,
                MODEL_ID,
            )
        except Exception as exc:  # missing model, corrupt file — semantic is optional
            _loaded = None
            if not _warned_load_failure:
                _warned_load_failure = True
                logger.warning(
                    "semantic search DEGRADED to lexical: embedder %s could not "
                    "load (%s: %s) from %s — install model.onnx + tokenizer.json "
                    "in that directory to enable it",
                    MODEL_ID,
                    type(exc).__name__,
                    exc,
                    _cache_dir() / MODEL_ID,
                )
        return _loaded


def model_available() -> bool:
    """Can the embedder produce vectors? O(1) once the session is loaded
    (_load() short-circuits on the memoized tuple). A failed load is NOT
    pinned: _load() stays None and re-attempts on the next call, so a model
    installed mid-process is picked up without a restart — the same late-
    install behavior the embed_query degradation path already had. On a
    model-less box the re-attempt is just a fast FileNotFoundError (the
    disk-inventory chain under _cache_dir is memoized), so this is cheap
    enough for _semantic_search to gate every request on it."""
    return _load() is not None


def embed_texts(texts: list[str], prefix: str) -> Optional[object]:
    """Mean-pooled, L2-normalized embeddings (numpy float32, rows=texts).

    Returns None when the model is unavailable; short batches are padded by
    the tokenizer. Used for both passage and query prefixes. The session
    feed is built from the ONNX graph's actual input names, so both BERT-
    style exports (token_type_ids present) and XLM-R-style exports (no
    token-type embeddings) run through the same code path."""
    loaded = _load()
    if loaded is None or not texts:
        return None
    sess, tok = loaded
    try:
        import numpy as np

        in_names = {i.name for i in sess.get_inputs()}
        pad_id = tok.token_to_id("<pad>") or tok.token_to_id("[PAD]") or 1
        tok.enable_padding(pad_id=pad_id, pad_token="<pad>" if tok.token_to_id("<pad>") is not None else "[PAD]")
        tok.enable_truncation(max_length=_MAX_TOKENS)
        out = []
        for i in range(0, len(texts), _BATCH):
            encs = tok.encode_batch([prefix + t for t in texts[i : i + _BATCH]])
            ids = np.asarray([e.ids for e in encs], dtype=np.int64)
            mask = np.asarray([e.attention_mask for e in encs], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in in_names:
                feed["token_type_ids"] = np.zeros_like(ids)
            hidden = sess.run(None, feed)[0]
            m = mask.astype(np.float32)[..., None]
            pooled = (hidden * m).sum(1) / m.sum(1).clip(min=1e-9)
            out.append(pooled / np.linalg.norm(pooled, axis=1, keepdims=True))
        return np.vstack(out).astype(np.float32)
    except Exception:  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — None is the "embedder unavailable" sentinel callers degrade on (lexical search)
        return None


def embed_query(q: str) -> Optional[object]:
    """Embed one search query. The load happens here on first use; the idle
    reaper releases it again after `_EMBED_IDLE_RELEASE_S` unused."""
    return embed_texts([q], _QUERY_PREFIX)

def _model_fingerprint(model_dir: str) -> Optional[str]:
    """Stable identity of one model's files (dir + size + mtime of each
    file the runtime loads). None when the model is unavailable. Stored
    next to corpus vectors so a model swap (or a re-exported file) is
    detected and triggers a full re-embed instead of silently mixing
    vector spaces."""
    try:
        root = _cache_dir() / model_dir
        parts = []
        for f in ("model.onnx", "tokenizer.json"):
            st = (root / f).stat()
            parts.append(f"{f}:{st.st_size}:{int(st.st_mtime)}")
        return f"{model_dir}|{'|'.join(parts)}"
    except Exception:  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — an unreadable model dir must not fail boot; None means "unknown", re-probed next time
        return None


def embed_fingerprint() -> Optional[str]:
    """Fingerprint of the embedder's files (see _model_fingerprint)."""
    return _model_fingerprint(MODEL_ID)


def warmup_if_indexed() -> None:
    """Start the idle reaper. Does NOT load the embedder any more.

    MEASURED 2026-11-28, real `backend/run.py`, archive WITH vectors, BLAS
    pinned, ZERO requests: health-200 at 107.8 MB private, then 571.6 MB one
    idle minute later — +463.8 MB for a feature nobody had asked for yet.
    With the warm gated off the same boot sat at 123.9 MB, i.e. **447.7 MB**
    of the API's resident cost was a model loaded in anticipation. The
    promise in the old docstring ("so the first CTX search skips the ~2s
    load") bought 2.4 s once, in exchange for the process's largest single
    allocation held for the life of the boot.

    `_load()` is still the only loader and still lazy (first semantic search,
    or the embed backfill when that is enabled), so nothing here can make a
    search slower than it was on a cold process. What remains is the way
    BACK: `reap_if_idle()` releases the pair after
    `_EMBED_IDLE_RELEASE_S` of no use, which returns 378.1 MB (measured:
    delete tokenizer -258.8, delete session -119.3) and costs 1.05-1.48 s to
    reload.

    Warmed matrix: skipped, because the matrix mmap is cheap and lazy and the
    load was the cost (the previous docstring measured the scan removal at
    4.8 s / ~750 MB per start).
    """
    try:
        from services import archive_db  # lazy: no import cycle at boot

        # EXISTENCE, not COUNT(*): `COUNT(*) ... WHERE vec IS NOT NULL` walks
        # the whole blob b-tree (~21 s on this box). LIMIT 1 answers "is there
        # any vector at all", which is all a reaper needs to know.
        row = archive_db.query(
            "SELECT 1 AS n FROM transcript_embeddings WHERE vec IS NOT NULL LIMIT 1"
        )
    except Exception:  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — a failed probe says nothing about demand; refusing the ~500 MB warm is the safe direction
        # Keep boot moving; the next boot re-probes.
        return
    if not row:
        return  # no index -> nothing will ever load the embedder here
    start_idle_reaper()


def reap_if_idle(now: Optional[float] = None) -> float:
    """Release the embedder when it has been unused for a full idle window.

    Returns the private MB recovered (0.0 when nothing was released). Safe to
    call from any thread and to call repeatedly: `release()` is a no-op on an
    unloaded stack.

    Why idle-gated instead of reference-counted: `_loaded` is handed out to
    the backfill thread, the search path and `embed_query` with no shared
    scope, so a refcount would need every caller changed. The owner's own
    clock (`user_is_active`) is already the repo's answer to "is anyone
    actually here" and a search that arrives between samples simply reloads.
    """
    global _last_use
    if _loaded is None:
        return 0.0
    stamp = _last_use if _last_use else 0.0
    if not stamp:
        # Loaded by a path that did not go through _load() (a test or the
        # backfill holding the tuple): start the window now rather than
        # release something that may be in use this instant.
        _last_use = now if now is not None else time.monotonic()
        return 0.0
    current = now if now is not None else time.monotonic()
    if current - stamp < _EMBED_IDLE_RELEASE_S:
        return 0.0
    from services.user_activity import user_is_active

    if user_is_active():
        # The owner is clicking: the next search is likely imminent, and
        # releasing here would charge them the 1.5 s reload for nothing.
        _last_use = current
        return 0.0
    return release()


_reaper_stop: "threading.Event | None" = None


def start_idle_reaper() -> None:
    """Sample `reap_if_idle()` a few times per idle window until shutdown."""
    global _reaper_stop
    if _reaper_stop is not None:
        return  # already running (boot + a test may both call)
    interval = max(1.0, _EMBED_IDLE_RELEASE_S / 4.0)
    _reaper_stop = threading.Event()

    def _loop() -> None:
        while not _reaper_stop.wait(interval):
            try:
                freed = reap_if_idle()
            except Exception:
                logger.debug("archive_embed: idle release failed", exc_info=True)
                continue
            if freed:
                logger.info(
                    "embed_backfill released %.1f MB after %ds idle "
                    "(reloads on the next semantic search)",
                    freed,
                    int(_EMBED_IDLE_RELEASE_S),
                )

    threading.Thread(target=_loop, name="embed-idle-reaper", daemon=True).start()


# Self-check: `warmup_if_indexed` must NOT load the stack. A reinstated `_load()`
# or a `Thread(...)` warm here puts ~500 MB of ONNX session back on every boot
# (measured 148.8 -> 657.3 MB with an idle model parked); the reaper releases it
# again only after a search, and the next search pays 1.05-1.48 s.
assert "_load" not in warmup_if_indexed.__code__.co_names, (
    "warmup_if_indexed must schedule the idle reaper, never the model load"
)
assert "start_idle_reaper" in warmup_if_indexed.__code__.co_names, (
    "an indexed archive must arm the idle reaper on boot"
)


def backfill_allowed() -> bool:
    """May the background embedder run right now?

    Read PER PASS, not once at boot. MEASURED 2026-11-11: the flag was checked
    once when the thread was spawned, so turning `plugin_transcribe` ON in
    Settings did nothing until the next restart — the owner enabled it, the
    backfill stayed at 0 segments, and the semantic index stayed frozen at 31.6 %
    coverage with no line anywhere saying why. A setting that gates a job is
    read where the job runs.
    """
    try:
        from services.plugin_registry import is_enabled

        return bool(is_enabled("transcribe"))
    except Exception:
        return False


def backfill_missing(
    interrupt: Optional[threading.Event] = None,
    min_missing: int = 0,
    max_segments: int = 0,
) -> int:
    """Background job: embed transcript segments that lack a vector.

    Returns the number of segments embedded (0 = nothing to do, model
    unavailable, or interrupted before the first batch). Batches follow
    _BATCH; each batch is upserted in one transaction. min_missing gates
    the work (tiny scratch archives aren't worth a model load) and the
    caller passes a shutdown interrupt to stop mid-pass. Idempotent: after
    a complete pass every later call returns 0 immediately.

    ``max_segments`` bounds how many rows are READ in one pass. Unbounded,
    ``missing_embedding_segments`` materialises every missing row of a
    multi-million-segment archive as Python objects before embedding the
    first one - a single ``LEFT JOIN`` over the whole transcripts table that
    ran in the boot window and was one of the GIL holders py-spy caught
    while a click that does no work took 2.5 s (measured 2026-10-20).
    Callers loop over bounded passes and can yield to the owner between
    them; the queue is recomputed per pass, so nothing is missed.
    """
    from services import archive_db  # lazy: no import cycle at module scope

    lock = _acquire_backfill_lock()
    if lock is None:
        # -1 is not "nothing to do": another process owns the queue. The
        # caller used to read this as an empty queue and `break` its loop for
        # the whole boot (app.py `_embed_backfill_guarded`).
        return -1
    try:
        return _backfill_locked(archive_db, interrupt, min_missing, max_segments)
    finally:
        _release_backfill_lock(lock)


def _backfill_lock_path() -> Optional[Path]:
    try:
        from services import archive_db

        return Path(str(archive_db._db_path()) + ".embed-backfill.lock")
    except Exception:  # noqa: BLE001  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — None selects the in-process lock; an unplaceable cross-process lock must not stop the backfill
        return None


def _lock_holder_is_dead(path: Path) -> bool:
    """True when the pid written in the lock file no longer exists.

    MEASURED 2026-11-11: the dev API reloads on every backend edit, and a
    reload killed a holder mid-pass. Its lock file stayed behind, every later
    `backfill_missing` returned 0 on `FileExistsError`, the caller's loop
    breaks on the first 0 (`app.py` `_embed_backfill_guarded`), and the
    embedding index sat frozen at 30.74 % coverage for ~1.6 h with the stale
    file named by a pid that no longer existed. The age rule alone
    (`_BACKFILL_LOCK_STALE_S`) made that wait 15 min per reload; the pid in
    the file is exact evidence, so it is read before the clock is trusted.
    """
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
        pid = int(raw.split()[0] if raw else 0)
    except (OSError, ValueError):
        return False  # unreadable/blank: not evidence of death, fall back to age
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        import psutil  # present on this box; every dev tool already imports it

        return not psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001 - no psutil: the age rule still applies
        return False


def _acquire_backfill_lock() -> Optional[Path]:
    path = _backfill_lock_path()
    if path is None:
        return None
    for _ in range(2):  # second pass only after clearing a dead holder
        try:
            if path.exists() and (
                time.time() - path.stat().st_mtime > _BACKFILL_LOCK_STALE_S
                or _lock_holder_is_dead(path)
            ):
                path.unlink(missing_ok=True)  # stale holder: a dead process
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return path
        except FileExistsError:
            if _lock_holder_is_dead(path):
                continue  # cleared next lap; a live holder still returns None
            return None
        except OSError:
            return path  # cannot lock (permissions/AV): proceed, never wedge
    return None


def _release_backfill_lock(path: Optional[Path]) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.debug("archive_embed: swallowed in a best-effort path", exc_info=True)


def _backfill_locked(
    archive_db,
    interrupt: Optional[threading.Event],
    min_missing: int,
    max_segments: int,
) -> int:
    global _backfill_session_done
    if _BACKFILL_SESSION_CAP and _backfill_session_done >= _BACKFILL_SESSION_CAP:
        return 0  # this boot's share is spent; the caller's loop stops here
    missing = archive_db.missing_embedding_segments(limit=max_segments)
    if not missing or len(missing) < min_missing:
        return 0
    # Model load is the expensive part — fail fast before any writes.
    probe = embed_texts(["ok"], _PASSAGE_PREFIX)
    if probe is None:
        return 0
    done = 0
    started = time.monotonic()
    for i in range(0, len(missing), _BATCH):
        if interrupt is not None and interrupt.is_set():
            break
        if time.monotonic() - started > _BACKFILL_PASS_BUDGET_S:
            break  # the caller re-checks the owner's activity and resumes
        batch = missing[i : i + _BATCH]
        vecs = embed_texts([r["text"] for r in batch], _PASSAGE_PREFIX)
        if vecs is None:
            break
        archive_db.set_transcript_embeddings(
            [
                (r["transcript_id"], v.astype("<f4").tobytes())
                for r, v in zip(batch, vecs)
            ]
        )
        # These ids now carry a vector, so the forward walk may resume past
        # them: the frontier moves only on a real write, never on a read (a
        # pass that is interrupted must not skip the rows it never embedded).
        archive_db.advance_embed_cursor(int(batch[-1]["transcript_id"]))
        done += len(batch)
        _backfill_session_done += len(batch)
        if _BACKFILL_SESSION_CAP and _backfill_session_done >= _BACKFILL_SESSION_CAP:
            break
        if _BACKFILL_PACE_S > 0:
            # Yield the cores back to the desktop between batches.
            time.sleep(_BACKFILL_PACE_S)
    return done
