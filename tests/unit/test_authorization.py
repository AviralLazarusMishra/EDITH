from datetime import UTC, datetime, timedelta

import pytest
from pydantic import BaseModel

from app.core.capabilities import (
    AuthorizationDecision,
    AuthorizationError,
    AuthorizationPolicy,
    AuthorizationPolicyConfig,
    ConfirmationManager,
    ToolContext,
    ToolMetadata,
    ToolRegistry,
    ToolResult,
    is_explicit_approval,
    is_explicit_rejection,
)
from app.engines.intelligence.models import ActionProposal, PermissionLevel


class _DummyInput(BaseModel):
    target: str


class _DummyTool:
    def __init__(
        self,
        tool_id: str = "edith.test:dummy",
        *,
        permission: object = "read_only",
        include_permission: bool = True,
        active: bool = True,
    ) -> None:
        self.metadata = ToolMetadata(
            tool_id=tool_id,
            name="Dummy",
            description="Dummy tool.",
            version="1.0.0",
            category="test",
            active=active,
        )
        self.input_model = _DummyInput
        if include_permission:
            self.required_permission = permission

    def execute(self, inputs: _DummyInput, context: ToolContext) -> ToolResult:
        del inputs, context
        return ToolResult(
            success=True,
            tool_id=self.metadata.tool_id,
            data=None,
            message="ok",
            duration_ms=1.0,
        )


def _proposal(
    tool_id: str = "edith.test:dummy",
    target: str = "example.test",
    claimed_permission: PermissionLevel = PermissionLevel.READ_ONLY,
) -> ActionProposal:
    return ActionProposal(
        tool_id=tool_id,
        arguments={"target": target},
        explanation="Check target.",
        required_permission=claimed_permission,
    )


def test_policy_allows_configured_read_only_action():
    registry = ToolRegistry()
    registry.register(_DummyTool(permission="read_only"))
    policy = AuthorizationPolicy(
        registry,
        AuthorizationPolicyConfig(
            permission_decisions={"read_only": AuthorizationDecision.ALLOW}
        ),
    )

    result = policy.evaluate(_proposal())
    assert result.decision is AuthorizationDecision.ALLOW


def test_default_conservative_policy_requires_confirmation_for_read_only_and_sensitive():
    registry = ToolRegistry()
    registry.register(_DummyTool("edith.domain:whois", permission="read_only"))
    registry.register(_DummyTool("edith.network:port-scan", permission="sensitive"))
    policy = AuthorizationPolicy(registry)

    assert (
        policy.evaluate(_proposal("edith.domain:whois")).decision
        is AuthorizationDecision.REQUIRE_CONFIRMATION
    )
    assert (
        policy.evaluate(_proposal("edith.network:port-scan")).decision
        is AuthorizationDecision.REQUIRE_CONFIRMATION
    )


def test_policy_denies_privileged_unknown_and_missing_permissions():
    registry = ToolRegistry()
    registry.register(_DummyTool("edith.test:priv", permission="privileged"))
    registry.register(_DummyTool("edith.test:unknown", permission="superadmin"))
    registry.register(_DummyTool("edith.test:missing", include_permission=False))
    policy = AuthorizationPolicy(registry)

    assert policy.evaluate(_proposal("edith.test:priv")).decision is AuthorizationDecision.DENY
    assert policy.evaluate(_proposal("edith.test:unknown")).decision is AuthorizationDecision.DENY
    assert policy.evaluate(_proposal("edith.test:missing")).decision is AuthorizationDecision.DENY


def test_model_claimed_permission_cannot_override_registered_permission():
    registry = ToolRegistry()
    registry.register(_DummyTool("edith.test:priv", permission="privileged"))
    policy = AuthorizationPolicy(registry)

    # Model claims read_only, but registry says privileged -> DENY.
    result = policy.evaluate(
        _proposal("edith.test:priv", claimed_permission=PermissionLevel.READ_ONLY)
    )
    assert result.decision is AuthorizationDecision.DENY
    assert result.registered_permission == "privileged"


def test_port_scan_target_policy_rejects_unauthorized_targets():
    registry = ToolRegistry()
    registry.register(_DummyTool("edith.network:port-scan", permission="sensitive"))
    policy = AuthorizationPolicy(
        registry,
        AuthorizationPolicyConfig(allowed_scan_targets=("127.0.0.1",)),
    )

    denied = policy.evaluate(_proposal("edith.network:port-scan", target="192.168.1.50"))
    allowed_with_conf = policy.evaluate(_proposal("edith.network:port-scan", target="127.0.0.1"))

    assert denied.decision is AuthorizationDecision.DENY
    assert allowed_with_conf.decision is AuthorizationDecision.REQUIRE_CONFIRMATION


def test_confirmation_rejects_modified_proposal_expired_and_rejected_tokens():
    registry = ToolRegistry()
    registry.register(_DummyTool(permission="sensitive"))
    policy = AuthorizationPolicy(registry)
    proposal = _proposal(target="127.0.0.1")
    auth = policy.evaluate(proposal)
    manager = ConfirmationManager(default_timeout_seconds=30.0)

    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    pending = manager.create_pending(proposal, auth, now=now)

    # Modified arguments invalidate confirmation.
    modified = ActionProposal(
        action_id=proposal.action_id,
        tool_id=proposal.tool_id,
        arguments={"target": "10.0.0.1"},
        explanation=proposal.explanation,
        required_permission=proposal.required_permission,
    )
    with pytest.raises(AuthorizationError, match="modified"):
        manager.approve(pending.confirmation_id, modified, now=now + timedelta(seconds=5))

    # Expired confirmation is rejected.
    pending2 = manager.create_pending(proposal, auth, now=now)
    with pytest.raises(AuthorizationError, match="expired"):
        manager.approve(pending2.confirmation_id, proposal, now=now + timedelta(seconds=31))

    # Explicit rejection removes pending confirmation.
    pending3 = manager.create_pending(proposal, auth, now=now)
    assert manager.reject(pending3.confirmation_id) is True
    with pytest.raises(AuthorizationError, match="not found"):
        manager.approve(pending3.confirmation_id, proposal, now=now + timedelta(seconds=1))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("yes", True),
        ("Y", True),
        ("approve", True),
        ("maybe", False),
        ("I guess", False),
        ("tell me a joke", False),
        ("no", False),
    ],
)
def test_explicit_approval_tokens_reject_vague_responses(text: str, expected: bool):
    assert is_explicit_approval(text) is expected


def test_explicit_rejection_tokens():
    assert is_explicit_rejection("no") is True
    assert is_explicit_rejection("cancel") is True
    assert is_explicit_rejection("maybe") is False
