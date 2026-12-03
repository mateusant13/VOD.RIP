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
A missing GGUF raises the typed ``CannotMeasure`` refusal: no title is invented.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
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


def probe_local_model(model_dir: Path | str | None = None) -> ModelAvailability:
    """Cheap presence check: the downloader already verified the sha256."""
    raw = str(model_dir or os.environ.get("VODRIP_LFM_DIR") or MODEL_DIR)
    path = Path(raw).expanduser().resolve(strict=False)
    if path.drive.lower() == "c:":
        return ModelAvailability(False, path, "model-dir-on-C")
    gguf = path / GGUF_FILE
    if not gguf.is_file():
        return ModelAvailability(False, gguf, "no-gguf")
    try:
        if gguf.stat().st_size <= 0:
            return ModelAvailability(False, gguf, "empty-gguf")
    except OSError as exc:
        return ModelAvailability(False, gguf, f"stat-failed:{exc}")
    return ModelAvailability(True, gguf)


_TITLE_CACHE: "OrderedDict[str, str]" = OrderedDict()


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
    return (
        f"Hour {hour}\n\nPrevious titles:\n{prior}\n\nEvents this hour:\n{events}"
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
) -> list[str]:
    """Title_i = model(events of hour i + titles 1..i-1); never invent."""
    availability = availability_probe(model_dir)
    if not availability.present:
        raise CannotMeasure("model-not-present", availability.reason or str(availability.path))

    rows = list(chapters)[:MAX_CHAPTERS]
    if not rows:
        raise CannotMeasure("no-chapters")

    key = _resolve_api_key(api_key)
    chat = adapter or (lambda key, payload: _default_adapter(key, payload, base_url))
    titles: list[str] = []
    for chapter in rows:
        if not isinstance(chapter, Mapping):
            raise CannotMeasure("bad-chapter", type(chapter).__name__)
        options = _extractive_options(chapter) if extractive else []
        if extractive and not options:
            raise CannotMeasure("no-extractive-options")
        prompt = (
            _extractive_prompt(chapter, titles, options)
            if extractive else _prompt(chapter, titles)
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
) -> list[str]:
    """Synchronous entry point: one bounded event loop, never a blocking loop."""
    kwargs: dict[str, Any] = {
        "adapter": adapter,
        "availability_probe": availability_probe,
        "model_dir": model_dir,
        "api_key": api_key,
        "base_url": base_url,
        "extractive": extractive,
    }
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(agenerate_hour_titles(chapters, **kwargs))
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="hour-titles") as pool:
        return pool.submit(
            lambda: asyncio.run(agenerate_hour_titles(chapters, **kwargs))
        ).result()
