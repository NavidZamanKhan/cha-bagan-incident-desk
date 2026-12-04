"""Event Envelope v1, outbox/lease DTOs, and lifecycle transition rules."""

from dataclasses import dataclass, field
from typing import Any

from backend.contracts.common import Actor
from backend.contracts.enums import EventType, LifecycleState


@dataclass(frozen=True)
class EventEnvelope:
    """Canonical append-only event envelope v1 (Contract §5)."""

    event_id: str
    stream_id: str
    stream_version: int
    event_type: EventType
    schema_version: int
    occurred_at: str
    recorded_at: str
    actor: Actor
    entity_id: str
    correlation_id: str
    run_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    evidence_refs: tuple[str, ...] = ()
    causation_id: str | None = None


@dataclass(frozen=True)
class OutboxRow:
    """Transactional outbox entry."""

    id: str
    event_id: str
    destination: str
    delivery_key: str
    payload: dict[str, Any]
    status: str
    lease_until: str | None = None
    fence: int = 0
    attempts: int = 0
    next_at: str | None = None


@dataclass(frozen=True)
class CommandReservation:
    """Scoped idempotency reservation storing canonical payload digest."""

    scope_key: str
    idempotency_key: str
    payload_digest: str
    command_id: str
    status: str
    outcome_payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class CommitReceipt:
    """Atomic AuditStore commit result."""

    stream_id: str
    new_version: int
    committed_event_ids: tuple[str, ...]


@dataclass(frozen=True)
class LeaseClaim:
    """Fenced outbox worker lease claim."""

    outbox_id: str
    fence: int
    lease_until: str
    row: OutboxRow


LEGAL_TRANSITIONS: dict[LifecycleState, frozenset[LifecycleState]] = {
    LifecycleState.DETECTED: frozenset({LifecycleState.ATTRIBUTING, LifecycleState.ESCALATED}),
    LifecycleState.ATTRIBUTING: frozenset(
        {LifecycleState.ATTRIBUTED, LifecycleState.NEEDS_REVIEW, LifecycleState.ESCALATED}
    ),
    LifecycleState.ATTRIBUTED: frozenset({LifecycleState.PLANNING, LifecycleState.ESCALATED}),
    LifecycleState.NEEDS_REVIEW: frozenset(
        {LifecycleState.ATTRIBUTING, LifecycleState.ESCALATED}
    ),
    LifecycleState.PLANNING: frozenset(
        {
            LifecycleState.AWAITING_APPROVAL,
            LifecycleState.EXECUTING,
            LifecycleState.ESCALATED,
        }
    ),
    LifecycleState.AWAITING_APPROVAL: frozenset(
        {
            LifecycleState.EXECUTING,
            LifecycleState.NEEDS_REVIEW,
            LifecycleState.ESCALATED,
        }
    ),
    LifecycleState.EXECUTING: frozenset({LifecycleState.VERIFYING, LifecycleState.ESCALATED}),
    LifecycleState.VERIFYING: frozenset(
        {
            LifecycleState.RESOLVED,
            LifecycleState.PLANNING,
            LifecycleState.ESCALATED,
        }
    ),
    LifecycleState.ESCALATED: frozenset({LifecycleState.PLANNING}),
    LifecycleState.RESOLVED: frozenset({LifecycleState.ATTRIBUTING}),
}


def is_legal_transition(src: LifecycleState, dst: LifecycleState) -> bool:
    """Return True if transitioning from src to dst is permitted by Contract §4."""
    return dst in LEGAL_TRANSITIONS.get(src, frozenset())
