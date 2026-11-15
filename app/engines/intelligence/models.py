from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.core.capabilities.contracts import ToolIdentifier


class PermissionLevel(StrEnum):
    """Requested permission classification; this is descriptive, not authorization."""

    READ_ONLY = "read_only"
    SENSITIVE = "sensitive"
    PRIVILEGED = "privileged"


class ActionProposal(BaseModel):
    """Validated, non-executable proposal for a registered capability."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action_id: UUID = Field(default_factory=uuid4)
    tool_id: ToolIdentifier
    arguments: dict[str, JsonValue]
    explanation: str = Field(min_length=1)
    required_permission: PermissionLevel
    execution_metadata: dict[str, JsonValue] | None = None


class ConversationResponse(BaseModel):
    """A natural-language response that does not request tool execution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["conversation"]
    message: str = Field(min_length=1)


class ToolRequestResponse(BaseModel):
    """An action proposal for a separate policy and execution layer to evaluate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["tool_request"]
    proposal: ActionProposal


class ClarificationResponse(BaseModel):
    """A request for information needed before meaningful interpretation can continue."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["clarification"]
    question: str = Field(min_length=1)
    missing_information: list[str] = Field(default_factory=list)


type IntelligenceResult = Annotated[
    ConversationResponse | ToolRequestResponse | ClarificationResponse,
    Field(discriminator="kind"),
]
