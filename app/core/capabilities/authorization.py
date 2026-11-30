import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.core.capabilities.registry import ToolRegistry
from app.engines.intelligence.models import ActionProposal, PermissionLevel

_EXPLICIT_APPROVAL_TOKENS = frozenset({"yes", "y", "approve", "confirm", "allow"})
_EXPLICIT_REJECTION_TOKENS = frozenset({"no", "n", "deny", "reject", "cancel", "stop"})
_VALID_PERMISSIONS = frozenset({level.value for level in PermissionLevel})


class AuthorizationDecision(StrEnum):
    ALLOW = "ALLOW"
    REQUIRE_CONFIRMATION = "REQUIRE_CONFIRMATION"
    DENY = "DENY"


class AuthorizationError(RuntimeError):
    """Raised when an authorization or confirmation check fails."""

    code = "AUTHORIZATION_ERROR"


class AuthorizationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    decision: AuthorizationDecision
    reason: str = Field(min_length=1)
    registered_permission: str | None = None
    fingerprint: str = Field(min_length=1)


class PendingConfirmation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    confirmation_id: UUID = Field(default_factory=uuid4)
    action_id: UUID
    tool_id: str = Field(min_length=1)
    arguments: dict[str, JsonValue]
    fingerprint: str = Field(min_length=1)
    explanation: str = Field(min_length=1)
    registered_permission: str = Field(min_length=1)
    created_at: datetime
    expires_at: datetime


class ConfirmationReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    confirmation_id: UUID
    action_id: UUID
    tool_id: str = Field(min_length=1)
    fingerprint: str = Field(min_length=1)
    approved_at: datetime


def compute_proposal_fingerprint(proposal: ActionProposal) -> str:
    """Compute a deterministic SHA-256 fingerprint bound to tool_id and arguments."""
    canonical = json.dumps(
        {
            "tool_id": proposal.tool_id,
            "arguments": proposal.arguments,
        },
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_explicit_approval(user_input: str) -> bool:
    """Return True only for explicit approval tokens, never vague text."""
    return user_input.strip().lower() in _EXPLICIT_APPROVAL_TOKENS


def is_explicit_rejection(user_input: str) -> bool:
    """Return True for explicit rejection tokens."""
    return user_input.strip().lower() in _EXPLICIT_REJECTION_TOKENS


class AuthorizationPolicyConfig(BaseModel):
    """Configurable permission-level policy; defaults are conservative."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    permission_decisions: dict[str, AuthorizationDecision] = Field(
        default_factory=lambda: {
            PermissionLevel.READ_ONLY.value: AuthorizationDecision.REQUIRE_CONFIRMATION,
            PermissionLevel.SENSITIVE.value: AuthorizationDecision.REQUIRE_CONFIRMATION,
            PermissionLevel.PRIVILEGED.value: AuthorizationDecision.DENY,
        }
    )
    allowed_scan_targets: tuple[str, ...] | None = None
    confirmation_timeout_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False)


class AuthorizationPolicy:
    """Evaluates ActionProposals using registered capability metadata, never model claims."""

    def __init__(
        self,
        tool_registry: ToolRegistry,
        configuration: AuthorizationPolicyConfig | None = None,
    ) -> None:
        if not isinstance(tool_registry, ToolRegistry):
            raise TypeError("tool_registry must be a ToolRegistry instance")
        self._tool_registry = tool_registry
        self._configuration = (
            AuthorizationPolicyConfig() if configuration is None else configuration
        )

    @property
    def configuration(self) -> AuthorizationPolicyConfig:
        return self._configuration

    def evaluate(self, proposal: ActionProposal) -> AuthorizationResult:
        """Evaluate an ActionProposal against registry metadata and configured policy."""
        fingerprint = compute_proposal_fingerprint(proposal)

        if not self._tool_registry.exists(proposal.tool_id):
            return AuthorizationResult(
                decision=AuthorizationDecision.DENY,
                reason=f"Capability {proposal.tool_id!r} is not registered.",
                registered_permission=None,
                fingerprint=fingerprint,
            )

        active_ids = {meta.tool_id for meta in self._tool_registry.discover(active=True)}
        if proposal.tool_id not in active_ids:
            return AuthorizationResult(
                decision=AuthorizationDecision.DENY,
                reason=f"Capability {proposal.tool_id!r} is inactive.",
                registered_permission=None,
                fingerprint=fingerprint,
            )

        tool = self._tool_registry.get(proposal.tool_id)
        registered_permission = self._extract_registered_permission(tool)
        if registered_permission is None:
            return AuthorizationResult(
                decision=AuthorizationDecision.DENY,
                reason=f"Capability {proposal.tool_id!r} has no registered permission metadata.",
                registered_permission=None,
                fingerprint=fingerprint,
            )

        if registered_permission not in _VALID_PERMISSIONS:
            return AuthorizationResult(
                decision=AuthorizationDecision.DENY,
                reason=(
                    f"Capability {proposal.tool_id!r} declares unknown permission "
                    f"{registered_permission!r}."
                ),
                registered_permission=registered_permission,
                fingerprint=fingerprint,
            )

        if proposal.tool_id == "edith.network:port-scan":
            target_denial = self._check_scan_target_policy(proposal.arguments, fingerprint, registered_permission)
            if target_denial is not None:
                return target_denial

        decision = self._configuration.permission_decisions.get(
            registered_permission,
            AuthorizationDecision.DENY,
        )
        if decision is AuthorizationDecision.ALLOW:
            reason = f"Capability {proposal.tool_id!r} is allowed by policy ({registered_permission})."
        elif decision is AuthorizationDecision.REQUIRE_CONFIRMATION:
            reason = (
                f"Capability {proposal.tool_id!r} requires explicit user confirmation "
                f"({registered_permission})."
            )
        else:
            reason = f"Capability {proposal.tool_id!r} is denied by policy ({registered_permission})."

        return AuthorizationResult(
            decision=decision,
            reason=reason,
            registered_permission=registered_permission,
            fingerprint=fingerprint,
        )

    def _check_scan_target_policy(
        self,
        arguments: Mapping[str, JsonValue],
        fingerprint: str,
        registered_permission: str,
    ) -> AuthorizationResult | None:
        target = arguments.get("target")
        if not isinstance(target, str) or not target.strip():
            return AuthorizationResult(
                decision=AuthorizationDecision.DENY,
                reason="Port scan requires an explicit non-empty target.",
                registered_permission=registered_permission,
                fingerprint=fingerprint,
            )
        allowed = self._configuration.allowed_scan_targets
        if allowed is not None and target.strip() not in allowed:
            return AuthorizationResult(
                decision=AuthorizationDecision.DENY,
                reason=f"Target {target.strip()!r} is not in the authorized scan target list.",
                registered_permission=registered_permission,
                fingerprint=fingerprint,
            )
        return None

    @staticmethod
    def _extract_registered_permission(tool: object) -> str | None:
        raw = getattr(tool, "required_permission", None)
        if raw is None:
            return None
        if isinstance(raw, PermissionLevel):
            return raw.value
        if isinstance(raw, str):
            stripped = raw.strip()
            return stripped or None
        return str(raw)


class ConfirmationManager:
    """Manages single-use, time-bounded, fingerprint-bound user confirmations."""

    def __init__(self, *, default_timeout_seconds: float = 120.0) -> None:
        if default_timeout_seconds <= 0:
            raise ValueError("default_timeout_seconds must be positive")
        self._default_timeout_seconds = default_timeout_seconds
        self._pending: dict[UUID, PendingConfirmation] = {}

    def create_pending(
        self,
        proposal: ActionProposal,
        authorization: AuthorizationResult,
        *,
        now: datetime | None = None,
        timeout_seconds: float | None = None,
    ) -> PendingConfirmation:
        if authorization.decision is not AuthorizationDecision.REQUIRE_CONFIRMATION:
            raise AuthorizationError("Pending confirmation requires REQUIRE_CONFIRMATION decision")
        if authorization.registered_permission is None:
            raise AuthorizationError("Missing registered permission for pending confirmation")

        created_at = datetime.now(UTC) if now is None else now
        effective_timeout = (
            self._default_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        if effective_timeout <= 0:
            raise ValueError("timeout_seconds must be positive")

        pending = PendingConfirmation(
            action_id=proposal.action_id,
            tool_id=proposal.tool_id,
            arguments=dict(proposal.arguments),
            fingerprint=authorization.fingerprint,
            explanation=proposal.explanation,
            registered_permission=authorization.registered_permission,
            created_at=created_at,
            expires_at=created_at + timedelta(seconds=effective_timeout),
        )
        self._pending[pending.confirmation_id] = pending
        return pending

    def approve(
        self,
        confirmation_id: UUID,
        proposal: ActionProposal,
        *,
        now: datetime | None = None,
    ) -> ConfirmationReceipt:
        pending = self._pending.pop(confirmation_id, None)
        if pending is None:
            raise AuthorizationError("Confirmation request was not found or already used.")

        current_time = datetime.now(UTC) if now is None else now
        if current_time > pending.expires_at:
            raise AuthorizationError("Confirmation request has expired.")

        if pending.action_id != proposal.action_id:
            raise AuthorizationError("Confirmation does not match the proposed action.")

        current_fingerprint = compute_proposal_fingerprint(proposal)
        if pending.fingerprint != current_fingerprint:
            raise AuthorizationError(
                "Proposal was modified after confirmation was requested; approval invalidated."
            )

        return ConfirmationReceipt(
            confirmation_id=pending.confirmation_id,
            action_id=pending.action_id,
            tool_id=pending.tool_id,
            fingerprint=pending.fingerprint,
            approved_at=current_time,
        )

    def reject(self, confirmation_id: UUID) -> bool:
        return self._pending.pop(confirmation_id, None) is not None

    def get(self, confirmation_id: UUID) -> PendingConfirmation | None:
        return self._pending.get(confirmation_id)
