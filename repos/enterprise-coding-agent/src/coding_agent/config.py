from typing import Literal
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):

    # LLM configuration
    llm_provider: Literal["ollama", "groq", "openai", "gemini"] = "ollama"
    llm_model: str = "qwen2.5-coder:7b"

    # Ollama
    ollama_base_url: str = "http://localhost:11434"

    # Cloud provider API keys
    groq_api_key: str = ""
    openai_api_key: str = ""
    google_api_key: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore"
    )


settings = Settings()