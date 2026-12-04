"""Explicit, process-local development AuditStore backed by the shared double."""

from threading import RLock

from backend.contracts import (
    CommandReservation,
    CommitReceipt,
    EventEnvelope,
    IdempotencyConflictError,
    IncidentView,
    InMemoryAuditStore,
    OutboxRow,
    ProjectIncidentFn,
)


class MemoryAuditStore(InMemoryAuditStore):
    """Non-durable memory store. State disappears when this process exits."""

    mode = "non-durable-memory"

    def __init__(self, projector: ProjectIncidentFn) -> None:
        super().__init__()
        self._projector = projector
        self._lock = RLock()
        self._receipts: dict[tuple[str, str], CommitReceipt] = {}

    def read(self, stream_id: str, after_version: int = 0) -> tuple[EventEnvelope, ...]:
        with self._lock:
            return super().read(stream_id, after_version)

    def lookup_command(self, scope_key: str, idempotency_key: str) -> CommandReservation | None:
        with self._lock:
            return super().lookup_command(scope_key, idempotency_key)

    def commit(
        self,
        stream_id: str,
        expected_version: int,
        events: tuple[EventEnvelope, ...],
        reservations: tuple[CommandReservation, ...] = (),
        outbox_rows: tuple[OutboxRow, ...] = (),
    ) -> CommitReceipt:
        with self._lock:
            existing = [self._commands.get((item.scope_key, item.idempotency_key))
                        for item in reservations]
            if any(item is not None for item in existing):
                if len(existing) != len(reservations) or any(
                    old is None or old.payload_digest != new.payload_digest
                    for old, new in zip(existing, reservations, strict=True)
                ):
                    raise IdempotencyConflictError("Reservation conflicts with a prior command")
                receipts = {self._receipts[(item.scope_key, item.idempotency_key)]
                            for item in reservations}
                if len(receipts) != 1:
                    raise IdempotencyConflictError("Reservation batch has mismatched receipts")
                return receipts.pop()
            receipt = super().commit(stream_id, expected_version, events, reservations, outbox_rows)
            for item in reservations:
                self._receipts[(item.scope_key, item.idempotency_key)] = receipt
            return receipt

    def load_projection(self, incident_id: str) -> IncidentView | None:
        events = self.read(incident_id)
        return self._projector(events) if events else None

    def list_intake_events(self) -> tuple[EventEnvelope, ...]:
        with self._lock:
            events = [stream[0] for stream in self._streams.values()
                      if stream and stream[0].payload.get("provisional") is True]
        return tuple(sorted(events, key=lambda event: event.recorded_at, reverse=True))

    def find_run_event(self, run_id: str) -> EventEnvelope | None:
        with self._lock:
            return next((stream[0] for stream in self._streams.values()
                         if stream and stream[0].run_id == run_id
                         and stream[0].payload.get("provisional") is True), None)
