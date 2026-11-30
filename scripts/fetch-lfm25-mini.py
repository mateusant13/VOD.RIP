#!/usr/bin/env python
"""Fetch the LFM 2.5 mini stand-in GGUF to H: with a verified sha256.

There is no official "LFM 2.5 mini": the published on-device model is
``LiquidAI/LFM2.5-1.2B-Instruct-GGUF``. Pinned file, revision and digest came
from the primary sources:

* https://huggingface.co/LiquidAI/LFM2.5-1.2B-Instruct-GGUF
* https://huggingface.co/LiquidAI/LFM2.5-1.2B-Instruct-GGUF/resolve/main/LFM2.5-1.2B-Instruct-Q4_K_M.gguf
* https://docs.liquid.ai/lfm/models/lfm25-1.2b-instruct
* https://docs.liquid.ai/deployment/on-device/llama-cpp

Runtime: llama.cpp OpenAI-compatible server, e.g.
``llama serve -m H:/VOD.RIP-models/lfm25-mini/LFM2.5-1.2B-Instruct-Q4_K_M.gguf
-c 4096 -ngl 99 --temp 0.1 --top-k 50 --repeat-penalty 1.05`` (port 9931).
Do NOT use transformers here: the installed 5.15.0 predates the documented
5.23.0; ONNX needs lfm2-infer.

Every byte this script writes stays on H:. HF caches and scratch dirs are
redirected before huggingface_hub (or tempfile) is imported, and the resolved
destination's drive is checked. This lane implements the fetcher only; it
does not download the model.
"""
from __future__ import annotations

import os
from pathlib import Path

_H_MODELS = Path("H:/VOD.RIP-models")
_H_SCRATCH = Path("H:/VOD.RIP-data/tmp/hf-lfm25")
_HF_HOME = _H_MODELS / ".hf-home"
for _dir in (_H_MODELS, _HF_HOME / "hub", _HF_HOME / "xet", _H_SCRATCH):
    _dir.mkdir(parents=True, exist_ok=True)
for _key, _value in (
    ("HF_HOME", str(_HF_HOME)),
    ("HF_HUB_CACHE", str(_HF_HOME / "hub")),
    ("HF_XET_CACHE", str(_HF_HOME / "xet")),
    ("TMPDIR", str(_H_SCRATCH)),
    ("TEMP", str(_H_SCRATCH)),
    ("TMP", str(_H_SCRATCH)),
):
    os.environ[_key] = str(_value)

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402

REPO_ID = "LiquidAI/LFM2.5-1.2B-Instruct-GGUF"
REVISION = "8ed288026e23958ad9dfa92d53ed773a8eee7125"
GGUF_FILE = "LFM2.5-1.2B-Instruct-Q4_K_M.gguf"
EXPECTED_SIZE = 730_895_168
EXPECTED_SHA256 = "b1b3de114215d9507409a662a501a631095a479a419584e8a2ded6304b19b4f5"
DEFAULT_DEST = _H_MODELS / "lfm25-mini"

RC_OK = 0
RC_PATH = 2
RC_INTEGRITY = 3
RC_NETWORK = 4


class FetchError(RuntimeError):
    def __init__(self, reason: str, rc: int, detail: str = ""):
        self.reason = reason
        self.rc = rc
        super().__init__(f"{reason}{': ' + detail if detail else ''}")


def dest_dir() -> Path:
    raw = os.environ.get("VODRIP_LFM_DIR", "").strip() or str(DEFAULT_DEST)
    path = Path(raw).expanduser().resolve(strict=False)
    if path.drive.lower() != "h:":
        raise FetchError("refusing-non-H-destination", RC_PATH, str(path))
    return path


def verify(path: Path) -> str:
    if not path.is_file():
        raise FetchError("gguf-missing", RC_INTEGRITY, str(path))
    actual_size = path.stat().st_size
    if actual_size != EXPECTED_SIZE:
        raise FetchError(
            "size-mismatch", RC_INTEGRITY, f"{actual_size} != {EXPECTED_SIZE}"
        )
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    if actual != EXPECTED_SHA256:
        raise FetchError("sha256-mismatch", RC_INTEGRITY, f"{actual} != {EXPECTED_SHA256}")
    (path.parent / (path.name + ".sha256")).write_text(
        f"{EXPECTED_SHA256}  {path.name}\n", encoding="ascii"
    )
    return actual


def download(force: bool = False) -> dict:
    dest = dest_dir()
    dest.mkdir(parents=True, exist_ok=True)
    try:
        from huggingface_hub import hf_hub_download
    except ImportError as exc:
        raise FetchError("huggingface-hub-missing", RC_NETWORK, str(exc)) from exc
    try:
        downloaded = Path(
            hf_hub_download(
                repo_id=REPO_ID,
                filename=GGUF_FILE,
                revision=REVISION,
                local_dir=str(dest),
                cache_dir=str(_HF_HOME / "hub"),
                force_download=force,
            )
        )
    except Exception as exc:
        raise FetchError("download-failed", RC_NETWORK, f"{type(exc).__name__}: {exc}") from exc
    sha256 = verify(downloaded)
    return {
        "status": "ok",
        "repo_id": REPO_ID,
        "revision": REVISION,
        "model_id": REPO_ID,
        "file": str(downloaded),
        "size": EXPECTED_SIZE,
        "sha256": sha256,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true", help="hash the existing GGUF, no network")
    parser.add_argument("--force", action="store_true", help="redownload even if cached")
    parser.add_argument("--json", action="store_true", help="machine-readable receipt")
    args = parser.parse_args(argv)
    try:
        if args.verify_only:
            path = dest_dir() / GGUF_FILE
            receipt = {
                "status": "ok",
                "file": str(path),
                "size": EXPECTED_SIZE,
                "sha256": verify(path),
            }
        else:
            receipt = download(force=args.force)
    except FetchError as exc:
        print(json.dumps({"status": "CANNOT-MEASURE", "reason": exc.reason, "detail": str(exc)}))
        return exc.rc
    if args.json:
        print(json.dumps(receipt, sort_keys=True))
    else:
        print(f"ok {receipt['file']} sha256={receipt['sha256']} size={receipt['size']}")
    return RC_OK


if __name__ == "__main__":
    sys.exit(main())
