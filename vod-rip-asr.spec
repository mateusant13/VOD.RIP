# -*- mode: python ; coding: utf-8 -*-
"""
VOD.RIP — PyInstaller spec for the optional ASR RUNTIME (``VOD-RIP-ASR.exe``).

Builds the on-device archive-transcription runtime as a SEPARATE onedir bundle
so the base ``VOD-RIP.exe`` never imports torch / sherpa-onnx. The spec keeps
the same helpers as the base spec (``spec_helpers``) but ADDS the heavy ASR
stack: ``asr_gpu_binaries`` (sherpa-onnx ORT + CUDA providers, ctranslate2,
nvidia cu12 runtime libs), ``silero_vad_datas`` (VAD weights) and
``asr_hidden_imports`` (torch/sherpa/ctranslate2/onnxruntime/panns/silero plus
the archive-worker graph).

Entry point: ``backend/asr_worker.py`` — a minimal launcher exposing
``--health``, ``--archive-worker`` and ``--transcribe-worker`` (the supervised
resident child dispatch). The main app finds this exe under a versioned runtime
directory and spawns it; see ``scripts/deploy-asr-runtime.mjs``.

Windows-only in practice (the worker is spawned by the Windows GUI app), but the
spec is platform-agnostic like ``vod-rip.spec``.

    .venv/Scripts/python.exe -m PyInstaller vod-rip-asr.spec --clean --noconfirm
"""

import os
import sys
from pathlib import Path

# PyInstaller injects SPECPATH (the spec file's own directory) into the spec
# namespace; __file__ is NOT defined there. Keeping the import anchored to
# SPECPATH makes the build independent of the launch CWD.
_SPEC_DIR = Path(SPECPATH)
if str(_SPEC_DIR) not in sys.path:
    sys.path.insert(0, str(_SPEC_DIR))

import spec_helpers as H  # noqa: E402

_IS_WIN = H.IS_WIN
_ICON_ICO = H.ICON_ICO
_spec_version = H.spec_version()


def _hookspath():
    hooks = H.BUILD_DIR / "hooks"
    return [str(hooks)] if hooks.is_dir() else []


block_cipher = None

a = Analysis(
    [
        str(H.BACKEND_DIR / "asr_worker.py"),
    ],
    pathex=[str(H.BACKEND_DIR)],
    # ffmpeg/ffprobe are bundled so the worker can decode audio without a
    # system install; the heavy ASR stack (sherpa-onnx ORT + CUDA providers,
    # ctranslate2 native libs, nvidia cu12 runtime DLLs) is what makes this
    # runtime "heavy" relative to the base app.
    binaries=H.ffmpeg_binaries() + H.asr_gpu_binaries(),
    # photon_runner.py is the sidecar script services.photon_asr spawns with
    # the user's own Photon venv interpreter. It is resolved as
    # Path(__file__).resolve().parent / "photon_runner.py", and inside an
    # onedir bundle __file__ is <_MEIPASS>/services/photon_asr.pyc — so the
    # script has to sit next to it or photon_asr.available() is silently False
    # in the frozen worker even when the venv is installed.
    datas=H.silero_vad_datas()
    + [(str(H.BACKEND_DIR / "services" / "photon_runner.py"), "services")],
    hiddenimports=H.asr_hidden_imports(),
    hookspath=_hookspath(),
    runtime_hooks=[],
    excludes=[
        "tkinter.test",
        "tkinter.tix",
        "test",
        "django",
        "flask",
        "tornado",
        "boto3",
        "botocore",
        # matplotlib and scipy are REQUIRED here, unlike in the base spec:
        #   * panns_inference/inference.py:5 does `import matplotlib.pyplot` at
        #     MODULE scope, so excluding matplotlib made
        #     `import panns_inference` die in the frozen bundle — measured
        #     2026-11-07: `VOD-RIP-ASR.exe --health` exited 1 with
        #     "panns_inference: missing: ModuleNotFoundError: No module named
        #     'matplotlib'". Events (archive_events._sed_model, default ON)
        #     never loaded, and --health reported "degraded".
        #   * librosa/core/audio.py:13 does `import scipy` at module scope and
        #     archive_events.detect_events calls librosa.resample for the
        #     16k->32k SED conversion; with scipy excluded the TOC listed
        #     librosa.core.audio but not scipy and that call raised ImportError.
        # numpy is REQUIRED here (torch / sherpa / onnxruntime / silero), so it
        # is deliberately NOT excluded.
        "pandas",
        # Measured 2026-10-15: without these the runtime bundle was 8 850 MB.
        # They arrive only through the same transitive chain the base spec
        # documents (services.archive_transcribe -> huggingface_hub ->
        # huggingface_hub._webhooks_server -> gradio -> transformers -> ...),
        # and nothing in backend/ imports them for ASR. Everything the runtime
        # actually needs stays: torch, torchaudio, sherpa_onnx, ctranslate2,
        # onnxruntime, panns_inference, silero_vad, librosa (+ numba/llvmlite/
        # sklearn), scipy, matplotlib (module-scope import inside
        # panns_inference), soundfile.
        "huggingface_hub._webhooks_server",
        "gradio",
        "transformers",
        "datasets",
        "accelerate",
        "torchvision",
        "torchao",
        "timm",
        "faiss",
        "soynlp",
        "pyarrow",
        "spacy",
        "cv2",
        "av",
        "babel",
        "skimage",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    # noarchive=False, measured 2026-11-05: it does NOT make staging simpler -
    # it only skips the PYZ and writes every pure-Python module to disk as its
    # own `.pyc`. Probe on this box with the same PyInstaller:
    #   noarchive=False ->  16 files,   0 `.pyc`
    #   noarchive=True  -> 305 files, 290 `.pyc`   (19x the layout, same code)
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

_exe_kwargs = dict(
    exclude_binaries=True,
    name="VOD-RIP-ASR",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # console=True is required: the base app captures stdout when it runs
    # `VOD-RIP-ASR.exe --health` to parse the JSON status, and the worker
    # supervisor + child tee their logs to stdout.
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
if _IS_WIN and _ICON_ICO.is_file():
    _exe_kwargs["icon"] = str(_ICON_ICO)
    # Windows version resource, generated from the single source of truth so
    # FileVersion / ProductName stay consistent with the base app.
    _vr = H.win_version_resource(
        "VOD-RIP-ASR",
        "VOD.RIP — ASR transcription runtime",
    )
    if _vr is not None:
        _exe_kwargs["version"] = _vr

exe = EXE(pyz, a.scripts, [], **_exe_kwargs)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="VOD-RIP-ASR",
)
