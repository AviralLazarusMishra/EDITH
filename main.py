from pydantic import JsonValue, ValidationError

from app.core.models.execution.adapter import LegacyCommandAdapter
from app.core.models.memory.memory import get_default_context
from app.core.runtime import CoreRuntime, RequestManager
from app.engines.intelligence import (
    ClarificationResponse,
    ConversationResponse,
    IntelligenceEngine,
    IntelligenceError,
    IntelligenceResult,
    ModelProviderConfig,
    OllamaProvider,
    OllamaProviderConfig,
    ToolRequestResponse,
)
from app.infrastructure.config import get_settings


def _build_default_runtime() -> CoreRuntime:
    settings = get_settings()
    if settings.llm_provider != "ollama":
        raise ValueError(f"Unsupported LLM_PROVIDER: {settings.llm_provider}")
    context = get_default_context()
    provider = OllamaProvider(
        OllamaProviderConfig(
            base_url=settings.ollama_base_url,
            model=settings.ollama_model,
            timeout_seconds=settings.ollama_timeout,
        )
    )
    intelligence_engine = IntelligenceEngine(
        provider,
        ModelProviderConfig(
            timeout_seconds=settings.ollama_timeout,
            temperature=0.0,
            max_tokens=256,
        ),
    )
    return CoreRuntime(
        LegacyCommandAdapter(context),
        context,
        intelligence_engine=intelligence_engine,
    )


def _format_intelligence_result(result: IntelligenceResult) -> str:
    if isinstance(result, ConversationResponse):
        return result.message
    if isinstance(result, ClarificationResponse):
        return result.question
    if isinstance(result, ToolRequestResponse):
        return (
            f"[CAPABILITY UNAVAILABLE] {result.proposal.tool_id} is not connected to a secure "
            "executor. No action was performed."
        )
    raise TypeError("IntelligenceEngine returned an unsupported result type")


def main(
    runtime: CoreRuntime | None = None,
    request_manager: RequestManager | None = None,
) -> None:
    if runtime is None:
        try:
            runtime = _build_default_runtime()
        except (ValidationError, ValueError) as error:
            print(f"[ERROR] Ollama configuration is invalid: {error}")
            return
    request_manager = RequestManager() if request_manager is None else request_manager
    print("EDITH ONLINE")

    if runtime.intelligence_engine is not None:
        try:
            runtime.intelligence_engine.health_check()
        except IntelligenceError as error:
            print(f"[WARNING] Intelligence provider unavailable: {error}")

    conversation_history: list[dict[str, str]] = []
    while True:
        command = input("EDITH >> ")

        if command.lower() in ["exit", "quit"]:
            print("EDITH OFFLINE")
            break

        try:
            request = request_manager.create_request(command, source="cli")
        except ValidationError as error:
            print(f"[ERROR] Invalid request: {error.errors()[0]['msg']}")
            continue
        if runtime.intelligence_engine is None:
            message = runtime.execute(request).message
        else:
            conversation_context: dict[str, JsonValue] = {
                "history": conversation_history[-4:],
            }
            last_target = runtime.context.get("last_target")
            if isinstance(last_target, str):
                conversation_context["last_target"] = last_target
            try:
                interpreted = runtime.interpret(
                    request,
                    conversation_context=conversation_context,
                )
                message = _format_intelligence_result(interpreted)
                conversation_history.extend(
                    [
                        {"role": "user", "content": request.user_input},
                        {"role": "assistant", "content": message},
                    ]
                )
                conversation_history = conversation_history[-4:]
            except IntelligenceError as error:
                message = f"[ERROR] {error}"
        print(message)


if __name__ == "__main__":
    main()
