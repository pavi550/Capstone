import argparse
import asyncio
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from coding_agent.config import REPO_ROOT, settings
from coding_agent.knowledge.knowledge_base import knowledge_base_cache_path, load_knowledge_base
from coding_agent.schemas.github import GitHubContext, GitHubRepositoryIdentity

_GITHUB_NAME = re.compile(r"[A-Za-z0-9_.-]+\Z")
_GITHUB_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.IGNORECASE)


def parse_github_remote(remote_url: str | None) -> tuple[str, str] | None:
    if not remote_url:
        return None
    scp_remote = re.fullmatch(
        r"(?:[^@/:]+@)?github\.com:([^/\s]+)/([^/\s]+)",
        remote_url,
        re.IGNORECASE,
    )
    if scp_remote:
        owner, repository = scp_remote.groups()
    else:
        try:
            parsed = urlsplit(remote_url)
        except ValueError:
            return None
        if parsed.scheme.casefold() not in {"https", "ssh"}:
            return None
        if (parsed.hostname or "").casefold() != "github.com":
            return None
        parts = [part for part in parsed.path.strip("/").split("/") if part]
        if len(parts) != 2:
            return None
        owner, repository = parts
    repository = repository.removesuffix(".git")
    if (
        not _GITHUB_NAME.fullmatch(owner)
        or not _GITHUB_NAME.fullmatch(repository)
        or owner in {".", ".."}
        or repository in {".", ".."}
    ):
        return None
    return owner, repository


def _git_output(path: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(path), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    return result.stdout.strip()


def _repository_identity(
    remote_url: str | None,
    *,
    role: str,
    remote_name: str | None = None,
) -> GitHubRepositoryIdentity | None:
    parsed = parse_github_remote(remote_url)
    if parsed is None:
        return None
    owner, name = parsed
    return GitHubRepositoryIdentity(
        owner=owner,
        name=name,
        url=f"https://github.com/{owner}/{name}",
        remote_name=remote_name,
        role=role,
    )


def _remote_url(git_root: Path, remote_name: str) -> str | None:
    return _git_output(git_root, "config", "--get", f"remote.{remote_name}.url")


def _target_path(config) -> Path:
    configured = (
        config.target_repo_path.strip()
        or config.capstone_target_repo.strip()
        or "repos/spring-petclinic"
    )
    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path.absolute()


def _working_tree_state(git_root: Path | None, target_path: Path) -> tuple[str, int, int]:
    if git_root is None:
        return "unknown", 0, 0
    args = ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
    if git_root != target_path:
        args.extend(["--", os.path.relpath(target_path, git_root)])
    try:
        result = subprocess.run(
            ["git", "-C", str(git_root), *args],
            check=False,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown", 0, 0
    if result.returncode:
        return "unknown", 0, 0
    entries = result.stdout.decode("utf-8", errors="replace").split("\0")
    modified = 0
    untracked = 0
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 3:
            continue
        state = entry[:2]
        if state == "??":
            untracked += 1
        else:
            modified += 1
        if "R" in state or "C" in state:
            index += 1
    if modified and untracked:
        status = "mixed"
    elif modified:
        status = "modified"
    elif untracked:
        status = "untracked"
    else:
        status = "clean"
    return status, modified, untracked


def discover_github_identities(config=settings) -> dict:
    target_path = _target_path(config)
    warnings = []
    target_is_symlink = target_path.is_symlink()
    if not target_is_symlink:
        target_path = target_path.resolve()
    try:
        target_exists = target_path.is_dir() and not target_is_symlink
    except OSError:
        target_exists = False
    if not target_exists:
        warnings.append("Target repository path is missing or inaccessible.")

    git_root_text = (
        _git_output(target_path, "rev-parse", "--show-toplevel") if target_exists else None
    )
    git_root = Path(git_root_text).resolve() if git_root_text else None
    target_is_git_root = git_root == target_path if git_root else False
    target_branch = (
        _git_output(git_root, "branch", "--show-current")
        if target_is_git_root and git_root
        else None
    )
    target_sha = (
        _git_output(git_root, "rev-parse", "HEAD")
        if target_is_git_root and git_root
        else None
    )
    target_default_branch = None
    if target_is_git_root and git_root:
        default_ref = _git_output(
            git_root,
            "symbolic-ref",
            "--quiet",
            "--short",
            "refs/remotes/origin/HEAD",
        )
        target_default_branch = default_ref.removeprefix("origin/") if default_ref else None
    target_worktree_status, modified_count, untracked_count = _working_tree_state(
        git_root, target_path
    )
    target_discovery = {
        "status": "available" if target_exists else "invalid_path",
        "local_path": str(target_path),
        "git_root": str(git_root) if git_root else None,
        "git_root_matches_path": target_is_git_root,
        "current_branch": target_branch,
        "current_commit_sha": target_sha,
        "default_branch": target_default_branch,
        "working_tree_status": target_worktree_status,
        "modified_file_count": modified_count,
        "untracked_file_count": untracked_count,
    }
    if git_root and not target_is_git_root:
        warnings.append(
            "The target is a nested snapshot without independent Git metadata."
        )
    elif not git_root:
        warnings.append("The target has no Git worktree metadata.")

    target_origin = None
    target_upstream = None
    if target_is_git_root and git_root:
        target_origin = _repository_identity(
            _remote_url(git_root, "origin"),
            role="target",
            remote_name="origin",
        )
        target_upstream = _repository_identity(
            _remote_url(git_root, "upstream"),
            role="upstream",
            remote_name="upstream",
        )

    configured_owner = config.target_repo_owner.strip()
    configured_name = config.target_repo_name.strip()
    target_identity = None
    if configured_owner and configured_name:
        try:
            target_identity = _configured_identity(
                configured_owner, configured_name, role="target"
            )
        except ValueError:
            warnings.append("Configured target repository identity is invalid.")
        if target_origin and (
            target_origin.owner.casefold() != configured_owner.casefold()
            or target_origin.name.casefold() != configured_name.casefold()
        ):
            target_identity = None
            warnings.append(
                "Configured target identity conflicts with the target checkout's origin."
            )
    elif configured_owner or configured_name:
        warnings.append("Set both TARGET_REPO_OWNER and TARGET_REPO_NAME to configure a target.")
    elif target_origin:
        target_identity = target_origin
    elif target_is_git_root:
        warnings.append("The target checkout has no valid GitHub origin remote.")

    upstream_identity = target_upstream
    if config.target_repo_upstream_owner.strip() and config.target_repo_upstream_name.strip():
        try:
            upstream_identity = _configured_identity(
                config.target_repo_upstream_owner.strip(),
                config.target_repo_upstream_name.strip(),
                role="upstream",
                remote_name="configured_upstream",
            )
        except ValueError:
            upstream_identity = None
            warnings.append("Configured upstream repository identity is invalid.")
    elif bool(config.target_repo_upstream_owner.strip()) != bool(
        config.target_repo_upstream_name.strip()
    ):
        warnings.append(
            "Set both TARGET_REPO_UPSTREAM_OWNER and TARGET_REPO_UPSTREAM_NAME to configure upstream."
        )

    framework_git_root_text = _git_output(REPO_ROOT, "rev-parse", "--show-toplevel")
    framework_git_root = Path(framework_git_root_text) if framework_git_root_text else None
    framework_identity = (
        _repository_identity(
            _remote_url(framework_git_root, "origin"),
            role="framework",
            remote_name="origin",
        )
        if framework_git_root
        else None
    )
    if framework_identity is None:
        warnings.append("Framework GitHub identity could not be derived from its origin remote.")
    framework_branch = (
        _git_output(framework_git_root, "branch", "--show-current")
        if framework_git_root
        else None
    )
    framework_sha = (
        _git_output(framework_git_root, "rev-parse", "HEAD")
        if framework_git_root
        else None
    )

    target_local_sha = target_sha if target_is_git_root else None
    target_fork = None
    if (
        target_identity
        and upstream_identity
        and target_origin
        and (target_origin.owner.casefold(), target_origin.name.casefold())
        != (upstream_identity.owner.casefold(), upstream_identity.name.casefold())
    ):
        target_fork = _configured_identity(
            target_origin.owner,
            target_origin.name,
            role="target_fork",
            remote_name=target_origin.remote_name,
        )
    return {
        "target_discovery": target_discovery,
        "target_identity": target_identity,
        "target_fork": target_fork,
        "upstream_identity": upstream_identity,
        "framework_identity": framework_identity,
        "framework_branch": framework_branch,
        "framework_commit_sha": framework_sha,
        "target_is_git_root": target_is_git_root,
        "target_branch": target_branch,
        "target_local_commit_sha": target_local_sha,
        "warnings": warnings,
    }


def _configured_identity(
    owner: str,
    name: str,
    *,
    role: str,
    remote_name: str | None = None,
) -> GitHubRepositoryIdentity:
    parsed = parse_github_remote(f"https://github.com/{owner}/{name}")
    if parsed is None or parsed != (owner, name):
        raise ValueError("Configured GitHub repository identity is invalid.")
    return GitHubRepositoryIdentity(
        owner=owner,
        name=name,
        url=f"https://github.com/{owner}/{name}",
        remote_name=remote_name,
        role=role,
    )


def _validated_remote_metadata(data: object, identity: GitHubRepositoryIdentity) -> dict:
    if not isinstance(data, dict):
        raise TypeError("GitHub returned invalid repository metadata.")
    owner = data.get("owner")
    name = data.get("name")
    url = data.get("html_url")
    default_branch = data.get("default_branch")
    if not isinstance(owner, str) or not isinstance(name, str) or not isinstance(url, str):
        raise TypeError("GitHub repository metadata is missing its identity.")
    if owner.casefold() != identity.owner.casefold() or name.casefold() != identity.name.casefold():
        raise ValueError("GitHub repository identity did not match the validated local identity.")
    parsed_url = urlsplit(url)
    if (
        parsed_url.scheme != "https"
        or parsed_url.hostname != "github.com"
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.query
        or parsed_url.fragment
        or parsed_url.path.rstrip("/").casefold()
        != f"/{identity.owner}/{identity.name}".casefold()
    ):
        raise ValueError("GitHub returned an unexpected repository URL.")
    if default_branch is not None and not isinstance(default_branch, str):
        raise ValueError("GitHub returned an invalid default branch.")
    parent = data.get("parent")
    return {
        "owner": owner,
        "name": name,
        "url": f"https://github.com/{owner}/{name}",
        "default_branch": default_branch,
        "private": data.get("private"),
        "fork": data.get("fork"),
        "archived": data.get("archived"),
        "pushed_at": data.get("pushed_at"),
        "parent": (
            {
                "owner": parent.get("owner"),
                "name": parent.get("name"),
                "url": (
                    f"https://github.com/{parent['owner']}/{parent['name']}"
                    if isinstance(parent.get("owner"), str)
                    and isinstance(parent.get("name"), str)
                    and _GITHUB_NAME.fullmatch(parent["owner"])
                    and _GITHUB_NAME.fullmatch(parent["name"])
                    else None
                ),
            }
            if isinstance(parent, dict)
            else None
        ),
    }


def classify_synchronization(comparison: object) -> str:
    if not isinstance(comparison, dict):
        return "unknown"
    if (
        not isinstance(comparison.get("ahead_by"), int)
        or isinstance(comparison.get("ahead_by"), bool)
        or not isinstance(comparison.get("behind_by"), int)
        or isinstance(comparison.get("behind_by"), bool)
    ):
        return "unknown"
    return {
        "identical": "synchronized",
        "ahead": "local_ahead",
        "behind": "local_behind",
        "diverged": "diverged",
    }.get(comparison.get("status"), "unknown")


async def _call_optional(client, context: GitHubContext, tool: str, arguments: dict):
    from coding_agent.integrations.github_mcp_client import GitHubMCPError

    try:
        return await client.call_read_only_tool(tool, arguments)
    except GitHubMCPError as exc:
        context.warnings.append(f"{tool}: {exc}")
        return None


async def _collect_framework_context(
    client, context: GitHubContext, identity: GitHubRepositoryIdentity, framework_branch: str | None
) -> None:
    from coding_agent.integrations.github_mcp_client import GitHubMCPError

    context.available_mcp_tools = client.available_tools
    try:
        repository_data = await client.call_read_only_tool("get_repository")
        repository = _validated_remote_metadata(repository_data, identity)
    except (GitHubMCPError, TypeError, ValueError) as exc:
        context.errors.append(f"Framework repository metadata: {exc}")
        return
    branches = await _call_optional(client, context, "list_branches", {"per_page": 100, "page": 1})
    branches_are_valid = isinstance(branches, list) and all(
        isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and isinstance(item.get("commit_sha"), str)
        for item in branches
    )
    if not branches_are_valid:
        if branches is not None:
            context.warnings.append("GitHub returned invalid framework branch metadata.")
        branches = []
    default_branch = repository["default_branch"]
    selected_branch = framework_branch if any(
        item.get("name") == framework_branch for item in branches if isinstance(item, dict)
    ) else default_branch
    branch_data = (
        await _call_optional(client, context, "get_branch", {"branch": selected_branch})
        if selected_branch
        else None
    )
    commits = (
        await _call_optional(
            client,
            context,
            "list_commits",
            {"branch": selected_branch, "per_page": 5, "page": 1},
        )
        if selected_branch
        else []
    )
    context.framework_remote_metadata = {
        **repository,
        "local_branch": framework_branch,
        "local_commit_sha": context.framework_remote_metadata.get("local_commit_sha"),
        "remote_branch": selected_branch,
        "remote_commit_sha": (
            branch_data.get("commit", {}).get("sha")
            if isinstance(branch_data, dict)
            else None
        ),
        "branches": branches,
        "recent_commits": commits if isinstance(commits, list) else [],
    }


async def _collect_target_context(
    client,
    context: GitHubContext,
    identity: GitHubRepositoryIdentity,
    identities: dict,
    config,
) -> None:
    from coding_agent.integrations.github_mcp_client import GitHubMCPError

    context.available_mcp_tools = client.available_tools
    try:
        repository_data = await client.call_read_only_tool("get_repository")
        repository = _validated_remote_metadata(repository_data, identity)
    except (GitHubMCPError, TypeError, ValueError) as exc:
        context.errors.append(f"Target repository metadata: {exc}")
        return

    context.target_repository = GitHubRepositoryIdentity(
        owner=repository["owner"],
        name=repository["name"],
        url=repository["url"],
        remote_name=identity.remote_name,
        role="target",
    )
    context.default_branch = repository["default_branch"]
    if repository["parent"]:
        parent = repository["parent"]
        if isinstance(parent["owner"], str) and isinstance(parent["name"], str):
            context.upstream_repository = GitHubRepositoryIdentity(
                owner=parent["owner"],
                name=parent["name"],
                url=f"https://github.com/{parent['owner']}/{parent['name']}",
                role="upstream",
            )
    if identities.get("target_fork"):
        context.target_fork = identities["target_fork"]
    elif repository["fork"] is True and context.upstream_repository:
        context.target_fork = GitHubRepositoryIdentity(
            owner=context.target_repository.owner,
            name=context.target_repository.name,
            url=context.target_repository.url,
            remote_name=identity.remote_name,
            role="target_fork",
        )
    context.knowledge_base_commit_sha = (
        identities["target_local_commit_sha"] if identities["target_is_git_root"] else None
    )

    branches = await _call_optional(
        client, context, "list_branches", {"per_page": 100, "page": 1}
    )
    branches_are_valid = isinstance(branches, list) and all(
        isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and isinstance(item.get("commit_sha"), str)
        for item in branches
    )
    context.available_branches = branches if branches_are_valid else []
    local_branch = identities["target_branch"]
    configured_branch = config.target_repo_branch.strip()
    remote_branch = configured_branch or local_branch or context.default_branch
    context.local_branch = local_branch
    context.local_commit_sha = identities["target_local_commit_sha"]
    context.working_tree_status = identities["target_discovery"]["working_tree_status"]
    context.remote_branch = remote_branch
    if branches is None:
        context.synchronization_status = "remote_unavailable"
    elif not branches_are_valid:
        context.synchronization_status = "unknown"
    elif not remote_branch or not any(
        item["name"] == remote_branch for item in context.available_branches
    ):
        context.synchronization_status = "remote_branch_not_found"
    else:
        branch_data = await _call_optional(
            client, context, "get_branch", {"branch": remote_branch}
        )
        if isinstance(branch_data, dict):
            commit = branch_data.get("commit")
            sha = commit.get("sha") if isinstance(commit, dict) else None
            if isinstance(sha, str) and _GITHUB_SHA.fullmatch(sha):
                context.remote_commit_sha = sha
        if context.local_commit_sha and context.remote_commit_sha:
            comparison = await _call_optional(
                client,
                context,
                "compare_commits",
                {"base": context.remote_commit_sha, "head": context.local_commit_sha},
            )
            context.synchronization_status = classify_synchronization(comparison)
        else:
            context.synchronization_status = "unknown"

    if remote_branch:
        commits = await _call_optional(
            client,
            context,
            "list_commits",
            {"branch": remote_branch, "per_page": 10, "page": 1},
        )
        context.recent_commits = commits if isinstance(commits, list) else []
    pull_requests = await _call_optional(
        client, context, "list_pull_requests", {"state": "open", "per_page": 10, "page": 1}
    )
    context.pull_requests = pull_requests if isinstance(pull_requests, list) else []
    issues = await _call_optional(
        client, context, "list_issues", {"state": "open", "per_page": 10, "page": 1}
    )
    context.issues = issues if isinstance(issues, list) else []
    tree = await _call_optional(
        client, context, "get_repository_tree", {"ref": remote_branch or context.default_branch}
    )
    context.repository_tree = (
        tree.get("tree", []) if isinstance(tree, dict) and isinstance(tree.get("tree"), list) else []
    )


def _commit_differs_in_target(git_root: Path, old_commit: str, new_commit: str, target_path: Path):
    relative_target = os.path.relpath(target_path, git_root)
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(git_root),
                "diff",
                "--quiet",
                old_commit,
                new_commit,
                "--",
                relative_target,
            ],
            check=False,
            capture_output=True,
            timeout=10,
        )
    except FileNotFoundError:
        return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        return True
    return None


def _load_knowledge_base(config, context: GitHubContext, identities: dict):
    target_path = Path(identities["target_discovery"]["local_path"])
    try:
        cache_path = knowledge_base_cache_path({"local_path": str(target_path)}, config)
    except ValueError:
        context.knowledge_base_cache_status = "unavailable"
        context.warnings.append("Knowledge-base cache must remain outside the target repository.")
        return None
    try:
        knowledge_base = load_knowledge_base(cache_path)
    except FileNotFoundError:
        context.knowledge_base_cache_status = "missing"
        context.warnings.append(
            "Local knowledge-base cache was not found; build it before refreshing GitHub context."
        )
        return None
    except (OSError, TypeError, ValueError):
        context.knowledge_base_cache_status = "unavailable"
        context.warnings.append("Local knowledge-base cache could not be read or validated.")
        return None
    metadata = knowledge_base.get("repository_metadata", {})
    if metadata.get("local_path") != str(target_path):
        context.knowledge_base_cache_status = "stale"
        context.warnings.append("Local knowledge-base cache points to a different target path.")
        return None
    context.knowledge_base_fingerprint = metadata.get("working_tree_fingerprint")
    cached_status = metadata.get("working_tree_status")
    current_status = identities["target_discovery"]["working_tree_status"]
    cached_commit = metadata.get("current_commit_sha")
    current_commit = (
        identities["target_local_commit_sha"]
        if identities["target_is_git_root"]
        else identities["framework_commit_sha"]
    )
    if cached_status == "clean" and current_status == "clean":
        if cached_commit == current_commit:
            cache_status = "valid"
        elif (
            identities["target_discovery"]["git_root"]
            and cached_commit
            and current_commit
        ):
            changed = _commit_differs_in_target(
                Path(identities["target_discovery"]["git_root"]),
                cached_commit,
                current_commit,
                target_path,
            )
            cache_status = "stale" if changed is True else "valid" if changed is False else "unverified"
        else:
            cache_status = "unverified"
    elif current_status != "clean" and cached_status == "clean":
        cache_status = "stale"
    else:
        cache_status = "unverified"
    context.knowledge_base_cache_status = cache_status
    if cache_status == "stale":
        context.warnings.append(
            "Local PetClinic files changed since the knowledge base was generated; refresh it "
            "before relying on its source inventory."
        )
    elif cache_status == "unverified":
        context.warnings.append(
            "Knowledge-base freshness could not be verified without rescanning its source files."
        )
    return knowledge_base


def github_context_sidecar_path(knowledge_base_path: str | Path) -> Path:
    return Path(knowledge_base_path).with_suffix(".github.json")


def save_github_context(
    knowledge_base_path: str | Path,
    fingerprint: str | None,
    context: GitHubContext | dict,
) -> Path:
    context_data = (
        context.model_dump(mode="json") if isinstance(context, GitHubContext) else context
    )
    sidecar = github_context_sidecar_path(knowledge_base_path)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "knowledge_base_fingerprint": fingerprint,
        "github_context": context_data,
    }
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=sidecar.parent,
            prefix=f".{sidecar.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary_path = Path(file.name)
            json.dump(payload, file, indent=2, ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        temporary_path.replace(sidecar)
    except OSError:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise
    return sidecar


def load_knowledge_base_with_github_context(knowledge_base: dict) -> dict:
    enriched = dict(knowledge_base)
    cache_path = knowledge_base.get("cache_path")
    if not cache_path:
        return enriched
    sidecar = github_context_sidecar_path(cache_path)
    try:
        with sidecar.open(encoding="utf-8") as file:
            payload = json.load(file)
    except FileNotFoundError:
        return enriched
    except (OSError, json.JSONDecodeError):
        enriched["github_context_warning"] = "GitHub context sidecar could not be read."
        return enriched
    if (
        isinstance(payload, dict)
        and payload.get("schema_version") == 1
        and payload.get("knowledge_base_fingerprint")
        == knowledge_base.get("repository_metadata", {}).get("working_tree_fingerprint")
        and isinstance(payload.get("github_context"), dict)
    ):
        enriched["github_context"] = payload["github_context"]
    else:
        enriched["github_context_warning"] = (
            "GitHub context sidecar is invalid or does not match the knowledge-base fingerprint."
        )
    return enriched


async def refresh_github_context(config=settings) -> GitHubContext:
    started = time.perf_counter()
    identities = discover_github_identities(config)
    target_metadata = identities["target_discovery"]
    context = GitHubContext(
        target_repository=identities["target_identity"],
        framework_repository=identities["framework_identity"],
        upstream_repository=identities["upstream_identity"],
        target_fork=identities["target_fork"],
        local_branch=identities["target_branch"],
        local_commit_sha=identities["target_local_commit_sha"],
        knowledge_base_commit_sha=(
            identities["target_local_commit_sha"] if identities["target_is_git_root"] else None
        ),
        working_tree_status=target_metadata["working_tree_status"],
        warnings=identities["warnings"],
        retrieved_at=datetime.now(UTC).isoformat(),
    )
    if identities["framework_identity"]:
        context.framework_remote_metadata = {
            "identity": identities["framework_identity"].model_dump(mode="json"),
            "local_branch": identities["framework_branch"],
            "local_commit_sha": identities["framework_commit_sha"],
        }
    knowledge_base = _load_knowledge_base(config, context, identities)
    if not identities["target_identity"]:
        context.synchronization_status = "remote_unavailable"
        context.warnings.append(
            "No dedicated Spring PetClinic GitHub repository is configured; target synchronization "
            "was not compared."
        )

    from coding_agent.integrations.github_mcp_client import (
        GitHubMCPClient,
        GitHubMCPError,
    )

    timeout = config.github_mcp_timeout_seconds
    target_identity = identities["target_identity"]
    framework_identity = identities["framework_identity"]
    connected_to_framework_only = False
    if target_identity:
        remote_branch = (
            config.target_repo_branch.strip()
            or identities["target_branch"]
            or "main"
        )
        client_identity = target_identity
    elif framework_identity:
        remote_branch = "main"
        client_identity = framework_identity
        connected_to_framework_only = True
    else:
        client_identity = None
        remote_branch = "main"

    if client_identity:
        try:
            async with GitHubMCPClient(
                client_identity.owner,
                client_identity.name,
                branch=remote_branch,
                timeout=timeout,
            ) as client:
                context.mcp_connection_status = "connected"
                if connected_to_framework_only:
                    await _collect_framework_context(
                        client,
                        context,
                        client_identity,
                        identities["framework_branch"],
                    )
                else:
                    await _collect_target_context(
                        client,
                        context,
                        client_identity,
                        identities,
                        config,
                    )
                    if framework_identity and (
                        framework_identity.owner.casefold() != client_identity.owner.casefold()
                        or framework_identity.name.casefold()
                        != client_identity.name.casefold()
                    ):
                        context.framework_remote_metadata["identity"] = (
                            framework_identity.model_dump(mode="json")
                        )
                context.execution_metrics.update(client.metrics)
        except GitHubMCPError as exc:
            context.mcp_connection_status = "unavailable"
            if target_identity:
                context.synchronization_status = "remote_unavailable"
            context.errors.append(str(exc))
        except (OSError, ValueError):
            context.mcp_connection_status = "unavailable"
            context.errors.append("GitHub MCP integration could not validate the remote response.")
    else:
        context.mcp_connection_status = "unavailable"
        context.errors.append(
            "No validated target or framework GitHub identity is available for MCP connection."
        )

    if target_identity and context.target_repository:
        context.status = (
            "connected"
            if context.mcp_connection_status == "connected" and not context.errors
            else "degraded"
        )
    else:
        context.status = "degraded"
    if context.mcp_connection_status == "unavailable":
        context.status = "unavailable"
    context.execution_metrics["total_seconds"] = round(time.perf_counter() - started, 6)

    if knowledge_base and knowledge_base.get("cache_path"):
        try:
            sidecar_path = save_github_context(
                knowledge_base["cache_path"],
                context.knowledge_base_fingerprint,
                context,
            )
            context.knowledge_base_sidecar_path = str(sidecar_path)
        except OSError:
            context.warnings.append("GitHub context could not be saved to the knowledge-base sidecar.")
    return context


async def _run_integration() -> None:
    context = await refresh_github_context()
    print(json.dumps(context.model_dump(mode="json"), indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Refresh read-only GitHub MCP context for the configured local repository."
    )
    parser.parse_args()
    asyncio.run(_run_integration())


if __name__ == "__main__":
    main()
