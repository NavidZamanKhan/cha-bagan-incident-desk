"""In-memory stdlib contract doubles for all 10 ports (NON-DURABLE, test/dev only)."""

from backend.contracts.common import Actor, Page, Result, RunContext, Scope, TimeWindow
from backend.contracts.enums import (
    AutonomyLevel,
    ChangeSource,
    DataQuality,
    GuardOutcome,
    HumanDecisionState,
    LifecycleState,
    ProcessingStatus,
    ReceiptStatus,
    Severity,
)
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
    ChangeRecord,
    CommandRequest,
    DeliveryReceipt,
    DiffAndGuards,
    DomainNotice,
    EffectReceipt,
    EffectState,
    ExemplarSet,
    FilterSpec,
    GuardTrace,
    ImpactSummary,
    IncidentView,
    LogRecord,
    ObservationDigest,
    Outcome,
    QuerySpec,
    RawModelReply,
    ReceiptOrReview,
    Revision,
    SeriesSet,
    SourceReceipt,
    SyncObservation,
    TokenUsage,
    TraceGraph,
    TraceRef,
    TraceSpec,
)
from backend.contracts.validation import canonical_payload_digest

NON_DURABLE = True


class InMemoryMetricsQuery:
    """In-memory double for MetricsQuery."""

    def __init__(
        self,
        series_result: Result[SeriesSet] | None = None,
        exemplars_result: Result[ExemplarSet] | None = None,
    ) -> None:
        self._series_result = series_result
        self._exemplars_result = exemplars_result

    def range(self, spec: QuerySpec, context: RunContext) -> Result[SeriesSet]:
        if self._series_result is not None:
            return self._series_result
        return Result.ok(SeriesSet(series=(), window=spec.window, quality=DataQuality.MEASURED))

    def exemplars(self, spec: QuerySpec, context: RunContext) -> Result[ExemplarSet]:
        if self._exemplars_result is not None:
            return self._exemplars_result
        return Result.ok(ExemplarSet(exemplars=(), window=spec.window))


class InMemoryLogQuery:
    """In-memory double for LogQuery."""

    def __init__(self, records: tuple[LogRecord, ...] = ()) -> None:
        self._records = records

    def search(
        self,
        spec: FilterSpec,
        window: TimeWindow,
        cursor: str | None,
        context: RunContext,
    ) -> Result[Page[LogRecord]]:
        scoped = tuple(r for r in self._records if r.run_id == context.run_id)
        return Result.ok(Page(items=scoped[: spec.limit], next_cursor=None))


class InMemoryTraceQuery:
    """In-memory double for TraceQuery."""

    def __init__(
        self,
        refs: tuple[TraceRef, ...] = (),
        graphs: dict[str, TraceGraph] | None = None,
    ) -> None:
        self._refs = refs
        self._graphs = graphs or {}

    def search(
        self,
        spec: TraceSpec,
        window: TimeWindow,
        context: RunContext,
    ) -> Result[tuple[TraceRef, ...]]:
        return Result.ok(self._refs[: spec.limit])

    def get(self, ref: TraceRef, context: RunContext) -> Result[TraceGraph]:
        graph = self._graphs.get(ref.trace_id)
        if graph is None:
            return Result.ok(TraceGraph(trace_id=ref.trace_id, spans=(), orphan_span_ids=()))
        return Result.ok(graph)


class InMemoryChangeEvent:
    """In-memory double for ChangeEvent."""

    def __init__(
        self,
        changes: tuple[ChangeRecord, ...] = (),
        revisions: dict[str, Revision] | None = None,
    ) -> None:
        self._changes = changes
        self._revisions = revisions or {}

    def list(
        self,
        scope: Scope,
        window: TimeWindow,
        sources: tuple[ChangeSource, ...],
        context: RunContext,
    ) -> Result[ChangePageWithSourceReceipts]:
        filtered = tuple(
            c for c in self._changes if c.run_id == context.run_id and c.source in sources
        )
        receipts = tuple(
            SourceReceipt(
                source=src,
                ok=True,
                count=sum(1 for c in filtered if c.source == src),
            )
            for src in sources
        )
        return Result.ok(ChangePageWithSourceReceipts(items=filtered, receipts=receipts))

    def revision(self, ref: str, context: RunContext) -> Result[Revision]:
        rev = self._revisions.get(ref)
        if rev is None:
            return Result.ok(
                Revision(revision=ref, source=ChangeSource.GIT, target=context.scope.service or "")
            )
        return Result.ok(rev)


class InMemoryRemediation:
    """In-memory double for Remediation (NON-DURABLE)."""

    def __init__(self) -> None:
        self._effects: dict[str, EffectState] = {}

    def preview(self, command: CommandRequest, context: RunContext) -> DiffAndGuards:
        return DiffAndGuards(
            target=command.target or "",
            diff={"dry_run": True, "command_type": command.command_type},
            guards=GuardTrace(guards=(), effective_decision=GuardOutcome.PASS),
        )

    def execute(
        self,
        command: CommandRequest,
        effect_key: str,
        fence: int,
        context: RunContext,
    ) -> EffectReceipt:
        self._effects[effect_key] = EffectState(
            effect_key=effect_key,
            status=ReceiptStatus.APPLIED,
            provider_ref=f"sim-{effect_key}",
        )
        return EffectReceipt(
            command_id=f"cmd-{effect_key}",
            status=ReceiptStatus.APPLIED,
            effect_key=effect_key,
            target=command.target or "",
            provider_ref=f"sim-{effect_key}",
            applied_at=context.as_of,
        )

    def lookup(self, effect_key: str, context: RunContext) -> EffectState:
        return self._effects.get(
            effect_key,
            EffectState(effect_key=effect_key, status=ReceiptStatus.UNKNOWN),
        )

    def undo(
        self,
        completed_step: EffectReceipt,
        effect_key: str,
        context: RunContext,
    ) -> ReceiptOrReview:
        return ReceiptOrReview(
            receipt=EffectReceipt(
                command_id=f"undo-{effect_key}",
                status=ReceiptStatus.COMPENSATED,
                effect_key=effect_key,
                target=completed_step.target,
                applied_at=context.as_of,
            ),
            review_required=False,
        )

    def sync_status(self, target: str, sha: str, context: RunContext) -> SyncObservation:
        return SyncObservation(
            target=target,
            desired_sha=sha,
            applied_sha=sha,
            synced=True,
            observed_at=context.as_of,
        )


class InMemoryReasoning:
    """In-memory double for Reasoning."""

    def __init__(self, reply_text: str = '{"action": "stop", "reason": "contract_double"}') -> None:
        self._reply_text = reply_text

    def next_step(
        self,
        observation: ObservationDigest,
        allowed_tools: tuple[str, ...],
        budget: AgentBudget,
        previous_results: tuple[str, ...],
        context: RunContext,
    ) -> RawModelReply:
        return RawModelReply(
            raw_text=self._reply_text,
            adapter="contract_double",
            model="none",
            usage=TokenUsage(input_tokens=0, output_tokens=0),
            latency_ms=0.0,
        )


class InMemoryNotification:
    """In-memory double for Notification."""

    def __init__(self) -> None:
        self._deliveries: dict[str, DeliveryReceipt] = {}

    def deliver(self, notice: DomainNotice, delivery_key: str) -> DeliveryReceipt:
        if delivery_key in self._deliveries:
            return self._deliveries[delivery_key]
        receipt = DeliveryReceipt(delivery_key=delivery_key, status=ReceiptStatus.APPLIED)
        self._deliveries[delivery_key] = receipt
        return receipt

    def lookup(self, delivery_key: str) -> DeliveryReceipt | None:
        return self._deliveries.get(delivery_key)


class StaleVersionError(RuntimeError):
    """Raised on CAS stream version mismatch."""


class IdempotencyConflictError(RuntimeError):
    """Raised when an idempotency key is reused with a different payload digest."""


class InMemoryAuditStore:
    """In-memory double for AuditStore with CAS, idempotency, and fenced outbox."""

    def __init__(self) -> None:
        self._streams: dict[str, list[EventEnvelope]] = {}
        self._commands: dict[tuple[str, str], CommandReservation] = {}
        self._outbox: dict[str, OutboxRow] = {}
        self._projections: dict[str, IncidentView] = {}

    def read(self, stream_id: str, after_version: int = 0) -> tuple[EventEnvelope, ...]:
        events = self._streams.get(stream_id, [])
        return tuple(e for e in events if e.stream_version > after_version)

    def commit(
        self,
        stream_id: str,
        expected_version: int,
        events: tuple[EventEnvelope, ...],
        reservations: tuple[CommandReservation, ...] = (),
        outbox_rows: tuple[OutboxRow, ...] = (),
    ) -> CommitReceipt:
        existing = self._streams.get(stream_id, [])
        current_version = existing[-1].stream_version if existing else 0
        if current_version != expected_version:
            raise StaleVersionError(
                f"Expected version {expected_version} for {stream_id}, got {current_version}."
            )

        for res in reservations:
            key = (res.scope_key, res.idempotency_key)
            prev = self._commands.get(key)
            if prev is not None and prev.payload_digest != res.payload_digest:
                raise IdempotencyConflictError(
                    f"Idempotency key {res.idempotency_key!r} reused with different digest."
                )

        new_version = current_version
        for idx, ev in enumerate(events, start=1):
            if ev.stream_version != current_version + idx:
                raise StaleVersionError("Non-contiguous stream_version in commit batch.")
            new_version = ev.stream_version

        self._streams.setdefault(stream_id, []).extend(events)
        for res in reservations:
            self._commands[(res.scope_key, res.idempotency_key)] = res
        for row in outbox_rows:
            self._outbox[row.id] = row

        return CommitReceipt(
            stream_id=stream_id,
            new_version=new_version,
            committed_event_ids=tuple(e.event_id for e in events),
        )

    def lookup_command(self, scope_key: str, idempotency_key: str) -> CommandReservation | None:
        return self._commands.get((scope_key, idempotency_key))

    def claim_outbox(self, worker_id: str, lease_seconds: int) -> LeaseClaim | None:
        for row_id, row in self._outbox.items():
            if row.status == "pending":
                new_fence = row.fence + 1
                updated = OutboxRow(
                    id=row.id,
                    event_id=row.event_id,
                    destination=row.destination,
                    delivery_key=row.delivery_key,
                    payload=row.payload,
                    status="leased",
                    lease_until=f"lease+{lease_seconds}s:{worker_id}",
                    fence=new_fence,
                    attempts=row.attempts + 1,
                    next_at=row.next_at,
                )
                self._outbox[row_id] = updated
                return LeaseClaim(
                    outbox_id=row_id,
                    fence=new_fence,
                    lease_until=updated.lease_until or "",
                    row=updated,
                )
        return None

    def ack_outbox(self, outbox_id: str, fence: int) -> bool:
        row = self._outbox.get(outbox_id)
        if row is None or row.fence != fence:
            return False
        self._outbox[outbox_id] = OutboxRow(
            id=row.id,
            event_id=row.event_id,
            destination=row.destination,
            delivery_key=row.delivery_key,
            payload=row.payload,
            status="acked",
            lease_until=row.lease_until,
            fence=row.fence,
            attempts=row.attempts,
            next_at=row.next_at,
        )
        return True

    def release_outbox(self, outbox_id: str, fence: int, next_at: str | None = None) -> bool:
        row = self._outbox.get(outbox_id)
        if row is None or row.fence != fence:
            return False
        self._outbox[outbox_id] = OutboxRow(
            id=row.id,
            event_id=row.event_id,
            destination=row.destination,
            delivery_key=row.delivery_key,
            payload=row.payload,
            status="pending",
            lease_until=None,
            fence=row.fence,
            attempts=row.attempts,
            next_at=next_at,
        )
        return True

    def save_projection(self, view: IncidentView) -> None:
        self._projections[view.incident_id] = view

    def load_projection(self, incident_id: str) -> IncidentView | None:
        return self._projections.get(incident_id)


class InMemoryIncidentCommand:
    """In-memory double for IncidentCommand (NON-DURABLE)."""

    def __init__(self, store: InMemoryAuditStore | None = None) -> None:
        self._store = store or InMemoryAuditStore()
        self._outcomes: dict[tuple[str, str], tuple[str, Outcome]] = {}

    def handle(
        self,
        command: CommandRequest,
        actor: Actor,
        expected_version: int | None,
        idempotency_key: str,
    ) -> Outcome:
        scope_key = f"{command.incident_id or 'global'}:{command.command_type}:{command.target or ''}"
        digest = canonical_payload_digest(
            {
                "command_type": command.command_type,
                "incident_id": command.incident_id,
                "run_id": command.run_id,
                "target": command.target,
                "payload": command.payload,
                "dry_run": command.dry_run,
            }
        )
        prev = self._outcomes.get((scope_key, idempotency_key))
        if prev is not None:
            prev_digest, prev_outcome = prev
            if prev_digest != digest:
                return Outcome(
                    command_id=prev_outcome.command_id,
                    status=ReceiptStatus.REFUSED,
                    error="IDEMPOTENCY_CONFLICT",
                    detail="Idempotency key reused with a different payload digest.",
                )
            return Outcome(
                command_id=prev_outcome.command_id,
                status=prev_outcome.status,
                version=prev_outcome.version,
                receipt=prev_outcome.receipt,
                guard_trace=prev_outcome.guard_trace,
                error=prev_outcome.error,
                detail=prev_outcome.detail,
                replayed=True,
            )

        outcome = Outcome(
            command_id=f"cmd-{idempotency_key}",
            status=ReceiptStatus.APPLIED if not command.dry_run else ReceiptStatus.PENDING,
            version=(expected_version or 0) + 1,
        )
        self._outcomes[(scope_key, idempotency_key)] = (digest, outcome)
        return outcome

    def incident(self, incident_id: str) -> IncidentView | None:
        return self._store.load_projection(incident_id)
