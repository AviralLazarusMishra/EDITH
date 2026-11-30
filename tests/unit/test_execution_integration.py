import json

from pydantic import BaseModel

import main as main_module
from app.core.capabilities import (
    AuthorizationDecision,
    AuthorizationPolicy,
    AuthorizationPolicyConfig,
    ToolContext,
    ToolExecutor,
    ToolMetadata,
    ToolRegistry,
    ToolResult,
)
from app.core.models.execution.adapter import LegacyCommandAdapter
from app.core.models.memory.memory import MemoryContext
from app.core.models.request import RequestModel
from app.core.models.task import TaskStatus
from app.core.runtime import CoreRuntime
from app.engines.intelligence import IntelligenceEngine
from app.engines.intelligence.mock_provider import MockProvider
from app.engines.intelligence.models import ActionProposal, PermissionLevel


class _ProbeInput(BaseModel):
    target: str


class _ProbeTool:
    def __init__(
        self,
        tool_id: str = "edith.test:probe",
        *,
        permission: str = "sensitive",
        fail: bool = False,
    ) -> None:
        self.metadata = ToolMetadata(
            tool_id=tool_id,
            name="Probe",
            description="Probe target.",
            version="1.0.0",
            category="test",
            active=True,
        )
        self.input_model = _ProbeInput
        self.required_permission = permission
        self._fail = fail
        self.calls = 0

    def execute(self, inputs: _ProbeInput, context: ToolContext) -> ToolResult:
        del context
        self.calls += 1
        if self._fail:
            raise RuntimeError("boom")
        return ToolResult(
            success=True,
            tool_id=self.metadata.tool_id,
            data={"target": inputs.target, "open_ports": [443]},
            message=f"Port 443 is open on {inputs.target}.",
            duration_ms=2.0,
        )


def _runtime_with_tool(
    tool: _ProbeTool,
    responses: list[str],
    *,
    policy_config: AuthorizationPolicyConfig | None = None,
) -> tuple[CoreRuntime, MockProvider]:
    registry = ToolRegistry()
    registry.register(tool)
    context = MemoryContext()
    provider = MockProvider(responses)
    policy = AuthorizationPolicy(registry, policy_config)
    executor = ToolExecutor(registry)
    runtime = CoreRuntime(
        LegacyCommandAdapter(context),
        context,
        intelligence_engine=IntelligenceEngine(provider, tool_registry=registry),
        authorization_policy=policy,
        tool_executor=executor,
    )
    return runtime, provider


def test_runtime_confirmation_workflow_blocks_until_approved_then_executes():
    tool = _ProbeTool(permission="sensitive")
    proposal = ActionProposal(
        tool_id="edith.test:probe",
        arguments={"target": "my-server.local"},
        explanation="Check port 443.",
        required_permission=PermissionLevel.READ_ONLY,  # ignored by policy
    )
    runtime, _ = _runtime_with_tool(tool, ['{"kind":"conversation","message":"unused"}'])
    request = RequestModel(user_input="Check port 443 on my-server.local", source="test")

    outcome = runtime.handle_proposal(request, proposal)
    assert outcome.status == "CONFIRMATION_REQUIRED"
    assert outcome.pending_confirmation is not None
    assert tool.calls == 0

    executed = runtime.confirm_and_execute(
        request,
        proposal,
        outcome.pending_confirmation.confirmation_id,
    )
    assert executed.status == "EXECUTED"
    assert executed.execution_result is not None
    assert executed.execution_result.success is True
    assert tool.calls == 1
    task = runtime.task_manager.get_task(executed.execution_result.task_id)
    assert task.status is TaskStatus.COMPLETED


def test_runtime_denied_proposal_never_executes():
    tool = _ProbeTool(permission="privileged")
    proposal = ActionProposal(
        tool_id="edith.test:probe",
        arguments={"target": "my-server.local"},
        explanation="Privileged probe.",
        required_permission=PermissionLevel.READ_ONLY,
    )
    runtime, _ = _runtime_with_tool(tool, ['{"kind":"conversation","message":"unused"}'])
    request = RequestModel(user_input="Run probe", source="test")

    outcome = runtime.handle_proposal(request, proposal)
    assert outcome.status == "DENIED"
    assert tool.calls == 0
    assert outcome.execution_result is not None
    assert outcome.execution_result.success is False


def test_runtime_blocks_legacy_command_adapter_when_authorization_policy_is_active():
    tool = _ProbeTool()
    runtime, _ = _runtime_with_tool(tool, ['{"kind":"conversation","message":"unused"}'])
    request = RequestModel(user_input="scan 127.0.0.1", source="test")

    result = runtime.execute(request)

    assert result.success is False
    assert result.error_info is not None
    assert result.error_info.code == "AUTHORIZATION_DENIED"


def test_cli_end_to_end_confirmation_execution_and_follow_up_context(monkeypatch, capsys):
    tool = _ProbeTool(permission="sensitive")
    responses = [
        '{"kind":"tool_request"}',
        json.dumps(
            {
                "kind": "tool_request",
                "proposal": {
                    "tool_id": "edith.test:probe",
                    "arguments": {"target": "my-server.local"},
                    "explanation": "Check port 443 on my-server.local.",
                    "required_permission": "sensitive",
                },
            }
        ),
        '{"kind":"conversation"}',
        "Port 443 is open on my-server.local.",
    ]
    runtime, provider = _runtime_with_tool(tool, responses)
    commands = iter(["Check port 443 on my-server.local", "yes", "What did we find?", "quit"])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    monkeypatch.setattr(main_module, "_build_default_runtime", lambda: runtime)

    main_module.main()

    output = capsys.readouterr().out
    assert "[CONFIRMATION REQUIRED]" in output
    assert "[EXECUTED] Port 443 is open on my-server.local." in output
    assert tool.calls == 1
    # Confirmation did not trigger extra LLM calls: 2 turns * 2 calls = 4 total calls.
    assert len(provider.calls) == 4
    follow_up_messages = provider.calls[3][0]
    assert any("last_capability_result" in m.content for m in follow_up_messages)


def test_cli_vague_response_cancels_pending_action_without_executing(monkeypatch, capsys):
    tool = _ProbeTool(permission="sensitive")
    responses = [
        '{"kind":"tool_request"}',
        json.dumps(
            {
                "kind": "tool_request",
                "proposal": {
                    "tool_id": "edith.test:probe",
                    "arguments": {"target": "my-server.local"},
                    "explanation": "Check port 443.",
                    "required_permission": "sensitive",
                },
            }
        ),
        '{"kind":"conversation"}',
        "Okay, let me know if you need anything else.",
    ]
    runtime, _ = _runtime_with_tool(tool, responses)
    commands = iter(["Check port 443 on my-server.local", "maybe", "quit"])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    monkeypatch.setattr(main_module, "_build_default_runtime", lambda: runtime)

    main_module.main()

    output = capsys.readouterr().out
    assert "[CONFIRMATION REQUIRED]" in output
    assert "[CANCELLED]" in output
    assert tool.calls == 0


def test_cli_execution_failure_does_not_crash_conversation_loop(monkeypatch, capsys):
    tool = _ProbeTool(permission="read_only", fail=True)
    responses = [
        '{"kind":"tool_request"}',
        json.dumps(
            {
                "kind": "tool_request",
                "proposal": {
                    "tool_id": "edith.test:probe",
                    "arguments": {"target": "my-server.local"},
                    "explanation": "Check port 443.",
                    "required_permission": "read_only",
                },
            }
        ),
        '{"kind":"conversation"}',
        "Still here!",
    ]
    runtime, _ = _runtime_with_tool(
        tool,
        responses,
        policy_config=AuthorizationPolicyConfig(
            permission_decisions={"read_only": AuthorizationDecision.ALLOW}
        ),
    )
    commands = iter(["Check port 443 on my-server.local", "Hello?", "quit"])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    monkeypatch.setattr(main_module, "_build_default_runtime", lambda: runtime)

    main_module.main()

    output = capsys.readouterr().out
    assert "[FAILED]" in output
    assert "Still here!" in output
    assert "EDITH OFFLINE" in output
