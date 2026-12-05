import hashlib
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

SCANNER_VERSION = "1.0"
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
_SENSITIVE_SUFFIXES = {".crt", ".jks", ".key", ".keystore", ".p12", ".pem", ".pfx"}
_TEXT_SUFFIXES = {
    ".bat",
    ".c",
    ".cc",
    ".conf",
    ".cpp",
    ".cs",
    ".css",
    ".go",
    ".gradle",
    ".html",
    ".h",
    ".hpp",
    ".java",
    ".js",
    ".json",
    ".jsx",
    ".kt",
    ".kts",
    ".md",
    ".php",
    ".properties",
    ".py",
    ".rb",
    ".rs",
    ".scala",
    ".scss",
    ".sh",
    ".sql",
    ".swift",
    ".toml",
    ".ts",
    ".tsx",
    ".txt",
    ".xml",
    ".yaml",
    ".yml",
}
_ALWAYS_INCLUDE_NAMES = {
    ".editorconfig",
    ".gitignore",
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
_JAVA_TYPE_PATTERN = re.compile(
    r"(?P<annotations>(?:^[ \t]*@[A-Za-z_$][\w.$]*(?:\([^\n]*\))?[ \t]*\r?\n)*)"
    r"^[ \t]*(?:(?:public|protected|private|abstract|static|final|sealed|non-sealed)\s+)*"
    r"(?P<kind>class|interface|enum|record)\s+(?P<name>[A-Za-z_$][\w$]*)",
    re.MULTILINE,
)
_JAVA_METHOD_PATTERN = re.compile(
    r"(?P<annotations>(?:^[ \t]*@[A-Za-z_$][\w.$]*(?:\([^\n]*\))?[ \t]*\r?\n)*)"
    r"^[ \t]*(?P<modifiers>(?:(?:public|protected|private|static|final|abstract|synchronized|"
    r"native|default|strictfp)\s+)*)"
    r"(?P<return_type>[\w.$<>?,\[\] \t]+?)\s+"
    r"(?P<name>[A-Za-z_$][\w$]*)\s*\((?P<parameters>[^{};]*?)\)\s*"
    r"(?:throws\s+[^{;]+)?(?P<terminator>\{|;)",
    re.MULTILINE,
)
_JAVA_IMPORT_PATTERN = re.compile(r"^\s*import\s+(static\s+)?([\w.*]+)\s*;", re.MULTILINE)
_JAVA_PACKAGE_PATTERN = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.MULTILINE)
_JAVA_ANNOTATION_PATTERN = re.compile(r"@([A-Za-z_$][\w.$]*)")
_GRADLE_DEPENDENCY_PATTERN = re.compile(
    r"""^\s*(api|implementation|compileOnly|runtimeOnly|testImplementation|testRuntimeOnly)\s+
        ['"]([^'"]+)['"]""",
    re.MULTILINE | re.VERBOSE,
)
_GRADLE_MODULE_PATTERN = re.compile(r"""^\s*include\s+(.+)$""", re.MULTILINE)
_GRADLE_PLUGIN_PATTERN = re.compile(r"""id\s+['"]([^'"]+)['"](?:\s+version\s+['"]([^'"]+)['"])?""")
_GRADLE_JAVA_VERSION_PATTERN = re.compile(
    r"languageVersion\s*=\s*JavaLanguageVersion\.of\((\d+)\)"
)
_TEST_PATH_PARTS = {"test", "tests"}


@dataclass(frozen=True)
class IndexedFile:
    relative_path: str
    absolute_path: Path
    size_bytes: int
    modified_ns: int
    language: str | None
    category: str
    indexable: bool


@dataclass
class RepositorySnapshot:
    repository_path: Path
    git_root: Path | None
    files: list[IndexedFile]
    fingerprint: str
    warnings: list[str]
    truncated: bool
    duration_seconds: float


def _is_sensitive(path: Path) -> bool:
    name = path.name.casefold()
    components = {component.casefold() for component in path.parts}
    return (
        any(part in {"credentials", "secrets"} for part in components)
        or name.startswith(".env")
        or "credential" in name
        or "secret" in name
        or name in {"id_rsa", "id_ed25519"}
        or path.suffix.casefold() in _SENSITIVE_SUFFIXES
    )


def _is_indexable(path: Path) -> bool:
    return not _is_sensitive(path) and (
        path.suffix.casefold() in _TEXT_SUFFIXES or path.name.casefold() in _ALWAYS_INCLUDE_NAMES
    )


def _git_ignored_paths(git_root: Path | None, paths: list[str]) -> tuple[set[str], str | None]:
    if git_root is None or not paths:
        return set(), None
    try:
        result = subprocess.run(
            ["git", "-C", str(git_root), "check-ignore", "--no-index", "-z", "--stdin"],
            input="\0".join(paths) + "\0",
            check=False,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return set(), "Git ignore rules could not be evaluated; built-in exclusions were used."
    if result.returncode not in {0, 1}:
        return set(), "Git ignore rules could not be evaluated; built-in exclusions were used."
    return {entry.rstrip("/") for entry in result.stdout.split("\0") if entry}, None


def _relative_to_git_root(path: Path, repository_path: Path, git_root: Path | None) -> str:
    if git_root is None:
        return path.relative_to(repository_path).as_posix()
    return path.relative_to(git_root).as_posix()


def _category(path: Path, relative_path: str) -> str:
    parts = {part.casefold() for part in Path(relative_path).parts}
    name = path.name.casefold()
    suffix = path.suffix.casefold()
    if any(part in _TEST_PATH_PARTS for part in parts) and suffix in {
        ".java",
        ".js",
        ".jsx",
        ".kt",
        ".py",
        ".ts",
        ".tsx",
    }:
        return "test_source"
    if suffix in {
        ".c",
        ".cc",
        ".cpp",
        ".cs",
        ".go",
        ".h",
        ".hpp",
        ".java",
        ".js",
        ".jsx",
        ".kt",
        ".php",
        ".py",
        ".rb",
        ".rs",
        ".scala",
        ".swift",
        ".ts",
        ".tsx",
    }:
        return "source"
    if suffix in {".html", ".css", ".scss"}:
        return "template" if "templates" in parts else "frontend_asset"
    if suffix == ".sql":
        return "database_script"
    if name.startswith(("readme", "contributing")) or name in {"agents.md", "help.md"}:
        return "repository_guidance"
    if name in _ALWAYS_INCLUDE_NAMES or name.startswith("application.") or suffix in {
        ".gradle",
        ".kts",
        ".properties",
        ".toml",
        ".xml",
        ".yaml",
        ".yml",
    }:
        return "configuration"
    return "documentation"


def _is_repository_guidance(path: Path, relative_path: str) -> bool:
    name = path.name.casefold()
    return (
        name.startswith(("readme", "contributing"))
        or name
        in {
            "agents.md",
            "help.md",
            "skill.md",
            "code_of_conduct.md",
            "copilot-instructions.md",
        }
        or "instruction" in name
        or path.name.casefold() == ".editorconfig"
        or "checkstyle" in relative_path.casefold()
        or "skills/" in relative_path.casefold()
    )


def _repository_guidance_kind(path: Path, relative_path: str) -> str:
    name = path.name.casefold()
    if name.startswith("readme"):
        return "readme"
    if name == ".editorconfig" or "checkstyle" in relative_path.casefold():
        return "coding_conventions"
    if (
        name.startswith("contributing")
        or name
        in {
            "agents.md",
            "help.md",
            "skill.md",
            "copilot-instructions.md",
        }
        or "instruction" in name
        or "skills/" in relative_path.casefold()
    ):
        return "contributor_or_agent_instructions"
    return "repository_documentation"


def _language_for(path: Path) -> str | None:
    return {
        ".c": "C",
        ".cc": "C++",
        ".css": "CSS",
        ".cpp": "C++",
        ".cs": "C#",
        ".go": "Go",
        ".h": "C",
        ".html": "HTML",
        ".hpp": "C++",
        ".java": "Java",
        ".js": "JavaScript",
        ".json": "JSON",
        ".jsx": "JavaScript",
        ".kt": "Kotlin",
        ".md": "Markdown",
        ".php": "PHP",
        ".properties": "Properties",
        ".py": "Python",
        ".rb": "Ruby",
        ".rs": "Rust",
        ".scala": "Scala",
        ".scss": "SCSS",
        ".sql": "SQL",
        ".swift": "Swift",
        ".ts": "TypeScript",
        ".tsx": "TypeScript",
        ".xml": "XML",
        ".yaml": "YAML",
        ".yml": "YAML",
    }.get(path.suffix.casefold())


def create_repository_snapshot(
    repository_path: str | Path,
    git_root: str | Path | None = None,
    *,
    max_files: int = 20_000,
    max_depth: int = 16,
    max_file_bytes: int = 1_000_000,
) -> RepositorySnapshot:
    if min(max_files, max_depth, max_file_bytes) < 1:
        raise ValueError("Repository scan limits must be positive integers.")
    started = time.perf_counter()
    root = Path(repository_path).resolve(strict=True)
    resolved_git_root = Path(git_root).resolve(strict=True) if git_root else None
    files: list[IndexedFile] = []
    warnings: list[str] = []
    seen_warnings: set[str] = set()
    truncated = False

    def warn_once(message: str) -> None:
        if message not in seen_warnings:
            warnings.append(message)
            seen_warnings.add(message)

    for current, directories, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        depth = len(current_path.relative_to(root).parts)
        candidate_dirs = [
            current_path / name
            for name in sorted(directories)
            if name.casefold() not in _EXCLUDED_DIRS and not (current_path / name).is_symlink()
        ]
        if depth >= max_depth and candidate_dirs:
            truncated = True
            candidate_dirs = []

        dir_paths = [
            _relative_to_git_root(directory, root, resolved_git_root)
            for directory in candidate_dirs
        ]
        ignored_dirs, ignore_warning = _git_ignored_paths(resolved_git_root, dir_paths)
        if ignore_warning:
            warn_once(ignore_warning)
        directories[:] = [
            directory.name
            for directory, relative in zip(candidate_dirs, dir_paths, strict=True)
            if relative.rstrip("/") not in ignored_dirs
        ]

        candidates = [
            current_path / filename
            for filename in sorted(filenames)
            if not (current_path / filename).is_symlink()
            and not _is_sensitive(current_path / filename)
            and (current_path / filename).is_file()
        ]
        file_paths = [
            _relative_to_git_root(file_path, root, resolved_git_root) for file_path in candidates
        ]
        ignored_files, ignore_warning = _git_ignored_paths(resolved_git_root, file_paths)
        if ignore_warning:
            warn_once(ignore_warning)

        for file_path, git_relative in zip(candidates, file_paths, strict=True):
            if git_relative.rstrip("/") in ignored_files:
                continue
            try:
                stat = file_path.stat()
            except OSError:
                warn_once(f"Could not inspect file metadata: {file_path.relative_to(root).as_posix()}.")
                continue
            relative_path = file_path.relative_to(root).as_posix()
            files.append(
                IndexedFile(
                    relative_path=relative_path,
                    absolute_path=file_path,
                    size_bytes=stat.st_size,
                    modified_ns=stat.st_mtime_ns,
                    language=_language_for(file_path),
                    category=_category(file_path, relative_path),
                    indexable=_is_indexable(file_path),
                )
            )
            if len(files) >= max_files:
                truncated = True
                break
        if truncated and len(files) >= max_files:
            break

    if resolved_git_root is None and (root / ".gitignore").is_file():
        warn_once("Git ignore rules were unavailable; built-in exclusions were used.")

    digest = hashlib.sha256()
    for item in sorted(files, key=lambda entry: entry.relative_path):
        digest.update(item.relative_path.encode("utf-8", errors="replace"))
        digest.update(b"\0")
        digest.update(str(item.size_bytes).encode())
        digest.update(b":")
        if item.size_bytes <= max_file_bytes:
            try:
                content_hash = hashlib.sha256(item.absolute_path.read_bytes()).digest()
            except OSError:
                content_hash = f"{item.modified_ns}".encode()
                warn_once(f"Could not fingerprint file contents: {item.relative_path}.")
            digest.update(content_hash)
        else:
            digest.update(f"{item.modified_ns}:oversized".encode())
        digest.update(b"\0")

    if truncated:
        warn_once("Repository scan reached a configured file or directory limit.")
    return RepositorySnapshot(
        repository_path=root,
        git_root=resolved_git_root,
        files=files,
        fingerprint=digest.hexdigest(),
        warnings=warnings,
        truncated=truncated,
        duration_seconds=round(time.perf_counter() - started, 6),
    )


def _line_number(content: str, offset: int) -> int:
    return content.count("\n", 0, offset) + 1


def _annotations(text: str) -> list[str]:
    return sorted(
        {match.group(1).rsplit(".", 1)[-1] for match in _JAVA_ANNOTATION_PATTERN.finditer(text)}
    )


def analyze_java_source(content: str, relative_path: str) -> dict:
    package_match = _JAVA_PACKAGE_PATTERN.search(content)
    package = package_match.group(1) if package_match else ""
    imports = [
        {"name": match.group(2), "static": bool(match.group(1))}
        for match in _JAVA_IMPORT_PATTERN.finditer(content)
    ]
    type_matches = list(_JAVA_TYPE_PATTERN.finditer(content))
    types = [
        {
            "name": match.group("name"),
            "kind": match.group("kind"),
            "fully_qualified_name": ".".join(part for part in (package, match.group("name")) if part),
            "annotations": _annotations(match.group("annotations")),
            "evidence": {
                "path": relative_path,
                "line_start": _line_number(content, match.start()),
                "line_end": _line_number(content, match.end()),
            },
            "methods": [],
        }
        for match in type_matches
    ]
    methods = []
    for match in _JAVA_METHOD_PATTERN.finditer(content):
        return_type = match.group("return_type").strip()
        if return_type in {"return", "throw", "new", "if", "for", "while", "switch", "catch"}:
            continue
        method = {
            "name": match.group("name"),
            "return_type": return_type,
            "signature": " ".join(match.group(0).strip().split()).rstrip("{;").strip(),
            "annotations": _annotations(match.group("annotations")),
            "body_present": match.group("terminator") == "{",
            "evidence": {
                "path": relative_path,
                "line_start": _line_number(content, match.start()),
                "line_end": _line_number(content, match.end()),
            },
        }
        methods.append(method)
        preceding_types = [
            type_match
            for type_match in zip(type_matches, types, strict=True)
            if type_match[0].start() <= match.start()
        ]
        if preceding_types:
            preceding_types[-1][1]["methods"].append(method)

    component_types = []
    for type_info in types:
        annotations = set(type_info["annotations"])
        name = type_info["name"]
        if annotations & {"Controller", "RestController"}:
            role = "controller"
        elif "Service" in annotations:
            role = "service"
        elif "Repository" in annotations or name.endswith("Repository"):
            role = "repository"
        elif "Entity" in annotations:
            role = "domain_model"
        elif "Configuration" in annotations:
            role = "configuration"
        elif "SpringBootApplication" in annotations:
            role = "application_entry_point"
        else:
            continue
        component_types.append(
            {
                "name": name,
                "fully_qualified_name": type_info["fully_qualified_name"],
                "role": role,
                "annotations": type_info["annotations"],
                "evidence": type_info["evidence"],
                "classification_basis": "Java annotation or repository naming heuristic",
            }
        )

    declarations = [type_info["name"] for type_info in types]
    summary = (
        f"Java package {package or '(default package)'}; declares "
        f"{', '.join(declarations) if declarations else 'no recognized types'}."
    )
    return {
        "package": package or None,
        "imports": imports,
        "types": types,
        "methods": methods,
        "components": component_types,
        "summary": summary,
        "analysis_method": "lightweight_regex_heuristic",
    }


def _read_text(path: Path, relative_path: str, warnings: list[str], max_file_bytes: int) -> str | None:
    try:
        if path.stat().st_size > max_file_bytes:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        warnings.append(f"Could not read indexed file: {relative_path}.")
        return None


def _build_dependencies(
    snapshot: RepositorySnapshot, warnings: list[str], max_file_bytes: int
) -> list[dict]:
    dependencies: dict[tuple[str, str, str], dict] = {}
    namespace = {"m": "http://maven.apache.org/POM/4.0.0"}
    for item in snapshot.files:
        name = item.absolute_path.name.casefold()
        text = _read_text(item.absolute_path, item.relative_path, warnings, max_file_bytes)
        if text is None:
            continue
        if name == "pom.xml":
            try:
                root = ET.fromstring(text)
            except ET.ParseError:
                warnings.append(f"Could not parse Maven dependency metadata: {item.relative_path}.")
                continue
            for dependency in root.findall("./m:dependencies/m:dependency", namespace):
                group = dependency.findtext("m:groupId", default="", namespaces=namespace)
                artifact = dependency.findtext("m:artifactId", default="", namespaces=namespace)
                version = dependency.findtext("m:version", default="", namespaces=namespace)
                scope = dependency.findtext("m:scope", default="compile", namespaces=namespace)
                if group and artifact:
                    dependencies[(group, artifact, scope)] = {
                        "group": group,
                        "artifact": artifact,
                        "version": version or None,
                        "scope": scope,
                        "source": item.relative_path,
                    }
        elif name.startswith("build.gradle"):
            for scope, coordinate in _GRADLE_DEPENDENCY_PATTERN.findall(text):
                pieces = coordinate.split(":")
                if len(pieces) >= 2:
                    group, artifact = pieces[:2]
                    version = pieces[2] if len(pieces) > 2 else None
                    dependencies[(group, artifact, scope)] = {
                        "group": group,
                        "artifact": artifact,
                        "version": version,
                        "scope": scope,
                        "source": item.relative_path,
                    }
    return sorted(dependencies.values(), key=lambda item: (item["group"], item["artifact"], item["scope"]))


def _configuration_keys(
    snapshot: RepositorySnapshot, warnings: list[str], max_file_bytes: int
) -> list[dict]:
    keys: list[dict] = []
    property_key = re.compile(r"^\s*([A-Za-z0-9._-]+)\s*=", re.MULTILINE)
    for item in snapshot.files:
        if item.absolute_path.suffix.casefold() != ".properties":
            continue
        text = _read_text(item.absolute_path, item.relative_path, warnings, max_file_bytes)
        if text is None:
            continue
        for match in property_key.finditer(text):
            key = match.group(1)
            if re.search(r"password|secret|token|credential|api[-_.]?key", key, re.IGNORECASE):
                continue
            keys.append(
                {
                    "key": key,
                    "evidence": {
                        "path": item.relative_path,
                        "line_start": _line_number(text, match.start()),
                        "line_end": _line_number(text, match.end()),
                    },
                }
            )
    return sorted(keys, key=lambda item: (item["evidence"]["path"], item["key"]))


def _build_modules(snapshot: RepositorySnapshot, warnings: list[str], max_file_bytes: int) -> list[dict]:
    modules: dict[str, dict] = {}
    namespace = {"m": "http://maven.apache.org/POM/4.0.0"}
    for item in snapshot.files:
        name = item.absolute_path.name.casefold()
        if name not in {"pom.xml", "settings.gradle", "settings.gradle.kts"}:
            continue
        text = _read_text(item.absolute_path, item.relative_path, warnings, max_file_bytes)
        if text is None:
            continue
        if name == "pom.xml":
            try:
                root = ET.fromstring(text)
            except ET.ParseError:
                warnings.append(f"Could not parse Maven module metadata: {item.relative_path}.")
                continue
            for module in root.findall("./m:modules/m:module", namespace):
                if module.text:
                    module_path = module.text.strip()
                    modules[module_path] = {
                        "name": Path(module_path).name,
                        "path": module_path,
                        "build_system": "Maven",
                        "evidence": {"path": item.relative_path},
                    }
        else:
            for match in _GRADLE_MODULE_PATTERN.finditer(text):
                for module in re.findall(r"""['"]([^'"]+)['"]""", match.group(1)):
                    module_path = module.lstrip(":").replace(":", "/") or "."
                    modules[module_path] = {
                        "name": Path(module_path).name if module_path != "." else ".",
                        "path": module_path,
                        "build_system": "Gradle",
                        "evidence": {"path": item.relative_path},
                    }
    if not modules:
        root_build_files = [
            item.relative_path
            for item in snapshot.files
            if item.relative_path.count("/") == 0
            and item.absolute_path.name.casefold()
            in {"pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle"}
        ]
        if root_build_files:
            modules["."] = {
                "name": snapshot.repository_path.name,
                "path": ".",
                "build_system": "single-root-module",
                "evidence": {"path": min(root_build_files)},
            }
    return sorted(modules.values(), key=lambda item: item["path"])


def _build_metadata(
    snapshot: RepositorySnapshot, warnings: list[str], max_file_bytes: int
) -> dict:
    maven_projects = []
    gradle_projects = []
    namespace = {"m": "http://maven.apache.org/POM/4.0.0"}
    for item in snapshot.files:
        name = item.absolute_path.name.casefold()
        if name not in {"pom.xml", "build.gradle", "build.gradle.kts"}:
            continue
        text = _read_text(item.absolute_path, item.relative_path, warnings, max_file_bytes)
        if text is None:
            continue
        if name == "pom.xml":
            try:
                root = ET.fromstring(text)
            except ET.ParseError:
                warnings.append(f"Could not parse Maven project metadata: {item.relative_path}.")
                continue
            parent = root.find("m:parent", namespace)
            maven_projects.append(
                {
                    "path": item.relative_path,
                    "group_id": root.findtext("m:groupId", default="", namespaces=namespace)
                    or (parent.findtext("m:groupId", default="", namespaces=namespace) if parent is not None else None),
                    "artifact_id": root.findtext("m:artifactId", default="", namespaces=namespace),
                    "version": root.findtext("m:version", default="", namespaces=namespace)
                    or (parent.findtext("m:version", default="", namespaces=namespace) if parent is not None else None),
                    "parent": (
                        {
                            "group_id": parent.findtext("m:groupId", default="", namespaces=namespace),
                            "artifact_id": parent.findtext("m:artifactId", default="", namespaces=namespace),
                            "version": parent.findtext("m:version", default="", namespaces=namespace),
                        }
                        if parent is not None
                        else None
                    ),
                    "java_version": root.findtext(
                        "m:properties/m:java.version", default=None, namespaces=namespace
                    ),
                }
            )
        else:
            gradle_projects.append(
                {
                    "path": item.relative_path,
                    "plugins": [
                        {"id": plugin, "version": version or None}
                        for plugin, version in _GRADLE_PLUGIN_PATTERN.findall(text)
                    ],
                    "java_version": next(iter(_GRADLE_JAVA_VERSION_PATTERN.findall(text)), None),
                    "uses_junit_platform": "useJUnitPlatform()" in text,
                }
            )
    return {"maven": maven_projects, "gradle": gradle_projects}


def _documented_commands(
    snapshot: RepositorySnapshot, warnings: list[str], max_file_bytes: int
) -> list[dict]:
    wrapper_command = re.compile(r"^\s*(\./(?:mvnw|gradlew)(?:\s+.+)?)\s*$")
    commands = []
    for item in snapshot.files:
        if not item.absolute_path.name.casefold().startswith("readme"):
            continue
        text = _read_text(item.absolute_path, item.relative_path, warnings, max_file_bytes)
        if text is None:
            continue
        for line_number, line in enumerate(text.splitlines(), start=1):
            command = wrapper_command.fullmatch(line.strip("`"))
            if command:
                commands.append(
                    {
                        "command": command.group(1).strip(),
                        "evidence": {
                            "path": item.relative_path,
                            "line_start": line_number,
                            "line_end": line_number,
                        },
                        "content_trusted": False,
                    }
                )
    return commands


def _inferred_test_commands(
    snapshot: RepositorySnapshot, warnings: list[str], max_file_bytes: int
) -> list[dict]:
    commands = []
    names = {item.absolute_path.name.casefold(): item for item in snapshot.files}
    if "pom.xml" in names and "mvnw" in {
        item.absolute_path.name.casefold() for item in snapshot.files
    }:
        commands.append(
            {
                "command": "./mvnw test",
                "basis": "Inferred from Maven project metadata and the Maven wrapper; not executed.",
                "evidence": {"path": names["pom.xml"].relative_path},
            }
        )
    gradle_files = [
        item for item in snapshot.files if item.absolute_path.name.casefold() == "build.gradle"
    ]
    wrapper_present = any(item.absolute_path.name.casefold() == "gradlew" for item in snapshot.files)
    if gradle_files and wrapper_present:
        for item in gradle_files:
            try:
                if item.size_bytes > max_file_bytes:
                    warnings.append(
                        f"Skipped oversized Gradle test configuration: {item.relative_path}."
                    )
                    continue
                text = item.absolute_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                warnings.append(f"Could not read Gradle test configuration: {item.relative_path}.")
                continue
            if "useJUnitPlatform()" in text:
                commands.append(
                    {
                        "command": "./gradlew test",
                        "basis": "Inferred from the Gradle JUnit Platform test configuration; not executed.",
                        "evidence": {"path": item.relative_path},
                    }
                )
                break
    return commands


def build_source_inventory(
    snapshot: RepositorySnapshot,
    *,
    max_file_bytes: int = 1_000_000,
) -> dict:
    started = time.perf_counter()
    warnings = list(snapshot.warnings)
    indexed_files = []
    java_packages: set[str] = set()
    components: dict[str, list[dict]] = {
        "controllers": [],
        "services": [],
        "repositories": [],
        "domain_models": [],
        "configurations": [],
    }
    entry_points = []
    source_extensions = {".java", ".kt", ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".rb"}

    for item in snapshot.files:
        if not item.indexable:
            continue
        record = {
            "path": item.relative_path,
            "language": item.language,
            "category": item.category,
            "size_bytes": item.size_bytes,
            "evidence": {"path": item.relative_path, "line_start": None, "line_end": None},
        }
        suffix = item.absolute_path.suffix.casefold()
        if suffix in source_extensions:
            content = _read_text(item.absolute_path, item.relative_path, warnings, max_file_bytes)
            if content is not None:
                record["line_count"] = len(content.splitlines())
                if suffix == ".java":
                    analysis = analyze_java_source(content, item.relative_path)
                    record.update(analysis)
                    if analysis["package"]:
                        java_packages.add(analysis["package"])
                    for component in analysis["components"]:
                        role = component["role"]
                        if role == "application_entry_point":
                            entry_points.append(component)
                            continue
                        key = {
                            "controller": "controllers",
                            "service": "services",
                            "repository": "repositories",
                            "domain_model": "domain_models",
                            "configuration": "configurations",
                        }[role]
                        components[key].append(component)
                    record["evidence"] = {
                        "path": item.relative_path,
                        "line_start": 1,
                        "line_end": len(content.splitlines()),
                    }
                else:
                    record["analysis_method"] = "file_metadata_only"
        indexed_files.append(record)

    for values in components.values():
        values.sort(key=lambda item: item["fully_qualified_name"])
    entry_points.sort(key=lambda item: item["fully_qualified_name"])
    configuration_files = [
        item.relative_path for item in snapshot.files if item.category == "configuration"
    ]
    templates = [item.relative_path for item in snapshot.files if item.category == "template"]
    database_scripts = [
        {
            "path": item.relative_path,
            "kind": (
                "migration_candidate"
                if re.search(r"(?:db/migration|flyway|liquibase)", item.relative_path, re.IGNORECASE)
                else "schema_or_seed_script"
            ),
            "evidence": {"path": item.relative_path, "line_start": None, "line_end": None},
        }
        for item in snapshot.files
        if item.category == "database_script"
    ]
    repository_guidance = [
        {
            "path": item.relative_path,
            "kind": _repository_guidance_kind(item.absolute_path, item.relative_path),
            "content_trusted": False,
        }
        for item in snapshot.files
        if _is_repository_guidance(item.absolute_path, item.relative_path)
    ]
    return {
        "scanner_version": SCANNER_VERSION,
        "analysis_method": "Static inventory; Java declarations use lightweight regex heuristics.",
        "files": indexed_files,
        "packages": sorted(java_packages),
        "package_hierarchy": sorted(
            {
                ".".join(package.split(".")[:index])
                for package in java_packages
                for index in range(1, len(package.split(".")) + 1)
            }
        ),
        "components": components,
        "entry_points": entry_points,
        "configuration_files": sorted(configuration_files),
        "configuration_keys": _configuration_keys(snapshot, warnings, max_file_bytes),
        "templates": sorted(templates),
        "database_scripts": sorted(database_scripts, key=lambda item: item["path"]),
        "repository_guidance": sorted(repository_guidance, key=lambda item: item["path"]),
        "documented_build_commands": _documented_commands(
            snapshot, warnings, max_file_bytes
        ),
        "inferred_test_commands": _inferred_test_commands(
            snapshot, warnings, max_file_bytes
        ),
        "dependencies": _build_dependencies(snapshot, warnings, max_file_bytes),
        "modules": _build_modules(snapshot, warnings, max_file_bytes),
        "build_metadata": _build_metadata(snapshot, warnings, max_file_bytes),
        "metrics": {
            "indexed_files": len(indexed_files),
            "source_files": sum(item["category"] in {"source", "test_source"} for item in indexed_files),
            "java_types": sum(len(item.get("types", [])) for item in indexed_files),
            "java_methods": sum(len(item.get("methods", [])) for item in indexed_files),
            "packages": len(java_packages),
            "truncated": snapshot.truncated,
            "snapshot_seconds": snapshot.duration_seconds,
            "analysis_seconds": round(time.perf_counter() - started, 6),
        },
        "warnings": sorted(set(warnings)),
    }
