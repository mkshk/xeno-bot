"""Run-time errors. Every failure becomes a typed error record; nothing fails silently."""
from __future__ import annotations


class AELRuntimeError(Exception):
    """Base class. `type` is the stable error name shown to users and to `error(step)`."""

    type = "RuntimeError"
    retryable = False

    def __init__(self, message: str, *, type: str | None = None, retryable: bool | None = None):
        super().__init__(message)
        self.message = message
        if type is not None:
            self.type = type
        if retryable is not None:
            self.retryable = retryable

    def record(self, step: str | None = None, attempt: int = 0) -> dict:
        return {"type": self.type, "message": self.message, "step": step or "", "attempt": attempt}


class CapabilityError(AELRuntimeError):
    """Raised by capability implementations. Retryable unless they say otherwise."""

    type = "CapabilityError"
    retryable = True


class StepTimeout(AELRuntimeError):
    type = "Timeout"
    retryable = True


class VerificationFailed(AELRuntimeError):
    type = "VerificationFailed"
    retryable = True  # only retried when the step's retry.on includes `verification`


class ContractViolation(AELRuntimeError):
    """A capability returned something that does not match its declared output type."""

    type = "ContractViolation"


class EvaluationError(AELRuntimeError):
    type = "EvaluationError"


class InputError(AELRuntimeError):
    type = "InputError"


class LimitExceeded(AELRuntimeError):
    type = "LimitExceeded"


class ImplementationMissing(AELRuntimeError):
    type = "ImplementationMissing"


class PermissionDenied(AELRuntimeError):
    type = "PermissionDenied"


class ReplayDiverged(AELRuntimeError):
    """A replay reached a node whose recorded checkpoint is missing or has different arguments."""

    type = "ReplayDiverged"


class PersistenceError(AELRuntimeError):
    """The run store could not be written; the run stops rather than continue unrecorded."""

    type = "PersistenceError"


class Paused(Exception):
    """Internal: an approval is pending in the run store; the run stops and can be resumed later."""

    def __init__(self, paths: list[str]):
        super().__init__(", ".join(paths))
        self.paths = paths


class StepFailed(Exception):
    """Internal: a node failed and the workflow must stop (fail-fast)."""

    def __init__(self, path: str, error: AELRuntimeError, attempt: int):
        super().__init__(f"{path}: {error.message}")
        self.path = path
        self.error = error
        self.attempt = attempt
