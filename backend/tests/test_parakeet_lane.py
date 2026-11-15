"""Parakeet-only routing unit tests — clean failures, word assembly.

No sherpa-onnx import and no model load: the availability probe is pinned
via the module's cached ``_parakeet_ok`` / ``_parakeet_cuda_ok`` flags
(same technique the module's own self-check uses), so these run on machines
without sherpa-onnx too. The engine is ALWAYS 'parakeet' — the faster-whisper
fallback is gone; every unsupported/unavailable case is a clean
_AsrUnsupportedLanguage / _AsrLaneUnavailable raise, and _process_job lands
those as terminal failed jobs ('ASR unsupported' / 'ASR unavailable').
"""
from __future__ import annotations

import builtins
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import archive_transcribe as at  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("VODRIP_PARAAKEET", raising=False)
    monkeypatch.delenv("VODRIP_SHERRPA_CACHE", raising=False)
    monkeypatch.setattr(at, "_parakeet_ok", None)
    monkeypatch.setattr(at, "_parakeet_cuda_ok", None)
    saved_cuda_resident = at._cuda_recognizers_resident
    at._cuda_recognizers_resident = 0
    yield
    monkeypatch.setattr(at, "_parakeet_ok", None)
    monkeypatch.setattr(at, "_parakeet_cuda_ok", None)
    at._cuda_recognizers_resident = saved_cuda_resident


def _routed(language, *, device="cpu", parakeet_ok=True, cuda_ok=None, vram_free=None):
    """Call _job_engine on a pinned lane; raise the routing exception out.

    The old whisper fallback returned an engine name — now every
    non-parakeet outcome RAISES, so callers assert with pytest.raises.
    """
    at._parakeet_ok = parakeet_ok
    at._parakeet_cuda_ok = cuda_ok
    at._multi_tls.pin = (device, "int8")
    saved_vram_free, saved_vram_at = at._vram_free_bytes, at._vram_free_at
    if vram_free is not None:
        at._vram_free_bytes = vram_free
        at._vram_free_at = time.monotonic()  # fresh cache -> the gate reads it
    try:
        return at._job_engine(language)
    finally:
        at._multi_tls.pin = None
        at._vram_free_bytes, at._vram_free_at = saved_vram_free, saved_vram_at


def test_cpu_lane_routes_supported_languages_to_parakeet():
    for lang in ("pt", "en", "es", "fr", "de", "it", "ru", "uk", "lt", "el"):
        assert _routed(lang) == "parakeet", lang


def test_known_other_languages_fail_cleanly_unknown_defaults_parakeet():
    """Parakeet covers the 26 European candidates; a KNOWN language outside
    them (ja/ko/zh/ar/hi) fails the job cleanly — there is NO whisper
    fallback anymore. Unknown/auto-detect (None/'') stays parakeet."""
    for lang in ("ja", "ko", "zh", "ar", "hi"):
        with pytest.raises(at._AsrUnsupportedLanguage, match="ASR unsupported"):
            _routed(lang), lang
    assert _routed(None) == "parakeet"
    assert _routed("") == "parakeet"


GIB = 1024 ** 3


def test_gpu_lane_routes_parakeet_with_cuda_sherpa():
    """GPU slot + CUDA-enabled sherpa + supported lang + ample VRAM -> parakeet."""
    assert _routed("pt", device="cuda", cuda_ok=True, vram_free=16 * GIB) == "parakeet"
    assert _routed("en", device="cuda", cuda_ok=True, vram_free=16 * GIB) == "parakeet"
    assert _routed("es", device="cuda", cuda_ok=True, vram_free=16 * GIB) == "parakeet"


def test_gpu_lane_unavailable_without_cuda_sherpa():
    """GPU slot + CPU-only sherpa -> clean _AsrLaneUnavailable (the old
    whisper graceful-degradation path is gone)."""
    with pytest.raises(at._AsrLaneUnavailable, match="ASR unavailable"):
        _routed("pt", device="cuda", cuda_ok=False)


def test_gpu_lane_vram_tight_fails_cleanly():
    """GPU slot + CUDA sherpa but tight measured free VRAM -> clean failure."""
    with pytest.raises(at._AsrLaneUnavailable, match="ASR unavailable"):
        _routed("pt", device="cuda", cuda_ok=True, vram_free=1 * GIB)


def test_gpu_lane_other_languages_fail_cleanly():
    """Known-other (ja) fails cleanly on GPU slots; unknown defaults parakeet."""
    with pytest.raises(at._AsrUnsupportedLanguage, match="ASR unsupported"):
        _routed("ja", device="cuda", cuda_ok=True, vram_free=16 * GIB)
    assert _routed(None, device="cuda", cuda_ok=True, vram_free=16 * GIB) == "parakeet"
    assert _routed("", device="cuda", cuda_ok=True, vram_free=16 * GIB) == "parakeet"


def test_cpu_lane_parakeet_unaffected_by_cuda_probe():
    """CPU routing ignores the CUDA probe entirely (int8 recognizer as before)."""
    assert _routed("pt", device="cpu", cuda_ok=False) == "parakeet"
    assert _routed("pt", device="cpu", cuda_ok=True) == "parakeet"


def test_import_fail_raises_lane_unavailable():
    """No sherpa-onnx import -> the lane cannot run parakeet -> clean raise."""
    with pytest.raises(at._AsrLaneUnavailable, match="ASR unavailable"):
        _routed("pt", parakeet_ok=False)
    with pytest.raises(at._AsrLaneUnavailable, match="ASR unavailable"):
        at._slot_engine("cpu")
    with pytest.raises(at._AsrLaneUnavailable, match="ASR unavailable"):
        at._slot_engine("cuda")  # import fail gates the CUDA probe too


def test_availability_probe_caches_failed_import(monkeypatch):
    real_import = builtins.__import__

    def _boom(name, *args, **kwargs):
        if name == "sherpa_onnx":
            raise ImportError("no sherpa-onnx on this machine")
        return real_import(name, *args, **kwargs)

    at._parakeet_ok = None
    monkeypatch.setattr(builtins, "__import__", _boom)
    assert at._parakeet_available() is False
    assert at._parakeet_available() is False, "probe result must be cached"
    assert at._parakeet_ok is False


def test_kill_switch_disables_lane(monkeypatch):
    monkeypatch.setenv("VODRIP_PARAAKEET", "0")
    at._parakeet_ok = True  # even with the import healthy, the switch wins
    assert at._parakeet_available() is False
    with pytest.raises(at._AsrLaneUnavailable, match="ASR unavailable"):
        _routed("pt")
    with pytest.raises(at._AsrLaneUnavailable, match="ASR unavailable"):
        at._slot_engine("cpu")


def test_slot_engine():
    at._parakeet_ok = True
    at._parakeet_cuda_ok = True
    assert at._slot_engine("cpu") == "parakeet"
    assert at._slot_engine("cuda") == "parakeet"
    at._parakeet_cuda_ok = False
    with pytest.raises(at._AsrLaneUnavailable):
        at._slot_engine("cuda")
    at._parakeet_ok = False
    with pytest.raises(at._AsrLaneUnavailable):
        at._slot_engine("cpu")


def test_langs_intersect_with_model_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_SHERRPA_CACHE", str(tmp_path))
    at._parakeet_ok = True
    # pre-download: the candidate set is authoritative
    assert at._parakeet_langs() == at.PARAKEET_LANG_CANDIDATES
    # model dir present -> routing narrows to the model's actual lang tokens
    d = tmp_path / at._PARAKEET_DIR_NAME
    d.mkdir()
    for f in at._PARAKEET_FILES:
        (d / f).write_text("x", encoding="utf-8")
    (d / "tokens.txt").write_text("<|pt|> 0\n<|ja|> 1\n<|zh|> 2\n", encoding="utf-8")
    assert at._parakeet_langs() == {"pt"}


def test_model_is_redux_with_the_real_packaging_names():
    """The one parakeet model, with the file names the packaging REALLY has.

    Redux ships float graphs, not ".int8" quantised ones (the ternary weights
    live inside encoder.onnx as MatMulNBits blocks). A wrong name here does not
    degrade quality — it makes every ASR job fail as "no model", because
    _parakeet_resolve_dir probes the cache on exactly these names.
    """
    assert at.PARAKEET_MODEL == "Codyfederer/sherpa-onnx-nemo-parakeet-redux"
    assert at._PARAKEET_DIR_NAME == "sherpa-onnx-nemo-parakeet-redux"
    assert at._PARAKEET_FILES == (
        "encoder.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt"
    )
    assert not any(".int8." in f for f in at._PARAKEET_FILES), (
        "redux has no .int8.onnx files — a stale name means the model never "
        "resolves and every job fails as no-model"
    )
    # the archive is named after the dir and holds the four files flat
    assert at._PARAKEET_ARCHIVE == at._PARAKEET_DIR_NAME + ".tar.bz2"
    # _load_parakeet indexes the tuple positionally (encoder/decoder/joiner)
    assert at._PARAKEET_FILES[:3] == ("encoder.onnx", "decoder.onnx", "joiner.onnx")
    assert at._PARAKEET_FILES[3] == "tokens.txt"
    # same architecture as the int8 model it replaces
    assert at._PARAAKEET_FEATURE_DIM == 128


def test_live_captions_mirror_cannot_drift():
    """live_captions keeps a LIGHTWEIGHT copy of the model identity so
    captions_available() can stat the dir without importing the heavy worker.
    The copy exists only to avoid that import — so a drifted copy reports
    captions as unavailable (or available) opposite to what ASR can load.
    """
    from services import live_captions as lc

    assert lc._PARAAKEET_MODEL == at.PARAKEET_MODEL
    assert lc._PARAAKEET_FILES == at._PARAKEET_FILES
    assert lc._PARAAKEET_DIR_NAME == at._PARAKEET_DIR_NAME


def test_live_captions_probe_matches_asr_resolve_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(at.PARAKEET_CACHE_ENV, str(tmp_path))
    from services import live_captions as lc

    assert lc._parakeet_model_dir_probe() is None
    assert at._parakeet_resolve_dir() is None
    d = tmp_path / at._PARAKEET_DIR_NAME
    d.mkdir()
    for f in at._PARAKEET_FILES:
        (d / f).write_text("x", encoding="utf-8")
    assert lc._parakeet_model_dir_probe() == at._parakeet_resolve_dir() == d


def test_langs_empty_when_lane_unavailable():
    at._parakeet_ok = False
    assert at._parakeet_langs() == frozenset()


def test_cache_dir_override_and_models_folder_subdir(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_SHERRPA_CACHE", str(tmp_path / "s"))
    assert at._parakeet_cache_dir() == tmp_path / "s"
    monkeypatch.delenv("VODRIP_SHERRPA_CACHE")
    monkeypatch.setattr(at, "_cache_dir", lambda: tmp_path / "VOD.RIP-models")
    # parakeet weights live UNDER the AI-models folder...
    assert at._parakeet_cache_dir() == tmp_path / "VOD.RIP-models" / "parakeet-models"
    # ...unless the legacy drive-root sibling still holds the model (migration:
    # empty models-folder copy -> legacy reused, no re-download).
    legacy = tmp_path / "parakeet-models"
    (legacy / at._PARAKEET_DIR_NAME).mkdir(parents=True)
    assert at._parakeet_cache_dir() == legacy
    # a populated models-folder copy wins over the legacy sibling.
    (tmp_path / "VOD.RIP-models" / "parakeet-models" / at._PARAKEET_DIR_NAME).mkdir(parents=True)
    assert at._parakeet_cache_dir() == tmp_path / "VOD.RIP-models" / "parakeet-models"


def test_word_assembly():
    toks = [" N", "eg", "an", " de", " ", "1", "0", " minut", "os", ",", " né", "?"]
    ts = [0.32, 0.48, 0.56, 0.8, 1.04, 1.12, 1.12, 1.2, 1.28, 1.36, 2.08, 2.24]
    words = at._parakeet_words(toks, ts)
    assert [w["word"] for w in words] == ["Negan", "de 10", "minutos,", "né?"]
    assert words[0] == {"word": "Negan", "start": 0.32, "end": 0.56}
    assert words[-1] == {"word": "né?", "start": 2.08, "end": 2.24}
    assert at._parakeet_words([], []) == []


def test_thread_budget_bounded():
    n = at._parakeet_threads()
    assert 1 <= n <= at._PARAAKEET_MAX_THREADS


def test_cpu_auto_workers_ladder(monkeypatch):
    """The default CPU-lane count scales dynamically: lanes = max(1, min(8, threads//8))
    so that threads//lanes ≈ 8 (parakeet sweet spot).  Env override always wins."""
    # test_parakeet_e2e_real.py sets WORKERS_ENV at module level; clear it so
    # this ladder test is order-independent.
    monkeypatch.delenv(at.WORKERS_ENV, raising=False)
    # (threads, expected_lanes): lanes = max(1, min(8, threads // 8))
    for threads, expected in ((4, 1), (8, 1), (15, 1), (16, 2), (20, 2), (31, 3), (32, 4), (64, 8)):
        monkeypatch.setattr("os.cpu_count", lambda t=threads: t)
        assert at._cpu_auto_workers() == expected, f"threads={threads}"
        assert at._cpu_worker_ceiling() == expected, f"no-env ceiling @ {threads}"
    # explicit env wins over the ladder
    monkeypatch.setattr("os.cpu_count", lambda: 64)
    monkeypatch.setenv(at.WORKERS_ENV, "1")
    assert at._cpu_worker_ceiling() == 1, "env override must beat the ladder"
    monkeypatch.setenv(at.WORKERS_ENV, "0")
    assert at._cpu_worker_ceiling() == 0, "0 keeps the exclusive-GPU meaning"
    monkeypatch.delenv(at.WORKERS_ENV, raising=False)


def test_ensure_cuda_libs_exposes_nvidia_dirs(tmp_path, monkeypatch):
    """The CUDA wheels' DLL dirs must land on PATH (nt: <pkg>/bin) / on
    LD_LIBRARY_PATH (POSIX: <pkg>/lib) — a CUDA-13-era driver alone has no
    CUDA 12 toolkit, so onnxruntime's CUDA EP finds these DLLs via the env.
    Both layouts are simulated; the real wheels only ship the matching one.
    """
    import site as _site

    sp = tmp_path / "site-packages"
    for pkg in ("cublas", "cuda_runtime", "cufft", "curand", "cudnn", "nvjitlink"):
        (sp / "nvidia" / pkg / "bin").mkdir(parents=True)
        (sp / "nvidia" / pkg / "lib").mkdir(parents=True)
    monkeypatch.setattr(_site, "getsitepackages", lambda: [str(sp)])
    monkeypatch.delenv("VODRIP_NO_CUDA_LIBS", raising=False)

    env_name = "PATH" if os.name == "nt" else "LD_LIBRARY_PATH"
    subdir = "bin" if os.name == "nt" else "lib"
    monkeypatch.setenv(env_name, "")
    at._ensure_cuda_libs()
    for pkg in ("cublas", "cuda_runtime", "cufft", "curand", "cudnn", "nvjitlink"):
        expected = str(sp / "nvidia" / pkg / subdir)
        assert expected in os.environ[env_name], (pkg, expected)

    # the OTHER layout must never leak in (bin dirs are meaningless on POSIX
    # and vice versa) — keep the env var strictly the platform's own layout
    leaked = str(sp / "nvidia" / "cudnn" / ("lib" if os.name == "nt" else "bin"))
    assert leaked not in os.environ[env_name]


def test_ensure_cuda_libs_skip_flag(tmp_path, monkeypatch):
    import site as _site

    sp = tmp_path / "site-packages"
    (sp / "nvidia" / "cudnn" / ("bin" if os.name == "nt" else "lib")).mkdir(parents=True)
    monkeypatch.setattr(_site, "getsitepackages", lambda: [str(sp)])
    monkeypatch.setenv("VODRIP_NO_CUDA_LIBS", "1")
    env_name = "PATH" if os.name == "nt" else "LD_LIBRARY_PATH"
    monkeypatch.setenv(env_name, "")
    at._ensure_cuda_libs()
    assert os.environ[env_name] == ""


def test_manifest_engine_change_invalidates_resume():
    header = {"chunks": [(0.0, 5.0)], "model": at._asr_model_name()}
    entries = {0: {"ci": 0, "first": 0, "count": 1}}
    # pre-parakeet manifests carry no 'engine' key -> read as parakeet
    missing, _ = at._resume_plan(header["chunks"], header, entries, {0}, engine="parakeet")
    assert missing == [], "old-format manifest must resume a parakeet run"
    # a different engine label must NOT trust the manifest (model differs)
    missing, _ = at._resume_plan(header["chunks"], header, entries, {0}, engine="captions")
    assert missing == [0], "engine switch must invalidate manifest entries"
    pheader = {"chunks": [(0.0, 5.0)], "model": at.PARAKEET_MODEL, "engine": "parakeet"}
    missing, _ = at._resume_plan(pheader["chunks"], pheader, entries, {0}, engine="captions")
    assert missing == [0]


def test_gpu_autoinstall_needed_gates(monkeypatch):
    """The boot-time GPU swap must fire ONLY on hosts with a real NVIDIA
    compute GPU (probe, not adapter names) and a CPU sherpa-onnx: never on
    fake adapters, never when the lane is off, never when the CUDA wheel is
    already installed, never behind the kill switch."""
    monkeypatch.delenv(at.GPU_AUTOINSTALL_ENV, raising=False)
    monkeypatch.setattr(at, "_real_gpu_info", lambda: (True, 8 * 1024 ** 3, 4 * 1024 ** 3))
    monkeypatch.delenv(at.PARAKEET_ENV, raising=False)

    class _FakeCuda:
        __version__ = "1.13.4+cuda12.cudnn9"

    class _FakeCpu:
        __version__ = "1.13.4"

    import builtins

    _orig_import = builtins.__import__

    def _import(name, *a, **k):
        if name == "sherpa_onnx":
            return _FakeCpu
        return _orig_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", _import)
    assert at._gpu_autoinstall_needed() is True

    # CUDA wheel already present -> no-op
    monkeypatch.setattr(builtins, "__import__", lambda n, *a, **k: (
        _FakeCuda if n == "sherpa_onnx" else _orig_import(n, *a, **k)
    ))
    assert at._gpu_autoinstall_needed() is False

    # non-NVIDIA GPU -> no-op
    monkeypatch.setattr(at, "_real_gpu_info", lambda: (False, 0, 0))
    assert at._gpu_autoinstall_needed() is False

    # kill switch (VODRIP_PARAAKEET=0) -> no-op even on NVIDIA
    monkeypatch.setattr(at, "_real_gpu_info", lambda: (True, 8 * 1024 ** 3, 4 * 1024 ** 3))
    monkeypatch.setenv(at.PARAKEET_ENV, "0")
    assert at._gpu_autoinstall_needed() is False

    # explicit escape hatch wins over everything
    monkeypatch.delenv(at.PARAKEET_ENV)
    monkeypatch.setenv(at.GPU_AUTOINSTALL_ENV, "1")
    assert at._gpu_autoinstall_needed() is False


def test_gpu_autoinstall_skips_frozen(monkeypatch):
    """Frozen installs never self-modify (read-only tree; upgrades ship via
    the signed updater) — same posture as the yt-dlp check."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    calls = []

    def _fake_install():
        calls.append(1)

    monkeypatch.setattr(at, "_gpu_autoinstall_needed", lambda: True)
    monkeypatch.setattr(at, "_gpu_autoinstall_due", lambda: True)
    monkeypatch.setattr(at.hidden_spawn.subprocess, "run", lambda *a, **k: calls.append(2))
    at.maybe_ensure_gpu_sherpa()
    assert calls == [], "frozen install must not attempt pip"


def test_gpu_autoinstall_respects_stamp_and_installs(tmp_path, monkeypatch):
    """Due + NVIDIA + CPU wheel -> exactly one pip run; stamp updated. Not
    due -> zero pip runs."""
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(at, "_gpu_autoinstall_stamp_path", lambda: tmp_path / "stamp.txt")
    monkeypatch.setattr(at, "_gpu_autoinstall_needed", lambda: True)
    monkeypatch.setattr(at, "_real_gpu_info", lambda: (True, 8 * 1024 ** 3, 4 * 1024 ** 3))
    runs = []

    class _Proc:
        returncode = 0
        stderr = ""

    monkeypatch.setattr(at.hidden_spawn.subprocess, "run", lambda *a, **k: (runs.append(k), _Proc())[1])
    at.maybe_ensure_gpu_sherpa()
    assert len(runs) == 1
    assert (tmp_path / "stamp.txt").is_file()
    # first call after the stamp write is no longer due -> no second pip
    monkeypatch.setattr(at, "_gpu_autoinstall_due", lambda: False)
    at.maybe_ensure_gpu_sherpa()
    assert len(runs) == 1


# --- job-level clean-failure contract --------------------------------------
# _job_engine raising inside _process_job must never crash the worker: the
# job lands 'failed' with the terminal 'ASR unsupported' / 'ASR unavailable'
# marker (archive_db.update_job -> no backoff requeue) and _process_job
# returns {"job_id", "error"}.

def test_job_level_routing_failures_are_terminal_and_clean(tmp_path, monkeypatch):
    """Unsupported language + unavailable lane -> terminal failed jobs."""
    from services import archive_db

    prev_db = os.environ.get("VODRIP_ARCHIVE_DB")
    prev_app = os.environ.get("VODRIP_APP_DATA")
    os.environ["VODRIP_ARCHIVE_DB"] = str(tmp_path / "archive.db")
    os.environ["VODRIP_APP_DATA"] = str(tmp_path / "appdata")
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    monkeypatch.setenv("VODRIP_SHERRPA_CACHE", str(tmp_path / "sherpa"))
    try:
        archive_db.get_conn()

        # --- (1) unsupported language: REAL _job_engine, pinned CPU lane ---
        archive_db.upsert_video({
            "platform": "twitch", "video_id": "vid-ja", "channel": "chan-ja",
            "title": "ja", "canonical_key": "ck-ja", "kind": "vod",
            "started_at": "2026-08-03T17:24:00Z",
        })
        archive_db.set_channel_language("twitch", "chan-ja", "ja")
        archive_db.enqueue_job("job-ja", "transcribe", "twitch", "vid-ja")
        monkeypatch.setattr(at, "_parakeet_ok", True)
        at._multi_tls.pin = ("cpu", "int8")
        try:
            stats = at._process_job(
                {"id": "job-ja", "platform": "twitch", "video_id": "vid-ja"})
        finally:
            at._multi_tls.pin = None
        assert stats["error"].startswith("ASR unsupported"), stats
        row = archive_db.query(
            "SELECT status, error FROM archive_jobs WHERE id='job-ja'")[0]
        assert row["status"] == "failed"
        assert row["error"].startswith("ASR unsupported")

        # --- (2) lane unavailable: same terminal shape, clean message ---
        archive_db.enqueue_job("job-lane", "transcribe", "twitch", "vid-lane")

        def _boom(lang):
            raise at._AsrLaneUnavailable(
                "ASR unavailable on the CPU slot: no sherpa-onnx")

        with patch.object(at, "_job_engine", side_effect=_boom):
            stats = at._process_job(
                {"id": "job-lane", "platform": "twitch", "video_id": "vid-lane"})
        assert stats["error"].startswith("ASR unavailable"), stats
        row = archive_db.query(
            "SELECT status, error FROM archive_jobs WHERE id='job-lane'")[0]
        assert row["status"] == "failed"
        assert row["error"].startswith("ASR unavailable")
    finally:
        for var, prev in (("VODRIP_ARCHIVE_DB", prev_db), ("VODRIP_APP_DATA", prev_app)):
            if prev is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = prev
        with archive_db._lock:
            archive_db._conn = None
            archive_db._schema_ready = False


def test_thread_cap_refusal_does_not_poison_the_cuda_flag(monkeypatch):
    """A thread-cap CONDITION is NOT a CUDA failure.

    Measured 2026-11-12: one load at 12:45 raised the CPU-thread-cap
    RuntimeError inside the CUDA try-block, `_parakeet_cuda_ok` latched to
    False for the whole process, and every later job in that child failed
    with the false message "no CUDA-enabled sherpa-onnx" — 8 of 14 transcribe
    rows in a 40-minute window. The limiter is now acquired OUTSIDE the CUDA
    try, so any failure from it propagates without touching the capability
    flag.

    CONTRACT MOVED 2026-11-15: the limiter no longer RAISES at all — it
    degrades to the width the box allows (owner order: "otimizar, nao parar";
    fifteen jobs had already died to that raise). The guard this test exists
    for is still real, so it is driven with a limiter that fails for its own
    reason, and a second arm pins the width helper the degradation goes
    through.
    """
    at._parakeet_ok = True
    at._parakeet_cuda_ok = True

    class _Refuse:
        def __enter__(self):
            raise RuntimeError(
                "transcription stage needs 8 CPU threads, but the current cap is 3; "
                "rebuild the worker plan"
            )

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(at, "transcription_cpu_limiter", lambda *a, **k: _Refuse())
    monkeypatch.setattr(at, "_parakeet_model_dir", lambda: Path("."))
    monkeypatch.setattr(at, "_prefault_model_files", lambda paths: None)
    monkeypatch.setattr(at, "_ensure_cuda_libs", lambda: None)

    with pytest.raises(RuntimeError, match="rebuild the worker plan"):
        at._load_parakeet("cuda")

    assert at._parakeet_cuda_ok is True, (
        "a failure from the limiter must not clear the CUDA capability flag"
    )


def test_the_limiter_degrades_to_the_live_budget_instead_of_failing():
    """THE OWNER'S RULE, as a test: a stage that cannot get its width RUNS SLOWER.

    "E PRA TU MANDAR OTIMIZAR, NAO PARAR. NUNCA PARAR." Fifteen transcribe jobs
    died to the old raise (see the audit's D1), so this arm drives the REAL
    limiter with a request above the live cap and asserts it enters, exits and
    leaves the counter clean — plus the helper's two edges: never above the
    request, never below one thread.
    """
    with patch.object(at, "_cpu_thread_budget", lambda: 3):
        with at.transcription_cpu_limiter(8):
            pass
        assert at._cpu_limiter_active == 0, "the slot must be released"

    assert at._cpu_limiter_width(8, 3) == 3
    assert at._cpu_limiter_width(2, 3) == 2, "a request under the cap is untouched"
    assert at._cpu_limiter_width(8, 0) == 1, "a stage always gets one thread"


def test_stale_plan_threads_are_reclamped_to_the_live_budget(monkeypatch):
    """A cached plan snapshot must degrade, not fail, when the live cap drops.

    The CPU-load band clamps `_cpu_thread_budget()` without re-planning, so a
    slot can hold `asr_threads=8` while the live cap is 3; the limiter then
    refused the load. `_parakeet_threads` re-clamps the cached value.
    """
    at._multi_tls.plan = (("cuda", "int8"),)
    at._multi_tls.asr_threads = 8
    monkeypatch.setattr(at, "_cpu_thread_budget", lambda: 3)
    try:
        assert at._parakeet_threads() == 2
    finally:
        at._multi_tls.plan = None
        at._multi_tls.asr_threads = None


def test_plan_leaves_a_slot_for_the_concurrent_pull():
    """A stage must not ask for the WHOLE budget while a pull holds one slot.

    MEASURED 2026-11-12: `download_1` held one limiter slot for a whole
    download and `transcribe_0` sat in `transcription_cpu_limiter` ->
    `vad_speech_seconds` for 20+ minutes. The wait is UNBOUNDED there: the
    re-check raises only on `requested > limit`, and a stage that asked for
    exactly `limit` fails that test forever. The plan therefore leaves one
    slot for the pull.
    """
    at._multi_tls.asr_threads = None
    at._multi_tls.plan = None
    import types
    with patch.object(at, "_cpu_thread_budget", lambda: 4):
        # single lane, budget 4 -> 3 threads (one slot reserved for the pull)
        n = at._plan_thread_count((("cuda", "int8"),))
        assert n == 3, f"expected 3 threads with budget 4 and 1 lane, got {n}"
    with patch.object(at, "_cpu_thread_budget", lambda: 8):
        n2 = at._plan_thread_count((("cuda", "int8"),))
        assert n2 == 7, f"expected 7 threads with budget 8 and 1 lane, got {n2}"
        n3 = at._plan_thread_count((("cuda", "int8"), ("cpu", "int8")))
        assert n3 == 3, f"two lanes must still leave the slot, got {n3}"


def test_a_pull_holding_a_slot_does_not_block_the_vad_stage():
    """The deadlock, end to end over the real limiter.

    One thread holds a slot (the pull) while a second thread enters the
    limiter with the VAD weight. Before the reservation the VAD weight WAS
    the whole budget, so the second `with` block never returned.
    """
    import threading

    at._multi_tls.plan = None
    at._multi_tls.asr_threads = None
    with patch.object(at, "_cpu_thread_budget", lambda: 4):
        vad_weight = at._vad_thread_count()
        assert vad_weight < 4, (
            f"the VAD weight must leave room for the pull's slot, got {vad_weight}"
        )
        held = threading.Event()
        release = threading.Event()

        def pull():
            with at.transcription_cpu_limiter(1):
                held.set()
                release.wait(timeout=10)

        t = threading.Thread(target=pull, daemon=True)
        t.start()
        assert held.wait(timeout=5), "the pull never acquired its slot"
        entered = threading.Event()

        def vad():
            with at.transcription_cpu_limiter(vad_weight):
                entered.set()

        v = threading.Thread(target=vad, daemon=True)
        v.start()
        got = entered.wait(timeout=5)
        release.set()
        t.join(timeout=5)
        v.join(timeout=5)
        assert got, (
            "the VAD stage deadlocked behind the pull's slot — this is the "
            "20-minute stall measured on 2026-11-12"
        )
