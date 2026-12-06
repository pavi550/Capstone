"""Centralized logging, secret redaction, execution context propagation, and bounded log reading.

Lightweight Python stdlib implementation (zero external logging infrastructure):
- Standardized UTC text (.log) and structured JSON lines (.jsonl) records.
- ContextVar propagation across FastAPI requests, orchestrator phases, parallel worker threads,
  subprocesses, MCP calls, CI verification, and human approval audit trails.
- Per-Jira execution log routing under ``logs/executions/{jira_key}/{execution_id}/``.
- Centralized secret redaction across messages, structured fields, stack traces, and subprocess output.
- Process-safe, idempotent rotating file handlers with safe Windows rollover fallback.
- Bounded tail reading and path-traversal protection for CLI and Streamlit log viewers.
"""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import json
import logging
import logging.handlers
import os
import re
import threading
import traceback
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from coding_agent.config import REPO_ROOT, settings

# ---------------------------------------------------------------------------
# Constants & Safe Path Sanitization
# ---------------------------------------------------------------------------

VALID_LOG_LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

LOGICAL_STREAMS: dict[str, str] = {
    "application": "application.log",
    "backend": "backend.log",
    "frontend": "frontend.log",
    "orchestrator": "orchestrator.log",
    "errors": "errors.log",
    "audit": "audit.log",
    "jira": "services/jira.log",
    "github": "services/github.log",
    "confluence": "services/confluence.log",
    "mcp": "services/mcp.log",
    "llm": "services/llm.log",
    "ci": "services/ci.log",
}

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_STRICT_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def sanitize_log_segment(value: str | None, *, fallback: str = "UNKNOWN") -> str:
    """Convert any identifier (Jira key, run_id, phase) into a safe single path segment."""
    raw = str(value or "").strip()
    if not raw or ".." in raw or "/" in raw or "\\" in raw:
        cleaned = _SAFE_SEGMENT_RE.sub("_", raw.replace("..", "_")).strip("._-")
    else:
        cleaned = _SAFE_SEGMENT_RE.sub("_", raw).strip("._-")
    if not cleaned:
        return fallback
    return cleaned[:120]


def validate_strict_segment(value: str, *, field_name: str = "identifier") -> str:
    """Strictly validate a user-supplied path segment, rejecting traversal or special paths."""
    raw = str(value or "").strip()
    if not raw or ".." in raw or "/" in raw or "\\" in raw or not _STRICT_SEGMENT_RE.match(raw):
        raise ValueError(f"Invalid {field_name}: '{raw}'. Only alphanumeric, '.', '_', and '-' are allowed.")
    return raw


def resolve_log_root(log_dir: str | Path | None = None) -> Path:
    raw = log_dir if log_dir is not None else settings.log_dir
    p = Path(raw)
    if not p.is_absolute():
        p = REPO_ROOT / p
    return p.resolve()


def resolve_safe_log_path(log_root: Path, relative_path: str) -> Path:
    """Resolve a path strictly inside ``log_root``; raise ValueError on any traversal attempt."""
    if not relative_path or "\x00" in relative_path:
        raise ValueError("Empty or invalid log path.")
    rel = Path(relative_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Path traversal or absolute path rejected: '{relative_path}'")
    candidate = (log_root / rel).resolve()
    root_resolved = log_root.resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"Log path escapes authorized log directory: '{relative_path}'") from exc
    return candidate


def ensure_log_directories(log_dir: str | Path | None = None) -> Path:
    """Create the centralized ``logs/``, ``logs/services/``, and ``logs/executions/`` layout."""
    root = resolve_log_root(log_dir)
    (root / "services").mkdir(parents=True, exist_ok=True)
    (root / "executions").mkdir(parents=True, exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# Centralized Secret Redaction (Section 13)
# ---------------------------------------------------------------------------

_SECRET_REGEXES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Provider / VCS / Atlassian tokens
    (re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bATATT[A-Za-z0-9_-]{20,}\b"), "[REDACTED_JIRA_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"), "[REDACTED_GROQ_KEY]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_ANTHROPIC_KEY]"),
    # Authorization / Cookie headers
    (re.compile(r"(?i)(Authorization\s*[:=]\s*(?:Bearer|Basic|Token)\s+)[^\s,;\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(Cookie\s*[:=]\s*)[^\r\n]+"), r"\1[REDACTED_COOKIE]"),
    # Connection strings with credentials (e.g., postgresql://user:pass@host)
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/@]+:)([^@\s/]+)(@)"), r"\1[REDACTED]\3"),
    # Key=value secrets in env/config/JSON/URLs
    (
        re.compile(
            r"(?i)(\b(?:api[_-]?key|password|passwd|pwd|secret|access[_-]?token|refresh[_-]?token|"
            r"auth[_-]?token|jira[_-]?api[_-]?token|github[_-]?token|signing[_-]?secret|"
            r"client[_-]?secret|mcp[_-]?token)\s*[:=]\s*['\"]?)([^'\"\s,&;}{]+)"
        ),
        r"\1[REDACTED]",
    ),
)

_SENSITIVE_FIELD_NAMES = frozenset(
    {
        "api_key",
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "cookie",
        "set-cookie",
        "github_token",
        "jira_api_token",
        "openai_api_key",
        "google_api_key",
        "groq_api_key",
        "llm_api_key",
        "signing_secret",
    }
)


def _active_configured_secrets() -> tuple[str, ...]:
    """Collect non-empty runtime secret values from settings so they can never leak verbatim."""
    candidates = (
        getattr(settings, "openai_api_key", ""),
        getattr(settings, "google_api_key", ""),
        getattr(settings, "groq_api_key", ""),
        getattr(settings, "llm_api_key", ""),
        getattr(settings, "llm_openai_compatible_api_key", ""),
        getattr(settings, "jira_api_token", ""),
        getattr(settings, "github_token", ""),
        os.getenv("ANTHROPIC_API_KEY", ""),
        os.getenv("APPROVAL_SIGNING_SECRET", ""),
    )
    return tuple(val for val in candidates if isinstance(val, str) and len(val) >= 8)


def redact_secrets(text: str) -> str:
    """Redact credentials, tokens, headers, connection strings, and configured secrets."""
    if not text:
        return text
    out = text
    for literal in _active_configured_secrets():
        if literal in out:
            out = out.replace(literal, "[REDACTED_SECRET]")
    for pattern, repl in _SECRET_REGEXES:
        out = pattern.sub(repl, out)
    return out


def redact_value(value: Any) -> Any:
    """Recursively redact secrets from structured dicts, lists, and strings."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_lower = str(k).strip().lower()
            if key_lower in _SENSITIVE_FIELD_NAMES or any(
                tok in key_lower for tok in ("password", "secret", "api_key", "token", "authorization", "cookie")
            ):
                sanitized[str(k)] = "[REDACTED]" if v else v
            else:
                sanitized[str(k)] = redact_value(v)
        return sanitized
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    return value


# ---------------------------------------------------------------------------
# Execution Context Propagation (ContextVars + Thread Helper)
# ---------------------------------------------------------------------------

_LOG_CTX_VAR: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "capstone_log_context",
    default=None,
)


def get_log_context() -> dict[str, Any]:
    return dict(_LOG_CTX_VAR.get() or {})


@contextlib.contextmanager
def log_context(**kwargs: Any) -> Iterator[dict[str, Any]]:
    """Temporarily bind execution/request metadata into the current async/thread context."""
    current = dict(_LOG_CTX_VAR.get() or {})
    for k, v in kwargs.items():
        if v is not None:
            current[k] = v
    token = _LOG_CTX_VAR.set(current)
    try:
        yield current
    finally:
        _LOG_CTX_VAR.reset(token)


def bind_context_for_worker(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a callable for ThreadPoolExecutor so the caller's ContextVar state propagates cleanly."""
    captured = contextvars.copy_context()

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        return captured.run(fn, *args, **kwargs)

    return _wrapped


# ---------------------------------------------------------------------------
# Formatters & Process-Safe Rotating Handlers
# ---------------------------------------------------------------------------


def _build_structured_record(record: logging.LogRecord, service_default: str) -> dict[str, Any]:
    ctx = get_log_context()
    extra_fields = getattr(record, "log_fields", None)
    if not isinstance(extra_fields, dict):
        extra_fields = {}

    def _pick(name: str, default: Any = None) -> Any:
        if name in extra_fields and extra_fields[name] is not None:
            return extra_fields[name]
        if hasattr(record, name) and getattr(record, name) is not None:
            return getattr(record, name)
        if name in ctx and ctx[name] is not None:
            return ctx[name]
        return default

    ts = datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds")
    message = redact_secrets(record.getMessage())

    exc_type: str | None = None
    stack_trace: str | None = None
    if record.exc_info and record.exc_info[0] is not None:
        exc_type = record.exc_info[0].__name__
        stack_trace = redact_secrets("".join(traceback.format_exception(*record.exc_info)).rstrip())
    elif record.stack_info:
        stack_trace = redact_secrets(str(record.stack_info))

    payload: dict[str, Any] = {
        "timestamp": ts,
        "level": record.levelname,
        "service": _pick("service", service_default),
        "component": _pick("component", record.name.split(".")[-1]),
        "logger": record.name,
        "event": _pick("event", None),
        "jira_issue_key": _pick("jira_issue_key", None),
        "execution_id": _pick("execution_id", None),
        "thread_id": _pick("thread_id", None),
        "phase": _pick("phase", None),
        "agent": _pick("agent", None),
        "attempt": _pick("attempt", None),
        "pid": record.process,
        "os_thread": record.threadName,
        "correlation_id": _pick("correlation_id", None),
        "duration_seconds": _pick("duration_seconds", None),
        "message": message,
        "exception_type": exc_type,
        "stack_trace": stack_trace,
    }
    details = extra_fields.get("details")
    if isinstance(details, dict) and details:
        payload["details"] = redact_value(details)
    return redact_value(payload)


class RedactingTextFormatter(logging.Formatter):
    """Readable UTC text formatter with secret redaction and execution context tags."""

    def __init__(self, service_name: str = "application") -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        rec = _build_structured_record(record, self.service_name)
        tags: list[str] = [f"svc={rec['service']}"]
        if rec["jira_issue_key"]:
            tags.append(f"jira={rec['jira_issue_key']}")
        if rec["execution_id"]:
            tags.append(f"run={rec['execution_id']}")
        if rec["phase"]:
            tags.append(f"phase={rec['phase']}")
        if rec["agent"]:
            tags.append(f"agent={rec['agent']}")
        if rec["attempt"] is not None:
            tags.append(f"attempt={rec['attempt']}")
        if rec["duration_seconds"] is not None:
            tags.append(f"dur={rec['duration_seconds']}s")
        if rec["correlation_id"]:
            tags.append(f"corr={rec['correlation_id']}")
        tag_str = " ".join(tags)
        base = (
            f"{rec['timestamp']} | {rec['level']:<8} | {rec['logger']} | "
            f"[{tag_str}] | {rec['message']}"
        )
        if rec["stack_trace"]:
            return f"{base}\n{rec['stack_trace']}"
        return base


class RedactingJsonFormatter(logging.Formatter):
    """Structured JSON lines formatter (UTC, secret-redacted, observability-ready)."""

    def __init__(self, service_name: str = "application") -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        rec = _build_structured_record(record, self.service_name)
        return json.dumps(rec, ensure_ascii=False, separators=(",", ":"))


class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler resilient to concurrent Windows file-lock rollovers."""

    def __init__(
        self,
        filename: str | Path,
        *,
        max_bytes: int,
        backup_count: int,
    ) -> None:
        path = Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        super().__init__(
            str(path),
            mode="a",
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            delay=True,
        )

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except PermissionError:
            # Another process on Windows briefly holds the file handle; keep appending safely
            if self.stream is None:
                self.stream = self._open()


class ExecutionRoutingHandler(logging.Handler):
    """Routes records with (jira_issue_key, execution_id) into isolated per-Jira log files."""

    def __init__(
        self,
        *,
        log_root: Path,
        service_name: str,
        max_bytes: int,
        backup_count: int,
        json_enabled: bool,
    ) -> None:
        super().__init__(level=logging.DEBUG)
        self.log_root = log_root
        self.service_name = service_name
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.json_enabled = json_enabled
        self._lock = threading.RLock()
        self._handlers: dict[str, SafeRotatingFileHandler] = {}
        self._text_fmt = RedactingTextFormatter(service_name)
        self._json_fmt = RedactingJsonFormatter(service_name)

    def _get_file_handler(self, path: Path, *, is_json: bool) -> SafeRotatingFileHandler:
        key = str(path)
        handler = self._handlers.get(key)
        if handler is None:
            handler = SafeRotatingFileHandler(
                path,
                max_bytes=self.max_bytes,
                backup_count=self.backup_count,
            )
            handler.setFormatter(self._json_fmt if is_json else self._text_fmt)
            self._handlers[key] = handler
        return handler

    def emit(self, record: logging.LogRecord) -> None:
        ctx = get_log_context()
        extra = getattr(record, "log_fields", None) or {}
        jira_raw = extra.get("jira_issue_key") or ctx.get("jira_issue_key")
        run_raw = extra.get("execution_id") or ctx.get("execution_id")
        if not run_raw:
            return

        jira_seg = sanitize_log_segment(jira_raw, fallback="MANUAL")
        run_seg = sanitize_log_segment(run_raw, fallback="unknown_run")
        phase_raw = extra.get("phase") or ctx.get("phase")
        exec_dir = self.log_root / "executions" / jira_seg / run_seg

        with self._lock, contextlib.suppress(Exception):
            # Logging failures must NEVER crash or alter test/execution outcomes
            self._get_file_handler(exec_dir / "execution.log", is_json=False).emit(record)
            if self.json_enabled:
                self._get_file_handler(exec_dir / "execution.jsonl", is_json=True).emit(record)
            if phase_raw:
                phase_seg = sanitize_log_segment(str(phase_raw), fallback="phase")
                self._get_file_handler(exec_dir / f"{phase_seg}.log", is_json=False).emit(record)

    def flush(self) -> None:
        with self._lock:
            for h in self._handlers.values():
                with contextlib.suppress(Exception):
                    h.flush()

    def close(self) -> None:
        with self._lock:
            for h in list(self._handlers.values()):
                with contextlib.suppress(Exception):
                    h.flush()
                    h.close()
            self._handlers.clear()
        super().close()


# ---------------------------------------------------------------------------
# Centralized Logger Configuration & Lifecycle
# ---------------------------------------------------------------------------

_CONFIG_LOCK = threading.RLock()
_CONFIGURED_STATE: dict[str, Any] = {
    "configured": False,
    "service_name": None,
    "log_root": None,
    "handlers": [],
}


def parse_log_level(level: str | int | None, default: int = logging.INFO) -> int:
    if isinstance(level, int):
        return level
    if isinstance(level, str):
        return VALID_LOG_LEVELS.get(level.strip().upper(), default)
    return default


def _parse_service_levels(raw: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for pair in (raw or "").split(","):
        if "=" in pair:
            svc, lvl = pair.split("=", 1)
            svc_key = svc.strip().lower()
            if svc_key:
                out[svc_key] = parse_log_level(lvl.strip())
    return out


def _attach_stream_handlers(
    logger: logging.Logger,
    *,
    log_path: Path,
    service_name: str,
    level: int,
    max_bytes: int,
    backup_count: int,
    json_enabled: bool,
    managed_list: list[logging.Handler],
) -> None:
    text_h = SafeRotatingFileHandler(log_path, max_bytes=max_bytes, backup_count=backup_count)
    text_h.setLevel(level)
    text_h.setFormatter(RedactingTextFormatter(service_name))
    text_h._capstone_managed = True  # type: ignore[attr-defined]
    logger.addHandler(text_h)
    managed_list.append(text_h)

    if json_enabled:
        json_path = log_path.with_suffix(".jsonl")
        json_h = SafeRotatingFileHandler(json_path, max_bytes=max_bytes, backup_count=backup_count)
        json_h.setLevel(level)
        json_h.setFormatter(RedactingJsonFormatter(service_name))
        json_h._capstone_managed = True  # type: ignore[attr-defined]
        logger.addHandler(json_h)
        managed_list.append(json_h)


def _clear_managed_handlers() -> None:
    for name in ("coding_agent", "coding_agent.orchestrator", "coding_agent.audit", *[f"coding_agent.service.{s}" for s in ("jira", "github", "confluence", "mcp", "llm", "ci")]):
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            if getattr(h, "_capstone_managed", False):
                lg.removeHandler(h)
                with contextlib.suppress(Exception):
                    h.flush()
                    h.close()
    _CONFIGURED_STATE["handlers"] = []


def configure_logging(
    *,
    service_name: str = "backend",
    log_dir: str | Path | None = None,
    level: str | int | None = None,
    console_enabled: bool | None = None,
    file_enabled: bool | None = None,
    json_enabled: bool | None = None,
    max_bytes: int | None = None,
    backup_count: int | None = None,
    force: bool = False,
) -> Path:
    """Idempotently configure centralized logging for ``coding_agent``.

    Safe to invoke on every Streamlit rerun or FastAPI worker start without creating duplicate handlers.
    """
    with _CONFIG_LOCK:
        root_dir = ensure_log_directories(log_dir)
        eff_level = parse_log_level(level if level is not None else os.getenv("LOG_LEVEL") or settings.log_level)

        if (
            not force
            and _CONFIGURED_STATE["configured"]
            and _CONFIGURED_STATE["service_name"] == service_name
            and _CONFIGURED_STATE["log_root"] == root_dir
        ):
            # Allow dynamic level changes without re-attaching handlers
            logging.getLogger("coding_agent").setLevel(eff_level)
            return root_dir

        _clear_managed_handlers()

        eff_console = settings.log_console_enabled if console_enabled is None else console_enabled
        eff_file = settings.log_file_enabled if file_enabled is None else file_enabled
        eff_json = settings.log_json_enabled if json_enabled is None else json_enabled
        eff_max_bytes = settings.log_max_bytes if max_bytes is None else max_bytes
        eff_backups = settings.log_backup_count if backup_count is None else backup_count
        svc_levels = _parse_service_levels(settings.log_service_levels)

        managed: list[logging.Handler] = []
        base_logger = logging.getLogger("coding_agent")
        base_logger.setLevel(eff_level)
        base_logger.propagate = False

        if eff_console:
            ch = logging.StreamHandler()
            ch.setLevel(eff_level)
            ch.setFormatter(RedactingTextFormatter(service_name))
            ch._capstone_managed = True  # type: ignore[attr-defined]
            base_logger.addHandler(ch)
            managed.append(ch)

        if eff_file:
            # 1. Centralized application log (all events >= configured threshold)
            _attach_stream_handlers(
                base_logger,
                log_path=root_dir / "application.log",
                service_name=service_name,
                level=eff_level,
                max_bytes=eff_max_bytes,
                backup_count=eff_backups,
                json_enabled=eff_json,
                managed_list=managed,
            )

            # 2. Process-specific primary stream (backend.log or frontend.log)
            if service_name in {"backend", "frontend"}:
                _attach_stream_handlers(
                    base_logger,
                    log_path=root_dir / f"{service_name}.log",
                    service_name=service_name,
                    level=eff_level,
                    max_bytes=eff_max_bytes,
                    backup_count=eff_backups,
                    json_enabled=eff_json,
                    managed_list=managed,
                )

            # 3. Centralized errors log (ERROR & CRITICAL only)
            _attach_stream_handlers(
                base_logger,
                log_path=root_dir / "errors.log",
                service_name=service_name,
                level=logging.ERROR,
                max_bytes=eff_max_bytes,
                backup_count=eff_backups,
                json_enabled=eff_json,
                managed_list=managed,
            )

            # 4. Per-Jira execution router (isolated directories per jira_key + execution_id)
            exec_router = ExecutionRoutingHandler(
                log_root=root_dir,
                service_name=service_name,
                max_bytes=eff_max_bytes,
                backup_count=eff_backups,
                json_enabled=eff_json,
            )
            exec_router._capstone_managed = True  # type: ignore[attr-defined]
            base_logger.addHandler(exec_router)
            managed.append(exec_router)

            # 5. Orchestrator stream
            orch_logger = logging.getLogger("coding_agent.orchestrator")
            orch_logger.setLevel(svc_levels.get("orchestrator", eff_level))
            _attach_stream_handlers(
                orch_logger,
                log_path=root_dir / "orchestrator.log",
                service_name=service_name,
                level=svc_levels.get("orchestrator", eff_level),
                max_bytes=eff_max_bytes,
                backup_count=eff_backups,
                json_enabled=eff_json,
                managed_list=managed,
            )

            # 6. Audit stream (separate retention from operational logs)
            audit_logger = logging.getLogger("coding_agent.audit")
            audit_logger.setLevel(logging.INFO)
            _attach_stream_handlers(
                audit_logger,
                log_path=root_dir / "audit.log",
                service_name=service_name,
                level=logging.INFO,
                max_bytes=eff_max_bytes,
                backup_count=max(eff_backups, 10),
                json_enabled=eff_json,
                managed_list=managed,
            )

            # 7. Dedicated service logs (jira, github, confluence, mcp, llm, ci)
            for svc_key in ("jira", "github", "confluence", "mcp", "llm", "ci"):
                s_logger = logging.getLogger(f"coding_agent.service.{svc_key}")
                s_lvl = svc_levels.get(svc_key, eff_level)
                s_logger.setLevel(s_lvl)
                _attach_stream_handlers(
                    s_logger,
                    log_path=root_dir / "services" / f"{svc_key}.log",
                    service_name=svc_key,
                    level=s_lvl,
                    max_bytes=eff_max_bytes,
                    backup_count=eff_backups,
                    json_enabled=eff_json,
                    managed_list=managed,
                )

        _CONFIGURED_STATE.update(
            {
                "configured": True,
                "service_name": service_name,
                "log_root": root_dir,
                "handlers": managed,
            }
        )
        return root_dir


def get_logger(name: str) -> logging.Logger:
    """Return a logger namespaced cleanly under ``coding_agent``."""
    if not name.startswith("coding_agent"):
        name = f"coding_agent.{name}"
    return logging.getLogger(name)


def log_event(
    logger: logging.Logger,
    level: int,
    message: str,
    *,
    event: str | None = None,
    event_type: str | None = None,
    details: dict[str, Any] | None = None,
    extra_data: dict[str, Any] | None = None,
    exc_info: Any = None,
    **fields: Any,
) -> None:
    """Emit a structured, secret-redacted log record with explicit context fields."""
    payload = {k: v for k, v in fields.items() if v is not None}
    ev = event or event_type
    if ev:
        payload["event"] = ev
    merged_details: dict[str, Any] = {}
    if details:
        merged_details.update(details)
    if extra_data:
        merged_details.update(extra_data)
    if merged_details:
        payload["details"] = merged_details
    logger.log(level, message, extra={"log_fields": payload}, exc_info=exc_info)


def log_audit_event(
    event: str,
    message: str,
    *,
    jira_issue_key: str | None = None,
    execution_id: str | None = None,
    thread_id: str | None = None,
    phase: str = "human_approval",
    details: dict[str, Any] | None = None,
    extra_data: dict[str, Any] | None = None,
    level: int = logging.INFO,
) -> None:
    """Emit a supplementary approval/governance audit event to ``logs/audit.log`` (+ execution log)."""
    audit_logger = logging.getLogger("coding_agent.audit")
    merged_details: dict[str, Any] = {}
    if details:
        merged_details.update(details)
    if extra_data:
        merged_details.update(extra_data)
    log_event(
        audit_logger,
        level,
        message,
        event=event,
        service="audit",
        component="human_approval",
        phase=phase,
        jira_issue_key=jira_issue_key,
        execution_id=execution_id,
        thread_id=thread_id,
        details=merged_details or None,
    )


def flush_all_logs() -> None:
    """Flush all managed handlers safely during shutdown or checkpoints."""
    with _CONFIG_LOCK:
        for h in list(_CONFIGURED_STATE.get("handlers") or []):
            with contextlib.suppress(Exception):
                h.flush()


def shutdown_logging() -> None:
    """Flush and close all managed handlers cleanly."""
    with _CONFIG_LOCK:
        flush_all_logs()
        _clear_managed_handlers()
        _CONFIGURED_STATE["configured"] = False


atexit.register(flush_all_logs)


def prune_expired_operational_logs(
    *,
    log_dir: str | Path | None = None,
    retention_days: int | None = None,
    active_run_ids: set[str] | None = None,
) -> list[str]:
    """Delete rotated operational backups older than retention_days.

    Never deletes ``audit.log*``, active execution logs, or primary active ``.log``/``.jsonl`` files.
    """
    root = resolve_log_root(log_dir)
    if not root.is_dir():
        return []
    days = settings.log_retention_days if retention_days is None else retention_days
    cutoff = datetime.now(UTC) - timedelta(days=max(days, 1))
    protected_runs = {sanitize_log_segment(rid) for rid in (active_run_ids or set())}
    deleted: list[str] = []

    for path in root.rglob("*"):
        if not path.is_file():
            continue
        name = path.name
        # Never touch audit logs or primary non-rotated log files
        if name.startswith(("audit.log", "audit.jsonl")):
            continue
        if not re.search(r"\.(?:log|jsonl)\.\d+$", name):
            continue
        if any(rid in path.parts for rid in protected_runs):
            continue
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
            if mtime < cutoff:
                path.unlink()
                deleted.append(str(path.relative_to(root)))
        except OSError:
            continue
    return deleted


# ---------------------------------------------------------------------------
# Bounded Log Reader & Source Discovery (CLI + API + Streamlit)
# ---------------------------------------------------------------------------


def list_log_sources(log_dir: str | Path | None = None) -> dict[str, Any]:
    """Discover available logical streams, service logs, and Jira execution log directories."""
    root = resolve_log_root(log_dir)
    streams: list[dict[str, Any]] = []
    for key, rel in LOGICAL_STREAMS.items():
        fpath = root / rel
        jsonl_path = fpath.with_suffix(".jsonl")
        exists = fpath.is_file() or jsonl_path.is_file()
        size = fpath.stat().st_size if fpath.is_file() else (jsonl_path.stat().st_size if jsonl_path.is_file() else 0)
        streams.append(
            {
                "id": key,
                "path": rel,
                "exists": exists,
                "size_bytes": size,
            }
        )

    executions: list[dict[str, Any]] = []
    exec_root = root / "executions"
    if exec_root.is_dir():
        for jira_dir in sorted(exec_root.iterdir()):
            if not jira_dir.is_dir():
                continue
            for run_dir in sorted(jira_dir.iterdir(), reverse=True):
                if not run_dir.is_dir():
                    continue
                phase_files = sorted(
                    p.stem
                    for p in run_dir.glob("*.log")
                    if p.stem != "execution"
                )
                executions.append(
                    {
                        "jira_issue_key": jira_dir.name,
                        "execution_id": run_dir.name,
                        "phases": phase_files,
                        "path": f"executions/{jira_dir.name}/{run_dir.name}/execution.log",
                    }
                )
    return {"log_root": str(root), "streams": streams, "executions": executions}


def _tail_lines_bounded(path: Path, *, max_lines: int, max_read_bytes: int = 2_097_152) -> list[str]:
    """Read at most ``max_read_bytes`` from the tail of ``path`` without loading huge files into RAM."""
    if not path.is_file():
        return []
    size = path.stat().st_size
    if size == 0:
        return []
    read_size = min(size, max_read_bytes)
    with path.open("rb") as fh:
        fh.seek(max(0, size - read_size))
        chunk = fh.read(read_size)
    text = chunk.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if size > read_size and lines:
        lines = lines[1:]  # Drop partial first line
    return lines[-max_lines:]


def _parse_log_line(raw: str) -> dict[str, Any]:
    stripped = raw.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and "message" in obj:
                return redact_value(obj)
        except ValueError:
            pass
    # Fallback parse of readable text format: "TS | LEVEL | LOGGER | [tags] | message"
    parts = raw.split(" | ", 4)
    if len(parts) == 5:
        ts, lvl, lg, tag_blob, msg = parts
        rec: dict[str, Any] = {
            "timestamp": ts.strip(),
            "level": lvl.strip().upper(),
            "logger": lg.strip(),
            "message": redact_secrets(msg),
            "service": None,
            "jira_issue_key": None,
            "execution_id": None,
            "phase": None,
            "agent": None,
            "stack_trace": None,
        }
        for tok in tag_blob.strip("[] ").split():
            if "=" in tok:
                k, v = tok.split("=", 1)
                if k == "svc":
                    rec["service"] = v
                elif k == "jira":
                    rec["jira_issue_key"] = v
                elif k == "run":
                    rec["execution_id"] = v
                elif k == "phase":
                    rec["phase"] = v
                elif k == "agent":
                    rec["agent"] = v
        return rec
    return {
        "timestamp": "",
        "level": "INFO",
        "logger": "",
        "message": redact_secrets(raw),
        "service": None,
        "jira_issue_key": None,
        "execution_id": None,
        "phase": None,
        "agent": None,
        "stack_trace": None,
    }


def resolve_source_log_file(
    *,
    log_dir: str | Path | None = None,
    source: str = "application",
    jira_key: str | None = None,
    execution_id: str | None = None,
    phase: str | None = None,
    prefer_json: bool = True,
) -> Path:
    """Resolve an authorized log file inside ``logs/`` with strict traversal protection."""
    root = resolve_log_root(log_dir)
    if jira_key and execution_id:
        safe_jira = validate_strict_segment(jira_key, field_name="jira_key")
        safe_run = validate_strict_segment(execution_id, field_name="execution_id")
        if phase:
            safe_phase = validate_strict_segment(phase, field_name="phase")
            rel = f"executions/{safe_jira}/{safe_run}/{safe_phase}.log"
        else:
            rel = f"executions/{safe_jira}/{safe_run}/execution.log"
    else:
        src_key = str(source or "application").strip().lower()
        if src_key not in LOGICAL_STREAMS:
            raise ValueError(f"Unknown log source '{source}'. Allowed: {', '.join(sorted(LOGICAL_STREAMS))}")
        rel = LOGICAL_STREAMS[src_key]

    text_path = resolve_safe_log_path(root, rel)
    if prefer_json:
        json_path = text_path.with_suffix(".jsonl")
        if json_path.is_file():
            return json_path
    return text_path


def query_log_entries(
    *,
    log_dir: str | Path | None = None,
    source: str = "application",
    jira_key: str | None = None,
    execution_id: str | None = None,
    phase: str | None = None,
    agent: str | None = None,
    service: str | None = None,
    level: str | None = None,
    search: str | None = None,
    since: str | None = None,
    until: str | None = None,
    lines: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """Bounded, filtered, redacted log retrieval across logical or per-Jira execution logs."""
    bounded_lines = max(1, min(int(lines), 2000))
    bounded_offset = max(0, int(offset))
    target = resolve_source_log_file(
        log_dir=log_dir,
        source=source,
        jira_key=jira_key,
        execution_id=execution_id,
        phase=phase,
        prefer_json=True,
    )

    raw_lines = _tail_lines_bounded(target, max_lines=min(bounded_lines * 5 + bounded_offset, 5000))
    min_level = VALID_LOG_LEVELS.get(str(level or "").strip().upper())
    search_lower = str(search or "").strip().lower()
    jira_filter = str(jira_key or "").strip().upper()
    run_filter = str(execution_id or "").strip()
    phase_filter = str(phase or "").strip().lower()
    agent_filter = str(agent or "").strip().lower()
    svc_filter = str(service or "").strip().lower()

    matched: list[dict[str, Any]] = []
    error_count = 0
    warning_count = 0

    for raw in raw_lines:
        if not raw.strip():
            continue
        rec = _parse_log_line(raw)
        rec_lvl_str = str(rec.get("level") or "INFO").upper()
        rec_lvl_num = VALID_LOG_LEVELS.get(rec_lvl_str, logging.INFO)

        if min_level is not None and rec_lvl_num < min_level:
            continue
        if (
            jira_filter
            and not (jira_key and execution_id)
            and str(rec.get("jira_issue_key") or "").upper() != jira_filter
        ):
            continue
        if (
            run_filter
            and not (jira_key and execution_id)
            and str(rec.get("execution_id") or "") != run_filter
        ):
            continue
        if phase_filter and phase_filter not in str(rec.get("phase") or "").lower():
            continue
        if agent_filter and agent_filter not in str(rec.get("agent") or "").lower():
            continue
        if svc_filter and svc_filter not in str(rec.get("service") or "").lower():
            continue
        if since and rec.get("timestamp") and str(rec["timestamp"]) < since:
            continue
        if until and rec.get("timestamp") and str(rec["timestamp"]) > until:
            continue
        if search_lower:
            haystack = (
                f"{rec.get('message', '')} {rec.get('logger', '')} "
                f"{rec.get('event', '')} {rec.get('stack_trace') or ''}"
            ).lower()
            if search_lower not in haystack:
                continue

        if rec_lvl_num >= logging.ERROR:
            error_count += 1
        elif rec_lvl_num == logging.WARNING:
            warning_count += 1
        matched.append(rec)

    total_matched = len(matched)
    # Apply cursor/offset pagination from the tail
    if bounded_offset > 0:
        end_idx = max(0, total_matched - bounded_offset)
        start_idx = max(0, end_idx - bounded_lines)
        page = matched[start_idx:end_idx]
    else:
        page = matched[-bounded_lines:]

    return {
        "source": source,
        "file_path": str(target),
        "exists": target.is_file(),
        "total_matched": total_matched,
        "returned": len(page),
        "error_count": error_count,
        "warning_count": warning_count,
        "entries": page,
    }
