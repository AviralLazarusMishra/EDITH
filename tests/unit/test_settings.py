import pytest

from app.infrastructure.config import get_settings


@pytest.fixture(autouse=True)
def clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_settings_load_environment(monkeypatch):
    monkeypatch.setenv("APP_NAME", "EDITH test")
    monkeypatch.setenv("APP_VERSION", "1.2.3")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen3:0.6b")
    monkeypatch.setenv("OLLAMA_TIMEOUT", "45")

    settings = get_settings()

    assert settings.app_name == "EDITH test"
    assert settings.app_version == "1.2.3"
    assert settings.environment == "test"
    assert settings.debug is True
    assert settings.log_level == "DEBUG"
    assert settings.llm_provider == "ollama"
    assert settings.ollama_base_url == "http://127.0.0.1:11434"
    assert settings.ollama_model == "qwen3:0.6b"
    assert settings.ollama_timeout == 45


def test_settings_reject_nonpositive_ollama_timeout(monkeypatch):
    monkeypatch.setenv("OLLAMA_TIMEOUT", "0")

    with pytest.raises(ValueError):
        get_settings()
