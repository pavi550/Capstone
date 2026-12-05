import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from coding_agent.config import REPO_ROOT, settings
from coding_agent.schemas.repository import RepositoryDiscoveryResult

_EXCLUDED_DIRS = {
    ".git",
    ".gradle",
    ".idea",
    ".mypy_cache",
    ".nox",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "out",
    "target",
    "vendor",
    "venv",
}
_TEST_DIR_NAMES = {"test", "tests", "spec", "specs", "__tests__"}
_SOURCE_DIR_NAMES = {"app", "apps", "cmd", "internal", "lib", "libs", "source", "sources", "src"}
_SOURCE_LANGUAGE_DIR_NAMES = {"java", "kotlin", "scala", "groovy"}
_MAX_DEPTH = 12
_MAX_FILES = 50_000
_MAX_CONFIG_BYTES = 1_000_000

_LANGUAGES_BY_SUFFIX = {
    ".c": "C",
    ".cc": "C++",
    ".cpp": "C++",
    ".cs": "C#",
    ".css": "CSS",
    ".go": "Go",
    ".h": "C",
    ".hpp": "C++",
    ".html": "HTML",
    ".java": "Java",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".kt": "Kotlin",
    ".php": "PHP",
    ".py": "Python",
    ".rb": "Ruby",
    ".rs": "Rust",
    ".scala": "Scala",
    ".sql": "SQL",
    ".swift": "Swift",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
}
_BUILD_CONFIG_NAMES = {
    "build.gradle",
    "build.gradle.kts",
    "cargo.toml",
    "cmakelists.txt",
    "composer.json",
    "gemfile",
    "go.mod",
    "makefile",
    "package.json",
    "pipfile",
    "pom.xml",
    "pyproject.toml",
    "requirements.txt",
    "settings.gradle",
    "settings.gradle.kts",
}
_BUILD_CONFIG_SUFFIXES = {".csproj", ".sln"}


def _git_output(repo_path: Path, *args: str, timeout: float = 5.0) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.rstrip("\n")


def _sanitize_remote_url(remote_url: str | None) -> str | None:
    if not remote_url:
        return None

    scp_remote = re.fullmatch(r"(?:[^@/:]+@)?([^:/]+):(.+)", remote_url)
    if scp_remote and "://" not in remote_url and not remote_url.startswith(("/", "./", "../")):
        return f"ssh://{scp_remote.group(1)}/{scp_remote.group(2)}"

    try:
        parsed = urlsplit(remote_url)
        if not parsed.scheme:
            return None
        hostname = parsed.hostname
        if hostname is None:
            return None
        netloc = hostname
        if parsed.port is not None:
            netloc = f"{netloc}:{parsed.port}"
        return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
    except ValueError:
        return None


def _remote_identity(remote_url: str | None) -> tuple[str | None, str | None]:
    if not remote_url:
        return None, None
    try:
        path_parts = [part for part in urlsplit(remote_url).path.strip("/").split("/") if part]
    except ValueError:
        return None, None
    if len(path_parts) < 2:
        return None, None
    name = path_parts[-1]
    if name.lower().endswith(".git"):
        name = name[:-4]
    owner = "/".join(path_parts[:-1])
    return (owner or None), (name or None)


def _matches_configured_identity(
    derived_owner: str | None,
    derived_name: str | None,
    configured_owner: str,
    configured_name: str,
) -> bool:
    return not (
        configured_owner
        and (derived_owner is None or configured_owner.casefold() != derived_owner.casefold())
        or configured_name
        and (derived_name is None or configured_name.casefold() != derived_name.casefold())
    )


def _inventory_project(
    path: Path,
) -> tuple[dict[str, set[str]], list[str], list[str], list[str], bool, list[str]]:
    languages: set[str] = set()
    build_files: set[str] = set()
    source_dirs: set[str] = set()
    test_dirs: set[str] = set()
    config_contents: list[tuple[str, str]] = []
    warnings: list[str] = []
    file_count = 0
    truncated = False

    def report_walk_error(error: OSError) -> None:
        location = Path(error.filename).name if error.filename else "unknown directory"
        warnings.append(f"Could not inspect repository directory: {location}.")

    for current, dirs, filenames in os.walk(
        path,
        topdown=True,
        onerror=report_walk_error,
        followlinks=False,
    ):
        current_path = Path(current)
        relative_dir = current_path.relative_to(path)
        depth = len(relative_dir.parts)
        dirs[:] = sorted(
            name
            for name in dirs
            if name.casefold() not in _EXCLUDED_DIRS
            and not (current_path / name).is_symlink()
        )
        if depth >= _MAX_DEPTH:
            dirs.clear()

        for filename in sorted(filenames):
            file_count += 1
            if file_count > _MAX_FILES:
                truncated = True
                break

            file_path = current_path / filename
            if file_path.is_symlink() or not file_path.is_file():
                continue
            relative_file = file_path.relative_to(path)
            relative_text = relative_file.as_posix()
            parts = relative_file.parts
            folded_parts = [part.casefold() for part in parts]
            suffix = file_path.suffix.casefold()
            language = _LANGUAGES_BY_SUFFIX.get(suffix)
            if language:
                languages.add(language)
                test_index = next(
                    (i for i, part in enumerate(folded_parts[:-1]) if part in _TEST_DIR_NAMES),
                    None,
                )
                if test_index is not None:
                    test_root = list(parts[: test_index + 1])
                    if (
                        test_index + 1 < len(parts)
                        and folded_parts[test_index + 1] in _SOURCE_LANGUAGE_DIR_NAMES
                    ):
                        test_root = list(parts[: test_index + 2])
                    test_dirs.add(Path(*test_root).as_posix())
                else:
                    src_index = next(
                        (i for i, part in enumerate(folded_parts[:-1]) if part == "src"),
                        None,
                    )
                    if src_index is not None:
                        source_root = list(parts[: src_index + 1])
                        if (
                            src_index + 2 < len(parts)
                            and folded_parts[src_index + 1] == "main"
                        ):
                            if folded_parts[src_index + 2] in {"resource", "resources"}:
                                continue
                            if folded_parts[src_index + 2] in _SOURCE_LANGUAGE_DIR_NAMES:
                                source_root = list(parts[: src_index + 3])
                        source_dirs.add(Path(*source_root).as_posix())
                    else:
                        source_root = next(
                            (
                                Path(*parts[: i + 1]).as_posix()
                                for i, part in enumerate(folded_parts[:-1])
                                if part in _SOURCE_DIR_NAMES
                            ),
                            None,
                        )
                        if source_root:
                            source_dirs.add(source_root)

            folded_filename = filename.casefold()
            if (
                folded_filename in _BUILD_CONFIG_NAMES
                or file_path.suffix.casefold() in _BUILD_CONFIG_SUFFIXES
            ):
                build_files.add(relative_text)
                try:
                    if file_path.stat().st_size > _MAX_CONFIG_BYTES:
                        warnings.append(
                            f"Skipped oversized build configuration during framework detection: {relative_text}."
                        )
                    else:
                        config_contents.append((relative_text, file_path.read_text(errors="ignore")))
                except OSError:
                    warnings.append(f"Could not read build configuration file: {relative_text}.")
        if truncated:
            break

    content_by_path = {path.casefold(): content.casefold() for path, content in config_contents}
    build_systems: set[str] = set()
    frameworks: set[str] = set()
    for relative_path in build_files:
        filename = Path(relative_path).name.casefold()
        if filename == "pom.xml":
            build_systems.add("Maven")
        elif filename.startswith(("build.gradle", "settings.gradle")):
            build_systems.add("Gradle")
        elif filename == "package.json":
            build_systems.add("Node.js")
        elif filename in {"pyproject.toml", "requirements.txt", "pipfile"}:
            build_systems.add("Python")
        elif filename == "go.mod":
            build_systems.add("Go")
        elif filename == "cargo.toml":
            build_systems.add("Cargo")
        elif filename.endswith((".csproj", ".sln")):
            build_systems.add(".NET")
        elif filename == "gemfile":
            build_systems.add("Bundler")
        elif filename == "composer.json":
            build_systems.add("Composer")
        elif filename in {"makefile", "cmakelists.txt"}:
            build_systems.add("Make/CMake")

    all_config_text = "\n".join(content_by_path.values())
    if "spring-boot" in all_config_text or "org.springframework.boot" in all_config_text:
        frameworks.add("Spring Boot")
    elif "spring-framework" in all_config_text or "org.springframework:spring-" in all_config_text:
        frameworks.add("Spring Framework")
    for dependency, framework in (
        ("django", "Django"),
        ("flask", "Flask"),
        ("fastapi", "FastAPI"),
        ("react", "React"),
        ("next", "Next.js"),
        ("vue", "Vue.js"),
        ("@angular/core", "Angular"),
        ("express", "Express"),
        ("@nestjs/core", "NestJS"),
        ("microsoft.aspnetcore", "ASP.NET Core"),
        ("github.com/gin-gonic/gin", "Gin"),
        ("github.com/labstack/echo", "Echo"),
        ("actix-web", "Actix Web"),
        ("axum", "Axum"),
        ("rails", "Ruby on Rails"),
        ("laravel/framework", "Laravel"),
    ):
        if dependency in all_config_text:
            frameworks.add(framework)

    return (
        {
            "languages": languages,
            "build_systems": build_systems,
            "frameworks": frameworks,
        },
        sorted(build_files),
        sorted(source_dirs),
        sorted(test_dirs),
        truncated,
        warnings,
    )


def _working_tree_counts(repo_path: Path, target_path: Path) -> tuple[str, int, int] | None:
    args = ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
    if repo_path != target_path:
        args.extend(["--", os.path.relpath(target_path, repo_path)])
    output = _git_output(repo_path, *args, timeout=10.0)
    if output is None:
        return None

    modified = 0
    untracked = 0
    entries = output.split("\0")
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


def discover_repository(config=settings) -> RepositoryDiscoveryResult:
    started = time.perf_counter()
    configured_path = (
        config.target_repo_path.strip()
        or config.capstone_target_repo.strip()
        or "repos/spring-petclinic"
    )
    configured_owner = config.target_repo_owner.strip()
    configured_name = config.target_repo_name.strip()
    raw_path = Path(configured_path).expanduser()
    if not raw_path.is_absolute():
        raw_path = REPO_ROOT / raw_path

    def finish(result: RepositoryDiscoveryResult) -> RepositoryDiscoveryResult:
        result.discovery_seconds = round(time.perf_counter() - started, 6)
        return result

    try:
        if raw_path.is_symlink():
            raise ValueError
        path = raw_path.resolve(strict=True)
        if not path.is_dir():
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        return finish(
            RepositoryDiscoveryResult(
                status="invalid_path",
                repository_name=raw_path.name or configured_name or "unknown",
                repository_owner=configured_owner or None,
                identity_source="configuration_unverified" if configured_owner or configured_name else "local_path",
                local_path=str(raw_path),
                warnings=["Target repository path is missing, invalid, or is not a directory."],
            )
        )

    warnings: list[str] = []
    inventory, build_files, source_dirs, test_dirs, truncated, scan_warnings = _inventory_project(path)
    warnings = scan_warnings
    if truncated:
        warnings.append(f"Repository scan stopped after {_MAX_FILES} files.")
    project_supported = bool(inventory["languages"] or inventory["build_systems"])
    if not project_supported:
        warnings.append("No recognized source languages or build configuration were found.")

    git_root_text = _git_output(path, "rev-parse", "--show-toplevel")
    git_root = Path(git_root_text).resolve() if git_root_text else None
    git_root_matches_path = git_root == path if git_root else False
    if git_root and not git_root_matches_path:
        warnings.append("Configured path is inside another Git worktree, not its repository root.")
    if not git_root:
        warnings.append("Git worktree root is unavailable; target may not be inside a Git working tree.")

    remote_origin = None
    current_branch = None
    current_commit = None
    default_branch = None
    detached_head = False
    tree_status = "unknown"
    modified_count = None
    untracked_count = None
    derived_owner = None
    derived_name = None

    if git_root:
        remote_origin = _sanitize_remote_url(_git_output(git_root, "config", "--get", "remote.origin.url"))
        if remote_origin is None:
            warnings.append("Git remote origin is not configured or could not be read.")
        else:
            derived_owner, derived_name = _remote_identity(remote_origin)
            if derived_name is None:
                warnings.append("Repository owner and name could not be derived from the origin URL.")

        branch_value = _git_output(git_root, "rev-parse", "--abbrev-ref", "HEAD")
        if branch_value == "HEAD":
            detached_head = True
            warnings.append("Git worktree is in detached HEAD state.")
        elif branch_value:
            current_branch = branch_value
        else:
            warnings.append("Current Git branch could not be determined.")
        current_commit = _git_output(git_root, "rev-parse", "HEAD")
        if current_commit is None:
            warnings.append("Current Git commit could not be determined.")

        default_ref = _git_output(
            git_root,
            "symbolic-ref",
            "--quiet",
            "--short",
            "refs/remotes/origin/HEAD",
        )
        if default_ref:
            default_branch = default_ref.removeprefix("origin/")
        elif remote_origin:
            warnings.append("Default branch is unavailable in local Git references.")

        tree_counts = _working_tree_counts(git_root, path)
        if tree_counts:
            tree_status, modified_count, untracked_count = tree_counts
        else:
            warnings.append("Git working-tree status could not be determined.")

    identity_conflict = False
    if derived_name:
        identity_conflict = not _matches_configured_identity(
            derived_owner, derived_name, configured_owner, configured_name
        )
        repository_owner = derived_owner
        repository_name = derived_name
        identity_source = "origin"
        if identity_conflict:
            warnings.append("Configured repository identity conflicts with the Git origin; origin identity is reported.")
    elif configured_owner or configured_name:
        repository_owner = configured_owner or None
        repository_name = configured_name or path.name
        identity_source = "configuration_unverified"
        warnings.append("Configured repository identity could not be verified against a Git origin.")
    else:
        repository_owner = None
        repository_name = path.name
        identity_source = "local_path"

    if identity_conflict:
        status = "identity_mismatch"
    elif git_root and not git_root_matches_path:
        status = "git_root_mismatch"
    elif not git_root:
        status = "not_git_repository"
    elif not project_supported:
        status = "unsupported_project_type"
    else:
        status = "available"

    return finish(
        RepositoryDiscoveryResult(
            status=status,
            repository_name=repository_name,
            repository_owner=repository_owner,
            identity_source=identity_source,
            identity_conflict=identity_conflict,
            project_supported=project_supported,
            local_path=str(path),
            git_root=str(git_root) if git_root else None,
            git_root_matches_path=git_root_matches_path,
            remote_origin=remote_origin,
            current_branch=current_branch,
            detached_head=detached_head,
            current_commit_sha=current_commit,
            default_branch=default_branch,
            working_tree_status=tree_status,
            modified_file_count=modified_count,
            untracked_file_count=untracked_count,
            languages=sorted(inventory["languages"]),
            frameworks=sorted(inventory["frameworks"]),
            build_systems=sorted(inventory["build_systems"]),
            build_configuration_files=build_files,
            source_directories=source_dirs,
            test_directories=test_dirs,
            discovery_seconds=0.0,
            warnings=warnings,
        )
    )


if __name__ == "__main__":
    print(json.dumps(discover_repository().model_dump(), indent=2))
