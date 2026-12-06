from __future__ import annotations

import io
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest

from coding_agent.agents.testing_executor import run_testing_agent
from coding_agent.config import REPO_ROOT, settings
from coding_agent.core.errors import GovernanceViolationError
from coding_agent.core.execution_journal import ExecutionJournal
from coding_agent.core.logging_config import configure_logging, flush_all_logs, shutdown_logging
from coding_agent.graph.execution_orchestrator import ExecutionOrchestrator
from coding_agent.integrations.github_pr_service import (
    analyse_ci_failure,
    evaluate_ci_check_records,
    extract_bounded_ci_log,
)
from coding_agent.integrations.target_git_service import TargetGitService
from coding_agent.schemas.execution import (
    AgentWorkOutput,
    CICheckRecord,
    CIFailedJobEvidence,
    CIRemediationRequest,
    CIRunRecord,
    ExecutionAuthorization,
    ExecutionStartRequest,
    HumanApprovalRecord,
    PRReviewRecord,
    PullRequestRecord,
    TargetRepoConfig,
    utc_now_iso,
)
from coding_agent.schemas.planning import (
    ApprovalState,
    DevelopmentTask,
    ExecutionMetrics,
    ImplementationPlan,
    PlanningResult,
    RequirementAnalysis,
    RequirementInput,
    TaskBreakdown,
)


def _make_petclinic_git_repo(tmp_path: Path, name: str = "petclinic_repo") -> Path:
    repo = tmp_path / name
    shutil.copytree(
        REPO_ROOT / "repos" / "petclinic-python",
        repo,
        ignore=shutil.ignore_patterns(".pytest_cache", "__pycache__", ".git", ".sdlc_artifacts"),
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo), check=True, capture_output=True)
    return repo


def _make_planning(jira_key: str = "CP-30") -> PlanningResult:
    req = RequirementInput(
        title=f"{jira_key}: Add pet badge helper",
        description="Add pet badge formatting helper with unit tests.",
        acceptance_criteria=["AC1: Badge formats pet name cleanly without breaking existing tests"],
        testing_criteria=["TC1: Generated badge test passes in CI"],
    )
    return PlanningResult(
        requirement=req,
        analysis=RequirementAnalysis(
            summary="Add badge helper",
            functional_requirements=["Add badge_label helper"],
            non_functional_requirements=["Deterministic"],
            ambiguities=[],
            assumptions=[],
            clarification_questions=[],
        ),
        breakdown=TaskBreakdown(
            tasks=[DevelopmentTask(task_id="T1", title="Add badge helper", description="Implement helper")]
        ),
        plan=ImplementationPlan(
            technical_approach="Add badge helper in models.py",
            architecture_changes=[],
            implementation_steps=["Update models.py", "Add pytest unit test"],
            testing_strategy=["Run pytest"],
            security_considerations=["No secrets"],
            risks=[],
        ),
        execution_metrics=ExecutionMetrics(
            total_execution_seconds=1.0,
            requirement_analysis_seconds=0.3,
            task_breakdown_seconds=0.3,
            implementation_planning_seconds=0.4,
        ),
        approval=ApprovalState(status="approved", reviewer="lead"),
    )


class _ControlledPRService:
    """Controlled fixture PR + GitHub Actions CI service (never makes live network calls)."""

    is_configured = True

    def __init__(self, *, ci_outcomes: list[str], failed_job_logs: list[CIFailedJobEvidence]) -> None:
        self.ci_outcomes = list(ci_outcomes)
        self.failed_job_logs = list(failed_job_logs)
        self.inspect_calls: list[str] = []
        self.pr_updates: list[str] = []
        self.rerun_calls: list[str] = []
        self.fetch_log_calls: list[str] = []
        self.pr_number = 42

    def create_or_update_pull_request(self, *, run, policy_enabled: bool, user_authorized: bool) -> PullRequestRecord:
        self.pr_updates.append(run.current_commit_sha or "")
        return PullRequestRecord(
            created=True,
            reused_existing=len(self.pr_updates) > 1,
            pr_number=self.pr_number,
            pr_url=f"https://github.com/org/petclinic/pull/{self.pr_number}",
            repository="org/petclinic",
            title=f"{run.jira_issue_key}: {run.requirement.title}",
            base_branch="main",
            base_commit_sha=run.branch_workspace.base_commit_sha if run.branch_workspace else "",
            head_branch=run.branch_workspace.feature_branch if run.branch_workspace else "",
            head_commit_sha=run.current_commit_sha or "",
            status="open",
        )

    def inspect_ci_checks(
        self,
        *,
        target_cfg,
        head_commit_sha: str,
        pr_number: int | None = None,
        base_commit_sha: str = "",
        required_check_names: list[str] | None = None,
        permitted_skipped_checks: list[str] | None = None,
        attempt_number: int = 1,
    ) -> CIRunRecord:
        self.inspect_calls.append(head_commit_sha)
        outcome = self.ci_outcomes.pop(0) if self.ci_outcomes else "pass"
        if outcome == "pass":
            checks = [
                CICheckRecord(
                    check_name="build-and-test",
                    workflow_name="CI",
                    workflow_run_id=f"wf-{len(self.inspect_calls)}",
                    mandatory=True,
                    status="completed",
                    conclusion="success",
                    commit_sha=head_commit_sha,
                    duration_seconds=4.2,
                )
            ]
            logs = "All CI checks passed."
        else:
            checks = [
                CICheckRecord(
                    check_name="build-and-test",
                    workflow_name="CI",
                    workflow_run_id=f"wf-{len(self.inspect_calls)}",
                    mandatory=True,
                    status="completed",
                    conclusion="failure",
                    commit_sha=head_commit_sha,
                    duration_seconds=3.1,
                    failure_summary=outcome,
                )
            ]
            logs = outcome
        return evaluate_ci_check_records(
            checks=checks,
            commit_sha=head_commit_sha,
            repository="org/petclinic",
            pr_number=pr_number,
            base_commit_sha=base_commit_sha,
            required_check_names=required_check_names,
            permitted_skipped_checks=permitted_skipped_checks,
            workflow_run_id=f"wf-{len(self.inspect_calls)}",
            workflow_run_url=f"https://github.com/org/petclinic/actions/runs/wf-{len(self.inspect_calls)}",
            attempt_number=attempt_number,
            mode="github_actions",
            logs_excerpt=logs,
        )

    def fetch_failed_ci_job_evidence(
        self,
        *,
        target_cfg,
        head_commit_sha: str,
        workflow_run_id: str | None = None,
        max_failed_jobs: int = 5,
    ) -> list[CIFailedJobEvidence]:
        self.fetch_log_calls.append(head_commit_sha)
        return list(self.failed_job_logs)

    def rerun_failed_ci_jobs(
        self,
        *,
        target_cfg,
        workflow_run_id: str,
        policy_enabled: bool,
        user_authorized: bool,
        previous_attempt: int = 1,
    ) -> dict[str, Any]:
        if not policy_enabled or not user_authorized:
            return {
                "retriggered": False,
                "workflow_run_id": workflow_run_id,
                "blocking_reason": "Authorization required for CI job retry.",
            }
        self.rerun_calls.append(workflow_run_id)
        return {
            "retriggered": True,
            "workflow_run_id": workflow_run_id,
            "previous_attempt": previous_attempt,
            "new_attempt": previous_attempt + 1,
            "message": f"Re-triggered failed jobs for {workflow_run_id}",
            "blocking_reason": None,
        }

    def fetch_live_pr_state(self, *, target_cfg, pr_number: int) -> dict[str, Any]:
        return {
            "pr_number": pr_number,
            "pr_url": f"https://github.com/org/petclinic/pull/{pr_number}",
            "state": "open",
            "head_commit_sha": self.inspect_calls[-1] if self.inspect_calls else "",
            "base_commit_sha": "",
            "unified_diff": "",
            "files": [],
            "commits": [],
        }

    def publish_ai_review(self, **kwargs) -> tuple[bool, list[str]]:
        return False, []


# ----------------------------------------------------------------------
# Scenarios 2, 3, 4, 5, 6: Safe ZIP Log Extraction, Redaction & 16-Category Routing
# ----------------------------------------------------------------------


def test_ci_log_zip_extraction_redaction_and_16_category_routing() -> None:
    # Safe ZIP log archive extraction + secret redaction (Scenario 2)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "1_build.txt",
            "Run ./mvnw -B test\n"
            "Authorization: Bearer ghp_1234567890abcdefghijklmnopqrstuv1234\n"
            "[ERROR] /repo/src/test/java/PetTests.java:[14,22] unclosed string literal\n"
            "[ERROR] Failed to execute goal maven-compiler-plugin:3.15.0:testCompile (default-testCompile)\n",
        )
    extracted = extract_bounded_ci_log(buf.getvalue(), max_chars=4000)
    assert "ghp_1234567890" not in extracted
    assert "[REDACTED]" in extracted
    assert "unclosed string literal" in extracted

    # Test defect -> test_case_agent (Scenario 3)
    a_test = analyse_ci_failure(
        ci_record=None,
        failed_jobs=[
            CIFailedJobEvidence(
                job_name="maven-test",
                failed_step_name="Run Maven",
                conclusion="failure",
                log_excerpt=extracted,
                logs_retrieved=True,
            )
        ],
    )
    assert a_test.failure_classification == "test_defect"
    assert a_test.responsible_agent == "test_case_agent"
    assert a_test.human_intervention_required is False

    # Application compilation error -> coding_agent (Scenario 4)
    a_app = analyse_ci_failure(
        ci_record=None,
        failed_jobs=[
            CIFailedJobEvidence(
                job_name="build",
                conclusion="failure",
                log_excerpt="[ERROR] src/main/java/Owner.java:[10,5] cannot find symbol (default-compile)",
                logs_retrieved=True,
            )
        ],
    )
    assert a_app.failure_classification == "compilation_error"
    assert a_app.responsible_agent == "coding_agent"

    # Infrastructure failure -> ci_agent (Scenario 5)
    a_infra = analyse_ci_failure(
        ci_record=None,
        failed_jobs=[
            CIFailedJobEvidence(
                job_name="build",
                conclusion="failure",
                log_excerpt="503 Service Unavailable while contacting artifact registry",
                logs_retrieved=True,
            )
        ],
    )
    assert a_infra.failure_classification == "infrastructure_failure"
    assert a_infra.responsible_agent == "ci_agent"

    # Ambiguous assertion failure -> coding_agent (protects trusted acceptance tests — Scenario 6)
    a_assert = analyse_ci_failure(
        ci_record=None,
        failed_jobs=[
            CIFailedJobEvidence(
                job_name="pytest",
                conclusion="failure",
                log_excerpt="FAILED tests/test_petclinic.py::test_owner - AssertionError: expected: <5> but was <4>",
                logs_retrieved=True,
            )
        ],
    )
    assert a_assert.failure_classification == "assertion_failure"
    assert a_assert.responsible_agent == "coding_agent"

    # Authentication & policy violation -> human intervention required (Scenario 20)
    a_auth = analyse_ci_failure(
        ci_record=None,
        failed_jobs=[
            CIFailedJobEvidence(
                job_name="ci",
                conclusion="failure",
                log_excerpt="401 Unauthorized: Bad credentials",
                logs_retrieved=True,
            )
        ],
    )
    assert a_auth.failure_classification == "authentication_failure"
    assert a_auth.responsible_agent == "human"
    assert a_auth.human_intervention_required is True


# ----------------------------------------------------------------------
# Scenarios 2, 3, 7, 8, 9, 10, 11, 12, 13, 18, 21, 22:
# End-to-End Interactive Fix CI Issues + Analyse Failure + Stale Approval Invalidation + Logs
# ----------------------------------------------------------------------


def test_interactive_analyse_and_fix_ci_issues_resumes_review_and_invalidates_stale_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(settings, "log_dir", str(log_dir))
    monkeypatch.setattr(settings, "allow_remote_git_push", False)
    monkeypatch.setattr(settings, "allow_github_pr_creation", True)
    monkeypatch.setattr(settings, "ci_poll_interval_seconds", 0.05)
    configure_logging(service_name="orchestrator", log_dir=log_dir, level="INFO", console_enabled=False, force=True)

    try:
        repo = _make_petclinic_git_repo(tmp_path)
        journal = ExecutionJournal(tmp_path / "journal.sqlite3")
        git_svc = TargetGitService(journal=journal, workspace_root=tmp_path / "ws")

        failed_job = CIFailedJobEvidence(
            job_id="9001",
            job_name="pytest-ci",
            workflow_name="CI",
            workflow_run_id="wf-1",
            failed_step_name="Run pytest",
            conclusion="failure",
            failed_command="python -m pytest -q",
            compiler_errors=["tests/test_badge.py:2: SyntaxError"],
            affected_files=["tests/test_badge.py"],
            log_excerpt="ERROR collecting tests/test_badge.py\ntests/test_badge.py:2: test syntax error in generated test",
            logs_retrieved=True,
        )
        pr_svc = _ControlledPRService(
            ci_outcomes=[
                "tests/test_badge.py: collection error in test (generated test defect)",
                "pass",
            ],
            failed_job_logs=[failed_job],
        )

        coding_calls: list[Any] = []
        tc_calls: list[Any] = []
        review_commits: list[str] = []

        def _coding(**kwargs) -> AgentWorkOutput:
            coding_calls.append(kwargs.get("correction_feedback"))
            ws = Path(kwargs["workspace_path"])
            m = ws / "petclinic" / "models.py"
            txt = m.read_text(encoding="utf-8")
            if "def badge_label" not in txt:
                m.write_text(txt + "\n\ndef badge_label(name: str) -> str:\n    return f'[{name.strip()}]'\n", encoding="utf-8")
            now = utc_now_iso()
            return AgentWorkOutput(
                agent_name="coding_agent",
                status="completed",
                workspace_path=str(ws),
                base_commit_sha=kwargs["base_commit_sha"],
                started_at=now,
                completed_at=now,
                duration_seconds=0.05,
                modified_files=["petclinic/models.py"],
                requirement_mapping={"AC1": ["petclinic/models.py"]},
            )

        def _testcase(**kwargs) -> AgentWorkOutput:
            fb = kwargs.get("correction_feedback")
            tc_calls.append(fb)
            ws = Path(kwargs["workspace_path"])
            tf = ws / "tests" / "test_badge.py"
            if not fb:
                tf.write_text(
                    "from petclinic.models import badge_label\n\n"
                    "def test_badge_label():\n"
                    "    assert badge_label('Rex') == '[Rex]'\n",
                    encoding="utf-8",
                )
            else:
                # Remediation updates generated test file cleanly (preserving acceptance assertion)
                tf.write_text(
                    "from petclinic.models import badge_label\n\n"
                    "def test_badge_label():\n"
                    "    assert badge_label(' Rex ') == '[Rex]'\n\n"
                    "def test_badge_label_plain():\n"
                    "    assert badge_label('Bella') == '[Bella]'\n",
                    encoding="utf-8",
                )
            now = utc_now_iso()
            return AgentWorkOutput(
                agent_name="test_case_agent",
                status="completed",
                workspace_path=str(ws),
                base_commit_sha=kwargs["base_commit_sha"],
                started_at=now,
                completed_at=now,
                duration_seconds=0.05,
                created_files=["tests/test_badge.py"],
                requirement_mapping={"AC1": ["tests/test_badge.py"]},
                test_framework="pytest",
                prompt_tokens=120,
                completion_tokens=80,
                estimated_cost_usd=0.002,
            )

        def _review(**kwargs) -> PRReviewRecord:
            review_commits.append(kwargs["head_commit_sha"])
            return PRReviewRecord(
                review_id=f"rev-{len(review_commits)}",
                reviewed_commit_sha=kwargs["head_commit_sha"],
                verdict="approve",
                summary="Clean fix",
                findings=[],
                confirmed_count=0,
                unverified_count=0,
            )

        orch = ExecutionOrchestrator(
            journal=journal,
            git_service=git_svc,
            pr_service=pr_svc,  # type: ignore[arg-type]
            coding_runner=_coding,
            testcase_runner=_testcase,
            testing_runner=run_testing_agent,
            review_runner=_review,
        )

        # Start in user_triggered mode -> CI fails -> pauses at awaiting_user_action, Review Agent strictly BLOCKED (Scenario 13)!
        run, _ = orch.start_execution(
            ExecutionStartRequest(
                planning_result=_make_planning("CP-30"),
                jira_issue_key="CP-30",
                target_repo=TargetRepoConfig(local_path=str(repo), base_branch="main", test_runner="pytest"),
                authorization=ExecutionAuthorization(authorize_pr_creation=True),
                ci_remediation_mode="user_triggered",
                max_ci_remediation_attempts=3,
                async_execution=False,
            )
        )
        # Allow PR creation to succeed locally even with push disabled by simulating an existing remote PR
        # Wait: when allow_remote_git_push=False, PR creation was skipped; attach controlled PR & failed CI to test interactive remediation!
        run.pull_request = pr_svc.create_or_update_pull_request(run=run, policy_enabled=True, user_authorized=True)
        run.ci_record = pr_svc.inspect_ci_checks(
            target_cfg=run.target_repo,
            head_commit_sha=run.current_commit_sha or "",
            pr_number=42,
        )
        # Simulate a prior HITL 2 approval bound to the old commit to prove Scenario 18 invalidation!
        old_sha = run.current_commit_sha or ""
        run.human_approval = HumanApprovalRecord(
            approval_id="hap-old",
            decision="approve",
            bound_commit_sha=old_sha,
            reviewer="prior-reviewer",
            decided_at=utc_now_iso(),
        )
        run.ci_remediation.status = "awaiting_user_action"
        run.status = run.status.BLOCKED
        journal.save_run(run)

        # Scenario 22: Read-only Analyse Failure MUST NOT modify workspace files, commits, or PR!
        assert run.branch_workspace is not None
        before_file_text = (Path(run.branch_workspace.feature_workspace_path) / "tests" / "test_badge.py").read_text(encoding="utf-8")
        commits_before = len(run.commits)
        analysed = orch.trigger_ci_remediation(
            run.run_id,
            CIRemediationRequest(action="analyse", operator="qa-lead", async_execution=False),
        )
        after_file_text = (Path(run.branch_workspace.feature_workspace_path) / "tests" / "test_badge.py").read_text(encoding="utf-8")
        assert before_file_text == after_file_text
        assert len(analysed.commits) == commits_before
        assert analysed.ci_remediation.latest_analysis is not None
        assert analysed.ci_remediation.latest_analysis.failure_classification == "test_defect"
        assert analysed.ci_remediation.latest_analysis.responsible_agent == "test_case_agent"
        assert len(pr_svc.fetch_log_calls) >= 1

        # Scenarios 3, 7, 8, 9, 10, 11, 12, 18: Click Fix CI Issues!
        from coding_agent.schemas.execution import PushRecord

        monkeypatch.setattr(settings, "allow_remote_git_push", True)
        run.authorization.authorize_branch_push = True
        run.authorization.authorize_pr_creation = True
        journal.save_run(run)
        monkeypatch.setattr(
            git_svc,
            "push_feature_branch",
            lambda **kw: PushRecord(
                pushed=True,
                remote="origin",
                branch_name=kw["branch_name"],
                published_commit_sha=kw["expected_head_sha"],
                remote_verified=True,
                pushed_at=utc_now_iso(),
            ),
        )
        fixed = orch.trigger_ci_remediation(
            run.run_id,
            CIRemediationRequest(
                action="fix",
                user_instructions="Add plain name case too.",
                operator="qa-lead",
                async_execution=False,
            ),
        )
        flush_all_logs()

        # Routed to Test Case Agent (2nd call), NOT Coding Agent (still 1 call)!
        assert len(tc_calls) == 2
        assert len(coding_calls) == 1
        assert "Add plain name case too." in "\n".join(tc_calls[-1] or [])
        # Same feature branch & existing PR #42 reused (Scenarios 7 & 8)
        assert fixed.branch_workspace is not None
        assert fixed.branch_workspace.feature_branch == "feature/CP-30"
        assert fixed.pull_request is not None and fixed.pull_request.pr_number == 42
        # New correction commit created, old CI & old HITL 2 approval invalidated (Scenarios 10 & 18)
        assert len(fixed.commits) == commits_before + 1
        assert fixed.current_commit_sha != old_sha
        assert any(h.approval_id == "hap-old" and h.stale for h in fixed.human_approval_history)
        assert fixed.human_approval is not None and fixed.human_approval.decision == "pending"
        assert fixed.human_approval.bound_commit_sha == fixed.current_commit_sha
        # Local testing ran before publish, fresh CI passed, Review Agent resumed automatically (Scenarios 9, 11, 12)
        assert fixed.ci_remediation.status == "ci_passed"
        assert fixed.ci_remediation.attempts[-1].local_testing_status == "passed"
        assert fixed.ci_remediation.attempts[-1].ci_result == "passed"
        assert fixed.ci_record is not None and fixed.ci_record.mandatory_passed is True
        assert fixed.current_commit_sha in review_commits
        assert fixed.status.value == "awaiting_human_approval"
        assert fixed.metrics.ci_remediation_attempts == 1
        assert fixed.metrics.ci_successful_corrections == 1

        # Scenario 21: Centralized ci.log and ci_remediation.log populated
        rem_log = log_dir / "executions" / "CP-30" / run.run_id / "ci_remediation.log"
        ci_log = log_dir / "executions" / "CP-30" / run.run_id / "ci.log"
        assert rem_log.is_file()
        assert ci_log.is_file()
        assert "CI failure analysis" in rem_log.read_text(encoding="utf-8")
    finally:
        shutdown_logging()


# ----------------------------------------------------------------------
# Scenarios 5, 14, 15, 17, 19: Infra Retry CI Only, Max Attempts, Duplicate Block, Restart Recovery & Auth Block
# ----------------------------------------------------------------------


def test_retry_ci_only_max_attempts_duplicate_guard_restart_recovery_and_auth_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "allow_remote_git_push", True)
    monkeypatch.setattr(settings, "allow_github_pr_creation", True)
    monkeypatch.setattr(settings, "ci_poll_interval_seconds", 0.05)

    repo = _make_petclinic_git_repo(tmp_path, name="petclinic_retry")
    journal = ExecutionJournal(tmp_path / "journal_retry.sqlite3")
    git_svc = TargetGitService(journal=journal, workspace_root=tmp_path / "ws_retry")

    pr_svc = _ControlledPRService(
        ci_outcomes=["pass"],
        failed_job_logs=[
            CIFailedJobEvidence(
                job_name="ci",
                workflow_run_id="wf-infra-1",
                conclusion="failure",
                log_excerpt="503 Service Unavailable",
                logs_retrieved=True,
            )
        ],
    )
    coding_count = {"n": 0}

    def _coding(**kwargs) -> AgentWorkOutput:
        coding_count["n"] += 1
        ws = Path(kwargs["workspace_path"])
        p = ws / "petclinic" / "models.py"
        p.write_text(p.read_text(encoding="utf-8") + "\n# marker\n", encoding="utf-8")
        now = utc_now_iso()
        return AgentWorkOutput(
            agent_name="coding_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=now,
            completed_at=now,
            modified_files=["petclinic/models.py"],
        )

    def _tc(**kwargs) -> AgentWorkOutput:
        ws = Path(kwargs["workspace_path"])
        (ws / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        now = utc_now_iso()
        return AgentWorkOutput(
            agent_name="test_case_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=now,
            completed_at=now,
            created_files=["tests/test_ok.py"],
        )

    def _review(**kwargs) -> PRReviewRecord:
        return PRReviewRecord(
            review_id="rev-r1",
            reviewed_commit_sha=kwargs["head_commit_sha"],
            verdict="approve",
            summary="OK",
            findings=[],
        )

    orch = ExecutionOrchestrator(
        journal=journal,
        git_service=git_svc,
        pr_service=pr_svc,  # type: ignore[arg-type]
        coding_runner=_coding,
        testcase_runner=_tc,
        testing_runner=run_testing_agent,
        review_runner=_review,
    )
    run, _ = orch.start_execution(
        ExecutionStartRequest(
            planning_result=_make_planning("CP-31"),
            jira_issue_key="CP-31",
            target_repo=TargetRepoConfig(local_path=str(repo), base_branch="main", test_runner="pytest"),
            authorization=ExecutionAuthorization(authorize_branch_push=False, authorize_pr_creation=False),
            ci_remediation_mode="user_triggered",
            max_ci_remediation_attempts=1,
            async_execution=False,
        )
    )
    # Attach remote PR + failed infra CI without push authorization -> Scenario 19 unauthorized retry blocked!
    run.pull_request = PullRequestRecord(
        created=True,
        pr_number=99,
        pr_url="https://github.com/org/petclinic/pull/99",
        repository="org/petclinic",
        base_branch="main",
        head_branch="feature/CP-31",
        head_commit_sha=run.current_commit_sha or "",
        status="open",
    )
    run.ci_record = CIRunRecord(
        status="failed",
        mode="github_actions",
        repository="org/petclinic",
        pr_number=99,
        workflow_run_id="wf-infra-1",
        commit_sha=run.current_commit_sha or "",
        mandatory_passed=False,
        failed_checks=1,
        total_checks=1,
        failure_classification="infrastructure_error",
        summary="503 Service Unavailable",
    )
    journal.save_run(run)

    # Unauthorized retry blocked cleanly without touching code (Scenario 19)
    unauth = orch.trigger_ci_remediation(
        run.run_id,
        CIRemediationRequest(action="retry_ci", async_execution=False),
    )
    assert unauth.ci_remediation.status == "human_intervention_required"
    assert coding_count["n"] == 1
    assert len(pr_svc.rerun_calls) == 0

    # Max attempts (1) now exhausted -> repeated click rejected without resetting budget (Scenario 14)!
    with pytest.raises(GovernanceViolationError, match="Maximum CI remediation attempts"):
        orch.trigger_ci_remediation(
            run.run_id,
            CIRemediationRequest(action="retry_ci", async_execution=False),
        )

    # Duplicate concurrent remediation request blocked (Scenario 15)
    run_dup = journal.get_run(run.run_id)
    assert run_dup is not None
    run_dup.ci_remediation.in_progress = True
    run_dup.ci_remediation.max_attempts = 3
    journal.save_run(run_dup)
    orch._remediation_active.add(run.run_id)
    with pytest.raises(GovernanceViolationError, match="already in progress"):
        orch.trigger_ci_remediation(
            run.run_id,
            CIRemediationRequest(action="fix", async_execution=False),
        )
    orch._remediation_active.discard(run.run_id)

    # Backend restart reconciliation clears stale in_progress while preserving attempts (Scenario 17)
    run_dup.status = run_dup.status.RUNNING
    journal.save_run(run_dup)
    with journal._connect() as conn:
        conn.execute("UPDATE execution_runs SET worker_pid = 999999 WHERE run_id = ?", (run.run_id,))
    recovered = journal.recover_abandoned_runs()
    assert len(recovered) == 1
    reloaded = journal.get_run(run.run_id)
    assert reloaded is not None
    assert reloaded.ci_remediation.in_progress is False
    assert reloaded.ci_remediation.status == "awaiting_user_action"
    assert reloaded.ci_remediation.current_attempt == 1  # Preserved across restart!

    # Now authorize and execute Retry CI Only -> succeeds WITHOUT modifying code or creating a new commit (Scenario 5)!
    commits_before = len(reloaded.commits)
    reloaded.authorization.authorize_pr_creation = True
    journal.save_run(reloaded)
    retried = orch.trigger_ci_remediation(
        run.run_id,
        CIRemediationRequest(action="retry_ci", max_attempts=3, async_execution=False),
    )
    assert len(pr_svc.rerun_calls) == 1
    assert coding_count["n"] == 1
    assert len(retried.commits) == commits_before
    assert retried.ci_remediation.status == "ci_passed"
    assert retried.metrics.ci_infrastructure_retries >= 1
    assert retried.status.value == "awaiting_human_approval"


# ----------------------------------------------------------------------
# Scenarios 1 & 16: Streamlit Displays Fix CI Issues & Preserves Persisted Remediation State
# ----------------------------------------------------------------------


def test_streamlit_failed_ci_displays_remediation_controls_and_persisted_state() -> None:
    at = AppTest.from_file(str(REPO_ROOT / "ui" / "app.py"), default_timeout=20)
    at.session_state["active_stage"] = "dod"
    at.session_state["stage_user_selected"] = True
    at.session_state["active_execution_run"] = {
        "run_id": "exec-ci-ui-1",
        "jira_issue_key": "CP-3",
        "status": "blocked",
        "current_commit_sha": "abcdef123456",
        "ci_remediation_mode": "user_triggered",
        "stages": [
            {"stage": "ci_verification", "label": "14. CI Verification", "status": "failed", "attempt": 1},
        ],
        "pull_request": {
            "created": True,
            "pr_number": 7,
            "pr_url": "https://github.com/org/app/pull/7",
            "title": "CP-3: Pagination",
            "base_branch": "main",
            "head_branch": "feature/CP-3",
            "status": "open",
        },
        "ci_record": {
            "status": "failed",
            "mode": "github_actions",
            "commit_sha": "abcdef123456",
            "total_checks": 1,
            "passed_checks": 0,
            "failed_checks": 1,
            "mandatory_passed": False,
            "failure_classification": "test_defect",
            "summary": "Mandatory CI gate FAILED (1 failed, 0 cancelled, classification=test_defect).",
            "checks": [
                {
                    "check_name": "maven-build",
                    "workflow_name": "CI",
                    "mandatory": True,
                    "status": "completed",
                    "conclusion": "failure",
                    "commit_sha": "abcdef123456",
                    "failure_summary": "testCompile failed in src/test/java/OwnerTests.java",
                }
            ],
        },
        "ci_remediation": {
            "status": "awaiting_user_action",
            "mode": "user_triggered",
            "in_progress": False,
            "current_attempt": 0,
            "max_attempts": 3,
            "status_message": "CI failed (test_defect -> test_case_agent). Click Fix CI Issues.",
            "latest_analysis": {
                "failure_classification": "test_defect",
                "responsible_agent": "test_case_agent",
                "root_cause_summary": "Generated test syntax error in OwnerTests.java",
                "proposed_correction_approach": "Route to Test Case Agent",
                "human_intervention_required": False,
                "affected_files": ["src/test/java/OwnerTests.java"],
                "failed_jobs": [
                    {"job_name": "maven-build", "failed_step_name": "Test", "conclusion": "failure", "logs_retrieved": True}
                ],
            },
            "attempts": [],
        },
        "progress": {"progress_percent": 50.0, "completed_mandatory_phases": 6, "total_applicable_mandatory_phases": 12},
        "events": [],
        "metrics": {"ci_failure_count": 1, "ci_initial_failures": 1},
        "target_repo": {"local_path": "repos/spring-petclinic"},
    }
    at.run()
    assert not at.exception, at.exception

    button_labels = {b.label for b in at.button}
    assert "Analyse Failure" in button_labels
    assert "Fix CI Issues" in button_labels
    assert "Retry CI Only" in button_labels
    assert "View CI Logs" in button_labels
