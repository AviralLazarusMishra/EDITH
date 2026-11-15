import json
from collections.abc import Mapping, Sequence
from json import JSONDecodeError
from typing import NoReturn
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from app.engines.intelligence.errors import (
    ProviderMalformedResponseError,
    ProviderModelNotFoundError,
    ProviderRequestError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.engines.intelligence.provider import (
    ModelMessage,
    ModelProviderConfig,
    ModelResponse,
)


class OllamaProviderConfig(BaseModel):
    """Configuration for Ollama's native HTTP API."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    base_url: str = Field(default="http://localhost:11434", min_length=1)
    model: str = Field(default="qwen3:0.6b", min_length=1)
    timeout_seconds: float = Field(default=60.0, gt=0, allow_inf_nan=False)

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("base_url must be an HTTP(S) origin without credentials or path")
        return value.rstrip("/")


class OllamaProvider:
    """Synchronous, non-streaming provider for Ollama's /api/chat endpoint."""

    def __init__(self, configuration: OllamaProviderConfig | None = None) -> None:
        self.configuration = OllamaProviderConfig() if configuration is None else configuration

    def health_check(self) -> bool:
        payload = self._request_json("/api/tags")
        models = payload.get("models")
        if not isinstance(models, list):
            raise ProviderMalformedResponseError("Ollama returned an invalid model list")

        model_names = {
            entry.get("name")
            for entry in models
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        }
        configured_model = self.configuration.model
        model_is_installed = configured_model in model_names or (
            ":" not in configured_model and f"{configured_model}:latest" in model_names
        )
        if not model_is_installed:
            raise ProviderModelNotFoundError(
                f"Ollama model '{configured_model}' is not installed. "
                f"Run `ollama pull {configured_model}`."
            )
        return True

    def generate(
        self,
        messages: Sequence[ModelMessage],
        configuration: ModelProviderConfig | None = None,
    ) -> ModelResponse:
        return self._generate(messages, configuration)

    def generate_structured(
        self,
        messages: Sequence[ModelMessage],
        schema: Mapping[str, JsonValue],
        configuration: ModelProviderConfig | None = None,
    ) -> ModelResponse:
        return self._generate(
            messages,
            configuration,
            schema=_ollama_compatible_schema(schema),
        )

    def _generate(
        self,
        messages: Sequence[ModelMessage],
        configuration: ModelProviderConfig | None,
        *,
        schema: Mapping[str, JsonValue] | None = None,
    ) -> ModelResponse:
        provider_configuration = configuration or ModelProviderConfig(
            timeout_seconds=self.configuration.timeout_seconds
        )
        request_payload: dict[str, JsonValue] = {
            "model": self.configuration.model,
            "messages": [message.model_dump(mode="json") for message in messages],
            "stream": False,
            "think": False,
            "options": {
                "temperature": provider_configuration.temperature,
                "num_predict": provider_configuration.max_tokens,
            },
        }
        if schema is not None:
            request_payload["format"] = dict(schema)

        payload = self._request_json(
            "/api/chat",
            request_payload,
            timeout_seconds=provider_configuration.timeout_seconds,
        )
        message = payload.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            raise ProviderMalformedResponseError(
                "Ollama returned a chat response without message content"
            )
        content = message["content"]
        if not content.strip():
            raise ProviderMalformedResponseError("Ollama returned empty chat message content")
        return ModelResponse(content=content)

    def _request_json(
        self,
        path: str,
        payload: dict[str, JsonValue] | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, JsonValue]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = Request(
            f"{self.configuration.base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json"} if data is not None else {},
            method="GET" if data is None else "POST",
        )
        timeout = self.configuration.timeout_seconds if timeout_seconds is None else timeout_seconds

        try:
            with urlopen(request, timeout=timeout) as response:
                body = response.read()
        except HTTPError as error:
            self._raise_http_error(error, error.read())
        except URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise ProviderTimeoutError("Ollama request timed out") from error
            raise ProviderUnavailableError("Ollama service is unavailable") from error
        except TimeoutError as error:
            raise ProviderTimeoutError("Ollama request timed out") from error
        except OSError as error:
            raise ProviderUnavailableError("Ollama service is unavailable") from error

        try:
            decoded = json.loads(body)
        except (JSONDecodeError, UnicodeDecodeError) as error:
            raise ProviderMalformedResponseError("Ollama returned malformed JSON") from error
        if not isinstance(decoded, dict):
            raise ProviderMalformedResponseError("Ollama returned an invalid JSON object")
        return decoded

    def _raise_http_error(self, error: HTTPError, body: bytes) -> NoReturn:
        try:
            decoded = json.loads(body)
        except (JSONDecodeError, UnicodeDecodeError):
            decoded = {}
        error_message = decoded.get("error", "") if isinstance(decoded, dict) else ""
        error_text = error_message.lower() if isinstance(error_message, str) else ""

        if error.code == 404 and "not found" in error_text and "model" in error_text:
            model = self.configuration.model
            raise ProviderModelNotFoundError(
                f"Ollama model '{model}' is unavailable. Run `ollama pull {model}`."
            ) from error
        if error.code in {408, 504}:
            raise ProviderTimeoutError("Ollama request timed out") from error
        if error.code in {502, 503} or error.code >= 500:
            raise ProviderUnavailableError("Ollama service is unavailable") from error
        raise ProviderRequestError(f"Ollama rejected the request (HTTP {error.code})") from error


def _ollama_compatible_schema(schema: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    definitions = schema.get("$defs", {})
    if not isinstance(definitions, dict):
        definitions = {}

    def normalize(value: object, resolving: frozenset[str] = frozenset()) -> JsonValue:
        if isinstance(value, dict):
            reference = value.get("$ref")
            if isinstance(reference, str):
                name = reference.rsplit("/", 1)[-1]
                definition = definitions.get(name)
                if not isinstance(definition, dict):
                    raise ProviderRequestError("Ollama cannot resolve the supplied JSON schema")
                if name in resolving:
                    return {}
                return normalize(definition, resolving | {name})

            if isinstance(value.get("anyOf"), list):
                alternatives = [
                    normalize(alternative, resolving) for alternative in value["anyOf"]
                ]
                non_null = [
                    alternative
                    for alternative in alternatives
                    if not isinstance(alternative, dict) or alternative.get("type") != "null"
                ]
                if len(non_null) == 1:
                    return non_null[0]
                return {"anyOf": alternatives}

            normalized: dict[str, JsonValue] = {}
            for key, child in value.items():
                if key in {
                    "$defs",
                    "description",
                    "discriminator",
                    "format",
                    "maxLength",
                    "minLength",
                    "pattern",
                    "title",
                    "default",
                }:
                    continue
                normalized_child = normalize(child, resolving)
                if (
                    key == "additionalProperties"
                    and isinstance(normalized_child, dict)
                    and not normalized_child
                ):
                    continue
                normalized[key] = normalized_child
            return normalized
        if isinstance(value, list):
            return [normalize(item, resolving) for item in value]
        if value is None or isinstance(value, (str, bool, int, float)):
            return value
        raise ProviderRequestError("Ollama cannot encode the supplied JSON schema")

    alternatives = schema.get("oneOf")
    if not isinstance(alternatives, list):
        normalized_schema = normalize(dict(schema))
        if not isinstance(normalized_schema, dict):
            raise ProviderRequestError("Ollama requires a JSON object schema")
        return normalized_schema

    normalized_alternatives = [normalize(branch) for branch in alternatives]
    if any(not isinstance(branch, dict) for branch in normalized_alternatives):
        raise ProviderRequestError("Ollama requires object variants in the JSON schema")
    return {"oneOf": normalized_alternatives}
