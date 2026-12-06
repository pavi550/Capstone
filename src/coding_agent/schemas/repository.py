from typing import Literal

from pydantic import BaseModel, Field

RepositoryDiscoveryStatus = Literal[
    "available",
    "invalid_path",
    "not_git_repository",
    "git_root_mismatch",
    "identity_mismatch",
    "unsupported_project_type",
]

WorkingTreeStatus = Literal["clean", "modified", "untracked", "mixed", "unknown"]


class RepositoryDiscoveryResult(BaseModel):
    status: RepositoryDiscoveryStatus
    repository_name: str
    repository_owner: str | None = None
    identity_source: Literal["origin", "configuration_unverified", "local_path"]
    identity_conflict: bool = False
    project_supported: bool = False
    local_path: str
    git_root: str | None = None
    git_root_matches_path: bool = False
    remote_origin: str | None = None
    current_branch: str | None = None
    detached_head: bool = False
    current_commit_sha: str | None = None
    default_branch: str | None = None
    working_tree_status: WorkingTreeStatus = "unknown"
    modified_file_count: int | None = None
    untracked_file_count: int | None = None
    languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    build_systems: list[str] = Field(default_factory=list)
    build_configuration_files: list[str] = Field(default_factory=list)
    source_directories: list[str] = Field(default_factory=list)
    test_directories: list[str] = Field(default_factory=list)
    discovery_seconds: float = 0.0
    warnings: list[str] = Field(default_factory=list)
