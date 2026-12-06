from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from coding_agent.config import REPO_ROOT, settings
from coding_agent.core.ui_status import compute_workflow_progress
from coding_agent.schemas.execution import (
    ALL_EXECUTION_STAGES,
    CONDITIONAL_STAGES,
    STAGE_DISPLAY_LABELS,
    AgentWorkOutput,
    ExecutionEventRecord,
    ExecutionRunRecord,
    ExecutionRunStatus,
    ExecutionStageName,
    ExecutionStageStatus,
    StageExecutionRecord,
    utc_now_iso,
)


def default_stage_records() -> list[StageExecutionRecord]:
    return [
        StageExecutionRecord(
            stage=stage,
            label=STAGE_DISPLAY_LABELS[stage],
            mandatory=(stage not in CONDITIONAL_STAGES),
        )
        for stage in ALL_EXECUTION_STAGES
    ]


class ExecutionJournal:
    """Thread-safe SQLite execution journal for runs, stages, events, branch ownership, and recovery."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw = Path(db_path) if db_path is not None else Path(settings.execution_db_path)
        self.db_path = raw if raw.is_absolute() else (REPO_ROOT / raw)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS execution_runs (
                    run_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL,
                    plan_digest TEXT NOT NULL,
                    jira_issue_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current_stage TEXT NOT NULL,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    worker_pid INTEGER,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_runs_idempotency
                    ON execution_runs (idempotency_key);
                CREATE INDEX IF NOT EXISTS idx_runs_digest_jira
                    ON execution_runs (plan_digest, jira_issue_key);

                CREATE TABLE IF NOT EXISTS execution_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES execution_runs(run_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_events_run
                    ON execution_events (run_id, event_id);

                CREATE TABLE IF NOT EXISTS branch_ownership (
                    repo_path TEXT NOT NULL,
                    branch_name TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    jira_issue_key TEXT NOT NULL,
                    base_commit_sha TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (repo_path, branch_name)
                );

                CREATE TABLE IF NOT EXISTS child_outputs (
                    run_id TEXT NOT NULL,
                    child_name TEXT NOT NULL,
                    input_digest TEXT NOT NULL,
                    artifact_digest TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, child_name)
                );
                """
            )

    def create_run(self, record: ExecutionRunRecord) -> ExecutionRunRecord:
        if not record.stages:
            record.stages = default_stage_records()
        record.progress = compute_workflow_progress(record)
        now = utc_now_iso()
        record.created_at = record.created_at or now
        record.updated_at = now
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO execution_runs (
                    run_id, idempotency_key, plan_digest, jira_issue_key,
                    status, current_stage, cancel_requested, worker_pid,
                    payload_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.idempotency_key,
                    record.plan_digest,
                    record.jira_issue_key,
                    record.status.value,
                    record.current_stage.value,
                    1 if record.cancel_requested else 0,
                    os.getpid(),
                    record.model_dump_json(),
                    record.created_at,
                    record.updated_at,
                ),
            )
        return record

    def save_run(self, record: ExecutionRunRecord) -> ExecutionRunRecord:
        record.progress = compute_workflow_progress(record)
        record.updated_at = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE execution_runs
                SET status = ?, current_stage = ?, cancel_requested = ?,
                    worker_pid = ?, payload_json = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (
                    record.status.value,
                    record.current_stage.value,
                    1 if record.cancel_requested else 0,
                    os.getpid(),
                    record.model_dump_json(),
                    record.updated_at,
                    record.run_id,
                ),
            )
        return record

    def get_run(self, run_id: str, *, include_events: bool = True) -> ExecutionRunRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json, cancel_requested FROM execution_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            record = ExecutionRunRecord.model_validate_json(row["payload_json"])
            record.cancel_requested = bool(row["cancel_requested"])
            if include_events:
                record.events = self._fetch_events(conn, run_id)
            return record

    def list_runs(self, *, limit: int = 50) -> list[ExecutionRunRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json, cancel_requested
                FROM execution_runs
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            out: list[ExecutionRunRecord] = []
            for row in rows:
                rec = ExecutionRunRecord.model_validate_json(row["payload_json"])
                rec.cancel_requested = bool(row["cancel_requested"])
                out.append(rec)
            return out

    def list_runs_by_jira(self, jira_issue_key: str, *, limit: int = 25) -> list[ExecutionRunRecord]:
        clean_key = jira_issue_key.strip().upper()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json, cancel_requested
                FROM execution_runs
                WHERE UPPER(jira_issue_key) = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (clean_key, limit),
            ).fetchall()
            out: list[ExecutionRunRecord] = []
            for row in rows:
                rec = ExecutionRunRecord.model_validate_json(row["payload_json"])
                rec.cancel_requested = bool(row["cancel_requested"])
                out.append(rec)
            return out

    def find_active_by_idempotency(
        self,
        *,
        idempotency_key: str,
        plan_digest: str,
        jira_issue_key: str,
    ) -> ExecutionRunRecord | None:
        """Prevent duplicate GO executions for the same approved plan or idempotency key."""
        active_statuses = (
            ExecutionRunStatus.QUEUED.value,
            ExecutionRunStatus.RUNNING.value,
            ExecutionRunStatus.AWAITING_AUTHORIZATION.value,
            ExecutionRunStatus.AWAITING_HUMAN_APPROVAL.value,
        )
        placeholders = ",".join("?" for _ in active_statuses)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT run_id FROM execution_runs
                WHERE (idempotency_key = ? OR (plan_digest = ? AND jira_issue_key = ?))
                  AND status IN ({placeholders})
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (idempotency_key, plan_digest, jira_issue_key, *active_statuses),
            ).fetchone()
            if row is None:
                return None
            return self.get_run(row["run_id"])

    def request_cancel(self, run_id: str, *, reason: str = "Execution cancelled by user.") -> ExecutionRunRecord | None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE execution_runs SET cancel_requested = 1, updated_at = ? WHERE run_id = ?",
                (utc_now_iso(), run_id),
            )
        record = self.get_run(run_id)
        if record is not None:
            # Paused runs have no active worker loop to poll _check_cancelled; transition them immediately.
            if record.status in {
                ExecutionRunStatus.QUEUED,
                ExecutionRunStatus.AWAITING_AUTHORIZATION,
                ExecutionRunStatus.AWAITING_HUMAN_APPROVAL,
                ExecutionRunStatus.CHANGES_REQUESTED,
                ExecutionRunStatus.INTERRUPTED,
            }:
                record.cancel_requested = True
                record.status = ExecutionRunStatus.CANCELLED
                record.completed_at = utc_now_iso()
                record.failure_reason = reason
                for st in record.stages:
                    if st.status in {
                        ExecutionStageStatus.RUNNING,
                        ExecutionStageStatus.AWAITING_AUTHORIZATION,
                        ExecutionStageStatus.AWAITING_HUMAN_APPROVAL,
                    }:
                        st.status = ExecutionStageStatus.CANCELLED
                        st.completed_at = record.completed_at
                if record.ci_remediation.in_progress:
                    record.ci_remediation.in_progress = False
                    record.ci_remediation.status = "cancelled"
                    record.ci_remediation.status_message = reason
                    record.ci_remediation.updated_at = utc_now_iso()
                self.save_run(record)
            self.append_event(run_id, record.current_stage.value, "warning", reason)
        return record

    def is_cancelled(self, run_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT cancel_requested FROM execution_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return bool(row and row["cancel_requested"])

    def append_event(
        self,
        run_id: str,
        stage: str,
        level: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> ExecutionEventRecord:
        now = utc_now_iso()
        details_dict = details or {}
        with self._lock, self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM execution_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if exists is None:
                return ExecutionEventRecord(
                    event_id=None,
                    timestamp=now,
                    stage=stage,
                    level=level,  # type: ignore[arg-type]
                    message=message,
                    details=details_dict,
                )
            cur = conn.execute(
                """
                INSERT INTO execution_events (run_id, timestamp, stage, level, message, details_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, now, stage, level, message, json.dumps(details_dict, default=str)),
            )
            event_id = int(cur.lastrowid or 0)
        return ExecutionEventRecord(
            event_id=event_id,
            timestamp=now,
            stage=stage,
            level=level,  # type: ignore[arg-type]
            message=message,
            details=details_dict,
        )

    def get_events(self, run_id: str) -> list[ExecutionEventRecord]:
        with self._lock, self._connect() as conn:
            return self._fetch_events(conn, run_id)

    @staticmethod
    def _fetch_events(conn: sqlite3.Connection, run_id: str) -> list[ExecutionEventRecord]:
        rows = conn.execute(
            """
            SELECT event_id, timestamp, stage, level, message, details_json
            FROM execution_events
            WHERE run_id = ?
            ORDER BY event_id ASC
            """,
            (run_id,),
        ).fetchall()
        return [
            ExecutionEventRecord(
                event_id=int(r["event_id"]),
                timestamp=r["timestamp"],
                stage=r["stage"],
                level=r["level"],
                message=r["message"],
                details=json.loads(r["details_json"] or "{}"),
            )
            for r in rows
        ]

    # --- Branch ownership tracking (prevents overwriting unrelated branches) ---

    def register_branch_owner(
        self,
        *,
        repo_path: str,
        branch_name: str,
        run_id: str,
        jira_issue_key: str,
        base_commit_sha: str,
    ) -> None:
        normalized_repo = str(Path(repo_path).resolve())
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO branch_ownership (
                    repo_path, branch_name, run_id, jira_issue_key, base_commit_sha, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (normalized_repo, branch_name, run_id, jira_issue_key, base_commit_sha, utc_now_iso()),
            )

    def get_branch_owner(self, *, repo_path: str, branch_name: str) -> dict[str, str] | None:
        normalized_repo = str(Path(repo_path).resolve())
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT repo_path, branch_name, run_id, jira_issue_key, base_commit_sha, created_at
                FROM branch_ownership
                WHERE repo_path = ? AND branch_name = ?
                """,
                (normalized_repo, branch_name),
            ).fetchone()
            return dict(row) if row is not None else None

    # --- Parallel child output persistence & reuse during recovery ---

    def save_child_output(
        self,
        *,
        run_id: str,
        child_name: str,
        input_digest: str,
        output: AgentWorkOutput,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO child_outputs (
                    run_id, child_name, input_digest, artifact_digest, status, payload_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    child_name,
                    input_digest,
                    output.artifact_digest,
                    output.status,
                    output.model_dump_json(),
                    utc_now_iso(),
                ),
            )

    def get_reusable_child_output(
        self,
        *,
        run_id: str,
        child_name: str,
        expected_input_digest: str,
    ) -> AgentWorkOutput | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT input_digest, status, payload_json
                FROM child_outputs
                WHERE run_id = ? AND child_name = ?
                """,
                (run_id, child_name),
            ).fetchone()
            if row is None or row["status"] != "completed":
                return None
            if row["input_digest"] != expected_input_digest:
                return None
            output = AgentWorkOutput.model_validate_json(row["payload_json"])
            if not Path(output.workspace_path).exists():
                return None
            return output.model_copy(update={"reused_from_recovery": True})

    # --- Lifecycle recovery ---

    def recover_abandoned_runs(self) -> list[dict[str, Any]]:
        """Scan running/queued runs left behind after an unexpected restart and assess reconciliation."""
        current_pid = os.getpid()
        recovered: list[dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT run_id, status, current_stage, worker_pid, payload_json
                FROM execution_runs
                WHERE status IN (?, ?)
                """,
                (ExecutionRunStatus.RUNNING.value, ExecutionRunStatus.QUEUED.value),
            ).fetchall()

        for row in rows:
            pid = row["worker_pid"]
            if pid == current_pid:
                continue
            record = ExecutionRunRecord.model_validate_json(row["payload_json"])
            uncertain_external = record.current_stage in {
                ExecutionStageName.GIT_PUSH,
                ExecutionStageName.PR_CREATION,
            }
            note = (
                f"Recovered abandoned run from PID {pid} at stage '{record.current_stage.value}'. "
                + (
                    "External publication outcome is uncertain — remote reconciliation required before retry."
                    if uncertain_external
                    else "Safe to resume while reusing valid persisted parallel child outputs."
                )
            )
            record.recovery_notes.append(note)
            record.status = (
                ExecutionRunStatus.BLOCKED if uncertain_external else ExecutionRunStatus.FAILED
            )
            record.failure_reason = note
            for st_rec in record.stages:
                if st_rec.status == ExecutionStageStatus.RUNNING:
                    st_rec.status = (
                        ExecutionStageStatus.BLOCKED
                        if uncertain_external
                        else ExecutionStageStatus.FAILED
                    )
                    st_rec.error = note
            if record.ci_remediation.in_progress:
                record.ci_remediation.in_progress = False
                record.ci_remediation.status = "awaiting_user_action"
                record.ci_remediation.status_message = (
                    "Previous CI remediation was interrupted by a restart and reconciled. "
                    "Review persisted state and re-trigger if needed."
                )
                record.ci_remediation.updated_at = utc_now_iso()
            self.save_run(record)
            self.append_event(record.run_id, record.current_stage.value, "warning", note)
            recovered.append(
                {
                    "run_id": record.run_id,
                    "jira_issue_key": record.jira_issue_key,
                    "stage": record.current_stage.value,
                    "uncertain_external_operation": uncertain_external,
                    "note": note,
                }
            )
        return recovered


_default_journal: ExecutionJournal | None = None


def get_execution_journal() -> ExecutionJournal:
    global _default_journal
    if _default_journal is None:
        _default_journal = ExecutionJournal()
    return _default_journal
