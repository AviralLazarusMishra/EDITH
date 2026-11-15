from collections.abc import Mapping, Sequence
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class ModelMessage(BaseModel):
    """A provider-neutral chat message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: str


class ModelProviderConfig(BaseModel):
    """Provider-neutral generation settings; provider-specific credentials stay provider-owned."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    temperature: float = Field(default=0.2, ge=0, le=2, allow_inf_nan=False)
    max_tokens: int = Field(default=512, gt=0)


class ModelResponse(BaseModel):
    """A predictable envelope for model-generated text, including structured JSON text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    content: str


@runtime_checkable
class ModelProvider(Protocol):
    """Synchronous provider contract; implementations translate failures to ProviderError."""

    def generate(
        self,
        messages: Sequence[ModelMessage],
        configuration: ModelProviderConfig | None = None,
    ) -> ModelResponse: ...

    def generate_structured(
        self,
        messages: Sequence[ModelMessage],
        schema: Mapping[str, JsonValue],
        configuration: ModelProviderConfig | None = None,
    ) -> ModelResponse: ...

    def health_check(self) -> bool: ...
