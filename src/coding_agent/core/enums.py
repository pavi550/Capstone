from enum import StrEnum


class ExecutionMode(StrEnum):
    MOCK = "mock"
    REAL = "real"
    BENCHMARK = "benchmark"


class StageId(StrEnum):
    PLANNING = "planning"
    REPOSITORY_CONTEXT = "repository_context"
    PLAN_VALIDATION = "plan_validation"
    IMPLEMENTATION = "implementation"
    TESTING = "testing"
    QUALITY = "quality"
    CODE_REVIEW = "code_review"
    SCORING = "scoring"
    FINAL_APPROVAL = "final_approval"
    DELIVERY = "delivery"


class StageStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    AWAITING_APPROVAL = "awaiting_approval"
    FAILED = "failed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class QualityGateOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED_MOCK = "blocked_mock"
    INCOMPLETE = "incomplete"


class ReviewVerdict(StrEnum):
    APPROVE = "approve"
    COMMENT = "comment"
    REQUEST_CHANGES = "request_changes"
    BLOCK = "block"


class DataProvenance(StrEnum):
    MEASURED = "measured"
    ESTIMATED = "estimated"
    MOCK = "mock"
    UNAVAILABLE = "unavailable"
