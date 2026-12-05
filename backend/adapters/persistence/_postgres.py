"""Private PostgreSQL transaction prototype; no shared contract is defined here."""

from __future__ import annotations

import os
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

from backend.contracts import (
    Actor,
    ActorRole,
    AuditStore,
    CommandReservation,
    CommitReceipt,
    EventEnvelope,
    EventType,
    IdempotencyConflictError,
    IncidentView,
    LeaseClaim,
    OutboxRow,
    ProjectIncidentFn,
    StaleVersionError,
    canonical_payload_digest,
)

_SCHEMA = "platform_step3_probe"
_AUDIT = "platform_audit"


class _IdempotencyConflict(Exception):
    pass


class _StaleVersion(Exception):
    pass


def _connect() -> psycopg.Connection:
    dsn = os.getenv("CHA_BAGAN_PG_DSN")
    if dsn:
        if os.getenv("CHA_BAGAN_PG_PASSWORD_FILE"):
            raise ValueError("Choose PostgreSQL DSN or password file, not both")
        options = conninfo_to_dict(dsn)
        if options.get("sslmode") not in ("require", "verify-ca", "verify-full"):
            raise ValueError("CHA_BAGAN_PG_DSN must require TLS")
        return psycopg.connect(dsn, connect_timeout=5)
    password_path = Path(os.environ["CHA_BAGAN_PG_PASSWORD_FILE"])
    return psycopg.connect(
        host=os.getenv("CHA_BAGAN_PG_HOST", "127.0.0.1"),
        port=int(os.getenv("CHA_BAGAN_PG_PORT", "15432")),
        dbname=os.getenv("CHA_BAGAN_PG_DATABASE", "cha_bagan_validation"),
        user=os.getenv("CHA_BAGAN_PG_USER", "cha_bagan_platform"),
        password=password_path.read_text(encoding="utf-8").strip(),
        connect_timeout=5,
    )


def _install_schema() -> None:
    ddl = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(ddl)


def _digest(value: dict[str, Any]) -> str:
    return canonical_payload_digest(value)


def _commit(
    *,
    stream_id: str,
    expected_version: int,
    scope: str,
    idempotency_key: str,
    event_type: str,
    event_payload: dict[str, Any],
    snapshot: dict[str, Any],
    destination: str,
    delivery_key: str,
    delivery_payload: dict[str, Any],
) -> dict[str, Any]:
    """Append one event and its durable effect request in one DB transaction.

    Replays return the original outcome before examining the current stream version.
    External delivery is deliberately absent; a later worker owns that boundary.
    """
    digest = _digest(
        {
            "stream_id": stream_id,
            "event_type": event_type,
            "event_payload": event_payload,
            "snapshot": snapshot,
            "destination": destination,
            "delivery_key": delivery_key,
            "delivery_payload": delivery_payload,
        }
    )
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT payload_digest, outcome FROM {_SCHEMA}.command_keys "
            "WHERE scope = %s AND idempotency_key = %s",
            (scope, idempotency_key),
        )
        existing = cur.fetchone()
        if existing is None:
            cur.execute(
                f"INSERT INTO {_SCHEMA}.command_keys "
                "(scope, idempotency_key, payload_digest) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING RETURNING scope",
                (scope, idempotency_key, digest),
            )
            if cur.fetchone() is None:
                # A concurrent submission inserted the same key; its transaction
                # has committed by the time ON CONFLICT returns.
                cur.execute(
                    f"SELECT payload_digest, outcome FROM {_SCHEMA}.command_keys "
                    "WHERE scope = %s AND idempotency_key = %s",
                    (scope, idempotency_key),
                )
                existing = cur.fetchone()

        if existing is not None:
            stored_digest, outcome = existing
            disposition = "replayed" if stored_digest == digest else "conflict"
            cur.execute(
                f"INSERT INTO {_SCHEMA}.command_attempts "
                "(scope, idempotency_key, payload_digest, disposition) "
                "VALUES (%s, %s, %s, %s)",
                (scope, idempotency_key, digest, disposition),
            )
            conn.commit()
            if disposition == "conflict":
                raise _IdempotencyConflict("key reused with different payload")
            return outcome

        cur.execute(
            f"INSERT INTO {_SCHEMA}.streams (stream_id) VALUES (%s) ON CONFLICT DO NOTHING",
            (stream_id,),
        )
        cur.execute(
            f"SELECT version FROM {_SCHEMA}.streams WHERE stream_id = %s FOR UPDATE",
            (stream_id,),
        )
        current_version = cur.fetchone()[0]
        if current_version != expected_version:
            raise _StaleVersion(f"expected {expected_version}, found {current_version}")

        new_version = current_version + 1
        event_id, outbox_id = uuid4(), uuid4()
        cur.execute(
            f"INSERT INTO {_SCHEMA}.events "
            "(event_id, stream_id, stream_version, event_type, payload) "
            "VALUES (%s, %s, %s, %s, %s)",
            (event_id, stream_id, new_version, event_type, Jsonb(event_payload)),
        )
        cur.execute(
            f"UPDATE {_SCHEMA}.streams SET version = %s, snapshot = %s WHERE stream_id = %s",
            (new_version, Jsonb(snapshot), stream_id),
        )
        cur.execute(
            f"INSERT INTO {_SCHEMA}.outbox "
            "(outbox_id, event_id, destination, delivery_key, payload) "
            "VALUES (%s, %s, %s, %s, %s)",
            (outbox_id, event_id, destination, delivery_key, Jsonb(delivery_payload)),
        )
        outcome = {
            "stream_id": stream_id,
            "version": new_version,
            "event_id": str(event_id),
            "outbox_id": str(outbox_id),
        }
        cur.execute(
            f"UPDATE {_SCHEMA}.command_keys SET outcome = %s "
            "WHERE scope = %s AND idempotency_key = %s",
            (Jsonb(outcome), scope, idempotency_key),
        )
        return outcome


def _event_from_json(value: dict[str, Any]) -> EventEnvelope:
    actor = value["actor"]
    return EventEnvelope(
        event_id=value["event_id"],
        stream_id=value["stream_id"],
        stream_version=value["stream_version"],
        event_type=EventType(value["event_type"]),
        schema_version=value["schema_version"],
        occurred_at=value["occurred_at"],
        recorded_at=value["recorded_at"],
        actor=Actor(subject=actor["subject"], role=ActorRole(actor["role"])),
        entity_id=value["entity_id"],
        correlation_id=value["correlation_id"],
        run_id=value["run_id"],
        payload=value["payload"],
        evidence_refs=tuple(value["evidence_refs"]),
        causation_id=value["causation_id"],
    )


def _outbox_from_row(row: tuple[Any, ...]) -> OutboxRow:
    return OutboxRow(
        id=row[0],
        event_id=row[1],
        destination=row[2],
        delivery_key=row[3],
        payload=row[4],
        status=row[5],
        lease_until=row[6].isoformat() if row[6] else None,
        fence=row[7],
        attempts=row[8],
        next_at=row[9].isoformat() if row[9] else None,
    )


class PostgresAuditStore(AuditStore):
    """PostgreSQL implementation of the approved AuditStore port.

    A projector is injected for typed reads; it runs after the DB connection
    closes and can always rebuild its view from ordered persisted events.
    """

    def __init__(self, projector: ProjectIncidentFn | None = None) -> None:
        self._projector = projector

    def check_ready(self) -> None:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT 1 FROM {_AUDIT}.events LIMIT 1")

    def list_intake_events(self) -> tuple[EventEnvelope, ...]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT body FROM {_AUDIT}.events "
                "WHERE body->>'event_type' = %s AND body->'payload'->>'provisional' = 'true' "
                "ORDER BY body->>'recorded_at' DESC",
                ("incident_detected",),
            )
            return tuple(_event_from_json(row[0]) for row in cur.fetchall())

    def find_run_event(self, run_id: str) -> EventEnvelope | None:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT body FROM {_AUDIT}.events WHERE body->>'run_id' = %s "
                "AND body->'payload'->>'provisional' = 'true' LIMIT 1",
                (run_id,),
            )
            row = cur.fetchone()
        return _event_from_json(row[0]) if row else None

    def read(self, stream_id: str, after_version: int = 0) -> tuple[EventEnvelope, ...]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT body FROM {_AUDIT}.events "
                "WHERE stream_id = %s AND stream_version > %s ORDER BY stream_version",
                (stream_id, after_version),
            )
            return tuple(_event_from_json(row[0]) for row in cur.fetchall())

    def lookup_command(self, scope_key: str, idempotency_key: str) -> CommandReservation | None:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT payload_digest, command_id, status, outcome_payload "
                f"FROM {_AUDIT}.reservations WHERE scope_key = %s AND idempotency_key = %s",
                (scope_key, idempotency_key),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return CommandReservation(scope_key, idempotency_key, row[0], row[1], row[2], row[3])

    def commit(
        self,
        stream_id: str,
        expected_version: int,
        events: tuple[EventEnvelope, ...],
        reservations: tuple[CommandReservation, ...] = (),
        outbox_rows: tuple[OutboxRow, ...] = (),
    ) -> CommitReceipt:
        if not events:
            raise ValueError("Commit requires at least one event")
        keys = [(item.scope_key, item.idempotency_key) for item in reservations]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate reservation keys in one commit")
        event_ids = {event.event_id for event in events}
        if any(row.event_id not in event_ids for row in outbox_rows):
            raise ValueError("Outbox row must reference an event in this commit")

        with _connect() as conn, conn.cursor() as cur:
            # Database transaction locks serialize matching keys before the
            # aggregate version is examined. The unique index is the backstop.
            for reservation in sorted(reservations, key=lambda item: (item.scope_key, item.idempotency_key)):
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (
                        f"{len(reservation.scope_key)}:{reservation.scope_key}:{reservation.idempotency_key}",
                    ),
                )

            existing = []
            for reservation in reservations:
                cur.execute(
                    f"SELECT payload_digest, commit_stream_id, commit_version, commit_event_ids "
                    f"FROM {_AUDIT}.reservations "
                    "WHERE scope_key = %s AND idempotency_key = %s",
                    (reservation.scope_key, reservation.idempotency_key),
                )
                previous = cur.fetchone()
                if previous is not None:
                    existing.append((reservation, previous))

            if existing:
                for reservation, previous in existing:
                    disposition = "replayed" if previous[0] == reservation.payload_digest else "conflict"
                    cur.execute(
                        f"INSERT INTO {_AUDIT}.command_attempts "
                        "(scope_key, idempotency_key, payload_digest, disposition) "
                        "VALUES (%s, %s, %s, %s)",
                        (
                            reservation.scope_key,
                            reservation.idempotency_key,
                            reservation.payload_digest,
                            disposition,
                        ),
                    )
                conn.commit()
                receipts = {(row[1], row[2], tuple(row[3] or ())) for _, row in existing}
                if (
                    len(existing) != len(reservations)
                    or any(row[0] != item.payload_digest for item, row in existing)
                    or len(receipts) != 1
                    or None in next(iter(receipts))[:2]
                ):
                    raise IdempotencyConflictError("Reservation batch conflicts with prior commit")
                previous_stream, previous_version, previous_ids = next(iter(receipts))
                return CommitReceipt(previous_stream, previous_version, previous_ids)

            for index, event in enumerate(events, start=1):
                if event.stream_id != stream_id or event.stream_version != expected_version + index:
                    raise StaleVersionError("Event stream/version does not match contiguous commit batch")

            for reservation in reservations:
                cur.execute(
                    f"INSERT INTO {_AUDIT}.reservations "
                    "(scope_key, idempotency_key, payload_digest, command_id, status, outcome_payload) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (
                        reservation.scope_key,
                        reservation.idempotency_key,
                        reservation.payload_digest,
                        reservation.command_id,
                        reservation.status,
                        Jsonb(reservation.outcome_payload),
                    ),
                )

            cur.execute(
                f"INSERT INTO {_AUDIT}.streams (stream_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (stream_id,),
            )
            cur.execute(
                f"SELECT version FROM {_AUDIT}.streams WHERE stream_id = %s FOR UPDATE",
                (stream_id,),
            )
            current_version = cur.fetchone()[0]
            if current_version != expected_version:
                raise StaleVersionError(
                    f"Expected version {expected_version} for {stream_id}, got {current_version}"
                )
            for event in events:
                cur.execute(
                    f"INSERT INTO {_AUDIT}.events "
                    "(event_id, stream_id, stream_version, body) VALUES (%s, %s, %s, %s)",
                    (
                        event.event_id,
                        stream_id,
                        event.stream_version,
                        Jsonb(asdict(event)),
                    ),
                )
            for row in outbox_rows:
                cur.execute(
                    f"INSERT INTO {_AUDIT}.outbox "
                    "(id, event_id, destination, delivery_key, payload, status, "
                    "lease_until, fence, attempts, next_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        row.id,
                        row.event_id,
                        row.destination,
                        row.delivery_key,
                        Jsonb(row.payload),
                        row.status,
                        row.lease_until,
                        row.fence,
                        row.attempts,
                        row.next_at,
                    ),
                )
            new_version = expected_version + len(events)
            cur.execute(
                f"UPDATE {_AUDIT}.streams SET version = %s WHERE stream_id = %s",
                (new_version, stream_id),
            )
            receipt = CommitReceipt(stream_id, new_version, tuple(event.event_id for event in events))
            for reservation in reservations:
                cur.execute(
                    f"UPDATE {_AUDIT}.reservations SET commit_stream_id = %s, "
                    "commit_version = %s, commit_event_ids = %s "
                    "WHERE scope_key = %s AND idempotency_key = %s",
                    (
                        stream_id,
                        new_version,
                        Jsonb(list(receipt.committed_event_ids)),
                        reservation.scope_key,
                        reservation.idempotency_key,
                    ),
                )
            return receipt

    def claim_outbox(self, worker_id: str, lease_seconds: int) -> LeaseClaim | None:
        if not worker_id or lease_seconds <= 0:
            raise ValueError("worker_id and positive lease_seconds are required")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"UPDATE {_AUDIT}.outbox SET status = 'leased', worker_id = %s, "
                "lease_until = now() + make_interval(secs => %s), fence = fence + 1, "
                "attempts = attempts + 1 WHERE id = ("
                f"SELECT id FROM {_AUDIT}.outbox "
                "WHERE (status = 'pending' OR (status = 'leased' AND lease_until <= now())) "
                "AND (next_at IS NULL OR next_at <= now()) "
                "ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1) "
                "RETURNING id, event_id, destination, delivery_key, payload, status, "
                "lease_until, fence, attempts, next_at",
                (worker_id, lease_seconds),
            )
            row = cur.fetchone()
            if row is None:
                return None
            outbox = _outbox_from_row(row)
            return LeaseClaim(outbox.id, outbox.fence, outbox.lease_until or "", outbox)

    def ack_outbox(self, outbox_id: str, fence: int) -> bool:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"UPDATE {_AUDIT}.outbox SET status = 'acked' "
                "WHERE id = %s AND fence = %s AND status = 'leased' "
                "AND worker_id IS NOT NULL AND lease_until > now() RETURNING id",
                (outbox_id, fence),
            )
            return cur.fetchone() is not None

    def release_outbox(self, outbox_id: str, fence: int, next_at: str | None = None) -> bool:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"UPDATE {_AUDIT}.outbox SET status = 'pending', worker_id = NULL, "
                "lease_until = NULL, next_at = %s::timestamptz "
                "WHERE id = %s AND fence = %s AND status = 'leased' "
                "AND worker_id IS NOT NULL AND lease_until > now() RETURNING id",
                (next_at, outbox_id, fence),
            )
            return cur.fetchone() is not None

    def load_projection(self, incident_id: str) -> IncidentView | None:
        events = self.read(incident_id)
        if not events:
            return None
        if self._projector is None:
            raise RuntimeError("ProjectIncidentFn is required to load a persisted incident")
        return self._projector(events)
