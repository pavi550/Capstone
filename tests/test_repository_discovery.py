import subprocess

from coding_agent.config import Settings
from coding_agent.integrations.repository_discovery import discover_repository


def _git(path, *args):
    subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _create_repository(path, remote="https://github.com/acme/demo.git"):
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    (path / "pom.xml").write_text(
        "<project><artifactId>demo</artifactId>"
        "<dependency>org.springframework.boot</dependency></project>"
    )
    (path / "src/main/java/example/App.java").parent.mkdir(parents=True)
    (path / "src/main/java/example/App.java").write_text("class App {}")
    (path / "src/test/java/example/AppTest.java").parent.mkdir(parents=True)
    (path / "src/test/java/example/AppTest.java").write_text("class AppTest {}")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "initial")
    if remote:
        _git(path, "remote", "add", "origin", remote)
        _git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(path, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")


def _settings(path, **updates):
    return Settings(_env_file=None, target_repo_path=str(path), **updates)


def test_discovery_reports_identity_stack_and_scoped_working_tree(tmp_path):
    repository = tmp_path / "demo"
    _create_repository(repository)
    (repository / "src/main/java/example/App.java").write_text("class App { }")
    (repository / "new-file.py").write_text("print('untracked')")

    result = discover_repository(_settings(repository))

    assert result.status == "available"
    assert (result.repository_owner, result.repository_name) == ("acme", "demo")
    assert result.default_branch == "main"
    assert result.current_branch == "main"
    assert result.current_commit_sha
    assert result.working_tree_status == "mixed"
    assert result.modified_file_count == 1
    assert result.untracked_file_count == 1
    assert result.languages == ["Java", "Python"]
    assert result.frameworks == ["Spring Boot"]
    assert result.build_systems == ["Maven"]
    assert result.source_directories == ["src/main/java"]
    assert result.test_directories == ["src/test/java"]
    assert result.discovery_seconds >= 0


def test_invalid_path_is_reported_without_raising(tmp_path):
    result = discover_repository(_settings(tmp_path / "missing"))

    assert result.status == "invalid_path"
    assert result.working_tree_status == "unknown"
    assert result.warnings


def test_non_git_directory_reports_detected_project_and_git_warning(tmp_path):
    repository = tmp_path / "plain"
    repository.mkdir()
    (repository / "main.py").write_text("print('hello')")

    result = discover_repository(_settings(repository))

    assert result.status == "not_git_repository"
    assert result.project_supported
    assert result.languages == ["Python"]
    assert result.git_root is None


def test_unsupported_project_type_is_reported(tmp_path):
    repository = tmp_path / "unknown"
    repository.mkdir()
    _git(repository, "init", "-q", "-b", "main")

    result = discover_repository(_settings(repository))

    assert result.status == "unsupported_project_type"
    assert not result.project_supported
    assert any("No recognized" in warning for warning in result.warnings)


def test_detached_head_and_missing_origin_are_reported(tmp_path):
    repository = tmp_path / "detached"
    _create_repository(repository, remote=None)
    _git(repository, "checkout", "--detach", "-q", "HEAD")

    result = discover_repository(_settings(repository))

    assert result.status == "available"
    assert result.detached_head
    assert result.current_branch is None
    assert result.remote_origin is None
    assert any("origin" in warning for warning in result.warnings)


def test_configured_identity_conflict_keeps_origin_identity(tmp_path):
    repository = tmp_path / "conflict"
    _create_repository(repository)

    result = discover_repository(
        _settings(repository, target_repo_owner="someone-else", target_repo_name="expected")
    )

    assert result.status == "identity_mismatch"
    assert result.identity_conflict
    assert (result.repository_owner, result.repository_name) == ("acme", "demo")
    assert any("conflicts" in warning for warning in result.warnings)


def test_remote_credentials_are_removed_from_discovery_result(tmp_path):
    repository = tmp_path / "credentialed"
    _create_repository(
        repository,
        remote="https://user:secret@github.com/acme/demo.git?token=hidden",
    )

    result = discover_repository(_settings(repository))
    serialized = result.model_dump_json()

    assert result.remote_origin == "https://github.com/acme/demo.git"
    assert "secret" not in serialized
    assert "hidden" not in serialized


def test_repository_nested_in_parent_worktree_is_not_misidentified_as_root(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    _git(parent, "init", "-q", "-b", "main")
    nested = parent / "target"
    nested.mkdir()
    (nested / "app.py").write_text("print('hello')")

    result = discover_repository(_settings(nested))

    assert result.status == "git_root_mismatch"
    assert not result.git_root_matches_path
    assert result.git_root == str(parent.resolve())
    assert result.working_tree_status == "untracked"
    assert result.untracked_file_count == 1


def test_legacy_capstone_target_path_is_used_when_new_setting_is_blank(tmp_path):
    repository = tmp_path / "legacy"
    _create_repository(repository)
    config = Settings(
        _env_file=None,
        target_repo_path="",
        capstone_target_repo=str(repository),
    )

    result = discover_repository(config)

    assert result.local_path == str(repository.resolve())
    assert result.status == "available"
