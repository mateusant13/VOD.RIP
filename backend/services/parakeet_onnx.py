"""Parakeet Redux through onnxruntime - the Sotto pipeline, ported.

WHY THIS MODULE EXISTS (owner decision 2026-10-27: "manda o vodrip implementar
essa melhora de transcricao igual o sotto faz"). The sherpa-onnx engine stays the
guaranteed path; this module adds the engine Sotto runs, because the two do not
produce the same TEXT:

* the model is ``moondream/parakeet-redux`` in its ONNX int4 export
  (``encoder-model.onnx`` / ``decoder_joint-model.onnx`` / ``preprocessor.onnx``
  / ``vad-model.onnx``), not the sherpa ``nemo_transducer`` export of the same
  base model. Same weights, different export and different decoder code;
* the decoder is the greedy token-and-duration transducer loop Photon uses, and
  its token DURATIONS are what make word timestamps possible without a second
  pass;
* segmentation is the model's OWN VAD head: speech regions, pauses >= 0.2 s, cuts
  at the middle of the last pause inside a 30 s window, then sentence segments at
  ``.?!``. sherpa path merged VAD regions into 60 s chunks and emitted ONE
  segment per chunk (``archive_transcribe._plan_chunks``), which is why VOD.RIP
  transcripts were long blocks instead of sentences.

Provenance: the behaviour below is ported from, and cites,
``H:\\sotto\\worker\\models\\parakeet-redux-onnx-int4\\transcribe.py`` (pipeline)
and ``H:\\sotto\\worker\\_prefix_audioflag.py`` (:1692 provider probe, :1785
line-breaking constants). The file is NOT copied: this repo has its own layout,
its own provider policy and its own tests.

THE RUNTIME PIN THAT MATTERS (measured on this host, 2026-10-27): onnxruntime
1.30.0 with ``CUDAExecutionProvider`` available and CUDA 12 DLLs resolvable.
ORT 1.31 - what ``pip install onnxruntime-gpu`` gives today - asks for CUDA 13
DLLs whose Windows wheels do not build, and the failure mode is SILENT: the
session is created, ``get_providers()`` answers CPU, and the run reports success.
So this module never trusts ``get_available_providers()``; it reads
``session.get_providers()`` for EVERY session, and when CUDA was asked for
explicitly it REFUSES instead of computing on CPU.

Public interface (deliberately small):

    resolve_providers("auto" | "cuda" | "cpu")  -> ProviderPlan
    ParakeetOnnx(model_dir=None, providers="auto").transcribe(pcm) -> dict
    transcribe_file(path, providers="auto") -> dict
    ProviderUnavailable            # explicit CUDA that could not load

The returned dict carries ``text``, ``segments`` (sentence-level, word-timed),
``paragraphs`` (readable groups) and ``providers`` (what each session reported).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import unicodedata
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

import numpy as np

from services import hidden_spawn

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants - the same numbers Sotto runs. Each one names its source.
# ---------------------------------------------------------------------------

SAMPLE_RATE = 16_000

# transcribe.py:32-39
SEGMENT_SECONDS = 30.0        # hard cap on one decode window
MIN_PAUSE_SECONDS = 0.2       # a gap at least this long may carry a cut
MIN_SEGMENT_SECONDS = 1.0     # never cut before this much audio has accumulated
BLOCK_SECONDS = 120.0         # VAD runs on blocks of at most this length
MIN_FEATURE_SAMPLES = 320     # 20 ms at 16 kHz - shorter input cannot be featurised
PAUSE_EPSILON = 1e-6
SPEECH_THRESHOLD = 0.5        # VAD probability that counts as speech
MIN_SPEECH_SECONDS = 0.1      # drop VAD regions shorter than this
MIN_GAP_SECONDS = 0.1         # merge speech regions separated by less than this
SKIP_PIECES = {"<unk>", "<pad>", "<blk>"}

MODEL_DIR_NAME = "parakeet-redux-onnx-int4"
MODEL_FILES = ("encoder-model.onnx", "decoder_joint-model.onnx",
               "preprocessor.onnx", "vad-model.onnx", "vocab.txt", "config.json")

PROVIDER_ALIASES = {
    "cpu": "CPUExecutionProvider",
    "cuda": "CUDAExecutionProvider",
    "gpu": "CUDAExecutionProvider",
}
CPU = "CPUExecutionProvider"
CUDA = "CUDAExecutionProvider"


def default_threads() -> int:
    """Physical cores, capped at 8; `PARAKEET_THREADS` overrides.

    ONNX Runtime's own default is every logical CPU, which oversubscribes the memory-bound encoder on
    a hybrid part (P-cores + E-cores) - measured up to an order of magnitude slower than the same run
    with the count capped.
    """
    raw = os.environ.get("PARAKEET_THREADS", "").strip()
    if raw:
        try:
            if int(raw) > 0:
                return int(raw)
        except ValueError:
            logger.debug("parakeet_onnx: swallowed in a best-effort path", exc_info=True)
    if os.name != "nt":
        return max(1, min(os.cpu_count() or 1, 8))
    try:
        import ctypes
        from ctypes import wintypes

        class Entry(ctypes.Structure):
            _fields_ = [("Relationship", wintypes.DWORD), ("Size", wintypes.DWORD),
                        ("Data", ctypes.c_byte * 256)]

        kernel32 = ctypes.windll.kernel32
        length = wintypes.DWORD(0)
        kernel32.GetLogicalProcessorInformationEx(0, None, ctypes.byref(length))
        buffer = ctypes.create_string_buffer(length.value)
        if not kernel32.GetLogicalProcessorInformationEx(0, buffer, ctypes.byref(length)):
            raise OSError("GetLogicalProcessorInformationEx")
        cores, offset = 0, 0
        while offset < length.value:
            cores += 1
            offset += ctypes.cast(ctypes.byref(buffer, offset), ctypes.POINTER(Entry)).contents.Size
        return max(1, min(cores, 8))
    except Exception:  # noqa: BLE001 - a thread count is not worth failing a transcription over
        return max(1, min((os.cpu_count() or 2) // 2, 8))


class ProviderUnavailable(RuntimeError):
    """CUDA was requested explicitly and a session did not get it.

    Raised instead of silently computing on CPU: the whole point of naming a
    provider is to be able to tell whether the run used it.
    """


class ModelMissing(RuntimeError):
    """No ONNX export at the resolved model dir."""


# ---------------------------------------------------------------------------
# Provider policy
# ---------------------------------------------------------------------------

@dataclass
class ProviderPlan:
    """The providers a run is ALLOWED to use, and why."""

    requested: str
    providers: list[str]
    available: list[str]
    explicit: bool
    note: str = ""
    session_report: dict[str, list[str]] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "requested": self.requested,
            "providers": list(self.providers),
            "available": list(self.available),
            "explicit": self.explicit,
            "note": self.note,
            "session_report": {k: list(v) for k, v in self.session_report.items()},
        }


def _normalise_requested(requested: Any) -> tuple[list[str], bool]:
    if requested is None:
        return [CUDA, CPU], False
    if isinstance(requested, str):
        parts = [p.strip() for p in requested.split(",") if p.strip()]
    else:
        parts = [str(p).strip() for p in requested if str(p).strip()]
    lowered = [p.lower() for p in parts]
    if not parts or "auto" in lowered:
        return [CUDA, CPU], False
    return [PROVIDER_ALIASES.get(p.lower(), p) for p in parts], True


def resolve_providers(requested: Any = None, probe_model: Optional[Path] = None) -> ProviderPlan:
    """Decide the provider list, probing what actually loads.

    ``auto``  - CUDA if a real session reports it, else CPU, with a note.
    ``cuda``  - CUDA or :class:`ProviderUnavailable`. Never CPU.
    ``cpu``   - CPU only (a pin, for the honest-fallback control).

    Mirrors ``_prefix_audioflag.choose_providers`` (:1692) in deciding on a PROBE
    session rather than on ``get_available_providers()``; it differs in what it
    does with the answer - Sotto falls back with a note, this REFUSES when CUDA
    was named explicitly, because a fallback under an explicit request is the
    exact silent-CPU defect the owner asked to catch.
    """
    try:
        import onnxruntime as ort
    except Exception as exc:  # pragma: no cover - import-time environment fault
        raise ProviderUnavailable("onnxruntime import failed: %s" % (exc,)) from exc

    available = list(ort.get_available_providers())
    wanted, explicit = _normalise_requested(requested)
    for name in wanted:
        if name not in available:
            raise ProviderUnavailable(
                "provider %r is not registered by this onnxruntime "
                "(available: %s)" % (name, ", ".join(available)))

    if CUDA not in wanted:
        return ProviderPlan(requested=str(requested), providers=[CPU],
                            available=available, explicit=explicit,
                            note="cpu-pinned")

    # Prove CUDA with a real session; a registered provider is not a working one.
    probe_error = ""
    try:
        plan = _plan_with_probe(wanted, probe_model)
    except Exception as exc:  # includes ProviderUnavailable: the probe refused
        plan = None
        probe_error = "%s: %s" % (type(exc).__name__, str(exc)[:200])

    if plan is not None:
        return plan
    if explicit:
        raise ProviderUnavailable(
            "CUDAExecutionProvider was requested explicitly and the probe session "
            "reported %r (%s)" % (available, probe_error or "no CUDA device"))
    return ProviderPlan(requested=str(requested), providers=[CPU], available=available,
                        explicit=False, note="cuda-unavailable: %s" % (probe_error or "probe reported no CUDA",))


def _plan_with_probe(wanted: Sequence[str], probe_model: Optional[Path] = None) -> ProviderPlan:
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.log_severity_level = 4
    # The probe loads a tiny real graph, not an empty one: a provider can be
    # "available" and still fail to dlopen under the weights.
    probe = Path(probe_model) if probe_model else _probe_model_path()
    session = ort.InferenceSession(str(probe), options, providers=[CUDA])
    got = list(session.get_providers())
    del session
    if CUDA not in got:
        raise ProviderUnavailable("probe session reported %r" % (got,))
    providers = [p for p in wanted if p != CPU] + [CPU]
    return ProviderPlan(requested=str(wanted), providers=providers,
                        available=list(ort.get_available_providers()),
                        explicit=True, note="cuda-probe-ok")


_PROBE_CACHE: dict[str, Path] = {}


def _probe_model_path() -> Path:
    """A path a CUDA probe can load cheaply: the VAD graph, else the joint."""
    if "p" in _PROBE_CACHE:
        return _PROBE_CACHE["p"]
    model_dir = model_dir_path()
    for name in ("vad-model.onnx", "decoder_joint-model.onnx"):
        candidate = model_dir / name
        if candidate.is_file():
            _PROBE_CACHE["p"] = candidate
            return candidate
    raise ModelMissing("no probe-able ONNX graph in %s" % model_dir)


# ---------------------------------------------------------------------------
# Model location
# ---------------------------------------------------------------------------

def model_dir_path() -> Path:
    """Where the ONNX export lives: env override, else the AI-models folder.

    Deliberately resolved the way every other model in this app is resolved
    (``disk_hygiene.whisper_cache_dir``), so this engine follows the same disk
    rule as parakeet/embed/PANNs instead of hard-coding a drive.
    """
    import os

    override = os.environ.get("VODRIP_PARAKEET_ONNX_DIR", "").strip()
    if override:
        return Path(override)
    from services.disk_hygiene import whisper_cache_dir

    return Path(whisper_cache_dir()) / MODEL_DIR_NAME


def model_present(model_dir: Optional[Path] = None) -> bool:
    where = Path(model_dir) if model_dir else model_dir_path()
    return all((where / name).is_file() for name in MODEL_FILES)


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

# Whole-file decode into RAM is O(4 bytes x sample rate x duration): a 39 h VOD
# would be ~9 GB of float32. Bounded by default — the callers that genuinely want
# a longer window pass max_seconds — and the ffmpeg call gets a wall timeout so a
# wedged decode cannot block its caller forever (perf_offenders UNPACED-MEDIA /
# SPAWN-NO-TIMEOUT, measured 2026-11-08).
READ_AUDIO_MAX_SECONDS = 3600.0
READ_AUDIO_TIMEOUT_S = 600.0


def read_audio(path: str | Path, max_seconds: float = READ_AUDIO_MAX_SECONDS) -> np.ndarray:
    """Mono float32 PCM at 16 kHz (ffmpeg on PATH, plain PCM wav as fallback).

    Reads at most ``max_seconds`` of audio, so peak RAM is
    ``4 x 16000 x max_seconds`` (230 MB at the default hour) instead of the
    whole file whatever its length.
    """
    path = Path(path)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        bound = max(1.0, float(max_seconds))
        command = [ffmpeg, "-v", "error", "-t", f"{bound:.3f}", "-i", str(path),
                   "-f", "f32le", "-acodec", "pcm_f32le", "-ac", "1",
                   "-ar", str(SAMPLE_RATE), "-"]
        # -t BEFORE -i bounds the INPUT read; the array then cannot exceed bound.
        done = hidden_spawn.run(
            command, check=True, capture_output=True,
            timeout=min(READ_AUDIO_TIMEOUT_S, bound + 60.0),
        )
        return np.frombuffer(done.stdout, dtype=np.float32).copy()
    with wave.open(str(path), "rb") as handle:
        if handle.getsampwidth() != 2:
            raise ValueError("without ffmpeg only 16-bit PCM wav is supported")
        if handle.getframerate() != SAMPLE_RATE:
            raise ValueError("without ffmpeg the wav must be %d Hz" % SAMPLE_RATE)
        data = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)
        channels = handle.getnchannels()
        if channels > 1:
            data = data.reshape(-1, channels).mean(1)
        return data.astype(np.float32) / 32768.0


# ---------------------------------------------------------------------------
# Tokens and word timing (transcribe.py:70-149)
# ---------------------------------------------------------------------------

def _is_punctuation(piece: str) -> bool:
    stripped = piece.strip()
    return bool(stripped) and all(
        unicodedata.category(ch) .startswith("P") for ch in stripped)


class Vocabulary:
    """``vocab.txt`` as onnx-asr writes it: one ``piece id`` per line."""

    def __init__(self, path: Path):
        self.pieces: dict[int, str] = {}
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line:
                piece, index = line.rsplit(" ", 1)
                self.pieces[int(index)] = piece
        self.blank_id = next(i for i, p in self.pieces.items() if p == "<blk>")
        self.skip = {i for i, p in self.pieces.items() if p in SKIP_PIECES}

    def decode(self, token_ids: Iterable[int]) -> str:
        text = "".join(self.pieces[t] for t in token_ids if t not in self.skip)
        text = text.replace("\u2581", " ")
        return text[1:] if text.startswith(" ") else text

    def words(self, token_ids: Sequence[int], durations: Sequence[int],
              frame_seconds: float) -> list[dict]:
        """Word spans from the transducer's token durations."""
        frame = 0
        words: list[dict] = []
        current: list[int] = []
        current_start = current_end = 0.0

        def flush() -> None:
            nonlocal current
            if current:
                text = self.decode(current).strip()
                if text:
                    words.append({"word": text, "start": current_start, "end": current_end})
                current = []

        for token, duration in zip(token_ids, durations):
            start = frame * frame_seconds
            frame += duration
            if token in self.skip:
                continue
            raw = self.pieces[token]
            piece = raw.replace("\u2581", " ")
            if raw.startswith("\u2581"):
                flush()
            if _is_punctuation(piece):
                if current:
                    current.append(token)
                    current_end = frame * frame_seconds
                elif words:
                    words[-1] = {
                        "word": words[-1]["word"] + piece.strip(),
                        "start": words[-1]["start"],
                        "end": frame * frame_seconds,
                    }
                continue
            if not current:
                current_start = start
            current.append(token)
            current_end = frame * frame_seconds
        flush()
        return words


# ---------------------------------------------------------------------------
# Structuring - ONE implementation, shared with the sherpa path
# ---------------------------------------------------------------------------
# The rules live in services.transcript_structure so an engine change cannot
# change where a sentence ends (see that module's docstring for the sources).
from services.transcript_structure import (  # noqa: E402
    LINE_GAP_S,
    LINE_MAX_CHARS,
    LINE_TERMINAL,
    caption_lines,
    paragraphs,
    sentence_segments,
)

# ---------------------------------------------------------------------------
# VAD-driven segmentation (transcribe.py:156-306)
# ---------------------------------------------------------------------------

def speech_regions_from_probabilities(probabilities: np.ndarray,
                                      frame_seconds: float) -> list[tuple[float, float]]:
    speaking = np.asarray(probabilities) >= SPEECH_THRESHOLD
    edges = np.flatnonzero(np.diff(np.r_[0, speaking.astype(np.int8), 0]))
    regions: list[list[float]] = []
    for start, end in edges.reshape(-1, 2) * frame_seconds:
        if regions and start - regions[-1][1] < MIN_GAP_SECONDS:
            regions[-1][1] = end
        else:
            regions.append([start, end])
    return [(a, b) for a, b in regions if b - a >= MIN_SPEECH_SECONDS]


def pauses_from_speech(speech: Iterable[tuple[float, float]],
                       duration: float) -> list[tuple[float, float]]:
    least = MIN_PAUSE_SECONDS - PAUSE_EPSILON
    pauses: list[tuple[float, float]] = []
    previous = 0.0
    for start, end in sorted(speech):
        if start - previous >= least:
            pauses.append((previous, start))
        previous = max(previous, end)
    if duration - previous >= least:
        pauses.append((previous, duration))
    return pauses


def next_cut(pauses: Iterable[tuple[float, float]]) -> float:
    inside = [p for p in pauses if p[0] >= MIN_SEGMENT_SECONDS and p[1] <= SEGMENT_SECONDS]
    if not inside:
        inside = [p for p in pauses
                  if MIN_SEGMENT_SECONDS <= (p[0] + p[1]) / 2 <= SEGMENT_SECONDS]
    if not inside:
        return SEGMENT_SECONDS
    first, last = inside[-1]
    return (first + last) / 2


def has_speech(regions: Iterable[tuple[float, float]], seconds: float) -> bool:
    return any(end > 0 and start < seconds for start, end in regions)


# ---------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------

class ParakeetOnnx:
    """The ONNX int4 export with a verified execution provider.

    Every session's ``get_providers()`` is recorded in
    :attr:`provider_report`; when CUDA was named explicitly and any session does
    not report it, construction raises :class:`ProviderUnavailable`.
    """

    def __init__(self, model_dir: Optional[Path] = None, providers: Any = "auto",
                 threads: Optional[int] = None):
        import onnxruntime as ort

        self.model_dir = Path(model_dir) if model_dir else model_dir_path()
        if not model_present(self.model_dir):
            raise ModelMissing("no ONNX export in %s (expected %s)"
                               % (self.model_dir, ", ".join(MODEL_FILES)))
        plan = resolve_providers(providers, probe_model=self._probe_graph())
        self.plan = plan
        self.explicit = plan.explicit
        config = json.loads((self.model_dir / "config.json").read_text(encoding="utf-8"))
        self.durations = list(config["durations"])
        self.vocab_size = int(config["vocab_size"])
        self.max_symbols_per_step = int(config["max_tokens_per_step"])
        self.frame_seconds = float(config["encoder_frame_seconds"])
        self.vocab = Vocabulary(self.model_dir / "vocab.txt")
        self.blank_id = int(config.get("blank_token_id", self.vocab.blank_id))

        options = ort.SessionOptions()
        # ONNX Runtime defaults to every logical CPU, which oversubscribes the memory-bound encoder on
        # hybrid parts (P-cores + E-cores) by up to an order of magnitude. Cap at the physical cores.
        options.intra_op_num_threads = int(threads) if threads else default_threads()
        options.inter_op_num_threads = 1
        self.provider_report: dict[str, list[str]] = {}
        try:
            self.preprocessor = self._session("preprocessor.onnx", options, plan)
            self.encoder = self._session("encoder-model.onnx", options, plan)
            self.decoder_joint = self._session("decoder_joint-model.onnx", options, plan)
            self.vad = self._session("vad-model.onnx", options, plan)
        except _CudaMissingInAuto:
            # Auto run: CUDA could not be created, so retry on CPU and SAY so.
            plan = ProviderPlan(requested=plan.requested, providers=[CPU],
                                available=plan.available, explicit=False,
                                note="cuda-session-failed")
            self.plan = plan
            self.provider_report = {}
            self.preprocessor = self._session("preprocessor.onnx", options, plan)
            self.encoder = self._session("encoder-model.onnx", options, plan)
            self.decoder_joint = self._session("decoder_joint-model.onnx", options, plan)
            self.vad = self._session("vad-model.onnx", options, plan)
        except ProviderUnavailable:
            raise
        except Exception:
            # An auto run whose CUDA sessions could not be created falls back to
            # CPU and SAYS so; an explicit CUDA run refuses above instead.
            if plan.providers[:1] != [CUDA] or self.explicit:
                raise
            logger.warning("parakeet-onnx: CUDA session creation failed, retrying on CPU")
            plan = ProviderPlan(requested=plan.requested, providers=[CPU],
                                available=plan.available, explicit=False,
                                note="cuda-session-failed")
            self.plan = plan
            self.provider_report = {}
            self.preprocessor = self._session("preprocessor.onnx", options, plan)
            self.encoder = self._session("encoder-model.onnx", options, plan)
            self.decoder_joint = self._session("decoder_joint-model.onnx", options, plan)
            self.vad = self._session("vad-model.onnx", options, plan)
        self.plan.session_report = dict(self.provider_report)
        state_shape = next(i.shape for i in self.decoder_joint.get_inputs()
                           if i.name == "input_states_1")
        self.state_shape = (int(state_shape[0]), 1, int(state_shape[2]))

    def _probe_graph(self) -> Path:
        """The graph a CUDA probe loads: the VAD head, else the joint."""
        for name in ("vad-model.onnx", "decoder_joint-model.onnx"):
            candidate = self.model_dir / name
            if candidate.is_file():
                return candidate
        raise ModelMissing("no probe-able ONNX graph in %s" % self.model_dir)
    # -- session factory with the provider check ---------------------------
    def _session(self, name: str, options: Any, plan: ProviderPlan) -> Any:
        import onnxruntime as ort

        session = ort.InferenceSession(str(self.model_dir / name), options,
                                       providers=list(plan.providers))
        got = list(session.get_providers())
        self.provider_report[name] = got
        if any(p != CPU for p in got):
            # A GPU node that fails at run time makes ONNX Runtime re-run the whole graph on the CPU
            # while the session still reports the GPU. Refusing the fallback turns that into an error.
            session.disable_fallback()
        if plan.providers[:1] == [CUDA] and CUDA not in got:
            # THE CHECK THE OWNER ASKED FOR: a CUDA run that silently got CPU.
            if self.explicit:
                raise ProviderUnavailable(
                    "%s was created with %r but reports %r - refusing to "
                    "transcribe on CPU under an explicit CUDA request"
                    % (name, plan.providers, got))
            raise _CudaMissingInAuto("%s reports %r" % (name, got))
        if plan.providers == [CPU] and got[:1] != [CPU]:
            raise ProviderUnavailable(
                "%s was asked for CPU but reports %r" % (name, got))
        return session

    # -- features / encoder -------------------------------------------------
    def features(self, pcm: np.ndarray):
        return self.preprocessor.run(None, {
            "waveforms": pcm[None].astype(np.float32),
            "waveforms_lens": np.array([pcm.size], dtype=np.int64),
        })

    def encode(self, pcm: np.ndarray) -> np.ndarray:
        features, lengths = self.features(pcm)
        outputs, out_lengths = self.encoder.run(
            None, {"audio_signal": features, "length": lengths})
        return np.ascontiguousarray(outputs[0, :, : int(out_lengths[0])].T)

    # -- greedy TDT loop ----------------------------------------------------
    def greedy(self, encoded: np.ndarray) -> tuple[list[int], list[int]]:
        frames = encoded.shape[0]
        state = (np.zeros(self.state_shape, np.float32),
                 np.zeros(self.state_shape, np.float32))
        last_token = self.blank_id
        frame = 0
        steps = self.max_symbols_per_step * frames
        tokens: list[int] = []
        durations: list[int] = []
        target_length = np.ones(1, dtype=np.int32)
        while frame < frames and steps > 0:
            logits, _, hidden, cell = self.decoder_joint.run(None, {
                "encoder_outputs": encoded[frame][None, :, None],
                "targets": np.array([[last_token]], dtype=np.int32),
                "target_length": target_length,
                "input_states_1": state[0],
                "input_states_2": state[1],
            })
            logits = logits[0, 0, 0]
            token = int(logits[: self.vocab_size].argmax())
            duration = self.durations[int(logits[self.vocab_size:].argmax())]
            if token == self.blank_id and duration == 0:
                duration = 1
            tokens.append(token)
            durations.append(duration)
            frame += duration
            if token != self.blank_id:
                last_token = token
                state = (hidden, cell)
            steps -= 1
        return tokens, durations

    # -- segmentation -------------------------------------------------------
    def speech_regions(self, pcm: np.ndarray) -> list[tuple[float, float]]:
        duration = pcm.size / SAMPLE_RATE
        if self.vad is None:
            return [(0.0, duration)]
        regions: list[tuple[float, float]] = []
        block = round(BLOCK_SECONDS * SAMPLE_RATE)
        for offset in range(0, pcm.size, block):
            piece = pcm[offset: offset + block]
            base = offset / SAMPLE_RATE
            piece_duration = piece.size / SAMPLE_RATE
            if piece.size < MIN_FEATURE_SAMPLES:
                regions.append((base, base + piece_duration))
                continue
            features, lengths = self.features(piece)
            probabilities, valid = self.vad.run(
                None, {"audio_signal": features, "length": lengths})
            for start, end in speech_regions_from_probabilities(
                    probabilities[0, : int(valid[0])], self.frame_seconds):
                regions.append((base + start, base + min(end, piece_duration)))
        return regions

    def cut_segments(self, pcm: np.ndarray) -> list[tuple[int, int]]:
        cap = round(SEGMENT_SECONDS * SAMPLE_RATE)
        if pcm.size <= cap:
            return [(0, pcm.size)]
        regions = self.speech_regions(pcm)
        pieces: list[tuple[int, int]] = []
        start = 0
        cuts = 0
        while pcm.size - start > cap:
            origin = start / SAMPLE_RATE
            relative = [(max(s - origin, 0.0), e - origin) for s, e in regions if e > origin]
            cut = next_cut(pauses_from_speech(relative, (pcm.size - start) / SAMPLE_RATE))
            index = round(cut * SAMPLE_RATE)
            if has_speech(relative, index / SAMPLE_RATE):
                pieces.append((start, start + index))
            start += index
            cuts += 1
        origin = start / SAMPLE_RATE
        relative = [(max(s - origin, 0.0), e - origin) for s, e in regions if e > origin]
        tail = pcm.size - start
        if not (cuts and (tail < MIN_FEATURE_SAMPLES
                          or not has_speech(relative, tail / SAMPLE_RATE))):
            pieces.append((start, pcm.size))
        return pieces

    # -- the whole thing ----------------------------------------------------
    def transcribe(self, pcm: np.ndarray, timestamps: str = "segment") -> dict:
        if pcm.size < MIN_FEATURE_SAMPLES:
            raise ValueError("audio is too short to transcribe")
        duration = pcm.size / SAMPLE_RATE
        text_parts: list[str] = []
        segments: list[dict] = []
        for start, end in self.cut_segments(pcm):
            tokens, durations = self.greedy(self.encode(pcm[start:end]))
            text = self.vocab.decode(tokens)
            text_parts.append(text.strip())
            if timestamps == "none" or not text:
                continue
            clip_start, clip_end = start / SAMPLE_RATE, end / SAMPLE_RATE
            words = [{"word": w["word"],
                      "start": min(clip_end, w["start"] + clip_start),
                      "end": min(clip_end, w["end"] + clip_start)}
                     for w in self.vocab.words(tokens, durations, self.frame_seconds)]
            if words:
                produced = sentence_segments(words)
                if timestamps != "word":
                    for seg in produced:
                        seg.pop("words", None)
                segments.extend(produced)
            else:
                segments.append({"text": text, "start": clip_start, "end": clip_end})
        body = " ".join(part for part in text_parts if part)
        return {
            "text": body,
            "segments": segments,
            "paragraphs": paragraphs(segments),
            "lines": caption_lines(segments),
            "duration_seconds": duration,
            "engine": "parakeet-redux-onnx-int4",
            "providers": self.plan.as_dict(),
            "word_timestamps": timestamps == "word",
        }


class _CudaMissingInAuto(ProviderUnavailable):
    """Internal: an auto run's CUDA session came back CPU-only (retry on CPU)."""


def transcribe_file(path: str | Path, providers: Any = "auto",
                    timestamps: str = "segment",
                    model_dir: Optional[Path] = None,
                    max_seconds: float = READ_AUDIO_MAX_SECONDS) -> dict:
    """Convenience wrapper: decode one media file and transcribe it."""
    model = ParakeetOnnx(model_dir=model_dir, providers=providers)
    return model.transcribe(read_audio(path, max_seconds=max_seconds),
                            timestamps=timestamps)
