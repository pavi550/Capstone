from __future__ import annotations

import io
import re
import time
import zipfile
from datetime import datetime
from typing import Any

import httpx

from coding_agent.config import settings
from coding_agent.core.logging_config import redact_secrets
from coding_agent.integrations.target_git_service import scrub_secrets
from coding_agent.schemas.execution import (
    CICheckRecord,
    CIFailedJobEvidence,
    CIFailureAnalysisRecord,
    CIFailureDetailedClass,
    CIRunRecord,
    ExecutionRunRecord,
    PRReviewRecord,
    PullRequestRecord,
    TargetRepoConfig,
    utc_now_iso,
)

GITHUB_API_BASE = "https://api.github.com"

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CI_FILE_REF_RE = re.compile(
    r"(?:src/(?:main|test)/[A-Za-z0-9_./-]+\.(?:java|kt|py|html|xml|yml|yaml|properties|sql)"
    r"|tests/[A-Za-z0-9_./-]+\.py"
    r"|\b[A-Za-z0-9_/-]+\.(?:java|py|kt)\b)"
)
_CI_CMD_RE = re.compile(
    r"(?:^|\s)((?:\./)?(?:mvnw(?:\.cmd)?|gradlew(?:\.bat)?|mvn|gradle|pytest|python3?\s+-m\s+pytest|ruff|npm\s+test)[^\r\n]{0,180})"
)


def parse_valid_diff_lines(unified_diff: str) -> dict[str, set[int]]:
    """Extract valid right-side line numbers per file from a unified PR diff for inline comments."""
    valid: dict[str, set[int]] = {}
    current_file: str | None = None
    current_line = 0
    for line in unified_diff.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            valid.setdefault(current_file, set())
        elif line.startswith("@@ "):
            match = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if match:
                current_line = int(match.group(1))
        elif current_file is not None:
            if line.startswith("+") and not line.startswith("+++"):
                valid[current_file].add(current_line)
                current_line += 1
            elif line.startswith("-") and not line.startswith("---"):
                continue
            elif line.startswith(" ") or line == "":
                valid[current_file].add(current_line)
                current_line += 1
    return valid


def build_pull_request_body(run: ExecutionRunRecord) -> str:
    """Build the standardized 5-section Pull Request description without exposing secrets."""
    req = run.requirement
    bw = run.branch_workspace
    integ = run.integration_result
    test_ev = run.testing_evidence
    val_ev = run.validation_evidence
    metrics = run.metrics

    ac_lines = (
        "\n".join(f"- {ac}" for ac in req.acceptance_criteria)
        if req.acceptance_criteria
        else "- None specified"
    )
    changed_files = integ.integrated_files if integ else []
    files_md = "\n".join(f"- `{f}`" for f in changed_files) if changed_files else "- None"
    decisions = (run.coding_output.decisions if run.coding_output else []) or [
        "Followed approved implementation plan and repository coding standards."
    ]
    decisions_md = "\n".join(f"- {d}" for d in decisions)
    generated_tests = (test_ev.generated_test_files if test_ev else []) or (
        run.testcase_output.created_files if run.testcase_output else []
    )
    gen_tests_md = "\n".join(f"- `{t}`" for t in generated_tests) if generated_tests else "- None"
    gates_md = (
        "\n".join(
            f"- **{'PASS' if g.passed else 'FAIL'}** `{g.gate_name}`: {g.details}"
            for g in (val_ev.gates if val_ev else [])
        )
        if val_ev and val_ev.gates
        else "- No validation gates recorded."
    )
    trace_md = (
        "\n".join(
            f"- **{k}**: {', '.join(f'`{v}`' for v in vals)}"
            for k, vals in (val_ev.requirement_traceability.items() if val_ev else [])
        )
        if val_ev and val_ev.requirement_traceability
        else "- Traceability attached in run artifacts."
    )

    skip_testing = bool(run.skip_testing or run.skip_testing_and_validation)
    skip_validation = bool(run.skip_validation or run.skip_testing_and_validation)
    diagnostic_banner = ""
    if skip_testing or skip_validation or run.execution_classification != "standard_benchmark":
        skipped_labels: list[str] = []
        if skip_testing:
            skipped_labels.append("Local Testing Agent (Phase 9)")
        if skip_validation:
            skipped_labels.append("Local Validation Agent (Phase 10)")
        skipped_text = " and ".join(skipped_labels) or "Local verification gates"
        diagnostic_banner = (
            f"> **Diagnostic Execution Notice:** {skipped_text} "
            f"{'were' if len(skipped_labels) != 1 else 'was'} temporarily skipped for this run. "
            "**Verification is pending through GitHub CI checks on this Pull Request.** "
            "This run is classified as a `diagnostic` execution and is **not** "
            "a completed research benchmark trial.\n\n"
        )

    if skip_testing:
        testing_section = f"""## Testing Details

- **Local Testing Agent Status:** `SKIPPED` (temporarily disabled for diagnostic workflow verification; **verification pending through GitHub CI**)
- **Generated Test Cases (to be verified by CI):**
{gen_tests_md}"""
    else:
        testing_section = f"""## Testing Details

- **Test Adapter:** `{test_ev.adapter if test_ev else 'not_executed'}`
- **Build Succeeded:** `{test_ev.build_succeeded if test_ev else False}`
- **Execution Results:** {test_ev.passed_tests if test_ev else 0} passed / {test_ev.failed_tests if test_ev else 0} failed / {test_ev.skipped_tests if test_ev else 0} skipped (total: {test_ev.total_tests if test_ev else 0})
- **Generated Tests Executed:** {test_ev.generated_tests_executed if test_ev else 0} ({test_ev.generated_tests_passed if test_ev else 0} passed / {test_ev.generated_tests_failed if test_ev else 0} failed)
- **Evidence Verified:** `{test_ev.evidence_verified if test_ev else False}`
- **Line Coverage:** {f'{test_ev.line_coverage_percent:.1f}%' if test_ev and test_ev.line_coverage_percent is not None else 'Unavailable'}
- **Generated Test Cases:**
{gen_tests_md}"""

    if skip_validation:
        validation_section = """## Validation Details

- **Local Validation Agent Status:** `SKIPPED` (temporarily disabled for diagnostic workflow verification; **verification pending through GitHub CI**)
- **Secret Scanning & Protected-File Restrictions:** `ENFORCED` prior to Git commit
- **Evaluation Criteria Status:** Local functional/quality/security criteria marked `unevaluated` unless independently verified by passing CI checks."""
    else:
        validation_section = f"""## Validation Details

- **Mandatory Pre-Publication Gates Passed:** `{val_ev.mandatory_gates_passed if val_ev else False}`
- **Independent Verification Status:** `{val_ev.independent_verification_status if val_ev else 'unverified'}`
- **Security Findings:** {len(val_ev.security_findings) if val_ev else 0} | **Secret Findings:** {len(val_ev.secret_findings) if val_ev else 0} | **Static Findings:** {len(val_ev.static_findings) if val_ev else 0}

### Guardrail & Gate Results
{gates_md}

### Requirement Traceability
{trace_md}"""

    body = f"""{diagnostic_banner}## Requirement Details

- **Jira Issue Key:** `{run.jira_issue_key}`
- **Jira Issue URL:** {run.jira_issue_url or 'Not configured'}
- **Requirement Summary:** {req.title}

### Approved Acceptance Criteria
{ac_lines}

## Implementation Details

- **Implementation Summary:** {integ.summary if integ else run.approved_plan.technical_approach}
- **Modified / Created Files:**
{files_md}

### Key Design Decisions
{decisions_md}

{testing_section}

{validation_section}

## Execution Details

- **Execution ID:** `{run.run_id}`
- **Execution Classification:** `{run.execution_classification}`
- **Base Commit SHA:** `{bw.base_commit_sha if bw else 'unknown'}`
- **Feature Branch:** `{bw.feature_branch if bw else 'unknown'}`
- **Head Commit SHA:** `{run.current_commit_sha or 'unknown'}`
- **Correction Attempts:** {len(run.correction_history)}
- **Coding Duration:** {metrics.coding_agent_seconds:.2f}s (Parallel Test Case Agent: {metrics.test_case_agent_seconds:.2f}s, Overlap: {metrics.parallel_overlap_seconds:.2f}s)
- **Testing Duration:** {'SKIPPED' if run.skip_testing_and_validation else f'{metrics.testing_seconds:.2f}s'}
- **Validation Duration:** {'SKIPPED' if run.skip_testing_and_validation else f'{metrics.validation_seconds:.2f}s'}
"""
    return scrub_secrets(body)


def _parse_iso_seconds(start_iso: str | None, end_iso: str | None) -> float | None:
    if not start_iso or not end_iso:
        return None
    try:
        s = datetime.fromisoformat(start_iso)
        e = datetime.fromisoformat(end_iso)
        return round(max((e - s).total_seconds(), 0.0), 3)
    except ValueError:
        return None


def _categorize_check(name: str) -> str:
    lower = name.lower()
    if any(k in lower for k in ("secret", "gitleaks", "trufflehog")):
        return "secret_scanning"
    if any(k in lower for k in ("bandit", "codeql", "sast", "security", "semgrep")):
        return "sast_security"
    if any(k in lower for k in ("owasp", "dependency", "trivy", "dependabot", "vuln")):
        return "dependency_vulnerability"
    if any(k in lower for k in ("ruff", "lint", "checkstyle", "eslint", "pmd", "spotbugs", "format")):
        return "code_quality_lint"
    if any(k in lower for k in ("mypy", "pyright", "typecheck", "tsc")):
        return "static_type_checking"
    if any(k in lower for k in ("coverage", "jacoco")):
        return "code_coverage"
    if any(k in lower for k in ("acceptance", "evaluator", "trusted")):
        return "independent_evaluator"
    if any(k in lower for k in ("integration", "failsafe", "e2e")):
        return "integration_testing"
    if any(k in lower for k in ("test", "pytest", "junit", "surefire", "regression")):
        return "unit_regression_testing"
    if any(k in lower for k in ("build", "compile", "maven", "gradle", "package")):
        return "application_build"
    if any(k in lower for k in ("guardrail", "policy", "contract", "traceability")):
        return "guardrail_policy"
    return "general"


def classify_ci_failure(
    checks: list[CICheckRecord],
    logs_excerpt: str = "",
) -> tuple[str, str]:
    """Classify CI failure into (classification, responsible_agent).

    Separates infrastructure / credential / permission failures from correctable code or test defects.
    """
    combined = (
        " ".join(f"{c.check_name} {c.failure_summary}" for c in checks if c.conclusion not in {"success", None})
        + " "
        + logs_excerpt
    ).lower()

    if any(k in combined for k in ("missing credential", "token expired", "401 unauthorized", "bad credentials", "api_key")):
        return "missing_credentials", "coding_agent"
    if any(k in combined for k in ("403 forbidden", "resource not accessible", "permission denied", "insufficient permissions")):
        return "permission_error", "coding_agent"
    if any(
        k in combined
        for k in (
            "runner lost communication",
            "could not resolve host",
            "could not resolve dependencies",
            "non-resolvable parent pom",
            "unknownhostexception",
            "failed to transfer",
            "maven-enforcer",
            "java_home",
            "network is unreachable",
            "connection timed out",
            "502 bad gateway",
            "503 service unavailable",
            "no space left on device",
            "docker daemon",
            "runner configuration",
        )
    ):
        return "infrastructure_error", "coding_agent"
    if any(k in combined for k in ("protected file", "policy violation", "guardrail", "secret detected")):
        return "policy_violation", "coding_agent"
    if any(
        k in combined
        for k in (
            "src/test/",
            "default-testcompile",
            "testcompile",
            "compiletestjava",
            "tests/test_",
            "unclosed string literal",
            "test syntax",
            "test_case",
            "fixture not found",
            "collection error in test",
            "generated test",
        )
    ):
        return "test_defect", "test_case_agent"
    return "implementation_defect", "coding_agent"


def extract_bounded_ci_log(raw_payload: bytes | str, *, max_chars: int = 8000) -> str:
    """Safely extract, sanitize, and redact bounded text from raw CI logs or ZIP archives.

    Treats all CI log bytes as untrusted data: never writes to disk, never executes commands,
    guards against ZIP bombs, strips ANSI codes, and redacts credentials.
    """
    text_chunks: list[str] = []
    if isinstance(raw_payload, bytes):
        buf = io.BytesIO(raw_payload)
        if zipfile.is_zipfile(buf):
            buf.seek(0)
            with zipfile.ZipFile(buf) as zf:
                members = [m for m in zf.infolist() if not m.is_dir()][:12]
                for info in members:
                    if info.file_size > 5 * 1024 * 1024:
                        # Skip oversized entries to guard against zip bombs
                        continue
                    with zf.open(info, "r") as fh:
                        member_bytes = fh.read(512 * 1024)
                    text_chunks.append(
                        f"--- {info.filename} ---\n"
                        + member_bytes.decode("utf-8", errors="replace")
                    )
        else:
            text_chunks.append(raw_payload[: 1024 * 1024].decode("utf-8", errors="replace"))
    else:
        text_chunks.append(str(raw_payload))

    combined = _ANSI_ESCAPE_RE.sub("", "\n".join(text_chunks))
    sanitized = redact_secrets(scrub_secrets(combined))
    lines = sanitized.splitlines()

    # Prioritize high-signal error/failure/compile lines + recent tail within max_chars
    priority_tokens = (
        "[error]",
        "error:",
        "failed",
        "failure",
        "exception",
        "assertion",
        "compilation",
        "traceback",
        "syntaxerror",
        "unclosed",
        "cannot find symbol",
        "tests run:",
        "bandit",
        "ruff",
        "checkstyle",
        "spotbugs",
        "violation",
    )
    high_signal: list[str] = []
    for ln in lines:
        low = ln.lower()
        if any(tok in low for tok in priority_tokens):
            high_signal.append(ln[:400])
            if len(high_signal) >= 80:
                break

    tail_lines = [ln[:400] for ln in lines[-60:]]
    merged = "\n".join(high_signal) + ("\n--- Tail ---\n" if high_signal else "") + "\n".join(tail_lines)
    if len(merged) > max_chars:
        merged = merged[-max_chars:]
    return merged.strip()


def parse_ci_log_signals(log_text: str) -> dict[str, Any]:
    """Deterministically extract commands, compiler errors, failed tests, traces, and file refs."""
    failed_command = ""
    compiler_errors: list[str] = []
    failed_tests: list[str] = []
    stack_traces: list[str] = []
    error_messages: list[str] = []
    affected_files: list[str] = []

    lines = log_text.splitlines()
    for idx, line in enumerate(lines):
        stripped = line.strip()
        low = stripped.lower()
        if not stripped:
            continue

        if not failed_command:
            cmd_match = _CI_CMD_RE.search(stripped)
            if cmd_match:
                failed_command = cmd_match.group(1).strip()[:200]

        if (
            any(
                tok in low
                for tok in (
                    "compilation error",
                    "compilation failure",
                    "unclosed string literal",
                    "cannot find symbol",
                    ": error:",
                    "syntaxerror",
                    "indentationerror",
                )
            )
            and stripped not in compiler_errors
            and len(compiler_errors) < 15
        ):
            compiler_errors.append(stripped[:300])

        if (
            any(
                tok in low
                for tok in (
                    "failed tests:",
                    "assertionfailederror",
                    "assertionerror",
                    "failed ",
                    "tests run:",
                    "<<< failure!",
                    "<<< error!",
                )
            )
            and stripped not in failed_tests
            and len(failed_tests) < 20
        ):
            failed_tests.append(stripped[:300])

        if (
            stripped.startswith(("Traceback (most recent", "Caused by:", "at org.", "at com."))
            or "Exception:" in stripped
        ):
            trace_block = "\n".join(lines[idx : min(len(lines), idx + 8)])[:800]
            if trace_block not in stack_traces and len(stack_traces) < 6:
                stack_traces.append(trace_block)

        if (
            "[error]" in low
            or stripped.startswith(("E   ", "FAILURE:", "ERROR:"))
            or "assertionerror" in low
            or "error:" in low
        ) and stripped not in error_messages and len(error_messages) < 20:
            error_messages.append(stripped[:300])

        for fmatch in _CI_FILE_REF_RE.findall(stripped.replace("\\", "/")):
            norm = fmatch.lstrip("/")
            if norm not in affected_files and not norm.startswith("target/") and len(affected_files) < 20:
                affected_files.append(norm)

    return {
        "failed_command": failed_command,
        "compiler_errors": compiler_errors,
        "failed_tests": failed_tests,
        "stack_traces": stack_traces,
        "error_messages": error_messages,
        "affected_files": affected_files,
    }


def analyse_ci_failure(
    *,
    ci_record: CIRunRecord | None,
    failed_jobs: list[CIFailedJobEvidence] | None = None,
    commit_sha: str = "",
    repository: str = "",
    pr_number: int | None = None,
    generated_test_files: list[str] | None = None,
) -> CIFailureAnalysisRecord:
    """Deterministic-first 16-category CI failure root-cause analysis and responsible agent routing."""
    t0 = time.perf_counter()
    jobs = list(failed_jobs or [])
    checks = list(ci_record.checks) if ci_record else []
    failed_check_names = [
        c.check_name
        for c in checks
        if c.mandatory and (c.status in {"missing", "cancelled"} or c.conclusion not in {"success", None})
    ]
    gen_files_lower = [f.replace("\\", "/").lower() for f in (generated_test_files or [])]

    log_parts: list[str] = []
    if ci_record and ci_record.workflow_logs_excerpt:
        log_parts.append(ci_record.workflow_logs_excerpt)
    for c in checks:
        if c.failure_summary:
            log_parts.append(f"[{c.check_name}] {c.failure_summary}")
    for j in jobs:
        if j.log_excerpt:
            log_parts.append(f"[job:{j.job_name} step:{j.failed_step_name or '-'}]\n{j.log_excerpt}")
        elif j.error_messages:
            log_parts.append("\n".join(j.error_messages))

    combined_raw = redact_secrets(scrub_secrets("\n".join(log_parts)))
    signals = parse_ci_log_signals(combined_raw)
    affected_files = list(dict.fromkeys(
        [f for j in jobs for f in j.affected_files] + signals["affected_files"]
    ))[:20]

    # Exclude noisy Maven [INFO] lines when inspecting compile/test markers
    non_info = "\n".join(
        ln for ln in combined_raw.splitlines() if not ln.lstrip().startswith("[INFO]")
    )
    low = combined_raw.lower()
    scope = non_info.lower()

    classification: CIFailureDetailedClass = "unknown_failure"
    responsible: str = "coding_agent"
    human_needed = False
    human_reason = ""
    root_cause = ""
    proposed = ""

    # 1. Authentication & Policy (never bypass; always require human intervention)
    if any(
        tok in low
        for tok in (
            "401 unauthorized",
            "bad credentials",
            "authentication failed",
            "token expired",
            "missing github_token",
            "resource not accessible by integration",
            "403 forbidden",
            "permission denied",
        )
    ):
        classification = "authentication_failure"
        responsible = "human"
        human_needed = True
        human_reason = "GitHub/CI authentication or permission error requires operator credential review."
        root_cause = "CI failed due to missing or insufficient credentials/permissions."
        proposed = "Verify repository token scopes and GitHub Actions workflow permissions; do not modify code."
    elif any(
        tok in low
        for tok in (
            "policy violation",
            "protected file",
            "branch protection",
            "secret detected",
            "gitleaks",
            "trufflehog",
            "secret scanning",
        )
    ):
        classification = "policy_violation"
        responsible = "human"
        human_needed = True
        human_reason = "Mandatory security or governance policy violation requires human review."
        root_cause = "CI blocked by secret scanning, protected-file, or branch-protection policy."
        proposed = "Inspect flagged policy/secret findings and resolve without disabling mandatory policies."
    # 2. Infrastructure, Runner & Network Timeouts (CI Agent handles retry without code changes)
    elif any(
        tok in low
        for tok in (
            "runner lost communication",
            "no hosted runner",
            "runner has received a shutdown",
            "runner unavailable",
            "the job was not acquired by runner",
        )
    ):
        classification = "runner_unavailable"
        responsible = "ci_agent"
        root_cause = "GitHub Actions runner became unavailable or lost communication."
        proposed = "Use 'Retry CI Only' to re-run failed jobs without modifying application or test code."
    elif any(
        tok in low
        for tok in (
            "timed out",
            "timeout exceeded",
            "connection timed out",
            "read timed out",
            "504 gateway timeout",
            "cancelled after",
        )
    ):
        classification = "network_timeout"
        responsible = "ci_agent"
        root_cause = "CI workflow or network request timed out."
        proposed = "Use 'Retry CI Only' for transient timeout; investigate slow tests if timeout recurs."
    elif any(
        tok in low
        for tok in (
            "503 service unavailable",
            "502 bad gateway",
            "rate limit",
            "unknownhostexception",
            "could not resolve host",
            "connection reset",
            "no space left on device",
            "internal server error",
            "service unavailable",
        )
    ):
        classification = "infrastructure_failure"
        responsible = "ci_agent"
        root_cause = "Transient CI infrastructure or external service failure."
        proposed = "Use 'Retry CI Only' to re-run failed CI jobs without modifying code."
    # 3. Workflow Configuration Failure
    elif any(
        tok in low
        for tok in (
            "invalid workflow file",
            "error in .github/workflows",
            "unrecognized named-value",
            "unable to resolve action",
        )
    ):
        classification = "configuration_failure"
        responsible = "human"
        human_needed = True
        human_reason = "Workflow YAML configuration failure cannot be bypassed by modifying trusted CI definitions."
        root_cause = "GitHub Actions workflow configuration is invalid or references an unavailable action."
        proposed = "Review workflow YAML configuration with a human maintainer."
    # 4. Security Scan Failure (SAST / Bandit / OWASP)
    elif any(
        tok in low
        for tok in (
            "bandit",
            "owasp",
            "codeql",
            "sast",
            "high severity vulnerability",
            "sql injection",
            "cwe-",
            "cve-",
        )
    ):
        classification = "security_failure"
        responsible = "coding_agent"
        root_cause = "Security scanner reported a vulnerability in application code."
        proposed = "Route to Coding Agent to remediate the security finding without suppressing scanner rules."
    # 5. Formatting Failure
    elif any(
        tok in low
        for tok in (
            "spring-javaformat:validate",
            "formatting violations",
            "spotlesscheck",
            "would reformat",
            "black --check",
            "prettier --check",
        )
    ):
        classification = "formatting_failure"
        responsible = "coding_agent"
        root_cause = "Code formatting check failed in CI."
        proposed = "Apply repository formatter / fix code style on the existing feature branch and re-verify."
    # 6. Lint Failure
    elif any(
        tok in low
        for tok in (
            "ruff check",
            "flake8",
            "checkstyle",
            "pmd violation",
            "spotbugs",
            "eslint",
            "lint failed",
        )
    ):
        classification = "lint_failure"
        responsible = (
            "test_case_agent"
            if affected_files and all(
                f.startswith(("src/test/", "tests/")) for f in affected_files
            )
            else "coding_agent"
        )
        root_cause = "Static lint check reported style or quality violations."
        proposed = f"Route to {responsible} to resolve reported lint diagnostics."
    # 7. Coverage Threshold Failure
    elif any(
        tok in low
        for tok in (
            "jacoco:check",
            "coverage threshold",
            "fail-under",
            "line coverage",
            "branch coverage",
        )
    ):
        classification = "coverage_failure"
        responsible = "test_case_agent"
        root_cause = "Code coverage fell below the repository's mandatory threshold."
        proposed = "Route to Test Case Agent to add meaningful unit/edge tests without lowering thresholds."
    # 8. Dependency Resolution Failure
    elif any(
        tok in low
        for tok in (
            "could not resolve dependencies",
            "failed to collect dependencies",
            "modulenotfounderror",
            "noclassdeffounderror",
            "non-resolvable parent pom",
            "failed to read artifact descriptor",
        )
    ):
        classification = "dependency_failure"
        responsible = "ci_agent" if "could not transfer" in low or "repository" in low else "coding_agent"
        root_cause = "Required build or runtime dependency could not be resolved."
        proposed = (
            "Retry CI if artifact registry had a transient outage; otherwise inspect imports/dependencies."
        )
    # 9. Test Defects (generated test syntax, imports, fixtures, setup, testCompile)
    elif any(
        tok in scope
        for tok in (
            "default-testcompile",
            ":testcompile",
            "compiletestjava",
            "src/test/",
            "tests/test_",
            "unclosed string literal",
            "fixture '",
            "fixture not found",
            "collection error in test",
            "test syntax",
            "generated test",
            "typeerror: test_",
            "unexpected keyword argument",
            "mock",
        )
    ) or any(gf in scope for gf in gen_files_lower if gf):
        # Distinguish assertion failure in a test file from test compile/setup defect
        if (
            any(tok in scope for tok in ("assertionerror", "assertionfailederror", "expected:", "<<< failure!"))
            and not any(tok in scope for tok in ("compile", "syntaxerror", "unclosed", "cannot find symbol", "importerror", "fixture '", "unexpected keyword argument"))
        ):
            classification = "assertion_failure"
            responsible = "coding_agent"
            root_cause = "Test assertion failed during CI execution (defaulting to application verification to protect trusted acceptance tests)."
            proposed = "Route to Coding Agent to verify implementation against approved acceptance criteria."
        else:
            classification = "test_defect"
            responsible = "test_case_agent"
            root_cause = "Generated or test-suite compilation, import, setup, or fixture defect detected in CI."
            proposed = "Route to Test Case Agent to repair failing test syntax/imports/setup while preserving acceptance criteria."
    # 10. Production Compilation Error
    elif any(
        tok in scope
        for tok in (
            "default-compile",
            "compilejava",
            "compilation error",
            "compilation failure",
            "cannot find symbol",
            "syntaxerror",
            "indentationerror",
        )
    ):
        classification = "compilation_error"
        responsible = "coding_agent"
        root_cause = "Production source compilation failed in CI."
        proposed = "Route to Coding Agent with compiler file/line errors to fix production code."
    # 11. Assertion Failure (ambiguous -> default coding_agent to protect trusted acceptance tests)
    elif any(
        tok in scope
        for tok in (
            "assertionfailederror",
            "assertionerror",
            "expected:",
            "<<< failure!",
            "failed tests:",
        )
    ):
        classification = "assertion_failure"
        responsible = "coding_agent"
        root_cause = "CI test suite reported assertion failures against expected behavior."
        proposed = "Route to Coding Agent to align application behavior with approved acceptance criteria."
    # 12. General Code Defect
    elif any(
        tok in scope
        for tok in (
            "src/main/",
            "nullpointerexception",
            "illegalstateexception",
            "runtimeexception",
            "traceback",
            "500 internal server error",
        )
    ):
        classification = "code_defect"
        responsible = "coding_agent"
        root_cause = "Application runtime error or functional regression detected during CI."
        proposed = "Route to Coding Agent to fix the failing application code path."
    # 13. Fallback / Unknown
    else:
        classification = "unknown_failure"
        if not combined_raw.strip():
            responsible = "human"
            human_needed = True
            human_reason = "No CI failure logs or check summaries were available for root-cause analysis."
            root_cause = "CI failed without retrievable job logs or error diagnostics."
            proposed = "Inspect the workflow run directly on GitHub or supply additional remediation instructions."
        else:
            responsible = "coding_agent"
            root_cause = "CI failed with unrecognized error output."
            proposed = "Review extracted CI log excerpt and route focused correction to Coding Agent."

    if signals["compiler_errors"]:
        root_cause = f"{root_cause} Key error: {signals['compiler_errors'][0][:220]}"
    elif signals["failed_tests"]:
        root_cause = f"{root_cause} Failing test: {signals['failed_tests'][0][:220]}"
    elif signals["error_messages"]:
        root_cause = f"{root_cause} Signal: {signals['error_messages'][0][:220]}"

    wf_name = (
        (jobs[0].workflow_name if jobs else "")
        or (checks[0].workflow_name if checks else "")
        or "GitHub Actions"
    )
    return CIFailureAnalysisRecord(
        commit_sha=commit_sha or (ci_record.commit_sha if ci_record else ""),
        repository=repository or (ci_record.repository if ci_record else ""),
        pr_number=pr_number if pr_number is not None else (ci_record.pr_number if ci_record else None),
        workflow_name=wf_name,
        workflow_run_id=(
            (jobs[0].workflow_run_id if jobs and jobs[0].workflow_run_id else None)
            or (ci_record.workflow_run_id if ci_record else None)
        ),
        workflow_run_url=ci_record.workflow_run_url if ci_record else None,
        run_attempt=(
            (jobs[0].run_attempt if jobs else 1)
            or (ci_record.run_attempt if ci_record else 1)
        ),
        failed_checks=failed_check_names,
        failed_jobs=jobs,
        failure_classification=classification,
        responsible_agent=responsible,  # type: ignore[arg-type]
        root_cause_summary=redact_secrets(root_cause)[:600],
        proposed_correction_approach=proposed,
        affected_files=affected_files,
        supporting_log_excerpt=extract_bounded_ci_log(combined_raw, max_chars=5000) if combined_raw else "",
        human_intervention_required=human_needed,
        human_intervention_reason=human_reason,
        analysis_duration_seconds=round(time.perf_counter() - t0, 3),
        ai_assisted=False,
    )


def evaluate_ci_check_records(
    *,
    checks: list[CICheckRecord],
    commit_sha: str,
    repository: str = "",
    pr_number: int | None = None,
    base_commit_sha: str = "",
    required_check_names: list[str] | None = None,
    permitted_skipped_checks: list[str] | None = None,
    workflow_run_id: str | None = None,
    workflow_run_url: str | None = None,
    attempt_number: int = 1,
    mode: str = "github_actions",
    logs_excerpt: str = "",
) -> CIRunRecord:
    """Evaluate per-check CI observations against mandatory policy and exact revision binding."""
    required = [n.strip() for n in (required_check_names or []) if n.strip()]
    required_lower = {n.lower() for n in required}
    permitted_skipped = {n.strip().lower() for n in (permitted_skipped_checks or []) if n.strip()}

    # Filter strictly to checks belonging to the exact target commit SHA
    revision_checks: list[CICheckRecord] = []
    for chk in checks:
        if chk.commit_sha and commit_sha and chk.commit_sha != commit_sha:
            continue
        is_mandatory = (
            (chk.check_name.lower() in required_lower)
            if required_lower
            else chk.mandatory
        )
        revision_checks.append(chk.model_copy(update={"mandatory": is_mandatory}))

    observed_lower = {c.check_name.lower() for c in revision_checks}
    missing_mandatory = [name for name in required if name.lower() not in observed_lower]
    for missing_name in missing_mandatory:
        revision_checks.append(
            CICheckRecord(
                check_name=missing_name,
                workflow_name="required_policy",
                category=_categorize_check(missing_name),
                mandatory=True,
                status="missing",
                conclusion=None,
                commit_sha=commit_sha,
                failure_summary=f"Mandatory check '{missing_name}' has not reported for commit {commit_sha[:10]}.",
            )
        )

    passed = failed = running = queued = skipped = cancelled = 0
    mandatory_failed = False
    mandatory_incomplete = bool(missing_mandatory)
    exec_durations: list[float] = []
    queue_durations: list[float] = []

    for chk in revision_checks:
        if chk.duration_seconds is not None:
            exec_durations.append(chk.duration_seconds)
        q_dur = _parse_iso_seconds(chk.queued_at, chk.started_at)
        if q_dur is not None:
            queue_durations.append(q_dur)

        if chk.status == "missing":
            continue
        if chk.status == "queued":
            queued += 1
            if chk.mandatory:
                mandatory_incomplete = True
            continue
        if chk.status in {"in_progress", "running"}:
            running += 1
            if chk.mandatory:
                mandatory_incomplete = True
            continue
        if chk.status == "cancelled" or chk.conclusion == "cancelled":
            cancelled += 1
            if chk.mandatory:
                mandatory_failed = True
            continue

        # Completed check
        concl = (chk.conclusion or "").lower()
        if concl == "success":
            passed += 1
        elif concl in {"skipped", "neutral"}:
            skipped += 1
            if chk.mandatory and chk.check_name.lower() not in permitted_skipped:
                mandatory_failed = True
        else:
            failed += 1
            if chk.mandatory:
                mandatory_failed = True

    if not revision_checks:
        overall = "queued"
        mandatory_passed = False
        summary = "No CI checks reported yet for this PR revision (never treated as passed)."
        failure_cls = "none"
    elif mandatory_failed:
        overall = "failed"
        mandatory_passed = False
        failure_cls, _ = classify_ci_failure(revision_checks, logs_excerpt)
        summary = (
            f"Mandatory CI gate FAILED ({failed} failed, {cancelled} cancelled, "
            f"classification={failure_cls})."
        )
    elif mandatory_incomplete:
        overall = "running" if running > 0 else ("queued" if queued > 0 else "pending")
        mandatory_passed = False
        failure_cls = "none"
        summary = (
            f"CI checks incomplete ({running} running, {queued} queued, "
            f"{len(missing_mandatory)} missing mandatory)."
        )
    else:
        overall = "local_verified" if mode == "local_independent_policy" else "passed"
        mandatory_passed = True
        failure_cls = "none"
        summary = (
            f"All applicable mandatory CI checks passed ({passed}/{len(revision_checks)} passed) "
            f"for commit {commit_sha[:10]}."
        )

    return CIRunRecord(
        status=overall,  # type: ignore[arg-type]
        mode=mode,  # type: ignore[arg-type]
        repository=repository,
        pr_number=pr_number,
        workflow_run_id=workflow_run_id,
        workflow_run_url=workflow_run_url,
        attempt_number=attempt_number,
        commit_sha=commit_sha,
        base_commit_sha=base_commit_sha,
        build_status=overall,
        test_status=overall,
        security_status=overall,
        total_checks=len(revision_checks),
        passed_checks=passed,
        failed_checks=failed,
        running_checks=running,
        queued_checks=queued,
        missing_mandatory_checks=missing_mandatory,
        skipped_checks=skipped,
        cancelled_checks=cancelled,
        required_check_names=required,
        permitted_skipped_checks=sorted(permitted_skipped),
        checks=revision_checks,
        failure_classification=failure_cls,  # type: ignore[arg-type]
        workflow_logs_excerpt=scrub_secrets(logs_excerpt[-4000:]) if logs_excerpt else "",
        queue_seconds=round(max(queue_durations), 3) if queue_durations else None,
        execution_seconds=round(sum(exec_durations), 3) if exec_durations else None,
        mandatory_passed=mandatory_passed,
        stale=False,
        summary=summary,
    )


class GitHubPRService:
    """Authorized GitHub Pull Request, CI status, and AI review comment integration."""

    def __init__(self, *, token: str | None = None, timeout: float = 30.0) -> None:
        self._token = (token if token is not None else settings.github_token).strip()
        self._timeout = timeout

    @property
    def is_configured(self) -> bool:
        return bool(self._token)

    def _headers(self, accept: str = "application/vnd.github+json") -> dict[str, str]:
        if not self._token:
            raise RuntimeError("GITHUB_TOKEN is not configured for GitHub Pull Request operations.")
        return {
            "Accept": accept,
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "Enterprise-SDLC-Agent",
        }

    def _repo_slug(self, target_cfg: TargetRepoConfig) -> str:
        if not target_cfg.github_owner or not target_cfg.github_repo:
            raise ValueError(
                "Target repository GitHub owner and repository name must be configured "
                "(TARGET_REPO_OWNER / TARGET_REPO_NAME or TARGET_REPO_URL)."
            )
        return f"{target_cfg.github_owner}/{target_cfg.github_repo}"

    def create_or_update_pull_request(
        self,
        *,
        run: ExecutionRunRecord,
        policy_enabled: bool,
        user_authorized: bool,
    ) -> PullRequestRecord:
        bw = run.branch_workspace
        if bw is None:
            raise RuntimeError("Branch workspace is required before creating or updating a pull request.")
        body = build_pull_request_body(run)
        clean_summary = run.requirement.title.strip()
        if clean_summary.upper().startswith(f"{run.jira_issue_key.upper()}:"):
            clean_summary = clean_summary.split(":", 1)[1].strip()
        title = run.target_repo.pr_title_template.format(
            jira_issue_key=run.jira_issue_key,
            summary=clean_summary or "Automated implementation",
        ).strip()

        if not policy_enabled:
            return PullRequestRecord(
                created=False,
                repository=f"{run.target_repo.github_owner}/{run.target_repo.github_repo}".strip("/"),
                title=title,
                base_branch=bw.base_branch,
                base_commit_sha=bw.base_commit_sha,
                head_branch=bw.feature_branch,
                head_commit_sha=run.current_commit_sha or "",
                status="blocked_policy",
                body_markdown=body,
                blocking_reason=(
                    "Pull Request creation is disabled by policy (ALLOW_GITHUB_PR_CREATION=false)."
                ),
            )
        if not user_authorized:
            return PullRequestRecord(
                created=False,
                repository=f"{run.target_repo.github_owner}/{run.target_repo.github_repo}".strip("/"),
                title=title,
                base_branch=bw.base_branch,
                base_commit_sha=bw.base_commit_sha,
                head_branch=bw.feature_branch,
                head_commit_sha=run.current_commit_sha or "",
                status="awaiting_authorization",
                body_markdown=body,
                blocking_reason="Explicit user authorization is required before creating a Pull Request.",
            )
        if not self.is_configured:
            return PullRequestRecord(
                created=False,
                repository=f"{run.target_repo.github_owner}/{run.target_repo.github_repo}".strip("/"),
                title=title,
                base_branch=bw.base_branch,
                base_commit_sha=bw.base_commit_sha,
                head_branch=bw.feature_branch,
                head_commit_sha=run.current_commit_sha or "",
                status="missing_credentials",
                body_markdown=body,
                blocking_reason="GITHUB_TOKEN is not configured.",
            )

        slug = self._repo_slug(run.target_repo)
        with httpx.Client(timeout=self._timeout) as client:
            # Reuse existing open PR for same head branch + base branch (never create duplicates)
            existing_resp = client.get(
                f"{GITHUB_API_BASE}/repos/{slug}/pulls",
                headers=self._headers(),
                params={
                    "state": "open",
                    "head": f"{run.target_repo.github_owner}:{bw.feature_branch}",
                    "base": bw.base_branch,
                },
            )
            existing_resp.raise_for_status()
            existing = existing_resp.json()
            if existing:
                pr = existing[0]
                pr_number = int(pr["number"])
                patch_resp = client.patch(
                    f"{GITHUB_API_BASE}/repos/{slug}/pulls/{pr_number}",
                    headers=self._headers(),
                    json={"title": title, "body": body},
                )
                patch_resp.raise_for_status()
                updated = patch_resp.json()
                return PullRequestRecord(
                    created=True,
                    reused_existing=True,
                    pr_number=pr_number,
                    pr_url=updated.get("html_url"),
                    repository=slug,
                    title=updated.get("title", title),
                    base_branch=bw.base_branch,
                    base_commit_sha=updated.get("base", {}).get("sha", bw.base_commit_sha),
                    head_branch=bw.feature_branch,
                    head_commit_sha=updated.get("head", {}).get("sha", run.current_commit_sha or ""),
                    status=updated.get("state", "open"),
                    created_at=updated.get("created_at"),
                    updated_at=updated.get("updated_at") or utc_now_iso(),
                    body_markdown=body,
                )

            create_resp = client.post(
                f"{GITHUB_API_BASE}/repos/{slug}/pulls",
                headers=self._headers(),
                json={
                    "title": title,
                    "head": bw.feature_branch,
                    "base": bw.base_branch,
                    "body": body,
                    "draft": run.target_repo.draft_pr,
                },
            )
            create_resp.raise_for_status()
            created = create_resp.json()
            return PullRequestRecord(
                created=True,
                reused_existing=False,
                pr_number=int(created["number"]),
                pr_url=created.get("html_url"),
                repository=slug,
                title=created.get("title", title),
                base_branch=bw.base_branch,
                base_commit_sha=created.get("base", {}).get("sha", bw.base_commit_sha),
                head_branch=bw.feature_branch,
                head_commit_sha=created.get("head", {}).get("sha", run.current_commit_sha or ""),
                status=created.get("state", "open"),
                created_at=created.get("created_at") or utc_now_iso(),
                updated_at=created.get("updated_at") or utc_now_iso(),
                body_markdown=body,
            )

    def fetch_live_pr_state(
        self,
        *,
        target_cfg: TargetRepoConfig,
        pr_number: int,
    ) -> dict[str, Any]:
        """Retrieve exact published PR revision, changed files, commits, and unified diff."""
        slug = self._repo_slug(target_cfg)
        with httpx.Client(timeout=self._timeout) as client:
            pr_resp = client.get(
                f"{GITHUB_API_BASE}/repos/{slug}/pulls/{pr_number}",
                headers=self._headers(),
            )
            pr_resp.raise_for_status()
            pr_data = pr_resp.json()

            diff_resp = client.get(
                f"{GITHUB_API_BASE}/repos/{slug}/pulls/{pr_number}",
                headers=self._headers(accept="application/vnd.github.v3.diff"),
            )
            diff_resp.raise_for_status()

            files_resp = client.get(
                f"{GITHUB_API_BASE}/repos/{slug}/pulls/{pr_number}/files",
                headers=self._headers(),
            )
            files_resp.raise_for_status()

            commits_resp = client.get(
                f"{GITHUB_API_BASE}/repos/{slug}/pulls/{pr_number}/commits",
                headers=self._headers(),
            )
            commits_resp.raise_for_status()

            return {
                "pr_number": pr_number,
                "pr_url": pr_data.get("html_url"),
                "state": pr_data.get("state"),
                "head_commit_sha": pr_data.get("head", {}).get("sha", ""),
                "base_commit_sha": pr_data.get("base", {}).get("sha", ""),
                "unified_diff": diff_resp.text,
                "files": [f.get("filename", "") for f in files_resp.json()],
                "commits": [
                    {
                        "sha": c.get("sha", ""),
                        "message": (c.get("commit", {}) or {}).get("message", ""),
                    }
                    for c in commits_resp.json()
                ],
            }

    def inspect_ci_checks(
        self,
        *,
        target_cfg: TargetRepoConfig,
        head_commit_sha: str,
        pr_number: int | None = None,
        base_commit_sha: str = "",
        required_check_names: list[str] | None = None,
        permitted_skipped_checks: list[str] | None = None,
        attempt_number: int = 1,
    ) -> CIRunRecord:
        """Discover PR-triggered GitHub Check Runs & Actions runs for the exact commit SHA."""
        slug = self._repo_slug(target_cfg)
        with httpx.Client(timeout=self._timeout) as client:
            cr_resp = client.get(
                f"{GITHUB_API_BASE}/repos/{slug}/commits/{head_commit_sha}/check-runs",
                headers=self._headers(),
            )
            cr_resp.raise_for_status()
            check_runs = cr_resp.json().get("check_runs", []) or []

            wf_resp = client.get(
                f"{GITHUB_API_BASE}/repos/{slug}/actions/runs",
                headers=self._headers(),
                params={"head_sha": head_commit_sha, "per_page": 20},
            )
            wf_runs = wf_resp.json().get("workflow_runs", []) if wf_resp.status_code == 200 else []

        wf_by_id: dict[str, dict[str, Any]] = {}
        first_wf_id: str | None = None
        first_wf_url: str | None = None
        for wf in wf_runs:
            wid = str(wf.get("id", ""))
            if wid:
                wf_by_id[wid] = wf
                if first_wf_id is None:
                    first_wf_id = wid
                    first_wf_url = wf.get("html_url")

        records: list[CICheckRecord] = []
        logs_snippets: list[str] = []
        for cr in check_runs:
            cr_sha = str(cr.get("head_sha") or head_commit_sha)
            if cr_sha != head_commit_sha:
                continue
            status_raw = str(cr.get("status") or "queued").lower()
            mapped_status = "running" if status_raw == "in_progress" else status_raw
            if mapped_status not in {"queued", "in_progress", "running", "completed", "missing", "cancelled"}:
                mapped_status = "queued"
            conclusion = cr.get("conclusion")
            output_obj = cr.get("output") or {}
            fail_summary = ""
            if conclusion and conclusion not in {"success", "neutral", "skipped"}:
                fail_summary = scrub_secrets(
                    str(output_obj.get("summary") or output_obj.get("title") or f"Check concluded with '{conclusion}'.")
                )[:400]
                if fail_summary:
                    logs_snippets.append(f"[{cr.get('name', 'check')}] {fail_summary}")

            started_at = cr.get("started_at")
            completed_at = cr.get("completed_at")
            suite_obj = cr.get("check_suite") or {}
            wf_id = str(suite_obj.get("id") or first_wf_id or "") or None
            wf_name = (
                (cr.get("app") or {}).get("name")
                or (wf_by_id.get(wf_id or "", {}) or {}).get("name")
                or "GitHub Actions"
            )
            records.append(
                CICheckRecord(
                    check_run_id=str(cr.get("id")) if cr.get("id") is not None else None,
                    check_name=str(cr.get("name") or "unnamed-check"),
                    workflow_name=str(wf_name),
                    workflow_run_id=wf_id,
                    run_attempt=int(wf_by_id.get(wf_id or "", {}).get("run_attempt") or 1),
                    category=_categorize_check(str(cr.get("name") or "")),
                    mandatory=True,
                    status=mapped_status,  # type: ignore[arg-type]
                    conclusion=conclusion,
                    commit_sha=cr_sha,
                    started_at=started_at,
                    completed_at=completed_at,
                    duration_seconds=_parse_iso_seconds(started_at, completed_at),
                    html_url=cr.get("html_url") or cr.get("details_url") or first_wf_url,
                    failure_summary=fail_summary,
                    evidence_ref=cr.get("html_url") or cr.get("details_url"),
                )
            )

        return evaluate_ci_check_records(
            checks=records,
            commit_sha=head_commit_sha,
            repository=slug,
            pr_number=pr_number,
            base_commit_sha=base_commit_sha,
            required_check_names=required_check_names,
            permitted_skipped_checks=permitted_skipped_checks,
            workflow_run_id=first_wf_id,
            workflow_run_url=first_wf_url,
            attempt_number=attempt_number,
            mode="github_actions",
            logs_excerpt="\n".join(logs_snippets),
        )

    def fetch_failed_ci_job_evidence(
        self,
        *,
        target_cfg: TargetRepoConfig,
        head_commit_sha: str,
        workflow_run_id: str | None = None,
        max_failed_jobs: int = 5,
    ) -> list[CIFailedJobEvidence]:
        """Retrieve actual failed GitHub Actions jobs, failed steps, and bounded redacted job logs."""
        if not self.is_configured:
            return [
                CIFailedJobEvidence(
                    job_name="github_actions",
                    conclusion="unavailable",
                    logs_retrieved=False,
                    log_retrieval_error="GITHUB_TOKEN is not configured; cannot retrieve live GitHub Actions job logs.",
                )
            ]

        slug = self._repo_slug(target_cfg)
        evidence: list[CIFailedJobEvidence] = []

        with httpx.Client(timeout=self._timeout, follow_redirects=True) as client:
            target_runs: list[dict[str, Any]] = []
            if workflow_run_id:
                run_resp = client.get(
                    f"{GITHUB_API_BASE}/repos/{slug}/actions/runs/{workflow_run_id}",
                    headers=self._headers(),
                )
                if run_resp.status_code == 200:
                    target_runs.append(run_resp.json())

            if not target_runs and head_commit_sha:
                runs_resp = client.get(
                    f"{GITHUB_API_BASE}/repos/{slug}/actions/runs",
                    headers=self._headers(),
                    params={"head_sha": head_commit_sha, "per_page": 10},
                )
                if runs_resp.status_code == 200:
                    for wf in runs_resp.json().get("workflow_runs", []) or []:
                        if wf.get("conclusion") not in {"success", "neutral", "skipped"}:
                            target_runs.append(wf)

            for wf in target_runs[:3]:
                wid = str(wf.get("id") or "")
                wf_name = str(wf.get("name") or "GitHub Actions")
                wf_attempt = int(wf.get("run_attempt") or 1)
                if not wid:
                    continue
                jobs_resp = client.get(
                    f"{GITHUB_API_BASE}/repos/{slug}/actions/runs/{wid}/jobs",
                    headers=self._headers(),
                    params={"per_page": 50},
                )
                if jobs_resp.status_code != 200:
                    evidence.append(
                        CIFailedJobEvidence(
                            job_name=wf_name,
                            workflow_name=wf_name,
                            workflow_run_id=wid,
                            run_attempt=wf_attempt,
                            conclusion=str(wf.get("conclusion") or "failure"),
                            html_url=wf.get("html_url"),
                            logs_retrieved=False,
                            log_retrieval_error=f"GitHub jobs API returned HTTP {jobs_resp.status_code}.",
                        )
                    )
                    continue

                for job in jobs_resp.json().get("jobs", []) or []:
                    concl = str(job.get("conclusion") or "").lower()
                    if concl in {"success", "neutral", "skipped", ""}:
                        continue
                    if len(evidence) >= max_failed_jobs:
                        break
                    job_id = str(job.get("id") or "")
                    failed_step = ""
                    for step in job.get("steps", []) or []:
                        if str(step.get("conclusion") or "").lower() not in {"success", "neutral", "skipped", ""}:
                            failed_step = str(step.get("name") or "")
                            break

                    log_excerpt = ""
                    logs_retrieved = False
                    log_err: str | None = None
                    if job_id:
                        try:
                            log_resp = client.get(
                                f"{GITHUB_API_BASE}/repos/{slug}/actions/jobs/{job_id}/logs",
                                headers=self._headers(),
                            )
                            if log_resp.status_code == 200:
                                log_excerpt = extract_bounded_ci_log(log_resp.content, max_chars=8000)
                                logs_retrieved = True
                            else:
                                log_err = f"Job logs endpoint returned HTTP {log_resp.status_code}."
                        except Exception as exc:  # noqa: BLE001
                            log_err = f"Failed to download job logs: {redact_secrets(str(exc))}"

                    signals = parse_ci_log_signals(log_excerpt)
                    evidence.append(
                        CIFailedJobEvidence(
                            job_id=job_id or None,
                            job_name=str(job.get("name") or "failed-job"),
                            workflow_name=wf_name,
                            workflow_run_id=wid,
                            run_attempt=wf_attempt,
                            failed_step_name=failed_step,
                            conclusion=concl,
                            failed_command=signals["failed_command"],
                            html_url=job.get("html_url") or wf.get("html_url"),
                            error_messages=signals["error_messages"],
                            compiler_errors=signals["compiler_errors"],
                            failed_tests=signals["failed_tests"],
                            stack_traces=signals["stack_traces"],
                            affected_files=signals["affected_files"],
                            log_excerpt=log_excerpt,
                            logs_retrieved=logs_retrieved,
                            log_retrieval_error=log_err,
                        )
                    )
        return evidence

    def rerun_failed_ci_jobs(
        self,
        *,
        target_cfg: TargetRepoConfig,
        workflow_run_id: str,
        policy_enabled: bool,
        user_authorized: bool,
        previous_attempt: int = 1,
    ) -> dict[str, Any]:
        """Re-run eligible failed GitHub Actions jobs without modifying code or creating a commit."""
        if not policy_enabled:
            return {
                "retriggered": False,
                "workflow_run_id": workflow_run_id,
                "previous_attempt": previous_attempt,
                "blocking_reason": "Remote CI job re-run is disabled by policy.",
            }
        if not user_authorized:
            return {
                "retriggered": False,
                "workflow_run_id": workflow_run_id,
                "previous_attempt": previous_attempt,
                "blocking_reason": "Explicit user authorization is required before re-running remote CI jobs.",
            }
        if not self.is_configured:
            return {
                "retriggered": False,
                "workflow_run_id": workflow_run_id,
                "previous_attempt": previous_attempt,
                "blocking_reason": "GITHUB_TOKEN is not configured.",
            }
        if not workflow_run_id:
            return {
                "retriggered": False,
                "workflow_run_id": "",
                "previous_attempt": previous_attempt,
                "blocking_reason": "No GitHub Actions workflow_run_id recorded for this CI run.",
            }

        slug = self._repo_slug(target_cfg)
        with httpx.Client(timeout=self._timeout) as client:
            resp = client.post(
                f"{GITHUB_API_BASE}/repos/{slug}/actions/runs/{workflow_run_id}/rerun-failed-jobs",
                headers=self._headers(),
            )
            if resp.status_code in {201, 202, 204}:
                return {
                    "retriggered": True,
                    "workflow_run_id": workflow_run_id,
                    "previous_attempt": previous_attempt,
                    "new_attempt": previous_attempt + 1,
                    "message": f"Re-triggered failed jobs for workflow run {workflow_run_id}.",
                    "blocking_reason": None,
                }
            return {
                "retriggered": False,
                "workflow_run_id": workflow_run_id,
                "previous_attempt": previous_attempt,
                "blocking_reason": f"GitHub rerun-failed-jobs returned HTTP {resp.status_code}: {redact_secrets(resp.text[:250])}",
            }

    def publish_ai_review(
        self,
        *,
        target_cfg: TargetRepoConfig,
        pr_number: int,
        head_commit_sha: str,
        review: PRReviewRecord,
        unified_diff: str,
        policy_enabled: bool,
        user_authorized: bool,
    ) -> tuple[bool, list[str]]:
        """Publish AI review findings to the PR strictly as COMMENT (never APPROVE)."""
        if not (policy_enabled and user_authorized and self.is_configured):
            return False, []

        slug = self._repo_slug(target_cfg)
        valid_lines = parse_valid_diff_lines(unified_diff)
        inline_comments: list[dict[str, Any]] = []
        file_level_notes: list[str] = []

        for f in review.findings:
            badge = f"[{f.severity.upper()} | {f.category} | {'CONFIRMED' if f.confirmed else 'UNVERIFIED'}]"
            text = (
                f"**{badge}** (`{f.finding_id}`)\n\n"
                f"{f.description}\n\n"
                f"**Recommended correction:** {f.recommended_correction or 'Review and address.'}"
            )
            if (
                f.line_number is not None
                and f.file_path in valid_lines
                and f.line_number in valid_lines[f.file_path]
            ):
                inline_comments.append(
                    {
                        "path": f.file_path,
                        "line": f.line_number,
                        "side": "RIGHT",
                        "body": scrub_secrets(text),
                    }
                )
            else:
                loc = f"{f.file_path}:{f.line_number}" if f.line_number else f.file_path
                file_level_notes.append(f"- `{loc}` — {badge}: {f.description}")

        summary_lines = [
            "### Automated AI Pull Request Review",
            "",
            (
                "> **Governance Notice:** This review was generated by the automated Review Agent. "
                "It is represented separately from human approval and does **not** constitute human sign-off."
            ),
            "",
            f"- **Reviewed Commit SHA:** `{head_commit_sha}`",
            f"- **AI Verdict:** `{review.verdict}`",
            f"- **Findings:** {len(review.findings)} total ({review.confirmed_count} confirmed, {review.unverified_count} unverified)",
            "",
            review.summary,
        ]
        if file_level_notes:
            summary_lines.extend(["", "#### Additional File-Level Observations", *file_level_notes])

        payload: dict[str, Any] = {
            "commit_id": head_commit_sha,
            "body": scrub_secrets("\n".join(summary_lines)),
            # Governance invariant: AI review NEVER submits APPROVE
            "event": "COMMENT",
        }
        if inline_comments:
            payload["comments"] = inline_comments

        with httpx.Client(timeout=self._timeout) as client:
            resp = client.post(
                f"{GITHUB_API_BASE}/repos/{slug}/pulls/{pr_number}/reviews",
                headers=self._headers(),
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
            review_id = str(data.get("id", ""))
            return True, ([review_id] if review_id else [])
