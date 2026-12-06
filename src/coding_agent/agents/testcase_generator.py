from __future__ import annotations

import py_compile
import re
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from coding_agent.config import settings
from coding_agent.core.errors import GovernanceViolationError, WorkspaceIsolationError
from coding_agent.integrations.target_git_service import (
    TargetGitService,
    is_protected_file,
    scan_text_for_secrets,
)
from coding_agent.llm.provider import get_structured_llm
from coding_agent.schemas.execution import AgentWorkOutput, utc_now_iso
from coding_agent.schemas.planning import ImplementationPlan, RequirementInput


class GeneratedTestFile(BaseModel):
    path: str = Field(description="Relative POSIX path for the generated or updated test file")
    action: Literal["create", "modify"] = "create"
    content: str = Field(description="Complete runnable test file content")
    positive_cases: list[str] = Field(default_factory=list)
    negative_cases: list[str] = Field(default_factory=list)
    boundary_cases: list[str] = Field(default_factory=list)
    regression_cases: list[str] = Field(default_factory=list)
    mapped_acceptance_criteria: list[str] = Field(default_factory=list)


class TestCaseGenerationPlan(BaseModel):
    detected_framework: str = Field(description="Detected test framework (e.g. junit5_maven, pytest)")
    summary: str = Field(description="Summary of independently generated test cases")
    test_files: list[GeneratedTestFile] = Field(default_factory=list)


def detect_testing_framework(workspace: Path) -> str:
    if (workspace / "pom.xml").is_file():
        return "junit5_maven"
    if (workspace / "build.gradle").is_file() or (workspace / "build.gradle.kts").is_file():
        return "junit5_gradle"
    if (workspace / "pyproject.toml").is_file() or (workspace / "pytest.ini").is_file():
        return "pytest"
    if (workspace / "package.json").is_file():
        return "jest_or_vitest"
    if list(workspace.rglob("*Test*.java")):
        return "junit5_maven"
    if list(workspace.rglob("test_*.py")):
        return "pytest"
    return "generic"


def _extract_test_error_paths(feedback: list[str] | None) -> list[str]:
    if not feedback:
        return []
    found: list[str] = []
    pattern = re.compile(r"((?:src/test|tests)/[A-Za-z0-9_./-]+\.(?:java|py|ts|js))")
    for line in feedback:
        for match in pattern.findall(line.replace("\\", "/")):
            if match not in found:
                found.append(match)
    return found


def _read_existing_test_examples(
    workspace: Path,
    relevant_test_files: list[str],
    *,
    extra_files: list[str] | None = None,
    max_files: int = 6,
    max_chars: int = 10000,
) -> str:
    candidates: list[str] = []
    for rel in list(extra_files or []) + list(relevant_test_files):
        norm = rel.replace("\\", "/").lstrip("/")
        if norm and norm not in candidates:
            candidates.append(norm)
    if not candidates:
        for pattern in ("*Test.java", "*Tests.java", "test_*.py"):
            for path in sorted(workspace.rglob(pattern)):
                rel = path.relative_to(workspace).as_posix()
                if ".git" in rel.split("/") or "target" in rel.split("/"):
                    continue
                candidates.append(rel)
                if len(candidates) >= max_files:
                    break
            if len(candidates) >= max_files:
                break

    blocks: list[str] = []
    for rel in candidates[:max_files]:
        target = workspace / rel
        if not target.is_file():
            continue
        text = target.read_text(encoding="utf-8", errors="replace")
        if len(text) > max_chars:
            text = text[:max_chars] + "\n... [truncated]"
        blocks.append(f"### EXISTING TEST FILE: {rel}\n```\n{text}\n```")
    return "\n\n".join(blocks)


def _validate_test_file_path(workspace: Path, rel_path: str) -> tuple[Path, str]:
    cleaned = rel_path.replace("\\", "/").lstrip("/")
    if not cleaned or cleaned.startswith("..") or "/../" in f"/{cleaned}/":
        raise WorkspaceIsolationError(f"Rejected unsafe test file path '{rel_path}'.")
    if is_protected_file(cleaned):
        raise GovernanceViolationError(
            f"Test Case Agent cannot modify protected evaluation file '{cleaned}'."
        )
    resolved = (workspace / cleaned).resolve()
    try:
        resolved.relative_to(workspace.resolve())
    except ValueError as exc:
        raise WorkspaceIsolationError(f"Test path '{rel_path}' escapes isolated workspace.") from exc
    return resolved, cleaned


def _validate_generated_test_structure(workspace: Path, test_paths: list[str]) -> list[str]:
    checks: list[str] = []
    for rel in test_paths:
        path = workspace / rel
        if not path.is_file():
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        secrets = scan_text_for_secrets(content, file_path=rel)
        if secrets:
            raise GovernanceViolationError(f"Secret detected in generated test '{rel}'.")
        if path.suffix == ".py":
            py_compile.compile(str(path), doraise=True)
            if "def test_" not in content:
                checks.append(f"WARNING: No 'def test_' functions found in {rel}")
            else:
                checks.append(f"pytest structure OK: {rel}")
        elif path.suffix == ".java":
            if "@Test" not in content:
                checks.append(f"WARNING: No @Test annotation found in {rel}")
            elif content.count("{") != content.count("}"):
                checks.append(f"WARNING: Unbalanced braces in {rel}")
            else:
                checks.append(f"JUnit structure OK: {rel}")
        else:
            checks.append(f"test structure checked: {rel}")
    return checks


def run_test_case_agent(
    *,
    run_id: str,
    jira_issue_key: str,
    requirement: RequirementInput,
    approved_plan: ImplementationPlan,
    repository_context_summary: str,
    relevant_test_files: list[str],
    coding_standards: list[str],
    security_policies: list[str],
    workspace_path: str | Path,
    base_commit_sha: str,
    git_service: TargetGitService,
    correction_feedback: list[str] | None = None,
) -> AgentWorkOutput:
    """Independently generate acceptance, boundary, negative, and regression tests in an isolated workspace."""
    started_at = utc_now_iso()
    t0 = time.perf_counter()
    ws = Path(workspace_path)
    provider_name = settings.llm_provider
    model_name = settings.llm_model

    try:
        framework = detect_testing_framework(ws)
        error_test_files = _extract_test_error_paths(correction_feedback)
        examples = _read_existing_test_examples(
            ws,
            relevant_test_files,
            extra_files=error_test_files,
        )
        ac_text = (
            "\n".join(f"AC{i}: {ac}" for i, ac in enumerate(requirement.acceptance_criteria, start=1))
            or "None specified"
        )
        tc_text = (
            "\n".join(f"- {tc}" for tc in requirement.testing_criteria)
            or "- Positive, negative, boundary, and regression coverage"
        )
        feedback_section = ""
        if correction_feedback:
            feedback_section = (
                "\n\nGENUINE TEST DEFECT FEEDBACK TO FIX (DO NOT WEAKEN ACCEPTANCE CRITERIA):\n"
                + "\n".join(f"- {item}" for item in correction_feedback)
            )

        prompt = f"""You are an independent QA & Test Engineering Agent (Test Case Agent).
You run IN PARALLEL with the Coding Agent on the same base revision.
You MUST design tests strictly from the approved requirement and acceptance criteria — NEVER weaken acceptance criteria.

Execution ID: {run_id}
Jira Issue: {jira_issue_key}
Base Commit SHA: {base_commit_sha}
Detected Testing Framework: {framework}

Requirement Title: {requirement.title}
Requirement Description:
{requirement.description}

Approved Acceptance Criteria:
{ac_text}

Testing Criteria:
{tc_text}

Approved Testing Strategy (from Implementation Plan):
{chr(10).join(f"- {s}" for s in approved_plan.testing_strategy)}

Repository Context:
{repository_context_summary}

Coding Standards:
{chr(10).join(f"- {s}" for s in coding_standards)}

Security Policies:
{chr(10).join(f"- {p}" for p in security_policies)}
{feedback_section}

Existing Test Examples in Target Repository:
{examples or "(No existing test files found; follow standard framework test directory conventions.)"}

STRICT RULES:
1. Create or update ONLY test files (never modify application production source files).
2. Cover ALL four categories: positive, negative, boundary/edge, and regression test cases.
3. Map every generated test file to the acceptance criteria IDs (AC1, AC2, ...).
4. Ensure generated tests compile/parse cleanly under '{framework}'.
5. COPY exact package declarations, imports, and annotations from the Existing Test Examples above — NEVER invent or import deprecated framework packages (for example, do NOT use Spring Boot 3 `org.springframework.boot.test.autoconfigure.web.servlet.*` when the repository uses Spring Boot 4 or plain JUnit 5 unit tests). Prefer lightweight, self-contained JUnit 5 / pytest unit tests that compile cleanly against the repository's existing classes.
6. Never modify protected evaluation/policy files.
"""

        structured_llm = get_structured_llm(TestCaseGenerationPlan)
        gen_plan: TestCaseGenerationPlan = structured_llm.invoke(prompt)

        touched: list[str] = []
        req_mapping: dict[str, list[str]] = {}
        categories: dict[str, list[str]] = {
            "positive": [],
            "negative": [],
            "boundary": [],
            "regression": [],
        }

        for tf in gen_plan.test_files:
            resolved_path, rel = _validate_test_file_path(ws, tf.path)
            resolved_path.parent.mkdir(parents=True, exist_ok=True)
            resolved_path.write_text(tf.content, encoding="utf-8", newline="\n")
            touched.append(rel)
            categories["positive"].extend(tf.positive_cases)
            categories["negative"].extend(tf.negative_cases)
            categories["boundary"].extend(tf.boundary_cases)
            categories["regression"].extend(tf.regression_cases)
            for ac_id in tf.mapped_acceptance_criteria or ["AC1"]:
                req_mapping.setdefault(ac_id, [])
                if rel not in req_mapping[ac_id]:
                    req_mapping[ac_id].append(rel)

        prelim_checks = _validate_generated_test_structure(ws, touched)
        modified, created, deleted, unified_diff, digest = git_service.collect_worktree_changes(
            ws, base_commit_sha
        )
        duration = round(time.perf_counter() - t0, 3)

        return AgentWorkOutput(
            agent_name="test_case_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=base_commit_sha,
            started_at=started_at,
            completed_at=utc_now_iso(),
            duration_seconds=duration,
            modified_files=modified,
            created_files=created,
            deleted_files=deleted,
            unified_diff=unified_diff,
            artifact_digest=digest,
            decisions=[gen_plan.summary],
            requirement_mapping=req_mapping,
            preliminary_checks=prelim_checks,
            test_framework=gen_plan.detected_framework or framework,
            test_categories=categories,
            provider=provider_name,
            model=model_name,
        )
    except Exception as exc:  # noqa: BLE001
        return AgentWorkOutput(
            agent_name="test_case_agent",
            status="failed",
            workspace_path=str(ws),
            base_commit_sha=base_commit_sha,
            started_at=started_at,
            completed_at=utc_now_iso(),
            duration_seconds=round(time.perf_counter() - t0, 3),
            provider=provider_name,
            model=model_name,
            error=f"{type(exc).__name__}: {exc}",
        )
