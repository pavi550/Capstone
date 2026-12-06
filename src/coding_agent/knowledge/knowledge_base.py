import argparse
import hashlib
import json
import os
import re
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from coding_agent.config import REPO_ROOT, settings
from coding_agent.integrations.repository_discovery import discover_repository
from coding_agent.knowledge.source_inventory import (
    SCANNER_VERSION,
    RepositorySnapshot,
    build_source_inventory,
    create_repository_snapshot,
)
from coding_agent.knowledge.test_inventory import build_test_inventory

KNOWLEDGE_BASE_SCHEMA_VERSION = 1


def _cache_directory(config=settings) -> Path:
    configured = config.repository_knowledge_base_dir.strip() or ".agentic_sdlc/knowledge"
    path = Path(configured).expanduser()
    return path.resolve() if path.is_absolute() else (REPO_ROOT / path).resolve()


def knowledge_base_cache_path(repository_metadata: dict, config=settings) -> Path:
    local_path = Path(repository_metadata["local_path"]).resolve()
    cache_directory = _cache_directory(config)
    try:
        cache_directory.relative_to(local_path)
    except ValueError:
        pass
    else:
        raise ValueError("Knowledge base cache must be stored outside the target repository.")
    path_hash = hashlib.sha256(str(local_path).encode()).hexdigest()[:12]
    identity = re.sub(r"[^a-zA-Z0-9._-]+", "-", local_path.name).strip("-").lower()
    return cache_directory / f"{identity or 'repository'}-{path_hash}.json"


def load_knowledge_base(path: str | Path) -> dict:
    cache_path = Path(path)
    with cache_path.open(encoding="utf-8") as file:
        knowledge_base = json.load(file)
    if not isinstance(knowledge_base, dict):
        raise TypeError("Knowledge base root must be a JSON object.")
    if knowledge_base.get("schema_version") != KNOWLEDGE_BASE_SCHEMA_VERSION:
        raise ValueError("Knowledge base schema version is unsupported.")
    return knowledge_base


def _snapshot(config, repository_metadata: dict) -> RepositorySnapshot:
    limits = (
        config.repository_scan_max_files,
        config.repository_scan_max_depth,
        config.repository_scan_max_file_bytes,
    )
    if any(limit < 1 for limit in limits):
        raise ValueError("Repository scan limits must be positive integers.")
    return create_repository_snapshot(
        repository_metadata["local_path"],
        repository_metadata.get("git_root"),
        max_files=limits[0],
        max_depth=limits[1],
        max_file_bytes=limits[2],
    )


def _cache_matches(
    cached: dict,
    repository_metadata: dict,
    snapshot: RepositorySnapshot,
    config,
) -> bool:
    metadata = cached.get("repository_metadata", {})
    return (
        cached.get("schema_version") == KNOWLEDGE_BASE_SCHEMA_VERSION
        and cached.get("scanner_version") == SCANNER_VERSION
        and metadata.get("local_path") == repository_metadata["local_path"]
        and metadata.get("working_tree_fingerprint") == snapshot.fingerprint
        and metadata.get("scan_limits")
        == {
            "max_files": config.repository_scan_max_files,
            "max_depth": config.repository_scan_max_depth,
            "max_file_bytes": config.repository_scan_max_file_bytes,
        }
    )


def _refresh_cached_repository_metadata(
    knowledge_base: dict,
    repository_metadata: dict,
    snapshot: RepositorySnapshot,
    config,
) -> None:
    knowledge_base["repository_metadata"] = {
        **repository_metadata,
        "target_directory_name": Path(repository_metadata["local_path"]).name,
        "technology_stack": {
            "languages": repository_metadata["languages"],
            "frameworks": repository_metadata["frameworks"],
            "build_systems": repository_metadata["build_systems"],
            "build_configuration_files": repository_metadata["build_configuration_files"],
        },
        "working_tree_fingerprint": snapshot.fingerprint,
        "scan_limits": {
            "max_files": config.repository_scan_max_files,
            "max_depth": config.repository_scan_max_depth,
            "max_file_bytes": config.repository_scan_max_file_bytes,
        },
    }


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload["metrics"]["knowledge_base_size_bytes"] = 0
    for _ in range(3):
        size = len((json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        if payload["metrics"]["knowledge_base_size_bytes"] == size:
            break
        payload["metrics"]["knowledge_base_size_bytes"] = size
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temp_path = Path(file.name)
            json.dump(payload, file, indent=2, ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        temp_path.replace(path)
    except OSError:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise


def _architecture(source_inventory: dict) -> dict:
    type_paths = {
        type_info["fully_qualified_name"]: item["path"]
        for item in source_inventory["files"]
        for type_info in item.get("types", [])
    }
    import_links = []
    for item in source_inventory["files"]:
        for imported in item.get("imports", []):
            target_path = type_paths.get(imported["name"])
            if target_path and target_path != item["path"]:
                import_links.append(
                    {
                        "from_path": item["path"],
                        "to_type": imported["name"],
                        "to_path": target_path,
                        "basis": "Java import declaration",
                    }
                )
    return {
        "package_hierarchy": source_inventory["package_hierarchy"],
        "application_layers": source_inventory["components"],
        "entry_points": source_inventory["entry_points"],
        "modules": source_inventory["modules"],
        "import_relationships": sorted(
            import_links, key=lambda item: (item["from_path"], item["to_type"])
        ),
        "configuration_files": source_inventory["configuration_files"],
        "configuration_keys": source_inventory["configuration_keys"],
        "templates": source_inventory["templates"],
        "database_scripts": source_inventory["database_scripts"],
        "dependencies": source_inventory["dependencies"],
        "build_metadata": source_inventory["build_metadata"],
        "repository_guidance": source_inventory["repository_guidance"],
        "documented_build_commands": source_inventory["documented_build_commands"],
        "inferred_test_commands": source_inventory["inferred_test_commands"],
    }


def _make_knowledge_base(
    repository_metadata: dict,
    snapshot: RepositorySnapshot,
    config,
    *,
    cache_hit: bool,
    cache_miss_reason: str | None,
    loading_seconds: float,
) -> dict:
    source_inventory = build_source_inventory(
        snapshot,
        max_file_bytes=config.repository_scan_max_file_bytes,
    )
    test_inventory = build_test_inventory(source_inventory)
    generated_at = datetime.now(UTC).isoformat()
    return {
        "schema_version": KNOWLEDGE_BASE_SCHEMA_VERSION,
        "scanner_version": SCANNER_VERSION,
        "generated_at": generated_at,
        "repository_metadata": {
            **repository_metadata,
            "target_directory_name": Path(repository_metadata["local_path"]).name,
            "technology_stack": {
                "languages": repository_metadata["languages"],
                "frameworks": repository_metadata["frameworks"],
                "build_systems": repository_metadata["build_systems"],
                "build_configuration_files": repository_metadata[
                    "build_configuration_files"
                ],
            },
            "working_tree_fingerprint": snapshot.fingerprint,
            "scan_limits": {
                "max_files": config.repository_scan_max_files,
                "max_depth": config.repository_scan_max_depth,
                "max_file_bytes": config.repository_scan_max_file_bytes,
            },
        },
        "architecture": _architecture(source_inventory),
        "source_inventory": source_inventory,
        "test_inventory": test_inventory,
        "metrics": {
            "cache_hit": cache_hit,
            "cache_miss": not cache_hit,
            "cache_miss_reason": cache_miss_reason,
            "cache_loading_seconds": loading_seconds,
            "snapshot_seconds": snapshot.duration_seconds,
            "source_inventory_seconds": source_inventory["metrics"]["analysis_seconds"],
            "test_inventory_seconds": test_inventory["metrics"]["inventory_seconds"],
            "source_files_indexed": source_inventory["metrics"]["source_files"],
            "test_files_indexed": test_inventory["metrics"]["test_files"],
            "test_methods_indexed": test_inventory["metrics"]["test_methods"],
            "total_execution_seconds": 0.0,
        },
    }


def _validate_target(config) -> dict:
    metadata = discover_repository(config).model_dump(mode="json")
    if metadata["status"] == "invalid_path":
        raise ValueError("Target repository path is invalid; knowledge base was not created.")
    configured_owner = config.target_repo_owner.strip()
    configured_name = config.target_repo_name.strip()
    metadata["target_identity"] = {
        "owner": configured_owner or None,
        "name": configured_name or Path(metadata["local_path"]).name,
        "source": "configuration" if configured_owner or configured_name else "local_path",
    }
    metadata["git_identity"] = {
        "owner": metadata.get("repository_owner"),
        "name": metadata["repository_name"],
        "origin": metadata.get("remote_origin"),
        "root": metadata.get("git_root"),
        "root_matches_target": metadata.get("git_root_matches_path"),
    }
    return metadata


def create_or_load_knowledge_base(config=settings, *, force_refresh: bool = False) -> dict:
    started = time.perf_counter()
    repository_metadata = _validate_target(config)
    snapshot = _snapshot(config, repository_metadata)
    cache_path = knowledge_base_cache_path(repository_metadata, config)
    cache_miss_reason = "forced_refresh" if force_refresh else None
    loading_started = time.perf_counter()
    if not force_refresh:
        try:
            cached = load_knowledge_base(cache_path)
        except FileNotFoundError:
            cache_miss_reason = "not_found"
        except (json.JSONDecodeError, TypeError, ValueError):
            cache_miss_reason = "corrupt_or_unsupported"
        else:
            if _cache_matches(cached, repository_metadata, snapshot, config):
                result = cached
                _refresh_cached_repository_metadata(
                    result,
                    repository_metadata,
                    snapshot,
                    config,
                )
                result["metrics"] = {
                    **result.get("metrics", {}),
                    "cache_hit": True,
                    "cache_miss": False,
                    "cache_miss_reason": None,
                    "cache_loading_seconds": round(time.perf_counter() - loading_started, 6),
                    "snapshot_seconds": snapshot.duration_seconds,
                    "total_execution_seconds": round(time.perf_counter() - started, 6),
                }
                _atomic_write(cache_path, result)
                return result
            cache_miss_reason = "metadata_or_fingerprint_changed"

    loading_seconds = round(time.perf_counter() - loading_started, 6)
    result = _make_knowledge_base(
        repository_metadata,
        snapshot,
        config,
        cache_hit=False,
        cache_miss_reason=cache_miss_reason,
        loading_seconds=loading_seconds,
    )
    result["metrics"]["total_execution_seconds"] = round(time.perf_counter() - started, 6)
    result["cache_path"] = str(cache_path)
    _atomic_write(cache_path, result)
    return result


def load_current_knowledge_base(config=settings) -> dict:
    started = time.perf_counter()
    repository_metadata = _validate_target(config)
    snapshot = _snapshot(config, repository_metadata)
    cache_path = knowledge_base_cache_path(repository_metadata, config)
    knowledge_base = load_knowledge_base(cache_path)
    if not _cache_matches(knowledge_base, repository_metadata, snapshot, config):
        raise ValueError("Cached knowledge base is stale; run the build command to refresh it.")
    _refresh_cached_repository_metadata(
        knowledge_base,
        repository_metadata,
        snapshot,
        config,
    )
    knowledge_base["metrics"] = {
        **knowledge_base.get("metrics", {}),
        "cache_hit": True,
        "cache_miss": False,
        "cache_miss_reason": None,
        "cache_loading_seconds": round(time.perf_counter() - started, 6),
        "snapshot_seconds": snapshot.duration_seconds,
        "total_execution_seconds": round(time.perf_counter() - started, 6),
    }
    return knowledge_base


def load_current_knowledge_base_with_github_context(config=settings) -> dict:
    from coding_agent.knowledge.github_context import load_knowledge_base_with_github_context

    return load_knowledge_base_with_github_context(load_current_knowledge_base(config))


def _summary(knowledge_base: dict) -> dict:
    return {
        "cache_path": knowledge_base.get("cache_path"),
        "repository": knowledge_base["repository_metadata"]["target_directory_name"],
        "identity": knowledge_base["repository_metadata"]["target_identity"],
        "git_identity": knowledge_base["repository_metadata"]["git_identity"],
        "fingerprint": knowledge_base["repository_metadata"]["working_tree_fingerprint"],
        "metrics": knowledge_base["metrics"],
        "warnings": sorted(
            set(
                knowledge_base["source_inventory"].get("warnings", [])
                + knowledge_base["repository_metadata"].get("warnings", [])
            )
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Build or load the local repository knowledge base.")
    parser.add_argument("command", choices=("build", "load"), nargs="?", default="build")
    parser.add_argument("--refresh", action="store_true", help="Rebuild the cache even when valid.")
    args = parser.parse_args()
    if args.command == "load":
        knowledge_base = load_current_knowledge_base()
    else:
        knowledge_base = create_or_load_knowledge_base(force_refresh=args.refresh)
    print(json.dumps(_summary(knowledge_base), indent=2))


if __name__ == "__main__":
    main()
