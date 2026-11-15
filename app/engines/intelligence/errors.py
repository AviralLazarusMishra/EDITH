class IntelligenceError(RuntimeError):
    """Base error for interpretation and model-provider failures."""

    code = "INTELLIGENCE_ERROR"


class ProviderError(IntelligenceError):
    """Base error that provider implementations should raise for provider failures."""

    code = "PROVIDER_ERROR"


class ProviderUnavailableError(ProviderError):
    """Raised when a configured model provider cannot be reached or used."""

    code = "PROVIDER_UNAVAILABLE"


class ProviderTimeoutError(ProviderError):
    """Raised when a model provider does not respond before its timeout."""

    code = "PROVIDER_TIMEOUT"


class ProviderModelNotFoundError(ProviderError):
    """Raised when the configured model is not available from the provider."""

    code = "PROVIDER_MODEL_NOT_FOUND"


class ProviderMalformedResponseError(ProviderError):
    """Raised when a provider returns a malformed native API response."""

    code = "PROVIDER_MALFORMED_RESPONSE"


class ProviderRequestError(ProviderError):
    """Raised when a provider rejects a request for a non-transient reason."""

    code = "PROVIDER_REQUEST_ERROR"


class InvalidModelResponseError(IntelligenceError):
    """Raised when a model provider returns an empty or invalid response envelope."""

    code = "INVALID_MODEL_RESPONSE"


class StructuredOutputError(InvalidModelResponseError):
    """Raised when structured model output is malformed or fails schema validation."""

    code = "STRUCTURED_OUTPUT_ERROR"


class IntelligenceUnavailableError(IntelligenceError):
    """Raised when CoreRuntime interpretation is requested without a configured engine."""

    code = "INTELLIGENCE_UNAVAILABLE"
