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
from coding_agent.schemas.planning import ImplementationPlan, RequirementInput, TaskBreakdown


class FileEditInstruction(BaseModel):
    path: str = Field(description="Relative POSIX path inside the target repository workspace")
    action: Literal["modify", "create", "delete"] = "modify"
    content: str = Field(
        default="",
        description="Complete updated file contents for modify/create actions",
    )
    rationale: str = Field(default="", description="Why this file edit satisfies the requirement")
    mapped_acceptance_criteria: list[str] = Field(
        default_factory=list,
        description="List of acceptance criterion labels (e.g., AC1, AC2) satisfied by this edit",
    )


class CodingGenerationPlan(BaseModel):
    summary: str = Field(description="Concise summary of the code implementation")
    decisions: list[str] = Field(
        default_factory=list,
        description="Key engineering and architectural decisions made",
    )
    edits: list[FileEditInstruction] = Field(
        default_factory=list,
        description="Ordered list of source code edits to apply in the target workspace",
    )


def _safe_resolve_in_workspace(workspace: Path, rel_path: str) -> tuple[Path, str]:
    cleaned = rel_path.replace("\\", "/").lstrip("/")
    if not cleaned or cleaned.startswith("..") or "/../" in f"/{cleaned}/":
        raise WorkspaceIsolationError(f"Rejected unsafe relative path '{rel_path}'.")
    if is_protected_file(cleaned):
        raise GovernanceViolationError(
            f"Coding Agent is forbidden from modifying protected file '{cleaned}'."
        )
    resolved = (workspace / cleaned).resolve()
    ws_resolved = workspace.resolve()
    try:
        resolved.relative_to(ws_resolved)
    except ValueError as exc:
        raise WorkspaceIsolationError(
            f"Path '{rel_path}' escapes isolated workspace '{ws_resolved}'."
        ) from exc
    return resolved, cleaned


def _extract_error_file_paths(feedback: list[str] | None) -> list[str]:
    if not feedback:
        return []
    found: list[str] = []
    pattern = re.compile(r"(src/[A-Za-z0-9_./-]+\.(?:java|py|html|sql|xml|properties|ts|js))")
    for line in feedback:
        for match in pattern.findall(line.replace("\\", "/")):
            if match not in found:
                found.append(match)
    return found


def _read_relevant_file_snippets(
    workspace: Path,
    relevant_files: list[str],
    *,
    extra_files: list[str] | None = None,
    max_files: int = 10,
    max_chars_per_file: int = 12000,
) -> str:
    sections: list[str] = []
    candidates: list[str] = []
    for rel in list(extra_files or []) + list(relevant_files):
        norm = rel.replace("\\", "/").lstrip("/")
        if norm and norm not in candidates:
            candidates.append(norm)
    if not candidates:
        # Discover representative source files if KB list wasn't provided
        for ext in ("*.java", "*.py", "*.ts", "*.js", "*.html"):
            for path in sorted(workspace.rglob(ext)):
                rel = path.relative_to(workspace).as_posix()
                if any(part in rel.split("/") for part in (".git", "target", "node_modules", "__pycache__", "test", "tests")):
                    continue
                candidates.append(rel)
                if len(candidates) >= max_files:
                    break
            if len(candidates) >= max_files:
                break

    for rel in candidates[:max_files]:
        target = workspace / rel
        if not target.is_file():
            continue
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(text) > max_chars_per_file:
            text = text[:max_chars_per_file] + "\n... [truncated]"
        sections.append(f"### FILE: {rel}\n```\n{text}\n```")
    return "\n\n".join(sections)


def _read_baseline_snippets(
    git_service: TargetGitService,
    workspace: Path,
    base_commit_sha: str,
    file_paths: list[str],
    *,
    max_files: int = 4,
    max_chars: int = 8000,
) -> str:
    blocks: list[str] = []
    for rel in file_paths[:max_files]:
        proc = git_service._run_git(workspace, ["show", f"{base_commit_sha}:{rel}"], check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            text = proc.stdout
            if len(text) > max_chars:
                text = text[:max_chars] + "\n... [truncated]"
            blocks.append(f"### ORIGINAL BASELINE ({base_commit_sha[:10]}): {rel}\n```\n{text}\n```")
    return "\n\n".join(blocks)


def _run_preliminary_code_checks(workspace: Path, touched_files: list[str]) -> list[str]:
    notes: list[str] = []
    for rel in touched_files:
        path = workspace / rel
        if not path.is_file():
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        secrets = scan_text_for_secrets(content, file_path=rel)
        if secrets:
            raise GovernanceViolationError(
                f"Preliminary secret check failed on '{rel}': {secrets[0]['message']}"
            )
        if path.suffix == ".py":
            try:
                py_compile.compile(str(path), doraise=True)
                notes.append(f"py_compile OK: {rel}")
            except py_compile.PyCompileError as exc:
                notes.append(f"py_compile WARNING ({rel}): {exc.msg}")
        elif path.suffix == ".java":
            if content.count("{") != content.count("}"):
                notes.append(f"java brace balance WARNING: {rel}")
            else:
                notes.append(f"java basic syntax OK: {rel}")
        else:
            notes.append(f"checked: {rel}")
    return notes


def run_coding_agent(
    *,
    run_id: str,
    jira_issue_key: str,
    requirement: RequirementInput,
    approved_plan: ImplementationPlan,
    task_breakdown: TaskBreakdown | None,
    repository_context_summary: str,
    relevant_source_files: list[str],
    coding_standards: list[str],
    security_policies: list[str],
    workspace_path: str | Path,
    base_commit_sha: str,
    git_service: TargetGitService,
    correction_feedback: list[str] | None = None,
) -> AgentWorkOutput:
    """Execute the Coding Agent inside its isolated workspace and persist generated changes."""
    started_at = utc_now_iso()
    t0 = time.perf_counter()
    ws = Path(workspace_path)
    provider_name = settings.llm_provider
    model_name = settings.llm_model

    try:
        error_files = _extract_error_file_paths(correction_feedback)
        snippets = _read_relevant_file_snippets(
            ws,
            relevant_source_files,
            extra_files=error_files,
        )
        baseline_section = ""
        if correction_feedback and error_files:
            baseline_text = _read_baseline_snippets(git_service, ws, base_commit_sha, error_files)
            if baseline_text:
                baseline_section = (
                    "\n\nORIGINAL BASELINE FILES (preserve ALL original imports, annotations, and methods!):\n"
                    + baseline_text
                )
        tasks_text = (
            "\n".join(f"- {t.task_id}: {t.title} — {t.description}" for t in task_breakdown.tasks)
            if task_breakdown
            else "No separate task breakdown."
        )
        ac_text = (
            "\n".join(f"AC{i}: {ac}" for i, ac in enumerate(requirement.acceptance_criteria, start=1))
            or "None specified"
        )
        standards_text = "\n".join(f"- {s}" for s in coding_standards) or "- Follow existing repository conventions"
        security_text = "\n".join(f"- {p}" for p in security_policies) or "- No secrets, no injection risks, preserve authorization checks"
        feedback_section = ""
        if correction_feedback:
            feedback_section = (
                "\n\nCORRECTION FEEDBACK TO RESOLVE (MANDATORY):\n"
                + "\n".join(f"- {item}" for item in correction_feedback)
            )

        prompt = f"""You are an enterprise Senior Software Engineer (Coding Agent) implementing an approved Jira requirement.

Execution ID: {run_id}
Jira Issue: {jira_issue_key}
Base Commit SHA: {base_commit_sha}

Requirement Title: {requirement.title}
Requirement Description:
{requirement.description}

Approved Acceptance Criteria:
{ac_text}

Approved Implementation Plan:
Technical Approach: {approved_plan.technical_approach}
Implementation Steps:
{chr(10).join(f"- {step}" for step in approved_plan.implementation_steps)}

Task Breakdown:
{tasks_text}

Repository Context:
{repository_context_summary}

Coding Standards:
{standards_text}

Applicable Security Policies:
{security_text}
{feedback_section}

Relevant Source Files Currently In Target Repository:
{snippets or "(No source files matched; inspect repository structure carefully.)"}
{baseline_section}

STRICT RULES:
1. Modify or create ONLY application source files (do NOT modify test files; a parallel Test Case Agent owns tests).
2. Return COMPLETE file contents for every modified or created file, and STRICTLY PRESERVE every existing package declaration, import, annotation, field, getter, setter, and method from the original file (never drop existing methods like addVisit/getVisits or invent non-existent packages).
3. Preserve all existing public contracts and behavior not scoped by this requirement.
4. Never embed secrets, API keys, or credentials.
5. Never modify protected evaluation/policy files.
6. Map every edit to the acceptance criterion IDs (AC1, AC2, ...) it satisfies.
"""

        structured_llm = get_structured_llm(CodingGenerationPlan)
        plan_output: CodingGenerationPlan = structured_llm.invoke(prompt)

        touched: list[str] = []
        req_mapping: dict[str, list[str]] = {}
        for edit in plan_output.edits:
            resolved_path, rel = _safe_resolve_in_workspace(ws, edit.path)
            if edit.action == "delete":
                if resolved_path.exists():
                    resolved_path.unlink()
            else:
                resolved_path.parent.mkdir(parents=True, exist_ok=True)
                resolved_path.write_text(edit.content, encoding="utf-8", newline="\n")
            touched.append(rel)
            for ac_id in edit.mapped_acceptance_criteria or ["AC1"]:
                req_mapping.setdefault(ac_id, [])
                if rel not in req_mapping[ac_id]:
                    req_mapping[ac_id].append(rel)

        prelim_checks = _run_preliminary_code_checks(ws, touched)
        modified, created, deleted, unified_diff, digest = git_service.collect_worktree_changes(
            ws, base_commit_sha
        )
        duration = round(time.perf_counter() - t0, 3)

        return AgentWorkOutput(
            agent_name="coding_agent",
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
            decisions=plan_output.decisions or [plan_output.summary],
            requirement_mapping=req_mapping,
            preliminary_checks=prelim_checks,
            provider=provider_name,
            model=model_name,
        )
    except Exception as exc:  # noqa: BLE001
        return AgentWorkOutput(
            agent_name="coding_agent",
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
