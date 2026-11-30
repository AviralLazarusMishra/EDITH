import json

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.capabilities import ToolContext, ToolMetadata, ToolRegistry, ToolResult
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
from tools.capabilities import register_default_capabilities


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
    engine = IntelligenceEngine(provider, tool_registry=register_default_capabilities())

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


def test_engine_keeps_prior_user_and_assistant_context_ordered_and_separate():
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
    assert [(m.role, m.content) for m in response_messages[1:]] == [
        ("user", "Explain DNS."),
        ("assistant", "DNS maps names to IP addresses."),
        ("user", "Tell me more."),
    ]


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


def test_engine_rejects_unknown_capability_identifier():
    unknown_tool = _tool_request(tool_id="edith.future:unknown")
    with pytest.raises(StructuredOutputError, match="Unknown or inactive capability"):
        IntelligenceEngine(
            MockProvider(_scripted_result(unknown_tool)),
            tool_registry=register_default_capabilities(),
        ).interpret(RequestModel(user_input="Use a future capability", source="test"))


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
        intelligence_engine=IntelligenceEngine(
            MockProvider(_scripted_result(_tool_request())),
            tool_registry=register_default_capabilities(),
        ),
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


class _PingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = Field(min_length=1)
    count: int = Field(default=1, ge=1)


class _PingCapability:
    def __init__(self, *, active: bool = True) -> None:
        self.metadata = ToolMetadata(
            tool_id="edith.network:ping",
            name="Ping",
            description="Check host reachability.",
            version="1.0.0",
            category="network",
            active=active,
        )
        self.input_model = _PingInput
        self.required_permission = "read_only"
        self.executed = False

    def execute(self, inputs: _PingInput, context: ToolContext) -> ToolResult:
        self.executed = True
        return ToolResult(
            success=True,
            tool_id=self.metadata.tool_id,
            data={"host": inputs.host},
            message="ok",
            duration_ms=1.0,
        )


def test_dynamic_capability_discovery_exposes_metadata_schema_and_permission():
    registry = ToolRegistry()
    ping_tool = _PingCapability(active=True)
    registry.register(ping_tool)
    proposal = _tool_request(tool_id="edith.network:ping", arguments={"host": "127.0.0.1"})
    provider = MockProvider(_scripted_result(proposal))
    engine = IntelligenceEngine(provider, tool_registry=registry)

    result = engine.interpret(RequestModel(user_input="Ping 127.0.0.1", source="test"))

    assert isinstance(result, ToolRequestResponse)
    assert result.proposal.tool_id == "edith.network:ping"
    assert ping_tool.executed is False
    intent_system_prompt = provider.calls[0][0][0].content
    response_system_prompt = provider.calls[1][0][0].content
    for prompt in (intent_system_prompt, response_system_prompt):
        assert "edith.network:ping" in prompt
        assert "Check host reachability." in prompt
        assert '"host"' in prompt
        assert '"required_permission":"read_only"' in prompt
        assert '"available":true' in prompt


def test_inactive_capability_is_excluded_from_prompt_and_rejected():
    registry = ToolRegistry()
    registry.register(_PingCapability(active=False))
    proposal = _tool_request(tool_id="edith.network:ping", arguments={"host": "127.0.0.1"})
    provider = MockProvider(_scripted_result(proposal))
    engine = IntelligenceEngine(provider, tool_registry=registry)

    with pytest.raises(StructuredOutputError, match="Unknown or inactive capability"):
        engine.interpret(RequestModel(user_input="Ping 127.0.0.1", source="test"))

    assert "edith.network:ping" not in provider.calls[0][0][0].content
    assert "Available capabilities: none." in provider.calls[0][0][0].content


def test_empty_registry_handles_conversation_and_rejects_tool_proposals():
    empty_registry = ToolRegistry()
    conv_provider = MockProvider(
        _scripted_result({"kind": "conversation", "message": "I have no active tools."})
    )
    conv_engine = IntelligenceEngine(conv_provider, tool_registry=empty_registry)

    conv_result = conv_engine.interpret(RequestModel(user_input="What can you do?", source="test"))
    assert isinstance(conv_result, ConversationResponse)
    assert "Available capabilities: none." in conv_provider.calls[1][0][0].content

    tool_provider = MockProvider(_scripted_result(_tool_request()))
    tool_engine = IntelligenceEngine(tool_provider, tool_registry=empty_registry)
    with pytest.raises(StructuredOutputError, match="Unknown or inactive capability"):
        tool_engine.interpret(RequestModel(user_input="Scan 192.168.1.1", source="test"))


def test_proposed_arguments_are_validated_against_capability_input_schema():
    registry = ToolRegistry()
    registry.register(_PingCapability())
    invalid_proposal = _tool_request(
        tool_id="edith.network:ping",
        arguments={"wrong_field": "127.0.0.1"},
    )
    engine = IntelligenceEngine(
        MockProvider(_scripted_result(invalid_proposal)),
        tool_registry=registry,
    )

    with pytest.raises(StructuredOutputError, match="Proposed arguments are invalid"):
        engine.interpret(RequestModel(user_input="Ping 127.0.0.1", source="test"))


def test_context_history_limit_retains_most_recent_user_and_assistant_turns():
    provider = MockProvider(
        _scripted_result({"kind": "conversation", "message": "Limited by encryption."})
    )
    engine = IntelligenceEngine(provider, max_history_messages=2)

    engine.interpret(
        RequestModel(user_input="What are its limitations?", source="test"),
        {
            "history": [
                {"role": "user", "content": "Old user question."},
                {"role": "assistant", "content": "Old assistant answer."},
                {"role": "user", "content": "Explain what a firewall does."},
                {"role": "assistant", "content": "A firewall filters network traffic."},
            ]
        },
    )

    for call_messages, _ in provider.calls:
        history_slice = [(m.role, m.content) for m in call_messages[1:]]
        assert history_slice == [
            ("user", "Explain what a firewall does."),
            ("assistant", "A firewall filters network traffic."),
            ("user", "What are its limitations?"),
        ]


def test_follow_up_reference_receives_prior_clarification_context_in_both_calls():
    registry = ToolRegistry()
    registry.register(_PingCapability())
    proposal = _tool_request(tool_id="edith.network:ping", arguments={"host": "wlan0"})
    provider = MockProvider(_scripted_result(proposal))
    engine = IntelligenceEngine(provider, tool_registry=registry, max_history_messages=4)

    result = engine.interpret(
        RequestModel(user_input="The wireless one.", source="test"),
        {
            "history": [
                {"role": "user", "content": "I want to inspect my local network."},
                {"role": "assistant", "content": "Which interface or target?"},
            ]
        },
    )

    assert isinstance(result, ToolRequestResponse)
    assert result.proposal.arguments == {"host": "wlan0"}
    for call_messages, _ in provider.calls:
        assert [(m.role, m.content) for m in call_messages[1:]] == [
            ("user", "I want to inspect my local network."),
            ("assistant", "Which interface or target?"),
            ("user", "The wireless one."),
        ]
