# Split-Runtime Install — light base, opt-in ASR runtime

Status: **implemented and measured 2026-10-15** (branch `main`, app version 1.0.53).
This file replaces guessing with the measurements behind the split; the code
references are exact so the numbers can be re-derived.

## Why

The owner directive: the app has real users now, so releases must land working,
and the install must stay light — nothing heavy until the user agrees.

## What the base bundle is (measured)

| | files | size |
|---|---|---|
| before (committed `vod-rip.spec`) | 19 214 | **1 210.9 MB** |
| after (this change) | 6 833 | **199.0 MB** |

-83.6% / 6.1x smaller. Build: `pyinstaller vod-rip.spec --noconfirm` (same
command `npm run build-dist` uses), measured on the produced `dist/VOD-RIP`
tree, work/dist paths redirected to H: so C: was not touched.

### Where the 1 GB actually came from (not a guess)

The committed spec already excluded `torch`, `sherpa_onnx`, `ctranslate2`,
`onnxruntime`, `panns_inference`, `silero_vad`, `tokenizers` — and those
exclusions worked (their PyInstaller hooks never ran). The leak was the
**transitive** closure, traced from `build/VOD-RIP/xref-VOD-RIP.html` of the
pre-fix build (modulegraph follows imports inside functions, so lazy imports
still enter the graph):

```text
services.archive_transcribe
  -> huggingface_hub
     -> huggingface_hub._webhooks_server   (experimental HF Spaces feature)
        -> gradio -> gradio.pipelines -> transformers
           -> torchvision / torchao / timm / datasets / accelerate / faiss
           -> soynlp / babel / spacy / thinc / blis / srsly / cv2 / av
           -> pandas / pyarrow / skimage (gradio + fsspec.arrow + tqdm.std)
  torch's own DLLs additionally rode in through PyInstaller's binary
  dependency analysis of torchvision/_C.pyd (libtorch_cpu.dll alone is 241 MB).

services.archive_transcribe -> services.archive_events -> librosa
  -> sklearn / numba / llvmlite / soynlp
```

Every one of those is a *function-level* import in `backend/` (e.g.
`archive_transcribe.py:216 import torch`, inside `_torch_cuda_vram`), or is
never imported by the base at all — which is why excluding them changes no
behaviour: the app degrades exactly as it already did for `torch` & friends.

### What changed

`vod-rip.spec` — the base spec's `excludes` list now also names the
transitive majors (`huggingface_hub._webhooks_server`, `gradio`,
`transformers`, `datasets`, `accelerate`, `torchvision`, `torchao`, `timm`,
`faiss`, `librosa`, `soynlp`, `pandas`, `pyarrow`, `sklearn`, `numba`,
`llvmlite`, `spacy`, `cv2`, `av`, `babel`). One list addition; nothing else
in the build moved.

The heavy stack itself is unchanged and still shipped — as the **optional**
runtime: `vod-rip-asr.spec` + `backend/asr_worker.py` -> `VOD-RIP-ASR.exe`.

## The opt-in install flow

```text
Inno Setup (installer/installer.iss)
  [Types]  light (DEFAULT) | full
  [Components] asr -> Types: full   (so it starts UNCHECKED by default)
  [Files]  ..\scripts\install-asr-runtime.ps1  Components: asr
  [Run]    powershell ... install-asr-runtime.ps1  Components: asr
```

- Light install: only `staging\*` (the base bundle). Nothing heavy.
- Full install (or ticking the ASR box on the components page): the script
  runs during setup and installs the runtime.

`scripts/install-asr-runtime.ps1` mirrors the app's own contract
(`backend/services/asr_runtime.py`), so an installer-installed runtime is
byte-for-byte what the app expects:

1. manifest fetched over **HTTPS** (plain HTTP refused; test-switch
   `-AllowLocalFile` exists for offline verification only and is not used by
   the installer); same URL default as the app, honouring
   `VODRIP_ASR_RUNTIME_MANIFEST_URL` for private mirrors.
2. manifest schema validated: `version`, `executable`, `archive_url`,
   `archive_sha256`, per-file `files` checksum map.
3. archive sha256 verified **before** extraction.
4. every extracted file is hashed while being written and compared;
   unlisted members, absolute paths, drive prefixes and `..` are refused.
5. writes the `.runtime.json` marker (`{"version","executable"}`) that
   `runtime_available()` looks for; destination swap is all-or-nothing.
6. installs to the user's AI-models folder when settings.json has
   `whisper_model_cache`, otherwise `%LOCALAPPDATA%\VOD.RIP\asr-runtime`;
   only in that fallback case is `VODRIP_ASR_RUNTIME_DIR` pinned at User
   scope (the env var the app reads). No elevation, no `pip`.
7. Inno's uninstall removes the pinned env var and the payload when the
   component was installed (the shipped script is the marker for that).

The in-app path is unchanged and still available: `POST /api/asr/runtime`
(`routers/system.py::install_asr_runtime`) downloads, verifies and extracts
the same archive through `services/asr_runtime.py`. A failed opt-in install
never blocks the base install.

## Building the pieces

```powershell
# base bundle (light) - work/dist/TMP on H:, then install to H:
powershell -ExecutionPolicy Bypass -File scripts\build-install.ps1

# optional ASR runtime: pyinstaller + stage + zip + sha256 manifest
powershell -ExecutionPolicy Bypass -File scripts\build-asr-runtime.ps1 -Version 1.0.53
```

`scripts/build-asr-runtime.ps1` chains the existing primitives:
`pyinstaller vod-rip-asr.spec --clean --noconfirm`,
`node scripts/deploy-asr-runtime.mjs` (stages
`dist/runtimes/asr/<version>/`), `Compress-Archive` to
`release/VOD-RIP-ASR-<version>-win-x64.zip`, then
`node scripts/write-asr-runtime-manifest.mjs <version>` (per-file sha256 +
archive sha256 — the manifest the installer script verifies against). It
needs the `+cuda` wheel installed (`backend/requirements-gpu.txt`, as the CI
"Install GPU ASR runtime deps" step does); without it the runtime still
builds but degrades to the onnxruntime CPU EP.

## Proof performed (2026-10-15, all on H:)

- **size**: 1 210.9 MB / 19 214 files -> 199.0 MB / 6 833 files (same
  `pyinstaller vod-rip.spec`, before/after the excludes).
- **hook evidence**: heavy-stack hooks processed by PyInstaller 14 -> 0.
- **boot without the runtime**: `VOD-RIP.exe` (lean bundle) booted in 2.7 s,
  `/api/info` -> `desktop=true`, version 1.0.53; `/api/settings` -> OK;
  `/api/asr/runtime` -> `installed=false` (no crash — the negative test is
  the default state).
- **red arm for the smoke harness**: a copy of the bundle with
  `_internal/python311.dll` overwritten did NOT boot (harness detects a
  broken bundle; the pristine copy beside it did).
- **red arms for the install script** (fake runtime + real manifests):
  tampered file -> checksum mismatch refused; unlisted archive member
  refused; zip-slip member refused; plain-HTTP manifest refused; happy path
  installs + writes the marker; re-run is a no-op.
- **installer end-to-end** (compiled with ISCC, dummy staging):
  `/TYPE=light /SILENT` installs the app WITHOUT
  `scripts/install-asr-runtime.ps1`; `/TYPE=full /SILENT` installs it and
  runs it (transcript on disk shows the download attempt). Both uninstall
  clean; no env vars or payload left behind.

## The optional ASR runtime bundle (measured 2026-11-07)

Building the runtime as the committed `vod-rip-asr.spec` stood produced
**8 850 MB / 24 851 files** (measured 2026-10-15 by running
`pyinstaller vod-rip-asr.spec`; the artifact was deleted again to free H:).
The same transitive leak inflated it: `asr_hidden_imports()` pulls
`services.archive_transcribe`, whose `huggingface_hub` ->
`_webhooks_server` -> `gradio` -> `transformers` chain drags in the entire
training/inference stack the runtime never uses.

The same excludes were therefore added to `vod-rip-asr.spec`, keeping
everything the runtime actually imports (`torch`, `torchaudio`,
`sherpa_onnx`, `ctranslate2`, `onnxruntime`, `panns_inference`,
`silero_vad`, `librosa` + `numba`/`llvmlite`/`sklearn`, `scipy`,
`matplotlib`, `soundfile`). Evidence that the chain is cut: the
`hook-torch.py` hook runs (correct - the runtime needs torch) while
`hook-gradio`, `hook-transformers`, `hook-torchvision` and `hook-spacy` run
**0** times.

**Measured post-fix size (2026-11-07, this box): 8 247.1 MB / 5 582 files**,
built with `py -3 -m PyInstaller vod-rip-asr.spec --clean --noconfirm`
(230 s wall, exit 0; PyInstaller 6.21.0, Python 3.11.8, torch 2.7.0+cu128,
sherpa-onnx 1.13.4+cuda12.cudnn9). The nvidia cu12 DLLs, the sherpa-onnx
ORT+CUDA providers and torch dominate the bytes; the excludes took the file
count from 24 851 to 5 582.

### The frozen runtime actually runs (measured 2026-11-07)

`dist/VOD-RIP-ASR/VOD-RIP-ASR.exe --health` is the smoke gate (exit 0 only
when all seven engine modules import). What it caught, in order:

1. `matplotlib` was excluded, but `panns_inference/inference.py:5` does
   `import matplotlib.pyplot` at module scope -> after the first successful
   build the frozen exe exited **1** with
   `"panns_inference": "missing: ModuleNotFoundError: No module named
   'matplotlib'"` and `"status": "degraded"`. The events stage (default ON)
   could never load.
2. `scipy` was excluded, but `librosa/core/audio.py:13` does `import scipy`
   at module scope and `archive_events.detect_events` calls
   `librosa.resample` for the 16k->32k SED conversion. The analysis TOC
   listed `librosa.core.audio` but not `scipy`; with scipy blocked by an
   import hook the call raises `ImportError` (reproduced).

Both excludes were removed from `vod-rip-asr.spec`; the rebuilt bundle's
executable archive lists `matplotlib.pyplot`, `scipy` and `scipy.signal`
(`pyi-archive_viewer -l -r`), and with the labels CSV in place the smoke
gate prints:

```json
{"cuda": true, "modules": {"ctranslate2": "4.8.1", "onnxruntime": "1.30.0",
 "panns_inference": "0.1.0", "sherpa_onnx": "1.13.4+cuda12.cudnn9",
 "silero_vad": "present", "torch": "2.7.0+cu128",
 "torchaudio": "2.7.0+cu128"}, "status": "ok"}
```

exit 0. `--serve --port <p>` + one POST of 1 s of float32 silence also
answers `{"text": "", "lang": null}`, which proves the bundled
`silero_vad/data/silero_vad.jit` resolves through `importlib.resources`
inside the frozen tree (a broken resource path surfaces as HTTP 503).

The PANNs label table is still an environment asset, not a bundle asset:
`panns_inference/config.py` downloads `~/panns_data/class_labels_indices.csv`
with `wget`, so on a Windows box without wget (and without a pre-seeded
file) the **import** raises `FileNotFoundError`, in dev and frozen alike.
That is why the measurement above ran the exe with `USERPROFILE` pointed at a
temp home holding that CSV and the release step seeds `$HOME/panns_data` with
`curl.exe` - both isolate bundle contents from the missing downloaded asset.
A packaged user needs the CSV written by the app (or a bundled copy) before
the events stage can ever load.

The regression is also guarded without building anything:
`backend/tests/test_asr_spec_excludes.py` parses `vod-rip-asr.spec`'s
`excludes` list and every ASR engine's module-scope imports, so re-adding
`matplotlib`, `scipy` or any future module-scope dependency is RED in
`pytest` (verified: re-adding both fails with
`vod-rip-asr.spec excludes modules the ASR runtime imports on load: ...`).

## Not proven here / follow-ups

- The `VOD-RIP-ASR.exe` runtime **was** built and measured twice on
  2026-11-07 (see the section above); the produced `dist/VOD-RIP-ASR/` is
  8 247.1 MB / 5 582 files and passes `--health` (exit 0). The release
  workflow runs the same `--health` gate after building (see
  `release.yml`, "Smoke-test the ASR runtime bundle"), so a future spec edit
  that drops an engine module fails CI instead of shipping.
- The events stage's class-label CSV (`~/panns_data/class_labels_indices.csv`)
  is still only obtainable through `wget` inside the `panns_inference` wheel;
  on Windows that download never happens. `--health` does not cover it (see
  the smoke note above) - seed it from the app or bundle the 24 KB CSV.
- No real runtime archive was downloaded end-to-end (the release asset does
  not exist yet for this version). The download path is the same code the app
  already uses (`asr_runtime.ensure_runtime`, covered by
  `backend/tests/test_asr_runtime_status.py`), and the installer script was
  proven against local manifests/archives including tamper arms.
- Version pinning between app build and runtime archive is a release-process
  guarantee (same tag builds both); neither the app nor the installer script
  hard-fails on a version mismatch — both log it. Make it a fail-closed
  check if the owner wants that.
