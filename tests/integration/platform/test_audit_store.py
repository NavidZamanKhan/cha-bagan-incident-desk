"""Canonical AuditStore behavior against the dedicated local PostgreSQL database."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest

from backend.adapters.persistence._postgres import (
    PostgresAuditStore,
    _connect,
    _digest,
    _install_schema,
)
from backend.contracts import (
    Actor,
    ActorRole,
    AuditStore,
    CommandReservation,
    EventEnvelope,
    EventType,
    HumanDecisionState,
    IdempotencyConflictError,
    IncidentView,
    LifecycleState,
    OutboxRow,
    ProcessingStatus,
    Scope,
    Severity,
    StaleVersionError,
    canonical_payload_digest,
)


@pytest.fixture(scope="session", autouse=True)
def schema() -> None:
    _install_schema()


@pytest.fixture
def incident():
    stream_id = f"inc-{uuid4()}"
    try:
        yield stream_id
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.command_attempts WHERE scope_key = %s", (stream_id,))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = %s", (stream_id,))
            cur.execute(
                "DELETE FROM platform_audit.outbox WHERE event_id IN "
                "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)",
                (stream_id,),
            )
            cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (stream_id,))
            cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (stream_id,))


def event(stream_id: str, version: int, payload: dict | None = None) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"e-{uuid4()}",
        stream_id=stream_id,
        stream_version=version,
        event_type=EventType.INCIDENT_DETECTED,
        schema_version=1,
        occurred_at="2026-12-02T20:05:00Z",
        recorded_at="2026-12-04T10:00:00Z",
        actor=Actor(subject="sre-demo", role=ActorRole.SRE_ON_CALL),
        entity_id=stream_id,
        correlation_id="corr-1",
        run_id="run-A",
        payload=payload or {"reading": "corrected"},
        evidence_refs=("evidence-A",),
    )


def reservation(stream_id: str, key: str, payload: dict) -> CommandReservation:
    return CommandReservation(
        scope_key=stream_id,
        idempotency_key=key,
        payload_digest=canonical_payload_digest(payload),
        command_id=f"cmd-{key}",
        status="applied",
        outcome_payload={"accepted": True},
    )


def notice(ev: EventEnvelope, key: str) -> OutboxRow:
    return OutboxRow(
        id=f"ob-{uuid4()}",
        event_id=ev.event_id,
        destination="operator-inbox",
        delivery_key=key,
        payload={"incident": ev.stream_id},
        status="pending",
    )


def counts(stream_id: str) -> tuple[int, int, int, int]:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s", (stream_id,))
        version = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM platform_audit.events WHERE stream_id = %s", (stream_id,))
        events = cur.fetchone()[0]
        cur.execute(
            "SELECT count(*) FROM platform_audit.outbox WHERE event_id IN "
            "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)",
            (stream_id,),
        )
        outbox = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM platform_audit.reservations WHERE scope_key = %s", (stream_id,))
        reservations = cur.fetchone()[0]
        return version, events, outbox, reservations


def test_canonical_batch_replay_rollback_and_projection(incident: str) -> None:
    def project(events: tuple[EventEnvelope, ...]) -> IncidentView:
        last = events[-1]
        return IncidentView(
            incident_id=last.stream_id,
            run_id=last.run_id,
            as_of=last.occurred_at,
            version=last.stream_version,
            lifecycle=LifecycleState.DETECTED,
            processing=ProcessingStatus.COMPLETED,
            decision=HumanDecisionState.PENDING,
            severity=Severity.UNATTRIBUTED,
            severity_reason="Awaiting measured impact",
            scope=Scope(environment="prod", service="ledger-service"),
            impact=None,
        )

    store = PostgresAuditStore(projector=project)
    assert isinstance(store, AuditStore)
    assert _digest({"text": "চা"}) == canonical_payload_digest({"text": "চা"})
    first, second = event(incident, 1), event(incident, 2, {"text": "চা"})
    command = reservation(incident, "same", {"text": "চা"})
    outbox = notice(second, "delivery-A")
    receipt = store.commit(incident, 0, (first, second), (command,), (outbox,))
    assert receipt.new_version == 2
    assert receipt.committed_event_ids == (first.event_id, second.event_id)
    assert store.read(incident) == (first, second)
    assert store.read(incident, after_version=1) == (second,)
    assert store.lookup_command(incident, "same") == command
    assert PostgresAuditStore(projector=project).load_projection(incident) == project((first, second))
    assert store.load_projection("unknown") is None

    # The matching key returns its original receipt despite the stale expected version.
    assert store.commit(incident, 99, (first, second), (command,), (outbox,)) == receipt
    with pytest.raises(IdempotencyConflictError):
        store.commit(
            incident, 0, (first, second), (reservation(incident, "same", {"text": "other"}),),
            (outbox,),
        )
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT disposition FROM platform_audit.command_attempts "
            "WHERE scope_key = %s ORDER BY attempt_id",
            (incident,),
        )
        assert [row[0] for row in cur.fetchall()] == ["replayed", "conflict"]
    assert counts(incident) == (2, 2, 1, 1)

    third = event(incident, 3)
    duplicate_delivery = notice(third, "delivery-A")
    with pytest.raises(psycopg.errors.UniqueViolation):
        store.commit(
            incident, 2, (third,), (reservation(incident, "new", {"text": "new"}),),
            (duplicate_delivery,),
        )
    assert counts(incident) == (2, 2, 1, 1)
    assert store.lookup_command(incident, "new") is None


def test_concurrent_versions_and_same_key(incident: str) -> None:
    store = PostgresAuditStore()
    gate = Barrier(2)

    def different(key: str):
        ev = event(incident, 1)
        gate.wait(timeout=5)
        try:
            return store.commit(
                incident, 0, (ev,), (reservation(incident, key, {"key": key}),),
                (notice(ev, key),),
            )
        except StaleVersionError:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(different, ("a", "b")))
    assert sum(result != "stale" for result in results) == 1
    assert results.count("stale") == 1
    assert counts(incident) == (1, 1, 1, 1)

    ev = event(incident, 2)
    command = reservation(incident, "same", {"text": "চা"})
    outbox = notice(ev, "same")
    same_gate = Barrier(2)

    def same():
        same_gate.wait(timeout=5)
        return store.commit(incident, 1, (ev,), (command,), (outbox,))

    with ThreadPoolExecutor(max_workers=2) as pool:
        replayed = list(pool.map(lambda _: same(), range(2)))
    assert replayed[0] == replayed[1]
    assert counts(incident) == (2, 2, 2, 2)


def test_outbox_lease_fence_release_and_expiry(incident: str) -> None:
    store = PostgresAuditStore()
    first = event(incident, 1)
    row1 = notice(first, "lease-one")
    store.commit(incident, 0, (first,), outbox_rows=(row1,))
    claim1 = store.claim_outbox("worker-one", 30)
    assert claim1 is not None and claim1.outbox_id == row1.id and claim1.fence == 1
    assert not store.ack_outbox(row1.id, 0)
    assert not store.release_outbox(row1.id, 0)
    assert store.release_outbox(row1.id, 1)
    claim2 = store.claim_outbox("worker-two", 30)
    assert claim2 is not None and claim2.outbox_id == row1.id and claim2.fence == 2
    assert not store.ack_outbox(row1.id, 1)
    assert store.ack_outbox(row1.id, 2)
    assert not store.ack_outbox(row1.id, 2)

    second = event(incident, 2)
    row2 = notice(second, "lease-two")
    store.commit(incident, 1, (second,), outbox_rows=(row2,))
    claim3 = store.claim_outbox("worker-three", 30)
    assert claim3 is not None and claim3.outbox_id == row2.id and claim3.fence == 1
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE platform_audit.outbox SET lease_until = now() - interval '1 second' "
            "WHERE id = %s",
            (row2.id,),
        )
    assert not store.ack_outbox(row2.id, 1)
    reclaimed = store.claim_outbox("worker-four", 30)
    assert reclaimed is not None and reclaimed.outbox_id == row2.id and reclaimed.fence == 2
    assert store.ack_outbox(row2.id, 2)


def test_batch_reservations_and_single_concurrent_claim(incident: str) -> None:
    store = PostgresAuditStore()
    ev = event(incident, 1)
    commands = (
        reservation(incident, "batch-a", {"text": "চা"}),
        reservation(incident, "batch-b", {"text": "বাগান"}),
    )
    row = notice(ev, "batch-delivery")
    receipt = store.commit(incident, 0, (ev,), commands, (row,))
    assert store.commit(incident, 99, (ev,), commands, (row,)) == receipt
    assert counts(incident) == (1, 1, 1, 2)

    gate = Barrier(2)

    def claim(worker: str):
        gate.wait(timeout=5)
        return store.claim_outbox(worker, 30)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, ("worker-a", "worker-b")))
    winners = [item for item in claims if item is not None]
    assert len(winners) == 1
    assert winners[0].outbox_id == row.id
    assert store.ack_outbox(row.id, winners[0].fence)
