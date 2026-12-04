"""Section 3 contract: deterministic, context-continuous hour titles.

The real generator is exercised in every test. Only the chat-completions
transport (the same boundary as routers.ai._post_chat_completion) and the
loopback model readiness probe are replaced by in-memory fakes: no external
HTTP, no model bytes, no writes outside this test process. A missing model or
server MUST raise
the typed CANNOT-MEASURE refusal instead of inventing a title.
"""
from __future__ import annotations

import sys
import io
import json
import hashlib
import os
import urllib.error
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from services import hour_titles  # noqa: E402


@pytest.mark.asyncio
async def test_local_adapter_ignores_general_ai_settings_and_disables_proxy(monkeypatch):
    from routers import ai

    monkeypatch.setenv("VODRIP_AI_BASE_URL", "https://external.invalid/v1")
    monkeypatch.setenv("VODRIP_AI_API_KEY", "unrelated-key")
    monkeypatch.delenv("VODRIP_LFM_BASE_URL", raising=False)
    monkeypatch.delenv("VODRIP_LFM_API_KEY", raising=False)

    async def post(api_key, payload, *, base_url, trust_env):
        assert api_key == "local"
        assert base_url == hour_titles.DEFAULT_BASE_URL
        assert trust_env is False
        return _Response("A faca reaparece")

    monkeypatch.setattr(ai, "_post_chat_completion", post)
    await hour_titles._default_adapter(hour_titles._resolve_api_key(None), {})

    monkeypatch.setenv("VODRIP_LFM_BASE_URL", "https://external.invalid/v1")
    with pytest.raises(hour_titles.CannotMeasure, match="model-server-not-local"):
        await hour_titles._default_adapter("local", {})


@pytest.mark.asyncio
async def test_in_process_runtime_transport_is_selected_when_available(monkeypatch, tmp_path):
    calls = []

    async def local_adapter(model_path, payload):
        calls.append((model_path, payload))
        return _Response("Ranking anunciado no chat")

    async def http_adapter(*_args, **_kwargs):
        raise AssertionError("in-process runtime must not call the HTTP server")

    monkeypatch.setattr(hour_titles, "_local_adapter", local_adapter)
    monkeypatch.setattr(hour_titles, "_default_adapter", http_adapter)
    local = lambda _path: hour_titles.ModelAvailability(
        True, tmp_path / "model.gguf", model_id="lfm.gguf", transport="python",
    )

    titles = await hour_titles.agenerate_hour_titles(
        _chapters()[:1], availability_probe=local,
    )

    assert titles == ["Ranking anunciado no chat"]
    assert len(calls) == 1
    assert calls[0][0] == tmp_path / "model.gguf"
    assert "messages" in calls[0][1]


class _Response:
    """Minimal stand-in for the httpx.Response fields the adapter reads."""

    def __init__(self, content: str, status_code: int = 200):
        self.status_code = status_code
        self._content = content

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


def test_extractive_menu_prefers_quotes_about_the_requested_topic():
    events = ["Achei uma faca amaldiçoada", "Esfaqueei dois velhos", "Não aconteceu nada"]
    options = hour_titles._extractive_options({"query": "faca amaldiçoada", "events": events})
    assert options
    assert all("faca amaldiçoada" in option for option in options)
    assert any("Esfaqueei dois velhos" in option for option in options)
    assert hour_titles._extractive_options({"query": "tema ausente", "events": events})


@pytest.mark.parametrize("context, statement", [
    ("Lúcia, você tem um objetivo.", "Você tem na sua mão faca amaldiçoada."),
    ("Eu não sei onde está o baú.", "Tem uma faca amaldiçoada."),
])
def test_extractive_menu_preserves_context_from_the_same_snippet(context, statement):
    options = hour_titles._extractive_options({
        "query": "faca amaldiçoada",
        "events": [
            {"sources": ["transcript"], "snippets": ["Uma faca amaldiçoada. Como que uma faca amaldiçoada?"]},
            {"sources": ["transcript"], "snippets": [f"{context}\n{statement}"]},
        ],
    })
    assert options == [f'[transcript] “{context} {statement}”']


class _FakeAdapter:
    """Deterministic chat-completions adapter injected at the HTTP boundary."""

    def __init__(self, answers: dict[int, str] | None = None):
        self.answers = answers or {}
        self.payloads: list[dict] = []
        self.api_keys: list[str] = []

    def __call__(self, api_key: str, payload: dict) -> _Response:
        self.api_keys.append(api_key)
        self.payloads.append(payload)
        user = payload["messages"][-1]["content"]
        hour = int(user.split("Hour ", 1)[1].splitlines()[0])
        if hour in self.answers:
            return _Response(self.answers[hour])
        return _Response(f"Titulo hour {hour}: evento registrado")


def _chapters() -> list[dict]:
    return [
        {"hour": 1, "events": [{"text": "chat: anunciou o ranking"}]},
        {
            "hour": 2,
            "events": [
                {"text": "chat: servidor caiu"},
                {"snippet": "transcript: voltou depois de 5 minutos"},
                {"snippets": ["chat: voltou", "transcript: retomou o ranking"]},
            ],
        },
    ]


def _present(model_dir: Path) -> hour_titles.ModelAvailability:
    return hour_titles.ModelAvailability(True, model_dir)


def _fixture_model_bytes(monkeypatch) -> bytes:
    payload = b"fixture"
    monkeypatch.setattr(hour_titles, "EXPECTED_SIZE", len(payload))
    monkeypatch.setattr(hour_titles, "EXPECTED_SHA256", hashlib.sha256(payload).hexdigest())
    return payload


@pytest.fixture(autouse=True)
def _clean_title_cache():
    hour_titles.clear_cache()
    yield
    hour_titles.clear_cache()


def test_second_title_receives_first_title_and_events():
    adapter = _FakeAdapter(
        {
            1: "Ranking anunciado no chat",
            2: "Servidor caiu depois do ranking",
        }
    )
    titles = hour_titles.generate_hour_titles(
        _chapters(), adapter=adapter, availability_probe=_present, api_key="local"
    )

    assert titles == ["Ranking anunciado no chat", "Servidor caiu depois do ranking"]
    assert all(len(title) <= hour_titles.MAX_TITLE_CHARS for title in titles)
    first_prompt = adapter.payloads[0]["messages"][-1]["content"]
    second_prompt = adapter.payloads[1]["messages"][-1]["content"]
    assert "chat: anunciou o ranking" in first_prompt
    assert "transcript: voltou depois de 5 minutos" in second_prompt
    assert "chat: voltou transcript: retomou o ranking" in second_prompt
    # Continuity is the whole point: hour 2 sees hour 1's emitted title.
    assert titles[0] in second_prompt
    assert "Previous titles:" in second_prompt
    for payload in adapter.payloads:
        assert payload["temperature"] == 0
        assert payload["seed"] == hour_titles.SEED
        assert payload["model"] == hour_titles.MODEL_ID


def test_repeat_generation_is_deterministic_and_reuses_cache():
    adapter = _FakeAdapter({1: "Ranking anunciado no chat", 2: "Servidor caiu após o ranking"})
    chapters = _chapters()
    first = hour_titles.generate_hour_titles(
        chapters, adapter=adapter, availability_probe=_present, api_key="local"
    )
    first_payloads = list(adapter.payloads)
    second = hour_titles.generate_hour_titles(
        chapters, adapter=adapter, availability_probe=_present, api_key="local"
    )

    assert first == second
    assert adapter.payloads == first_payloads
    # Same bounded prompt key -> one session per batch, no repeat model calls.
    assert len(adapter.payloads) == 2


def test_missing_model_refuses_with_typed_cannot_measure():
    class _MustNotCall:
        def __call__(self, api_key, payload):
            raise AssertionError("adapter must not run when the GGUF is absent")

    adapter = _MustNotCall()
    missing = Path("H:/VOD.RIP-models/__hour_titles_absent__")
    with pytest.raises(hour_titles.CannotMeasure) as caught:
        hour_titles.generate_hour_titles(
            _chapters(),
            adapter=adapter,
            model_dir=missing,
            availability_probe=hour_titles.probe_local_model,
        )

    assert caught.value.code == "CANNOT-MEASURE"
    assert caught.value.reason.startswith("model-not-present")


def test_model_probe_requires_expected_local_server_model(tmp_path, monkeypatch):
    fixture = _fixture_model_bytes(monkeypatch)
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    gguf = model_dir / hour_titles.GGUF_FILE
    gguf.write_bytes(fixture)
    monkeypatch.setenv("VODRIP_LFM_BASE_URL", "http://127.0.0.1:9931/v1")
    # This test isolates server model matching from any installed local runtime.
    monkeypatch.setattr(hour_titles.importlib.util, "find_spec", lambda _name: None)

    class _Opener:
        def open(self, request, *, timeout):
            assert request.full_url == "http://127.0.0.1:9931/v1/models"
            assert request.get_method() == "GET"
            assert timeout == 0.75
            return io.BytesIO(json.dumps({"data": [{"id": hour_titles.GGUF_FILE}]}).encode())

    monkeypatch.setattr(hour_titles.urllib.request, "build_opener", lambda *_: _Opener())
    ready = hour_titles.probe_local_model(model_dir)
    assert ready.present is True
    assert ready.path == gguf
    assert ready.model_id == hour_titles.GGUF_FILE

    class _WrongModelOpener:
        def open(self, request, *, timeout):
            return io.BytesIO(json.dumps({"data": [{"id": "some-other-model"}]}).encode())

    monkeypatch.setattr(hour_titles.urllib.request, "build_opener", lambda *_: _WrongModelOpener())
    mismatch = hour_titles.probe_local_model(model_dir)
    assert mismatch.present is False
    assert mismatch.reason == "model-server-model-mismatch"


def test_model_probe_falls_back_to_installed_local_runtime(tmp_path, monkeypatch):
    fixture = _fixture_model_bytes(monkeypatch)
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    gguf = model_dir / hour_titles.GGUF_FILE
    gguf.write_bytes(fixture)
    original_find_spec = hour_titles.importlib.util.find_spec
    monkeypatch.setattr(
        hour_titles.importlib.util,
        "find_spec",
        lambda name: object() if name == "llama_cpp" else original_find_spec(name),
    )

    class _UnavailableOpener:
        def open(self, request, *, timeout):
            raise urllib.error.URLError(ConnectionRefusedError("no local server"))

    monkeypatch.setattr(hour_titles.urllib.request, "build_opener", lambda *_: _UnavailableOpener())
    availability = hour_titles.probe_local_model(model_dir)

    assert availability.present is True
    assert availability.path == gguf
    assert availability.transport == "python"
    assert availability.reason.startswith("in-process-runtime:model-server-unreachable")


def test_in_process_model_load_is_bounded_cached_and_released(tmp_path, monkeypatch):
    from types import SimpleNamespace

    fixture = _fixture_model_bytes(monkeypatch)
    model_path = tmp_path / hour_titles.GGUF_FILE
    model_path.write_bytes(fixture)
    constructor_calls = []

    class _FakeLlama:
        def __init__(self, **kwargs):
            constructor_calls.append(kwargs)

    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=_FakeLlama))
    numeric_env = (
        "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
    )
    for key in numeric_env:
        monkeypatch.setenv(key, "20")
    hour_titles.release_local_model()
    try:
        first = hour_titles._load_local_model(model_path)
        second = hour_titles._load_local_model(model_path)

        assert first is second
        assert len(constructor_calls) == 1
        assert constructor_calls[0] == {
            "model_path": str(model_path.resolve()),
            "n_ctx": 2048,
            "n_threads": 2,
            "n_threads_batch": 2,
            "n_batch": 128,
            "n_gpu_layers": 0,
            "use_mmap": True,
            "verbose": False,
        }
        assert all(
            os.environ[key] == "2"
            for key in numeric_env
        )
    finally:
        hour_titles.release_local_model()

    assert hour_titles._LOCAL_MODEL is None
    assert hour_titles._LOCAL_MODEL_PATH is None


def test_model_probe_reports_unreachable_server_before_generation(tmp_path, monkeypatch):
    fixture = _fixture_model_bytes(monkeypatch)
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / hour_titles.GGUF_FILE).write_bytes(fixture)
    monkeypatch.setattr(hour_titles.importlib.util, "find_spec", lambda _name: None)

    class _UnavailableOpener:
        def open(self, request, *, timeout):
            raise urllib.error.URLError(ConnectionRefusedError("no local server"))

    monkeypatch.setattr(hour_titles.urllib.request, "build_opener", lambda *_: _UnavailableOpener())
    with pytest.raises(hour_titles.CannotMeasure) as caught:
        hour_titles.generate_hour_titles(
            _chapters(), adapter=object(), model_dir=model_dir,
            availability_probe=hour_titles.probe_local_model,
        )
    assert caught.value.reason == "model-server-not-ready"
    assert "model-server-unreachable" in caught.value.detail


@pytest.mark.parametrize("title", ["Nova Alegria na Sala de Jogo", "Objetivo em jogo, tensão crescente"])
def test_unrelated_local_title_is_refused(title):
    adapter = _FakeAdapter({1: title})
    with pytest.raises(hour_titles.CannotMeasure) as caught:
        hour_titles.generate_hour_titles(
            [{"hour": 1, "events": [{"snippets": ["Lúcia tem um objetivo e segura a faca amaldiçoada"]}]}],
            adapter=adapter,
            availability_probe=_present,
            api_key="local",
        )
    assert caught.value.reason == "ungrounded-title"


def test_generic_or_overlong_output_is_refused_not_published():
    generic = hour_titles.generate_hour_titles.__doc__  # keeps import honest
    assert generic  # the generator documents the refusal contract

    adapter = _FakeAdapter({1: "Hour 1"})
    with pytest.raises(hour_titles.CannotMeasure) as caught:
        hour_titles.generate_hour_titles(
            [{"hour": 1, "events": [{"text": "chat: ranking"}]}],
            adapter=adapter,
            availability_probe=_present,
            api_key="local",
        )
    assert caught.value.code == "CANNOT-MEASURE"
    assert caught.value.reason == "generic-title"


def test_extractive_mode_uses_ordered_cited_options_and_llama_grammar():
    class ChooseSecond:
        def __init__(self):
            self.payloads = []

        def __call__(self, api_key, payload):
            self.payloads.append(payload)
            return _Response("2")

    adapter = ChooseSecond()
    chapter = {
        "hour": 1,
        "events": [{
            "sources": ["chat"],
            "snippets": ["O monstro voltou.", "A porta fechou."],
        }],
    }
    title = hour_titles.generate_hour_titles(
        [chapter], adapter=adapter, availability_probe=_present,
        api_key="local", extractive=True,
    )[0]

    assert title == '[chat] “O monstro voltou.”'
    payload = adapter.payloads[0]
    assert payload["grammar"] == 'root ::= "1" | "2" | "3"'
    assert payload["max_tokens"] == 2
    assert "1. [chat] “O monstro voltou.” + [chat] “A porta fechou.”" in payload["messages"][-1]["content"]
    assert "2. [chat] “O monstro voltou.”" in payload["messages"][-1]["content"]
    assert payload["messages"][0]["content"].startswith("Select the best exact cited excerpt")


@pytest.mark.parametrize("answer", ["0", "2", "1.", "a quote from the VOD"])
def test_extractive_mode_rejects_non_exact_or_out_of_range_choices(answer):
    adapter = _FakeAdapter({1: answer})
    with pytest.raises(hour_titles.CannotMeasure) as caught:
        hour_titles.generate_hour_titles(
            [{"hour": 1, "events": [{"snippet": "The dragon returned."}]}],
            adapter=adapter, availability_probe=_present,
            api_key="local", extractive=True,
        )
    assert caught.value.reason == "invalid-extractive-choice"


def test_extractive_mode_skips_incomplete_tail_and_ambiguous_attribution():
    options = hour_titles._extractive_options({
        "events": [{
            "sources": ["chat", "transcript"],
            "snippets": ["The gate opened. The last sentence is cut" + "x" * 180],
        }],
    })
    assert options == ['[event] “The gate opened.”']
    assert all(len(option) <= hour_titles.MAX_TITLE_CHARS for option in options)


def test_extractive_options_do_not_truncate_long_complete_quotes():
    phrase = "A whole sentence with enough words " * 5
    options = hour_titles._extractive_options({"events": [{"sources": ["transcript"], "snippets": [phrase + "."]}]})
    assert options == []


def test_free_and_extractive_modes_have_separate_cache_entries():
    class ModeAdapter:
        def __init__(self):
            self.payloads = []

        def __call__(self, api_key, payload):
            self.payloads.append(payload)
            user = payload["messages"][-1]["content"]
            return _Response("1" if "Choose the best exact citation" in user else "Servidor caiu e voltou ranking")

    adapter = ModeAdapter()
    chapter = [{"hour": 1, "events": [{"text": "Servidor caiu e voltou ranking."}]}]
    free = hour_titles.generate_hour_titles(
        chapter, adapter=adapter, availability_probe=_present, api_key="local",
    )
    extracted = hour_titles.generate_hour_titles(
        chapter, adapter=adapter, availability_probe=_present, api_key="local", extractive=True,
    )
    hour_titles.generate_hour_titles(chapter, adapter=adapter, availability_probe=_present, api_key="local")
    hour_titles.generate_hour_titles(
        chapter, adapter=adapter, availability_probe=_present, api_key="local", extractive=True,
    )

    assert free == ["Servidor caiu e voltou ranking"]
    assert extracted == ['[event] “Servidor caiu e voltou ranking.”']
    assert len(adapter.payloads) == 2
