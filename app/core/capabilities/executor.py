import json
import logging
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from enum import StrEnum
from time import perf_counter

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from app.core.capabilities.authorization import (
    AuthorizationDecision,
    AuthorizationResult,
    ConfirmationReceipt,
    compute_proposal_fingerprint,
)
from app.core.capabilities.contracts import (
    CapabilityErrorCode,
    ToolContext,
    ToolIdentifier,
    ToolResult,
)
from app.core.capabilities.registry import ToolRegistry
from app.engines.intelligence.models import ActionProposal

logger = logging.getLogger(__name__)


class CapabilityExecutionStatus(StrEnum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"
    DENIED = "DENIED"
    CANCELLED = "CANCELLED"


class CapabilityExecutionResult(BaseModel):
    """Bounded, serializable result returned by ToolExecutor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_id: ToolIdentifier
    status: CapabilityExecutionStatus
    success: bool
    data: JsonValue = None
    message: str = Field(min_length=1)
    duration_ms: float = Field(ge=0, allow_inf_nan=False)
    error_code: CapabilityErrorCode | None = None
    truncated: bool = False


class ToolExecutor:
    """Executes only registered, active, authorized CapabilityTool implementations."""

    def __init__(
        self,
        tool_registry: ToolRegistry,
        *,
        timeout_seconds: float = 15.0,
        max_result_bytes: int = 16384,
    ) -> None:
        if not isinstance(tool_registry, ToolRegistry):
            raise TypeError("tool_registry must be a ToolRegistry instance")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_result_bytes <= 0:
            raise ValueError("max_result_bytes must be positive")
        self._tool_registry = tool_registry
        self._timeout_seconds = timeout_seconds
        self._max_result_bytes = max_result_bytes

    def execute(
        self,
        proposal: ActionProposal,
        context: ToolContext,
        *,
        authorization: AuthorizationResult | None,
        confirmation_receipt: ConfirmationReceipt | None = None,
    ) -> CapabilityExecutionResult:
        started = perf_counter()

        denial = self._check_authorization(proposal, authorization, confirmation_receipt)
        if denial is not None:
            return denial

        if not self._tool_registry.exists(proposal.tool_id):
            return self._failure(
                proposal.tool_id,
                CapabilityExecutionStatus.FAILED,
                CapabilityErrorCode.TOOL_UNAVAILABLE,
                f"Capability '{proposal.tool_id}' is not registered.",
                started,
            )

        active_ids = {meta.tool_id for meta in self._tool_registry.discover(active=True)}
        if proposal.tool_id not in active_ids:
            return self._failure(
                proposal.tool_id,
                CapabilityExecutionStatus.FAILED,
                CapabilityErrorCode.TOOL_UNAVAILABLE,
                f"Capability '{proposal.tool_id}' is currently inactive.",
                started,
            )

        tool = self._tool_registry.get(proposal.tool_id)
        try:
            validated_inputs = tool.input_model.model_validate(proposal.arguments)
        except ValidationError:
            return self._failure(
                proposal.tool_id,
                CapabilityExecutionStatus.FAILED,
                CapabilityErrorCode.INVALID_INPUT,
                f"Arguments for '{proposal.tool_id}' failed validation.",
                started,
            )

        try:
            raw_result = self._run_with_timeout(tool, validated_inputs, context)
        except FuturesTimeoutError:
            logger.warning("Capability %s timed out after %.2fs", proposal.tool_id, self._timeout_seconds)
            return self._failure(
                proposal.tool_id,
                CapabilityExecutionStatus.TIMEOUT,
                CapabilityErrorCode.EXECUTION_FAILED,
                f"Capability '{proposal.tool_id}' timed out after {self._timeout_seconds:g}s.",
                started,
            )
        except Exception:
            logger.exception("Capability %s raised an unhandled exception", proposal.tool_id)
            return self._failure(
                proposal.tool_id,
                CapabilityExecutionStatus.FAILED,
                CapabilityErrorCode.EXECUTION_FAILED,
                f"Capability '{proposal.tool_id}' failed during execution.",
                started,
            )

        if not isinstance(raw_result, ToolResult):
            logger.error("Capability %s returned invalid result type %s", proposal.tool_id, type(raw_result).__name__)
            return self._failure(
                proposal.tool_id,
                CapabilityExecutionStatus.FAILED,
                CapabilityErrorCode.EXECUTION_FAILED,
                f"Capability '{proposal.tool_id}' returned an invalid result.",
                started,
            )

        bounded_data, truncated = self._bound_data(raw_result.data)
        duration_ms = (perf_counter() - started) * 1000.0
        if not raw_result.success:
            return CapabilityExecutionResult(
                tool_id=proposal.tool_id,
                status=CapabilityExecutionStatus.FAILED,
                success=False,
                data=bounded_data,
                message=raw_result.error.user_message if raw_result.error else raw_result.message,
                duration_ms=duration_ms,
                error_code=raw_result.error.code if raw_result.error else CapabilityErrorCode.EXECUTION_FAILED,
                truncated=truncated,
            )

        return CapabilityExecutionResult(
            tool_id=proposal.tool_id,
            status=CapabilityExecutionStatus.COMPLETED,
            success=True,
            data=bounded_data,
            message=raw_result.message,
            duration_ms=duration_ms,
            error_code=None,
            truncated=truncated,
        )

    def _run_with_timeout(
        self,
        tool: object,
        validated_inputs: BaseModel,
        context: ToolContext,
    ) -> object:
        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(tool.execute, validated_inputs, context)
        try:
            return future.result(timeout=self._timeout_seconds)
        except FuturesTimeoutError:
            future.cancel()
            raise
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def _bound_data(self, data: JsonValue) -> tuple[JsonValue, bool]:
        if data is None:
            return None, False
        encoded = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
        encoded_bytes = encoded.encode("utf-8")
        if len(encoded_bytes) <= self._max_result_bytes:
            return json.loads(encoded), False

        preview_budget = max(64, self._max_result_bytes - 96)
        preview = encoded_bytes[:preview_budget].decode("utf-8", errors="ignore")
        return {
            "truncated": True,
            "original_bytes": len(encoded_bytes),
            "preview": preview,
        }, True

    @staticmethod
    def _check_authorization(
        proposal: ActionProposal,
        authorization: AuthorizationResult | None,
        confirmation_receipt: ConfirmationReceipt | None,
    ) -> CapabilityExecutionResult | None:
        if authorization is None:
            return CapabilityExecutionResult(
                tool_id=proposal.tool_id,
                status=CapabilityExecutionStatus.DENIED,
                success=False,
                data=None,
                message="Execution denied: missing authorization decision.",
                duration_ms=0.0,
                error_code=CapabilityErrorCode.AUTHORIZATION_DENIED,
            )

        if authorization.decision is AuthorizationDecision.DENY:
            return CapabilityExecutionResult(
                tool_id=proposal.tool_id,
                status=CapabilityExecutionStatus.DENIED,
                success=False,
                data=None,
                message=authorization.reason,
                duration_ms=0.0,
                error_code=CapabilityErrorCode.AUTHORIZATION_DENIED,
            )

        if authorization.decision is AuthorizationDecision.REQUIRE_CONFIRMATION:
            expected_fingerprint = compute_proposal_fingerprint(proposal)
            if (
                confirmation_receipt is None
                or confirmation_receipt.action_id != proposal.action_id
                or confirmation_receipt.tool_id != proposal.tool_id
                or confirmation_receipt.fingerprint != expected_fingerprint
            ):
                return CapabilityExecutionResult(
                    tool_id=proposal.tool_id,
                    status=CapabilityExecutionStatus.DENIED,
                    success=False,
                    data=None,
                    message="Execution denied: explicit confirmation is required for this action.",
                    duration_ms=0.0,
                    error_code=CapabilityErrorCode.AUTHORIZATION_DENIED,
                )

        return None

    @staticmethod
    def _failure(
        tool_id: str,
        status: CapabilityExecutionStatus,
        error_code: CapabilityErrorCode,
        message: str,
        started: float,
    ) -> CapabilityExecutionResult:
        return CapabilityExecutionResult(
            tool_id=tool_id,
            status=status,
            success=False,
            data=None,
            message=message,
            duration_ms=(perf_counter() - started) * 1000.0,
            error_code=error_code,
        )
