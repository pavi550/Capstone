from __future__ import annotations

import hashlib
import inspect
import json
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any
from uuid import uuid4

from coding_agent.agents.coding_executor import run_coding_agent
from coding_agent.agents.pr_review_executor import run_pr_review_agent
from coding_agent.agents.testcase_generator import run_test_case_agent
from coding_agent.agents.testing_executor import (
    classify_test_failure,
    run_testing_agent,
    terminate_execution_subprocesses,
)
from coding_agent.agents.validation_executor import run_validation_agent
from coding_agent.config import settings
from coding_agent.core.errors import GovernanceViolationError, WorkspaceIsolationError
from coding_agent.core.execution_journal import (
    ExecutionJournal,
    default_stage_records,
    get_execution_journal,
)
from coding_agent.core.logging_config import (
    bind_context_for_worker,
    get_logger,
    log_audit_event,
    log_context,
    log_event,
)
from coding_agent.core.ui_status import evaluate_final_approval_prerequisites
from coding_agent.integrations.dev_validation_service import run_dev_validation
from coding_agent.integrations.github_pr_service import (
    GitHubPRService,
    analyse_ci_failure,
    classify_ci_failure,
    evaluate_ci_check_records,
)
from coding_agent.integrations.target_git_service import (
    TargetGitService,
    resolve_target_repo_config,
    scrub_secrets,
    validate_jira_issue_key,
)
from coding_agent.knowledge.context_service import build_repository_context_bundle
from coding_agent.schemas.execution import (
    ALL_EXECUTION_STAGES,
    AgentWorkOutput,
    CICheckRecord,
    CIFailedJobEvidence,
    CIFailureAnalysisRecord,
    CIRemediationAttemptRecord,
    CIRemediationRequest,
    CIRemediationState,
    CIRunRecord,
    CorrectionAttemptRecord,
    ExecutionAuthorizeRequest,
    ExecutionCancelAndRestartRequest,
    ExecutionCancelAndRestartResponse,
    ExecutionMetricsSnapshot,
    ExecutionRecoverySummary,
    ExecutionResumeRequest,
    ExecutionRunRecord,
    ExecutionRunStatus,
    ExecutionStageName,
    ExecutionStageStatus,
    ExecutionStartRequest,
    HumanApprovalRecord,
    HumanPRReviewRequest,
    PRReviewRecord,
    RunFullRegressionRequest,
    StageExecutionRecord,
    TestingMode,
    compute_plan_digest,
    utc_now_iso,
)
from coding_agent.schemas.planning import (
    ApprovalState,
    ExecutionMetrics,
    PlanningResult,
    RequirementAnalysis,
    TaskBreakdown,
)
from coding_agent.schemas.scoring import ScoringInput
from coding_agent.stages.scoring.service import evaluate_scoring

logger = get_logger("coding_agent.orchestrator")
github_service_logger = get_logger("coding_agent.service.github")
ci_service_logger = get_logger("coding_agent.service.ci")


class ExecutionOrchestrator:
    """End-to-end 16-stage automated enterprise SDLC execution orchestrator after plan GO."""

    def __init__(
        self,
        *,
        journal: ExecutionJournal | None = None,
        git_service: TargetGitService | None = None,
        pr_service: GitHubPRService | None = None,
        coding_runner: Callable[..., AgentWorkOutput] = run_coding_agent,
        testcase_runner: Callable[..., AgentWorkOutput] = run_test_case_agent,
        testing_runner: Callable[..., Any] = run_testing_agent,
        validation_runner: Callable[..., Any] = run_validation_agent,
        review_runner: Callable[..., PRReviewRecord] = run_pr_review_agent,
        dev_validation_runner: Callable[..., Any] = run_dev_validation,
    ) -> None:
        self.journal = journal or get_execution_journal()
        self.git_service = git_service or TargetGitService(journal=self.journal)
        self.pr_service = pr_service or GitHubPRService()
        self.coding_runner = coding_runner
        self.testcase_runner = testcase_runner
        self.testing_runner = testing_runner
        self.validation_runner = validation_runner
        self.review_runner = review_runner
        self.dev_validation_runner = dev_validation_runner
        self._active_threads: dict[str, threading.Thread] = {}
        self._in_flight_ops: set[str] = set()
        self._restart_in_flight: set[str] = set()
        self._remediation_active: set[str] = set()
        self._remediation_cancel: set[str] = set()
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Stage helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _stage(run: ExecutionRunRecord, name: ExecutionStageName) -> StageExecutionRecord:
        for s in run.stages:
            if s.stage == name:
                return s
        raise KeyError(f"Unknown stage {name}")

    def _start_stage(self, run: ExecutionRunRecord, name: ExecutionStageName, summary: str = "") -> float:
        st = self._stage(run, name)
        st.status = ExecutionStageStatus.RUNNING
        st.invalidated = False
        st.started_at = utc_now_iso()
        st.completed_at = None
        st.attempt += 1
        st.error = None
        st.current_activity = summary or f"Executing {st.label}"
        if summary:
            st.summary = summary
        run.current_stage = name
        self.journal.save_run(run)
        self.journal.append_event(run.run_id, name.value, "info", summary or f"Started {st.label}.")
        log_event(
            logger,
            logging.INFO,
            summary or f"Started {st.label}.",
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=name.value,
            agent=name.value,
            event_type="stage_started",
            extra_data={"attempt": st.attempt},
        )
        return time.perf_counter()

    def _finish_stage(
        self,
        run: ExecutionRunRecord,
        name: ExecutionStageName,
        t0: float,
        *,
        status: ExecutionStageStatus = ExecutionStageStatus.COMPLETED,
        summary: str = "",
        error: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> float:
        st = self._stage(run, name)
        elapsed = round(max(time.perf_counter() - t0, 0.0), 3)
        st.status = status
        st.invalidated = False
        st.completed_at = utc_now_iso()
        st.duration_seconds = round((st.duration_seconds or 0.0) + elapsed, 3)
        st.current_activity = ""
        if summary:
            st.summary = summary
        st.error = error
        if metadata:
            st.metadata.update(metadata)
        self.journal.save_run(run)
        level = "error" if status in {ExecutionStageStatus.FAILED, ExecutionStageStatus.BLOCKED} else "info"
        self.journal.append_event(run.run_id, name.value, level, error or summary or f"Finished {st.label}.")
        log_lvl = (
            logging.ERROR
            if status in {ExecutionStageStatus.FAILED, ExecutionStageStatus.BLOCKED}
            else (logging.WARNING if status == ExecutionStageStatus.SKIPPED else logging.INFO)
        )
        log_event(
            logger,
            log_lvl,
            error or summary or f"Finished {st.label}.",
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=name.value,
            agent=name.value,
            event_type="stage_finished",
            duration_ms=round(elapsed * 1000.0, 2),
            extra_data={"status": status.value, **(metadata or {})},
        )
        return elapsed

    def _check_cancelled(self, run: ExecutionRunRecord) -> bool:
        if self.journal.is_cancelled(run.run_id):
            run.cancel_requested = True
            run.status = ExecutionRunStatus.CANCELLED
            run.completed_at = utc_now_iso()
            run.failure_reason = "Execution cancelled by user."
            for st in run.stages:
                if st.status in {ExecutionStageStatus.RUNNING, ExecutionStageStatus.RETRYING}:
                    st.status = ExecutionStageStatus.CANCELLED
                    st.completed_at = run.completed_at
            self.journal.save_run(run)
            released = self.journal.release_branch_owner(
                run_id=run.run_id,
                reason="Execution worker stopped after cancellation.",
            )
            self.journal.append_event(run.run_id, run.current_stage.value, "warning", "Execution cancelled.")
            log_event(
                logger,
                logging.INFO,
                "Execution cancellation completed; worker exited cleanly.",
                service="orchestrator",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=run.current_stage.value,
                event_type="cancellation_completed",
                extra_data={"released_branches": [b["branch_name"] for b in released]},
            )
            if released:
                log_event(
                    logger,
                    logging.INFO,
                    f"Released branch ownership for cancelled execution '{run.run_id}': "
                    f"{', '.join(b['branch_name'] for b in released)}.",
                    service="orchestrator",
                    jira_issue_key=run.jira_issue_key,
                    execution_id=run.run_id,
                    thread_id=run.thread_id,
                    phase=run.current_stage.value,
                    event_type="branch_ownership_released",
                    extra_data={"branches": released},
                )
            return True
        return False

    # ------------------------------------------------------------------
    # GO Trigger (Section 3)
    # ------------------------------------------------------------------

    def start_execution(
        self,
        request: ExecutionStartRequest,
        *,
        restarted_from_run_id: str | None = None,
    ) -> tuple[ExecutionRunRecord, bool]:
        """Validate approved plan + permissions, deduplicate repeated clicks, and start execution.

        Returns (run_record, created_new).
        """
        planning = request.planning_result
        if planning.approval is None or planning.approval.status != "approved":
            raise GovernanceViolationError(
                "GO execution can only start after the implementation plan has been approved."
            )

        computed_digest = compute_plan_digest(
            planning.requirement, planning.plan, planning.breakdown
        )
        if request.plan_digest and request.plan_digest.strip() != computed_digest:
            raise GovernanceViolationError(
                "Approved implementation plan digest mismatch. Re-approve the modified plan before clicking GO."
            )

        # Resolve & validate Jira issue key
        raw_jira = (
            (request.jira_issue_key or "").strip()
            or (planning.jira_ticket.key if planning.jira_ticket else "").strip()
        )
        if not raw_jira:
            # Extract prefix like "CP-2:" from title if present
            title = planning.requirement.title.strip()
            if ":" in title:
                candidate = title.split(":", 1)[0].strip()
                try:
                    raw_jira = validate_jira_issue_key(candidate)
                except ValueError:
                    raw_jira = ""
        if not raw_jira:
            raise ValueError(
                "A valid Jira issue key (e.g., CP-2) is required to create the Jira-based feature branch."
            )
        jira_key = validate_jira_issue_key(raw_jira)
        jira_url = request.jira_issue_url or (planning.jira_ticket.url if planning.jira_ticket else None)

        # Resolve and validate target repository separation & base branch
        target_cfg = resolve_target_repo_config(request.target_repo)
        self.git_service.resolve_and_validate_target_repo(target_cfg)

        eff_skip_testing = bool(request.skip_testing)
        eff_skip_validation = bool(request.skip_validation)
        eff_skip_both = bool(eff_skip_testing and eff_skip_validation)

        idem_key = (
            (request.idempotency_key or "").strip()
            or hashlib.sha256(
                f"{jira_key}:{computed_digest}:{target_cfg.local_path}:"
                f"{int(eff_skip_testing)}:{int(eff_skip_validation)}:{target_cfg.test_runner}".encode()
            ).hexdigest()[:32]
        )

        # Prevent duplicate execution caused by repeated GO clicks without silently returning
        # an older diagnostic/skipped run when the user has now re-enabled Testing or Validation!
        with self._lock:
            existing = self.journal.find_active_by_idempotency(
                idempotency_key=idem_key,
                plan_digest=computed_digest,
                jira_issue_key=jira_key,
            )
            if existing is not None:
                existing_skip_t = bool(existing.skip_testing or existing.skip_testing_and_validation)
                existing_skip_v = bool(existing.skip_validation or existing.skip_testing_and_validation)
                same_gate_config = (
                    existing_skip_t == eff_skip_testing and existing_skip_v == eff_skip_validation
                )
                if same_gate_config:
                    self.journal.append_event(
                        existing.run_id,
                        ExecutionStageName.PLAN_APPROVAL.value,
                        "info",
                        "Duplicate GO click detected; returning existing active execution run.",
                    )
                    return existing, False

                can_supersede = (
                    request.supersede_skipped_run
                    and (existing_skip_t or existing_skip_v)
                    and existing.status
                    in {
                        ExecutionRunStatus.AWAITING_HUMAN_APPROVAL,
                        ExecutionRunStatus.AWAITING_AUTHORIZATION,
                    }
                )
                if can_supersede:
                    self.journal.request_cancel(
                        existing.run_id,
                        reason=(
                            f"Superseded by fresh execution for {jira_key} with "
                            f"skip_testing={eff_skip_testing}, skip_validation={eff_skip_validation}."
                        ),
                    )
                else:
                    raise GovernanceViolationError(
                        f"Existing execution '{existing.run_id}' for {jira_key} is still active "
                        f"(status='{existing.status.value}', skip_testing={existing_skip_t}, "
                        f"skip_validation={existing_skip_v}). Cancel or supersede it to start a fresh run "
                        f"with skip_testing={eff_skip_testing}, skip_validation={eff_skip_validation}."
                    )

            run_id = f"exec-{uuid4().hex[:12]}"
            stages = default_stage_records()
            now = utc_now_iso()
            plan_metrics = planning.execution_metrics
            req_secs = float(plan_metrics.requirement_analysis_seconds) if plan_metrics else None
            plan_gen_secs = (
                round(
                    float(plan_metrics.task_breakdown_seconds)
                    + float(plan_metrics.implementation_planning_seconds),
                    3,
                )
                if plan_metrics
                else None
            )
            stage_by_name = {s.stage: s for s in stages}
            # Populate Phases 1-4 from verified planning & GO records
            s_req = stage_by_name[ExecutionStageName.REQUIREMENT_ANALYSIS]
            s_req.status = ExecutionStageStatus.COMPLETED
            s_req.started_at = now
            s_req.completed_at = now
            s_req.attempt = 1
            s_req.duration_seconds = req_secs
            s_req.summary = f"Analyzed requirement '{planning.requirement.title}'."

            s_plan = stage_by_name[ExecutionStageName.IMPLEMENTATION_PLAN]
            s_plan.status = ExecutionStageStatus.COMPLETED
            s_plan.started_at = now
            s_plan.completed_at = now
            s_plan.attempt = 1
            s_plan.duration_seconds = plan_gen_secs
            s_plan.summary = (
                f"Generated plan with {len(planning.plan.implementation_steps)} step(s) and "
                f"{len(planning.breakdown.tasks)} task(s)."
            )

            s_app = stage_by_name[ExecutionStageName.PLAN_APPROVAL]
            s_app.status = ExecutionStageStatus.COMPLETED
            s_app.started_at = planning.approval.requested_at or now
            s_app.completed_at = planning.approval.decided_at or now
            s_app.attempt = 1
            s_app.summary = f"Approved by {planning.approval.reviewer or 'reviewer'} (digest={computed_digest[:12]})."

            s_go = stage_by_name[ExecutionStageName.GO_INITIATION]
            s_go.status = ExecutionStageStatus.COMPLETED
            s_go.started_at = now
            s_go.completed_at = now
            s_go.attempt = 1
            s_go.summary = (
                f"GO verified for {jira_key} -> target={target_cfg.local_path} (base={target_cfg.base_branch})."
            )

            auth = request.authorization.model_copy(
                update={
                    "authorized_at": request.authorization.authorized_at or now,
                    "authorized_by": request.authorization.authorized_by
                    or planning.approval.reviewer
                    or "operator",
                }
            )
            req_checks = list(request.required_ci_checks) or [
                c.strip() for c in settings.required_ci_checks.split(",") if c.strip()
            ]
            perm_skipped = list(request.permitted_skipped_ci_checks) or [
                c.strip() for c in settings.permitted_skipped_ci_checks.split(",") if c.strip()
            ]
            require_remote = (
                request.require_remote_ci
                if request.require_remote_ci is not None
                else settings.require_remote_ci
            )
            eff_skip_testing = bool(request.skip_testing)
            eff_skip_validation = bool(request.skip_validation)
            eff_skip_both = bool(eff_skip_testing and eff_skip_validation)
            run = ExecutionRunRecord(
                run_id=run_id,
                idempotency_key=idem_key,
                thread_id=planning.thread_id,
                jira_issue_key=jira_key,
                jira_issue_url=jira_url,
                jira_actual_status=request.jira_actual_status or "Unknown",
                jira_ticket=planning.jira_ticket,
                requirement=planning.requirement,
                approved_plan=planning.plan,
                task_breakdown=planning.breakdown,
                plan_digest=computed_digest,
                target_repo=target_cfg,
                authorization=auth,
                max_correction_attempts=(
                    request.max_correction_attempts
                    if request.max_correction_attempts is not None
                    else settings.max_correction_attempts
                ),
                allow_local_offline_ci_fallback=request.allow_local_offline_ci_fallback,
                require_remote_ci=require_remote,
                required_ci_checks=req_checks,
                permitted_skipped_ci_checks=perm_skipped,
                continue_on_test_validation_failure=request.continue_on_test_validation_failure,
                skip_testing=eff_skip_testing,
                skip_validation=eff_skip_validation,
                skip_testing_and_validation=eff_skip_both,
                testing_mode=request.testing_mode or settings.testing_mode,
                ci_remediation_mode=request.ci_remediation_mode,
                ci_remediation=CIRemediationState(
                    mode=request.ci_remediation_mode,
                    max_attempts=request.max_ci_remediation_attempts,
                ),
                execution_classification=(
                    "diagnostic_skipped_local_gates"
                    if (eff_skip_testing or eff_skip_validation or request.continue_on_test_validation_failure)
                    else "standard_benchmark"
                ),
                status=ExecutionRunStatus.QUEUED,
                current_stage=ExecutionStageName.BRANCH_CREATION,
                stages=stages,
                metrics=ExecutionMetricsSnapshot(
                    requirement_analysis_seconds=req_secs,
                    plan_generation_seconds=plan_gen_secs,
                    local_testing_mode=request.testing_mode or settings.testing_mode,
                ),
                restarted_from_run_id=restarted_from_run_id,
            )
            self.journal.create_run(run)
            self.journal.append_event(
                run.run_id,
                ExecutionStageName.PLAN_APPROVAL.value,
                "info",
                f"GO triggered for {jira_key}; starting automated SDLC workflow.",
                {
                    "plan_digest": computed_digest[:16],
                    "target_repo": target_cfg.local_path,
                    "restarted_from_run_id": restarted_from_run_id,
                },
            )
            log_event(
                logger,
                logging.INFO,
                f"Generated new execution '{run.run_id}' for {jira_key} "
                f"(skip_testing={eff_skip_testing}, skip_validation={eff_skip_validation}).",
                service="orchestrator",
                jira_issue_key=jira_key,
                execution_id=run.run_id,
                thread_id=planning.thread_id,
                phase=ExecutionStageName.GO_INITIATION.value,
                event_type="new_execution_generated",
                extra_data={
                    "target_repo": target_cfg.local_path,
                    "skip_testing": eff_skip_testing,
                    "skip_validation": eff_skip_validation,
                    "restarted_from_run_id": restarted_from_run_id,
                },
            )

            if request.async_execution:
                self._launch_background(run.run_id, self._execute_pipeline_from_branch)
                return self.journal.get_run(run.run_id) or run, True

        self._execute_pipeline_from_branch(run.run_id)
        return self.journal.get_run(run.run_id) or run, True

    def _is_worker_active(self, run_id: str) -> bool:
        with self._lock:
            thread = self._active_threads.get(run_id)
            return bool(thread is not None and thread.is_alive())

    def _launch_background(self, run_id: str, fn: Callable[[str], None]) -> None:
        def _wrapped(rid: str) -> None:
            try:
                fn(rid)
            finally:
                with self._lock:
                    if self._active_threads.get(rid) is threading.current_thread():
                        self._active_threads.pop(rid, None)

        thread = threading.Thread(
            target=_wrapped,
            args=(run_id,),
            name=f"sdlc-exec-{run_id}",
            daemon=True,
        )
        with self._lock:
            self._active_threads[run_id] = thread
        thread.start()

    # ------------------------------------------------------------------
    # Main automated pipeline: Branch -> Parallel -> Integrate -> Test -> Validate -> Commit -> Push -> PR -> CI -> Review -> Human Gate
    # ------------------------------------------------------------------

    def _execute_pipeline_from_branch(self, run_id: str) -> None:
        run = self.journal.get_run(run_id, include_events=False)
        if run is None:
            return
        with log_context(
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="orchestrator",
        ):
            self._execute_pipeline_from_branch_body(run)

    def _execute_pipeline_from_branch_body(self, run: ExecutionRunRecord) -> None:
        run.status = ExecutionRunStatus.RUNNING
        self.journal.save_run(run)
        log_event(
            logger,
            logging.INFO,
            f"Starting automated SDLC pipeline for {run.jira_issue_key} ({run.run_id}).",
            event_type="pipeline_started",
            extra_data={"target_repo": run.target_repo.local_path, "plan_digest": run.plan_digest[:16]},
        )

        try:
            # --- Stage 2: Feature Branch & Isolated Worktrees ---
            if self._check_cancelled(run):
                return
            t0 = self._start_stage(
                run,
                ExecutionStageName.BRANCH_CREATION,
                f"Creating Jira feature branch for {run.jira_issue_key} and isolated worktrees.",
            )
            bw = self.git_service.prepare_feature_branch_and_workspaces(
                run_id=run.run_id,
                jira_issue_key=run.jira_issue_key,
                target_cfg=run.target_repo,
            )
            run.branch_workspace = bw
            run.metrics.branch_creation_seconds = self._finish_stage(
                run,
                ExecutionStageName.BRANCH_CREATION,
                t0,
                summary=f"Branch '{bw.feature_branch}' ready at base {bw.base_commit_sha[:10]}.",
                metadata={"feature_branch": bw.feature_branch, "base_commit_sha": bw.base_commit_sha},
            )

            # Gather repository context once for both parallel agents
            repo_bundle = build_repository_context_bundle(
                requirement=run.requirement,
                target_repo_path=bw.target_repo_path,
                refresh_github=False,
            )

            # --- Stages 3 & 4: Parallel Coding Agent & Test Case Agent ---
            if self._check_cancelled(run):
                return
            if not self._run_parallel_development(run, repo_bundle):
                return

            # --- Stage 5: Code & Test Integration ---
            if self._check_cancelled(run):
                return
            if not self._run_integration(run):
                # Attempt bounded conflict resolution via Coding Agent if conflicts occurred
                integ = run.integration_result
                if integ and integ.conflicting_files and len(run.correction_history) < run.max_correction_attempts:
                    self._apply_targeted_correction(
                        run=run,
                        phase="pre_pr",
                        responsible="coding_agent",
                        reasons=[
                            f"Resolve conflicting edits with Test Case Agent on: {', '.join(integ.conflicting_files)}"
                        ],
                        repo_bundle=repo_bundle,
                    )
                    if not self._run_integration(run):
                        self._fail_run(run, "Integration conflict remained unresolved after correction.")
                        return
                else:
                    self._fail_run(
                        run,
                        integ.summary if integ else "Code and test integration failed.",
                        blocked=bool(integ and integ.protected_file_violations),
                    )
                    return

            # --- Stages 6 & 7 + Pre-PR Bounded Correction Loop ---
            if self._check_cancelled(run):
                return
            if not self._run_testing_validation_and_pre_pr_corrections(run, repo_bundle):
                return

            # --- Stage 8: Verified Git Commit ---
            if self._check_cancelled(run):
                return
            self._run_git_commit(run, attempt=1)

            # --- Stages 9 -> 14: Push, PR, CI, Review, Post-Review Correction, Human Gate ---
            self._continue_from_publication(run.run_id)

        except (GovernanceViolationError, WorkspaceIsolationError) as exc:
            self._fail_run(run, scrub_secrets(str(exc)), blocked=True)
        except Exception as exc:  # noqa: BLE001
            self._fail_run(run, f"{type(exc).__name__}: {scrub_secrets(str(exc))}", blocked=False)

    def _run_parallel_development(self, run: ExecutionRunRecord, repo_bundle: Any) -> bool:
        bw = run.branch_workspace
        if bw is None:
            raise RuntimeError("Branch workspace must be initialized before parallel development.")
        input_digest = hashlib.sha256(
            f"{run.plan_digest}:{bw.base_commit_sha}".encode()
        ).hexdigest()

        coding_st = self._stage(run, ExecutionStageName.CODING_AGENT)
        test_st = self._stage(run, ExecutionStageName.TEST_CASE_AGENT)
        coding_st.status = ExecutionStageStatus.RUNNING
        coding_st.started_at = utc_now_iso()
        coding_st.attempt += 1
        test_st.status = ExecutionStageStatus.RUNNING
        test_st.started_at = utc_now_iso()
        test_st.attempt += 1
        run.current_stage = ExecutionStageName.CODING_AGENT
        self.journal.save_run(run)
        self.journal.append_event(
            run.run_id,
            "parallel_development",
            "info",
            "Starting Coding Agent and Test Case Agent concurrently in isolated worktrees.",
        )

        # Check persisted completed outputs for recovery reuse
        reusable_coding = self.journal.get_reusable_child_output(
            run_id=run.run_id,
            child_name="coding_agent",
            expected_input_digest=input_digest,
        )
        reusable_testcase = self.journal.get_reusable_child_output(
            run_id=run.run_id,
            child_name="test_case_agent",
            expected_input_digest=input_digest,
        )

        wall_t0 = time.perf_counter()
        timings: dict[str, tuple[float, float]] = {}

        def _record_child_completion(child_stage: ExecutionStageName, out: AgentWorkOutput) -> None:
            """Update and persist an individual parallel agent's status immediately upon completion."""
            with self._lock:
                st_rec = self._stage(run, child_stage)
                st_rec.completed_at = out.completed_at
                st_rec.duration_seconds = out.duration_seconds
                st_rec.status = (
                    ExecutionStageStatus.COMPLETED
                    if out.status == "completed"
                    else ExecutionStageStatus.FAILED
                )
                st_rec.error = out.error
                st_rec.provider = out.provider or None
                st_rec.model = out.model or None
                st_rec.prompt_tokens = out.prompt_tokens
                st_rec.completion_tokens = out.completion_tokens
                st_rec.modified_files = sorted(set(out.modified_files + out.created_files))
                st_rec.current_activity = ""
                if child_stage == ExecutionStageName.CODING_AGENT:
                    run.coding_output = out
                    st_rec.summary = (
                        f"Modified {len(out.modified_files)}, created {len(out.created_files)} file(s)."
                        if out.status == "completed"
                        else (out.error or "Coding Agent failed.")
                    )
                else:
                    run.testcase_output = out
                    st_rec.summary = (
                        f"Generated {len(out.created_files) + len(out.modified_files)} test file(s) "
                        f"({out.test_framework or 'generic'})."
                        if out.status == "completed"
                        else (out.error or "Test Case Agent failed.")
                    )
                if out.status == "completed":
                    self.journal.save_child_output(
                        run_id=run.run_id,
                        child_name=out.agent_name,
                        input_digest=input_digest,
                        output=out,
                    )
                self.journal.save_run(run)
                self.journal.append_event(
                    run.run_id,
                    child_stage.value,
                    "info" if out.status == "completed" else "error",
                    f"{st_rec.label} finished independently ({out.status}) in {out.duration_seconds:.2f}s.",
                )

        def _exec_coding() -> AgentWorkOutput:
            with log_context(
                service="orchestrator",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.CODING_AGENT.value,
                agent="coding_agent",
            ):
                log_event(logger, logging.INFO, "Coding Agent started in isolated worktree.", event_type="agent_started")
                s0 = time.perf_counter()
                if reusable_coding is not None:
                    res = reusable_coding
                else:
                    res = self.coding_runner(
                        run_id=run.run_id,
                        jira_issue_key=run.jira_issue_key,
                        requirement=run.requirement,
                        approved_plan=run.approved_plan,
                        task_breakdown=run.task_breakdown,
                        repository_context_summary=repo_bundle.summary,
                        relevant_source_files=repo_bundle.relevant_source_files,
                        coding_standards=repo_bundle.coding_standards,
                        security_policies=run.approved_plan.security_considerations,
                        workspace_path=bw.coding_workspace_path,
                        base_commit_sha=bw.base_commit_sha,
                        git_service=self.git_service,
                    )
                timings["coding"] = (s0, time.perf_counter())
                _record_child_completion(ExecutionStageName.CODING_AGENT, res)
                log_event(
                    logger,
                    logging.INFO if res.status == "completed" else logging.ERROR,
                    f"Coding Agent finished ({res.status}) in {res.duration_seconds:.2f}s.",
                    event_type="agent_finished",
                    duration_ms=round(res.duration_seconds * 1000.0, 2),
                )
                return res

        def _exec_testcase() -> AgentWorkOutput:
            with log_context(
                service="orchestrator",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.TEST_CASE_AGENT.value,
                agent="test_case_agent",
            ):
                log_event(
                    logger,
                    logging.INFO,
                    "Test Case Agent started in isolated worktree.",
                    event_type="agent_started",
                )
                s0 = time.perf_counter()
                if reusable_testcase is not None:
                    res = reusable_testcase
                else:
                    res = self.testcase_runner(
                        run_id=run.run_id,
                        jira_issue_key=run.jira_issue_key,
                        requirement=run.requirement,
                        approved_plan=run.approved_plan,
                        repository_context_summary=repo_bundle.summary,
                        relevant_test_files=repo_bundle.relevant_test_files,
                        coding_standards=repo_bundle.coding_standards,
                        security_policies=run.approved_plan.security_considerations,
                        workspace_path=bw.testcase_workspace_path,
                        base_commit_sha=bw.base_commit_sha,
                        git_service=self.git_service,
                    )
                timings["testcase"] = (s0, time.perf_counter())
                _record_child_completion(ExecutionStageName.TEST_CASE_AGENT, res)
                log_event(
                    logger,
                    logging.INFO if res.status == "completed" else logging.ERROR,
                    f"Test Case Agent finished ({res.status}) in {res.duration_seconds:.2f}s.",
                    event_type="agent_finished",
                    duration_ms=round(res.duration_seconds * 1000.0, 2),
                )
                return res

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="sdlc-parallel") as pool:
            fut_coding = pool.submit(bind_context_for_worker(_exec_coding))
            fut_testcase = pool.submit(bind_context_for_worker(_exec_testcase))
            coding_out = fut_coding.result()
            testcase_out = fut_testcase.result()

        wall_elapsed = round(time.perf_counter() - wall_t0, 3)
        c_start, c_end = timings["coding"]
        t_start, t_end = timings["testcase"]
        overlap = round(max(0.0, min(c_end, t_end) - max(c_start, t_start)), 3)

        run.metrics.coding_agent_seconds = coding_out.duration_seconds
        run.metrics.test_case_agent_seconds = testcase_out.duration_seconds
        run.metrics.parallel_wall_seconds = wall_elapsed
        run.metrics.parallel_overlap_seconds = overlap
        p_tokens = [t for t in (coding_out.prompt_tokens, testcase_out.prompt_tokens) if t is not None]
        c_tokens = [t for t in (coding_out.completion_tokens, testcase_out.completion_tokens) if t is not None]
        if p_tokens:
            run.metrics.prompt_tokens = (run.metrics.prompt_tokens or 0) + sum(p_tokens)
        if c_tokens:
            run.metrics.completion_tokens = (run.metrics.completion_tokens or 0) + sum(c_tokens)
        if run.metrics.prompt_tokens is not None or run.metrics.completion_tokens is not None:
            run.metrics.total_tokens = (run.metrics.prompt_tokens or 0) + (run.metrics.completion_tokens or 0)
        costs = [c for c in (coding_out.estimated_cost_usd, testcase_out.estimated_cost_usd) if c is not None]
        if costs:
            run.metrics.provider_cost_usd = round((run.metrics.provider_cost_usd or 0.0) + sum(costs), 6)
        self.journal.save_run(run)
        self.journal.append_event(
            run.run_id,
            "parallel_development",
            "info" if (coding_out.status == "completed" and testcase_out.status == "completed") else "error",
            f"Parallel phase finished in {wall_elapsed:.2f}s (overlap={overlap:.2f}s). "
            f"Coding={coding_out.status}, TestCase={testcase_out.status}.",
        )

        if coding_out.status != "completed" or testcase_out.status != "completed":
            errs = [e for e in (coding_out.error, testcase_out.error) if e]
            self._fail_run(run, "Parallel development failed: " + " | ".join(errs))
            return False
        return True

    def _run_integration(self, run: ExecutionRunRecord) -> bool:
        bw = run.branch_workspace
        if bw is None:
            raise RuntimeError("Branch workspace must be initialized before integration.")
        if run.coding_output is None or run.testcase_output is None:
            raise RuntimeError("Both coding and testcase outputs are required before integration.")
        t0 = self._start_stage(
            run,
            ExecutionStageName.CODE_TEST_INTEGRATION,
            "Integrating isolated Coding Agent and Test Case Agent changes into feature workspace.",
        )
        coding_files = sorted(
            set(run.coding_output.modified_files + run.coding_output.created_files + run.coding_output.deleted_files)
        )
        testcase_files = sorted(
            set(
                run.testcase_output.modified_files
                + run.testcase_output.created_files
                + run.testcase_output.deleted_files
            )
        )
        integ = self.git_service.integrate_agent_worktrees(
            feature_workspace=bw.feature_workspace_path,
            coding_workspace=bw.coding_workspace_path,
            testcase_workspace=bw.testcase_workspace_path,
            base_commit_sha=bw.base_commit_sha,
            coding_files=coding_files,
            testcase_files=testcase_files,
        )
        run.integration_result = integ
        run.metrics.integration_seconds = self._finish_stage(
            run,
            ExecutionStageName.CODE_TEST_INTEGRATION,
            t0,
            status=ExecutionStageStatus.COMPLETED if integ.succeeded else ExecutionStageStatus.FAILED,
            summary=integ.summary,
            error=None if integ.succeeded else integ.summary,
            metadata={"artifact_digest": integ.artifact_digest[:16], "files": len(integ.integrated_files)},
        )
        return integ.succeeded

    def _invoke_testing_runner(
        self,
        run: ExecutionRunRecord,
        *,
        workspace_path: str,
        generated_test_files: list[str],
        expected_branch: str,
        artifact_digest: str,
        testing_mode_override: TestingMode | None = None,
        priority_test_targets: list[str] | None = None,
    ) -> Any:
        eff_mode: TestingMode = testing_mode_override or run.testing_mode or settings.testing_mode
        modified_files = list(run.integration_result.integrated_files) if run.integration_result else []
        req_mapping = (
            dict(run.testcase_output.requirement_mapping)
            if run.testcase_output and run.testcase_output.requirement_mapping
            else None
        )
        base_kwargs: dict[str, Any] = {
            "workspace_path": workspace_path,
            "generated_test_files": generated_test_files,
            "preferred_runner": run.target_repo.test_runner,
            "expected_branch": expected_branch,
            "artifact_digest": artifact_digest,
        }
        extra_kwargs: dict[str, Any] = {
            "jira_issue_key": run.jira_issue_key,
            "execution_id": run.run_id,
            "repository": run.target_repo.local_path,
            "correction_attempt_count": len(run.correction_history),
            "base_commit_sha": run.branch_workspace.base_commit_sha if run.branch_workspace else "",
            "target_repo_path": run.branch_workspace.target_repo_path if run.branch_workspace else None,
            "testing_mode": eff_mode,
            "modified_files": modified_files,
            "requirement_test_mapping": req_mapping,
            "priority_test_targets": list(priority_test_targets or []),
            "persisted_manifest": None if testing_mode_override else run.test_selection_manifest,
        }
        try:
            sig = inspect.signature(self.testing_runner)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            for k, v in extra_kwargs.items():
                if accepts_var_kw or k in params:
                    base_kwargs[k] = v
        except (TypeError, ValueError):
            pass
        return self.testing_runner(**base_kwargs)

    @staticmethod
    def _extract_failed_test_targets(run: ExecutionRunRecord) -> list[str]:
        """Extract previously failed test identifiers so correction retests run them first."""
        targets: list[str] = []
        ev = run.testing_evidence
        if ev is None:
            return targets
        for se in ev.structured_errors:
            fpath = str(se.get("file") or "").strip().replace("\\", "/")
            if fpath and fpath not in targets:
                targets.append(fpath)
        for detail in ev.failure_details:
            head = detail.split(":", 1)[0].strip()
            if head and not head.startswith("[") and " " not in head:
                # Strip Java method name or pytest node suffix cleanly
                token = head.split("::", 1)[0]
                if token and token not in targets:
                    targets.append(token)
        return targets[:15]

    def _mark_stage_diagnostically_skipped(
        self,
        run: ExecutionRunRecord,
        stage_name: ExecutionStageName,
        note: str,
    ) -> None:
        now = utc_now_iso()
        st = self._stage(run, stage_name)
        st.mandatory = False
        st.status = ExecutionStageStatus.SKIPPED
        st.started_at = st.started_at or now
        st.completed_at = now
        st.duration_seconds = 0.0
        st.summary = note
        self.journal.append_event(run.run_id, stage_name.value, "warning", note)
        log_event(
            logger,
            logging.WARNING,
            note,
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="testing" if stage_name == ExecutionStageName.TESTING_AGENT else stage_name.value,
            agent=stage_name.value,
            event_type="stage_skipped",
        )

    def _set_testing_live_status(
        self,
        run: ExecutionRunRecord,
        status_label: str,
        *,
        detail: str = "",
        stage_status: ExecutionStageStatus | None = None,
    ) -> None:
        """Persist exact user-facing testing/recovery activity status and emit centralized log event."""
        t_st = self._stage(run, ExecutionStageName.TESTING_AGENT)
        t_st.current_activity = status_label
        if stage_status is not None:
            t_st.status = stage_status
        if detail:
            t_st.summary = detail
        if run.testing_evidence is not None:
            run.testing_evidence.testing_activity_status = status_label
        self.journal.save_run(run)
        log_event(
            logger,
            logging.INFO if status_label not in {"Build Failed", "Testing Failed"} else logging.WARNING,
            f"Testing status -> {status_label}" + (f": {detail}" if detail else ""),
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="testing",
            agent="testing_agent",
            event_type="testing_status_changed",
            extra_data={"testing_activity_status": status_label, "attempt": len(run.correction_history)},
        )

    def _analyse_latest_testing_failure(
        self,
        run: ExecutionRunRecord,
    ) -> tuple[list[str], str, str]:
        """Analyse current Testing/Validation evidence and return (reasons, failure_classification, responsible_agent)."""
        test_ev = run.testing_evidence
        val_ev = run.validation_evidence
        gen_test_files = list(
            set(
                (run.testcase_output.created_files if run.testcase_output else [])
                + (run.testcase_output.modified_files if run.testcase_output else [])
            )
        )
        test_ok = bool(
            test_ev is not None
            and test_ev.execution_status == "passed"
            and test_ev.build_succeeded
            and test_ev.evidence_verified
            and test_ev.failed_tests == 0
        )
        val_ok = bool(
            run.skip_validation
            or run.skip_testing_and_validation
            or (val_ev is not None and val_ev.mandatory_gates_passed)
        )
        reasons: list[str] = []
        if test_ev is not None and not test_ok:
            if test_ev.test_command:
                reasons.append(f"Failed command: {test_ev.test_command}")
            if test_ev.build_failed_before_tests:
                reasons.append(
                    f"Build failed before test execution ({test_ev.not_executed_tests_count} test unit(s) Not Executed)."
                )
            reasons.extend(test_ev.failure_details)
            for se in test_ev.structured_errors[:5]:
                loc = f"{se.get('file')}:{se.get('line')}" if se.get("line") else str(se.get("file", ""))
                entry = f"Compiler/Test Error at {loc}: {se.get('message', '')}"
                if se.get("snippet"):
                    entry += f"\nSource context:\n{se['snippet']}"
                reasons.append(entry)
        if val_ev is not None and not val_ok:
            reasons.extend(val_ev.blocking_reasons)
        if run.requirement.acceptance_criteria:
            ac_lines = "; ".join(run.requirement.acceptance_criteria[:5])
            reasons.append(f"Approved acceptance criteria to preserve: {ac_lines}")
        reasons.append(
            "GUARDRAIL: Fix the underlying defect cleanly. Do NOT modify valid regression tests simply "
            "to make testing pass, and do NOT disable mandatory build or CI checks."
        )
        if run.correction_history:
            prev_summary = "; ".join(
                f"attempt #{c.attempt_number} ({c.responsible_agent}): {c.summary}"
                for c in run.correction_history[-3:]
            )
            reasons.append(f"Previous correction history: {prev_summary}")

        failure_cls, responsible = classify_test_failure(
            failure_details=reasons,
            logs_excerpt=test_ev.logs_excerpt if test_ev else "",
            generated_test_files=gen_test_files,
            build_succeeded=test_ev.build_succeeded if test_ev else True,
            failed_tests=test_ev.failed_tests if test_ev else 0,
            exit_code=test_ev.exit_code if test_ev else None,
            regression_tests_failed=test_ev.regression_tests_failed if test_ev else 0,
            generated_tests_failed=test_ev.generated_tests_failed if test_ev else 0,
        )
        if test_ev is not None and test_ev.failure_classification == "generated_tests_not_executed":
            failure_cls = "generated_tests_not_executed"
            responsible = "test_case_agent"
        elif (
            test_ev is not None
            and test_ev.failure_classification == "transient_infrastructure_failure"
        ) or failure_cls == "transient_infrastructure_failure":
            failure_cls = "transient_infrastructure_failure"
            responsible = "retry_command"
        elif (
            test_ev is not None
            and test_ev.failure_classification
            in {
                "infrastructure_error",
                "dependency_failure",
                "environment_failure",
                "policy_violation",
                "timeout",
                "missing_report",
                "stale_report",
                "no_tests_discovered",
            }
        ) or failure_cls in {"infrastructure_error", "dependency_failure", "environment_failure", "policy_violation"}:
            responsible = "blocked"
        elif responsible == "none" and not val_ok:
            if val_ev is not None and (val_ev.secret_findings or val_ev.protected_file_violations):
                responsible = "blocked"
            else:
                responsible = "coding_agent"

        log_event(
            logger,
            logging.WARNING,
            f"Testing/Validation failure classified as '{failure_cls}', routed to '{responsible}' (attempt={len(run.correction_history)}).",
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="testing",
            agent="testing_agent",
            event_type="failure_classified",
            extra_data={
                "classification": failure_cls,
                "responsible_agent": responsible,
                "build_failed_before_tests": bool(test_ev and test_ev.build_failed_before_tests),
                "failed_command": test_ev.test_command if test_ev else "",
            },
        )
        return reasons or ["Mandatory testing or validation gate failed."], failure_cls, responsible

    def _run_testing_and_validation_once(
        self,
        run: ExecutionRunRecord,
        *,
        priority_test_targets: list[str] | None = None,
        testing_mode_override: TestingMode | None = None,
        is_correction_retest: bool = False,
    ) -> tuple[bool, list[str], str]:
        """Run Testing Agent and/or Validation Agent independently on the integrated feature workspace.

        Returns (all_passed, failure_reasons, responsible_agent).
        """
        bw = run.branch_workspace
        if bw is None or run.integration_result is None:
            raise RuntimeError("Branch workspace and integration result are required before testing.")
        gen_test_files = list(
            set(
                (run.testcase_output.created_files if run.testcase_output else [])
                + (run.testcase_output.modified_files if run.testcase_output else [])
            )
        )
        skip_testing = bool(run.skip_testing or run.skip_testing_and_validation) and testing_mode_override is None
        skip_validation = bool(run.skip_validation or run.skip_testing_and_validation)
        active_mode: TestingMode = testing_mode_override or run.testing_mode or settings.testing_mode

        # Stage 9: Testing Agent (deterministic — enabled by default)
        test_ev = run.testing_evidence
        if skip_testing:
            self._mark_stage_diagnostically_skipped(
                run,
                ExecutionStageName.TESTING_AGENT,
                "Diagnostically skipped (skip_testing=true); verification deferred to GitHub PR CI.",
            )
            test_ok = True
        else:
            initial_activity = "Retesting" if is_correction_retest else "Build Running"
            t_test = self._start_stage(
                run,
                ExecutionStageName.TESTING_AGENT,
                f"{initial_activity}: executing local tests in {active_mode.upper()} mode on integrated feature workspace.",
            )
            self._set_testing_live_status(
                run,
                initial_activity,
                detail=f"{initial_activity} ({active_mode.upper()} mode)",
                stage_status=ExecutionStageStatus.RETRYING if is_correction_retest else ExecutionStageStatus.RUNNING,
            )
            test_ev = self._invoke_testing_runner(
                run,
                workspace_path=bw.feature_workspace_path,
                generated_test_files=gen_test_files,
                expected_branch=bw.feature_branch,
                artifact_digest=run.integration_result.artifact_digest,
                testing_mode_override=testing_mode_override,
                priority_test_targets=priority_test_targets,
            )
            # Refresh integrated diff/digest in case repo formatter (e.g. spring-javaformat:apply) adjusted formatting
            if run.integration_result is not None:
                mod, cre, dele, diff, digest = self.git_service.collect_worktree_changes(
                    bw.feature_workspace_path, bw.base_commit_sha
                )
                run.integration_result.integrated_files = sorted(set(mod + cre + dele))
                run.integration_result.unified_diff = diff
                run.integration_result.artifact_digest = digest
                test_ev.artifact_digest = digest
                if test_ev.selection_manifest is not None:
                    test_ev.selection_manifest.artifact_digest = digest
            test_ev.jira_issue_key = test_ev.jira_issue_key or run.jira_issue_key
            test_ev.execution_id = test_ev.execution_id or run.run_id
            test_ev.repository = test_ev.repository or run.target_repo.local_path
            test_ev.feature_branch = test_ev.feature_branch or bw.feature_branch
            test_ev.correction_attempt_count = len(run.correction_history)
            run.testing_evidence = test_ev
            if test_ev.selection_manifest is not None:
                run.test_selection_manifest = test_ev.selection_manifest
            test_ok = (
                test_ev.execution_status == "passed"
                and test_ev.build_succeeded
                and test_ev.evidence_verified
                and test_ev.failed_tests == 0
            )
            # Update research metrics (Section 16)
            run.metrics.local_testing_mode = test_ev.effective_testing_mode or active_mode
            run.metrics.selected_tests_count = test_ev.selected_test_count
            run.metrics.executed_tests_count = test_ev.total_tests
            run.metrics.not_selected_tests_count = test_ev.not_selected_test_count
            if run.metrics.first_pass_test_success is None and not is_correction_retest:
                run.metrics.first_pass_test_success = test_ok
            run.metrics.final_test_success = test_ok

            test_stage_status = (
                ExecutionStageStatus.COMPLETED
                if test_ok
                else (
                    ExecutionStageStatus.BLOCKED
                    if test_ev.execution_status in {"blocked", "timed_out"}
                    else ExecutionStageStatus.FAILED
                )
            )
            stage_elapsed = self._finish_stage(
                run,
                ExecutionStageName.TESTING_AGENT,
                t_test,
                status=test_stage_status,
                summary=(
                    f"[{test_ev.effective_testing_mode.upper()}] {test_ev.passed_tests}/{test_ev.total_tests} passed "
                    f"(generated={test_ev.generated_tests_passed}/{test_ev.generated_tests_executed}, "
                    f"selected={test_ev.selected_test_count}, not_selected={test_ev.not_selected_test_count}, "
                    f"{test_ev.failed_tests} failed, verified={test_ev.evidence_verified}, "
                    f"classification={test_ev.failure_classification})."
                ),
                error=None if test_ok else "; ".join(test_ev.failure_details[:3]) or "Testing failed.",
                metadata={
                    "adapter": test_ev.adapter,
                    "testing_mode": test_ev.testing_mode,
                    "effective_testing_mode": test_ev.effective_testing_mode,
                    "scope_broadened": test_ev.scope_broadened,
                    "selected_test_count": test_ev.selected_test_count,
                    "not_selected_test_count": test_ev.not_selected_test_count,
                    "exit_code": test_ev.exit_code,
                    "failure_classification": test_ev.failure_classification,
                    "generated_tests_executed": test_ev.generated_tests_executed,
                    "regression_tests_total": test_ev.regression_tests_total,
                },
            )
            run.metrics.testing_seconds = round(run.metrics.testing_seconds + stage_elapsed, 3)
            if is_correction_retest:
                run.metrics.correction_testing_seconds = round(
                    run.metrics.correction_testing_seconds + stage_elapsed, 3
                )

        # Stage 10: Validation Agent (independently configurable)
        val_ev = run.validation_evidence
        if skip_validation:
            self._mark_stage_diagnostically_skipped(
                run,
                ExecutionStageName.VALIDATION_AGENT,
                "Diagnostically skipped (skip_validation=true); secret & protected-file guards stay enforced at Commit.",
            )
            val_ok = True
        else:
            t_val = self._start_stage(
                run,
                ExecutionStageName.VALIDATION_AGENT,
                "Validating test evidence, artifact integrity, security guardrails, secrets, and traceability.",
            )
            val_ev = self.validation_runner(
                workspace_path=bw.feature_workspace_path,
                requirement=run.requirement,
                integration=run.integration_result,
                testing_evidence=test_ev,
                coding_mapping=run.coding_output.requirement_mapping if run.coding_output else None,
                testcase_mapping=run.testcase_output.requirement_mapping if run.testcase_output else None,
                expected_branch=bw.feature_branch,
            )
            run.validation_evidence = val_ev
            val_ok = bool(val_ev.mandatory_gates_passed)
            val_stage_status = (
                ExecutionStageStatus.COMPLETED
                if val_ok
                else (
                    ExecutionStageStatus.BLOCKED
                    if val_ev.status == "blocked"
                    else ExecutionStageStatus.FAILED
                )
            )
            run.metrics.validation_seconds = round(
                run.metrics.validation_seconds
                + self._finish_stage(
                    run,
                    ExecutionStageName.VALIDATION_AGENT,
                    t_val,
                    status=val_stage_status,
                    summary=val_ev.summary,
                    error=None if val_ok else "; ".join(val_ev.blocking_reasons),
                ),
                3,
            )

        # Capture first-pass evaluation score on initial run before any corrections
        if run.metrics.first_pass_score is None:
            first_score = self._compute_scoring_snapshot(run)
            run.metrics.first_pass_score = first_score.get("overall_weighted_score")
            self.journal.save_run(run)

        if test_ok and val_ok:
            if not skip_testing:
                self._set_testing_live_status(run, "Testing Passed")
            return True, [], "coding_agent"

        if not skip_testing and test_ev is not None and not test_ok:
            if test_ev.build_failed_before_tests:
                self._set_testing_live_status(run, "Build Failed", detail="Build failed before test execution.")
            self._set_testing_live_status(run, "Analysing Failure", detail="Analysing build/test logs and classifying defect.")

        reasons, _failure_cls, responsible = self._analyse_latest_testing_failure(run)
        return False, reasons, responsible

    def _run_testing_validation_and_pre_pr_corrections(
        self,
        run: ExecutionRunRecord,
        repo_bundle: Any,
        *,
        resume_from_existing_failure: bool = False,
    ) -> bool:
        skip_testing = bool(run.skip_testing or run.skip_testing_and_validation)
        skip_validation = bool(run.skip_validation or run.skip_testing_and_validation)
        if skip_testing and skip_validation:
            self._mark_stage_diagnostically_skipped(
                run,
                ExecutionStageName.TESTING_AGENT,
                "Temporarily skipped (skip_testing=true, diagnostic mode); proceeding directly to Git Commit.",
            )
            self._mark_stage_diagnostically_skipped(
                run,
                ExecutionStageName.VALIDATION_AGENT,
                "Temporarily skipped (skip_validation=true, diagnostic mode); secret & protected-file guards stay enforced at Commit.",
            )
            self.journal.save_run(run)
            return True

        if (
            resume_from_existing_failure
            and not skip_testing
            and run.testing_evidence is not None
            and run.testing_evidence.execution_status == "failed"
            and (run.testing_evidence.failure_details or run.testing_evidence.structured_errors)
        ):
            self._set_testing_live_status(
                run,
                "Analysing Failure",
                detail="Analysing persisted testing failure from previous attempt.",
                stage_status=ExecutionStageStatus.RETRYING,
            )
            reasons, _cls, responsible = self._analyse_latest_testing_failure(run)
            passed = False
        else:
            passed, reasons, responsible = self._run_testing_and_validation_once(run)

        transient_retries = 0
        while not passed and (
            responsible == "retry_command"
            or len(run.correction_history) < run.max_correction_attempts
        ):
            if self._check_cancelled(run):
                return False
            if responsible == "retry_command":
                if transient_retries >= 1:
                    responsible = "blocked"
                else:
                    transient_retries += 1
                    self._set_testing_live_status(
                        run,
                        "Retesting",
                        detail="Transient infrastructure failure detected; retrying build/test command.",
                        stage_status=ExecutionStageStatus.RETRYING,
                    )
                    self.journal.append_event(
                        run.run_id,
                        ExecutionStageName.TESTING_AGENT.value,
                        "warning",
                        "Transient infrastructure failure detected; automatically retrying build/test command.",
                    )
                    passed, reasons, responsible = self._run_testing_and_validation_once(
                        run,
                        is_correction_retest=True,
                    )
                    continue
            if responsible == "blocked":
                self._set_testing_live_status(
                    run,
                    "Build Failed"
                    if (run.testing_evidence and run.testing_evidence.build_failed_before_tests)
                    else "Testing Failed",
                    stage_status=ExecutionStageStatus.BLOCKED,
                )
                self._fail_run(
                    run,
                    "Blocked by environment, policy, or non-correctable test runner failure "
                    "(Coding/Test Case Agent not invoked): " + "; ".join(reasons[:2]),
                    blocked=True,
                )
                return False

            fixing_label = (
                "Test Case Agent Fixing Issue"
                if responsible == "test_case_agent"
                else "Coding Agent Fixing Issue"
            )
            next_attempt = len(run.correction_history) + 1
            self._set_testing_live_status(
                run,
                fixing_label,
                detail=f"Attempt {next_attempt}/{run.max_correction_attempts}: {fixing_label}",
                stage_status=ExecutionStageStatus.RETRYING,
            )
            corr_rec = self._apply_targeted_correction(
                run=run,
                phase="pre_pr",
                responsible=responsible,
                reasons=reasons,
                repo_bundle=repo_bundle,
            )
            log_event(
                logger,
                logging.INFO,
                f"Correction attempt #{corr_rec.attempt_number} ({responsible}) applied; modified={corr_rec.modified_files}.",
                service="orchestrator",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase="testing",
                agent=responsible,
                event_type="correction_applied",
                extra_data={
                    "attempt": corr_rec.attempt_number,
                    "responsible_agent": responsible,
                    "modified_files": corr_rec.modified_files,
                    "summary": corr_rec.summary,
                },
            )
            failed_targets = self._extract_failed_test_targets(run)
            if not self._run_integration(run):
                self._set_testing_live_status(run, "Testing Failed", stage_status=ExecutionStageStatus.FAILED)
                self._fail_run(run, "Integration failed after pre-PR correction attempt.")
                return False
            self._set_testing_live_status(
                run,
                "Retesting",
                detail=f"Retesting after correction attempt #{corr_rec.attempt_number}.",
                stage_status=ExecutionStageStatus.RETRYING,
            )
            passed, reasons, responsible = self._run_testing_and_validation_once(
                run,
                priority_test_targets=failed_targets,
                is_correction_retest=True,
            )
            if run.correction_history:
                run.correction_history[-1].resolved = passed
                self.journal.save_run(run)

        if not passed:
            # Never bypass secret scanning or protected-file violations even in dev/workflow-testing mode
            has_hard_security_block = bool(
                run.validation_evidence
                and (
                    run.validation_evidence.secret_findings
                    or run.validation_evidence.protected_file_violations
                )
            )
            if run.continue_on_test_validation_failure and not has_hard_security_block:
                self.journal.append_event(
                    run.run_id,
                    ExecutionStageName.VALIDATION_AGENT.value,
                    "warning",
                    "Dev/workflow-testing override enabled (continue_on_test_validation_failure=true): "
                    "Testing/Validation failures remain recorded honestly, continuing to Phases 11–19.",
                )
                return True
            final_label = (
                "Build Failed"
                if (run.testing_evidence and run.testing_evidence.build_failed_before_tests)
                else "Testing Failed"
            )
            self._set_testing_live_status(run, final_label, stage_status=ExecutionStageStatus.FAILED)
            self._fail_run(
                run,
                "Mandatory pre-PR testing/validation failed and correction budget "
                f"({run.max_correction_attempts}) is exhausted: {'; '.join(reasons[:3])}",
                blocked=True,
            )
            return False
        if not skip_testing:
            self._set_testing_live_status(run, "Testing Passed", stage_status=ExecutionStageStatus.COMPLETED)
        return True

    def _apply_targeted_correction(
        self,
        *,
        run: ExecutionRunRecord,
        phase: str,
        responsible: str,
        reasons: list[str],
        repo_bundle: Any,
        apply_directly_to_feature: bool = False,
    ) -> CorrectionAttemptRecord:
        bw = run.branch_workspace
        if bw is None:
            raise RuntimeError("Branch workspace must be initialized before running a correction attempt.")
        attempt_no = len(run.correction_history) + 1
        started = utc_now_iso()
        t0 = time.perf_counter()
        self.journal.append_event(
            run.run_id,
            ExecutionStageName.REVIEW_CORRECTION.value,
            "warning",
            f"Starting {phase} correction attempt #{attempt_no} routed to '{responsible}'.",
            {"reasons": reasons[:5]},
        )

        target_ws_coding = bw.feature_workspace_path if apply_directly_to_feature else bw.coding_workspace_path
        target_ws_test = bw.feature_workspace_path if apply_directly_to_feature else bw.testcase_workspace_path
        base_ref = run.current_commit_sha if (apply_directly_to_feature and run.current_commit_sha) else bw.base_commit_sha

        if responsible in {"coding_agent", "both"}:
            coding_out = self.coding_runner(
                run_id=run.run_id,
                jira_issue_key=run.jira_issue_key,
                requirement=run.requirement,
                approved_plan=run.approved_plan,
                task_breakdown=run.task_breakdown,
                repository_context_summary=repo_bundle.summary,
                relevant_source_files=repo_bundle.relevant_source_files,
                coding_standards=repo_bundle.coding_standards,
                security_policies=run.approved_plan.security_considerations,
                workspace_path=target_ws_coding,
                base_commit_sha=base_ref,
                git_service=self.git_service,
                correction_feedback=reasons,
            )
            run.coding_output = coding_out
            run.metrics.coding_agent_seconds = round(
                run.metrics.coding_agent_seconds + coding_out.duration_seconds, 3
            )

        if responsible in {"test_case_agent", "both"}:
            test_out = self.testcase_runner(
                run_id=run.run_id,
                jira_issue_key=run.jira_issue_key,
                requirement=run.requirement,
                approved_plan=run.approved_plan,
                repository_context_summary=repo_bundle.summary,
                relevant_test_files=repo_bundle.relevant_test_files,
                coding_standards=repo_bundle.coding_standards,
                security_policies=run.approved_plan.security_considerations,
                workspace_path=target_ws_test,
                base_commit_sha=base_ref,
                git_service=self.git_service,
                correction_feedback=reasons,
            )
            run.testcase_output = test_out
            run.metrics.test_case_agent_seconds = round(
                run.metrics.test_case_agent_seconds + test_out.duration_seconds, 3
            )

        if apply_directly_to_feature:
            mod, cre, dele, diff, digest = self.git_service.collect_worktree_changes(
                bw.feature_workspace_path, bw.base_commit_sha
            )
            if run.integration_result is not None:
                run.integration_result.integrated_files = sorted(set(mod + cre + dele))
                run.integration_result.unified_diff = diff
                run.integration_result.artifact_digest = digest

        touched_files: list[str] = []
        if responsible in {"coding_agent", "both"} and run.coding_output is not None:
            touched_files.extend(run.coding_output.modified_files + run.coding_output.created_files)
        if responsible in {"test_case_agent", "both"} and run.testcase_output is not None:
            touched_files.extend(run.testcase_output.modified_files + run.testcase_output.created_files)

        record = CorrectionAttemptRecord(
            attempt_number=attempt_no,
            phase=phase,  # type: ignore[arg-type]
            responsible_agent=responsible,  # type: ignore[arg-type]
            trigger_reasons=reasons[:10],
            modified_files=sorted(set(touched_files)),
            started_at=started,
            completed_at=utc_now_iso(),
            duration_seconds=round(time.perf_counter() - t0, 3),
            summary=f"Applied correction #{attempt_no} via {responsible}.",
        )
        run.correction_history.append(record)
        run.metrics.correction_cycles = len(run.correction_history)
        self.journal.save_run(run)
        return record

    def _run_git_commit(self, run: ExecutionRunRecord, *, attempt: int = 1) -> None:
        bw = run.branch_workspace
        if bw is None or run.integration_result is None:
            raise RuntimeError("Branch workspace and integration result are required before committing.")
        t0 = self._start_stage(
            run,
            ExecutionStageName.GIT_COMMIT,
            f"Creating verified Git commit (attempt #{attempt}) on '{bw.feature_branch}'.",
        )
        # During Resume (e.g., after re-running previously skipped Testing Agent that passed cleanly),
        # the integrated files may already be committed on HEAD with zero working-tree changes.
        if (
            not self.git_service.has_uncommitted_changes(bw.feature_workspace_path)
            and run.current_commit_sha
        ):
            head_sha = self.git_service.get_head_commit_sha(bw.feature_workspace_path)
            if head_sha == run.current_commit_sha and head_sha != bw.base_commit_sha:
                elapsed = self._finish_stage(
                    run,
                    ExecutionStageName.GIT_COMMIT,
                    t0,
                    summary=(
                        f"Verified existing commit {head_sha[:10]} on '{bw.feature_branch}' "
                        "(working tree clean after testing; no new file changes required)."
                    ),
                    metadata={"commit_sha": head_sha, "reused_existing_commit": True},
                )
                run.metrics.commit_and_push_seconds = round(
                    run.metrics.commit_and_push_seconds + elapsed, 3
                )
                self.journal.save_run(run)
                return

        commit = self.git_service.commit_verified_changes(
            feature_workspace=bw.feature_workspace_path,
            target_cfg=run.target_repo,
            expected_branch=bw.feature_branch,
            expected_files=run.integration_result.integrated_files,
            expected_artifact_digest=run.integration_result.artifact_digest,
            jira_issue_key=run.jira_issue_key,
            summary=run.requirement.title,
            attempt=attempt,
        )
        run.commits.append(commit)
        run.current_commit_sha = commit.commit_sha
        run.metrics.commit_count = len(run.commits)

        # Invalidate stale CI, review & approval receipts whenever PR/branch head revision changes (Section 16)
        if run.ci_record and run.ci_record.commit_sha != commit.commit_sha:
            run.ci_record.stale = True
            for ci_item in run.ci_history:
                if ci_item.commit_sha != commit.commit_sha:
                    ci_item.stale = True
            ci_st = self._stage(run, ExecutionStageName.CI_VERIFICATION)
            if ci_st.status == ExecutionStageStatus.COMPLETED:
                ci_st.invalidated = True
                ci_st.status = ExecutionStageStatus.PENDING
                ci_st.summary = f"Invalidated by new commit {commit.commit_sha[:10]}; awaiting fresh CI."
        for rev in run.review_history:
            if rev.reviewed_commit_sha != commit.commit_sha:
                rev.stale = True
        if run.latest_review and run.latest_review.reviewed_commit_sha != commit.commit_sha:
            run.latest_review.stale = True
            rev_st = self._stage(run, ExecutionStageName.REVIEW_AGENT)
            if rev_st.status == ExecutionStageStatus.COMPLETED:
                rev_st.invalidated = True
                rev_st.status = ExecutionStageStatus.PENDING
                rev_st.summary = f"Invalidated by new commit {commit.commit_sha[:10]}; awaiting fresh review."
        if run.human_approval and run.human_approval.bound_commit_sha != commit.commit_sha:
            self._invalidate_human_approval(
                run,
                f"New commit {commit.commit_sha[:10]} replaced reviewed commit {run.human_approval.bound_commit_sha[:10]}.",
            )

        elapsed = self._finish_stage(
            run,
            ExecutionStageName.GIT_COMMIT,
            t0,
            summary=f"Committed {commit.commit_sha[:10]} ({len(commit.changed_files)} files): {commit.commit_message}",
            metadata={"commit_sha": commit.commit_sha, "changed_files": commit.changed_files},
        )
        run.metrics.commit_and_push_seconds = round(run.metrics.commit_and_push_seconds + elapsed, 3)
        self.journal.save_run(run)

    # ------------------------------------------------------------------
    # Publication, PR, CI, Review, Post-Review Correction, Human Gate
    # ------------------------------------------------------------------

    def _continue_from_publication(self, run_id: str, *, skip_remote_publication: bool = False) -> None:
        run = self.journal.get_run(run_id, include_events=False)
        if run is None:
            return
        with log_context(
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="publication",
        ):
            self._continue_from_publication_body(run, skip_remote_publication=skip_remote_publication)

    def _continue_from_publication_body(
        self,
        run: ExecutionRunRecord,
        *,
        skip_remote_publication: bool = False,
    ) -> None:
        bw = run.branch_workspace
        if bw is None or run.current_commit_sha is None:
            raise RuntimeError("Branch workspace and commit SHA are required before publishing.")

        try:
            # --- Stage 9: Git Push ---
            if not skip_remote_publication:
                t_push = self._start_stage(
                    run,
                    ExecutionStageName.GIT_PUSH,
                    f"Checking authorization and pushing '{bw.feature_branch}' to '{run.target_repo.git_remote}'.",
                )
                push_rec = self.git_service.push_feature_branch(
                    feature_workspace=bw.feature_workspace_path,
                    target_cfg=run.target_repo,
                    branch_name=bw.feature_branch,
                    expected_head_sha=run.current_commit_sha,
                    policy_enabled=settings.allow_remote_git_push,
                    user_authorized=run.authorization.authorize_branch_push,
                    previous_published_sha=(
                        run.push_record.published_commit_sha if run.push_record else None
                    ),
                )
                run.push_record = push_rec
                if not push_rec.pushed:
                    if not run.authorization.authorize_branch_push and settings.allow_remote_git_push:
                        self._finish_stage(
                            run,
                            ExecutionStageName.GIT_PUSH,
                            t_push,
                            status=ExecutionStageStatus.AWAITING_AUTHORIZATION,
                            summary=push_rec.blocking_reason or "Awaiting explicit user push authorization.",
                        )
                        run.status = ExecutionRunStatus.AWAITING_AUTHORIZATION
                        self.journal.save_run(run)
                        return
                    # Policy disabled or offline remote -> mark skipped/local and continue into local PR/CI/Review if allowed
                    self._finish_stage(
                        run,
                        ExecutionStageName.GIT_PUSH,
                        t_push,
                        status=ExecutionStageStatus.SKIPPED,
                        summary=push_rec.blocking_reason or "Remote push skipped under current policy.",
                    )
                else:
                    elapsed = self._finish_stage(
                        run,
                        ExecutionStageName.GIT_PUSH,
                        t_push,
                        summary=f"Pushed and verified {push_rec.remote}/{push_rec.branch_name} @ {run.current_commit_sha[:10]}.",
                    )
                    log_event(
                        github_service_logger,
                        logging.INFO,
                        f"Pushed feature branch '{push_rec.branch_name}' to '{push_rec.remote}' @ {run.current_commit_sha[:10]}.",
                        service="github",
                        phase=ExecutionStageName.GIT_PUSH.value,
                        event_type="git_push_completed",
                    )
                    run.metrics.commit_and_push_seconds = round(
                        run.metrics.commit_and_push_seconds + elapsed, 3
                    )

            # --- Stage 10: Pull Request Creation / Update ---
            t_pr = self._start_stage(
                run,
                ExecutionStageName.PR_CREATION,
                f"Creating or updating Pull Request for '{bw.feature_branch}' -> '{bw.base_branch}'.",
            )
            pr_rec = self.pr_service.create_or_update_pull_request(
                run=run,
                policy_enabled=settings.allow_github_pr_creation and bool(run.push_record and run.push_record.pushed),
                user_authorized=run.authorization.authorize_pr_creation and not skip_remote_publication,
            )
            run.pull_request = pr_rec
            if pr_rec.created:
                log_event(
                    github_service_logger,
                    logging.INFO,
                    f"Pull Request #{pr_rec.pr_number} {'updated' if pr_rec.reused_existing else 'created'} for {run.jira_issue_key}: {pr_rec.pr_url}",
                    service="github",
                    phase=ExecutionStageName.PR_CREATION.value,
                    event_type="pr_created_or_updated",
                    extra_data={"pr_number": pr_rec.pr_number},
                )
                run.metrics.pr_creation_seconds = round(
                    run.metrics.pr_creation_seconds
                    + self._finish_stage(
                        run,
                        ExecutionStageName.PR_CREATION,
                        t_pr,
                        summary=f"PR #{pr_rec.pr_number} {'reused/updated' if pr_rec.reused_existing else 'created'}: {pr_rec.pr_url}",
                        metadata={"pr_number": pr_rec.pr_number, "pr_url": pr_rec.pr_url},
                    ),
                    3,
                )
            else:
                self._finish_stage(
                    run,
                    ExecutionStageName.PR_CREATION,
                    t_pr,
                    status=ExecutionStageStatus.SKIPPED,
                    summary=pr_rec.blocking_reason or "PR draft prepared locally (remote creation not authorized/enabled).",
                )

            # --- Stage 14: Mandatory CI Verification + Bounded CI Failure Correction Loop ---
            if not self._run_ci_with_correction_loop(run):
                return

            # --- Stage 15 & 16: Review Agent (only after mandatory CI passes) + Post-Review Correction ---
            if not self._run_review_and_correction_loop(run):
                return

            # --- Stage 17: Pause at Human Review & Approval Gate ---
            self._enter_human_approval_gate(run)

        except (GovernanceViolationError, WorkspaceIsolationError) as exc:
            self._fail_run(run, scrub_secrets(str(exc)), blocked=True)
        except Exception as exc:  # noqa: BLE001
            self._fail_run(run, f"{type(exc).__name__}: {scrub_secrets(str(exc))}")

    def _build_local_ci_record(self, run: ExecutionRunRecord, head_sha: str, attempt_no: int) -> CIRunRecord:
        test_ev = run.testing_evidence
        val_ev = run.validation_evidence
        test_ok = bool(
            test_ev
            and test_ev.evidence_verified
            and test_ev.build_succeeded
            and test_ev.failed_tests == 0
        )
        checks: list[CICheckRecord] = [
            CICheckRecord(
                check_name="application-build",
                workflow_name="local_independent_policy",
                category="application_build",
                mandatory=True,
                status="completed",
                conclusion="success" if (test_ev and test_ev.build_succeeded) else "failure",
                commit_sha=head_sha,
                duration_seconds=test_ev.duration_seconds if test_ev else None,
                failure_summary="" if (test_ev and test_ev.build_succeeded) else "Build failed.",
            ),
            CICheckRecord(
                check_name="unit-and-regression-tests",
                workflow_name="local_independent_policy",
                category="unit_regression_testing",
                mandatory=True,
                status="completed",
                conclusion="success" if test_ok else "failure",
                commit_sha=head_sha,
                duration_seconds=test_ev.duration_seconds if test_ev else None,
                failure_summary="; ".join(test_ev.failure_details[:2]) if (test_ev and not test_ok) else "",
            ),
        ]
        if val_ev:
            for gate in val_ev.gates:
                checks.append(
                    CICheckRecord(
                        check_name=gate.gate_name,
                        workflow_name="local_independent_policy",
                        category="guardrail_policy",
                        mandatory=gate.mandatory,
                        status="completed",
                        conclusion="success" if gate.passed else "failure",
                        commit_sha=head_sha,
                        failure_summary="" if gate.passed else gate.details,
                    )
                )
        ci_rec = evaluate_ci_check_records(
            checks=checks,
            commit_sha=head_sha,
            repository=f"{run.target_repo.github_owner}/{run.target_repo.github_repo}".strip("/"),
            pr_number=run.pull_request.pr_number if run.pull_request else None,
            base_commit_sha=run.branch_workspace.base_commit_sha if run.branch_workspace else "",
            required_check_names=run.required_ci_checks,
            permitted_skipped_checks=run.permitted_skipped_ci_checks,
            attempt_number=attempt_no,
            mode="local_independent_policy",
            logs_excerpt=test_ev.logs_excerpt if test_ev else "",
        )
        ci_rec.independent_verification_evidence = [
            f"commit:{head_sha[:10]}",
            f"tests_passed:{test_ev.passed_tests if test_ev else 0}",
            f"validation_gates:{bool(val_ev and val_ev.mandatory_gates_passed)}",
        ]
        return ci_rec

    def _poll_remote_ci(self, run: ExecutionRunRecord, head_sha: str, attempt_no: int) -> CIRunRecord:
        deadline = time.perf_counter() + float(settings.ci_poll_timeout_seconds)
        poll_interval = float(settings.ci_poll_interval_seconds)
        last_rec: CIRunRecord | None = None
        while True:
            if self._check_cancelled(run):
                return CIRunRecord(
                    status="blocked",
                    mode="github_actions",
                    commit_sha=head_sha,
                    attempt_number=attempt_no,
                    mandatory_passed=False,
                    summary="CI monitoring cancelled by user.",
                )
            try:
                ci_rec = self.pr_service.inspect_ci_checks(
                    target_cfg=run.target_repo,
                    head_commit_sha=head_sha,
                    pr_number=run.pull_request.pr_number if run.pull_request else None,
                    base_commit_sha=run.branch_workspace.base_commit_sha if run.branch_workspace else "",
                    required_check_names=run.required_ci_checks,
                    permitted_skipped_checks=run.permitted_skipped_ci_checks,
                    attempt_number=attempt_no,
                )
            except Exception as exc:  # noqa: BLE001
                log_event(
                    ci_service_logger,
                    logging.ERROR,
                    f"GitHub CI query failed for {run.jira_issue_key} @ {head_sha[:10]}: {scrub_secrets(str(exc))}",
                    service="ci",
                    phase=ExecutionStageName.CI_VERIFICATION.value,
                    event_type="ci_poll_error",
                )
                ci_rec = CIRunRecord(
                    status="unavailable",
                    mode="github_actions",
                    commit_sha=head_sha,
                    attempt_number=attempt_no,
                    failure_classification="infrastructure_error",
                    mandatory_passed=False,
                    summary=f"GitHub CI query failed: {scrub_secrets(str(exc))}",
                )
            last_rec = ci_rec
            run.ci_record = ci_rec
            ci_st = self._stage(run, ExecutionStageName.CI_VERIFICATION)
            ci_st.current_activity = ci_rec.summary
            ci_st.summary = ci_rec.summary
            self.journal.save_run(run)

            if ci_rec.status in {"passed", "failed", "blocked", "unavailable"}:
                return ci_rec
            if time.perf_counter() >= deadline:
                ci_rec.status = "blocked"
                ci_rec.summary = (
                    f"CI monitoring timed out after {settings.ci_poll_timeout_seconds}s while checks "
                    f"remained incomplete ({ci_rec.running_checks} running, {ci_rec.queued_checks} queued)."
                )
                return ci_rec
            time.sleep(min(poll_interval, max(deadline - time.perf_counter(), 0.05)))
        return last_rec  # pragma: no cover

    def _run_ci_verification(self, run: ExecutionRunRecord) -> bool:
        t0 = self._start_stage(
            run,
            ExecutionStageName.CI_VERIFICATION,
            "Monitoring mandatory Pull Request CI checks for the current commit revision.",
        )
        head_sha = run.current_commit_sha or ""
        pr_created = bool(run.pull_request and run.pull_request.created)
        attempt_no = len(run.ci_history) + 1

        use_remote = pr_created and (self.pr_service.is_configured or run.require_remote_ci)
        if use_remote:
            if not self.pr_service.is_configured:
                ci_rec = CIRunRecord(
                    status="blocked",
                    mode="github_actions",
                    commit_sha=head_sha,
                    attempt_number=attempt_no,
                    failure_classification="missing_credentials",
                    mandatory_passed=False,
                    summary=(
                        "Remote CI is mandatory (require_remote_ci=true) but GITHUB_TOKEN is not configured. "
                        "Refusing to silently fall back to local verification."
                    ),
                )
            else:
                ci_rec = self._poll_remote_ci(run, head_sha, attempt_no)
        elif run.require_remote_ci:
            ci_rec = CIRunRecord(
                status="blocked",
                mode="github_actions",
                commit_sha=head_sha,
                attempt_number=attempt_no,
                failure_classification="policy_violation",
                mandatory_passed=False,
                summary="Remote CI is mandatory (require_remote_ci=true), but no remote Pull Request exists.",
            )
        else:
            ci_rec = self._build_local_ci_record(run, head_sha, attempt_no)

        run.ci_record = ci_rec
        run.ci_history.append(ci_rec)
        if ci_rec.queue_seconds is not None:
            run.metrics.ci_queue_seconds = round(
                (run.metrics.ci_queue_seconds or 0.0) + ci_rec.queue_seconds, 3
            )

        elapsed = self._finish_stage(
            run,
            ExecutionStageName.CI_VERIFICATION,
            t0,
            status=(
                ExecutionStageStatus.COMPLETED
                if ci_rec.mandatory_passed
                else (
                    ExecutionStageStatus.BLOCKED
                    if ci_rec.status in {"blocked", "pending", "queued", "unavailable"}
                    else ExecutionStageStatus.FAILED
                )
            ),
            summary=ci_rec.summary,
            error=None if ci_rec.mandatory_passed else ci_rec.summary,
            metadata={
                "commit_sha": head_sha,
                "mode": ci_rec.mode,
                "total_checks": ci_rec.total_checks,
                "passed_checks": ci_rec.passed_checks,
                "failed_checks": ci_rec.failed_checks,
                "missing_mandatory": ci_rec.missing_mandatory_checks,
            },
        )
        run.metrics.ci_execution_seconds = round((run.metrics.ci_execution_seconds or 0.0) + elapsed, 3)
        if run.metrics.first_pass_ci_success is None:
            run.metrics.first_pass_ci_success = bool(ci_rec.mandatory_passed)
        run.metrics.final_ci_success = bool(ci_rec.mandatory_passed)
        if not ci_rec.mandatory_passed:
            run.metrics.ci_failure_count += 1
            if run.metrics.ci_failure_count == 1:
                run.metrics.ci_initial_failures += 1
        log_event(
            ci_service_logger,
            logging.INFO if ci_rec.mandatory_passed else logging.WARNING,
            f"CI verification finished for {run.jira_issue_key} @ {head_sha[:10]}: {ci_rec.summary}",
            service="ci",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="ci",
            agent="ci_agent",
            event_type="ci_verification_result",
            extra_data={
                "status": ci_rec.status,
                "mandatory_passed": ci_rec.mandatory_passed,
                "failed_checks": ci_rec.failed_checks,
                "classification": ci_rec.failure_classification,
            },
        )
        self.journal.save_run(run)
        return ci_rec.mandatory_passed

    def _run_ci_with_correction_loop(self, run: ExecutionRunRecord) -> bool:
        """Enforce mandatory pre-review CI gate with user-triggered or bounded automatic CI remediation."""
        bw = run.branch_workspace
        if bw is None:
            raise RuntimeError("Branch workspace is required before CI verification.")
        passed = self._run_ci_verification(run)
        if passed:
            run.ci_remediation.status = "ci_passed"
            run.ci_remediation.in_progress = False
            run.ci_remediation.status_message = (
                run.ci_record.summary if run.ci_record else "Mandatory CI passed."
            )
            run.ci_remediation.updated_at = utc_now_iso()
            self.journal.save_run(run)
            return True

        repo_bundle = build_repository_context_bundle(
            requirement=run.requirement,
            target_repo_path=bw.target_repo_path,
            refresh_github=False,
        )

        # Never bypass remote GitHub CI when a PR exists or remote CI is mandatory (Requirement 9)
        pr_created = bool(run.pull_request and run.pull_request.created)
        if (
            not passed
            and run.continue_on_test_validation_failure
            and not run.require_remote_ci
            and not pr_created
        ):
            if run.ci_record is not None:
                run.ci_record.mandatory_passed = True
                run.ci_record.summary = (
                    run.ci_record.summary
                    + " [Dev/workflow-testing override active: proceeding to Review Agent with failures recorded]"
                )
                self.journal.save_run(run)
            return True

        if (
            not passed
            and run.skip_testing_and_validation
            and not pr_created
            and not run.require_remote_ci
        ):
            if run.ci_record is not None:
                run.ci_record.status = "pending"
                run.ci_record.mandatory_passed = False
                run.ci_record.summary = (
                    "Local Testing/Validation skipped and no remote GitHub PR published yet; "
                    "mandatory CI verification is pending (final human approval remains disabled)."
                )
                self.journal.save_run(run)
            ci_st = self._stage(run, ExecutionStageName.CI_VERIFICATION)
            ci_st.status = ExecutionStageStatus.BLOCKED
            ci_st.summary = (
                "Pending GitHub CI verification (enable Git Push + PR Creation to run real PR CI checks)."
            )
            self.journal.save_run(run)
            self.journal.append_event(
                run.run_id,
                ExecutionStageName.CI_VERIFICATION.value,
                "warning",
                "Local Testing/Validation skipped without published PR; advancing to diagnostic AI Review while keeping Final Approval blocked until mandatory CI passes.",
            )
            return True

        # User-triggered CI remediation mode (Streamlit default): analyse failure, pause cleanly,
        # keep Review Agent strictly blocked, and wait for user to click Analyse / Fix CI Issues / Retry CI Only.
        if run.ci_remediation_mode == "user_triggered":
            analysis = self._perform_ci_failure_analysis(run)
            if analysis.human_intervention_required:
                self._set_ci_remediation_status(
                    run,
                    "human_intervention_required",
                    analysis.human_intervention_reason or analysis.root_cause_summary,
                    in_progress=False,
                )
                run.metrics.ci_human_interventions += 1
            else:
                self._set_ci_remediation_status(
                    run,
                    "awaiting_user_action",
                    (
                        f"CI failed ({analysis.failure_classification} → {analysis.responsible_agent}). "
                        "Click 'Fix CI Issues', 'Analyse Failure', or 'Retry CI Only' to remediate."
                    ),
                    in_progress=False,
                )
            self._fail_run(
                run,
                f"Mandatory CI gate failed ({run.ci_record.summary if run.ci_record else analysis.root_cause_summary}). "
                "Awaiting user CI remediation action (Review Agent remains blocked).",
                blocked=True,
            )
            return False

        while not passed:
            ci = run.ci_record
            cls = ci.failure_classification if ci else "infrastructure_error"
            # Infrastructure / auth / permission errors must NOT be routed as coding defects
            if cls in {"infrastructure_error", "missing_credentials", "permission_error", "policy_violation"}:
                self._fail_run(
                    run,
                    f"CI gate blocked ({cls}): {ci.summary if ci else 'Unknown CI block'}",
                    blocked=True,
                )
                return False

            if len(run.correction_history) >= run.max_correction_attempts:
                self._fail_run(
                    run,
                    f"Mandatory CI failed ({ci.summary if ci else 'unknown'}) and correction budget "
                    f"({run.max_correction_attempts}) is exhausted.",
                    blocked=True,
                )
                return False

            _, responsible = classify_ci_failure(
                ci.checks if ci else [],
                ci.workflow_logs_excerpt if ci else "",
            )
            reasons = [
                f"CI check '{c.check_name}' failed: {c.failure_summary or c.conclusion}"
                for c in (ci.checks if ci else [])
                if c.mandatory and c.conclusion not in {"success", None}
            ] or [ci.summary if ci else "Mandatory CI check failed"]

            t_corr = self._start_stage(
                run,
                ExecutionStageName.REVIEW_CORRECTION,
                f"Applying CI failure correction ({cls}) routed to '{responsible}' on '{bw.feature_branch}'.",
            )
            corr_rec = self._apply_targeted_correction(
                run=run,
                phase="ci_failure",
                responsible=responsible,
                reasons=reasons,
                repo_bundle=repo_bundle,
                apply_directly_to_feature=True,
            )
            corr_rec.failure_classification = cls

            # Re-run local tests & validation before pushing correction commit (unless temporarily skipped)
            if not run.skip_testing_and_validation:
                local_ok, val_reasons, _ = self._run_testing_and_validation_once(run)
                if not local_ok:
                    self._finish_stage(
                        run,
                        ExecutionStageName.REVIEW_CORRECTION,
                        t_corr,
                        status=ExecutionStageStatus.FAILED,
                        error="; ".join(val_reasons[:3]),
                    )
                    self._fail_run(run, "Local tests/validation failed during CI correction attempt.", blocked=True)
                    return False

            # New correction commit on SAME feature branch -> automatically invalidates old CI/Review/Approval
            self._run_git_commit(run, attempt=len(run.commits) + 1)
            corr_rec.resulting_commit_sha = run.current_commit_sha

            if run.push_record and run.push_record.pushed and run.current_commit_sha:
                run.push_record = self.git_service.push_feature_branch(
                    feature_workspace=bw.feature_workspace_path,
                    target_cfg=run.target_repo,
                    branch_name=bw.feature_branch,
                    expected_head_sha=run.current_commit_sha,
                    policy_enabled=settings.allow_remote_git_push,
                    user_authorized=run.authorization.authorize_branch_push,
                    previous_published_sha=run.push_record.published_commit_sha,
                )
            if run.pull_request and run.pull_request.created:
                run.pull_request = self.pr_service.create_or_update_pull_request(
                    run=run,
                    policy_enabled=settings.allow_github_pr_creation,
                    user_authorized=run.authorization.authorize_pr_creation,
                )

            run.metrics.ci_rerun_count += 1
            self._finish_stage(
                run,
                ExecutionStageName.REVIEW_CORRECTION,
                t_corr,
                summary=f"CI correction commit {(run.current_commit_sha or '')[:10]} pushed; monitoring fresh CI.",
            )
            passed = self._run_ci_verification(run)
            corr_rec.resolved = passed
            self.journal.save_run(run)

        return True

    # ------------------------------------------------------------------
    # Interactive CI Failure Remediation (Analyse / Fix / Retry CI / Cancel)
    # ------------------------------------------------------------------

    def _set_ci_remediation_status(
        self,
        run: ExecutionRunRecord,
        status: str,
        message: str,
        *,
        in_progress: bool | None = None,
        action: str | None = None,
        level: int = logging.INFO,
    ) -> None:
        run.ci_remediation.status = status  # type: ignore[assignment]
        run.ci_remediation.status_message = message
        run.ci_remediation.updated_at = utc_now_iso()
        if in_progress is not None:
            run.ci_remediation.in_progress = in_progress
        if action is not None:
            run.ci_remediation.last_action = action
        self.journal.save_run(run)
        self.journal.append_event(
            run.run_id,
            ExecutionStageName.CI_VERIFICATION.value,
            "error" if level >= logging.ERROR else ("warning" if level >= logging.WARNING else "info"),
            message,
        )
        log_event(
            ci_service_logger,
            level,
            message,
            service="ci",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="ci_remediation",
            agent="ci_agent",
            event_type=f"ci_remediation_{status}",
            extra_data={
                "attempt": run.ci_remediation.current_attempt,
                "max_attempts": run.ci_remediation.max_attempts,
                "action": run.ci_remediation.last_action,
            },
        )

    def _perform_ci_failure_analysis(self, run: ExecutionRunRecord) -> CIFailureAnalysisRecord:
        """Retrieve actual failed GitHub CI job logs (if remote) and perform deterministic-first analysis."""
        ci = run.ci_record
        head_sha = (ci.commit_sha if ci and ci.commit_sha else "") or (run.current_commit_sha or "")
        failed_jobs: list[CIFailedJobEvidence] = []

        if (
            ci is not None
            and ci.mode == "github_actions"
            and hasattr(self.pr_service, "fetch_failed_ci_job_evidence")
        ):
            try:
                failed_jobs = self.pr_service.fetch_failed_ci_job_evidence(
                    target_cfg=run.target_repo,
                    head_commit_sha=head_sha,
                    workflow_run_id=ci.workflow_run_id,
                )
            except Exception as exc:  # noqa: BLE001
                failed_jobs = [
                    CIFailedJobEvidence(
                        job_name="github_actions",
                        workflow_run_id=ci.workflow_run_id,
                        conclusion="failure",
                        logs_retrieved=False,
                        log_retrieval_error=f"Failed to retrieve CI job logs: {scrub_secrets(str(exc))}",
                    )
                ]
        elif ci is not None:
            # Local independent policy CI record -> synthesize structured evidence strictly from recorded check summaries/logs
            for chk in ci.checks:
                if chk.mandatory and chk.conclusion not in {"success", None}:
                    failed_jobs.append(
                        CIFailedJobEvidence(
                            job_name=chk.check_name,
                            workflow_name=chk.workflow_name,
                            conclusion=str(chk.conclusion or chk.status),
                            error_messages=[chk.failure_summary] if chk.failure_summary else [],
                            log_excerpt=ci.workflow_logs_excerpt,
                            logs_retrieved=bool(ci.workflow_logs_excerpt or chk.failure_summary),
                        )
                    )

        gen_test_files = list(
            set(
                (run.testcase_output.created_files if run.testcase_output else [])
                + (run.testcase_output.modified_files if run.testcase_output else [])
                + (run.testing_evidence.generated_test_files if run.testing_evidence else [])
            )
        )
        analysis = analyse_ci_failure(
            ci_record=ci,
            failed_jobs=failed_jobs,
            commit_sha=head_sha,
            repository=(
                (run.pull_request.repository if run.pull_request and run.pull_request.repository else "")
                or (ci.repository if ci else "")
                or run.target_repo.local_path
            ),
            pr_number=run.pull_request.pr_number if run.pull_request else (ci.pr_number if ci else None),
            generated_test_files=gen_test_files,
        )
        run.ci_remediation.latest_analysis = analysis
        run.metrics.ci_analysis_seconds = round(
            run.metrics.ci_analysis_seconds + analysis.analysis_duration_seconds, 3
        )
        cat = analysis.failure_classification
        run.metrics.ci_failure_categories[cat] = run.metrics.ci_failure_categories.get(cat, 0) + 1
        self.journal.save_run(run)
        log_event(
            ci_service_logger,
            logging.INFO,
            (
                f"CI failure analysis for {run.jira_issue_key} @ {head_sha[:10]}: "
                f"classification={analysis.failure_classification}, responsible={analysis.responsible_agent}, "
                f"jobs={len(analysis.failed_jobs)}, affected_files={analysis.affected_files[:5]}"
            ),
            service="ci",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="ci_remediation",
            agent="ci_agent",
            event_type="ci_failure_analysed",
        )
        return analysis

    def analyse_ci_failure_for_run(self, run_id: str, *, operator: str = "operator") -> ExecutionRunRecord:
        """Read-only Analyse Failure action: retrieves failed CI logs and root cause without modifying code or CI."""
        run = self.journal.get_run(run_id)
        if run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")
        with log_context(
            service="ci",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="ci_remediation",
            agent="ci_agent",
        ):
            self._set_ci_remediation_status(
                run,
                "analysing_failure",
                f"Analysing failed CI logs (requested by {operator}, read-only)...",
                action="analyse",
            )
            analysis = self._perform_ci_failure_analysis(run)
            next_status = (
                "human_intervention_required"
                if analysis.human_intervention_required
                else "awaiting_user_action"
            )
            self._set_ci_remediation_status(
                run,
                next_status,
                f"Analysis complete: {analysis.failure_classification} → {analysis.responsible_agent}. {analysis.root_cause_summary}",
                in_progress=False,
                action="analyse",
            )
            return self.journal.get_run(run.run_id) or run

    def trigger_ci_remediation(
        self,
        run_id: str,
        request: CIRemediationRequest,
    ) -> ExecutionRunRecord:
        """Handle interactive CI remediation actions: analyse, fix, retry_ci, or cancel."""
        run = self.journal.get_run(run_id)
        if run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")

        if request.action == "analyse":
            return self.analyse_ci_failure_for_run(run_id, operator=request.operator)

        if request.action == "cancel":
            with self._lock:
                self._remediation_cancel.add(run_id)
                self._remediation_active.discard(run_id)
            self._set_ci_remediation_status(
                run,
                "cancelled",
                f"CI remediation cancelled by {request.operator}.",
                in_progress=False,
                action="cancel",
                level=logging.WARNING,
            )
            return self.journal.get_run(run.run_id) or run

        # Reconcile stale in_progress flag if backend restarted while a remediation thread died
        with self._lock:
            live_thread = self._active_threads.get(f"ci-rem-{run_id}")
            if run.ci_remediation.in_progress and (
                run_id in self._remediation_active or (live_thread is not None and live_thread.is_alive())
            ):
                raise GovernanceViolationError(
                    f"CI remediation is already in progress for execution '{run_id}'. "
                    "Duplicate remediation request rejected."
                )
            self._remediation_cancel.discard(run_id)

            # Never reset spent correction attempts on repeated clicks; allow raising cap only if explicitly configured >= current
            if request.max_attempts is not None:
                run.ci_remediation.max_attempts = max(
                    request.max_attempts,
                    run.ci_remediation.current_attempt,
                )
            if run.ci_remediation.current_attempt >= run.ci_remediation.max_attempts:
                self._set_ci_remediation_status(
                    run,
                    "max_attempts_exhausted",
                    (
                        f"Maximum CI remediation attempts ({run.ci_remediation.max_attempts}) exhausted "
                        f"({run.ci_remediation.current_attempt} used). Human intervention required."
                    ),
                    in_progress=False,
                    action=request.action,
                    level=logging.WARNING,
                )
                raise GovernanceViolationError(
                    f"Maximum CI remediation attempts ({run.ci_remediation.max_attempts}) exhausted for '{run_id}'."
                )

            if run.branch_workspace is None:
                raise GovernanceViolationError(
                    f"Execution '{run_id}' has no feature branch workspace available for CI remediation."
                )
            if request.authorize_branch_push is not None:
                run.authorization.authorize_branch_push = request.authorize_branch_push
            if request.authorize_pr_creation is not None:
                run.authorization.authorize_pr_creation = request.authorize_pr_creation

            self._remediation_active.add(run_id)
            run.ci_remediation.in_progress = True
            run.ci_remediation.last_action = request.action
            run.ci_remediation.status = (
                "fresh_ci_queued" if request.action == "retry_ci" else "analysing_failure"
            )
            run.ci_remediation.status_message = (
                f"Queued CI-only retry (requested by {request.operator})."
                if request.action == "retry_ci"
                else f"Starting CI failure analysis & remediation (requested by {request.operator})."
            )
            run.ci_remediation.updated_at = utc_now_iso()
            self.journal.save_run(run)

        worker_fn = (
            (lambda rid: self._execute_ci_retry_only(rid, request))
            if request.action == "retry_ci"
            else (lambda rid: self._execute_ci_remediation_fix(rid, request))
        )
        if request.async_execution:
            thread = threading.Thread(
                target=worker_fn,
                args=(run.run_id,),
                name=f"sdlc-ci-rem-{run.run_id}",
                daemon=True,
            )
            with self._lock:
                self._active_threads[f"ci-rem-{run.run_id}"] = thread
            thread.start()
            return self.journal.get_run(run.run_id) or run

        worker_fn(run.run_id)
        return self.journal.get_run(run.run_id) or run

    def _execute_ci_retry_only(self, run_id: str, request: CIRemediationRequest) -> None:
        """Retry CI Only: re-run failed CI jobs on the exact same commit without modifying code or creating commits."""
        run = self.journal.get_run(run_id, include_events=False)
        if run is None:
            return
        t0 = time.perf_counter()
        with log_context(
            service="ci",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="ci_remediation",
            agent="ci_agent",
        ):
            try:
                attempt_no = run.ci_remediation.current_attempt + 1
                run.ci_remediation.current_attempt = attempt_no
                run.metrics.ci_remediation_attempts += 1
                ci = run.ci_record
                attempt_rec = CIRemediationAttemptRecord(
                    attempt_number=attempt_no,
                    action="retry_ci",
                    failure_classification=(
                        run.ci_remediation.latest_analysis.failure_classification
                        if run.ci_remediation.latest_analysis
                        else (ci.failure_classification if ci else "infrastructure_failure")
                    ),
                    responsible_agent="ci_agent",
                    user_instructions=request.user_instructions.strip(),
                    commit_sha=run.current_commit_sha,
                    ci_workflow_run_id=ci.workflow_run_id if ci else None,
                    correction_summary="Infrastructure CI-only retry (no code or test modifications).",
                )
                run.ci_remediation.attempts.append(attempt_rec)
                self._set_ci_remediation_status(
                    run,
                    "fresh_ci_queued",
                    f"CI Retry #{attempt_no}/{run.ci_remediation.max_attempts}: re-running failed CI jobs on existing commit {(run.current_commit_sha or '')[:10]}.",
                    in_progress=True,
                    action="retry_ci",
                )

                pr_created = bool(run.pull_request and run.pull_request.created)
                if pr_created and ci is not None and ci.mode == "github_actions":
                    wf_id = ci.workflow_run_id or ""
                    rerun_res = self.pr_service.rerun_failed_ci_jobs(
                        target_cfg=run.target_repo,
                        workflow_run_id=wf_id,
                        policy_enabled=settings.allow_remote_git_push or settings.allow_github_pr_creation,
                        user_authorized=bool(
                            run.authorization.authorize_branch_push or run.authorization.authorize_pr_creation
                        ),
                        previous_attempt=ci.run_attempt,
                    )
                    if not rerun_res.get("retriggered"):
                        reason = rerun_res.get("blocking_reason") or "Unable to re-run remote CI jobs."
                        attempt_rec.ci_result = "blocked"
                        attempt_rec.error = reason
                        attempt_rec.completed_at = utc_now_iso()
                        attempt_rec.duration_seconds = round(time.perf_counter() - t0, 3)
                        run.metrics.ci_human_interventions += 1
                        self._set_ci_remediation_status(
                            run,
                            "human_intervention_required",
                            f"CI retry blocked: {reason}",
                            in_progress=False,
                            level=logging.WARNING,
                        )
                        return
                    run.metrics.ci_infrastructure_retries += 1
                    run.metrics.ci_rerun_count += 1
                else:
                    run.metrics.ci_infrastructure_retries += 1
                    run.metrics.ci_rerun_count += 1

                if run_id in self._remediation_cancel:
                    attempt_rec.ci_result = "cancelled"
                    attempt_rec.completed_at = utc_now_iso()
                    self._set_ci_remediation_status(run, "cancelled", "CI retry cancelled.", in_progress=False)
                    return

                self._set_ci_remediation_status(
                    run,
                    "fresh_ci_running",
                    f"Monitoring fresh CI attempt for commit {(run.current_commit_sha or '')[:10]}.",
                    in_progress=True,
                )
                run.status = ExecutionRunStatus.RUNNING
                self.journal.save_run(run)
                passed = self._run_ci_verification(run)
                elapsed = round(time.perf_counter() - t0, 3)
                attempt_rec.completed_at = utc_now_iso()
                attempt_rec.duration_seconds = elapsed
                attempt_rec.ci_workflow_run_id = run.ci_record.workflow_run_id if run.ci_record else None
                attempt_rec.ci_result = "passed" if passed else "failed"
                run.metrics.ci_remediation_total_seconds = round(
                    run.metrics.ci_remediation_total_seconds + elapsed, 3
                )

                if passed:
                    run.metrics.ci_successful_corrections += 1
                    self._set_ci_remediation_status(
                        run,
                        "ci_passed",
                        f"CI passed on retry #{attempt_no}. Resuming Review Agent and HITL 2 approval gate.",
                        in_progress=False,
                    )
                    if not self._run_review_and_correction_loop(run):
                        return
                    self._enter_human_approval_gate(run)
                else:
                    exhausted = attempt_no >= run.ci_remediation.max_attempts
                    self._set_ci_remediation_status(
                        run,
                        "max_attempts_exhausted" if exhausted else "ci_failed",
                        (
                            f"CI retry #{attempt_no} failed and maximum attempts ({run.ci_remediation.max_attempts}) exhausted."
                            if exhausted
                            else f"CI retry #{attempt_no} failed; Review Agent remains blocked."
                        ),
                        in_progress=False,
                        level=logging.ERROR,
                    )
                    self._fail_run(
                        run,
                        f"Mandatory CI still failing after CI retry #{attempt_no}: "
                        f"{run.ci_record.summary if run.ci_record else 'unknown failure'}",
                        blocked=True,
                    )
            except Exception as exc:  # noqa: BLE001
                err_msg = f"CI retry error ({type(exc).__name__}): {scrub_secrets(str(exc))}"
                self._set_ci_remediation_status(run, "ci_failed", err_msg, in_progress=False, level=logging.ERROR)
                self._fail_run(run, err_msg, blocked=True)
            finally:
                with self._lock:
                    self._remediation_active.discard(run_id)
                if run.ci_remediation.in_progress:
                    run.ci_remediation.in_progress = False
                    self.journal.save_run(run)

    def _execute_ci_remediation_fix(self, run_id: str, request: CIRemediationRequest) -> None:
        """Fix CI Issues: analyse failed logs, route to responsible agent, verify locally, commit, push, monitor fresh CI, resume Review."""
        run = self.journal.get_run(run_id, include_events=False)
        if run is None or run.branch_workspace is None:
            return
        bw = run.branch_workspace
        t_start = time.perf_counter()

        with log_context(
            service="ci",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="ci_remediation",
            agent="ci_agent",
        ):
            try:
                # 1. Retrieve failed CI job logs & perform deterministic-first root cause analysis
                self._set_ci_remediation_status(
                    run,
                    "analysing_failure",
                    f"Retrieving failed CI job logs and analysing root cause for commit {(run.current_commit_sha or '')[:10]}...",
                    in_progress=True,
                    action="fix",
                )
                analysis = self._perform_ci_failure_analysis(run)

                if analysis.human_intervention_required:
                    run.metrics.ci_human_interventions += 1
                    self._set_ci_remediation_status(
                        run,
                        "human_intervention_required",
                        analysis.human_intervention_reason or analysis.root_cause_summary,
                        in_progress=False,
                        level=logging.WARNING,
                    )
                    self._fail_run(
                        run,
                        f"CI remediation requires human intervention ({analysis.failure_classification}): "
                        f"{analysis.human_intervention_reason or analysis.root_cause_summary}",
                        blocked=True,
                    )
                    return

                # 2. Infrastructure / runner / network failures route to CI-only retry without modifying code!
                if analysis.responsible_agent == "ci_agent":
                    with self._lock:
                        self._remediation_active.discard(run_id)
                    self._execute_ci_retry_only(run_id, request)
                    return

                if run_id in self._remediation_cancel:
                    self._set_ci_remediation_status(run, "cancelled", "CI remediation cancelled.", in_progress=False)
                    return

                attempt_no = run.ci_remediation.current_attempt + 1
                run.ci_remediation.current_attempt = attempt_no
                run.metrics.ci_remediation_attempts += 1

                attempt_rec = CIRemediationAttemptRecord(
                    attempt_number=attempt_no,
                    action="fix",
                    failure_classification=analysis.failure_classification,
                    responsible_agent=analysis.responsible_agent,
                    user_instructions=request.user_instructions.strip(),
                    ci_workflow_run_id=analysis.workflow_run_id,
                )
                run.ci_remediation.attempts.append(attempt_rec)

                # 3. Build focused, token-efficient correction context (Section 8)
                reasons: list[str] = [
                    f"CI Failure Classification: {analysis.failure_classification}",
                    f"Root Cause Summary: {analysis.root_cause_summary}",
                    f"Proposed Correction Approach: {analysis.proposed_correction_approach}",
                    f"Target Branch: {bw.feature_branch} | PR Head Commit: {(run.current_commit_sha or '')[:12]}",
                ]
                if analysis.failed_checks:
                    reasons.append("Failed Mandatory CI Checks: " + ", ".join(analysis.failed_checks))
                if analysis.affected_files:
                    reasons.append("Affected Files: " + ", ".join(analysis.affected_files[:10]))
                for job in analysis.failed_jobs[:3]:
                    if job.compiler_errors:
                        reasons.append(f"Job '{job.job_name}' compiler errors: " + " | ".join(job.compiler_errors[:5]))
                    if job.failed_tests:
                        reasons.append(f"Job '{job.job_name}' failed tests: " + " | ".join(job.failed_tests[:5]))
                    if job.log_excerpt:
                        reasons.append(f"Job '{job.job_name}' (step '{job.failed_step_name or '-'}') log excerpt:\n{job.log_excerpt[:2500]}")
                if not analysis.failed_jobs and analysis.supporting_log_excerpt:
                    reasons.append(f"CI Log Excerpt:\n{analysis.supporting_log_excerpt[:2500]}")
                if run.ci_remediation.attempts[:-1]:
                    prior = "; ".join(
                        f"attempt #{a.attempt_number} ({a.failure_classification} -> {a.responsible_agent}): {a.correction_summary or a.ci_result}"
                        for a in run.ci_remediation.attempts[:-1][-3:]
                    )
                    reasons.append(f"Previous CI Remediation Attempts: {prior}")
                if request.user_instructions.strip():
                    reasons.append(f"Additional User Instructions: {request.user_instructions.strip()}")
                reasons.append(
                    "STRICT GOVERNANCE: Do NOT weaken trusted acceptance tests, do NOT disable mandatory CI workflows, "
                    "do NOT lower coverage thresholds, and do NOT modify protected files."
                )

                # 4. Invoke responsible agent on the SAME Jira feature branch
                self._set_ci_remediation_status(
                    run,
                    "correction_in_progress",
                    (
                        f"Attempt #{attempt_no}/{run.ci_remediation.max_attempts}: routing {analysis.failure_classification} "
                        f"to '{analysis.responsible_agent}' on branch '{bw.feature_branch}'."
                    ),
                    in_progress=True,
                )
                run.status = ExecutionRunStatus.RUNNING
                self.journal.save_run(run)

                repo_bundle = build_repository_context_bundle(
                    requirement=run.requirement,
                    target_repo_path=bw.target_repo_path,
                    refresh_github=False,
                )
                before_digest = run.integration_result.artifact_digest if run.integration_result else ""
                t_corr = self._start_stage(
                    run,
                    ExecutionStageName.REVIEW_CORRECTION,
                    f"CI Remediation #{attempt_no} ({analysis.failure_classification}) via '{analysis.responsible_agent}'.",
                )
                t_corr_perf = time.perf_counter()
                corr_rec = self._apply_targeted_correction(
                    run=run,
                    phase="ci_failure",
                    responsible=analysis.responsible_agent,
                    reasons=reasons,
                    repo_bundle=repo_bundle,
                    apply_directly_to_feature=True,
                )
                corr_rec.failure_classification = analysis.failure_classification
                run.metrics.ci_correction_seconds = round(
                    run.metrics.ci_correction_seconds + (time.perf_counter() - t_corr_perf), 3
                )
                after_digest = run.integration_result.artifact_digest if run.integration_result else ""
                modified_files = list(run.integration_result.integrated_files) if run.integration_result else []
                attempt_rec.modified_files = modified_files
                attempt_rec.correction_summary = corr_rec.summary

                # Capture token/cost metrics from the invoked agent output if available
                agent_out = (
                    run.testcase_output
                    if analysis.responsible_agent == "test_case_agent"
                    else run.coding_output
                )
                if agent_out is not None:
                    attempt_rec.prompt_tokens = agent_out.prompt_tokens
                    attempt_rec.completion_tokens = agent_out.completion_tokens
                    attempt_rec.estimated_cost_usd = agent_out.estimated_cost_usd

                # Guard against no-op correction loops producing zero changes
                if before_digest and after_digest and before_digest == after_digest:
                    attempt_rec.ci_result = "no_progress"
                    attempt_rec.error = "Correction produced no file changes; stopping to prevent an infinite loop."
                    attempt_rec.completed_at = utc_now_iso()
                    attempt_rec.duration_seconds = round(time.perf_counter() - t_start, 3)
                    self._finish_stage(
                        run,
                        ExecutionStageName.REVIEW_CORRECTION,
                        t_corr,
                        status=ExecutionStageStatus.FAILED,
                        error=attempt_rec.error,
                    )
                    self._set_ci_remediation_status(
                        run,
                        "human_intervention_required",
                        attempt_rec.error,
                        in_progress=False,
                        level=logging.WARNING,
                    )
                    self._fail_run(run, attempt_rec.error, blocked=True)
                    return

                # 5. Mandatory Local Testing & Validation BEFORE push (Section 10)
                if not (run.skip_testing and run.skip_validation) and not run.skip_testing_and_validation:
                    self._set_ci_remediation_status(
                        run,
                        "local_testing_in_progress",
                        f"Running local Testing & Validation verification before publishing correction #{attempt_no}.",
                        in_progress=True,
                    )
                    t_local = time.perf_counter()
                    ci_failed_targets: list[str] = []
                    for job in analysis.failed_jobs:
                        for ft in job.failed_tests:
                            if ft and ft not in ci_failed_targets:
                                ci_failed_targets.append(ft)
                    if (
                        run.testing_evidence is not None
                        and run.testing_evidence.execution_status == "passed"
                        and not run.testing_evidence.is_full_regression
                        and analysis.failure_classification in {"test_failure", "application_compile_error", "test_compile_error", "lint_format_failure"}
                    ):
                        run.metrics.ci_defects_missed_by_selective_testing += 1
                    local_ok, val_reasons, _ = self._run_testing_and_validation_once(
                        run,
                        priority_test_targets=ci_failed_targets,
                        is_correction_retest=True,
                    )
                    local_elapsed = round(time.perf_counter() - t_local, 3)
                    attempt_rec.local_testing_seconds = local_elapsed
                    run.metrics.ci_remediation_local_testing_seconds = round(
                        run.metrics.ci_remediation_local_testing_seconds + local_elapsed, 3
                    )
                    attempt_rec.local_testing_status = (
                        run.testing_evidence.execution_status if run.testing_evidence else ("passed" if local_ok else "failed")
                    )
                    attempt_rec.local_testing_summary = (
                        f"{run.testing_evidence.passed_tests}/{run.testing_evidence.total_tests} passed"
                        if run.testing_evidence
                        else ("Passed" if local_ok else "; ".join(val_reasons[:2]))
                    )
                    attempt_rec.validation_passed = (
                        run.validation_evidence.mandatory_gates_passed if run.validation_evidence else local_ok
                    )
                    if not local_ok:
                        err_detail = "Local testing/validation failed before push: " + "; ".join(val_reasons[:3])
                        attempt_rec.ci_result = "local_verification_failed"
                        attempt_rec.error = err_detail
                        attempt_rec.completed_at = utc_now_iso()
                        attempt_rec.duration_seconds = round(time.perf_counter() - t_start, 3)
                        self._finish_stage(
                            run,
                            ExecutionStageName.REVIEW_CORRECTION,
                            t_corr,
                            status=ExecutionStageStatus.FAILED,
                            error=err_detail,
                        )
                        exhausted = attempt_no >= run.ci_remediation.max_attempts
                        self._set_ci_remediation_status(
                            run,
                            "max_attempts_exhausted" if exhausted else "ci_failed",
                            err_detail,
                            in_progress=False,
                            level=logging.ERROR,
                        )
                        self._fail_run(run, err_detail, blocked=True)
                        return

                # 6. Focused correction commit on SAME Jira feature branch (automatically invalidates old CI, Review & HITL 2!)
                self._run_git_commit(run, attempt=len(run.commits) + 1)
                corr_rec.resulting_commit_sha = run.current_commit_sha
                attempt_rec.commit_sha = run.current_commit_sha
                self._set_ci_remediation_status(
                    run,
                    "commit_created",
                    f"Created correction commit {(run.current_commit_sha or '')[:10]} on '{bw.feature_branch}' (prior CI/Review/Approval invalidated).",
                    in_progress=True,
                )

                # 7. Authorized Push & Update Existing PR (never force-push, never create duplicate PR!)
                pr_exists = bool(run.pull_request and run.pull_request.created)
                needs_remote_push = bool((run.push_record and run.push_record.pushed) or pr_exists)
                if needs_remote_push and run.current_commit_sha:
                    self._set_ci_remediation_status(
                        run,
                        "push_in_progress",
                        f"Pushing correction commit {run.current_commit_sha[:10]} to existing branch '{bw.feature_branch}'.",
                        in_progress=True,
                    )
                    push_rec = self.git_service.push_feature_branch(
                        feature_workspace=bw.feature_workspace_path,
                        target_cfg=run.target_repo,
                        branch_name=bw.feature_branch,
                        expected_head_sha=run.current_commit_sha,
                        policy_enabled=settings.allow_remote_git_push,
                        user_authorized=run.authorization.authorize_branch_push,
                        previous_published_sha=(
                            run.push_record.published_commit_sha if run.push_record else None
                        ),
                    )
                    run.push_record = push_rec
                    if not push_rec.pushed:
                        reason = push_rec.blocking_reason or "Push authorization required to publish CI correction."
                        attempt_rec.ci_result = "awaiting_authorization"
                        attempt_rec.error = reason
                        attempt_rec.completed_at = utc_now_iso()
                        attempt_rec.duration_seconds = round(time.perf_counter() - t_start, 3)
                        self._finish_stage(
                            run,
                            ExecutionStageName.REVIEW_CORRECTION,
                            t_corr,
                            status=ExecutionStageStatus.AWAITING_AUTHORIZATION,
                            summary=reason,
                        )
                        self._set_ci_remediation_status(
                            run,
                            "human_intervention_required",
                            reason,
                            in_progress=False,
                            level=logging.WARNING,
                        )
                        run.status = ExecutionRunStatus.AWAITING_AUTHORIZATION
                        self.journal.save_run(run)
                        return

                    if pr_exists:
                        run.pull_request = self.pr_service.create_or_update_pull_request(
                            run=run,
                            policy_enabled=settings.allow_github_pr_creation,
                            user_authorized=run.authorization.authorize_pr_creation,
                        )

                run.metrics.ci_rerun_count += 1
                self._finish_stage(
                    run,
                    ExecutionStageName.REVIEW_CORRECTION,
                    t_corr,
                    summary=f"CI remediation commit {(run.current_commit_sha or '')[:10]} published; monitoring fresh CI.",
                )

                # 8. Monitor fresh mandatory CI checks bound strictly to the NEW commit SHA
                self._set_ci_remediation_status(
                    run,
                    "fresh_ci_running",
                    f"Monitoring fresh mandatory CI checks for commit {(run.current_commit_sha or '')[:10]}.",
                    in_progress=True,
                )
                passed = self._run_ci_verification(run)
                corr_rec.resolved = passed
                elapsed = round(time.perf_counter() - t_start, 3)
                attempt_rec.completed_at = utc_now_iso()
                attempt_rec.duration_seconds = elapsed
                attempt_rec.ci_workflow_run_id = run.ci_record.workflow_run_id if run.ci_record else None
                attempt_rec.ci_result = "passed" if passed else "failed"
                run.metrics.ci_remediation_total_seconds = round(
                    run.metrics.ci_remediation_total_seconds + elapsed, 3
                )

                if passed:
                    run.metrics.ci_successful_corrections += 1
                    self._set_ci_remediation_status(
                        run,
                        "ci_passed",
                        f"Fresh mandatory CI PASSED for commit {(run.current_commit_sha or '')[:10]}. Resuming Review Agent & HITL 2.",
                        in_progress=False,
                    )
                    if not self._run_review_and_correction_loop(run):
                        return
                    self._enter_human_approval_gate(run)
                else:
                    # Refresh failure analysis for the new CI failure
                    self._perform_ci_failure_analysis(run)
                    exhausted = attempt_no >= run.ci_remediation.max_attempts
                    self._set_ci_remediation_status(
                        run,
                        "max_attempts_exhausted" if exhausted else "ci_failed",
                        (
                            f"Fresh CI failed and max remediation attempts ({run.ci_remediation.max_attempts}) exhausted."
                            if exhausted
                            else f"Fresh CI failed on attempt #{attempt_no}; Review Agent remains blocked."
                        ),
                        in_progress=False,
                        level=logging.ERROR,
                    )
                    self._fail_run(
                        run,
                        f"Mandatory CI gate failed after remediation attempt #{attempt_no}: "
                        f"{run.ci_record.summary if run.ci_record else 'unknown failure'}",
                        blocked=True,
                    )
            except (GovernanceViolationError, WorkspaceIsolationError) as exc:
                err_msg = scrub_secrets(str(exc))
                self._set_ci_remediation_status(
                    run,
                    "human_intervention_required",
                    f"Blocked by governance/security guardrail: {err_msg}",
                    in_progress=False,
                    level=logging.ERROR,
                )
                self._fail_run(run, err_msg, blocked=True)
            except Exception as exc:  # noqa: BLE001
                err_msg = f"CI remediation error ({type(exc).__name__}): {scrub_secrets(str(exc))}"
                self._set_ci_remediation_status(
                    run,
                    "ci_failed",
                    err_msg,
                    in_progress=False,
                    level=logging.ERROR,
                )
                self._fail_run(run, err_msg, blocked=True)
            finally:
                with self._lock:
                    self._remediation_active.discard(run_id)
                if run.ci_remediation.in_progress:
                    run.ci_remediation.in_progress = False
                    self.journal.save_run(run)

    def refresh_ci_status(self, run_id: str) -> ExecutionRunRecord:
        """Manually refresh CI checks for an existing run without dispatching duplicate workflows."""
        run = self.journal.get_run(run_id)
        if run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")
        head_sha = run.current_commit_sha or ""
        if not head_sha:
            return run
        if run.pull_request and run.pull_request.created and self.pr_service.is_configured:
            ci_rec = self.pr_service.inspect_ci_checks(
                target_cfg=run.target_repo,
                head_commit_sha=head_sha,
                pr_number=run.pull_request.pr_number,
                base_commit_sha=run.branch_workspace.base_commit_sha if run.branch_workspace else "",
                required_check_names=run.required_ci_checks,
                permitted_skipped_checks=run.permitted_skipped_ci_checks,
                attempt_number=len(run.ci_history) + 1,
            )
            run.ci_record = ci_rec
            run.ci_history.append(ci_rec)
            self.journal.save_run(run)
            self.journal.append_event(
                run.run_id,
                ExecutionStageName.CI_VERIFICATION.value,
                "info",
                f"Refreshed CI status on {head_sha[:10]}: {ci_rec.status}.",
            )
        return self.journal.get_run(run_id) or run

    def _run_review_and_correction_loop(self, run: ExecutionRunRecord) -> bool:
        bw = run.branch_workspace
        if bw is None:
            raise RuntimeError("Branch workspace is required before running PR review.")
        repo_bundle = build_repository_context_bundle(
            requirement=run.requirement,
            target_repo_path=bw.target_repo_path,
            refresh_github=False,
        )

        while True:
            if self._check_cancelled(run):
                return False

            t_rev = self._start_stage(
                run,
                ExecutionStageName.REVIEW_AGENT,
                f"Reviewing exact commit revision {(run.current_commit_sha or '')[:10]}.",
            )
            head_sha = run.current_commit_sha or ""
            review_diff = run.integration_result.unified_diff if run.integration_result else ""
            review_files = run.integration_result.integrated_files if run.integration_result else []

            # Fetch live PR state from GitHub whenever a remote PR exists (never review outdated local diff)
            if (
                run.pull_request
                and run.pull_request.created
                and run.pull_request.pr_number is not None
                and self.pr_service.is_configured
            ):
                live_pr = self.pr_service.fetch_live_pr_state(
                    target_cfg=run.target_repo,
                    pr_number=run.pull_request.pr_number,
                )
                head_sha = live_pr.get("head_commit_sha") or head_sha
                review_diff = live_pr.get("unified_diff") or review_diff
                review_files = live_pr.get("files") or review_files
                run.current_commit_sha = head_sha
                run.pull_request.head_commit_sha = head_sha

            review = self.review_runner(
                jira_issue_key=run.jira_issue_key,
                requirement=run.requirement,
                approved_plan=run.approved_plan,
                head_commit_sha=head_sha,
                base_commit_sha=bw.base_commit_sha,
                unified_diff=review_diff,
                modified_files=review_files,
                testing_evidence=run.testing_evidence,
                validation_evidence=run.validation_evidence,
                ci_record=run.ci_record,
                correction_history=run.correction_history,
                pr_number=run.pull_request.pr_number if run.pull_request else None,
                pr_url=run.pull_request.pr_url if run.pull_request else None,
            )

            # Publish AI review comments to PR if policy + authorization allow (COMMENT only)
            if run.pull_request and run.pull_request.created and run.pull_request.pr_number is not None:
                published, comment_ids = self.pr_service.publish_ai_review(
                    target_cfg=run.target_repo,
                    pr_number=run.pull_request.pr_number,
                    head_commit_sha=head_sha,
                    review=review,
                    unified_diff=review_diff,
                    policy_enabled=settings.allow_github_pr_review_comments,
                    user_authorized=run.authorization.authorize_pr_review_comments,
                )
                review.published_to_pr = published
                review.published_comment_ids = comment_ids

            run.review_history.append(review)
            run.latest_review = review
            run.metrics.ai_review_seconds = round(
                run.metrics.ai_review_seconds + review.duration_seconds, 3
            )
            run.metrics.review_comment_count = sum(len(r.findings) for r in run.review_history)
            run.metrics.valid_review_findings = sum(r.confirmed_count for r in run.review_history)
            run.metrics.invalid_review_findings = sum(r.unverified_count for r in run.review_history)

            self._finish_stage(
                run,
                ExecutionStageName.REVIEW_AGENT,
                t_rev,
                summary=(
                    f"AI Review verdict='{review.verdict}' on {head_sha[:10]} "
                    f"({review.confirmed_count} confirmed, {review.unverified_count} unverified)."
                ),
            )

            actionable = [
                f for f in review.findings if f.actionable and f.severity in {"critical", "high"}
            ]
            if not actionable:
                # Mark review_correction skipped if never needed
                corr_st = self._stage(run, ExecutionStageName.REVIEW_CORRECTION)
                if corr_st.status == ExecutionStageStatus.PENDING:
                    corr_st.status = ExecutionStageStatus.SKIPPED
                    corr_st.summary = "No actionable critical/high AI review defects required correction."
                    self.journal.save_run(run)
                return True

            if len(run.correction_history) >= run.max_correction_attempts:
                self._fail_run(
                    run,
                    f"AI Review identified {len(actionable)} actionable critical/high defect(s) and "
                    f"bounded correction limit ({run.max_correction_attempts}) is exhausted.",
                    blocked=True,
                )
                return False

            # --- Stage 13: Post-Review Correction Cycle (same feature branch & PR!) ---
            t_corr = self._start_stage(
                run,
                ExecutionStageName.REVIEW_CORRECTION,
                f"Addressing {len(actionable)} actionable AI review finding(s) on existing branch '{bw.feature_branch}'.",
            )
            agents_needed = {f.responsible_agent for f in actionable}
            responsible = "both" if len(agents_needed) > 1 else next(iter(agents_needed))
            reasons = [
                f"[{f.severity.upper()}] {f.file_path}:{f.line_number or ''} — {f.description} "
                f"(Fix: {f.recommended_correction})"
                for f in actionable
            ]
            corr_rec = self._apply_targeted_correction(
                run=run,
                phase="post_review",
                responsible=responsible,
                reasons=reasons,
                repo_bundle=repo_bundle,
                apply_directly_to_feature=True,
            )

            # Re-execute tests & validation on the corrected feature branch (unless both skipped)
            if not (run.skip_testing and run.skip_validation) and not run.skip_testing_and_validation:
                passed, val_reasons, _ = self._run_testing_and_validation_once(run)
                if not passed:
                    self._finish_stage(
                        run,
                        ExecutionStageName.REVIEW_CORRECTION,
                        t_corr,
                        status=ExecutionStageStatus.FAILED,
                        error="; ".join(val_reasons[:3]),
                    )
                    self._fail_run(run, "Testing/validation failed during review correction cycle.", blocked=True)
                    return False

            # New correction commit on existing feature branch
            self._run_git_commit(run, attempt=len(run.commits) + 1)
            corr_rec.resulting_commit_sha = run.current_commit_sha
            corr_rec.resolved = True

            # Push updated branch & update existing PR if originally published
            if run.push_record and run.push_record.pushed and run.current_commit_sha:
                run.push_record = self.git_service.push_feature_branch(
                    feature_workspace=bw.feature_workspace_path,
                    target_cfg=run.target_repo,
                    branch_name=bw.feature_branch,
                    expected_head_sha=run.current_commit_sha,
                    policy_enabled=settings.allow_remote_git_push,
                    user_authorized=run.authorization.authorize_branch_push,
                    previous_published_sha=run.push_record.published_commit_sha,
                )
            if run.pull_request and run.pull_request.created:
                run.pull_request = self.pr_service.create_or_update_pull_request(
                    run=run,
                    policy_enabled=settings.allow_github_pr_creation,
                    user_authorized=run.authorization.authorize_pr_creation,
                )

            self._finish_stage(
                run,
                ExecutionStageName.REVIEW_CORRECTION,
                t_corr,
                summary=f"Correction commit {(run.current_commit_sha or '')[:10]} created; re-verifying CI & Review.",
            )
            # Re-verify CI after post-review correction commit (Requirement 14)
            if not self._run_ci_with_correction_loop(run):
                return False
            # Loop continues to re-review the updated head commit SHA

    @staticmethod
    def _compute_review_digest(review: PRReviewRecord | None) -> str:
        if review is None:
            return ""
        payload = {
            "review_id": review.review_id,
            "reviewed_commit_sha": review.reviewed_commit_sha,
            "verdict": review.verdict,
            "findings": [
                {
                    "id": f.finding_id,
                    "severity": f.severity,
                    "file": f.file_path,
                    "line": f.line_number,
                    "confirmed": f.confirmed,
                    "actionable": f.actionable,
                }
                for f in review.findings
            ],
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _sign_approval_record(run: ExecutionRunRecord, rec: HumanApprovalRecord) -> str:
        payload = {
            "approval_id": rec.approval_id,
            "run_id": run.run_id,
            "thread_id": run.thread_id or "",
            "jira_issue_key": run.jira_issue_key,
            "repository": rec.repository,
            "feature_branch": rec.feature_branch,
            "pr_number": rec.pr_number,
            "bound_commit_sha": rec.bound_commit_sha,
            "bound_artifact_digest": rec.bound_artifact_digest,
            "bound_plan_digest": rec.bound_plan_digest,
            "bound_review_digest": rec.bound_review_digest,
            "bound_ci_identity": rec.bound_ci_identity,
            "reviewer": rec.reviewer or "",
            "reviewer_identity_type": rec.reviewer_identity_type,
            "decision": rec.decision,
            "decided_at": rec.decided_at or "",
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    def _invalidate_human_approval(self, run: ExecutionRunRecord, reason: str) -> None:
        if run.human_approval is None:
            return
        prev = run.human_approval.model_copy(update={"stale": True, "invalidation_reason": reason})
        if (prev.decision != "pending" or prev.approval_id) and not any(
            h.approval_id and h.approval_id == prev.approval_id for h in run.human_approval_history
        ):
            run.human_approval_history.append(prev)
        run.human_approval.stale = True
        run.human_approval.invalidation_reason = reason
        ha_st = self._stage(run, ExecutionStageName.HUMAN_APPROVAL)
        if ha_st.status in {ExecutionStageStatus.COMPLETED, ExecutionStageStatus.AWAITING_HUMAN_APPROVAL}:
            ha_st.invalidated = True
            ha_st.status = ExecutionStageStatus.PENDING
            ha_st.summary = f"Approval invalidated: {reason}"
        log_audit_event(
            "approval_invalidated",
            f"Human approval invalidated for {run.jira_issue_key} ({run.run_id}): {reason}",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=ExecutionStageName.HUMAN_APPROVAL.value,
            level=logging.WARNING,
            extra_data={"approval_id": prev.approval_id, "reason": reason},
        )

    def _enter_human_approval_gate(self, run: ExecutionRunRecord) -> None:
        now = utc_now_iso()
        # Evaluate pre-approval quality snapshot so Quality metrics & gates are ready for HITL 2 (no circular dependency)
        pre_report = self._compute_scoring_snapshot(run)
        run.metrics.scoring_report = pre_report
        score_val = pre_report.get("overall_weighted_score")
        if run.metrics.first_pass_score is None and score_val is not None:
            run.metrics.first_pass_score = score_val
        if score_val is not None:
            run.metrics.final_score = score_val

        # Archive any prior non-pending approval record before opening a fresh approval request
        if (
            run.human_approval is not None
            and run.human_approval.decision != "pending"
            and not any(
                h.approval_id and h.approval_id == run.human_approval.approval_id
                for h in run.human_approval_history
            )
        ):
            run.human_approval_history.append(run.human_approval.model_copy(deep=True))

        st = self._stage(run, ExecutionStageName.HUMAN_APPROVAL)
        st.status = ExecutionStageStatus.AWAITING_HUMAN_APPROVAL
        st.invalidated = False
        st.started_at = now
        st.attempt += 1
        st.summary = (
            f"Awaiting human PR review & approval bound to commit {(run.current_commit_sha or '')[:10]} "
            "(PR is never auto-merged)."
        )
        run.current_stage = ExecutionStageName.HUMAN_APPROVAL
        run.status = ExecutionRunStatus.AWAITING_HUMAN_APPROVAL

        ci = run.ci_record
        ci_identity = ""
        if ci is not None:
            ci_identity = (
                f"{ci.mode}:{ci.workflow_run_id or ci.attempt_number}:{(ci.commit_sha or '')[:12]}"
            )
        repo_ident = (
            (run.pull_request.repository if run.pull_request and run.pull_request.repository else "")
            or run.target_repo.local_path
        )
        run.human_approval = HumanApprovalRecord(
            approval_id=f"hap-{uuid4().hex[:12]}",
            decision="pending",
            bound_commit_sha=run.current_commit_sha or "",
            bound_artifact_digest=(
                run.integration_result.artifact_digest if run.integration_result else ""
            ),
            bound_plan_digest=run.plan_digest,
            bound_review_id=run.latest_review.review_id if run.latest_review else "",
            bound_review_digest=self._compute_review_digest(run.latest_review),
            bound_ci_attempt=ci.attempt_number if ci else 0,
            bound_ci_identity=ci_identity,
            repository=repo_ident,
            feature_branch=run.branch_workspace.feature_branch if run.branch_workspace else "",
            pr_number=run.pull_request.pr_number if run.pull_request else None,
            requested_at=now,
            stale=False,
        )
        self.journal.save_run(run)
        self.journal.append_event(
            run.run_id,
            ExecutionStageName.HUMAN_APPROVAL.value,
            "info",
            st.summary,
            {
                "approval_id": run.human_approval.approval_id,
                "bound_commit_sha": run.current_commit_sha,
                "bound_artifact_digest": run.human_approval.bound_artifact_digest,
            },
        )
        log_audit_event(
            "approval_requested",
            f"HITL 2 human approval requested for {run.jira_issue_key} commit {(run.current_commit_sha or '')[:10]}.",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=ExecutionStageName.HUMAN_APPROVAL.value,
            extra_data={
                "approval_id": run.human_approval.approval_id,
                "bound_commit_sha": run.current_commit_sha,
                "bound_artifact_digest": run.human_approval.bound_artifact_digest,
                "pr_number": run.human_approval.pr_number,
            },
        )

    # ------------------------------------------------------------------
    # Authorization resume & Human PR Approval Gate (Sections 13, 20, 21, 23)
    # ------------------------------------------------------------------

    def authorize_and_resume_publication(
        self,
        run_id: str,
        request: ExecutionAuthorizeRequest,
        *,
        async_execution: bool = True,
    ) -> ExecutionRunRecord:
        run = self.journal.get_run(run_id)
        if run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")
        if run.status != ExecutionRunStatus.AWAITING_AUTHORIZATION:
            raise GovernanceViolationError(
                f"Execution run '{run_id}' is not awaiting external write authorization (status={run.status.value})."
            )
        run.authorization.authorize_branch_push = request.authorize_branch_push
        run.authorization.authorize_pr_creation = request.authorize_pr_creation
        run.authorization.authorize_pr_review_comments = request.authorize_pr_review_comments
        run.authorization.authorize_dev_validation = request.authorize_dev_validation
        run.authorization.authorized_by = request.authorized_by
        run.authorization.authorized_at = utc_now_iso()
        run.status = ExecutionRunStatus.RUNNING
        self.journal.save_run(run)
        self.journal.append_event(
            run.run_id,
            ExecutionStageName.GIT_PUSH.value,
            "info",
            f"External publication authorization updated by {request.authorized_by}; resuming workflow.",
        )

        skip_remote = not request.authorize_branch_push
        if async_execution:
            self._launch_background(
                run.run_id,
                lambda rid: self._continue_from_publication(rid, skip_remote_publication=skip_remote),
            )
            return self.journal.get_run(run.run_id) or run

        self._continue_from_publication(run.run_id, skip_remote_publication=skip_remote)
        return self.journal.get_run(run.run_id) or run

    def submit_human_pr_review(
        self,
        run_id: str,
        review_req: HumanPRReviewRequest,
        *,
        async_execution: bool = False,
    ) -> ExecutionRunRecord:
        run = self.journal.get_run(run_id)
        if run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")
        if run.status != ExecutionRunStatus.AWAITING_HUMAN_APPROVAL or run.human_approval is None:
            raise GovernanceViolationError(
                f"Execution run '{run_id}' is not awaiting human approval (status={run.status.value})."
            )

        # Bind human approval strictly to the exact PR head commit SHA, artifact digest & prerequisites
        if run.human_approval.decision != "pending":
            log_audit_event(
                "duplicate_approval_rejected",
                f"Duplicate HITL 2 approval rejected for {run.jira_issue_key} ({run.run_id}).",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.HUMAN_APPROVAL.value,
                level=logging.WARNING,
                extra_data={"reviewer": review_req.reviewer, "existing_decision": run.human_approval.decision},
            )
            raise GovernanceViolationError(
                f"Duplicate approval submission rejected: decision '{run.human_approval.decision}' was already recorded."
            )
        expected_sha = run.current_commit_sha or run.human_approval.bound_commit_sha
        if review_req.head_commit_sha.strip() != expected_sha:
            log_audit_event(
                "stale_approval_rejected",
                f"Stale HITL 2 approval rejected for {run.jira_issue_key}: commit mismatch.",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.HUMAN_APPROVAL.value,
                level=logging.WARNING,
                extra_data={
                    "reviewer": review_req.reviewer,
                    "submitted_sha": review_req.head_commit_sha.strip()[:12],
                    "expected_sha": expected_sha[:12],
                },
            )
            raise GovernanceViolationError(
                f"Stale approval rejected: submitted commit '{review_req.head_commit_sha[:10]}' does not "
                f"match current PR head commit '{expected_sha[:10]}'. Review the latest revision."
            )
        current_art_digest = (
            run.integration_result.artifact_digest if run.integration_result else ""
        )
        if (
            review_req.expected_artifact_digest
            and current_art_digest
            and review_req.expected_artifact_digest.strip() != current_art_digest
        ):
            log_audit_event(
                "stale_approval_rejected",
                f"Stale HITL 2 approval rejected for {run.jira_issue_key}: artifact digest mismatch.",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.HUMAN_APPROVAL.value,
                level=logging.WARNING,
                extra_data={"reviewer": review_req.reviewer},
            )
            raise GovernanceViolationError(
                "Stale approval rejected: submitted artifact digest does not match current integrated artifact."
            )
        if review_req.decision in {"request_changes", "reject"} and not review_req.comments.strip():
            action_label = "Request Changes" if review_req.decision == "request_changes" else "Reject"
            raise GovernanceViolationError(
                f"{action_label} requires reviewer comments explaining the reason or requested edits."
            )
        if review_req.decision == "approve":
            if not review_req.acknowledged_review:
                raise GovernanceViolationError(
                    "Final approval requires explicit review acknowledgement."
                )
            can_approve, unmet = evaluate_final_approval_prerequisites(run)
            if not can_approve:
                raise GovernanceViolationError(
                    "Final approval blocked by unmet mandatory prerequisites: " + "; ".join(unmet)
                )

        now = utc_now_iso()
        waiting_secs = 0.0
        if run.human_approval.requested_at:
            try:
                req_dt = datetime.fromisoformat(run.human_approval.requested_at)
                now_dt = datetime.fromisoformat(now)
                waiting_secs = round(max((now_dt - req_dt).total_seconds(), 0.0), 3)
            except ValueError:
                waiting_secs = 0.0

        if not run.human_approval.approval_id:
            run.human_approval.approval_id = f"hap-{uuid4().hex[:12]}"
        run.human_approval.decision = review_req.decision
        run.human_approval.reviewer = review_req.reviewer
        run.human_approval.reviewer_identity_type = review_req.reviewer_identity_type
        run.human_approval.acknowledged_review = review_req.acknowledged_review
        run.human_approval.comments = review_req.comments.strip()
        run.human_approval.decided_at = now
        run.human_approval.waiting_seconds = waiting_secs
        run.human_approval.active_review_seconds = review_req.active_review_seconds
        run.human_approval.human_modification_seconds = review_req.human_modification_seconds
        run.human_approval.accepted_ai_findings = review_req.accepted_ai_findings
        run.human_approval.disputed_ai_findings = review_req.disputed_ai_findings
        run.human_approval.stale = False
        run.human_approval.signature = self._sign_approval_record(run, run.human_approval)
        run.human_approval_history.append(run.human_approval.model_copy(deep=True))

        run.metrics.human_approval_waiting_seconds = round(
            run.metrics.human_approval_waiting_seconds + waiting_secs, 3
        )
        run.metrics.human_active_review_seconds = round(
            run.metrics.human_active_review_seconds + review_req.active_review_seconds, 3
        )
        run.metrics.human_modification_seconds = round(
            run.metrics.human_modification_seconds + review_req.human_modification_seconds, 3
        )
        run.metrics.human_accepted_ai_findings += review_req.accepted_ai_findings
        run.metrics.human_disputed_ai_findings += review_req.disputed_ai_findings

        st = self._stage(run, ExecutionStageName.HUMAN_APPROVAL)
        st.completed_at = now
        st.duration_seconds = waiting_secs

        if review_req.decision == "reject":
            if run.metrics.first_pass_human_accepted is None:
                run.metrics.first_pass_human_accepted = False
            run.metrics.final_human_accepted = False
            run.metrics.human_rejection_reasons.append(review_req.comments.strip())
            st.status = ExecutionStageStatus.FAILED
            st.summary = f"Rejected by {review_req.reviewer}: {review_req.comments.strip()}"
            run.status = ExecutionRunStatus.REJECTED
            run.failure_reason = st.summary
            self.journal.save_run(run)
            log_audit_event(
                "approval_rejected",
                f"HITL 2 rejected by {review_req.reviewer} for {run.jira_issue_key} ({expected_sha[:10]}).",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.HUMAN_APPROVAL.value,
                level=logging.WARNING,
                extra_data={
                    "approval_id": run.human_approval.approval_id,
                    "reviewer": review_req.reviewer,
                    "signature": run.human_approval.signature[:16],
                },
            )
            self._run_scoring_and_reporting(run, final_status=ExecutionRunStatus.REJECTED)
            return self.journal.get_run(run.run_id) or run

        if review_req.decision == "request_changes":
            log_audit_event(
                "changes_requested",
                f"HITL 2 changes requested by {review_req.reviewer} for {run.jira_issue_key} ({expected_sha[:10]}).",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.HUMAN_APPROVAL.value,
                level=logging.WARNING,
                extra_data={
                    "approval_id": run.human_approval.approval_id,
                    "reviewer": review_req.reviewer,
                    "trigger_correction": review_req.trigger_correction,
                },
            )
            run.metrics.human_requested_changes_count += 1
            if run.metrics.first_pass_human_accepted is None:
                run.metrics.first_pass_human_accepted = False
            self._invalidate_human_approval(run, f"Changes requested by {review_req.reviewer}")
            if review_req.trigger_correction and review_req.comments.strip() and run.branch_workspace is not None:
                run.metrics.human_correction_cycles += 1
                st.status = ExecutionStageStatus.RETRYING
                st.summary = f"Changes requested by {review_req.reviewer}; running correction cycle."
                run.status = ExecutionRunStatus.RUNNING
                self.journal.save_run(run)
                self.journal.append_event(
                    run.run_id,
                    ExecutionStageName.HUMAN_APPROVAL.value,
                    "warning",
                    f"Human reviewer {review_req.reviewer} requested changes; starting automated correction.",
                )
                repo_bundle = build_repository_context_bundle(
                    requirement=run.requirement,
                    target_repo_path=run.branch_workspace.target_repo_path,
                    refresh_github=False,
                )
                # Route genuine test-only feedback to test_case_agent; application changes to coding_agent
                comment_lower = review_req.comments.lower()
                test_only_tokens = ("src/test/", "test_", "junit", "pytest", "unit test", "test case")
                app_tokens = ("src/main/", "controller", "service", "entity", "model", "validator", "endpoint")
                responsible_agent = (
                    "test_case_agent"
                    if any(tok in comment_lower for tok in test_only_tokens)
                    and not any(tok in comment_lower for tok in app_tokens)
                    else "coding_agent"
                )
                t_corr = self._start_stage(
                    run,
                    ExecutionStageName.REVIEW_CORRECTION,
                    f"Applying human-requested changes from {review_req.reviewer} via {responsible_agent} on '{run.branch_workspace.feature_branch}'.",
                )
                corr_rec = self._apply_targeted_correction(
                    run=run,
                    phase="human_changes",
                    responsible=responsible_agent,
                    reasons=[f"Human reviewer ({review_req.reviewer}) requested: {review_req.comments.strip()}"],
                    repo_bundle=repo_bundle,
                    apply_directly_to_feature=True,
                )
                if not (run.skip_testing and run.skip_validation) and not run.skip_testing_and_validation:
                    passed, val_reasons, _ = self._run_testing_and_validation_once(run)
                    if not passed and not run.continue_on_test_validation_failure:
                        self._finish_stage(
                            run,
                            ExecutionStageName.REVIEW_CORRECTION,
                            t_corr,
                            status=ExecutionStageStatus.FAILED,
                            error="; ".join(val_reasons[:3]),
                        )
                        self._fail_run(run, "Testing/validation failed during human-requested correction.", blocked=True)
                        return self.journal.get_run(run.run_id) or run
                self._run_git_commit(run, attempt=len(run.commits) + 1)
                corr_rec.resulting_commit_sha = run.current_commit_sha
                corr_rec.resolved = True
                self._finish_stage(
                    run,
                    ExecutionStageName.REVIEW_CORRECTION,
                    t_corr,
                    summary=f"Applied human-requested changes in commit {(run.current_commit_sha or '')[:10]}.",
                )
                self._continue_from_publication(
                    run.run_id,
                    skip_remote_publication=not (run.push_record and run.push_record.pushed),
                )
                return self.journal.get_run(run.run_id) or run

            st.status = ExecutionStageStatus.BLOCKED
            st.summary = f"Changes requested by {review_req.reviewer}: {review_req.comments.strip()}"
            run.status = ExecutionRunStatus.CHANGES_REQUESTED
            self.journal.save_run(run)
            self.journal.append_event(
                run.run_id,
                ExecutionStageName.HUMAN_APPROVAL.value,
                "warning",
                st.summary,
            )
            return self.journal.get_run(run.run_id) or run

        # Approved! Record acceptance metrics and proceed to DEV Validation -> Scoring & Reporting
        if run.metrics.first_pass_human_accepted is None:
            run.metrics.first_pass_human_accepted = True
        run.metrics.final_human_accepted = True
        st.status = ExecutionStageStatus.COMPLETED
        st.summary = (
            f"Approved by {review_req.reviewer} for commit {expected_sha[:10]} "
            "(PR ready for manual merge; auto-merge disabled)."
        )
        run.status = ExecutionRunStatus.RUNNING
        self.journal.save_run(run)
        self.journal.append_event(run.run_id, ExecutionStageName.HUMAN_APPROVAL.value, "info", st.summary)
        log_audit_event(
            "approval_granted",
            f"HITL 2 approved by {review_req.reviewer} for {run.jira_issue_key} commit {expected_sha[:10]}.",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=ExecutionStageName.HUMAN_APPROVAL.value,
            extra_data={
                "approval_id": run.human_approval.approval_id,
                "reviewer": review_req.reviewer,
                "bound_commit_sha": expected_sha,
                "signature": run.human_approval.signature[:16],
            },
        )

        if async_execution:
            self._launch_background(run.run_id, self._execute_post_approval)
            return self.journal.get_run(run.run_id) or run

        self._execute_post_approval(run.run_id)
        return self.journal.get_run(run.run_id) or run

    def _execute_post_approval(self, run_id: str) -> None:
        run = self.journal.get_run(run_id, include_events=False)
        if run is None or run.branch_workspace is None:
            return
        with log_context(
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=ExecutionStageName.DEV_VALIDATION.value,
        ):
            self._execute_post_approval_body(run)

    def _execute_post_approval_body(self, run: ExecutionRunRecord) -> None:
        if run.branch_workspace is None:
            raise RuntimeError("Branch workspace is required before post-approval validation.")
        try:
            # --- Stage 15: Final DEV Validation ---
            t_dev = self._start_stage(
                run,
                ExecutionStageName.DEV_VALIDATION,
                f"Running isolated DEV validation for approved commit {(run.current_commit_sha or '')[:10]}.",
            )
            dev_rec = self.dev_validation_runner(
                feature_workspace=run.branch_workspace.feature_workspace_path,
                approved_commit_sha=run.current_commit_sha or "",
                policy_enabled=settings.allow_dev_validation_deploy,
                user_authorized=run.authorization.authorize_dev_validation,
            )
            run.dev_validation = dev_rec
            dev_status = (
                ExecutionStageStatus.COMPLETED
                if dev_rec.passed
                else (
                    ExecutionStageStatus.SKIPPED
                    if not dev_rec.executed
                    else ExecutionStageStatus.FAILED
                )
            )
            run.metrics.dev_validation_seconds = self._finish_stage(
                run,
                ExecutionStageName.DEV_VALIDATION,
                t_dev,
                status=dev_status,
                summary=dev_rec.summary,
                error=dev_rec.blocking_reason if dev_status == ExecutionStageStatus.FAILED else None,
            )

            # Cleanup auxiliary parallel worktrees while retaining feature worktree evidence
            self.git_service.cleanup_auxiliary_worktrees(
                run.branch_workspace.target_repo_path,
                run.run_id,
            )

            final_status = (
                ExecutionRunStatus.FAILED
                if dev_status == ExecutionStageStatus.FAILED
                else ExecutionRunStatus.COMPLETED
            )
            self._run_scoring_and_reporting(run, final_status=final_status)
        except Exception as exc:  # noqa: BLE001
            self._fail_run(run, f"Post-approval error ({type(exc).__name__}): {scrub_secrets(str(exc))}")

    def _compute_scoring_snapshot(self, run: ExecutionRunRecord) -> dict[str, Any]:
        test_ev = run.testing_evidence
        val_ev = run.validation_evidence
        ci = run.ci_record
        rev = run.latest_review

        # Requirement 18: mark skipped evaluation criteria as unevaluated unless equivalent
        # independently verified CI evidence is available!
        ci_verified = bool(
            ci and ci.mode == "github_actions" and ci.mandatory_passed and not ci.stale
        )
        ci_categories = {c.category for c in (ci.checks if ci_verified and ci else []) if c.conclusion == "success"}
        unevaluated: list[str] = []

        if (run.skip_validation or run.skip_testing_and_validation) and val_ev is None:
            func_ratio: float | None = None
            unevaluated.append("functional_completeness")
        else:
            total_ac = max(len(run.requirement.acceptance_criteria), 1)
            mapped_ac = (
                sum(1 for vals in val_ev.requirement_traceability.values() if vals)
                if val_ev
                else 0
            )
            func_ratio = min(1.0, mapped_ac / total_ac) if val_ev else None
            if func_ratio is None:
                unevaluated.append("functional_completeness")

        if test_ev is not None and test_ev.evidence_verified:
            tests_total: int | None = test_ev.total_tests
            tests_passed: int | None = test_ev.passed_tests
            tests_failed = test_ev.failed_tests
            line_cov = test_ev.line_coverage_percent
        elif ci_verified and ("unit_regression_testing" in ci_categories or "application_build" in ci_categories):
            tests_total = max(ci.passed_checks, 1) if ci else None
            tests_passed = ci.passed_checks if ci else None
            tests_failed = ci.failed_checks if ci else 0
            line_cov = None
        else:
            tests_total = None
            tests_passed = None
            tests_failed = 0
            line_cov = None
            unevaluated.append("testing")

        if val_ev is not None:
            crit_sec = sum(1 for f in val_ev.security_findings if f.get("severity") == "critical") + len(
                val_ev.secret_findings
            )
            high_sec = sum(1 for f in val_ev.security_findings if f.get("severity") == "high")
            maint_count: int | None = len(val_ev.static_findings)
            qual_violations: int | None = len(val_ev.static_findings)
        else:
            crit_sec = 0
            high_sec = 0
            if ci_verified and "code_quality_lint" in ci_categories:
                qual_violations = 0
                maint_count = 0
            else:
                qual_violations = None
                maint_count = None
                unevaluated.extend(["code_quality", "maintainability"])
            if not (ci_verified and ("sast_security" in ci_categories or "secret_scanning" in ci_categories)):
                unevaluated.append("security")

        run.unevaluated_criteria = sorted(set(unevaluated))
        scoring_in = ScoringInput(
            requirement_title=run.requirement.title,
            implementation_artifact_id=(
                run.integration_result.artifact_digest[:16]
                if run.integration_result and run.integration_result.artifact_digest
                else run.run_id
            ),
            functional_completeness_ratio=func_ratio,
            tests_total=tests_total,
            tests_passed=tests_passed,
            tests_failed=tests_failed,
            line_coverage_percent=line_cov,
            new_quality_violations=qual_violations,
            verified_critical_security_findings=crit_sec,
            high_security_findings=high_sec,
            maintainability_violations=maint_count,
            reviewer_agreement_ratio=rev.agreement_ratio if rev else None,
            plan_approved=True,
            upstream_contains_mock=False,
        )
        scored = evaluate_scoring(scoring_in, is_mock=False)
        payload = json.loads(scored.model_dump_json())
        payload["execution_classification"] = run.execution_classification
        payload["benchmark_eligible"] = run.execution_classification == "standard_benchmark"
        payload["unevaluated_criteria"] = run.unevaluated_criteria
        return payload

    def _run_scoring_and_reporting(
        self,
        run: ExecutionRunRecord,
        *,
        final_status: ExecutionRunStatus,
    ) -> None:
        t0 = self._start_stage(
            run,
            ExecutionStageName.SCORING_REPORTING,
            "Computing final quality scores, productivity metrics, and research evidence report.",
        )
        report = self._compute_scoring_snapshot(run)
        run.metrics.scoring_report = report
        run.metrics.final_score = report.get("overall_weighted_score")

        # Separate automated execution duration from human waiting/review/modification effort
        m = run.metrics
        m.automated_execution_seconds = round(
            m.branch_creation_seconds
            + m.parallel_wall_seconds
            + m.integration_seconds
            + m.testing_seconds
            + m.validation_seconds
            + m.commit_and_push_seconds
            + m.pr_creation_seconds
            + (m.ci_queue_seconds or 0.0)
            + (m.ci_execution_seconds or 0.0)
            + m.ai_review_seconds
            + m.dev_validation_seconds,
            3,
        )
        try:
            created_dt = datetime.fromisoformat(run.created_at)
            now_dt = datetime.fromisoformat(utc_now_iso())
            m.total_end_to_end_seconds = round(max((now_dt - created_dt).total_seconds(), 0.0), 3)
        except ValueError:
            m.total_end_to_end_seconds = round(
                m.automated_execution_seconds + m.human_approval_waiting_seconds, 3
            )

        run.status = final_status
        run.completed_at = utc_now_iso()
        self._finish_stage(
            run,
            ExecutionStageName.SCORING_REPORTING,
            t0,
            summary=(
                f"First-pass score={m.first_pass_score}, final score={m.final_score}; "
                f"automated={m.automated_execution_seconds}s, human_active={m.human_active_review_seconds}s."
            ),
        )

    # ------------------------------------------------------------------
    # Recovery, Resume, Confirmed Cancellation, and Cancel & Start Fresh
    # ------------------------------------------------------------------

    @staticmethod
    def _stage_index(stage: ExecutionStageName) -> int:
        return ALL_EXECUTION_STAGES.index(stage)

    def _invalidate_downstream_after_stage(
        self,
        run: ExecutionRunRecord,
        *,
        from_stage: ExecutionStageName,
        reason: str,
    ) -> list[str]:
        """Invalidate downstream stages and evidence after `from_stage` while preserving history."""
        cutoff = self._stage_index(from_stage)
        invalidated_names: list[str] = []
        for st in run.stages:
            if self._stage_index(st.stage) <= cutoff:
                continue
            if st.status in {
                ExecutionStageStatus.COMPLETED,
                ExecutionStageStatus.SKIPPED,
                ExecutionStageStatus.AWAITING_AUTHORIZATION,
                ExecutionStageStatus.AWAITING_HUMAN_APPROVAL,
                ExecutionStageStatus.FAILED,
                ExecutionStageStatus.BLOCKED,
                ExecutionStageStatus.INTERRUPTED,
            }:
                st.invalidated = True
                st.status = ExecutionStageStatus.PENDING
                st.completed_at = None
                st.error = None
                st.summary = f"Invalidated: {reason}"
                invalidated_names.append(st.stage.value)

        if cutoff < self._stage_index(ExecutionStageName.TESTING_AGENT):
            run.testing_evidence = None
        if cutoff < self._stage_index(ExecutionStageName.VALIDATION_AGENT) and not run.skip_validation:
            run.validation_evidence = None
        if cutoff < self._stage_index(ExecutionStageName.CI_VERIFICATION):
            if run.ci_record is not None:
                run.ci_record.stale = True
            for ci_item in run.ci_history:
                ci_item.stale = True
        if cutoff < self._stage_index(ExecutionStageName.REVIEW_AGENT):
            if run.latest_review is not None:
                run.latest_review.stale = True
            for rev in run.review_history:
                rev.stale = True
        if (
            cutoff < self._stage_index(ExecutionStageName.HUMAN_APPROVAL)
            and run.human_approval is not None
            and not run.human_approval.stale
        ):
            self._invalidate_human_approval(run, reason)
        if cutoff < self._stage_index(ExecutionStageName.SCORING_REPORTING):
            run.metrics.final_score = None
            run.metrics.scoring_report = {}

        if invalidated_names:
            self.journal.append_event(
                run.run_id,
                from_stage.value,
                "warning",
                f"Invalidated downstream phases ({', '.join(invalidated_names)}): {reason}",
                {"invalidated_stages": invalidated_names, "reason": reason},
            )
        return invalidated_names

    def _determine_resume_stage(
        self,
        run: ExecutionRunRecord,
    ) -> tuple[ExecutionStageName | None, ExecutionStageName | None]:
        """Identify (last_completed_phase, earliest_incomplete_mandatory_phase) without treating SKIPPED as COMPLETED."""
        last_completed: ExecutionStageName | None = None
        skip_testing = bool(run.skip_testing or run.skip_testing_and_validation)
        skip_validation = bool(run.skip_validation or run.skip_testing_and_validation)

        for stage_name in ALL_EXECUTION_STAGES:
            st = self._stage(run, stage_name)
            if stage_name in {
                ExecutionStageName.REQUIREMENT_ANALYSIS,
                ExecutionStageName.IMPLEMENTATION_PLAN,
                ExecutionStageName.PLAN_APPROVAL,
                ExecutionStageName.GO_INITIATION,
            }:
                if st.status == ExecutionStageStatus.COMPLETED:
                    last_completed = stage_name
                continue

            if stage_name == ExecutionStageName.BRANCH_CREATION:
                if st.status == ExecutionStageStatus.COMPLETED and not st.invalidated and run.branch_workspace:
                    last_completed = stage_name
                    continue
                return last_completed, stage_name

            if stage_name in {ExecutionStageName.CODING_AGENT, ExecutionStageName.TEST_CASE_AGENT}:
                integ_st = self._stage(run, ExecutionStageName.CODE_TEST_INTEGRATION)
                integ_valid = (
                    integ_st.status == ExecutionStageStatus.COMPLETED
                    and not integ_st.invalidated
                    and run.integration_result is not None
                    and run.integration_result.succeeded
                )
                child_out = (
                    run.coding_output
                    if stage_name == ExecutionStageName.CODING_AGENT
                    else run.testcase_output
                )
                if (
                    st.status == ExecutionStageStatus.COMPLETED
                    and not st.invalidated
                    and (integ_valid or (child_out is not None and child_out.status == "completed"))
                ):
                    last_completed = stage_name
                    continue
                return last_completed, stage_name

            if stage_name == ExecutionStageName.CODE_TEST_INTEGRATION:
                if (
                    st.status == ExecutionStageStatus.COMPLETED
                    and not st.invalidated
                    and run.integration_result is not None
                    and run.integration_result.succeeded
                ):
                    last_completed = stage_name
                    continue
                return last_completed, stage_name

            if stage_name == ExecutionStageName.TESTING_AGENT:
                if skip_testing:
                    continue
                test_ev = run.testing_evidence
                test_valid = (
                    st.status == ExecutionStageStatus.COMPLETED
                    and not st.invalidated
                    and test_ev is not None
                    and test_ev.execution_status == "passed"
                    and test_ev.build_succeeded
                    and test_ev.evidence_verified
                    and test_ev.failed_tests == 0
                )
                if test_valid:
                    last_completed = stage_name
                    continue
                return last_completed, stage_name

            if stage_name == ExecutionStageName.VALIDATION_AGENT:
                if skip_validation:
                    continue
                val_ev = run.validation_evidence
                val_valid = (
                    st.status == ExecutionStageStatus.COMPLETED
                    and not st.invalidated
                    and val_ev is not None
                    and val_ev.mandatory_gates_passed
                )
                if val_valid:
                    last_completed = stage_name
                    continue
                return last_completed, stage_name

            if stage_name == ExecutionStageName.GIT_COMMIT:
                if (
                    st.status == ExecutionStageStatus.COMPLETED
                    and not st.invalidated
                    and bool(run.current_commit_sha)
                ):
                    last_completed = stage_name
                    continue
                return last_completed, stage_name

            if stage_name in {ExecutionStageName.GIT_PUSH, ExecutionStageName.PR_CREATION}:
                if st.status == ExecutionStageStatus.COMPLETED and not st.invalidated:
                    last_completed = stage_name
                    continue
                if st.status == ExecutionStageStatus.SKIPPED and not st.invalidated:
                    continue
                return last_completed, stage_name

            if stage_name == ExecutionStageName.CI_VERIFICATION:
                ci_rec = run.ci_record
                ci_valid = (
                    st.status == ExecutionStageStatus.COMPLETED
                    and not st.invalidated
                    and ci_rec is not None
                    and not ci_rec.stale
                    and ci_rec.mandatory_passed
                )
                if ci_valid:
                    last_completed = stage_name
                    continue
                return last_completed, stage_name

            if stage_name == ExecutionStageName.REVIEW_AGENT:
                rev = run.latest_review
                rev_valid = (
                    st.status == ExecutionStageStatus.COMPLETED
                    and not st.invalidated
                    and rev is not None
                    and not rev.stale
                )
                if rev_valid:
                    last_completed = stage_name
                    continue
                return last_completed, stage_name

            if stage_name == ExecutionStageName.REVIEW_CORRECTION:
                if st.status in {
                    ExecutionStageStatus.RUNNING,
                    ExecutionStageStatus.INTERRUPTED,
                    ExecutionStageStatus.FAILED,
                }:
                    return last_completed, ExecutionStageName.REVIEW_AGENT
                continue

            if stage_name == ExecutionStageName.HUMAN_APPROVAL:
                ha = run.human_approval
                ha_valid = (
                    st.status == ExecutionStageStatus.COMPLETED
                    and not st.invalidated
                    and ha is not None
                    and not ha.stale
                    and ha.decision == "approved"
                )
                if ha_valid:
                    last_completed = stage_name
                    continue
                return last_completed, stage_name

            if stage_name in {ExecutionStageName.DEV_VALIDATION, ExecutionStageName.SCORING_REPORTING}:
                if st.status == ExecutionStageStatus.COMPLETED and not st.invalidated:
                    last_completed = stage_name
                    continue
                return last_completed, stage_name

        return last_completed, None

    def _validate_persisted_plan_for_restart(
        self,
        old_run: ExecutionRunRecord,
        override_planning: PlanningResult | None = None,
    ) -> PlanningResult:
        """Verify that an approved implementation plan remains valid before Cancel & Start Fresh."""
        if override_planning is not None:
            if override_planning.approval is None or override_planning.approval.status != "approved":
                raise GovernanceViolationError(
                    "Implementation plan is not approved. Return to Stage 3 (Plan) to approve before starting a fresh execution."
                )
            return override_planning

        plan_app_st = self._stage(old_run, ExecutionStageName.PLAN_APPROVAL)
        if plan_app_st.status != ExecutionStageStatus.COMPLETED:
            raise GovernanceViolationError(
                "Persisted implementation plan approval is no longer valid. Return to Stage 3 (Plan) to re-approve."
            )
        recomputed = compute_plan_digest(
            old_run.requirement,
            old_run.approved_plan,
            old_run.task_breakdown,
        )
        if recomputed != old_run.plan_digest:
            raise GovernanceViolationError(
                "Persisted implementation plan digest mismatch. Return to Stage 3 (Plan) to re-approve before restarting."
            )
        req_secs = float(old_run.metrics.requirement_analysis_seconds or 0.0)
        plan_secs = float(old_run.metrics.plan_generation_seconds or 0.0)
        return PlanningResult(
            thread_id=old_run.thread_id,
            jira_ticket=old_run.jira_ticket,
            requirement=old_run.requirement,
            analysis=RequirementAnalysis(
                summary=old_run.requirement.description or old_run.requirement.title,
                functional_requirements=list(old_run.requirement.acceptance_criteria),
                non_functional_requirements=[],
                ambiguities=[],
                assumptions=[],
                clarification_questions=[],
            ),
            breakdown=old_run.task_breakdown or TaskBreakdown(tasks=[]),
            plan=old_run.approved_plan,
            execution_metrics=ExecutionMetrics(
                total_execution_seconds=round(req_secs + plan_secs, 3),
                requirement_analysis_seconds=req_secs,
                task_breakdown_seconds=0.0,
                implementation_planning_seconds=plan_secs,
            ),
            approval=ApprovalState(
                status="approved",
                reviewer=old_run.authorization.authorized_by or "operator",
                requested_at=plan_app_st.started_at,
                decided_at=plan_app_st.completed_at,
            ),
        )

    def get_recovery_summary(self, run_id: str) -> ExecutionRecoverySummary:
        """Return actual backend recovery diagnostics for an existing execution."""
        run = self.journal.get_run(run_id, include_events=False)
        if run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")
        last_done, first_inc = self._determine_resume_stage(run)
        test_st = self._stage(run, ExecutionStageName.TESTING_AGENT)
        val_st = self._stage(run, ExecutionStageName.VALIDATION_AGENT)
        persisted_skip_t = bool(run.skip_testing or run.skip_testing_and_validation)
        persisted_skip_v = bool(run.skip_validation or run.skip_testing_and_validation)
        eff_cfg = (
            f"Testing: {'Skipped (will enable on Resume)' if persisted_skip_t else 'Enabled'} | "
            f"Validation: {'Skipped' if persisted_skip_v else 'Enabled'}"
        )
        worker_active = self._is_worker_active(run_id)
        non_resumable = {
            ExecutionRunStatus.COMPLETED,
            ExecutionRunStatus.CANCELLED,
            ExecutionRunStatus.REJECTED,
        }
        can_resume = (run.status not in non_resumable) and not worker_active
        try:
            self._validate_persisted_plan_for_restart(run)
            plan_valid = True
        except GovernanceViolationError:
            plan_valid = False

        branch_status = self.journal.get_run_branch_ownership_status(run_id)
        summary = ExecutionRecoverySummary(
            run_id=run.run_id,
            jira_issue_key=run.jira_issue_key,
            feature_branch=(
                run.branch_workspace.feature_branch
                if run.branch_workspace
                else run.target_repo.branch_naming_template.format(
                    jira_issue_key=run.jira_issue_key,
                    jira_issue_key_lower=run.jira_issue_key.lower(),
                )
            ),
            target_repository=run.target_repo.local_path,
            current_status=run.status.value,
            last_completed_phase=last_done.value if last_done else None,
            first_incomplete_phase=first_inc.value if first_inc else None,
            testing_agent_status=test_st.status.value,
            validation_agent_status=val_st.status.value,
            persisted_skip_testing=persisted_skip_t,
            persisted_skip_validation=persisted_skip_v,
            effective_testing_configuration=eff_cfg,
            last_failure_reason=run.failure_reason,
            branch_ownership_status=branch_status,
            worker_active=worker_active,
            can_resume=can_resume,
            can_cancel_and_restart=plan_valid,
            plan_valid_for_restart=plan_valid,
            superseded_by_run_id=run.superseded_by_run_id,
            restarted_from_run_id=run.restarted_from_run_id,
        )
        log_event(
            logger,
            logging.DEBUG,
            f"Inspected existing execution '{run.run_id}' ({run.jira_issue_key}): "
            f"status={run.status.value}, testing={test_st.status.value}, branch_ownership={branch_status}.",
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="recovery",
            event_type="existing_execution_detected",
            extra_data={
                "last_completed_phase": summary.last_completed_phase,
                "first_incomplete_phase": summary.first_incomplete_phase,
                "branch_ownership_status": branch_status,
            },
        )
        return summary

    def cancel_execution(
        self,
        run_id: str,
        *,
        reason: str = "Execution cancelled by user.",
        operator: str = "operator",
        wait_timeout_seconds: float = 15.0,
    ) -> tuple[ExecutionRunRecord, list[dict[str, Any]]]:
        """Request cancellation, stop/reconcile active workers, persist CANCELLED, and release branch ownership."""
        run = self.journal.get_run(run_id, include_events=False)
        if run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")

        with log_context(
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=run.current_stage.value,
        ):
            log_event(
                logger,
                logging.INFO,
                f"Cancellation requested for '{run_id}' ({run.jira_issue_key}) by {operator}: {reason}",
                event_type="cancellation_requested",
                extra_data={"operator": operator, "reason": reason, "status": run.status.value},
            )
            self.journal.mark_cancel_requested(run_id)
            with self._lock:
                self._remediation_cancel.add(run_id)
                active_thread = self._active_threads.get(run_id)

            terminated_procs = terminate_execution_subprocesses(run_id)
            if terminated_procs > 0:
                log_event(
                    logger,
                    logging.WARNING,
                    f"Terminated {terminated_procs} active subprocess(es) for execution '{run_id}'.",
                    event_type="worker_terminated",
                    extra_data={"terminated_subprocesses": terminated_procs},
                )

            if (
                active_thread is not None
                and active_thread.is_alive()
                and active_thread is not threading.current_thread()
            ):
                active_thread.join(timeout=wait_timeout_seconds)
                if active_thread.is_alive():
                    err_msg = (
                        f"Cancellation of execution '{run_id}' did not terminate its active worker within "
                        f"{wait_timeout_seconds:.1f}s. Refusing to release branch ownership while worker is still active."
                    )
                    log_event(
                        logger,
                        logging.ERROR,
                        err_msg,
                        event_type="cancellation_failed",
                        extra_data={"wait_timeout_seconds": wait_timeout_seconds},
                    )
                    self.journal.append_event(run_id, run.current_stage.value, "error", err_msg)
                    raise GovernanceViolationError(err_msg)
                log_event(
                    logger,
                    logging.INFO,
                    f"Active worker thread for '{run_id}' terminated cleanly.",
                    event_type="worker_terminated",
                )

            cancelled_run, released = self.journal.finalize_cancelled_run(
                run_id,
                reason=reason,
                release_branch=True,
            )
            if cancelled_run is None:
                raise RuntimeError(f"Execution '{run_id}' disappeared during cancellation.")
            log_event(
                logger,
                logging.INFO,
                f"Execution '{run_id}' confirmed CANCELLED; preserved logs, events, and evidence.",
                event_type="cancellation_completed",
                extra_data={"released_branch_count": len(released)},
            )
            if released:
                log_event(
                    logger,
                    logging.INFO,
                    f"Released branch ownership for '{run_id}': "
                    f"{', '.join(b['branch_name'] for b in released)}.",
                    event_type="branch_ownership_released",
                    extra_data={"branches": released},
                )
            return cancelled_run, released

    def resume_execution(
        self,
        run_id: str,
        request: ExecutionResumeRequest | None = None,
    ) -> ExecutionRunRecord:
        """Resume an existing execution using the SAME run_id from its earliest incomplete mandatory phase."""
        req = request or ExecutionResumeRequest()
        with self._lock:
            if self._is_worker_active(run_id) or run_id in self._in_flight_ops:
                raise GovernanceViolationError(
                    f"Execution '{run_id}' is already actively running or resuming; duplicate Resume request rejected."
                )
            self._in_flight_ops.add(run_id)

        try:
            run = self.journal.get_run(run_id, include_events=False)
            if run is None:
                raise ValueError(f"Execution run '{run_id}' not found.")

            with log_context(
                service="orchestrator",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase="recovery",
            ):
                log_event(
                    logger,
                    logging.INFO,
                    f"Resume requested for '{run.run_id}' ({run.jira_issue_key}) by {req.operator}.",
                    event_type="resume_requested",
                    extra_data={
                        "operator": req.operator,
                        "requested_skip_testing": req.skip_testing,
                        "requested_skip_validation": req.skip_validation,
                    },
                )
                log_event(
                    logger,
                    logging.INFO,
                    f"Persisted configuration for '{run.run_id}': status={run.status.value}, "
                    f"skip_testing={run.skip_testing}, skip_validation={run.skip_validation}, "
                    f"skip_testing_and_validation={run.skip_testing_and_validation}.",
                    event_type="persisted_configuration",
                    extra_data={
                        "status": run.status.value,
                        "current_stage": run.current_stage.value,
                        "skip_testing": run.skip_testing,
                        "skip_validation": run.skip_validation,
                        "skip_testing_and_validation": run.skip_testing_and_validation,
                    },
                )

                if run.status in {
                    ExecutionRunStatus.COMPLETED,
                    ExecutionRunStatus.CANCELLED,
                    ExecutionRunStatus.REJECTED,
                }:
                    raise GovernanceViolationError(
                        f"Execution '{run.run_id}' has terminal status '{run.status.value}' and cannot be resumed. "
                        "Use 'Cancel & Start Fresh' or start a new execution."
                    )

                # Reconcile interrupted worker stages (e.g., backend restart / unexpected termination)
                if run.status in {
                    ExecutionRunStatus.RUNNING,
                    ExecutionRunStatus.QUEUED,
                    ExecutionRunStatus.RETRYING,
                }:
                    for st_rec in run.stages:
                        if st_rec.status in {ExecutionStageStatus.RUNNING, ExecutionStageStatus.RETRYING}:
                            st_rec.status = ExecutionStageStatus.INTERRUPTED
                            st_rec.error = "Interrupted by service restart or worker stop; reconciling on Resume."
                    run.recovery_notes.append(
                        f"Reconciled interrupted execution at '{run.current_stage.value}' prior to Resume."
                    )
                    run.status = ExecutionRunStatus.INTERRUPTED
                if run.ci_remediation.in_progress:
                    run.ci_remediation.in_progress = False
                    run.ci_remediation.status = "awaiting_user_action"
                    run.ci_remediation.updated_at = utc_now_iso()

                # Verify repository & branch ownership for this execution
                if run.branch_workspace is not None:
                    acquired, conflict = self.journal.acquire_branch_owner(
                        repo_path=run.branch_workspace.target_repo_path,
                        branch_name=run.branch_workspace.feature_branch,
                        run_id=run.run_id,
                        jira_issue_key=run.jira_issue_key,
                        base_commit_sha=run.branch_workspace.base_commit_sha,
                    )
                    if not acquired and conflict is not None:
                        msg = (
                            f"Branch '{conflict['branch_name']}' belongs to another active execution "
                            f"'{conflict['run_id']}'. Cannot resume '{run.run_id}' concurrently."
                        )
                        log_event(logger, logging.WARNING, msg, event_type="branch_ownership_conflict")
                        raise WorkspaceIsolationError(msg)

                # Preserve persisted testing_mode unless explicitly overridden on Resume
                if req.testing_mode is not None and req.testing_mode != run.testing_mode:
                    run.configuration_audit.append(
                        {
                            "timestamp": utc_now_iso(),
                            "operator": req.operator,
                            "action": "resume_update_testing_mode",
                            "previous": {"testing_mode": run.testing_mode},
                            "updated": {"testing_mode": req.testing_mode},
                            "reason": "Testing mode explicitly updated on Resume.",
                        }
                    )
                    run.testing_mode = req.testing_mode
                    run.test_selection_manifest = None

                # Audited configuration update when previously skipped Testing (or Validation) is now enabled
                persisted_skip_testing = bool(run.skip_testing or run.skip_testing_and_validation)
                persisted_skip_validation = bool(run.skip_validation or run.skip_testing_and_validation)
                new_skip_testing = bool(req.skip_testing)
                new_skip_validation = (
                    persisted_skip_validation if req.skip_validation is None else bool(req.skip_validation)
                )
                test_st = self._stage(run, ExecutionStageName.TESTING_AGENT)
                val_st = self._stage(run, ExecutionStageName.VALIDATION_AGENT)

                if (persisted_skip_testing or test_st.status == ExecutionStageStatus.SKIPPED) and not new_skip_testing:
                    audit_entry = {
                        "timestamp": utc_now_iso(),
                        "operator": req.operator,
                        "action": "resume_enable_testing",
                        "previous": {
                            "skip_testing": persisted_skip_testing,
                            "skip_validation": persisted_skip_validation,
                            "skip_testing_and_validation": run.skip_testing_and_validation,
                            "testing_stage_status": test_st.status.value,
                        },
                        "updated": {
                            "skip_testing": False,
                            "skip_validation": new_skip_validation,
                            "skip_testing_and_validation": False,
                            "testing_stage_status": ExecutionStageStatus.PENDING.value,
                        },
                        "reason": "Testing Agent enabled on Resume; resetting previously skipped Testing phase to PENDING.",
                    }
                    run.configuration_audit.append(audit_entry)
                    run.skip_testing = False
                    run.skip_validation = new_skip_validation
                    run.skip_testing_and_validation = False
                    run.execution_classification = (
                        "diagnostic_skipped_local_gates" if new_skip_validation else "standard_benchmark"
                    )
                    test_st.mandatory = True
                    test_st.status = ExecutionStageStatus.PENDING
                    test_st.invalidated = False
                    test_st.completed_at = None
                    test_st.error = None
                    test_st.summary = "Reset from SKIPPED to PENDING on Resume (Testing Agent enabled)."
                    run.testing_evidence = None
                    self.journal.append_event(
                        run.run_id,
                        ExecutionStageName.TESTING_AGENT.value,
                        "info",
                        "Testing Agent enabled on Resume; phase reset from SKIPPED to PENDING.",
                        audit_entry,
                    )
                    log_event(
                        logger,
                        logging.INFO,
                        f"Updated testing configuration on Resume for '{run.run_id}': "
                        f"skip_testing={persisted_skip_testing}->False, skip_validation={new_skip_validation}.",
                        event_type="testing_config_updated",
                        extra_data=audit_entry,
                    )
                    log_event(
                        logger,
                        logging.INFO,
                        f"Previously skipped Testing Agent reset to PENDING for '{run.run_id}'.",
                        event_type="skipped_testing_reset",
                    )
                    self._invalidate_downstream_after_stage(
                        run,
                        from_stage=ExecutionStageName.TESTING_AGENT,
                        reason="Previously skipped Testing Agent enabled on Resume; downstream evidence must be re-verified.",
                    )
                elif (
                    (persisted_skip_validation or val_st.status == ExecutionStageStatus.SKIPPED)
                    and req.skip_validation is False
                ):
                    audit_entry = {
                        "timestamp": utc_now_iso(),
                        "operator": req.operator,
                        "action": "resume_enable_validation",
                        "previous": {"skip_validation": persisted_skip_validation},
                        "updated": {"skip_validation": False},
                        "reason": "Validation Agent enabled on Resume.",
                    }
                    run.configuration_audit.append(audit_entry)
                    run.skip_validation = False
                    run.skip_testing_and_validation = False
                    run.execution_classification = (
                        "diagnostic_skipped_local_gates" if run.skip_testing else "standard_benchmark"
                    )
                    val_st.mandatory = True
                    val_st.status = ExecutionStageStatus.PENDING
                    val_st.invalidated = False
                    val_st.completed_at = None
                    val_st.error = None
                    val_st.summary = "Reset from SKIPPED to PENDING on Resume (Validation Agent enabled)."
                    run.validation_evidence = None
                    log_event(
                        logger,
                        logging.INFO,
                        f"Validation Agent enabled on Resume for '{run.run_id}'.",
                        event_type="testing_config_updated",
                        extra_data=audit_entry,
                    )
                    self._invalidate_downstream_after_stage(
                        run,
                        from_stage=ExecutionStageName.VALIDATION_AGENT,
                        reason="Previously skipped Validation Agent enabled on Resume; downstream evidence must be re-verified.",
                    )

                last_completed, selected_stage = self._determine_resume_stage(run)
                log_event(
                    logger,
                    logging.INFO,
                    f"Resume analysis for '{run.run_id}': last_completed="
                    f"'{last_completed.value if last_completed else 'none'}', "
                    f"selected_resume_phase='{selected_stage.value if selected_stage else 'none'}'.",
                    event_type="resume_stage_selected",
                    extra_data={
                        "last_completed_phase": last_completed.value if last_completed else None,
                        "selected_resume_phase": selected_stage.value if selected_stage else None,
                    },
                )
                if selected_stage is None:
                    return self.journal.get_run(run.run_id) or run

                # Bounded Fix & Retry allowance when user explicitly requests fixing after exhausted retries
                resume_from_existing_failure = False
                if selected_stage == ExecutionStageName.TESTING_AGENT:
                    if req.fix_and_retry or req.extra_correction_attempts > 0:
                        extra = max(int(req.extra_correction_attempts or 0), 1 if req.fix_and_retry else 0)
                        prev_max = run.max_correction_attempts
                        run.max_correction_attempts = min(
                            max(prev_max, len(run.correction_history) + extra),
                            10,
                        )
                        run.configuration_audit.append(
                            {
                                "timestamp": utc_now_iso(),
                                "operator": req.operator,
                                "action": "fix_and_retry_budget_extension",
                                "previous": {"max_correction_attempts": prev_max},
                                "updated": {"max_correction_attempts": run.max_correction_attempts},
                                "reason": "User clicked Fix & Retry to continue failure recovery on the same execution.",
                            }
                        )
                        if (
                            run.testing_evidence is not None
                            and run.testing_evidence.execution_status == "failed"
                            and (run.testing_evidence.failure_details or run.testing_evidence.structured_errors)
                        ):
                            resume_from_existing_failure = True
                    if (
                        not resume_from_existing_failure
                        and run.testing_evidence is not None
                        and not (
                            run.testing_evidence.execution_status == "passed"
                            and run.testing_evidence.evidence_verified
                        )
                    ):
                        run.testing_evidence = None

                run.cancel_requested = False
                run.failure_reason = None
                run.blocking_reasons = []
                run.completed_at = None
                run.status = ExecutionRunStatus.RUNNING
                run.current_stage = selected_stage
                self.journal.save_run(run)
                self.journal.append_event(
                    run.run_id,
                    selected_stage.value,
                    "info",
                    f"Resuming execution '{run.run_id}' from phase '{selected_stage.value}' "
                    f"(last completed: '{last_completed.value if last_completed else 'none'}', "
                    f"fix_and_retry={req.fix_and_retry}).",
                )

                if req.async_execution:
                    self._launch_background(
                        run.run_id,
                        lambda rid, stg=selected_stage, rfe=resume_from_existing_failure: self._execute_resume_from_stage(
                            rid,
                            stg,
                            resume_from_existing_failure=rfe,
                        ),
                    )
                    return self.journal.get_run(run.run_id) or run
        finally:
            with self._lock:
                self._in_flight_ops.discard(run_id)

        self._execute_resume_from_stage(
            run_id,
            selected_stage,
            resume_from_existing_failure=resume_from_existing_failure,
        )
        return self.journal.get_run(run_id) or run

    def _execute_resume_from_stage(
        self,
        run_id: str,
        selected_stage: ExecutionStageName,
        *,
        resume_from_existing_failure: bool = False,
    ) -> None:
        run = self.journal.get_run(run_id, include_events=False)
        if run is None:
            return
        with log_context(
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=selected_stage.value,
        ):
            try:
                if self._check_cancelled(run):
                    return

                if selected_stage == ExecutionStageName.BRANCH_CREATION:
                    self._execute_pipeline_from_branch_body(run)
                    return

                bw = run.branch_workspace
                if bw is None:
                    self._execute_pipeline_from_branch_body(run)
                    return

                # Verify isolated feature worktree exists (re-attach cleanly if cleaned up/restarted)
                self.git_service.ensure_feature_worktree_ready(bw)

                if selected_stage in {
                    ExecutionStageName.CODING_AGENT,
                    ExecutionStageName.TEST_CASE_AGENT,
                    ExecutionStageName.CODE_TEST_INTEGRATION,
                }:
                    repo_bundle = build_repository_context_bundle(
                        requirement=run.requirement,
                        target_repo_path=bw.target_repo_path,
                        refresh_github=False,
                    )
                    if (
                        selected_stage
                        in {
                            ExecutionStageName.CODING_AGENT,
                            ExecutionStageName.TEST_CASE_AGENT,
                        }
                        and not self._run_parallel_development(run, repo_bundle)
                    ):
                        return
                    if self._check_cancelled(run):
                        return
                    if not self._run_integration(run):
                        self._fail_run(
                            run,
                            run.integration_result.summary
                            if run.integration_result
                            else "Code and test integration failed on resume.",
                            blocked=bool(
                                run.integration_result
                                and run.integration_result.protected_file_violations
                            ),
                        )
                        return
                    self._invalidate_downstream_after_stage(
                        run,
                        from_stage=ExecutionStageName.CODE_TEST_INTEGRATION,
                        reason="Integrated code/test artifacts updated during Resume.",
                    )
                    if self._check_cancelled(run):
                        return
                    if not self._run_testing_validation_and_pre_pr_corrections(
                        run,
                        repo_bundle,
                        resume_from_existing_failure=resume_from_existing_failure,
                    ):
                        return
                    if self._check_cancelled(run):
                        return
                    self._run_git_commit(run, attempt=len(run.commits) + 1)
                    self._continue_from_publication(run.run_id)
                    return

                if selected_stage in {
                    ExecutionStageName.TESTING_AGENT,
                    ExecutionStageName.VALIDATION_AGENT,
                }:
                    # Verify integrated code & generated test artifacts are present in feature workspace
                    mod, cre, dele, diff, digest = self.git_service.collect_worktree_changes(
                        bw.feature_workspace_path,
                        bw.base_commit_sha,
                    )
                    integrated_files = sorted(set(mod + cre + dele))
                    if not integrated_files and run.integration_result is None:
                        raise WorkspaceIsolationError(
                            f"Cannot resume Testing Agent for '{run.run_id}': no integrated application or test files found in '{bw.feature_workspace_path}'."
                        )
                    if run.integration_result is not None and integrated_files:
                        old_digest = run.integration_result.artifact_digest
                        run.integration_result.integrated_files = integrated_files
                        run.integration_result.unified_diff = diff
                        run.integration_result.artifact_digest = digest
                        if old_digest and old_digest != digest:
                            self._invalidate_downstream_after_stage(
                                run,
                                from_stage=ExecutionStageName.CODE_TEST_INTEGRATION,
                                reason="Workspace artifact digest changed prior to resumed Testing.",
                            )

                    repo_bundle = build_repository_context_bundle(
                        requirement=run.requirement,
                        target_repo_path=bw.target_repo_path,
                        refresh_github=False,
                    )
                    if self._check_cancelled(run):
                        return
                    if not self._run_testing_validation_and_pre_pr_corrections(
                        run,
                        repo_bundle,
                        resume_from_existing_failure=resume_from_existing_failure,
                    ):
                        return
                    if self._check_cancelled(run):
                        return
                    self._run_git_commit(run, attempt=len(run.commits) + 1)
                    self._continue_from_publication(run.run_id)
                    return

                if selected_stage == ExecutionStageName.GIT_COMMIT:
                    self._run_git_commit(run, attempt=len(run.commits) + 1)
                    self._continue_from_publication(run.run_id)
                    return

                if selected_stage in {
                    ExecutionStageName.GIT_PUSH,
                    ExecutionStageName.PR_CREATION,
                    ExecutionStageName.CI_VERIFICATION,
                    ExecutionStageName.REVIEW_AGENT,
                    ExecutionStageName.HUMAN_APPROVAL,
                }:
                    self._continue_from_publication_from_stage(run, selected_stage)
                    return

                if selected_stage in {
                    ExecutionStageName.DEV_VALIDATION,
                    ExecutionStageName.SCORING_REPORTING,
                }:
                    self._execute_post_approval_body(run)
                    return

            except (GovernanceViolationError, WorkspaceIsolationError) as exc:
                logger.exception("Recovery failed with governance/isolation error for %s", run.run_id)
                self._fail_run(run, scrub_secrets(str(exc)), blocked=True)
            except Exception as exc:
                logger.exception("Unexpected recovery failure for %s", run.run_id)
                self._fail_run(run, f"{type(exc).__name__}: {scrub_secrets(str(exc))}", blocked=False)

    def _continue_from_publication_from_stage(
        self,
        run: ExecutionRunRecord,
        selected_stage: ExecutionStageName,
    ) -> None:
        """Resume publication/CI/Review/Human Gate from the earliest incomplete post-commit stage."""
        if selected_stage in {ExecutionStageName.GIT_PUSH, ExecutionStageName.PR_CREATION}:
            self._continue_from_publication_body(run, skip_remote_publication=False)
            return
        if selected_stage == ExecutionStageName.CI_VERIFICATION:
            if not self._run_ci_with_correction_loop(run):
                return
            if not self._run_review_and_correction_loop(run):
                return
            self._enter_human_approval_gate(run)
            return
        if selected_stage == ExecutionStageName.REVIEW_AGENT:
            if not self._run_review_and_correction_loop(run):
                return
            self._enter_human_approval_gate(run)
            return
        if selected_stage == ExecutionStageName.HUMAN_APPROVAL:
            self._enter_human_approval_gate(run)

    def cancel_and_start_fresh(
        self,
        run_id: str,
        request: ExecutionCancelAndRestartRequest | None = None,
    ) -> ExecutionCancelAndRestartResponse:
        """Atomically cancel an existing execution, release branch ownership, and start a fresh execution."""
        req = request or ExecutionCancelAndRestartRequest()
        old_run = self.journal.get_run(run_id, include_events=False)
        if old_run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")

        guard_keys = {f"run:{run_id}", f"jira:{old_run.jira_issue_key.upper()}"}
        with self._lock:
            if any(k in self._restart_in_flight for k in guard_keys):
                raise GovernanceViolationError(
                    f"A Cancel & Start Fresh operation is already in progress for '{run_id}' ({old_run.jira_issue_key})."
                )
            self._restart_in_flight.update(guard_keys)

        try:
            # 1. Validate approved plan BEFORE cancelling so an invalid plan safely returns to the approval gate
            validated_planning = self._validate_persisted_plan_for_restart(
                old_run,
                override_planning=req.planning_result,
            )

            # 2. Request confirmed cancellation, stop workers, persist CANCELLED, and release branch ownership
            cancelled_run, _released = self.cancel_execution(
                run_id,
                reason=req.reason,
                operator=req.operator,
                wait_timeout_seconds=req.wait_timeout_seconds,
            )

            # 3. Verify no other active execution owns the target branch / Jira key
            target_cfg = resolve_target_repo_config(req.target_repo or old_run.target_repo)
            resolved_repo = self.git_service.resolve_and_validate_target_repo(target_cfg)
            active_owner = self.journal.get_active_jira_branch_owner(
                repo_path=str(resolved_repo),
                jira_issue_key=old_run.jira_issue_key,
            )
            if active_owner is not None and active_owner.get("run_id") != run_id:
                raise WorkspaceIsolationError(
                    f"Branch '{active_owner['branch_name']}' is still owned by active execution "
                    f"'{active_owner['run_id']}'. Cannot start a fresh execution."
                )

            # 4. Safely detach old isolated worktrees (never deletes git branches, logs, or SQLite history)
            if old_run.branch_workspace is not None:
                self.git_service.cleanup_execution_worktrees(old_run.branch_workspace)

            # 5. Create & automatically start a clean fresh execution with Testing enabled by default
            eff_skip_testing = bool(req.skip_testing)
            eff_skip_validation = bool(req.skip_validation)
            fresh_start_req = ExecutionStartRequest(
                planning_result=validated_planning,
                plan_digest=compute_plan_digest(
                    validated_planning.requirement,
                    validated_planning.plan,
                    validated_planning.breakdown,
                ),
                jira_issue_key=old_run.jira_issue_key,
                jira_issue_url=old_run.jira_issue_url,
                jira_actual_status=old_run.jira_actual_status,
                target_repo=target_cfg,
                authorization=req.authorization or old_run.authorization,
                max_correction_attempts=(
                    req.max_correction_attempts
                    if req.max_correction_attempts is not None
                    else settings.max_correction_attempts
                ),
                idempotency_key=f"fresh-{uuid4().hex[:16]}",
                async_execution=req.async_execution,
                allow_local_offline_ci_fallback=old_run.allow_local_offline_ci_fallback,
                require_remote_ci=old_run.require_remote_ci,
                required_ci_checks=list(old_run.required_ci_checks),
                permitted_skipped_ci_checks=list(old_run.permitted_skipped_ci_checks),
                continue_on_test_validation_failure=False,
                skip_testing=eff_skip_testing,
                skip_validation=eff_skip_validation,
                skip_testing_and_validation=bool(eff_skip_testing and eff_skip_validation),
                testing_mode=req.testing_mode or old_run.testing_mode or settings.testing_mode,
                ci_remediation_mode=req.ci_remediation_mode or old_run.ci_remediation_mode,
                max_ci_remediation_attempts=(
                    req.max_ci_remediation_attempts
                    if req.max_ci_remediation_attempts is not None
                    else old_run.ci_remediation.max_attempts
                ),
            )
            new_run, _ = self.start_execution(fresh_start_req, restarted_from_run_id=old_run.run_id)

            # 6. Link audit history on cancelled run without mutating its preserved evidence
            cancelled_latest = self.journal.get_run(run_id, include_events=False) or cancelled_run
            cancelled_latest.superseded_by_run_id = new_run.run_id
            self.journal.save_run(cancelled_latest)
            self.journal.append_event(
                run_id,
                cancelled_latest.current_stage.value,
                "info",
                f"Cancelled run superseded by fresh execution '{new_run.run_id}'.",
                {"new_run_id": new_run.run_id},
            )
            log_event(
                logger,
                logging.INFO,
                f"Started fresh execution '{new_run.run_id}' for {new_run.jira_issue_key} "
                f"after confirmed cancellation of '{run_id}'.",
                service="orchestrator",
                jira_issue_key=new_run.jira_issue_key,
                execution_id=new_run.run_id,
                thread_id=new_run.thread_id,
                phase=ExecutionStageName.GO_INITIATION.value,
                event_type="new_execution_started",
                extra_data={
                    "previous_run_id": run_id,
                    "new_run_id": new_run.run_id,
                    "skip_testing": eff_skip_testing,
                    "skip_validation": eff_skip_validation,
                },
            )
            return ExecutionCancelAndRestartResponse(
                cancelled_run_id=run_id,
                cancelled_run=self.journal.get_run(run_id) or cancelled_latest,
                new_run_id=new_run.run_id,
                new_run=self.journal.get_run(new_run.run_id) or new_run,
                branch_released=True,
                message=(
                    f"Cancelled '{run_id}', released branch ownership, and started fresh execution "
                    f"'{new_run.run_id}' with Testing {'enabled' if not eff_skip_testing else 'skipped'}."
                ),
            )
        finally:
            with self._lock:
                self._restart_in_flight.difference_update(guard_keys)

    def run_full_regression(
        self,
        run_id: str,
        request: RunFullRegressionRequest | None = None,
    ) -> ExecutionRunRecord:
        """Optional on-demand FULL regression test execution using the existing Testing Agent & run state."""
        req = request or RunFullRegressionRequest()
        with self._lock:
            if self._is_worker_active(run_id) or run_id in self._in_flight_ops:
                raise GovernanceViolationError(
                    f"Execution '{run_id}' is currently active; wait for it to finish before running Full Regression."
                )
            self._in_flight_ops.add(run_id)

        try:
            run = self.journal.get_run(run_id, include_events=False)
            if run is None:
                raise ValueError(f"Execution run '{run_id}' not found.")
            if run.branch_workspace is None or run.integration_result is None:
                raise WorkspaceIsolationError(
                    f"Execution '{run_id}' does not have an integrated feature workspace for Full Regression."
                )
            self.git_service.ensure_feature_worktree_ready(run.branch_workspace)

            def _exec_full(rid: str) -> None:
                rec = self.journal.get_run(rid, include_events=False)
                if rec is None:
                    return
                with log_context(
                    service="orchestrator",
                    jira_issue_key=rec.jira_issue_key,
                    execution_id=rec.run_id,
                    thread_id=rec.thread_id,
                    phase="testing",
                ):
                    log_event(
                        logger,
                        logging.INFO,
                        f"On-demand FULL regression started for '{rec.run_id}' ({rec.jira_issue_key}) by {req.operator}.",
                        event_type="full_regression_started",
                        extra_data={"operator": req.operator},
                    )
                    passed, reasons, _ = self._run_testing_and_validation_once(
                        rec,
                        testing_mode_override="full",
                    )
                    if not passed:
                        self._invalidate_downstream_after_stage(
                            rec,
                            from_stage=ExecutionStageName.TESTING_AGENT,
                            reason="On-demand Full Regression uncovered test failures: " + "; ".join(reasons[:2]),
                        )
                    self.journal.save_run(rec)

            if req.async_execution:
                self._launch_background(run.run_id, _exec_full)
                return self.journal.get_run(run.run_id) or run
        finally:
            with self._lock:
                self._in_flight_ops.discard(run_id)

        _exec_full(run_id)
        return self.journal.get_run(run_id) or run

    def _fail_run(self, run: ExecutionRunRecord, reason: str, *, blocked: bool = False) -> None:
        run.status = ExecutionRunStatus.BLOCKED if blocked else ExecutionRunStatus.FAILED
        run.failure_reason = reason
        if blocked and reason not in run.blocking_reasons:
            run.blocking_reasons.append(reason)
        run.completed_at = utc_now_iso()
        for st in run.stages:
            if st.status == ExecutionStageStatus.RUNNING:
                st.status = ExecutionStageStatus.BLOCKED if blocked else ExecutionStageStatus.FAILED
                st.completed_at = utc_now_iso()
                st.error = reason
        self.journal.save_run(run)
        self.journal.append_event(run.run_id, run.current_stage.value, "error", reason)
        log_event(
            logger,
            logging.ERROR,
            reason,
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=run.current_stage.value,
            event_type="execution_blocked" if blocked else "execution_failed",
        )


_default_orchestrator: ExecutionOrchestrator | None = None


def get_execution_orchestrator() -> ExecutionOrchestrator:
    global _default_orchestrator
    if _default_orchestrator is None:
        _default_orchestrator = ExecutionOrchestrator()
    return _default_orchestrator
