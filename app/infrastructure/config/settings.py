from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Central configuration for the EDITH application.
    """

    app_name: str = "EDITH"
    app_version: str = "0.1.0"

    environment: str = "development"
    debug: bool = False

    log_level: str = "INFO"

    llm_provider: Literal["ollama"] = "ollama"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3:0.6b"
    ollama_timeout: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    max_history_messages: int = Field(default=6, ge=0)
    tool_execution_timeout: float = Field(default=15.0, gt=0, allow_inf_nan=False)
    tool_max_result_bytes: int = Field(default=16384, gt=0)
    confirmation_timeout_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()