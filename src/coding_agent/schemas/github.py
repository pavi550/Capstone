from typing import Literal

from pydantic import BaseModel, Field

GitHubSyncStatus = Literal[
    "synchronized",
    "local_ahead",
    "local_behind",
    "diverged",
    "remote_branch_not_found",
    "remote_unavailable",
    "unknown",
]


class GitHubRepositoryIdentity(BaseModel):
    owner: str
    name: str
    url: str
    remote_name: str | None = None
    role: Literal["framework", "target", "upstream", "target_fork"]


class GitHubContext(BaseModel):
    status: Literal["connected", "degraded", "unavailable"] = "unavailable"
    mcp_connection_status: Literal["connected", "degraded", "unavailable"] = "unavailable"
    target_repository: GitHubRepositoryIdentity | None = None
    framework_repository: GitHubRepositoryIdentity | None = None
    upstream_repository: GitHubRepositoryIdentity | None = None
    target_fork: GitHubRepositoryIdentity | None = None
    framework_remote_metadata: dict = Field(default_factory=dict)
    default_branch: str | None = None
    local_branch: str | None = None
    remote_branch: str | None = None
    local_commit_sha: str | None = None
    remote_commit_sha: str | None = None
    working_tree_status: str = "unknown"
    knowledge_base_commit_sha: str | None = None
    synchronization_status: GitHubSyncStatus = "unknown"
    available_branches: list[dict] = Field(default_factory=list)
    recent_commits: list[dict] = Field(default_factory=list)
    pull_requests: list[dict] = Field(default_factory=list)
    issues: list[dict] = Field(default_factory=list)
    repository_tree: list[dict] = Field(default_factory=list)
    available_mcp_tools: list[str] = Field(default_factory=list)
    knowledge_base_cache_status: Literal[
        "valid", "missing", "stale", "unavailable", "unverified"
    ] = "missing"
    knowledge_base_fingerprint: str | None = None
    knowledge_base_sidecar_path: str | None = None
    retrieved_at: str | None = None
    execution_metrics: dict[str, float] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
