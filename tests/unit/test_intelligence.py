import json

import pytest
from pydantic import ValidationError

from app.core.models.execution.adapter import LegacyCommandAdapter
from app.core.models.memory.memory import MemoryContext
from app.core.models.request import RequestModel
from app.core.runtime import CoreRuntime
from app.engines.intelligence import (
    ActionProposal,
    ClarificationResponse,
    ConversationResponse,
    IntelligenceEngine,
    IntelligenceUnavailableError,
    InvalidModelResponseError,
    ModelProvider,
    ModelProviderConfig,
    ModelResponse,
    PermissionLevel,
    ProviderTimeoutError,
    ProviderUnavailableError,
    StructuredOutputError,
    ToolRequestResponse,
)
from app.engines.intelligence.mock_provider import MockProvider


def _encode(result: dict[str, object]) -> str:
    return json.dumps(result)


def _scripted_result(result: dict[str, object]) -> list[str]:
    response = (
        str(result["message"])
        if result["kind"] == "conversation"
        else _encode(result)
    )
    return [_encode({"kind": result["kind"]}), response]


def _tool_request(
    *,
    tool_id: str = "edith.network:port-scan",
    arguments: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "kind": "tool_request",
        "proposal": {
            "action_id": "f965f5d2-8e7b-4ee7-81b7-3427941fbca1",
            "tool_id": tool_id,
            "arguments": {"target": "192.168.1.10"} if arguments is None else arguments,
            "explanation": "The user requested a host investigation.",
            "required_permission": "read_only",
        },
    }


def test_mock_provider_satisfies_provider_contract():
    provider = MockProvider([_encode({"kind": "conversation", "message": "Hello."})])

    assert isinstance(provider, ModelProvider)
    assert provider.health_check() is True
    assert isinstance(provider.generate((), None), ModelResponse)


def test_engine_rejects_an_object_that_does_not_implement_provider_contract():
    with pytest.raises(TypeError, match="ModelProvider"):
        IntelligenceEngine(object())


def test_engine_returns_valid_conversational_response():
    output = {"kind": "conversation", "message": "EDITH is an assistant."}
    provider = MockProvider(_scripted_result(output))
    engine = IntelligenceEngine(provider)

    result = engine.interpret(RequestModel(user_input="What is EDITH?", source="test"))

    assert result == ConversationResponse(kind="conversation", message="EDITH is an assistant.")


def test_engine_returns_a_valid_structured_tool_proposal_without_executing_it():
    provider = MockProvider(_scripted_result(_tool_request()))
    engine = IntelligenceEngine(provider)

    result = engine.interpret(RequestModel(user_input="Investigate 192.168.1.10", source="test"))

    assert isinstance(result, ToolRequestResponse)
    assert isinstance(result.proposal, ActionProposal)
    assert result.proposal.tool_id == "edith.network:port-scan"
    assert result.proposal.arguments == {"target": "192.168.1.10"}
    assert result.proposal.required_permission is PermissionLevel.READ_ONLY
    assert not hasattr(engine, "execute")


def test_engine_returns_clarification_when_required_information_is_missing():
    provider = MockProvider(
        _scripted_result(
            {
                "kind": "clarification",
                "question": "Which authorized host should I investigate?",
                "missing_information": ["target"],
            }
        )
    )

    result = IntelligenceEngine(provider).interpret(
        RequestModel(user_input="Investigate this address", source="test")
    )

    assert result == ClarificationResponse(
        kind="clarification",
        question="Which authorized host should I investigate?",
        missing_information=["target"],
    )


def test_engine_passes_request_context_configuration_and_schema_to_provider():
    provider = MockProvider(
        _scripted_result({"kind": "conversation", "message": "Found it."})
    )
    configuration = ModelProviderConfig(timeout_seconds=12, max_tokens=128)
    engine = IntelligenceEngine(provider, configuration)

    engine.interpret(
        RequestModel(user_input="What was the last host?", source="test"),
        {"last_target": "example.test"},
    )

    messages, passed_configuration = provider.calls[1]
    assert messages[0].role == "system"
    assert "example.test" in messages[1].content
    assert messages[2].content == "What was the last host?"
    assert passed_configuration is configuration


def test_engine_keeps_prior_user_context_separate_from_the_current_request():
    output = {"kind": "conversation", "message": "Here is more detail."}
    provider = MockProvider(_scripted_result(output))
    engine = IntelligenceEngine(provider)

    engine.interpret(
        RequestModel(user_input="Tell me more.", source="test"),
        {
            "history": [
                {"role": "user", "content": "Explain DNS."},
                {"role": "assistant", "content": "DNS maps names to IP addresses."},
            ]
        },
    )

    response_messages = provider.calls[1][0]
    context_message = response_messages[1].content
    assert "Explain DNS." in context_message
    assert "DNS maps names" not in context_message
    assert response_messages[-1].content == "Tell me more."


@pytest.mark.parametrize(
    "responses",
    [
        ["not json"],
        [_encode({"kind": "unknown"}), _encode({"kind": "conversation", "message": "ok"})],
        [_encode({"kind": "tool_request"}), "not json"],
        [_encode({"kind": "tool_request"}), '{"kind":"tool_request"}'],
        [
            _encode({"kind": "tool_request"}),
            _encode({"kind": "conversation", "message": "wrong category"}),
        ],
        [
            _encode({"kind": "tool_request"}),
            _encode(_tool_request(arguments="not an object")),
        ],
        [
            _encode({"kind": "tool_request"}),
            '{"kind":"tool_request","proposal":{},"unexpected":true}',
        ],
    ],
)
def test_engine_rejects_malformed_or_schema_invalid_structured_output(responses):
    with pytest.raises(StructuredOutputError):
        IntelligenceEngine(MockProvider(responses)).interpret(
            RequestModel(user_input="Please help", source="test")
        )


def test_engine_rejects_a_tool_proposal_with_an_invalid_tool_identifier():
    with pytest.raises(StructuredOutputError):
        IntelligenceEngine(
            MockProvider(_scripted_result(_tool_request(tool_id="unknown tool")))
        ).interpret(
            RequestModel(user_input="Do something", source="test")
        )


def test_engine_accepts_unknown_but_well_formed_tool_ids_as_non_executable_proposals():
    unknown_tool = _tool_request(tool_id="edith.future:unknown")
    result = IntelligenceEngine(MockProvider(_scripted_result(unknown_tool))).interpret(
        RequestModel(user_input="Use a future capability", source="test")
    )

    assert isinstance(result, ToolRequestResponse)
    assert result.proposal.tool_id == "edith.future:unknown"


def test_empty_model_response_raises_a_standardized_error():
    with pytest.raises(InvalidModelResponseError, match="empty response"):
        IntelligenceEngine(MockProvider([""])).interpret(
            RequestModel(user_input="Hello", source="test")
        )


def test_empty_whitespace_response_raises_a_standardized_error():
    with pytest.raises(InvalidModelResponseError, match="empty response"):
        IntelligenceEngine(MockProvider(["  \n"])).interpret(
            RequestModel(user_input="Hello", source="test")
        )


def test_engine_rejects_an_invalid_provider_response_envelope():
    class InvalidEnvelopeProvider:
        def generate(self, messages, configuration=None):
            return ModelResponse(content="")

        def generate_structured(self, messages, schema, configuration=None):
            return None

        def health_check(self):
            return True

    with pytest.raises(InvalidModelResponseError, match="response envelope"):
        IntelligenceEngine(InvalidEnvelopeProvider()).interpret(
            RequestModel(user_input="Hello", source="test")
        )


def test_provider_timeout_is_preserved():
    request = RequestModel(user_input="Hello", source="test")
    with pytest.raises(ProviderTimeoutError):
        IntelligenceEngine(MockProvider([ProviderTimeoutError("timeout")])).interpret(request)


def test_provider_unavailable_is_preserved_and_unhealthy_mock_reports_false():
    provider = MockProvider([ProviderUnavailableError("offline")], available=False)

    assert provider.health_check() is False
    with pytest.raises(ProviderUnavailableError):
        IntelligenceEngine(provider).interpret(RequestModel(user_input="Hello", source="test"))


def test_action_proposal_validates_required_fields_and_permission_category():
    with pytest.raises(ValidationError):
        ActionProposal(
            tool_id="edith.network:port-scan",
            arguments={"target": "example.test"},
            explanation="Check host.",
        )
    with pytest.raises(ValidationError):
        ActionProposal(
            tool_id="edith.network:port-scan",
            arguments={"target": "example.test"},
            explanation="Check host.",
            required_permission="admin",
        )


def test_runtime_interpretation_is_opt_in_and_does_not_execute_proposals():
    class ExecutionSpy:
        calls = 0

        def execute(self, request, context):
            self.calls += 1
            return "executed"

    request = RequestModel(user_input="Investigate 192.168.1.10", source="test")
    executor = ExecutionSpy()
    runtime = CoreRuntime(
        executor,
        MemoryContext(),
        intelligence_engine=IntelligenceEngine(MockProvider(_scripted_result(_tool_request()))),
    )

    result = runtime.interpret(request)

    assert isinstance(result, ToolRequestResponse)
    assert executor.calls == 0


def test_runtime_without_intelligence_provider_keeps_legacy_execution_and_no_mock_fallback():
    context = MemoryContext()
    runtime = CoreRuntime(LegacyCommandAdapter(context), context)

    with pytest.raises(IntelligenceUnavailableError):
        runtime.interpret(RequestModel(user_input="hello", source="test"))

    assert runtime.intelligence_engine is None
