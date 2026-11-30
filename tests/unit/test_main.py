import pytest

import main as main_module
from app.core.models.memory.memory import MemoryContext
from app.core.runtime import CoreRuntime
from app.engines.intelligence import IntelligenceEngine, OllamaProvider
from app.engines.intelligence.errors import ProviderUnavailableError
from app.engines.intelligence.mock_provider import MockProvider
from app.infrastructure.config.settings import Settings
from tools.capabilities import register_default_capabilities


def _mock_runtime(responses, *, available=True):
    context = MemoryContext()
    return CoreRuntime(
        execution_engine=object(),
        context=context,
        intelligence_engine=IntelligenceEngine(
            MockProvider(responses, available=available),
            tool_registry=register_default_capabilities(),
        ),
    )


@pytest.mark.parametrize("exit_command", ["quit", "exit"])
def test_main_preserves_cli_exit_loop(monkeypatch, capsys, exit_command):
    commands = iter([exit_command])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    monkeypatch.setattr(
        main_module,
        "_build_default_runtime",
        lambda: _mock_runtime(['{"kind":"conversation","message":"unused"}']),
    )

    main_module.main()

    output = capsys.readouterr().out
    assert "EDITH ONLINE" in output
    assert "EDITH OFFLINE" in output


def test_main_reports_invalid_empty_request_and_continues(monkeypatch, capsys):
    commands = iter(["  ", "quit"])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    monkeypatch.setattr(
        main_module,
        "_build_default_runtime",
        lambda: _mock_runtime(['{"kind":"conversation","message":"unused"}']),
    )

    main_module.main()

    output = capsys.readouterr().out
    assert "[ERROR] Invalid request:" in output
    assert "EDITH OFFLINE" in output


def test_default_runtime_uses_ollama_and_not_a_mock_fallback(monkeypatch):
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            llm_provider="ollama",
            ollama_base_url="http://localhost:11434",
            ollama_model="qwen3:0.6b",
            ollama_timeout=60,
        ),
    )
    monkeypatch.setattr(main_module, "get_default_context", MemoryContext)

    runtime = main_module._build_default_runtime()

    assert runtime.intelligence_engine is not None
    assert isinstance(runtime.intelligence_engine._provider, OllamaProvider)
    discovered_ids = {
        metadata.tool_id
        for metadata in runtime.intelligence_engine.tool_registry.discover(active=True)
    }
    assert discovered_ids == {"edith.network:port-scan", "edith.domain:whois"}


def test_cli_routes_conversation_and_tool_proposal_through_intelligence(
    monkeypatch,
    capsys,
):
    class ExecutionSpy:
        calls = 0

        def execute(self, request, context):
            self.calls += 1
            return "unexpected execution"

    responses = [
        '{"kind":"conversation"}',
        "Hello from Qwen.",
        '{"kind":"tool_request"}',
        (
            '{"kind":"tool_request","proposal":{"tool_id":"edith.network:port-scan",'
            '"arguments":{"target":"192.168.1.1"},"explanation":"Scan the host.",'
            '"required_permission":"sensitive"}}'
        ),
    ]
    runtime = _mock_runtime(responses)
    runtime.execution_engine = ExecutionSpy()
    commands = iter(["Hello EDITH", "Scan 192.168.1.1", "quit"])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    monkeypatch.setattr(main_module, "_build_default_runtime", lambda: runtime)

    main_module.main()

    output = capsys.readouterr().out
    assert "Hello from Qwen." in output
    assert "CAPABILITY UNAVAILABLE" in output
    assert "No action was performed." in output
    assert runtime.execution_engine.calls == 0
    assert len(runtime.intelligence_engine._provider.calls) == 4
    second_messages = runtime.intelligence_engine._provider.calls[3][0]
    assert "Hello EDITH" in second_messages[1].content


def test_cli_reports_ollama_unavailable_at_startup_without_crashing(monkeypatch, capsys):
    commands = iter(["Hello EDITH", "quit"])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    monkeypatch.setattr(
        main_module,
        "_build_default_runtime",
        lambda: _mock_runtime(
            [ProviderUnavailableError("offline")],
            available=False,
        ),
    )

    main_module.main()

    output = capsys.readouterr().out
    assert "[WARNING] Intelligence provider unavailable:" in output
    assert "[ERROR] Mock provider is unavailable" in output
    assert "EDITH OFFLINE" in output
