"""Deterministic, context-continuous hour titles for stitched VOD chapters.

There is no official model called "LFM 2.5 mini". The closest published model is
``LiquidAI/LFM2.5-1.2B-Instruct-GGUF`` (revision
``8ed288026e23958ad9dfa92d53ed773a8eee7125``), file
``LFM2.5-1.2B-Instruct-Q4_K_M.gguf`` — sources:

* https://huggingface.co/LiquidAI/LFM2.5-1.2B-Instruct-GGUF
* https://huggingface.co/LiquidAI/LFM2.5-1.2B-Instruct-GGUF/resolve/main/LFM2.5-1.2B-Instruct-Q4_K_M.gguf
* https://docs.liquid.ai/lfm/models/lfm25-1.2b-instruct
* https://docs.liquid.ai/deployment/on-device/llama-cpp

Runtime is llama.cpp's OpenAI-compatible server (``llama serve -m <gguf>
-c 4096 -ngl 99 --temp 0.1 --top-k 50 --repeat-penalty 1.05``, port 9931).
Use ``VODRIP_LFM_BASE_URL`` for a different loopback endpoint and
``VODRIP_LFM_API_KEY`` if that server requires authentication.
This module deliberately reuses ``routers.ai._post_chat_completion`` instead of
opening a second HTTP client. Transformers is not used (the installed 5.15.0 is
older than the 5.23.0 the model card documents).

Generation is synchronous for callers; it runs its one bounded event loop in the
calling thread when no loop is active, or in one worker thread when called from
an async context. The chat transport and the model-presence probe are explicit
injection seams so tests exercise the real generator with no model bytes.
A missing GGUF or non-ready loopback model server raises the typed
``CannotMeasure`` refusal: no title is invented.
"""
from __future__ import annotations

import asyncio
import gc
import hashlib
import importlib.util
import inspect
import json
import math
import os
import re
import threading
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

MODEL_ID = "LiquidAI/LFM2.5-1.2B-Instruct-GGUF"
GGUF_FILE = "LFM2.5-1.2B-Instruct-Q4_K_M.gguf"
REVISION = "8ed288026e23958ad9dfa92d53ed773a8eee7125"
EXPECTED_SIZE = 730_895_168
EXPECTED_SHA256 = "b1b3de114215d9507409a662a501a631095a479a419584e8a2ded6304b19b4f5"
MODEL_DIR = Path("H:/VOD.RIP-models/lfm25-mini")  # impl-gate: allow-DEFAULT-PATH-DRIFT — contract-mandated H: model root; VODRIP_LFM_DIR overrides it, absence raises typed CANNOT-MEASURE
DEFAULT_BASE_URL = "http://127.0.0.1:9931/v1"

SEED = 20261130
TEMPERATURE = 0
MAX_TITLE_CHARS = 90
MAX_TITLE_TOKENS = 48
MAX_CHAPTERS = 72
MAX_EVENTS_PER_HOUR = 12
MAX_EVENT_CHARS = 160
MAX_EXTRACTIVE_OPTIONS = 6
MAX_EXTRACTIVE_QUOTES = 12
MAX_EXTRACTIVE_CONTEXT_TITLES = 4
CACHE_MAX_ENTRIES = 256
HOUR_SEC = 3600
MAX_VOD_TARGETS = 12
MAX_TOTAL_VOD_HOURS = 72
MAX_EVIDENCE_PER_SOURCE_PER_HOUR = 6
MAX_SOURCE_SAMPLE_QUERIES_PER_HOUR = 1
MAX_EVIDENCE_SAMPLE_QUERIES_PER_HOUR = MAX_SOURCE_SAMPLE_QUERIES_PER_HOUR * 2
MAX_TOTAL_EVIDENCE_SAMPLE_QUERIES = MAX_EVIDENCE_SAMPLE_QUERIES_PER_HOUR * MAX_TOTAL_VOD_HOURS
MAX_TOTAL_EVIDENCE_ROWS = MAX_EVIDENCE_PER_SOURCE_PER_HOUR * 2 * MAX_TOTAL_VOD_HOURS
MAX_TOTAL_TITLE_GENERATION_CALLS = MAX_TOTAL_VOD_HOURS
_HOUR_SAMPLE_BUCKETS = MAX_EVIDENCE_PER_SOURCE_PER_HOUR
_HOUR_SAMPLE_ROWS_PER_BUCKET = 1
_ORACLE_EXCERPT_MAX_CHARS = 180
_SUPPORTED_PLATFORMS = frozenset({"youtube", "twitch", "kick"})
_TRUSTED_BROADCAST_START_PLATFORMS = frozenset({"twitch", "kick"})
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")

_SYSTEM_PROMPT = (
    "Write one VOD chapter title, in the language of its event excerpts. "
    "Keep two concrete words from the current events, such as objects, names, or actions. "
    "Only add details supported by those events. Previous titles are context "
    "for continuity. Output one line, up to 90 characters, with no explanation."
)

_GENERIC_TITLE = re.compile(
    r"^(?:(?:hour|chapter|cap[ií]tulo|parte|part)\s*[-:#]?\s*\d+"
    r"|stream|streaming|gameplay|live|vod|sem t[ií]tulo|untitled)$",
    re.IGNORECASE,
)

ChatAdapter = Callable[[str, dict], Any]


class CannotMeasure(RuntimeError):
    """Typed refusal: the generator has no trustworthy title to return."""

    code = "CANNOT-MEASURE"

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(f"CANNOT-MEASURE {reason}{': ' + detail if detail else ''}")


@dataclass(frozen=True)
class ModelAvailability:
    present: bool
    path: Path
    reason: str = ""
    model_id: str = ""
    transport: str = "http"


def _raise_unavailable_model(availability: ModelAvailability) -> None:
    reason = availability.reason or str(availability.path)
    code = (
        "model-server-not-ready"
        if reason.startswith(("model-server-", "invalid-or-nonlocal-model-server"))
        else "model-not-present"
    )
    raise CannotMeasure(code, reason)


def probe_local_model(model_dir: Path | str | None = None) -> ModelAvailability:
    """Require the local GGUF and either a matching loopback server or llama.cpp."""
    raw = str(model_dir or os.environ.get("VODRIP_LFM_DIR") or MODEL_DIR)
    path = Path(raw).expanduser().resolve(strict=False)
    if path.drive.lower() == "c:":
        return ModelAvailability(False, path, "model-dir-on-C")
    gguf = path / GGUF_FILE
    if not gguf.is_file():
        return ModelAvailability(False, gguf, "no-gguf")
    try:
        model_size = gguf.stat().st_size
        if model_size <= 0:
            return ModelAvailability(False, gguf, "empty-gguf")
        if model_size != EXPECTED_SIZE:
            return ModelAvailability(False, gguf, "model-size-mismatch")
    except OSError as exc:
        return ModelAvailability(False, gguf, f"stat-failed:{exc}")

    base_url = (
        os.environ.get("VODRIP_LFM_BASE_URL", "").strip() or DEFAULT_BASE_URL
    )
    try:
        parsed = urlsplit(base_url)
    except ValueError:
        return ModelAvailability(False, gguf, "invalid-or-nonlocal-model-server")
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return ModelAvailability(False, gguf, "invalid-or-nonlocal-model-server")
    endpoint = base_url.rstrip("/") + "/models"
    request = urllib.request.Request(
        endpoint,
        headers={"Accept": "application/json"},
        method="GET",
    )
    api_key = os.environ.get("VODRIP_LFM_API_KEY", "").strip()
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    # Force loopback traffic to bypass any inherited HTTP proxy. The response
    # body is small and capped; this probe never loads model weights itself.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=0.75) as response:
            body = response.read(64 * 1024 + 1)
        if len(body) > 64 * 1024:
            return ModelAvailability(False, gguf, "model-server-response-too-large")
        payload = json.loads(body.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        server_reason = f"model-server-http-{exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = "timeout" if isinstance(exc, TimeoutError) or getattr(exc, "reason", None) == "timed out" else "unreachable"
        server_reason = f"model-server-{reason}"
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        server_reason = f"model-server-bad-response:{type(exc).__name__}"
    else:
        rows = payload.get("data") if isinstance(payload, Mapping) else None
        model_ids = [
            str(row.get("id", "")).strip()
            for row in rows
            if isinstance(row, Mapping) and str(row.get("id", "")).strip()
        ] if isinstance(rows, list) else []
        expected_id = os.environ.get("VODRIP_LFM_MODEL_ID", "").strip()
        expected_terms = [expected_id] if expected_id else [MODEL_ID, GGUF_FILE]
        matching_id = next(
            (
                model_id for model_id in model_ids
                if any(term.casefold() in model_id.casefold() for term in expected_terms)
            ),
            "",
        )
        if matching_id:
            return ModelAvailability(True, gguf, model_id=matching_id, transport="http")
        server_reason = "model-server-model-mismatch"

    # A local Python runtime avoids requiring a separately managed service. Its
    # model instance is loaded lazily only when this bounded job generates a title.
    try:
        runtime_available = importlib.util.find_spec("llama_cpp") is not None
    except (ImportError, ValueError):
        runtime_available = False
    if runtime_available:
        return ModelAvailability(
            True, gguf, reason=f"in-process-runtime:{server_reason}",
            model_id=GGUF_FILE, transport="python",
        )
    return ModelAvailability(False, gguf, server_reason)


_TITLE_CACHE: "OrderedDict[str, str]" = OrderedDict()
_LOCAL_MODEL_LOCK = threading.RLock()
_LOCAL_MODEL: Any = None
_LOCAL_MODEL_PATH: Path | None = None
_LOCAL_MODEL_ATTESTATION: tuple[str, int, int] | None = None


def clear_cache() -> None:
    """Drop memoized titles (tests and model upgrades call this explicitly)."""
    _TITLE_CACHE.clear()


def _event_lines(chapter: Mapping[str, Any]) -> list[str]:
    events = chapter.get("events") or []
    if not isinstance(events, (list, tuple)):
        return []
    lines: list[str] = []
    omitted = max(0, len(events) - MAX_EVENTS_PER_HOUR)
    for event in events[:MAX_EVENTS_PER_HOUR]:
        if isinstance(event, str):
            text = event
        elif isinstance(event, Mapping):
            text = (
                event.get("text")
                or event.get("snippet")
                or event.get("caption")
                or ""
            )
            snippets = event.get("snippets")
            if not text and isinstance(snippets, (list, tuple)):
                text = " ".join(
                    snippet[:MAX_EVENT_CHARS]
                    for snippet in snippets[:MAX_EVENTS_PER_HOUR]
                    if isinstance(snippet, str)
                )
        else:
            continue
        text = " ".join(str(text).replace("\x00", "").split())[:MAX_EVENT_CHARS]
        if text:
            lines.append(f"- {text}")
    if omitted:
        lines.append(f"- ({omitted} more events omitted by the prompt cap)")
    return lines


def _prompt(chapter: Mapping[str, Any], previous: list[str]) -> str:
    hour = chapter.get("hour", "?")
    lines = _event_lines(chapter)
    events = "\n".join(lines) if lines else "(no events recorded)"
    prior = "\n".join(f"{i}. {title}" for i, title in enumerate(previous, start=1))
    if not prior:
        prior = "(none)"
    context = chapter.get("source_context")
    source_lines: list[str] = []
    if isinstance(context, Mapping):
        channel = " ".join(str(context.get("channel") or "").replace("\x00", "").split())[:80]
        vod_title = " ".join(str(context.get("title") or "").replace("\x00", "").split())[:180]
        broadcast_time = " ".join(str(context.get("broadcast_time") or "unknown").split())[:40]
        sequence_basis = " ".join(str(context.get("sequence_basis") or "").split())[:48]
        if channel:
            source_lines.append(f"Channel: {channel}")
        if vod_title:
            source_lines.append(f"VOD title: {vod_title}")
        source_lines.append(f"Broadcast time: {broadcast_time}")
        source_lines.append(f"Timeline basis: {sequence_basis or 'source-hour only'}")
    source_context = "\n".join(source_lines)
    if source_context:
        source_context = f"\n{source_context}\n"
    return (
        f"Hour {hour}{source_context}\n\nPrevious titles:\n{prior}\n\nEvents this hour:\n{events}"
    )


def _extractive_options(chapter: Mapping[str, Any]) -> list[str]:
    """Build bounded, ordered quote candidates; never cut a quote mid-sentence."""
    citations: list[str] = []
    contextual: list[tuple[int, str]] = []
    query_words = _evidence_words(str(chapter.get("query") or ""))
    events = chapter.get("events") or []
    if not isinstance(events, (list, tuple)):
        return []
    for event in events[:MAX_EVENTS_PER_HOUR]:
        if isinstance(event, str):
            source, values = "event", [event]
        elif isinstance(event, Mapping):
            raw_sources = event.get("sources")
            if isinstance(raw_sources, (list, tuple)):
                sources = [" ".join(str(value).split()) for value in raw_sources if str(value).strip()]
            else:
                sources = []
            # `sources` describes the event as a whole; only a single-source
            # event lets us safely attribute each contained snippet.
            source = sources[0] if len(sources) == 1 else "event"
            raw_snippets = event.get("snippets")
            values = (
                [value for value in raw_snippets if isinstance(value, str)]
                if isinstance(raw_snippets, (list, tuple)) else []
            )
            if not values:
                text = event.get("text") or event.get("snippet") or event.get("caption")
                values = [text] if isinstance(text, str) else []
        else:
            continue

        for value in values:
            quote = " ".join(value.replace("\x00", "").split())
            if not quote:
                continue
            # Keep complete sentences from long research snippets. The source
            # currently clips at 220 chars; a punctuation-less tail at that
            # boundary may be incomplete and is intentionally omitted.
            sentences = re.findall(r"[^.!?…]+[.!?…]+", quote)
            if len(quote) < 220 and not sentences:
                sentences = [quote]
            for first, second in zip(sentences, sentences[1:]):
                excerpt = f"{first.strip()} {second.strip()}"
                cited = f"[{source}] “{excerpt}”"
                if not query_words or len(cited) > MAX_TITLE_CHARS:
                    continue
                words = _evidence_words(excerpt)
                extra = _context_words(excerpt) - query_words
                if query_words <= words and len(extra) >= 2:
                    contextual.append((len(extra), cited))
            for sentence in sentences:
                sentence = sentence.strip()
                citation = f"[{source}] “{sentence}”"
                if len(citation) <= MAX_TITLE_CHARS and citation not in citations:
                    citations.append(citation)
                    if len(citations) >= MAX_EXTRACTIVE_QUOTES:
                        break
            if len(citations) >= MAX_EXTRACTIVE_QUOTES:
                break
        if len(citations) >= MAX_EXTRACTIVE_QUOTES:
            break

    candidates: list[str] = []
    # Prefer concise combinations, but only combine adjacent citations so the
    # original event/snippet order and attribution remain visible.
    for width in range(2, 0, -1):
        for start in range(len(citations)):
            end = start + width
            if end > len(citations):
                continue
            option = " + ".join(citations[start:end])
            if len(option) <= MAX_TITLE_CHARS and option not in candidates:
                candidates.append(option)
    if contextual:
        best_context = max(score for score, _ in contextual)
        options = dict.fromkeys(citation for score, citation in contextual if score == best_context)
        return list(options)[:MAX_EXTRACTIVE_OPTIONS]
    if query_words and candidates:
        ranked = [(len(query_words & _evidence_words(candidate)), candidate) for candidate in candidates]
        best = max(score for score, _ in ranked)
        if best:
            candidates = [candidate for score, candidate in ranked if score == best]
    return candidates[:MAX_EXTRACTIVE_OPTIONS]


def _extractive_prompt(
    chapter: Mapping[str, Any], previous: list[str], options: list[str],
) -> str:
    hour = chapter.get("hour", "?")
    first = max(0, len(previous) - MAX_EXTRACTIVE_CONTEXT_TITLES)
    prior = "\n".join(f"{i}. {title}" for i, title in enumerate(previous[first:], start=first + 1)) or "(none)"
    choices = "\n".join(f"{i}. {option}" for i, option in enumerate(options, start=1))
    return (
        f"Hour {hour}\n\nPrevious titles for continuity:\n{prior}\n\n"
        f"Choose the best exact citation for this hour by its number.\n{choices}"
    )


def _extractive_index_from_response(response: Any, option_count: int) -> int:
    status = getattr(response, "status_code", 200)
    if status >= 400:
        raise CannotMeasure("provider-http-error", f"HTTP {status}")
    try:
        content = response.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise CannotMeasure("bad-provider-payload", str(exc)) from exc
    if not isinstance(content, str) or re.fullmatch(r"[1-6]", content) is None:
        raise CannotMeasure("invalid-extractive-choice", str(content)[:40])
    index = int(content)
    if index < 1 or index > option_count:
        raise CannotMeasure("invalid-extractive-choice", content)
    return index - 1


def _evidence_words(text: str) -> set[str]:
    return set(re.findall(r"[^\W\d_]{4,}", text.casefold()))


def _context_words(text: str) -> set[str]:
    words = set(re.findall(r"[^\W\d_]{3,}", text.casefold()))
    return words - {
        "and", "aqui", "com", "como", "das", "dos", "essa", "isso", "meu", "não",
        "para", "que", "tem", "the", "uma", "você", "with",
    }


def _cache_key(
    user_prompt: str, mode: str = "free", system_prompt: str = _SYSTEM_PROMPT,
) -> str:
    canonical = json.dumps(
        {
            "model": MODEL_ID,
            "revision": REVISION,
            "seed": SEED,
            "temperature": TEMPERATURE,
            "system": system_prompt,
            "mode": mode,
            "prompt": user_prompt,
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


async def _default_adapter(api_key: str, payload: dict, base_url: str | None = None) -> Any:
    """One call through the project's existing chat-completions transport."""
    from routers import ai as ai_router  # lazy: keeps this service import-light

    chosen = (
        base_url
        or os.environ.get("VODRIP_LFM_BASE_URL", "").strip()
        or DEFAULT_BASE_URL
    )
    target = urlsplit(chosen)
    if target.scheme not in {"http", "https"} or target.hostname not in {"127.0.0.1", "::1", "localhost"}:
        raise CannotMeasure("model-server-not-local")
    if target.username is not None or target.password is not None or target.query or target.fragment:
        raise CannotMeasure("invalid-local-model-url")
    return await ai_router._post_chat_completion(api_key, payload, base_url=chosen, trust_env=False)


def _load_local_model(model_path: Path) -> Any:
    """Load the CPU-only GGUF once for this bounded title job."""
    global _LOCAL_MODEL, _LOCAL_MODEL_PATH, _LOCAL_MODEL_ATTESTATION
    resolved = model_path.resolve(strict=True)
    with _LOCAL_MODEL_LOCK:
        if _LOCAL_MODEL is not None and _LOCAL_MODEL_PATH == resolved:
            return _LOCAL_MODEL
        try:
            stat = resolved.stat()
            attestation = (str(resolved), stat.st_size, stat.st_mtime_ns)
            if stat.st_size != EXPECTED_SIZE:
                raise CannotMeasure("model-size-mismatch", str(stat.st_size))
            if _LOCAL_MODEL_ATTESTATION != attestation:
                digest = hashlib.sha256()
                with resolved.open("rb") as source:
                    while block := source.read(4 * 1024 * 1024):
                        digest.update(block)
                if digest.hexdigest() != EXPECTED_SHA256:
                    raise CannotMeasure("model-checksum-mismatch", str(resolved))
                _LOCAL_MODEL_ATTESTATION = attestation
            # This runs in the long-lived API process, which may have started
            # before the numeric worker's child environment was pinned.
            for variable in (
                "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
            ):
                os.environ[variable] = "2"
            from llama_cpp import Llama

            model = Llama(
                model_path=str(resolved),
                n_ctx=2048,
                n_threads=2,
                n_threads_batch=2,
                n_batch=128,
                n_gpu_layers=0,
                use_mmap=True,
                verbose=False,
            )
        except CannotMeasure:
            raise
        except Exception as exc:
            raise CannotMeasure(
                "local-runtime-load-failed",
                f"{type(exc).__name__}: {str(exc)[:240]}",
            ) from exc
        _LOCAL_MODEL = model
        _LOCAL_MODEL_PATH = resolved
        return model


class _LocalCompletionResponse:
    status_code = 200

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


def _run_local_completion(model_path: Path, payload: dict[str, Any]) -> _LocalCompletionResponse:
    model = _load_local_model(model_path)
    options = {
        key: payload[key]
        for key in ("messages", "temperature", "seed", "max_tokens")
        if key in payload
    }
    try:
        with _LOCAL_MODEL_LOCK:
            result = model.create_chat_completion(**options)
    except Exception as exc:
        raise CannotMeasure(
            "local-runtime-generation-failed",
            f"{type(exc).__name__}: {str(exc)[:240]}",
        ) from exc
    return _LocalCompletionResponse(result)


async def _local_adapter(model_path: Path, payload: dict[str, Any]) -> Any:
    if "grammar" in payload:
        raise CannotMeasure("local-runtime-extractive-unsupported")
    return await asyncio.to_thread(_run_local_completion, model_path, payload)


def release_local_model() -> None:
    """Release model weights and mmap handles after a title job completes."""
    global _LOCAL_MODEL, _LOCAL_MODEL_PATH
    with _LOCAL_MODEL_LOCK:
        model = _LOCAL_MODEL
        _LOCAL_MODEL = None
        _LOCAL_MODEL_PATH = None
        if model is not None:
            del model
    gc.collect()


def _resolve_api_key(explicit: str | None) -> str:
    if explicit is not None:
        return explicit
    return os.environ.get("VODRIP_LFM_API_KEY", "").strip() or "local"


def _trim_title(title: str) -> str:
    if len(title) <= MAX_TITLE_CHARS:
        return title
    short = title[:MAX_TITLE_CHARS].rstrip()
    cut = short.rfind(" ")
    return (short[:cut] if cut >= MAX_TITLE_CHARS // 2 else short).rstrip(" ,;:-")


def _title_from_response(response: Any) -> str:
    status = getattr(response, "status_code", 200)
    if status >= 400:
        raise CannotMeasure("provider-http-error", f"HTTP {status}")
    try:
        content = response.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise CannotMeasure("bad-provider-payload", str(exc)) from exc
    title = " ".join(str(content).split()).strip().strip("\"'")
    if not title:
        raise CannotMeasure("empty-title")
    title = _trim_title(title)
    if len(title) < 8 or _GENERIC_TITLE.fullmatch(title):
        raise CannotMeasure("generic-title", title)
    return title


async def agenerate_hour_titles(
    chapters: Iterable[Mapping[str, Any]],
    *,
    adapter: ChatAdapter | None = None,
    availability_probe: Callable[[Path | str | None], ModelAvailability] = probe_local_model,
    model_dir: Path | str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    extractive: bool = False,
    previous_titles: Iterable[str] = (),
) -> list[str]:
    """Title_i = model(events of hour i + titles 1..i-1); never invent."""
    availability = availability_probe(model_dir)
    if not availability.present:
        _raise_unavailable_model(availability)

    rows = list(chapters)[:MAX_CHAPTERS]
    if not rows:
        raise CannotMeasure("no-chapters")

    key = _resolve_api_key(api_key)
    if adapter is not None:
        chat = adapter
    elif availability.transport == "python":
        chat = lambda _key, payload: _local_adapter(availability.path, payload)
    else:
        chat = lambda key, payload: _default_adapter(key, payload, base_url)
    context_titles = [str(title) for title in islice(previous_titles, MAX_CHAPTERS)]
    titles: list[str] = []
    for chapter in rows:
        if not isinstance(chapter, Mapping):
            raise CannotMeasure("bad-chapter", type(chapter).__name__)
        options = _extractive_options(chapter) if extractive else []
        if extractive and not options:
            raise CannotMeasure("no-extractive-options")
        prompt = (
            _extractive_prompt(chapter, context_titles, options)
            if extractive else _prompt(chapter, context_titles)
        )
        system_prompt = (
            "Select the best exact cited excerpt for this hour. Reply with only "
            "the number of one listed option; do not rewrite or add words."
            if extractive else _SYSTEM_PROMPT
        )
        mode = "extractive" if extractive else "free"
        cache_key = _cache_key(prompt, mode, system_prompt)
        cached = _TITLE_CACHE.get(cache_key)
        if cached is not None:
            _TITLE_CACHE.move_to_end(cache_key)
            titles.append(cached)
            context_titles.append(cached)
            continue
        payload = {
            "model": MODEL_ID,
            "temperature": TEMPERATURE,
            "seed": SEED,
            "max_tokens": 2 if extractive else MAX_TITLE_TOKENS,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
        }
        if extractive:
            payload["grammar"] = "root ::= " + " | ".join(
                f'"{index}"' for index in range(1, len(options) + 1)
            )
        try:
            response = chat(key, payload)
            if inspect.isawaitable(response):
                response = await response
            if extractive:
                index = _extractive_index_from_response(response, len(options))
                title = options[index]
                if len(title) > MAX_TITLE_CHARS:
                    raise CannotMeasure("invalid-extractive-choice", str(index + 1))
            else:
                title = _title_from_response(response)
                evidence = _evidence_words(" ".join(_event_lines(chapter)))
                if not evidence or len(_evidence_words(title) & evidence) < min(2, len(evidence)):
                    raise CannotMeasure("ungrounded-title", title)
        except CannotMeasure:
            raise
        except Exception as exc:
            raise CannotMeasure("provider-unreachable", f"{type(exc).__name__}: {exc}") from exc
        _TITLE_CACHE[cache_key] = title
        if len(_TITLE_CACHE) > CACHE_MAX_ENTRIES:
            _TITLE_CACHE.popitem(last=False)
        titles.append(title)
        context_titles.append(title)
    return titles


def generate_hour_titles(
    chapters: Iterable[Mapping[str, Any]],
    *,
    adapter: ChatAdapter | None = None,
    availability_probe: Callable[[Path | str | None], ModelAvailability] = probe_local_model,
    model_dir: Path | str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    extractive: bool = False,
    previous_titles: Iterable[str] = (),
) -> list[str]:
    """Synchronous entry point: one bounded event loop, never a blocking loop."""
    kwargs: dict[str, Any] = {
        "adapter": adapter,
        "availability_probe": availability_probe,
        "model_dir": model_dir,
        "api_key": api_key,
        "base_url": base_url,
        "extractive": extractive,
        "previous_titles": previous_titles,
    }
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(agenerate_hour_titles(chapters, **kwargs))
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="hour-titles") as pool:
        return pool.submit(
            lambda: asyncio.run(agenerate_hour_titles(chapters, **kwargs))
        ).result()


def _archive_query(sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
    """Use the archive's configured read-query API; injectable in unit tests."""
    from services import archive_db

    return archive_db.query(sql, params)


def _archive_chat_row_id(platform: str, video_id: str) -> str:
    """Resolve the canonical row where this broadcast's chat is stored."""
    from services import archive_db

    return archive_db.chat_row_id(platform, video_id)


def _archive_transcript_source(platform: str, video_id: str) -> tuple[str, str] | None:
    """Resolve transcript rows through the archive's canonical twin policy."""
    from services import archive_db

    return archive_db.transcript_source(platform, video_id)


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, default)


def _started_at_epoch(value: Any) -> float | None:
    """Parse only explicit broadcast-start values; never substitute ingest time."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        parsed = float(value)
        return parsed if math.isfinite(parsed) and _wall_time(parsed) is not None else None
    text = str(value or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        parsed = float(text)
        return parsed if math.isfinite(parsed) and _wall_time(parsed) is not None else None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    # A naive timestamp has no known timezone and is not safe for a wall-time claim.
    if stamp.tzinfo is None:
        return None
    try:
        parsed = stamp.timestamp()
    except (OSError, OverflowError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and _wall_time(parsed) is not None else None


def _wall_time(epoch: float | None) -> str | None:
    if epoch is None or not math.isfinite(epoch):
        return None
    try:
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (OSError, OverflowError, ValueError):
        return None


def _normalize_video_refs(videos: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    refs = list(islice(videos, MAX_VOD_TARGETS + 1))
    if not refs:
        raise CannotMeasure("no-vod-targets")
    if len(refs) > MAX_VOD_TARGETS:
        raise CannotMeasure("vod-target-budget-exceeded", str(MAX_VOD_TARGETS))
    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for ref in refs:
        if not isinstance(ref, Mapping):
            raise CannotMeasure("bad-vod-target", type(ref).__name__)
        platform = str(ref.get("platform") or "").strip().lower()
        video_id = str(ref.get("video_id") or "").strip()
        if platform not in _SUPPORTED_PLATFORMS or not _VIDEO_ID_RE.fullmatch(video_id):
            raise CannotMeasure("bad-vod-target", f"{platform}/{video_id}")
        key = (platform, video_id)
        if key in seen:
            raise CannotMeasure("duplicate-vod-target", f"{platform}/{video_id}")
        seen.add(key)
        normalized.append({"platform": platform, "video_id": video_id})
    return normalized


def _sample_source_hour(
    query_fn: Callable[[str, tuple[Any, ...]], list[Any]],
    *,
    table: str,
    time_column: str,
    source: str,
    platform: str,
    video_id: str,
    requested_platform: str,
    requested_video_id: str,
    start_sec: float,
    end_sec: float,
    started_epoch: float | None,
) -> list[dict[str, Any]]:
    """Read at most six temporally stratified rows/source/hour.

    One bounded query contains six indexed range subqueries, each limited to
    one deterministic row in an equal time bucket. Dense chat near the start
    of an hour therefore cannot consume every citation slot.
    """
    rows_by_id: dict[int, dict[str, Any]] = {}
    span = end_sec - start_sec
    if span <= 0:
        return []
    arms: list[str] = []
    params: list[Any] = []
    for bucket in range(_HOUR_SAMPLE_BUCKETS):
        low = start_sec + span * bucket / _HOUR_SAMPLE_BUCKETS
        high = (
            end_sec if bucket == _HOUR_SAMPLE_BUCKETS - 1
            else start_sec + span * (bucket + 1) / _HOUR_SAMPLE_BUCKETS
        )
        if high <= low:
            continue
        arms.append(
            "SELECT * FROM ("
            f"SELECT id, {time_column} AS offset_sec, "
            f"substr(text, 1, {_ORACLE_EXCERPT_MAX_CHARS + 1}) AS text FROM {table} "
            "WHERE platform = ? AND video_id = ? "
            f"AND {time_column} >= ? AND {time_column} < ? "
            f"ORDER BY {time_column}, id LIMIT {_HOUR_SAMPLE_ROWS_PER_BUCKET}"
            f") AS bucket_{bucket}"
        )
        params.extend((platform, video_id, low, high))
    if not arms:
        return []
    sql = (
        "SELECT id, offset_sec, text FROM (" + " UNION ALL ".join(arms)
        + ") ORDER BY offset_sec, id"
    )
    rows = query_fn(sql, tuple(params))
    for row in rows:
        try:
            row_id = int(_row_value(row, "id"))
            offset_sec = float(_row_value(row, "offset_sec"))
        except (TypeError, ValueError, OverflowError):
            continue
        raw_text = _row_value(row, "text")
        if isinstance(raw_text, bytes):
            try:
                text = raw_text.decode("utf-8")
            except UnicodeDecodeError:
                continue
        elif isinstance(raw_text, str):
            text = raw_text
        else:
            continue
        text = text.replace("\x00", "")
        if (
            not text.strip()
            or not math.isfinite(offset_sec)
            or not start_sec <= offset_sec < end_sec
        ):
            continue
        excerpt = text[:_ORACLE_EXCERPT_MAX_CHARS]
        rows_by_id[row_id] = {
            "id": row_id,
            "kind": source,
            "platform": requested_platform,
            "video_id": requested_video_id,
            "storage_platform": platform,
            "storage_video_id": video_id,
            "offset_sec": offset_sec,
            "wall_time": _wall_time(started_epoch + offset_sec) if started_epoch is not None else None,
            "wall_time_provenance": "videos.started_at + source offset" if started_epoch is not None else "unknown",
            "excerpt": excerpt,
            "excerpt_truncated": len(text) > _ORACLE_EXCERPT_MAX_CHARS,
        }
    return sorted(rows_by_id.values(), key=lambda row: (row["offset_sec"], row["id"]))


def generate_vod_hour_titles(
    videos: Iterable[Mapping[str, Any]],
    *,
    adapter: ChatAdapter | None = None,
    availability_probe: Callable[[Path | str | None], ModelAvailability] = probe_local_model,
    model_dir: Path | str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    query_fn: Callable[[str, tuple[Any, ...]], list[Any]] | None = None,
    chat_row_id_fn: Callable[[str, str], str] | None = None,
    transcript_source_fn: Callable[[str, str], tuple[str, str] | None] | None = None,
    on_progress: Callable[[Mapping[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Generate grounded source-hour titles for explicit VOD IDs only.

    Every hour has a typed result. Evidence reads use indexed time ranges and
    have fixed per-hour row/query budgets; callers receive a compact citation
    packet instead of raw chat. Missing duration, timestamps, or evidence are
    kept explicit and never replaced with guessed dates or fallback titles.
    """
    refs = _normalize_video_refs(videos)
    read = query_fn or _archive_query
    resolve_chat = chat_row_id_fn or _archive_chat_row_id
    resolve_transcript = transcript_source_fn or _archive_transcript_source
    prepared: list[dict[str, Any]] = []
    total_hours = 0
    for ref in refs:
        metadata_rows = read(
            "SELECT platform, video_id, channel, title, duration_sec, started_at "
            "FROM videos WHERE platform = ? AND video_id = ? LIMIT 1",
            (ref["platform"], ref["video_id"]),
        )
        metadata = metadata_rows[0] if metadata_rows else None
        if metadata is None:
            prepared.append({
                **ref, "status": "unknown_video", "duration_provenance": "unknown",
                "timestamp_status": "unknown", "timestamp_provenance": "unknown",
                "hours": [],
            })
            continue
        started_raw = _row_value(metadata, "started_at")
        started_epoch = (
            _started_at_epoch(started_raw)
            if ref["platform"] in _TRUSTED_BROADCAST_START_PLATFORMS
            else None
        )
        raw_duration = _row_value(metadata, "duration_sec")
        try:
            duration = float(raw_duration)
        except (TypeError, ValueError, OverflowError):
            duration = 0.0
        if not math.isfinite(duration) or duration <= 0:
            prepared.append({
                **ref,
                "status": "unknown_duration",
                "channel": _row_value(metadata, "channel"),
                "title": _row_value(metadata, "title"),
                "duration_sec": None,
                "duration_provenance": "unknown",
                "started_at": started_raw,
                "timestamp_status": "known" if started_epoch is not None else "unknown",
                "timestamp_provenance": "videos.started_at" if started_epoch is not None else "unknown",
                "hours": [],
            })
            continue
        hours_count = math.ceil(duration / HOUR_SEC)
        total_hours += hours_count
        prepared.append({
            **ref,
            "status": "pending",
            "channel": _row_value(metadata, "channel"),
            "title": _row_value(metadata, "title"),
            "duration_sec": duration,
            "duration_provenance": "videos.duration_sec",
            "started_at": started_raw,
            "timestamp_status": "known" if started_epoch is not None else "unknown",
            "timestamp_provenance": "videos.started_at" if started_epoch is not None else "unknown",
            "_started_epoch": started_epoch,
            "_hours_count": hours_count,
            "hours": [],
        })
    if total_hours > MAX_TOTAL_VOD_HOURS:
        raise CannotMeasure("total-hour-budget-exceeded", f"{total_hours}>{MAX_TOTAL_VOD_HOURS}")
    if on_progress is not None:
        on_progress({"phase": "prepared", "completed_hours": 0, "total_hours": total_hours})

    has_evidence = False
    for video in prepared:
        if video.get("status") != "pending":
            continue
        platform, video_id = video["platform"], video["video_id"]
        duration = float(video["duration_sec"])
        started_epoch = video.get("_started_epoch")
        hours_count = int(video.get("_hours_count") or 0)
        transcript_source = resolve_transcript(platform, video_id)
        transcript_ref = (
            (str(transcript_source[0]).strip().lower(), str(transcript_source[1]).strip())
            if transcript_source is not None else None
        )
        chat_video_id = str(resolve_chat(platform, video_id) or video_id).strip()
        source_start_epochs: dict[tuple[str, str], float | None] = {
            (platform, video_id): started_epoch,
        }

        def _source_start(source_ref: tuple[str, str] | None) -> float | None:
            if source_ref is None:
                return None
            if source_ref in source_start_epochs:
                return source_start_epochs[source_ref]
            source_platform, source_video_id = source_ref
            if source_platform not in _TRUSTED_BROADCAST_START_PLATFORMS:
                source_start_epochs[source_ref] = None
                return None
            rows = read(
                "SELECT started_at FROM videos WHERE platform = ? AND video_id = ? LIMIT 1",
                source_ref,
            )
            raw_start = _row_value(rows[0], "started_at") if rows else None
            source_start_epochs[source_ref] = _started_at_epoch(raw_start)
            return source_start_epochs[source_ref]

        for index in range(hours_count):
            start_sec = float(index * HOUR_SEC)
            end_sec = min(duration, float((index + 1) * HOUR_SEC))
            transcript_epoch = _source_start(transcript_ref)
            transcript = (
                _sample_source_hour(
                    read, table="transcripts", time_column="start_sec", source="transcript",
                    platform=transcript_ref[0], video_id=transcript_ref[1],
                    requested_platform=platform, requested_video_id=video_id,
                    start_sec=start_sec, end_sec=end_sec, started_epoch=transcript_epoch,
                )
                if transcript_ref is not None else []
            )
            chat_source_ref = (platform, chat_video_id)
            chat_epoch = _source_start(chat_source_ref)
            chat = _sample_source_hour(
                read, table="messages", time_column="offset_sec", source="chat",
                platform=chat_source_ref[0], video_id=chat_source_ref[1],
                requested_platform=platform, requested_video_id=video_id,
                start_sec=start_sec, end_sec=end_sec, started_epoch=chat_epoch,
            )
            evidence = sorted([*transcript, *chat], key=lambda row: (row["offset_sec"], row["kind"], row["id"]))
            hour = {
                "source_hour": index + 1,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "wall_start_at": _wall_time(started_epoch + start_sec) if started_epoch is not None else None,
                "wall_end_at": _wall_time(started_epoch + end_sec) if started_epoch is not None else None,
                "timestamp_provenance": "videos.started_at + source offset" if started_epoch is not None else "unknown",
                "sequence_basis": "trusted_broadcast_start" if started_epoch is not None else "source_hour_only",
                "continuity_scope": "source_vod_only",
                "_timeline_epoch": started_epoch + start_sec if started_epoch is not None else None,
                "status": "pending" if evidence else "no_evidence",
                "title": None,
                "title_source": None,
                "evidence": evidence,
            }
            video["hours"].append(hour)
            if evidence:
                has_evidence = True
    ready_probe = availability_probe
    if has_evidence:
        availability = availability_probe(model_dir)
        if not availability.present:
            _raise_unavailable_model(availability)
        ready_probe = lambda _model_dir: availability

    aborted: dict[str, str] | None = None
    completed_hours = 0

    def _mark_hour(video: Mapping[str, Any], hour: Mapping[str, Any]) -> None:
        nonlocal completed_hours
        completed_hours += 1
        if on_progress is not None:
            on_progress({
                "phase": "titles", "completed_hours": completed_hours,
                "total_hours": total_hours, "platform": video["platform"],
                "video_id": video["video_id"], "source_hour": hour["source_hour"],
                "hour_status": hour["status"],
            })

    def _channel_key(video: Mapping[str, Any]) -> str | None:
        channel = " ".join(str(video.get("channel") or "").casefold().split())
        return channel or None

    ordered_hours: list[dict[str, Any]] = []
    for video_order, video in enumerate(prepared):
        if video.get("status") != "pending":
            continue
        channel_key = _channel_key(video)
        for hour in video["hours"]:
            wall_epoch = hour.get("_timeline_epoch")
            trusted_time = wall_epoch is not None
            hour["continuity_scope"] = (
                "channel_timeline" if trusted_time and channel_key else "source_vod_only"
            )
            hour["sequence_basis"] = (
                "trusted_broadcast_start" if trusted_time else "source_hour_only"
            )
            scope_key = (
                f"channel:{channel_key}"
                if trusted_time and channel_key
                else f"vod:{video['platform']}:{video['video_id']}"
            )
            sort_key = (
                (0, float(wall_epoch), channel_key or "", video_order, int(hour["source_hour"]))
                if trusted_time
                else (1, video_order, str(video["platform"]), str(video["video_id"]), int(hour["source_hour"]))
            )
            ordered_hours.append({
                "video": video,
                "hour": hour,
                "scope_key": scope_key,
                "sort_key": sort_key,
            })
    ordered_hours.sort(key=lambda item: item["sort_key"])

    titles_by_scope: dict[str, list[str]] = {}
    for sequence_order, item in enumerate(ordered_hours, start=1):
        video = item["video"]
        hour = item["hour"]
        hour["sequence_order"] = sequence_order
        if hour["status"] == "no_evidence":
            _mark_hour(video, hour)
            continue
        if aborted is not None:
            hour["status"] = "not_attempted"
            _mark_hour(video, hour)
            continue
        context = {
            "channel": video.get("channel"),
            "title": video.get("title"),
            "broadcast_time": hour.get("wall_start_at") or "unknown; source-hour order only",
            "sequence_basis": hour["sequence_basis"],
        }
        chapter = {
            "hour": hour["source_hour"],
            "source_context": context,
            "events": [
                {"sources": [evidence["kind"]], "snippets": [evidence["excerpt"]]}
                for evidence in hour["evidence"]
            ],
        }
        previous_titles = titles_by_scope.setdefault(item["scope_key"], [])
        try:
            title = generate_hour_titles(
                [chapter], adapter=adapter, availability_probe=ready_probe,
                model_dir=model_dir, api_key=api_key, base_url=base_url,
                extractive=False, previous_titles=previous_titles,
            )[0]
        except CannotMeasure as exc:
            hour["status"] = "generation_error"
            hour["error"] = {"code": exc.code, "reason": exc.reason, "detail": exc.detail}
            aborted = {"platform": video["platform"], "video_id": video["video_id"], "reason": exc.reason}
            _mark_hour(video, hour)
            continue
        hour["status"] = "generated"
        hour["title"] = title
        hour["title_source"] = "lfm2.5"
        previous_titles.append(title)
        if len(previous_titles) > MAX_CHAPTERS:
            del previous_titles[:-MAX_CHAPTERS]
        _mark_hour(video, hour)
        generated = sum(hour["status"] == "generated" for hour in video["hours"])
        video["status"] = "complete" if generated == len(video["hours"]) else "partial"

    for video in prepared:
        if video.get("status") == "pending":
            video["status"] = "unknown" if not video["hours"] else "partial"
        video.pop("_started_epoch", None)
        video.pop("_hours_count", None)

    narrative_sequence = [
        {
            "sequence_order": item["hour"]["sequence_order"],
            "sequence_basis": item["hour"]["sequence_basis"],
            "continuity_scope": item["hour"]["continuity_scope"],
            "platform": item["video"]["platform"],
            "video_id": item["video"]["video_id"],
            "channel": item["video"].get("channel"),
            "source_title": item["video"].get("title"),
            "source_hour": item["hour"]["source_hour"],
            "start_sec": item["hour"]["start_sec"],
            "end_sec": item["hour"]["end_sec"],
            "wall_start_at": item["hour"]["wall_start_at"],
            "wall_end_at": item["hour"]["wall_end_at"],
            "timestamp_provenance": item["hour"]["timestamp_provenance"],
            "status": item["hour"]["status"],
            "title": item["hour"].get("title"),
            "title_source": item["hour"].get("title_source"),
            "evidence": item["hour"]["evidence"],
        }
        for item in ordered_hours
    ]
    for item in ordered_hours:
        item["hour"].pop("_timeline_epoch", None)
    timed_video_count = sum(
        1 for video in prepared if video.get("timestamp_status") == "known"
    )
    untimed_video_count = sum(
        1 for video in prepared if video.get("timestamp_status") != "known" and video.get("hours")
    )
    chronology_status = (
        "partial_trusted_broadcast_timeline" if timed_video_count and untimed_video_count
        else "trusted_broadcast_timeline" if timed_video_count
        else "source_hour_only" if narrative_sequence
        else "unknown"
    )
    return {
        "schema": "vodrip.hour_titles.v1",
        "status": "complete" if all(v.get("status") == "complete" for v in prepared) else "partial",
        "total_hours": total_hours,
        "evidence_rows_max_per_hour": MAX_EVIDENCE_PER_SOURCE_PER_HOUR * 2,
        "evidence_rows_max_total": MAX_TOTAL_EVIDENCE_ROWS,
        "evidence_query_max_per_hour": MAX_EVIDENCE_SAMPLE_QUERIES_PER_HOUR,
        "evidence_query_max_total": MAX_TOTAL_EVIDENCE_SAMPLE_QUERIES,
        "title_generation_calls_max_total": MAX_TOTAL_TITLE_GENERATION_CALLS,
        "chronology_status": chronology_status,
        "narrative_sequence": narrative_sequence,
        "oracle_status": "not_run",
        "videos": prepared,
        "blocker": aborted,
    }
