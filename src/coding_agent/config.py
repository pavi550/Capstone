from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]

ProviderName = Literal["ollama", "groq", "openai", "gemini", "openai_compatible"]
TestingMode = Literal["basic", "standard", "full"]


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
    target_repo_url: str = ""
    target_repo_remote: str = "origin"
    target_repo_base_branch: str = "main"
    target_repo_owner: str = ""
    target_repo_name: str = ""
    target_repo_branch: str = ""
    target_repo_upstream_owner: str = ""
    target_repo_upstream_name: str = ""
    target_branch_template: str = "feature/{jira_issue_key}"
    target_commit_template: str = "{jira_issue_key}: {summary}"
    target_pr_title_template: str = "{jira_issue_key}: {summary}"
    git_author_name: str = ""
    git_author_email: str = ""
    github_token: str = ""
    github_owner: str = ""
    github_repo: str = ""
    github_branch: str = "main"
    repository_knowledge_base_dir: str = ".agentic_sdlc/knowledge"
    execution_db_path: str = ".agentic_sdlc/execution_journal.sqlite3"
    execution_workspace_root: str = "workspace/executions"
    max_correction_attempts: int = Field(default=3, ge=0, le=10)
    testing_mode: TestingMode = "basic"
    allow_remote_git_push: bool = False
    allow_github_pr_creation: bool = False
    allow_github_pr_review_comments: bool = False
    allow_dev_validation_deploy: bool = False
    require_remote_ci: bool = False
    required_ci_checks: str = ""
    permitted_skipped_ci_checks: str = ""
    ci_poll_interval_seconds: float = Field(default=5.0, ge=0.1, le=60.0)
    ci_poll_timeout_seconds: int = Field(default=300, ge=5, le=3600)
    dev_validation_health_url: str = ""
    dev_validation_command: str = ""
    protected_branches: str = "main,master,develop,release,sdlcflow"
    protected_eval_paths: str = (
        ".github/workflows/trusted-evaluator.yml,tests/contracts/,"
        "configs/quality_gates.yaml,configs/scoring.yaml"
    )
    github_mcp_timeout_seconds: int = Field(default=30, ge=1, le=120)
    repository_scan_max_files: int = Field(default=20_000, ge=1)
    repository_scan_max_depth: int = Field(default=16, ge=1)
    repository_scan_max_file_bytes: int = Field(default=1_000_000, ge=1)

    # Centralized logging & service lifecycle configuration
    log_level: str = "INFO"
    log_dir: str = "logs"
    log_console_enabled: bool = True
    log_file_enabled: bool = True
    log_json_enabled: bool = True
    log_max_bytes: int = Field(default=10_485_760, ge=1024)
    log_backup_count: int = Field(default=5, ge=1, le=50)
    log_retention_days: int = Field(default=30, ge=1, le=3650)
    log_service_levels: str = ""
    runtime_dir: str = "runtime"
    backend_host: str = "127.0.0.1"
    backend_port: int = Field(default=8000, ge=1, le=65535)
    frontend_host: str = "127.0.0.1"
    frontend_port: int = Field(default=8501, ge=1, le=65535)

    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", extra="ignore")


settings = Settings()
