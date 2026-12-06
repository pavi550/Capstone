import asyncio
import json
import subprocess
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from coding_agent.config import Settings
from coding_agent.integrations.github_mcp_client import (
    READ_ONLY_TOOLS,
    GitHubMCPClient,
    GitHubMCPError,
    _validate_arguments,
)
from coding_agent.knowledge.github_context import (
    _collect_target_context,
    classify_synchronization,
    discover_github_identities,
    load_knowledge_base_with_github_context,
    parse_github_remote,
    save_github_context,
)
from coding_agent.knowledge.knowledge_base import create_or_load_knowledge_base
from coding_agent.schemas.github import GitHubContext, GitHubRepositoryIdentity


def _git(path, *args):
    subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _repository(path, origin="git@github.com:acme/petclinic.git", upstream=None):
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "feature/read-only")
    _git(path, "config", "user.name", "Integration Test")
    _git(path, "config", "user.email", "integration@example.com")
    (path / "pom.xml").write_text("<project><artifactId>demo</artifactId></project>")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "initial")
    if origin:
        _git(path, "remote", "add", "origin", origin)
    if upstream:
        _git(path, "remote", "add", "upstream", upstream)
    return path


def _settings(path, **updates):
    return Settings(_env_file=None, target_repo_path=str(path), **updates)


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        ("https://github.com/acme/petclinic.git", ("acme", "petclinic")),
        ("git@github.com:acme/petclinic.git", ("acme", "petclinic")),
        ("ssh://git@github.com/acme/petclinic.git", ("acme", "petclinic")),
        (
            "https://user:token@github.com/acme/petclinic.git?secret=hidden",
            ("acme", "petclinic"),
        ),
    ],
)
def test_github_remote_parsing_supports_https_ssh_and_redacts(remote, expected):
    assert parse_github_remote(remote) == expected


@pytest.mark.parametrize(
    "remote",
    [
        None,
        "https://github.example/acme/petclinic.git",
        "https://github.com.evil/acme/petclinic.git",
        "https://github.com/acme",
        "/local/path",
    ],
)
def test_github_remote_parser_rejects_non_github_or_incomplete_urls(remote):
    assert parse_github_remote(remote) is None


def test_discovery_does_not_infer_target_identity_from_parent_framework(tmp_path):
    framework = tmp_path / "framework"
    _repository(framework, origin="https://github.com/acme/capstone.git")
    nested_target = framework / "repos/spring-petclinic"
    nested_target.mkdir(parents=True)
    (nested_target / "pom.xml").write_text("<project/>")

    identities = discover_github_identities(_settings(nested_target))

    assert identities["target_identity"] is None
    assert identities["target_is_git_root"] is False
    if identities["framework_identity"]:
        assert (
            identities["framework_identity"].owner,
            identities["framework_identity"].name,
        ) != ("acme", "capstone")
    assert identities["target_local_commit_sha"] is None
    assert any("nested snapshot" in warning for warning in identities["warnings"])


def test_discovery_identifies_target_fork_and_upstream_separately(tmp_path):
    target = _repository(
        tmp_path / "petclinic",
        origin="git@github.com:pavi550/spring-petclinic.git",
        upstream="https://github.com/spring-projects/spring-petclinic.git",
    )

    identities = discover_github_identities(_settings(target))

    assert identities["target_identity"].owner == "pavi550"
    assert identities["target_identity"].role == "target"
    assert identities["target_fork"].role == "target_fork"
    assert identities["upstream_identity"].owner == "spring-projects"
    assert identities["upstream_identity"].role == "upstream"
    assert identities["target_branch"] == "feature/read-only"
    assert identities["target_local_commit_sha"]


def test_parent_framework_commit_does_not_rebuild_nested_target_inventory(
    tmp_path, monkeypatch
):
    framework = tmp_path / "capstone"
    _repository(framework, origin=None)
    target = framework / "repos/spring-petclinic"
    target.mkdir(parents=True)
    (target / "pom.xml").write_text("<project/>")
    (target / "src/main/java/example/PetClinic.java").parent.mkdir(parents=True)
    (target / "src/main/java/example/PetClinic.java").write_text("class PetClinic {}")
    _git(framework, "add", ".")
    _git(framework, "commit", "-qm", "add nested target")
    config = Settings(
        _env_file=None,
        target_repo_path=str(target),
        repository_knowledge_base_dir=str(tmp_path / "cache"),
    )
    initial = create_or_load_knowledge_base(config)
    initial_commit = initial["repository_metadata"]["current_commit_sha"]

    (framework / "framework-file.txt").write_text("framework-only change")
    _git(framework, "add", "framework-file.txt")
    _git(framework, "commit", "-qm", "change framework outside target")

    from coding_agent.knowledge import knowledge_base as knowledge_module

    def unexpected_source_scan(*_args, **_kwargs):
        raise AssertionError("Static source inventory should be reused.")

    monkeypatch.setattr(knowledge_module, "build_source_inventory", unexpected_source_scan)
    loaded = create_or_load_knowledge_base(config)

    assert loaded["metrics"]["cache_hit"]
    assert loaded["repository_metadata"]["current_commit_sha"] != initial_commit
    assert loaded["source_inventory"] == initial["source_inventory"]


@pytest.mark.parametrize(
    ("comparison", "expected"),
    [
        ({"status": "identical", "ahead_by": 0, "behind_by": 0}, "synchronized"),
        ({"status": "ahead", "ahead_by": 2, "behind_by": 0}, "local_ahead"),
        ({"status": "behind", "ahead_by": 0, "behind_by": 3}, "local_behind"),
        ({"status": "diverged", "ahead_by": 1, "behind_by": 2}, "diverged"),
        ({"status": "ahead", "ahead_by": "1", "behind_by": 0}, "unknown"),
        ({"status": "ahead"}, "unknown"),
        (None, "unknown"),
    ],
)
def test_sync_classification_requires_commit_ancestry_result(comparison, expected):
    assert classify_synchronization(comparison) == expected


def test_tool_arguments_validate_required_types_enums_and_unknown_fields():
    schema = {
        "type": "object",
        "required": ["state", "page"],
        "properties": {
            "state": {"type": "string", "enum": ["open", "closed"]},
            "page": {"type": "integer"},
        },
    }

    _validate_arguments(schema, {"state": "open", "page": 2})
    with pytest.raises(GitHubMCPError, match="invalid type"):
        _validate_arguments(schema, {"state": "open", "page": True})
    with pytest.raises(GitHubMCPError, match="allowed value"):
        _validate_arguments(schema, {"state": "all", "page": 2})
    with pytest.raises(GitHubMCPError, match="unsupported fields"):
        _validate_arguments(schema, {"state": "open", "page": 2, "token": "secret"})
    assert "create_branch" not in READ_ONLY_TOOLS
    assert "commit_file_change" not in READ_ONLY_TOOLS
    assert "create_pull_request" not in READ_ONLY_TOOLS


def test_github_mcp_client_discovers_only_read_only_tools_and_redacts_token(
    tmp_path, monkeypatch
):
    import mcp.client.session as session_module
    import mcp.client.stdio as stdio_module

    server_script = tmp_path / "server.py"
    server_script.write_text("")

    class FakeSession:
        def __init__(self, *_):
            self.calls = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def initialize(self):
            return None

        async def list_tools(self):
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="get_repository",
                        description="Repository metadata",
                        input_schema={
                            "type": "object",
                            "properties": {},
                            "required": [],
                        },
                    ),
                    SimpleNamespace(name="create_branch", input_schema={}),
                ]
            )

        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            return SimpleNamespace(
                content=[SimpleNamespace(text='{"credential":"secret-token"}')],
                isError=None,
            )

    @asynccontextmanager
    async def fake_stdio_client(*_, **__):
        yield object(), object()

    monkeypatch.setattr(session_module, "ClientSession", FakeSession)
    monkeypatch.setattr(stdio_module, "stdio_client", fake_stdio_client)
    client = GitHubMCPClient(
        "acme",
        "petclinic",
        token="secret-token",
        server_script=server_script,
    )

    async def exercise():
        async with client:
            assert client.available_tools == ["get_repository"]
            result = await client.call_read_only_tool("get_repository")
            assert result == {"credential": "[REDACTED]"}
            with pytest.raises(GitHubMCPError, match="Blocked non-read-only"):
                await client.call_read_only_tool("create_branch")
            with pytest.raises(GitHubMCPError, match="unavailable"):
                await client.call_read_only_tool("get_commit", {"ref": "abc"})

    asyncio.run(exercise())


def test_mcp_client_reports_missing_authentication_and_server_failure(tmp_path, monkeypatch):
    import mcp.client.stdio as stdio_module

    script = tmp_path / "server.py"
    script.write_text("")
    with pytest.raises(GitHubMCPError, match="GITHUB_TOKEN"):
        GitHubMCPClient("acme", "petclinic", token="", server_script=script)

    @asynccontextmanager
    async def unavailable_server(*_, **__):
        raise OSError("private startup detail")
        yield

    monkeypatch.setattr(stdio_module, "stdio_client", unavailable_server)
    client = GitHubMCPClient(
        "acme",
        "petclinic",
        token="secret-token",
        server_script=script,
    )
    with pytest.raises(GitHubMCPError, match="Could not connect") as error:
        asyncio.run(client.__aenter__())
    assert "private startup detail" not in str(error.value)


def test_mcp_client_handles_rate_limit_and_timeout(tmp_path):
    client = GitHubMCPClient("acme", "petclinic", token="secret-token", server_script=tmp_path)
    client.timeout = 0.01
    client._tools["list_branches"] = {
        "schema": {"type": "object", "properties": {}, "required": []}
    }

    class RateLimitedSession:
        async def call_tool(self, *_args, **_kwargs):
            return SimpleNamespace(
                content=[SimpleNamespace(text="GitHub API rate limit reached")],
                isError=True,
            )

    client._session = RateLimitedSession()
    with pytest.raises(GitHubMCPError, match="rate limit"):
        asyncio.run(client.call_read_only_tool("list_branches"))

    class TimedOutSession:
        async def call_tool(self, *_args, **_kwargs):
            await asyncio.sleep(1)

    client._session = TimedOutSession()
    with pytest.raises(GitHubMCPError, match="timed out"):
        asyncio.run(client.call_read_only_tool("list_branches"))


def test_target_context_retrieves_branches_commits_and_ancestry():
    identity = GitHubRepositoryIdentity(
        owner="acme",
        name="petclinic",
        url="https://github.com/acme/petclinic",
        role="target",
    )
    local_sha = "a" * 40
    remote_sha = "b" * 40
    context = GitHubContext(target_repository=identity)

    class FakeClient:
        @property
        def available_tools(self):
            return ["get_repository", "list_branches", "get_branch", "compare_commits"]

        async def call_read_only_tool(self, name, arguments=None):
            arguments = arguments or {}
            responses = {
                "get_repository": {
                    "owner": "acme",
                    "name": "petclinic",
                    "html_url": "https://github.com/acme/petclinic",
                    "default_branch": "main",
                    "parent": None,
                },
                "list_branches": [
                    {"name": "feature", "commit_sha": remote_sha, "protected": False}
                ],
                "get_branch": {
                    "name": "feature",
                    "commit": {"sha": remote_sha},
                },
                "compare_commits": {
                    "status": "ahead",
                    "ahead_by": 1,
                    "behind_by": 0,
                },
                "list_commits": [],
                "list_pull_requests": [],
                "list_issues": [],
                "get_repository_tree": {"tree": []},
            }
            return responses[name]

    identities = {
        "target_fork": None,
        "target_is_git_root": True,
        "target_local_commit_sha": local_sha,
        "target_branch": "feature",
        "target_discovery": {"working_tree_status": "modified"},
    }

    asyncio.run(
        _collect_target_context(
            FakeClient(),
            context,
            identity,
            identities,
            SimpleNamespace(target_repo_branch=""),
        )
    )

    assert context.target_repository.url == "https://github.com/acme/petclinic"
    assert context.local_branch == "feature"
    assert context.remote_branch == "feature"
    assert context.local_commit_sha == local_sha
    assert context.remote_commit_sha == remote_sha
    assert context.synchronization_status == "local_ahead"
    assert context.working_tree_status == "modified"


def test_target_context_rejects_repository_identity_mismatch():
    identity = GitHubRepositoryIdentity(
        owner="acme",
        name="petclinic",
        url="https://github.com/acme/petclinic",
        role="target",
    )
    context = GitHubContext(target_repository=identity)

    class MismatchedClient:
        @property
        def available_tools(self):
            return ["get_repository"]

        async def call_read_only_tool(self, *_args, **_kwargs):
            return {
                "owner": "other",
                "name": "repository",
                "html_url": "https://github.com/other/repository",
            }

    asyncio.run(
        _collect_target_context(
            MismatchedClient(),
            context,
            identity,
            {
                "target_fork": None,
                "target_is_git_root": False,
                "target_local_commit_sha": None,
                "target_branch": None,
                "target_discovery": {"working_tree_status": "unknown"},
            },
            SimpleNamespace(target_repo_branch=""),
        )
    )
    assert context.errors
    assert "did not match" in context.errors[0]
    assert context.available_branches == []


def test_target_context_rejects_invalid_mcp_repository_response():
    identity = GitHubRepositoryIdentity(
        owner="acme",
        name="petclinic",
        url="https://github.com/acme/petclinic",
        role="target",
    )
    context = GitHubContext(target_repository=identity)

    class InvalidClient:
        @property
        def available_tools(self):
            return ["get_repository"]

        async def call_read_only_tool(self, *_args, **_kwargs):
            return "not structured repository metadata"

    asyncio.run(
        _collect_target_context(
            InvalidClient(),
            context,
            identity,
            {
                "target_fork": None,
                "target_is_git_root": False,
                "target_local_commit_sha": None,
                "target_branch": None,
                "target_discovery": {"working_tree_status": "unknown"},
            },
            SimpleNamespace(target_repo_branch=""),
        )
    )
    assert context.errors
    assert "invalid repository metadata" in context.errors[0]


def test_github_context_sidecar_preserves_source_cache_and_checks_fingerprint(tmp_path):
    base_cache = tmp_path / "knowledge.json"
    original = {
        "cache_path": str(base_cache),
        "repository_metadata": {"working_tree_fingerprint": "fingerprint-1"},
        "source_inventory": {"files": ["unchanged"]},
    }
    original_bytes = json.dumps(original).encode()
    base_cache.write_bytes(original_bytes)
    context = GitHubContext(status="degraded", synchronization_status="remote_unavailable")

    sidecar = save_github_context(base_cache, "fingerprint-1", context)
    base_cache_after = json.loads(base_cache.read_text())
    enriched = load_knowledge_base_with_github_context(original)

    assert sidecar.is_file()
    assert base_cache.read_bytes() == original_bytes
    assert base_cache_after["source_inventory"] == {"files": ["unchanged"]}
    assert enriched["github_context"]["synchronization_status"] == "remote_unavailable"
    assert not list(tmp_path.glob("*.tmp"))
    stale = json.loads(sidecar.read_text())
    stale["knowledge_base_fingerprint"] = "old-fingerprint"
    sidecar.write_text(json.dumps(stale))
    assert "github_context" not in load_knowledge_base_with_github_context(original)


def test_local_only_target_keeps_local_kb_and_labels_framework_remote_separately(
    tmp_path, monkeypatch
):
    from coding_agent.integrations import github_mcp_client
    from coding_agent.knowledge import github_context as context_module

    framework_identity = GitHubRepositoryIdentity(
        owner="pavi550",
        name="Capstone",
        url="https://github.com/pavi550/Capstone",
        role="framework",
    )
    saved = {}
    local_sha = "a" * 40
    remote_sha = "b" * 40
    identities = {
        "target_discovery": {"working_tree_status": "clean"},
        "target_identity": None,
        "target_fork": None,
        "upstream_identity": None,
        "framework_identity": framework_identity,
        "framework_branch": "sdlcflow",
        "framework_commit_sha": local_sha,
        "target_is_git_root": False,
        "target_branch": None,
        "target_local_commit_sha": None,
        "warnings": ["Nested local target has no GitHub remote."],
    }

    class FakeClient:
        def __init__(self, owner, repository, **_kwargs):
            assert (owner, repository) == ("pavi550", "Capstone")
            self.metrics = {"tool_discovery_seconds": 0.01}
            self.available_tools = ["get_repository", "list_branches", "get_branch"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def call_read_only_tool(self, name, arguments=None):
            arguments = arguments or {}
            responses = {
                "get_repository": {
                    "owner": "pavi550",
                    "name": "Capstone",
                    "html_url": "https://github.com/pavi550/Capstone",
                    "default_branch": "main",
                    "parent": None,
                },
                "list_branches": [
                    {"name": "main", "commit_sha": remote_sha, "protected": True},
                    {"name": "sdlcflow", "commit_sha": local_sha, "protected": False},
                ],
                "get_branch": {
                    "name": arguments.get("branch"),
                    "commit": {
                        "sha": local_sha
                        if arguments.get("branch") == "sdlcflow"
                        else remote_sha
                    },
                },
                "list_commits": [],
            }
            return responses[name]

    def load_local(_config, context, _identities):
        context.knowledge_base_cache_status = "valid"
        context.knowledge_base_fingerprint = "knowledge-fingerprint"
        return {"cache_path": str(tmp_path / "knowledge.json")}

    monkeypatch.setattr(context_module, "discover_github_identities", lambda _config: identities)
    monkeypatch.setattr(context_module, "_load_knowledge_base", load_local)
    monkeypatch.setattr(context_module, "save_github_context", lambda *args: saved.update({"args": args}))
    monkeypatch.setattr(github_mcp_client, "GitHubMCPClient", FakeClient)
    config = Settings(_env_file=None, github_mcp_timeout_seconds=5)

    context = asyncio.run(context_module.refresh_github_context(config))

    assert context.status == "degraded"
    assert context.mcp_connection_status == "connected"
    assert context.target_repository is None
    assert context.synchronization_status == "remote_unavailable"
    assert context.local_branch is None
    assert context.local_commit_sha is None
    assert context.framework_repository.name == "Capstone"
    assert context.framework_remote_metadata["remote_branch"] == "sdlcflow"
    assert context.framework_remote_metadata["remote_commit_sha"] == local_sha
    assert context.knowledge_base_cache_status == "valid"
    assert context.knowledge_base_fingerprint == "knowledge-fingerprint"
    assert saved["args"][1] == "knowledge-fingerprint"
