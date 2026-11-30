from collections.abc import Mapping
from datetime import datetime
from time import perf_counter
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue

from app.core.capabilities.authorization import (
    AuthorizationDecision,
    AuthorizationError,
    AuthorizationPolicy,
    AuthorizationResult,
    ConfirmationManager,
    ConfirmationReceipt,
    PendingConfirmation,
)
from app.core.capabilities.contracts import CapabilityErrorCode, ToolContext
from app.core.capabilities.executor import (
    CapabilityExecutionResult,
    CapabilityExecutionStatus,
    ToolExecutor,
)
from app.core.models.execution.adapter import LegacyCommandAdapter
from app.core.models.execution_result import ExecutionResult
from app.core.models.memory.context import ContextStore
from app.core.models.request import RequestModel
from app.core.models.task import ErrorInfo, TaskStatus
from app.core.runtime.task_manager import TaskManager
from app.engines.intelligence.engine import IntelligenceEngine
from app.engines.intelligence.errors import IntelligenceUnavailableError
from app.engines.intelligence.models import ActionProposal, IntelligenceResult


class ExecutionEngine(Protocol):
    def execute(self, request: RequestModel, context: ContextStore) -> Any: ...


class ProposalExecutionOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["EXECUTED", "CONFIRMATION_REQUIRED", "DENIED", "FAILED"]
    authorization: AuthorizationResult
    pending_confirmation: PendingConfirmation | None = None
    execution_result: ExecutionResult | None = None


class CoreRuntime:
    def __init__(
        self,
        execution_engine: ExecutionEngine,
        context: ContextStore,
        task_manager: TaskManager | None = None,
        *,
        intelligence_engine: IntelligenceEngine | None = None,
        authorization_policy: AuthorizationPolicy | None = None,
        tool_executor: ToolExecutor | None = None,
        confirmation_manager: ConfirmationManager | None = None,
    ) -> None:
        self.context = context
        self.task_manager = TaskManager() if task_manager is None else task_manager
        self.execution_engine = execution_engine
        self.intelligence_engine = intelligence_engine
        self.authorization_policy = authorization_policy
        self.tool_executor = tool_executor
        self.confirmation_manager = (
            ConfirmationManager(
                default_timeout_seconds=authorization_policy.configuration.confirmation_timeout_seconds
            )
            if confirmation_manager is None and authorization_policy is not None
            else (ConfirmationManager() if confirmation_manager is None else confirmation_manager)
        )

    def interpret(
        self,
        request: RequestModel | Mapping[str, Any],
        *,
        conversation_context: Mapping[str, JsonValue] | None = None,
    ) -> IntelligenceResult:
        """Interpret a request when an engine is explicitly configured; never executes proposals."""
        validated_request = (
            request if isinstance(request, RequestModel) else RequestModel.model_validate(request)
        )
        if self.intelligence_engine is None:
            raise IntelligenceUnavailableError(
                "No intelligence engine is configured for this runtime"
            )
        return self.intelligence_engine.interpret(validated_request, conversation_context)

    def handle_proposal(
        self,
        request: RequestModel | Mapping[str, Any],
        proposal: ActionProposal,
    ) -> ProposalExecutionOutcome:
        """Authorize a validated ActionProposal and either request confirmation, deny, or execute."""
        validated_request = (
            request if isinstance(request, RequestModel) else RequestModel.model_validate(request)
        )
        if self.authorization_policy is None or self.tool_executor is None:
            raise RuntimeError("AuthorizationPolicy and ToolExecutor must be configured")

        authorization = self.authorization_policy.evaluate(proposal)
        if authorization.decision is AuthorizationDecision.DENY:
            return self._denied_outcome(validated_request, proposal, authorization, authorization.reason)

        if authorization.decision is AuthorizationDecision.REQUIRE_CONFIRMATION:
            pending = self.confirmation_manager.create_pending(proposal, authorization)
            return ProposalExecutionOutcome(
                status="CONFIRMATION_REQUIRED",
                authorization=authorization,
                pending_confirmation=pending,
            )

        return self._run_authorized_proposal(
            validated_request,
            proposal,
            authorization,
            confirmation_receipt=None,
        )

    def confirm_and_execute(
        self,
        request: RequestModel | Mapping[str, Any],
        proposal: ActionProposal,
        confirmation_id: UUID,
        *,
        now: datetime | None = None,
    ) -> ProposalExecutionOutcome:
        """Verify explicit confirmation against the exact proposal and execute it."""
        validated_request = (
            request if isinstance(request, RequestModel) else RequestModel.model_validate(request)
        )
        if self.authorization_policy is None or self.tool_executor is None:
            raise RuntimeError("AuthorizationPolicy and ToolExecutor must be configured")

        authorization = self.authorization_policy.evaluate(proposal)
        if authorization.decision is AuthorizationDecision.DENY:
            self.confirmation_manager.reject(confirmation_id)
            return self._denied_outcome(validated_request, proposal, authorization, authorization.reason)

        try:
            receipt = self.confirmation_manager.approve(confirmation_id, proposal, now=now)
        except AuthorizationError as error:
            denied_auth = AuthorizationResult(
                decision=AuthorizationDecision.DENY,
                reason=str(error),
                registered_permission=authorization.registered_permission,
                fingerprint=authorization.fingerprint,
            )
            return self._denied_outcome(validated_request, proposal, denied_auth, str(error))

        return self._run_authorized_proposal(
            validated_request,
            proposal,
            authorization,
            confirmation_receipt=receipt,
        )

    def reject_confirmation(self, confirmation_id: UUID) -> bool:
        return self.confirmation_manager.reject(confirmation_id)

    def _denied_outcome(
        self,
        request: RequestModel,
        proposal: ActionProposal,
        authorization: AuthorizationResult,
        reason: str,
    ) -> ProposalExecutionOutcome:
        task = self.task_manager.create_task(request.request_id, f"capability:{proposal.tool_id}")
        self.task_manager.transition(task.task_id, TaskStatus.RUNNING)
        error_info = ErrorInfo(code=CapabilityErrorCode.AUTHORIZATION_DENIED.value, message=reason)
        self.task_manager.transition(task.task_id, TaskStatus.FAILED, error_info=error_info)
        cap_result = CapabilityExecutionResult(
            tool_id=proposal.tool_id,
            status=CapabilityExecutionStatus.DENIED,
            success=False,
            data=None,
            message=reason,
            duration_ms=0.0,
            error_code=CapabilityErrorCode.AUTHORIZATION_DENIED,
        )
        exec_result = ExecutionResult(
            success=False,
            task_id=task.task_id,
            result_data=cap_result,
            message=reason,
            error_info=error_info,
            duration_seconds=0.0,
        )
        return ProposalExecutionOutcome(
            status="DENIED",
            authorization=authorization,
            execution_result=exec_result,
        )

    def _run_authorized_proposal(
        self,
        request: RequestModel,
        proposal: ActionProposal,
        authorization: AuthorizationResult,
        *,
        confirmation_receipt: ConfirmationReceipt | None,
    ) -> ProposalExecutionOutcome:
        assert self.tool_executor is not None
        task = self.task_manager.create_task(request.request_id, f"capability:{proposal.tool_id}")
        self.task_manager.transition(task.task_id, TaskStatus.RUNNING)

        scoped_context: dict[str, JsonValue] = {}
        last_target = self.context.get("last_target")
        if isinstance(last_target, str):
            scoped_context["last_target"] = last_target

        tool_context = ToolContext(
            request_id=request.request_id,
            task_id=task.task_id,
            source=request.source,
            scoped_context=scoped_context,
        )

        started = perf_counter()
        cap_result = self.tool_executor.execute(
            proposal,
            tool_context,
            authorization=authorization,
            confirmation_receipt=confirmation_receipt,
        )
        duration = perf_counter() - started
        task.execution_metadata["duration_seconds"] = duration

        if cap_result.success:
            self.task_manager.transition(task.task_id, TaskStatus.COMPLETED)
            target = proposal.arguments.get("target")
            if isinstance(target, str) and target.strip():
                self.context.set("last_target", target.strip())
            self.context.set("last_capability_result", cap_result.model_dump(mode="json"))
            exec_result = ExecutionResult(
                success=True,
                task_id=task.task_id,
                result_data=cap_result,
                message=cap_result.message,
                duration_seconds=duration,
            )
            return ProposalExecutionOutcome(
                status="EXECUTED",
                authorization=authorization,
                execution_result=exec_result,
            )

        error_code = (
            cap_result.error_code.value
            if cap_result.error_code is not None
            else CapabilityErrorCode.EXECUTION_FAILED.value
        )
        error_info = ErrorInfo(code=error_code, message=cap_result.message)
        self.task_manager.transition(task.task_id, TaskStatus.FAILED, error_info=error_info)
        exec_result = ExecutionResult(
            success=False,
            task_id=task.task_id,
            result_data=cap_result,
            message=cap_result.message,
            error_info=error_info,
            duration_seconds=duration,
        )
        return ProposalExecutionOutcome(
            status="DENIED" if cap_result.status is CapabilityExecutionStatus.DENIED else "FAILED",
            authorization=authorization,
            execution_result=exec_result,
        )

    def execute(self, request: RequestModel | Mapping[str, Any]) -> ExecutionResult:
        validated_request = (
            request if isinstance(request, RequestModel) else RequestModel.model_validate(request)
        )
        task = self.task_manager.create_task(validated_request.request_id, "user_request")
        self.task_manager.transition(task.task_id, TaskStatus.RUNNING)

        if self.authorization_policy is not None and isinstance(
            self.execution_engine, LegacyCommandAdapter
        ):
            error_info = ErrorInfo(
                code=CapabilityErrorCode.AUTHORIZATION_DENIED.value,
                message="Legacy command execution is disabled when authorization policy is active.",
            )
            self.task_manager.transition(task.task_id, TaskStatus.FAILED, error_info=error_info)
            return ExecutionResult(
                success=False,
                task_id=task.task_id,
                message=error_info.message,
                error_info=error_info,
                duration_seconds=0.0,
            )

        started = perf_counter()
        try:
            data = self.execution_engine.execute(validated_request, self.context)
        except Exception as error:  # noqa: BLE001
            duration = perf_counter() - started
            error_info = ErrorInfo(
                code=getattr(error, "code", type(error).__name__),
                message=str(error) or type(error).__name__,
            )
            task.execution_metadata["duration_seconds"] = duration
            self.task_manager.transition(
                task.task_id,
                TaskStatus.FAILED,
                error_info=error_info,
            )
            return ExecutionResult(
                success=False,
                task_id=task.task_id,
                message=error_info.message,
                error_info=error_info,
                duration_seconds=duration,
            )

        duration = perf_counter() - started
        task.execution_metadata["duration_seconds"] = duration
        self.task_manager.transition(task.task_id, TaskStatus.COMPLETED)
        return ExecutionResult(
            success=True,
            task_id=task.task_id,
            result_data=data,
            message=data if isinstance(data, str) else str(data),
            duration_seconds=duration,
        )
