"""Durable PostgreSQL and process-local memory Saga stores.

All persistence operations use short, bounded transactions that commit and close
before any external provider network call occurs.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from threading import RLock
from typing import Any

from psycopg.types.json import Jsonb

from backend.adapters.persistence._postgres import _connect
from backend.adapters.persistence.authorization import PostgresAuthorization
from backend.contracts import Actor, EventType


@dataclass(frozen=True)
class SagaRecord:
    saga_id: str
    incident_id: str
    run_id: str
    action_digest: str
    execution_mode: str
    status: str
    current_step: str
    kill_version: int = 0
    last_fence: int = 0
    cause_removed: bool | None = None
    deployment_synced: bool | None = None
    symptom_resolved: bool | None = None
    failure_reason: str | None = None


@dataclass(frozen=True)
class SagaStepRecord:
    saga_id: str
    step_index: int
    step_name: str
    effect_key: str
    status: str
    provider_ref: str | None = None
    receipt_json: dict[str, Any] | None = None
    failure_reason: str | None = None
    fence: int = 0
    attempts: int = 0


def _saga_from_row(row: tuple[Any, ...]) -> SagaRecord:
    return SagaRecord(
        saga_id=str(row[0]),
        incident_id=str(row[1]),
        run_id=str(row[2]),
        action_digest=str(row[3]),
        execution_mode=str(row[4]),
        status=str(row[5]),
        current_step=str(row[6]),
        kill_version=int(row[7]),
        last_fence=int(row[8]),
        cause_removed=row[9],
        deployment_synced=row[10],
        symptom_resolved=row[11],
        failure_reason=row[12],
    )


def _step_from_row(row: tuple[Any, ...]) -> SagaStepRecord:
    return SagaStepRecord(
        saga_id=str(row[0]),
        step_index=int(row[1]),
        step_name=str(row[2]),
        effect_key=str(row[3]),
        status=str(row[4]),
        provider_ref=row[5],
        receipt_json=dict(row[6]) if isinstance(row[6], dict) else row[6],
        failure_reason=row[7],
        fence=int(row[8]),
        attempts=int(row[9]),
    )


class PostgresSagaStore:
    """Short-transaction PostgreSQL persistence for Step 11 remediation Sagas."""

    durable = True

    def __init__(self, ledger: PostgresAuthorization | None = None) -> None:
        self._ledger = ledger or PostgresAuthorization()

    def _verify_fence(
        self, cur, outbox_id: str | None, fence: int | None, worker_id: str | None,
    ) -> bool:
        if outbox_id is None:
            return True
        cur.execute(
            "SELECT 1 FROM platform_audit.outbox "
            "WHERE id = %s AND fence = %s AND worker_id = %s "
            "AND status = 'leased' AND lease_until > now() FOR UPDATE",
            (outbox_id, fence, worker_id),
        )
        return cur.fetchone() is not None

    def create_or_load_saga(
        self,
        saga_id: str,
        incident_id: str,
        run_id: str,
        action_digest: str,
        execution_mode: str,
        *,
        kill_version: int = 0,
        fence: int = 0,
    ) -> SagaRecord:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO platform_audit.sagas "
                "(saga_id, incident_id, run_id, action_digest, execution_mode, "
                "status, current_step, kill_version, last_fence) "
                "VALUES (%s, %s, %s, %s, %s, 'running', 'preview', %s, %s) "
                "ON CONFLICT (saga_id) DO NOTHING",
                (saga_id, incident_id, run_id, action_digest, execution_mode,
                 kill_version, fence),
            )
            cur.execute(
                "SELECT saga_id, incident_id, run_id, action_digest, execution_mode, "
                "status, current_step, kill_version, last_fence, cause_removed, "
                "deployment_synced, symptom_resolved, failure_reason "
                "FROM platform_audit.sagas WHERE saga_id = %s",
                (saga_id,),
            )
            return _saga_from_row(cur.fetchone())

    def load_saga(self, saga_id: str) -> SagaRecord | None:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT saga_id, incident_id, run_id, action_digest, execution_mode, "
                "status, current_step, kill_version, last_fence, cause_removed, "
                "deployment_synced, symptom_resolved, failure_reason "
                "FROM platform_audit.sagas WHERE saga_id = %s",
                (saga_id,),
            )
            row = cur.fetchone()
            return _saga_from_row(row) if row is not None else None

    def list_steps(self, saga_id: str) -> tuple[SagaStepRecord, ...]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT saga_id, step_index, step_name, effect_key, status, "
                "provider_ref, receipt_json, failure_reason, fence, attempts "
                "FROM platform_audit.saga_steps WHERE saga_id = %s ORDER BY step_index ASC",
                (saga_id,),
            )
            return tuple(_step_from_row(row) for row in cur.fetchall())

    def get_step(self, saga_id: str, step_index: int) -> SagaStepRecord | None:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT saga_id, step_index, step_name, effect_key, status, "
                "provider_ref, receipt_json, failure_reason, fence, attempts "
                "FROM platform_audit.saga_steps WHERE saga_id = %s AND step_index = %s",
                (saga_id, step_index),
            )
            row = cur.fetchone()
            return _step_from_row(row) if row is not None else None

    def prepare_step(
        self,
        saga_id: str,
        step_index: int,
        step_name: str,
        effect_key: str,
        *,
        fence: int = 0,
        outbox_id: str | None = None,
        worker_id: str | None = None,
        admit: bool = True,
    ) -> tuple[bool, SagaStepRecord | None]:
        """Short transaction: verify fence, insert or load step, optionally mark admitted."""
        with _connect() as conn, conn.cursor() as cur:
            if not self._verify_fence(cur, outbox_id, fence, worker_id):
                return False, None
            cur.execute(
                "SELECT saga_id, step_index, step_name, effect_key, status, "
                "provider_ref, receipt_json, failure_reason, fence, attempts "
                "FROM platform_audit.saga_steps "
                "WHERE saga_id = %s AND step_index = %s FOR UPDATE",
                (saga_id, step_index),
            )
            existing = cur.fetchone()
            if existing is not None:
                step = _step_from_row(existing)
                if admit and step.status in ("pending", "admitted"):
                    cur.execute(
                        "UPDATE platform_audit.saga_steps "
                        "SET status = 'admitted', fence = %s, attempts = attempts + 1, "
                        "updated_at = now() WHERE saga_id = %s AND step_index = %s "
                        "RETURNING saga_id, step_index, step_name, effect_key, status, "
                        "provider_ref, receipt_json, failure_reason, fence, attempts",
                        (fence, saga_id, step_index),
                    )
                    step = _step_from_row(cur.fetchone())
                return True, step
            initial = "admitted" if admit else "pending"
            attempts = 1 if admit else 0
            cur.execute(
                "INSERT INTO platform_audit.saga_steps "
                "(saga_id, step_index, step_name, effect_key, status, fence, attempts) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "RETURNING saga_id, step_index, step_name, effect_key, status, "
                "provider_ref, receipt_json, failure_reason, fence, attempts",
                (saga_id, step_index, step_name, effect_key, initial, fence, attempts),
            )
            return True, _step_from_row(cur.fetchone())

    def record_step_outcome(
        self,
        saga_id: str,
        step_index: int,
        *,
        status: str,
        provider_ref: str | None = None,
        receipt_json: dict[str, Any] | None = None,
        failure_reason: str | None = None,
        fence: int = 0,
        outbox_id: str | None = None,
        worker_id: str | None = None,
        audit_event: tuple[str, str, Actor, EventType, dict[str, Any]] | None = None,
    ) -> bool:
        """Short transaction: verify fence, persist step receipt, optionally append audit event."""
        with _connect() as conn, conn.cursor() as cur:
            if not self._verify_fence(cur, outbox_id, fence, worker_id):
                return False
            cur.execute(
                "UPDATE platform_audit.saga_steps "
                "SET status = %s, provider_ref = COALESCE(%s, provider_ref), "
                "receipt_json = COALESCE(%s, receipt_json), failure_reason = %s, "
                "fence = %s, updated_at = now() "
                "WHERE saga_id = %s AND step_index = %s",
                (status, provider_ref, Jsonb(receipt_json) if receipt_json is not None else None,
                 failure_reason, fence, saga_id, step_index),
            )
            if audit_event is not None:
                incident_id, run_id, actor, event_type, payload = audit_event
                if incident_id:
                    self._ledger._append(cur, incident_id, run_id, actor, event_type, payload)
            return True

    def update_saga(
        self,
        saga_id: str,
        *,
        status: str,
        current_step: str | None = None,
        kill_version: int | None = None,
        fence: int | None = None,
        cause_removed: bool | None = None,
        deployment_synced: bool | None = None,
        symptom_resolved: bool | None = None,
        failure_reason: str | None = None,
        outbox_id: str | None = None,
        worker_id: str | None = None,
        audit_event: tuple[str, str, Actor, EventType, dict[str, Any]] | None = None,
    ) -> bool:
        with _connect() as conn, conn.cursor() as cur:
            if not self._verify_fence(cur, outbox_id, fence, worker_id):
                return False
            cur.execute(
                "UPDATE platform_audit.sagas SET "
                "status = %s, "
                "current_step = COALESCE(%s, current_step), "
                "kill_version = COALESCE(%s, kill_version), "
                "last_fence = COALESCE(%s, last_fence), "
                "cause_removed = COALESCE(%s, cause_removed), "
                "deployment_synced = COALESCE(%s, deployment_synced), "
                "symptom_resolved = COALESCE(%s, symptom_resolved), "
                "failure_reason = %s, "
                "updated_at = now() "
                "WHERE saga_id = %s",
                (status, current_step, kill_version, fence,
                 cause_removed, deployment_synced, symptom_resolved, failure_reason, saga_id),
            )
            if audit_event is not None:
                incident_id, run_id, actor, event_type, payload = audit_event
                if incident_id:
                    self._ledger._append(cur, incident_id, run_id, actor, event_type, payload)
            return True


class MemorySagaStore:
    """Process-local non-durable Saga store for Docker-free unit testing."""

    durable = False

    def __init__(self) -> None:
        self._lock = RLock()
        self._sagas: dict[str, SagaRecord] = {}
        self._steps: dict[tuple[str, int], SagaStepRecord] = {}
        self.events: list[dict[str, Any]] = []

    def create_or_load_saga(
        self,
        saga_id: str,
        incident_id: str,
        run_id: str,
        action_digest: str,
        execution_mode: str,
        *,
        kill_version: int = 0,
        fence: int = 0,
    ) -> SagaRecord:
        with self._lock:
            if saga_id not in self._sagas:
                self._sagas[saga_id] = SagaRecord(
                    saga_id, incident_id, run_id, action_digest, execution_mode,
                    "running", "preview", kill_version, fence,
                )
            return self._sagas[saga_id]

    def load_saga(self, saga_id: str) -> SagaRecord | None:
        with self._lock:
            return self._sagas.get(saga_id)

    def list_steps(self, saga_id: str) -> tuple[SagaStepRecord, ...]:
        with self._lock:
            items = [s for (sid, _), s in self._steps.items() if sid == saga_id]
            return tuple(sorted(items, key=lambda item: item.step_index))

    def get_step(self, saga_id: str, step_index: int) -> SagaStepRecord | None:
        with self._lock:
            return self._steps.get((saga_id, step_index))

    def prepare_step(
        self,
        saga_id: str,
        step_index: int,
        step_name: str,
        effect_key: str,
        *,
        fence: int = 0,
        outbox_id: str | None = None,
        worker_id: str | None = None,
        admit: bool = True,
    ) -> tuple[bool, SagaStepRecord | None]:
        with self._lock:
            key = (saga_id, step_index)
            existing = self._steps.get(key)
            if existing is not None:
                if admit and existing.status in ("pending", "admitted"):
                    updated = SagaStepRecord(**{
                        **asdict(existing),
                        "status": "admitted",
                        "fence": fence,
                        "attempts": existing.attempts + 1,
                    })
                    self._steps[key] = updated
                    return True, updated
                return True, existing
            step = SagaStepRecord(
                saga_id, step_index, step_name, effect_key,
                "admitted" if admit else "pending",
                fence=fence, attempts=1 if admit else 0,
            )
            self._steps[key] = step
            return True, step

    def record_step_outcome(
        self,
        saga_id: str,
        step_index: int,
        *,
        status: str,
        provider_ref: str | None = None,
        receipt_json: dict[str, Any] | None = None,
        failure_reason: str | None = None,
        fence: int = 0,
        outbox_id: str | None = None,
        worker_id: str | None = None,
        audit_event: tuple[str, str, Actor, EventType, dict[str, Any]] | None = None,
    ) -> bool:
        with self._lock:
            key = (saga_id, step_index)
            cur = self._steps[key]
            self._steps[key] = SagaStepRecord(
                cur.saga_id, cur.step_index, cur.step_name, cur.effect_key, status,
                provider_ref if provider_ref is not None else cur.provider_ref,
                receipt_json if receipt_json is not None else cur.receipt_json,
                failure_reason, fence, cur.attempts,
            )
            if audit_event is not None:
                incident_id, run_id, actor, event_type, payload = audit_event
                self.events.append({
                    "incident_id": incident_id, "run_id": run_id, "actor": actor.subject,
                    "event_type": event_type.value, "payload": payload,
                    "recorded_at": datetime.now(UTC).isoformat(),
                })
            return True

    def update_saga(
        self,
        saga_id: str,
        *,
        status: str,
        current_step: str | None = None,
        kill_version: int | None = None,
        fence: int | None = None,
        cause_removed: bool | None = None,
        deployment_synced: bool | None = None,
        symptom_resolved: bool | None = None,
        failure_reason: str | None = None,
        outbox_id: str | None = None,
        worker_id: str | None = None,
        audit_event: tuple[str, str, Actor, EventType, dict[str, Any]] | None = None,
    ) -> bool:
        with self._lock:
            cur = self._sagas[saga_id]
            self._sagas[saga_id] = SagaRecord(
                cur.saga_id, cur.incident_id, cur.run_id, cur.action_digest, cur.execution_mode,
                status,
                current_step if current_step is not None else cur.current_step,
                kill_version if kill_version is not None else cur.kill_version,
                fence if fence is not None else cur.last_fence,
                cause_removed if cause_removed is not None else cur.cause_removed,
                deployment_synced if deployment_synced is not None else cur.deployment_synced,
                symptom_resolved if symptom_resolved is not None else cur.symptom_resolved,
                failure_reason,
            )
            if audit_event is not None:
                incident_id, run_id, actor, event_type, payload = audit_event
                self.events.append({
                    "incident_id": incident_id, "run_id": run_id, "actor": actor.subject,
                    "event_type": event_type.value, "payload": payload,
                    "recorded_at": datetime.now(UTC).isoformat(),
                })
            return True
