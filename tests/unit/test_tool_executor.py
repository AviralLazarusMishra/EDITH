import time
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.core.capabilities import (
    AuthorizationDecision,
    AuthorizationPolicy,
    AuthorizationPolicyConfig,
    AuthorizationResult,
    CapabilityErrorCode,
    CapabilityExecutionStatus,
    ConfirmationManager,
    ToolContext,
    ToolExecutor,
    ToolMetadata,
    ToolRegistry,
    ToolResult,
)
from app.engines.intelligence.models import ActionProposal, PermissionLevel


class _SampleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1)


class _SampleTool:
    def __init__(
        self,
        tool_id: str = "edith.test:sample",
        *,
        active: bool = True,
        permission: str = "read_only",
        delay_seconds: float = 0.0,
        raise_error: bool = False,
        payload_size: int = 0,
    ) -> None:
        self.metadata = ToolMetadata(
            tool_id=tool_id,
            name="Sample",
            description="Sample capability for executor tests.",
            version="1.0.0",
            category="test",
            active=active,
        )
        self.input_model = _SampleInput
        self.required_permission = permission
        self._delay_seconds = delay_seconds
        self._raise_error = raise_error
        self._payload_size = payload_size
        self.executed = False

    def execute(self, inputs: _SampleInput, context: ToolContext) -> ToolResult:
        del context
        self.executed = True
        if self._delay_seconds > 0:
            time.sleep(self._delay_seconds)
        if self._raise_error:
            raise RuntimeError("secret internal failure traceback")
        data: dict[str, object] = {"target": inputs.target}
        if self._payload_size > 0:
            data["blob"] = "x" * self._payload_size
        return ToolResult(
            success=True,
            tool_id=self.metadata.tool_id,
            data=data,
            message=f"Executed on {inputs.target}.",
            duration_ms=1.0,
        )


def _context() -> ToolContext:
    return ToolContext(request_id=uuid4(), task_id=uuid4(), source="test")


def _proposal(tool_id: str = "edith.test:sample", **arguments: object) -> ActionProposal:
    return ActionProposal(
        tool_id=tool_id,
        arguments=arguments or {"target": "example.test"},
        explanation="Run sample capability.",
        required_permission=PermissionLevel.READ_ONLY,
    )


def _allow_policy(registry: ToolRegistry) -> AuthorizationPolicy:
    return AuthorizationPolicy(
        registry,
        AuthorizationPolicyConfig(
            permission_decisions={
                "read_only": AuthorizationDecision.ALLOW,
                "sensitive": AuthorizationDecision.REQUIRE_CONFIRMATION,
                "privileged": AuthorizationDecision.DENY,
            }
        ),
    )


def test_executor_runs_registered_authorized_capability():
    registry = ToolRegistry()
    tool = _SampleTool()
    registry.register(tool)
    proposal = _proposal()
    auth = _allow_policy(registry).evaluate(proposal)

    result = ToolExecutor(registry).execute(proposal, _context(), authorization=auth)

    assert tool.executed is True
    assert result.success is True
    assert result.status is CapabilityExecutionStatus.COMPLETED
    assert result.tool_id == "edith.test:sample"
    assert result.data == {"target": "example.test"}
    assert result.error_code is None
    assert result.truncated is False


def test_executor_rejects_unknown_capability():
    registry = ToolRegistry()
    proposal = _proposal(tool_id="edith.test:missing")
    auth = AuthorizationResult(
        decision=AuthorizationDecision.ALLOW,
        reason="forced",
        registered_permission="read_only",
        fingerprint="abc",
    )

    result = ToolExecutor(registry).execute(proposal, _context(), authorization=auth)

    assert result.success is False
    assert result.status is CapabilityExecutionStatus.FAILED
    assert result.error_code is CapabilityErrorCode.TOOL_UNAVAILABLE


def test_executor_rejects_inactive_capability():
    registry = ToolRegistry()
    tool = _SampleTool(active=False)
    registry.register(tool)
    proposal = _proposal()
    auth = AuthorizationResult(
        decision=AuthorizationDecision.ALLOW,
        reason="forced",
        registered_permission="read_only",
        fingerprint="abc",
    )

    result = ToolExecutor(registry).execute(proposal, _context(), authorization=auth)

    assert tool.executed is False
    assert result.success is False
    assert result.error_code is CapabilityErrorCode.TOOL_UNAVAILABLE


def test_executor_revalidates_arguments_before_execution():
    registry = ToolRegistry()
    tool = _SampleTool()
    registry.register(tool)
    bad_proposal = _proposal(unexpected="nope")
    auth = _allow_policy(registry).evaluate(bad_proposal)

    result = ToolExecutor(registry).execute(bad_proposal, _context(), authorization=auth)

    assert tool.executed is False
    assert result.success is False
    assert result.error_code is CapabilityErrorCode.INVALID_INPUT


def test_executor_enforces_execution_timeout():
    registry = ToolRegistry()
    tool = _SampleTool(delay_seconds=0.3)
    registry.register(tool)
    proposal = _proposal()
    auth = _allow_policy(registry).evaluate(proposal)

    result = ToolExecutor(registry, timeout_seconds=0.05).execute(
        proposal,
        _context(),
        authorization=auth,
    )

    assert result.success is False
    assert result.status is CapabilityExecutionStatus.TIMEOUT
    assert result.error_code is CapabilityErrorCode.EXECUTION_FAILED


def test_executor_handles_capability_exception_without_exposing_internal_trace():
    registry = ToolRegistry()
    tool = _SampleTool(raise_error=True)
    registry.register(tool)
    proposal = _proposal()
    auth = _allow_policy(registry).evaluate(proposal)

    result = ToolExecutor(registry).execute(proposal, _context(), authorization=auth)

    assert result.success is False
    assert result.status is CapabilityExecutionStatus.FAILED
    assert result.error_code is CapabilityErrorCode.EXECUTION_FAILED
    assert "secret internal failure traceback" not in result.message


def test_executor_bounds_oversized_result():
    registry = ToolRegistry()
    tool = _SampleTool(payload_size=5000)
    registry.register(tool)
    proposal = _proposal()
    auth = _allow_policy(registry).evaluate(proposal)

    result = ToolExecutor(registry, max_result_bytes=512).execute(
        proposal,
        _context(),
        authorization=auth,
    )

    assert result.success is True
    assert result.truncated is True
    assert isinstance(result.data, dict)
    assert result.data["truncated"] is True


def test_executor_requires_matching_confirmation_receipt_when_confirmation_required():
    registry = ToolRegistry()
    tool = _SampleTool(permission="sensitive")
    registry.register(tool)
    proposal = _proposal()
    auth = _allow_policy(registry).evaluate(proposal)

    denied = ToolExecutor(registry).execute(proposal, _context(), authorization=auth)
    assert denied.success is False
    assert denied.status is CapabilityExecutionStatus.DENIED
    assert tool.executed is False

    conf_mgr = ConfirmationManager()
    pending = conf_mgr.create_pending(proposal, auth)
    receipt = conf_mgr.approve(pending.confirmation_id, proposal)
    allowed = ToolExecutor(registry).execute(
        proposal,
        _context(),
        authorization=auth,
        confirmation_receipt=receipt,
    )
    assert allowed.success is True
    assert tool.executed is True
