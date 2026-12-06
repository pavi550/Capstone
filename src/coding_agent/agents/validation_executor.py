from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from coding_agent.integrations.target_git_service import is_protected_file, scan_text_for_secrets
from coding_agent.schemas.execution import (
    IntegrationResult,
    TestingEvidenceRecord,
    ValidationEvidenceRecord,
    ValidationGateResult,
)
from coding_agent.schemas.planning import RequirementInput

_SECURITY_PATTERNS: list[tuple[str, str, str, re.Pattern[str]]] = [
    (
        "SEC-001",
        "critical",
        "Potential hardcoded credential or password assignment",
        re.compile(r"""(?:password|passwd|secret|api_key)\s*=\s*['"][^'"]{6,}['"]""", re.IGNORECASE),
    ),
    (
        "SEC-002",
        "critical",
        "Dynamic code execution (eval/exec) detected",
        re.compile(r"\b(?:eval|exec)\s*\("),
    ),
    (
        "SEC-003",
        "high",
        "Potential SQL string concatenation in query",
        re.compile(r"""(?:SELECT|INSERT|UPDATE|DELETE)\s+.*['"]\s*\+\s*\w+""", re.IGNORECASE),
    ),
    (
        "SEC-004",
        "high",
        "Shell execution with shell=True or Runtime.getRuntime().exec",
        re.compile(r"(?:shell\s*=\s*True|Runtime\.getRuntime\(\)\.exec\()"),
    ),
    (
        "SEC-005",
        "high",
        "Insecure deserialization (pickle.loads / ObjectInputStream)",
        re.compile(r"(?:pickle\.loads\(|ObjectInputStream)"),
    ),
    (
        "SEC-006",
        "medium",
        "Disabled SSL/TLS verification or CSRF protection",
        re.compile(r"(?:verify\s*=\s*False|csrf\(\)\.disable\(\))"),
    ),
]

_DEPENDENCY_FILES = {"pom.xml", "pyproject.toml", "requirements.txt", "package.json", "build.gradle"}


def _added_lines_from_diff(unified_diff: str) -> list[tuple[str, int, str]]:
    """Extract (file_path, approx_line_no, added_line_text) tuples from a unified diff."""
    results: list[tuple[str, int, str]] = []
    current_file = ""
    line_no = 0
    for raw in unified_diff.splitlines():
        if raw.startswith("+++ b/"):
            current_file = raw[6:].strip()
        elif raw.startswith("@@ "):
            match = re.search(r"\+(\d+)", raw)
            if match:
                line_no = int(match.group(1))
        elif raw.startswith("+") and not raw.startswith("+++"):
            results.append((current_file, line_no, raw[1:]))
            line_no += 1
        elif not raw.startswith("-"):
            line_no += 1
    return results


def _verify_workspace_branch(workspace: Path, expected_branch: str | None) -> tuple[bool, str]:
    if not expected_branch:
        return True, "No expected feature branch constraint supplied."
    if not workspace.is_dir():
        return False, f"Target workspace does not exist: {workspace}"
    proc = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(workspace),
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        return False, f"Unable to determine active Git branch in '{workspace}'."
    actual = proc.stdout.strip()
    if actual != expected_branch:
        return False, f"Branch mismatch: expected '{expected_branch}', found '{actual}'."
    return True, f"Verified active feature branch '{actual}'."


def run_validation_agent(
    *,
    workspace_path: str | Path,
    requirement: RequirementInput,
    integration: IntegrationResult,
    testing_evidence: TestingEvidenceRecord,
    coding_mapping: dict[str, list[str]] | None = None,
    testcase_mapping: dict[str, list[str]] | None = None,
    expected_branch: str | None = None,
) -> ValidationEvidenceRecord:
    """Lightweight deterministic validation agent (zero LLM calls; never re-runs tests).

    Consumes Testing Agent's verified execution results and checks all mandatory
    artifact, branch, traceability, secret, guardrail, and evidence-binding rules.
    """
    ws = Path(workspace_path)
    diff = integration.unified_diff or ""
    changed_files = list(integration.integrated_files)

    # 1. Secret scanning across diff and changed files (reuses TargetGitService scanner)
    secret_findings: list[dict[str, Any]] = scan_text_for_secrets(diff, file_path="integrated_diff")
    for rel in changed_files:
        fp = ws / rel
        if fp.is_file():
            try:
                secret_findings.extend(
                    scan_text_for_secrets(fp.read_text(encoding="utf-8", errors="replace"), file_path=rel)
                )
            except OSError:
                pass

    # 2. Security guardrail & static hygiene checks on newly added lines
    security_findings: list[dict[str, Any]] = []
    static_findings: list[dict[str, Any]] = []
    for file_path, line_no, text in _added_lines_from_diff(diff):
        is_test = "/test" in f"/{file_path.lower()}" or file_path.lower().startswith("test")
        for rule_id, severity, desc, pattern in _SECURITY_PATTERNS:
            if pattern.search(text) and not (is_test and rule_id == "SEC-001"):
                security_findings.append(
                    {
                        "rule_id": rule_id,
                        "severity": severity,
                        "file_path": file_path,
                        "line_number": line_no,
                        "message": desc,
                    }
                )
        if len(text) > 160 and not file_path.endswith((".html", ".md", ".json")):
            static_findings.append(
                {
                    "rule_id": "STYLE-LINE-LEN",
                    "severity": "low",
                    "file_path": file_path,
                    "line_number": line_no,
                    "message": f"Line length {len(text)} exceeds 160 characters.",
                }
            )
        if "TODO" in text or "FIXME" in text:
            static_findings.append(
                {
                    "rule_id": "MAINT-TODO",
                    "severity": "low",
                    "file_path": file_path,
                    "line_number": line_no,
                    "message": "Unresolved TODO/FIXME marker introduced in diff.",
                }
            )

    # 3. Protected evaluation file restriction check
    protected_violations = sorted(
        set(integration.protected_file_violations)
        | {f for f in changed_files if is_protected_file(f)}
    )

    # 4. Dependency manifest change notice
    dependency_findings: list[dict[str, Any]] = [
        {
            "file_path": f,
            "severity": "medium",
            "message": f"Dependency manifest '{f}' was modified; verify dependency approval policy.",
        }
        for f in changed_files
        if Path(f).name in _DEPENDENCY_FILES
    ]

    # 5. Requirement-to-test traceability (honest: never fabricates mapping when none was provided)
    traceability: dict[str, list[str]] = {}
    for idx in range(1, max(len(requirement.acceptance_criteria), 1) + 1):
        ac_key = f"AC{idx}"
        mapped = sorted(
            set((coding_mapping or {}).get(ac_key, []))
            | set((testcase_mapping or {}).get(ac_key, []))
        )
        if mapped:
            traceability[ac_key] = mapped

    # 6. Deterministic gate evaluations (Section 11)
    has_changes = bool(changed_files)
    artifact_integrity_ok = bool(integration.succeeded) and bool(integration.artifact_digest)
    artifact_digest_matches = (
        not testing_evidence.artifact_digest
        or not integration.artifact_digest
        or testing_evidence.artifact_digest == integration.artifact_digest
    )
    testing_completed = (
        testing_evidence.execution_status == "passed"
        and testing_evidence.build_succeeded
    )
    tests_verified = bool(testing_evidence.evidence_verified) and testing_evidence.total_tests > 0
    no_test_failures = testing_evidence.failed_tests == 0 and testing_completed and tests_verified
    generated_tests_present = bool(testing_evidence.generated_test_files) or any(
        "/test" in f"/{f.lower()}" or Path(f).name.startswith("test_") for f in changed_files
    )
    branch_ok, branch_details = _verify_workspace_branch(ws, expected_branch)
    no_secrets = len(secret_findings) == 0
    no_critical_sec = not any(f["severity"] == "critical" for f in security_findings)
    no_protected = len(protected_violations) == 0
    traceability_ok = bool(traceability)

    # Distinguish traceability from actual functional acceptance evidence
    functional_acceptance_verified = no_test_failures and artifact_digest_matches and traceability_ok

    missing_evidence: list[str] = []
    if not tests_verified:
        missing_evidence.append("Verified JUnit/Surefire/pytest XML test execution evidence")
    if not artifact_integrity_ok:
        missing_evidence.append("Integrated artifact digest")
    if not artifact_digest_matches:
        missing_evidence.append("Test evidence matching current integrated artifact digest")
    if not traceability_ok:
        missing_evidence.append("Requirement-to-artifact traceability mapping")

    gates = [
        ValidationGateResult(
            gate_name="testing_agent_completed",
            passed=testing_completed,
            mandatory=True,
            details=(
                f"Testing Agent completed ({testing_evidence.adapter}, exit={testing_evidence.exit_code})."
                if testing_completed
                else f"Testing Agent did not pass (status={testing_evidence.execution_status}, "
                f"classification={testing_evidence.failure_classification})."
            ),
        ),
        ValidationGateResult(
            gate_name="testing_evidence_verified",
            passed=tests_verified,
            mandatory=True,
            details=(
                f"Verified fresh test execution ({testing_evidence.total_tests} tests)."
                if tests_verified
                else "Missing verified test execution evidence."
            ),
        ),
        ValidationGateResult(
            gate_name="functional_and_regression_tests_passed",
            passed=no_test_failures,
            mandatory=True,
            details=(
                f"Build succeeded; {testing_evidence.passed_tests}/{testing_evidence.total_tests} passed, 0 failed."
                if no_test_failures
                else f"Build={testing_evidence.build_succeeded}, passed={testing_evidence.passed_tests}, "
                f"failed={testing_evidence.failed_tests}."
            ),
        ),
        ValidationGateResult(
            gate_name="artifact_evidence_binding",
            passed=artifact_integrity_ok and artifact_digest_matches,
            mandatory=True,
            details=(
                f"Test evidence bound to integrated artifact {integration.artifact_digest[:12]}."
                if (artifact_integrity_ok and artifact_digest_matches)
                else "Test evidence digest does not match current integrated artifact (possible stale report)."
            ),
        ),
        ValidationGateResult(
            gate_name="integrated_changes_present",
            passed=has_changes,
            mandatory=True,
            details=f"{len(changed_files)} integrated file(s)." if has_changes else "No integrated changes found.",
        ),
        ValidationGateResult(
            gate_name="generated_test_artifacts_present",
            passed=generated_tests_present,
            mandatory=False,
            details=(
                f"{len(testing_evidence.generated_test_files)} generated test file(s)."
                if generated_tests_present
                else "No generated test artifacts listed."
            ),
        ),
        ValidationGateResult(
            gate_name="target_branch_verified",
            passed=branch_ok,
            mandatory=True,
            details=branch_details,
        ),
        ValidationGateResult(
            gate_name="secret_scanning",
            passed=no_secrets,
            mandatory=True,
            details="No secrets detected." if no_secrets else f"{len(secret_findings)} secret finding(s) detected.",
        ),
        ValidationGateResult(
            gate_name="security_guardrails",
            passed=no_critical_sec,
            mandatory=True,
            details=(
                f"{len(security_findings)} non-critical security finding(s)."
                if no_critical_sec
                else "Critical security finding(s) detected in diff."
            ),
        ),
        ValidationGateResult(
            gate_name="protected_file_integrity",
            passed=no_protected,
            mandatory=True,
            details=(
                "No protected evaluation/policy files modified."
                if no_protected
                else f"Protected files modified: {', '.join(protected_violations)}."
            ),
        ),
        ValidationGateResult(
            gate_name="requirement_traceability",
            passed=traceability_ok,
            mandatory=False,
            details=(
                f"Mapped {len(traceability)} acceptance criterion group(s) "
                f"(functional acceptance verified={functional_acceptance_verified})."
                if traceability_ok
                else "No explicit requirement-to-test traceability mapping recorded."
            ),
        ),
        ValidationGateResult(
            gate_name="coding_standards_and_maintainability",
            passed=len(static_findings) <= 10,
            mandatory=False,
            details=f"{len(static_findings)} static/maintainability observation(s).",
        ),
    ]

    blocking_reasons = [
        f"Gate '{g.gate_name}' failed: {g.details}"
        for g in gates
        if g.mandatory and not g.passed
    ]
    mandatory_passed = len(blocking_reasons) == 0

    is_hard_block = (
        not no_secrets
        or not no_critical_sec
        or not no_protected
        or not branch_ok
        or testing_evidence.failure_classification in {"infrastructure_error", "policy_violation", "timeout"}
    )
    overall_status: str = "passed" if mandatory_passed else ("blocked" if is_hard_block else "failed")

    return ValidationEvidenceRecord(
        status=overall_status,  # type: ignore[arg-type]
        passed=mandatory_passed,
        mandatory_gates_passed=mandatory_passed,
        artifact_verified=artifact_integrity_ok and artifact_digest_matches,
        missing_mandatory_evidence=missing_evidence,
        gates=gates,
        blocking_reasons=blocking_reasons,
        security_findings=security_findings,
        secret_findings=secret_findings,
        static_findings=static_findings,
        dependency_findings=dependency_findings,
        protected_file_violations=protected_violations,
        requirement_traceability=traceability,
        functional_acceptance_verified=functional_acceptance_verified,
        independent_verification_status="verified" if mandatory_passed else overall_status,
        summary=(
            "All mandatory pre-publication validation gates passed."
            if mandatory_passed
            else f"Validation {overall_status.upper()}: {'; '.join(blocking_reasons)}"
        ),
    )
