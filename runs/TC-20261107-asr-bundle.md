# TC-20261107 — the ASR runtime bundle

The packaged worker (`dist/VOD-RIP-ASR/VOD-RIP-ASR.exe`) is what the shipped product runs the
events stage in. `--health` is its own self-report; before today it exited **1** with
`status: degraded`.

## Three independent faults, all measured on the built bundle

1. **`matplotlib` and `scipy` were in the spec's `excludes`, and both are imported at module
   scope** by engines the ASR runtime loads:
   - `panns_inference/inference.py` → `import matplotlib.pyplot` → `panns_inference: missing:
     ModuleNotFoundError: No module named 'matplotlib'`, so the events stage (default **ON**)
     could never load.
   - `librosa/core/audio.py` → `import scipy`, and `archive_events.detect_events` calls
     `librosa.resample` for the 16 k → 32 k SED conversion.
   The build log shows nothing: PyInstaller collects both packages happily and only the excludes
   strip their dependencies.

2. **`services/photon_runner.py` was not collected.** `photon_asr` resolves it as
   `Path(__file__).resolve().parent / "photon_runner.py"`, which inside an onedir bundle is
   `<_MEIPASS>/services/`, so the sidecar was absent and `photon_asr.available()` was silently
   `False` even with the user's Photon venv installed. Now a `datas` entry into `services`.

3. **`~/panns_data` was a dangling directory junction** —
   `C:\Users\Administrador\panns_data → \\?\I:\VOD.RIP-cache\panns_data`, target deleted.
   `os.path.lexists` True, `os.path.exists` False, so every `mkdir` PANNs runs at import raised
   WinError 183 *"cannot create a file when that file already exists"* **for a path that does not
   exist**. Target recreated (`I:\VOD.RIP-cache\panns_data`, 57.3 GB free on I:); junction resolves.
   Then PANNs' own bootstrap failed on **`wget`**, which does not exist on Windows
   (`'wget' não é reconhecido`, then `FileNotFoundError` on `class_labels_indices.csv`).

## Fixes landed

| file | change |
|---|---|
| `vod-rip-asr.spec` | matplotlib/scipy removed from `excludes` with the failing import named in the comment; `photon_runner.py` data entry |
| `backend/tests/test_asr_spec_excludes.py` | parses the spec's own `Analysis(...)` keywords and every engine's **module-scope** imports, so re-adding either exclude is RED before a bundle exists; a second test pins the photon sidecar datum. 2 passed |
| `backend/services/panns_import.py` | `import_panns()`: scoped `os.mkdir`/`os.makedirs` guard for the import-time directory creation, and the AudioSet label CSV fetched with `urllib` instead of `wget` (14 675 B, header `index,mid,display_name`) |

## Verified

- `import_panns()` → `SoundEventDetection` present, **3.1 s**, on this box.
- Suite selection `governor or gpu or vram or transcribe or prefetch`: **246 passed, 1 skipped**.
- **Rebuild + `--health` on the fresh bundle: `build rc=0`, `health exit 0`** —
  `{"cuda": true, "modules": {"ctranslate2": "4.8.1", "onnxruntime": "1.30.0",
  "panns_inference": "0.1.0", "sherpa_onnx": "1.13.4+cuda12.cudnn9", "silero_vad": "present",
  "torch": "2.7.0+cu128", "torchaudio": "2.7.0+cu128"}, "status": "ok"}`. All seven engine modules
  import inside the frozen worker; before today the same command exited 1 with
  `panns_inference: missing` and `status: degraded`.

## Open

- The `~/panns_data` junction is an environment repair, not code: any box that ran a lane which
  redirected the model cache can carry the same dangling junction. `panns_import` survives it, but
  the repair itself is manual.
