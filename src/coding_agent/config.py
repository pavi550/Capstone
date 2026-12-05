from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]

ProviderName = Literal["ollama", "groq", "openai", "gemini", "openai_compatible"]


class Settings(BaseSettings):
    # Primary LLM configuration
    llm_provider: ProviderName = "ollama"
    llm_model: str = "qwen2.5-coder:7b"
    llm_fallback_providers: str = ""

    # Ollama
    ollama_base_url: str = "http://localhost:11434"

    # Cloud provider API keys
    groq_api_key: str = ""
    openai_api_key: str = ""
    google_api_key: str = ""

    # OpenAI-compatible & per-provider fallback overrides (shared with mcp/.env)
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_openai_model: str = ""
    llm_gemini_model: str = ""
    llm_groq_model: str = ""
    llm_ollama_model: str = ""
    llm_openai_compatible_model: str = ""
    llm_openai_compatible_base_url: str = ""
    llm_openai_compatible_api_key: str = ""

    # Jira Cloud integration
    jira_base_url: str = ""
    jira_email: str = ""
    jira_api_token: str = ""
    jira_project_key: str = "CP"
    jira_issue_type: str = "Task"
    jira_jql: str = 'project = "CP" AND status != Done ORDER BY created DESC'

    # Target application repository configuration
    target_repo_path: str = ""
    capstone_target_repo: str = ""
    target_repo_owner: str = ""
    target_repo_name: str = ""
    target_repo_branch: str = ""
    target_repo_upstream_owner: str = ""
    target_repo_upstream_name: str = ""
    repository_knowledge_base_dir: str = ".agentic_sdlc/knowledge"
    github_mcp_timeout_seconds: int = Field(default=30, ge=1, le=120)
    repository_scan_max_files: int = Field(default=20_000, ge=1)
    repository_scan_max_depth: int = Field(default=16, ge=1)
    repository_scan_max_file_bytes: int = Field(default=1_000_000, ge=1)

    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", extra="ignore")


settings = Settings()
