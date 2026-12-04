"""All 10 core-owned architectural port Protocols and Queries container (Contract §5)."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from backend.contracts.common import Actor, Page, Result, RunContext, Scope, TimeWindow
from backend.contracts.enums import ChangeSource
from backend.contracts.events import (
    CommandReservation,
    CommitReceipt,
    EventEnvelope,
    LeaseClaim,
    OutboxRow,
)
from backend.contracts.models import (
    AgentBudget,
    ChangePageWithSourceReceipts,
    CommandRequest,
    DeliveryReceipt,
    DiffAndGuards,
    DomainNotice,
    EffectReceipt,
    EffectState,
    ExemplarSet,
    FilterSpec,
    IncidentView,
    LogRecord,
    ObservationDigest,
    Outcome,
    QuerySpec,
    RawModelReply,
    ReceiptOrReview,
    Revision,
    SeriesSet,
    SyncObservation,
    TraceGraph,
    TraceRef,
    TraceSpec,
)


@runtime_checkable
class MetricsQuery(Protocol):
    """Port 1: Metrics time-series and exemplar query."""

    def range(self, spec: QuerySpec, context: RunContext) -> Result[SeriesSet]: ...

    def exemplars(self, spec: QuerySpec, context: RunContext) -> Result[ExemplarSet]: ...


@runtime_checkable
class LogQuery(Protocol):
    """Port 2: Log search preserving raw content and exact hits."""

    def search(
        self,
        spec: FilterSpec,
        window: TimeWindow,
        cursor: str | None,
        context: RunContext,
    ) -> Result[Page[LogRecord]]: ...


@runtime_checkable
class TraceQuery(Protocol):
    """Port 3: Distributed trace search and graph retrieval."""

    def search(
        self,
        spec: TraceSpec,
        window: TimeWindow,
        context: RunContext,
    ) -> Result[tuple[TraceRef, ...]]: ...

    def get(self, ref: TraceRef, context: RunContext) -> Result[TraceGraph]: ...


@runtime_checkable
class ChangeEvent(Protocol):
    """Port 4: Composite four-source configuration change reader."""

    def list(
        self,
        scope: Scope,
        window: TimeWindow,
        sources: tuple[ChangeSource, ...],
        context: RunContext,
    ) -> Result[ChangePageWithSourceReceipts]: ...

    def revision(self, ref: str, context: RunContext) -> Result[Revision]: ...


@dataclass(frozen=True)
class Queries:
    """In-process container of the four read-only query ports (never serialized)."""

    metrics: MetricsQuery
    logs: LogQuery
    traces: TraceQuery
    changes: ChangeEvent


@runtime_checkable
class Remediation(Protocol):
    """Port 5: Remediation preview, fenced execution, lookup, undo, and sync status."""

    def preview(self, command: CommandRequest, context: RunContext) -> DiffAndGuards: ...

    def execute(
        self,
        command: CommandRequest,
        effect_key: str,
        fence: int,
        context: RunContext,
    ) -> EffectReceipt: ...

    def lookup(self, effect_key: str, context: RunContext) -> EffectState: ...

    def undo(
        self,
        completed_step: EffectReceipt,
        effect_key: str,
        context: RunContext,
    ) -> ReceiptOrReview: ...

    def sync_status(
        self,
        target: str,
        sha: str,
        context: RunContext,
    ) -> SyncObservation: ...


@runtime_checkable
class Reasoning(Protocol):
    """Port 6: Untrusted raw model reply provider (rules / llm / fault)."""

    def next_step(
        self,
        observation: ObservationDigest,
        allowed_tools: tuple[str, ...],
        budget: AgentBudget,
        previous_results: tuple[str, ...],
        context: RunContext,
    ) -> RawModelReply: ...


@runtime_checkable
class Notification(Protocol):
    """Port 7: Idempotent operator notification delivery."""

    def deliver(self, notice: DomainNotice, delivery_key: str) -> DeliveryReceipt: ...

    def lookup(self, delivery_key: str) -> DeliveryReceipt | None: ...


@runtime_checkable
class AuditStore(Protocol):
    """Port 8: Atomic append-only event store, idempotency, outbox, and projections."""

    def read(self, stream_id: str, after_version: int = 0) -> tuple[EventEnvelope, ...]: ...

    def commit(
        self,
        stream_id: str,
        expected_version: int,
        events: tuple[EventEnvelope, ...],
        reservations: tuple[CommandReservation, ...] = (),
        outbox_rows: tuple[OutboxRow, ...] = (),
    ) -> CommitReceipt: ...

    def lookup_command(self, scope_key: str, idempotency_key: str) -> CommandReservation | None: ...

    def claim_outbox(self, worker_id: str, lease_seconds: int) -> LeaseClaim | None: ...

    def ack_outbox(self, outbox_id: str, fence: int) -> bool: ...

    def release_outbox(self, outbox_id: str, fence: int, next_at: str | None = None) -> bool: ...

    def load_projection(self, incident_id: str) -> IncidentView | None: ...


@runtime_checkable
class Clock(Protocol):
    """Port 9: Strictly separated physical clock and replay event clock."""

    def now_utc(self) -> str: ...

    def monotonic_elapsed(self) -> float: ...

    def event_now(self, context: RunContext) -> str: ...

    def offset_to_event_time(self, window_start: str, offset_s: int) -> str: ...


@runtime_checkable
class IncidentCommand(Protocol):
    """Port 10 (Driving): Sole state mutation gate and read-side query surface."""

    def handle(
        self,
        command: CommandRequest,
        actor: Actor,
        expected_version: int | None,
        idempotency_key: str,
    ) -> Outcome: ...

    def incident(self, incident_id: str) -> IncidentView | None: ...
