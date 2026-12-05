class SDLCFrameworkError(RuntimeError):
    """Base error for modular SDLC framework operations."""


class StageValidationError(SDLCFrameworkError):
    """Raised when stage input or output fails contract validation."""


class StageExecutionError(SDLCFrameworkError):
    """Raised when a stage fails during execution."""


class StageNotFoundError(SDLCFrameworkError):
    """Raised when a requested stage or variant is not registered."""


class ArtifactError(SDLCFrameworkError):
    """Base error for artifact persistence or lookup failures."""


class ArtifactPathError(ArtifactError):
    """Raised when an artifact path attempts traversal or leaves allowed roots."""


class WorkspaceIsolationError(SDLCFrameworkError):
    """Raised when workspace isolation or branch safety rules are violated."""


class GovernanceViolationError(SDLCFrameworkError):
    """Raised when mock results or unapproved states attempt gated actions."""
