"""Error taxonomy. Retry policy depends on the class, not on the message."""
from __future__ import annotations

from enum import Enum


class ErrorClass(str, Enum):
    PARAM_INVALID = "param_invalid"          # never retry: the caller built a bad request
    PERMISSION_DENIED = "permission_denied"  # never retry: it is a rule, not a blip
    NOT_FOUND = "not_found"
    PRECONDITION_FAILED = "precondition_failed"
    CONFLICT = "conflict"                    # stale version: re-read, then decide
    RATE_LIMITED = "rate_limited"            # retry after a backoff
    TRANSIENT = "transient"                  # retry is safe
    PARTIAL = "partial"                      # side effect may or may not have landed
    UNKNOWN = "unknown"


RETRYABLE = {ErrorClass.RATE_LIMITED, ErrorClass.TRANSIENT}

RETRY_HINT = {
    ErrorClass.PARAM_INVALID: "fix the arguments, retrying the same call only burns budget",
    ErrorClass.PERMISSION_DENIED: "stop: ask a human or decline, retrying cannot help",
    ErrorClass.CONFLICT: "re-read the record, then re-decide",
    ErrorClass.RATE_LIMITED: "back off, then retry",
    ErrorClass.TRANSIENT: "retry the same call",
    ErrorClass.PARTIAL: "query the operation record before retrying",
}


class DomainError(Exception):
    def __init__(self, error_class: ErrorClass, message: str,
                 rule_id: str | None = None, **details):
        super().__init__(message)
        self.error_class = error_class
        self.message = message
        self.rule_id = rule_id
        self.details = details

    @property
    def retryable(self) -> bool:
        return self.error_class in RETRYABLE

    def as_dict(self) -> dict:
        out = {
            "error_class": self.error_class.value,
            "message": self.message,
            "rule_id": self.rule_id,
            "retryable": self.retryable,
            "hint": RETRY_HINT.get(self.error_class, ""),
        }
        out.update(self.details)
        return out

    def __repr__(self) -> str:
        return f"DomainError({self.error_class.value}, {self.rule_id}, {self.message})"
