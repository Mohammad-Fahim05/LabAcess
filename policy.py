"""Decide whether a booking request may proceed to a database commit."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum


class Decision(str, Enum):
    INVALID_SLOT = "invalid_slot"
    TRAINING_REQUIRED = "training_required"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_STALE = "approval_stale"
    READY_TO_BOOK = "ready_to_book"


@dataclass(frozen=True)
class Request:
    request_id: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Policy:
    version: str
    requires_training: bool
    requires_approval: bool


@dataclass(frozen=True)
class Approval:
    request_id: str
    policy_version: str


def evaluate(
    request: Request,
    policy: Policy,
    *,
    now: datetime,
    training_valid_until: datetime | None = None,
    approval: Approval | None = None,
) -> Decision:
    """Evaluate a request using current policy and trusted server-side facts.

    The caller supplies the applicable policy and authenticated approval, when
    available. A request ID identifies one immutable request. Timestamps must
    carry an offset. The booking service still needs to commit the reservation.
    """
    timestamps = [request.start, request.end, now]
    if training_valid_until is not None:
        timestamps.append(training_valid_until)
    if any(value.utcoffset() is None for value in timestamps):
        raise ValueError("All timestamps must include a time zone offset.")

    start = request.start.astimezone(timezone.utc)
    end = request.end.astimezone(timezone.utc)
    if start < now.astimezone(timezone.utc) or start >= end:
        return Decision.INVALID_SLOT
    if policy.requires_training and (
        training_valid_until is None or training_valid_until.astimezone(timezone.utc) < end
    ):
        return Decision.TRAINING_REQUIRED
    if policy.requires_approval:
        if approval is None or approval.request_id != request.request_id:
            return Decision.APPROVAL_REQUIRED
        if approval.policy_version != policy.version:
            return Decision.APPROVAL_STALE
    return Decision.READY_TO_BOOK
