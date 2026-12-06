import re
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator

from coding_agent.core.enums import ExecutionMode
from coding_agent.core.errors import WorkspaceIsolationError

_PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "release"})
_SECRET_KEY_PATTERN = re.compile(r"(token|secret|password|api[_-]?key|credential)", re.IGNORECASE)
_SECRET_VALUE_PATTERN = re.compile(
    r"(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|ATATT[A-Za-z0-9_-]{20,})"
)


class WorkspaceRef(BaseModel):
    """Isolated workspace/worktree descriptor for stages accessing target repositories."""

    target_repository: str
    baseline_commit: str
    run_id: str
    workspace_path: str
    implementation_branch: str
    snapshot_hash: str | None = None
    ownership: Literal["writable_implementation", "isolated_test", "isolated_quality", "read_only"] = (
        "read_only"
    )
    cleanup_policy: Literal["retain_on_failure", "delete_after_run", "manual"] = "retain_on_failure"
    authorized: bool = False

    def assert_writable_isolated(self) -> None:
        branch = self.implementation_branch.strip().lower()
        if branch in _PROTECTED_BRANCHES:
            raise WorkspaceIsolationError(
                f"Direct implementation on protected branch '{self.implementation_branch}' is forbidden."
            )
        if not self.authorized:
            raise WorkspaceIsolationError(
                "Writable repository operations require an authorized isolated workspace."
            )
        if self.ownership == "read_only":
            raise WorkspaceIsolationError(
                "Cannot write to a read-only workspace snapshot."
            )


class ExecutionContext(BaseModel):
    """Shared non-secret execution context passed across stages and checkpoints."""

    run_id: str = Field(default_factory=lambda: str(uuid4()))
    thread_id: str = Field(default_factory=lambda: str(uuid4()))
    correlation_id: str = Field(default_factory=lambda: str(uuid4()))
    requirement_id: str | None = None
    jira_issue_key: str | None = None
    jira_issue_url: str | None = None
    target_repository: str = "repos/spring-petclinic"
    repository_baseline_commit: str = "unknown"
    workspace: WorkspaceRef | None = None
    approved_plan_artifact_id: str | None = None
    artifact_root: str = "artifacts"
    execution_mode: ExecutionMode = ExecutionMode.MOCK
    llm_provider_profile: str = "default"
    quality_policy_ref: str = "configs/quality_gates.yaml"
    scoring_policy_ref: str = "configs/scoring.yaml"
    metadata: dict[str, str] = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def reject_secrets_in_metadata(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if _SECRET_KEY_PATTERN.search(key) or _SECRET_VALUE_PATTERN.search(str(item)):
                raise ValueError(
                    f"Raw credentials must not be stored in ExecutionContext metadata (key='{key}')."
                )
        return value

    @model_validator(mode="after")
    def validate_no_secret_tokens(self) -> "ExecutionContext":
        for field_name in (
            "requirement_id",
            "target_repository",
            "llm_provider_profile",
            "quality_policy_ref",
            "scoring_policy_ref",
        ):
            val = getattr(self, field_name)
            if isinstance(val, str) and _SECRET_VALUE_PATTERN.search(val):
                raise ValueError(f"Potential credential detected in ExecutionContext.{field_name}.")
        return self

    @property
    def is_mock(self) -> bool:
        return self.execution_mode == ExecutionMode.MOCK
