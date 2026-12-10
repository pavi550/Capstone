"""Read-only, path-safe centralized log access endpoints for Streamlit & CLI clients."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse

from coding_agent.core.logging_config import (
    list_log_sources,
    query_log_entries,
    redact_secrets,
)

router = APIRouter(prefix="/logs", tags=["Centralized Logs"])


def _check_audit_access(source: str, x_operator_role: str | None) -> None:
    if source.strip().lower() == "audit" and (x_operator_role or "").strip().lower() not in {
        "operator",
        "reviewer",
        "admin",
    }:
        raise HTTPException(
            status_code=403,
            detail=(
                "Audit log access requires an authorized operator role header "
                "(X-Operator-Role: operator|reviewer|admin)."
            ),
        )


@router.get("/sources")
def get_log_sources() -> dict[str, Any]:
    """List available logical log streams, service logs, and Jira execution log directories."""
    return list_log_sources()


@router.get("/entries")
def get_log_entries(
    source: str = Query(default="application", description="Logical stream name (e.g. application, backend, errors, audit, jira, github, llm, ci)"),
    jira_key: str | None = Query(default=None),
    run_id: str | None = Query(default=None),
    phase: str | None = Query(default=None),
    agent: str | None = Query(default=None),
    service: str | None = Query(default=None),
    level: str | None = Query(default=None),
    search: str | None = Query(default=None),
    since: str | None = Query(default=None),
    until: str | None = Query(default=None),
    lines: int = Query(default=200, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    x_operator_role: str | None = Header(default=None),
) -> dict[str, Any]:
    """Return bounded, filtered, secret-redacted log entries."""
    _check_audit_access(source, x_operator_role)
    try:
        return query_log_entries(
            source=source,
            jira_key=jira_key,
            execution_id=run_id,
            phase=phase,
            agent=agent,
            service=service,
            level=level,
            search=search,
            since=since,
            until=until,
            lines=lines,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/executions/{jira_key}/{run_id}")
def get_execution_logs(
    jira_key: str,
    run_id: str,
    phase: str | None = Query(default=None),
    level: str | None = Query(default=None),
    search: str | None = Query(default=None),
    lines: int = Query(default=300, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Retrieve bounded, filtered logs strictly for a single Jira execution directory."""
    try:
        return query_log_entries(
            source="execution",
            jira_key=jira_key,
            execution_id=run_id,
            phase=phase,
            level=level,
            search=search,
            lines=lines,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/download", response_class=PlainTextResponse)
def download_sanitized_logs(
    source: str = Query(default="application"),
    jira_key: str | None = Query(default=None),
    run_id: str | None = Query(default=None),
    phase: str | None = Query(default=None),
    level: str | None = Query(default=None),
    search: str | None = Query(default=None),
    lines: int = Query(default=500, ge=1, le=2000),
    format_type: str = Query(default="text", pattern="^(text|jsonl)$"),
    x_operator_role: str | None = Header(default=None),
) -> PlainTextResponse:
    """Download bounded, secret-redacted log records safely inside the authorized log root."""
    _check_audit_access(source, x_operator_role)
    try:
        data = query_log_entries(
            source=source,
            jira_key=jira_key,
            execution_id=run_id,
            phase=phase,
            level=level,
            search=search,
            lines=lines,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    entries = data["entries"]
    if format_type == "jsonl":
        body = "\n".join(json.dumps(e, ensure_ascii=False) for e in entries)
    else:
        body = "\n".join(
            f"{e.get('timestamp', '')} | {e.get('level', 'INFO'):<8} | {e.get('logger', '')} | {e.get('message', '')}"
            for e in entries
        )
    safe_body = redact_secrets(body)
    return PlainTextResponse(content=safe_body)
