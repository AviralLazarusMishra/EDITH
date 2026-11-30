import json
from io import BytesIO
from typing import Self
from urllib.error import HTTPError, URLError

import pytest
from pydantic import TypeAdapter

from app.core.models.request import RequestModel
from app.engines.intelligence import (
    ClarificationResponse,
    ConversationResponse,
    IntelligenceEngine,
    IntelligenceResult,
    ModelMessage,
    ModelProviderConfig,
    ModelResponse,
    ProviderMalformedResponseError,
    ProviderModelNotFoundError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    StructuredOutputError,
    ToolRequestResponse,
    ollama_provider,
)
from app.engines.intelligence.ollama_provider import OllamaProvider, OllamaProviderConfig
from tools.capabilities import register_default_capabilities


class FakeHTTPResponse:
    def __init__(self, value: object) -> None:
        self._body = json.dumps(value).encode("utf-8")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def _install_response(monkeypatch, response: object, requests: list | None = None) -> None:
    recorded_requests = [] if requests is None else requests

    def fake_urlopen(request, *, timeout):
        recorded_requests.append((request, timeout))
        return FakeHTTPResponse(response)

    monkeypatch.setattr(ollama_provider, "urlopen", fake_urlopen)


def _install_responses(
    monkeypatch,
    responses: list[object],
    requests: list | None = None,
) -> None:
    remaining = iter(responses)
    recorded_requests = [] if requests is None else requests

    def fake_urlopen(request, *, timeout):
        recorded_requests.append((request, timeout))
        return FakeHTTPResponse(next(remaining))

    monkeypatch.setattr(ollama_provider, "urlopen", fake_urlopen)


def _install_error(monkeypatch, error: Exception) -> None:
    def fake_urlopen(request, *, timeout):
        del request, timeout
        raise error

    monkeypatch.setattr(ollama_provider, "urlopen", fake_urlopen)


def _ollama_chat_response(content: str) -> dict[str, object]:
    return {
        "model": "qwen3:0.6b",
        "message": {"role": "assistant", "content": content},
        "done": True,
    }


def _tool_output() -> str:
    return json.dumps(
        {
            "kind": "tool_request",
            "proposal": {
                "action_id": "f965f5d2-8e7b-4ee7-81b7-3427941fbca1",
                "tool_id": "edith.network:port-scan",
                "arguments": {"target": "192.168.1.1"},
                "explanation": "The user requested a host scan.",
                "required_permission": "read_only",
            },
        }
    )


def test_generate_uses_native_chat_api_non_streaming_and_disables_thinking(monkeypatch):
    requests = []
    _install_response(monkeypatch, _ollama_chat_response("Hello."), requests)
    provider = OllamaProvider()

    response = provider.generate(
        [ModelMessage(role="user", content="Hello EDITH")],
        ModelProviderConfig(timeout_seconds=17, max_tokens=120),
    )

    request, timeout = requests[0]
    payload = json.loads(request.data)
    assert response == ModelResponse(content="Hello.")
    assert request.full_url == "http://localhost:11434/api/chat"
    assert timeout == 17
    assert payload["model"] == "qwen3:0.6b"
    assert payload["stream"] is False
    assert payload["think"] is False
    assert payload["options"]["num_predict"] == 120


def test_generate_structured_sends_the_pydantic_schema_as_ollama_format(monkeypatch):
    requests = []
    _install_response(monkeypatch, _ollama_chat_response('{"kind":"conversation","message":"Hi"}'), requests)
    provider = OllamaProvider()
    schema = {"type": "object", "properties": {"kind": {"const": "conversation"}}}

    provider.generate_structured([ModelMessage(role="user", content="Hi")], schema)

    payload = json.loads(requests[0][0].data)
    assert payload["format"] == schema
    assert payload["stream"] is False
    assert payload["think"] is False


def test_provider_inlines_recursive_pydantic_schema_for_ollama(monkeypatch):
    requests = []
    _install_response(monkeypatch, _ollama_chat_response('{"kind":"conversation","message":"Hi"}'), requests)
    schema = TypeAdapter(IntelligenceResult).json_schema()

    OllamaProvider().generate_structured(
        [ModelMessage(role="user", content="Hello")],
        schema,
    )

    ollama_schema = json.loads(requests[0][0].data)["format"]
    assert "$defs" not in ollama_schema
    assert "oneOf" in ollama_schema
    assert "additionalProperties" not in (
        ollama_schema["oneOf"][1]["properties"]["proposal"]["properties"]["arguments"]
    )


def test_provider_does_not_return_ollama_thinking_metadata(monkeypatch):
    _install_response(
        monkeypatch,
        {"message": {"role": "assistant", "content": "Hello.", "thinking": "private trace"}},
    )

    response = OllamaProvider().generate([ModelMessage(role="user", content="Hello")])

    assert response.content == "Hello."
    assert "private trace" not in response.content


@pytest.mark.parametrize(
    ("kind", "content", "expected_type"),
    [
        ("conversation", "Hello from Qwen.", ConversationResponse),
        ("tool_request", _tool_output(), ToolRequestResponse),
        (
            "clarification",
            '{"kind":"clarification","question":"Which host?","missing_information":["target"]}',
            ClarificationResponse,
        ),
    ],
)
def test_intelligence_engine_validates_each_ollama_result_kind(
    monkeypatch,
    kind: str,
    content: str,
    expected_type: type,
):
    _install_responses(
        monkeypatch,
        [
            _ollama_chat_response(json.dumps({"kind": kind})),
            _ollama_chat_response(content),
        ],
    )
    engine = IntelligenceEngine(
        OllamaProvider(),
        tool_registry=register_default_capabilities(),
    )

    result = engine.interpret(RequestModel(user_input="What should I do?", source="test"))

    assert isinstance(result, expected_type)


def test_context_with_history_is_passed_to_ollama_chat_payload(monkeypatch):
    captured_requests: list = []
    _install_responses(
        monkeypatch,
        [
            _ollama_chat_response('{"kind":"conversation"}'),
            _ollama_chat_response("Its main limitation is inspecting encrypted payloads."),
        ],
        requests=captured_requests,
    )
    engine = IntelligenceEngine(OllamaProvider(), max_history_messages=4)

    result = engine.interpret(
        RequestModel(user_input="What are its limitations?", source="test"),
        {
            "history": [
                {"role": "user", "content": "Explain what a firewall does."},
                {"role": "assistant", "content": "A firewall filters network traffic."},
            ]
        },
    )

    assert isinstance(result, ConversationResponse)
    assert len(captured_requests) == 2
    for request, _ in captured_requests:
        payload = json.loads(request.data.decode("utf-8"))
        roles_and_contents = [(m["role"], m["content"]) for m in payload["messages"]]
        assert roles_and_contents[1:] == [
            ("user", "Explain what a firewall does."),
            ("assistant", "A firewall filters network traffic."),
            ("user", "What are its limitations?"),
        ]


def test_intelligence_engine_rejects_malformed_and_missing_structured_fields(monkeypatch):
    request = RequestModel(user_input="Explain DNS", source="test")
    for content in ("not json", '{"kind":"conversation"}'):
        _install_responses(
            monkeypatch,
            [
                _ollama_chat_response('{"kind":"tool_request"}'),
                _ollama_chat_response(content),
            ],
        )
        with pytest.raises(StructuredOutputError):
            IntelligenceEngine(OllamaProvider()).interpret(request)


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"message": {}},
        {"message": {"content": None}},
        {"message": {"content": 42}},
        {"message": {"content": ""}},
    ],
)
def test_provider_rejects_missing_or_malformed_native_response_fields(monkeypatch, response):
    _install_response(monkeypatch, response)

    with pytest.raises(ProviderMalformedResponseError):
        OllamaProvider().generate([ModelMessage(role="user", content="hello")])


def test_provider_rejects_malformed_native_response_json(monkeypatch):
    class MalformedHTTPResponse(FakeHTTPResponse):
        def __init__(self) -> None:
            pass

        def read(self) -> bytes:
            return b"{"

    monkeypatch.setattr(ollama_provider, "urlopen", lambda *_args, **_kwargs: MalformedHTTPResponse())

    with pytest.raises(ProviderMalformedResponseError, match="malformed JSON"):
        OllamaProvider().generate([ModelMessage(role="user", content="hello")])


def test_connection_refused_maps_to_provider_unavailable(monkeypatch):
    _install_error(monkeypatch, URLError(ConnectionRefusedError("refused")))

    with pytest.raises(ProviderUnavailableError):
        OllamaProvider().health_check()


def test_request_timeout_maps_to_provider_timeout(monkeypatch):
    _install_error(monkeypatch, URLError(TimeoutError("timed out")))

    with pytest.raises(ProviderTimeoutError):
        OllamaProvider().health_check()


def test_model_not_found_http_response_is_standardized(monkeypatch):
    error = HTTPError(
        "http://localhost:11434/api/chat",
        404,
        "Not Found",
        None,
        BytesIO(json.dumps({"error": "model 'qwen3:0.6b' not found"}).encode()),
    )
    _install_error(monkeypatch, error)

    with pytest.raises(ProviderModelNotFoundError, match="ollama pull qwen3:0.6b"):
        OllamaProvider().generate([ModelMessage(role="user", content="hello")])


def test_health_check_confirms_configured_model_is_installed(monkeypatch):
    requests = []
    _install_response(
        monkeypatch,
        {"models": [{"name": "qwen3:0.6b", "model": "qwen3:0.6b"}]},
        requests,
    )

    provider = OllamaProvider(OllamaProviderConfig(timeout_seconds=4))

    assert provider.health_check() is True
    assert requests[0][0].full_url.endswith("/api/tags")
    assert requests[0][1] == 4


def test_health_check_reports_missing_model_with_pull_command(monkeypatch):
    _install_response(monkeypatch, {"models": []})

    with pytest.raises(ProviderModelNotFoundError, match="ollama pull qwen3:0.6b"):
        OllamaProvider().health_check()


def test_configurable_base_url_model_and_timeout_are_used(monkeypatch):
    requests = []
    _install_response(monkeypatch, _ollama_chat_response("Hi."), requests)
    provider = OllamaProvider(
        OllamaProviderConfig(
            base_url="http://ollama.local:11434/",
            model="qwen3:0.6b",
            timeout_seconds=9,
        )
    )

    provider.generate([ModelMessage(role="user", content="hello")])

    request, timeout = requests[0]
    assert request.full_url == "http://ollama.local:11434/api/chat"
    assert json.loads(request.data)["model"] == "qwen3:0.6b"
    assert timeout == 9
