from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from coding_agent.config import REPO_ROOT, settings
from coding_agent.core.errors import GovernanceViolationError, WorkspaceIsolationError
from coding_agent.core.execution_journal import ExecutionJournal
from coding_agent.graph.execution_orchestrator import ExecutionOrchestrator
from coding_agent.integrations.github_pr_service import (
    GitHubPRService,
    build_pull_request_body,
    parse_valid_diff_lines,
)
from coding_agent.integrations.target_git_service import TargetGitService
from coding_agent.main import app
from coding_agent.schemas.execution import (
    AgentWorkOutput,
    ExecutionAuthorization,
    ExecutionRunStatus,
    ExecutionStageName,
    ExecutionStageStatus,
    ExecutionStartRequest,
    HumanPRReviewRequest,
    PRReviewRecord,
    PullRequestRecord,
    ReviewFindingRecord,
    TargetRepoConfig,
    compute_plan_digest,
    utc_now_iso,
)
from coding_agent.schemas.planning import (
    ApprovalState,
    DevelopmentTask,
    ExecutionMetrics,
    ImplementationPlan,
    JiraTicketRef,
    PlanningResult,
    RequirementAnalysis,
    RequirementInput,
    TaskBreakdown,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_temp_target_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real standalone Git target application repo + bare local remote."""
    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(remote, "init", "--bare", "-b", "main")

    repo = tmp_path / "target_app"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "remote", "add", "origin", remote.as_uri())

    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "visits.py").write_text(
        "from datetime import date\n\n\ndef can_schedule_visit(visit_date: date, today: date) -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_existing.py").write_text(
        "from datetime import date\nfrom app.visits import can_schedule_visit\n\n\n"
        "def test_weekday_future_allowed():\n"
        "    assert can_schedule_visit(date(2026, 12, 8), date(2026, 12, 7)) is True\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial target application commit")
    _git(repo, "push", "-u", "origin", "main")
    return repo, remote


def _sample_planning_result(*, approved: bool = True, jira_key: str = "CP-4") -> PlanningResult:
    req = RequirementInput(
        title=f"{jira_key}: Prevent weekend and past visit scheduling",
        description="Reject visit dates in the past or falling on Saturday/Sunday.",
        acceptance_criteria=[
            "Past visit dates are rejected",
            "Weekend visit dates (Saturday/Sunday) are rejected",
            "Future weekday visit dates are accepted",
        ],
        testing_criteria=[
            "Positive future weekday test",
            "Negative past and weekend tests",
            "Boundary today date test",
        ],
    )
    analysis = RequirementAnalysis(
        summary="Validate visit dates before scheduling.",
        functional_requirements=["Reject past dates", "Reject weekend dates"],
        non_functional_requirements=["Deterministic date validation"],
        ambiguities=[],
        assumptions=["ISO weekday 5 and 6 are Saturday and Sunday"],
        clarification_questions=[],
        testing_requirements=["Unit tests for past, weekend, today, and future weekday"],
        testing_gaps=[],
    )
    breakdown = TaskBreakdown(
        tasks=[
            DevelopmentTask(
                task_id="T1",
                title="Enforce weekday and non-past check in app/visits.py",
                description="Update can_schedule_visit to reject past and weekend dates.",
                dependencies=[],
            )
        ]
    )
    plan = ImplementationPlan(
        technical_approach="Update can_schedule_visit in app/visits.py and add unit tests.",
        architecture_changes=["app/visits.py validation guard"],
        implementation_steps=["Check visit_date >= today and visit_date.weekday() < 5"],
        testing_strategy=["Run pytest with positive, negative, boundary, and regression cases"],
        security_considerations=["Validate input types cleanly without side effects"],
        risks=["Timezone mismatches"],
    )
    return PlanningResult(
        requirement=req,
        jira_ticket=JiraTicketRef(
            key=jira_key,
            url=f"https://example.atlassian.net/browse/{jira_key}",
            created=False,
        ),
        analysis=analysis,
        breakdown=breakdown,
        plan=plan,
        execution_metrics=ExecutionMetrics(
            total_execution_seconds=1.2,
            requirement_analysis_seconds=0.3,
            task_breakdown_seconds=0.4,
            implementation_planning_seconds=0.5,
        ),
        thread_id="thread-cp4",
        approval=ApprovalState(
            status="approved" if approved else "pending",
            reviewer="tech-lead" if approved else None,
        ),
    )


def test_go_rejects_unapproved_plan_digest_mismatch_and_framework_repo(tmp_path: Path):
    journal = ExecutionJournal(tmp_path / "journal.sqlite3")
    git_svc = TargetGitService(journal=journal, workspace_root=tmp_path / "ws")
    orch = ExecutionOrchestrator(journal=journal, git_service=git_svc)
    repo, _ = _create_temp_target_repo(tmp_path)

    # 1. Unapproved plan rejected
    with pytest.raises(GovernanceViolationError):
        orch.start_execution(
            ExecutionStartRequest(
                planning_result=_sample_planning_result(approved=False),
                target_repo=TargetRepoConfig(local_path=str(repo)),
                async_execution=False,
            )
        )

    # 2. Plan digest mismatch rejected
    with pytest.raises(GovernanceViolationError):
        orch.start_execution(
            ExecutionStartRequest(
                planning_result=_sample_planning_result(approved=True),
                plan_digest="0" * 64,
                target_repo=TargetRepoConfig(local_path=str(repo)),
                async_execution=False,
            )
        )

    # 3. Capstone framework repository itself rejected as target repo
    with pytest.raises(GovernanceViolationError):
        orch.start_execution(
            ExecutionStartRequest(
                planning_result=_sample_planning_result(approved=True),
                target_repo=TargetRepoConfig(local_path=str(REPO_ROOT)),
                async_execution=False,
            )
        )


def test_end_to_end_post_go_pipeline_parallel_correction_commit_push_pr_review_and_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    repo, remote = _create_temp_target_repo(tmp_path)
    journal = ExecutionJournal(tmp_path / "journal.sqlite3")
    git_svc = TargetGitService(journal=journal, workspace_root=tmp_path / "ws")

    # Enable push & DEV validation policy strictly against our local temp bare remote
    monkeypatch.setattr(settings, "allow_remote_git_push", True)
    monkeypatch.setattr(settings, "allow_github_pr_creation", True)
    monkeypatch.setattr(settings, "allow_dev_validation_deploy", True)

    review_calls = {"count": 0}
    coding_calls = {"count": 0}

    def fake_coding_runner(**kwargs) -> AgentWorkOutput:
        coding_calls["count"] += 1
        ws = Path(kwargs["workspace_path"])
        started = utc_now_iso()
        time.sleep(0.08)  # Ensure measurable parallel overlap with Test Case Agent
        if coding_calls["count"] == 1:
            # First pass: works for tests, triggers a review defect to exercise post-review correction
            (ws / "app" / "visits.py").write_text(
                "from datetime import date\n\n\n"
                "def can_schedule_visit(visit_date: date, today: date) -> bool:\n"
                "    if visit_date < today:\n"
                "        return False\n"
                "    return visit_date.weekday() < 5\n",
                encoding="utf-8",
            )
        else:
            # Correction pass: add explicit docstring & type guard requested by Review Agent
            (ws / "app" / "visits.py").write_text(
                "from datetime import date\n\n\n"
                "def can_schedule_visit(visit_date: date, today: date) -> bool:\n"
                '    """Allow scheduling only on non-past weekdays (Mon-Fri)."""\n'
                "    if not isinstance(visit_date, date) or not isinstance(today, date):\n"
                '        raise TypeError("visit_date and today must be date instances")\n'
                "    return visit_date >= today and visit_date.weekday() < 5\n",
                encoding="utf-8",
            )
        mod, cre, dele, diff, digest = git_svc.collect_worktree_changes(ws, kwargs["base_commit_sha"])
        return AgentWorkOutput(
            agent_name="coding_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=started,
            completed_at=utc_now_iso(),
            duration_seconds=0.08,
            modified_files=mod,
            created_files=cre,
            deleted_files=dele,
            unified_diff=diff,
            artifact_digest=digest,
            decisions=["Enforced non-past weekday visit validation."],
            requirement_mapping={"AC1": ["app/visits.py"], "AC2": ["app/visits.py"], "AC3": ["app/visits.py"]},
            provider="test-double",
            model="coding-sim",
        )

    def fake_testcase_runner(**kwargs) -> AgentWorkOutput:
        ws = Path(kwargs["workspace_path"])
        started = utc_now_iso()
        time.sleep(0.08)  # Real concurrent overlap with Coding Agent
        (ws / "tests" / "test_cp4_visits.py").write_text(
            "from datetime import date\n"
            "from app.visits import can_schedule_visit\n\n\n"
            "def test_past_date_rejected():\n"
            "    assert can_schedule_visit(date(2026, 12, 6), date(2026, 12, 7)) is False\n\n\n"
            "def test_weekend_rejected():\n"
            "    assert can_schedule_visit(date(2026, 12, 12), date(2026, 12, 7)) is False\n"
            "    assert can_schedule_visit(date(2026, 12, 13), date(2026, 12, 7)) is False\n\n\n"
            "def test_today_boundary_allowed():\n"
            "    assert can_schedule_visit(date(2026, 12, 7), date(2026, 12, 7)) is True\n",
            encoding="utf-8",
        )
        mod, cre, dele, diff, digest = git_svc.collect_worktree_changes(ws, kwargs["base_commit_sha"])
        return AgentWorkOutput(
            agent_name="test_case_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=started,
            completed_at=utc_now_iso(),
            duration_seconds=0.08,
            modified_files=mod,
            created_files=cre,
            deleted_files=dele,
            unified_diff=diff,
            artifact_digest=digest,
            decisions=["Generated positive, negative, and boundary visit tests."],
            requirement_mapping={
                "AC1": ["tests/test_cp4_visits.py"],
                "AC2": ["tests/test_cp4_visits.py"],
                "AC3": ["tests/test_cp4_visits.py"],
            },
            test_framework="pytest",
            provider="test-double",
            model="testcase-sim",
        )

    def fake_review_runner(**kwargs) -> PRReviewRecord:
        review_calls["count"] += 1
        head_sha = kwargs["head_commit_sha"]
        if review_calls["count"] == 1:
            return PRReviewRecord(
                review_id="rev-pass-1",
                reviewed_commit_sha=head_sha,
                pr_number=kwargs.get("pr_number"),
                pr_url=kwargs.get("pr_url"),
                verdict="request_changes",
                summary="Add explicit date type validation guard.",
                findings=[
                    ReviewFindingRecord(
                        finding_id="PR-REV-001",
                        severity="high",
                        category="correctness",
                        file_path="app/visits.py",
                        line_number=4,
                        description="Add explicit isinstance(..., date) guard.",
                        supporting_evidence=f"commit:{head_sha[:10]}",
                        recommended_correction="Validate visit_date and today are date instances.",
                        associated_acceptance_criterion="AC1",
                        reviewed_commit_sha=head_sha,
                        confirmed=True,
                        actionable=True,
                        responsible_agent="coding_agent",
                    )
                ],
                confirmed_count=1,
                unverified_count=0,
                agreement_ratio=1.0,
                duration_seconds=0.05,
            )
        return PRReviewRecord(
            review_id="rev-pass-2",
            reviewed_commit_sha=head_sha,
            pr_number=kwargs.get("pr_number"),
            pr_url=kwargs.get("pr_url"),
            verdict="approve",
            summary="All defects resolved; ready for human approval.",
            findings=[],
            confirmed_count=0,
            unverified_count=0,
            agreement_ratio=1.0,
            duration_seconds=0.04,
        )

    class StubPRService(GitHubPRService):
        def __init__(self) -> None:
            super().__init__(token="")
            self.created_calls = 0

        def create_or_update_pull_request(self, *, run, policy_enabled, user_authorized) -> PullRequestRecord:
            self.created_calls += 1
            body = build_pull_request_body(run)
            assert "## Requirement Details" in body
            assert "## Implementation Details" in body
            assert "## Testing Details" in body
            assert "## Validation Details" in body
            assert "## Execution Details" in body
            return PullRequestRecord(
                created=True,
                reused_existing=self.created_calls > 1,
                pr_number=42,
                pr_url="https://github.com/example/target-app/pull/42",
                repository="example/target-app",
                title=f"{run.jira_issue_key}: Prevent weekend and past visit scheduling",
                base_branch="main",
                base_commit_sha=run.branch_workspace.base_commit_sha,
                head_branch=run.branch_workspace.feature_branch,
                head_commit_sha=run.current_commit_sha or "",
                status="open",
                body_markdown=body,
            )

    pr_service = StubPRService()
    orch = ExecutionOrchestrator(
        journal=journal,
        git_service=git_svc,
        pr_service=pr_service,
        coding_runner=fake_coding_runner,
        testcase_runner=fake_testcase_runner,
        review_runner=fake_review_runner,
    )

    planning_res = _sample_planning_result(approved=True, jira_key="CP-4")
    digest = compute_plan_digest(planning_res.requirement, planning_res.plan, planning_res.breakdown)

    req = ExecutionStartRequest(
        planning_result=planning_res,
        plan_digest=digest,
        jira_issue_key="CP-4",
        target_repo=TargetRepoConfig(
            local_path=str(repo),
            base_branch="main",
            git_remote="origin",
            github_owner="example",
            github_repo="target-app",
        ),
        authorization=ExecutionAuthorization(
            authorize_branch_push=True,
            authorize_pr_creation=True,
            authorize_pr_review_comments=False,
            authorize_dev_validation=True,
            authorized_by="tech-lead",
        ),
        async_execution=False,
    )

    run, created = orch.start_execution(req)
    assert created is True
    assert run.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL, (
        f"status={run.status}, stage={run.current_stage}, failure={run.failure_reason}"
    )
    assert run.branch_workspace is not None
    assert run.branch_workspace.feature_branch == "feature/CP-4"
    # Parallel execution overlap verified
    assert run.metrics.parallel_overlap_seconds > 0.0
    # Real pytest executed against integrated feature workspace
    assert run.testing_evidence is not None
    assert run.testing_evidence.evidence_verified is True
    assert run.testing_evidence.passed_tests == 4
    assert run.testing_evidence.failed_tests == 0
    # Post-review correction produced 2nd commit on SAME branch & reused PR #42
    assert len(run.commits) == 2
    assert run.commits[0].branch_name == "feature/CP-4"
    assert run.commits[1].branch_name == "feature/CP-4"
    assert run.pull_request is not None and run.pull_request.pr_number == 42
    assert run.pull_request.reused_existing is True
    assert run.review_history[0].stale is True
    assert run.review_history[1].stale is False
    # Remote bare repo received the latest pushed commit SHA
    remote_sha = _git(remote, "rev-parse", "refs/heads/feature/CP-4")
    assert remote_sha == run.current_commit_sha

    # Duplicate GO click returns the exact same active run without re-executing
    dup_run, dup_created = orch.start_execution(req)
    assert dup_created is False
    assert dup_run.run_id == run.run_id

    # Stale commit SHA rejected at Human Approval gate
    with pytest.raises(GovernanceViolationError):
        orch.submit_human_pr_review(
            run.run_id,
            HumanPRReviewRequest(
                decision="approve",
                head_commit_sha=run.commits[0].commit_sha,
                reviewer="tech-lead",
            ),
        )

    # Human approves exact current head commit -> runs DEV Validation + Scoring & Reporting
    completed = orch.submit_human_pr_review(
        run.run_id,
        HumanPRReviewRequest(
            decision="approve",
            head_commit_sha=run.current_commit_sha,
            reviewer="tech-lead",
            comments="Looks solid after type guard correction.",
            active_review_seconds=120.0,
        ),
    )
    assert completed.status == ExecutionRunStatus.COMPLETED
    assert completed.dev_validation is not None and completed.dev_validation.passed is True
    assert completed.metrics.first_pass_score is not None
    assert completed.metrics.final_score is not None
    assert completed.metrics.human_active_review_seconds == 120.0
    assert completed.metrics.commit_count == 2
    assert completed.metrics.correction_cycles == 1
    assert any(
        s.stage == ExecutionStageName.SCORING_REPORTING and s.status == ExecutionStageStatus.COMPLETED
        for s in completed.stages
    )


def test_branch_ownership_refuses_unrelated_existing_branch(tmp_path: Path):
    repo, _ = _create_temp_target_repo(tmp_path)
    _git(repo, "branch", "feature/CP-99")  # Unmanaged pre-existing branch
    journal = ExecutionJournal(tmp_path / "journal.sqlite3")
    git_svc = TargetGitService(journal=journal, workspace_root=tmp_path / "ws")

    with pytest.raises(WorkspaceIsolationError):
        git_svc.prepare_feature_branch_and_workspaces(
            run_id="exec-new-run",
            jira_issue_key="CP-99",
            target_cfg=TargetRepoConfig(local_path=str(repo)),
        )


def test_parse_valid_diff_lines_and_api_routes(tmp_path: Path):
    diff = (
        "diff --git a/app/visits.py b/app/visits.py\n"
        "--- a/app/visits.py\n"
        "+++ b/app/visits.py\n"
        "@@ -1,3 +1,5 @@\n"
        " from datetime import date\n"
        "+# guard\n"
        " def f():\n"
        "+    return True\n"
    )
    lines = parse_valid_diff_lines(diff)
    assert 2 in lines["app/visits.py"]
    assert 4 in lines["app/visits.py"]

    client = TestClient(app)
    resp = client.get("/executions")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)

    rec = client.post("/executions/recover")
    assert rec.status_code == 200
    assert "recovered_count" in rec.json()
