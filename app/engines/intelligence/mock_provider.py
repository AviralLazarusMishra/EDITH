from collections.abc import Mapping, Sequence

from pydantic import JsonValue

from app.engines.intelligence.errors import ProviderError, ProviderUnavailableError
from app.engines.intelligence.provider import (
    ModelMessage,
    ModelProviderConfig,
    ModelResponse,
)

MockResponse = str | ModelResponse | ProviderError


class MockProvider:
    """Scripted provider for tests and development; never configure as a production fallback."""

    def __init__(
        self,
        responses: Sequence[MockResponse],
        *,
        available: bool = True,
    ) -> None:
        if not responses:
            raise ValueError("MockProvider requires at least one scripted response")
        self._responses = list(responses)
        self._available = available
        self.calls: list[tuple[tuple[ModelMessage, ...], ModelProviderConfig | None]] = []

    def health_check(self) -> bool:
        return self._available

    def generate(
        self,
        messages: Sequence[ModelMessage],
        configuration: ModelProviderConfig | None = None,
    ) -> ModelResponse:
        return self._next_response(messages, configuration)

    def generate_structured(
        self,
        messages: Sequence[ModelMessage],
        schema: Mapping[str, JsonValue],
        configuration: ModelProviderConfig | None = None,
    ) -> ModelResponse:
        del schema
        return self._next_response(messages, configuration)

    def _next_response(
        self,
        messages: Sequence[ModelMessage],
        configuration: ModelProviderConfig | None,
    ) -> ModelResponse:
        self.calls.append((tuple(messages), configuration))
        if not self._available:
            raise ProviderUnavailableError("Mock provider is unavailable")
        if not self._responses:
            raise ProviderUnavailableError("Mock provider has no scripted response remaining")

        response = self._responses.pop(0)
        if isinstance(response, ProviderError):
            raise response
        if isinstance(response, str):
            return ModelResponse(content=response)
        return response
