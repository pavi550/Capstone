import asyncio
import concurrent.futures
import re
import time
from typing import Literal

from pydantic import BaseModel, Field

from coding_agent.config import settings
from coding_agent.knowledge.github_context import (
    load_knowledge_base_with_github_context,
    refresh_github_context,
)
from coding_agent.knowledge.knowledge_base import create_or_load_knowledge_base
from coding_agent.schemas.github import GitHubContext
from coding_agent.schemas.planning import RequirementInput

_STOP_WORDS = frozenset(
    {
        "with",
        "from",
        "that",
        "this",
        "have",
        "will",
        "into",
        "when",
        "where",
        "what",
        "should",
        "must",
        "need",
        "also",
        "then",
        "than",
        "only",
        "each",
        "more",
        "existing",
        "system",
        "update",
        "implement",
        "feature",
    }
)


class RepositoryContextBundle(BaseModel):
    """Unified, serializable view of the cached Repository KB and GitHub MCP context."""

    status: Literal["loaded", "degraded", "unavailable"] = "unavailable"
    target_repository: str = ""
    repository_name: str = ""
    baseline_commit: str = "unknown"
    working_tree_fingerprint: str = "unknown"
    cache_hit: bool = False
    cache_path: str | None = None
    languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    build_systems: list[str] = Field(default_factory=list)
    total_files_indexed: int = 0
    source_files_indexed: int = 0
    test_files_indexed: int = 0
    test_methods_indexed: int = 0
    relevant_source_files: list[str] = Field(default_factory=list)
    relevant_test_files: list[str] = Field(default_factory=list)
    coding_standards: list[str] = Field(default_factory=list)
    documented_build_commands: list[str] = Field(default_factory=list)
    inferred_test_commands: list[str] = Field(default_factory=list)
    application_layers: dict[str, list[str]] = Field(default_factory=dict)
    github_context: GitHubContext | None = None
    summary: str = ""
    warnings: list[str] = Field(default_factory=list)
    duration_seconds: float = 0.0


def _run_async_safely(coro):
    """Run an async coroutine safely whether or not an event loop is already active."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _extract_keywords(requirement: RequirementInput | None) -> set[str]:
    if requirement is None:
        return set()
    combined = " ".join(
        [
            requirement.title,
            requirement.description,
            *requirement.acceptance_criteria,
            *requirement.testing_criteria,
        ]
    )
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", combined)
    return {t.lower() for t in tokens if t.lower() not in _STOP_WORDS and len(t) >= 3}


def _rank_files(
    entries: list[dict],
    keywords: set[str],
    *,
    limit: int,
) -> list[str]:
    if not entries:
        return []
    if not keywords:
        return [item["path"] for item in entries[:limit] if item.get("path")]

    scored: list[tuple[int, str]] = []
    for item in entries:
        path = item.get("path", "")
        if not path:
            continue
        searchable = path.lower()
        for type_info in item.get("types", []) or []:
            if isinstance(type_info, dict):
                searchable += " " + str(type_info.get("name", "")).lower()
        score = sum(2 if f"/{kw}" in searchable or kw in path.lower() else 1 for kw in keywords if kw in searchable)
        if score > 0:
            scored.append((score, path))

    if not scored:
        return [item["path"] for item in entries[:limit] if item.get("path")]
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [path for _, path in scored[:limit]]


def build_repository_context_bundle(
    requirement: RequirementInput | None = None,
    *,
    target_repo_path: str | None = None,
    force_refresh_kb: bool = False,
    refresh_github: bool = False,
    config=settings,
) -> RepositoryContextBundle:
    """Load/refresh Repository Knowledge Base and attach cached or live GitHub MCP context."""
    started = time.perf_counter()
    effective_cfg = (
        config.model_copy(update={"target_repo_path": target_repo_path})
        if target_repo_path
        else config
    )
    warnings: list[str] = []

    try:
        kb = create_or_load_knowledge_base(effective_cfg, force_refresh=force_refresh_kb)
    except Exception as exc:  # noqa: BLE001 - graceful degradation if target repo missing
        return RepositoryContextBundle(
            status="unavailable",
            target_repository=target_repo_path or effective_cfg.target_repo_path or "repos/spring-petclinic",
            summary=f"Repository knowledge base unavailable: {exc}",
            warnings=[str(exc)],
            duration_seconds=round(time.perf_counter() - started, 4),
        )

    enriched = load_knowledge_base_with_github_context(kb)
    if enriched.get("github_context_warning"):
        warnings.append(str(enriched["github_context_warning"]))

    github_ctx: GitHubContext | None = None
    if refresh_github:
        try:
            github_ctx = _run_async_safely(refresh_github_context(effective_cfg))
        except Exception as exc:  # noqa: BLE001 - never block planning if GitHub MCP fails
            warnings.append(f"Live GitHub MCP refresh failed: {exc}")
    elif isinstance(enriched.get("github_context"), dict):
        try:
            github_ctx = GitHubContext.model_validate(enriched["github_context"])
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Cached GitHub MCP sidecar could not be parsed: {exc}")

    metadata = kb.get("repository_metadata", {})
    stack = metadata.get("technology_stack", {})
    kb_metrics = kb.get("metrics", {})
    source_inv = kb.get("source_inventory", {})
    test_inv = kb.get("test_inventory", {})
    arch = kb.get("architecture", {})

    all_files = source_inv.get("files", [])
    source_entries = [f for f in all_files if not f.get("is_test", False)]
    test_entries = [f for f in all_files if f.get("is_test", False)]
    if not test_entries:
        test_entries = [{"path": item["path"]} for item in test_inv.get("test_files", []) if isinstance(item, dict) and item.get("path")]

    keywords = _extract_keywords(requirement)
    relevant_sources = _rank_files(source_entries, keywords, limit=12)
    relevant_tests = _rank_files(test_entries, keywords, limit=8)

    coding_standards = [
        item["path"]
        for item in arch.get("repository_guidance", [])
        if isinstance(item, dict) and item.get("path")
    ]
    raw_layers = arch.get("application_layers", {})
    layers: dict[str, list[str]] = {}
    if isinstance(raw_layers, dict):
        for layer_name, entries in raw_layers.items():
            if isinstance(entries, list):
                paths = [
                    e["path"] if isinstance(e, dict) and e.get("path") else str(e)
                    for e in entries[:15]
                ]
                if paths:
                    layers[str(layer_name)] = paths

    for w in metadata.get("warnings", []) or []:
        if w not in warnings:
            warnings.append(str(w))
    for w in source_inv.get("warnings", []) or []:
        if w not in warnings:
            warnings.append(str(w))

    source_count = int(kb_metrics.get("source_files_indexed", len(source_entries)))
    test_count = int(kb_metrics.get("test_files_indexed", len(test_entries)))
    test_methods = int(kb_metrics.get("test_methods_indexed", 0))
    total_files = int(source_inv.get("metrics", {}).get("total_files", len(all_files)))

    gh_status_note = (
        f"GitHub MCP: {github_ctx.status} (sync={github_ctx.synchronization_status})"
        if github_ctx
        else "GitHub MCP: not refreshed yet (click Refresh GitHub MCP Context to query live remote)"
    )
    repo_name = str(metadata.get("target_directory_name") or metadata.get("repository_name") or "target-repo")
    summary = (
        f"{repo_name}: {total_files} indexed files ({source_count} source, {test_count} test files, "
        f"{test_methods} test methods; cache {'hit' if kb_metrics.get('cache_hit') else 'miss'}). "
        f"{gh_status_note}."
    )
    status: Literal["loaded", "degraded", "unavailable"] = (
        "degraded" if (github_ctx and github_ctx.errors) else "loaded"
    )

    return RepositoryContextBundle(
        status=status,
        target_repository=str(metadata.get("local_path") or target_repo_path or ""),
        repository_name=repo_name,
        baseline_commit=str(metadata.get("current_commit_sha") or "unknown"),
        working_tree_fingerprint=str(metadata.get("working_tree_fingerprint") or "unknown"),
        cache_hit=bool(kb_metrics.get("cache_hit", False)),
        cache_path=kb.get("cache_path"),
        languages=list(stack.get("languages", [])),
        frameworks=list(stack.get("frameworks", [])),
        build_systems=list(stack.get("build_systems", [])),
        total_files_indexed=total_files,
        source_files_indexed=source_count,
        test_files_indexed=test_count,
        test_methods_indexed=test_methods,
        relevant_source_files=relevant_sources,
        relevant_test_files=relevant_tests,
        coding_standards=coding_standards,
        documented_build_commands=[str(c) for c in arch.get("documented_build_commands", [])[:6]],
        inferred_test_commands=[str(c) for c in arch.get("inferred_test_commands", [])[:6]],
        application_layers=layers,
        github_context=github_ctx,
        summary=summary,
        warnings=warnings,
        duration_seconds=round(time.perf_counter() - started, 4),
    )


def format_repository_context_for_prompt(bundle: RepositoryContextBundle | None) -> str:
    """Format a compact, grounded context block for planning LLM prompts."""
    if bundle is None or bundle.status == "unavailable":
        return ""

    lines = [
        f"Target Repository: {bundle.repository_name}",
        f"Languages: {', '.join(bundle.languages) or 'Unknown'}",
        f"Frameworks: {', '.join(bundle.frameworks) or 'Unknown'}",
        f"Build Systems: {', '.join(bundle.build_systems) or 'Unknown'}",
        (
            f"Knowledge Base: {bundle.source_files_indexed} source files, "
            f"{bundle.test_files_indexed} test files, {bundle.test_methods_indexed} test methods"
        ),
    ]
    if bundle.relevant_source_files:
        lines.append("Relevant Existing Source Files:")
        lines.extend(f"- {path}" for path in bundle.relevant_source_files[:10])
    if bundle.relevant_test_files:
        lines.append("Relevant Existing Test Files:")
        lines.extend(f"- {path}" for path in bundle.relevant_test_files[:8])
    if bundle.coding_standards:
        lines.append("Coding Standards / Guidance: " + ", ".join(bundle.coding_standards[:5]))
    if bundle.inferred_test_commands:
        lines.append("Test Commands: " + "; ".join(bundle.inferred_test_commands[:3]))
    if bundle.github_context:
        gh = bundle.github_context
        lines.append(
            f"GitHub MCP Status: {gh.status} | Sync: {gh.synchronization_status} | "
            f"Default Branch: {gh.default_branch or 'unknown'}"
        )
    return "\n".join(lines)
