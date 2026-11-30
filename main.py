import json

from pydantic import JsonValue, ValidationError

from app.core.capabilities import (
    AuthorizationPolicy,
    AuthorizationPolicyConfig,
    CapabilityExecutionResult,
    PendingConfirmation,
    ToolExecutor,
    is_explicit_approval,
    is_explicit_rejection,
)
from app.core.models.execution.adapter import LegacyCommandAdapter
from app.core.models.memory.memory import get_default_context
from app.core.models.request import RequestModel
from app.core.runtime import CoreRuntime, ProposalExecutionOutcome, RequestManager
from app.engines.intelligence import (
    ActionProposal,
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
from tools.capabilities import register_default_capabilities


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
    tool_registry = register_default_capabilities()
    intelligence_engine = IntelligenceEngine(
        provider,
        ModelProviderConfig(
            timeout_seconds=settings.ollama_timeout,
            temperature=0.0,
            max_tokens=256,
        ),
        tool_registry=tool_registry,
        max_history_messages=settings.max_history_messages,
    )
    authorization_policy = AuthorizationPolicy(
        tool_registry,
        AuthorizationPolicyConfig(
            confirmation_timeout_seconds=settings.confirmation_timeout_seconds,
        ),
    )
    tool_executor = ToolExecutor(
        tool_registry,
        timeout_seconds=settings.tool_execution_timeout,
        max_result_bytes=settings.tool_max_result_bytes,
    )
    return CoreRuntime(
        LegacyCommandAdapter(context),
        context,
        intelligence_engine=intelligence_engine,
        authorization_policy=authorization_policy,
        tool_executor=tool_executor,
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


def _format_confirmation_prompt(pending: PendingConfirmation) -> str:
    args_text = json.dumps(pending.arguments, ensure_ascii=True, sort_keys=True)
    return (
        f"[CONFIRMATION REQUIRED]\n"
        f"Action: {pending.tool_id}\n"
        f"Permission: {pending.registered_permission}\n"
        f"Arguments: {args_text}\n"
        f"Reason: {pending.explanation}\n"
        f"Reply 'yes' to approve or 'no' to cancel."
    )


def _format_execution_outcome(outcome: ProposalExecutionOutcome) -> str:
    if outcome.status == "CONFIRMATION_REQUIRED" and outcome.pending_confirmation is not None:
        return _format_confirmation_prompt(outcome.pending_confirmation)

    result = outcome.execution_result
    if result is None:
        return f"[{outcome.status}] {outcome.authorization.reason}"

    cap_result = result.result_data
    if isinstance(cap_result, CapabilityExecutionResult):
        if cap_result.success:
            if cap_result.data is not None:
                data_text = json.dumps(cap_result.data, ensure_ascii=True)
                return f"[EXECUTED] {cap_result.message}\nResult: {data_text}"
            return f"[EXECUTED] {cap_result.message}"
        return f"[{cap_result.status.value}] {cap_result.message}"

    return result.message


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
    pending_action: tuple[RequestModel, ActionProposal, PendingConfirmation] | None = None

    while True:
        command = input("EDITH >> ")

        if command.lower() in ["exit", "quit"]:
            if pending_action is not None:
                runtime.reject_confirmation(pending_action[2].confirmation_id)
                pending_action = None
            print("EDITH OFFLINE")
            break

        if pending_action is not None:
            pending_request, pending_proposal, pending_conf = pending_action
            if is_explicit_approval(command):
                pending_action = None
                outcome = runtime.confirm_and_execute(
                    pending_request,
                    pending_proposal,
                    pending_conf.confirmation_id,
                )
                message = _format_execution_outcome(outcome)
                print(message)
                history_limit = (
                    runtime.intelligence_engine.max_history_messages
                    if runtime.intelligence_engine is not None
                    else 6
                )
                conversation_history.append({"role": "assistant", "content": message})
                conversation_history = (
                    conversation_history[-history_limit:] if history_limit > 0 else []
                )
                continue

            runtime.reject_confirmation(pending_conf.confirmation_id)
            pending_action = None
            if is_explicit_rejection(command):
                print("[CANCELLED] Action cancelled.")
                continue
            print("[CANCELLED] Pending action was not explicitly approved and has been cancelled.")

        try:
            request = request_manager.create_request(command, source="cli")
        except ValidationError as error:
            print(f"[ERROR] Invalid request: {error.errors()[0]['msg']}")
            continue

        if runtime.intelligence_engine is None:
            if runtime.authorization_policy is not None:
                print("[ERROR] Legacy execution is disabled when authorization policy is active.")
            else:
                print(runtime.execute(request).message)
            continue

        history_limit = runtime.intelligence_engine.max_history_messages
        recent_history = conversation_history[-history_limit:] if history_limit > 0 else []
        conversation_context: dict[str, JsonValue] = {
            "history": recent_history,
        }
        last_target = runtime.context.get("last_target")
        if isinstance(last_target, str):
            conversation_context["last_target"] = last_target
        last_result = runtime.context.get("last_capability_result")
        if isinstance(last_result, dict):
            conversation_context["last_capability_result"] = last_result

        try:
            interpreted = runtime.interpret(
                request,
                conversation_context=conversation_context,
            )
            if (
                isinstance(interpreted, ToolRequestResponse)
                and runtime.authorization_policy is not None
                and runtime.tool_executor is not None
            ):
                outcome = runtime.handle_proposal(request, interpreted.proposal)
                if (
                    outcome.status == "CONFIRMATION_REQUIRED"
                    and outcome.pending_confirmation is not None
                ):
                    pending_action = (request, interpreted.proposal, outcome.pending_confirmation)
                message = _format_execution_outcome(outcome)
            else:
                message = _format_intelligence_result(interpreted)

            conversation_history.extend(
                [
                    {"role": "user", "content": request.user_input},
                    {"role": "assistant", "content": message},
                ]
            )
            conversation_history = (
                conversation_history[-history_limit:] if history_limit > 0 else []
            )
        except IntelligenceError as error:
            message = f"[ERROR] {error}"
        print(message)


if __name__ == "__main__":
    main()
