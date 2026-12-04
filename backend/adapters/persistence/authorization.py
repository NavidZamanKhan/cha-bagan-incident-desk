"""Atomic PostgreSQL safety state and a fail-closed memory development ledger."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from threading import RLock
from typing import Any
from uuid import uuid4

from psycopg.types.json import Jsonb

from backend.adapters.persistence._postgres import _connect
from backend.contracts import (
    Actor,
    ActorRole,
    CommandRequest,
    EventEnvelope,
    EventType,
    GuardOutcome,
    GuardTrace,
    LifecycleState,
    Outcome,
    ReceiptStatus,
    SafetySnapshot,
    canonical_payload_digest,
    is_legal_transition,
)


def _event(stream_id: str, version: int, run_id: str, actor: Actor,
           kind: EventType, payload: dict[str, Any]) -> EventEnvelope:
    now = datetime.now(UTC).isoformat()
    return EventEnvelope(
        event_id=f"evt-{uuid4()}", stream_id=stream_id, stream_version=version,
        event_type=kind, schema_version=1, occurred_at=now, recorded_at=now,
        actor=actor, entity_id=stream_id, correlation_id=f"cmd-{uuid4()}",
        run_id=run_id, payload=payload,
    )


class PostgresAuthorization:
    """Safety mutations serialize on the global control row before incident rows."""

    def _prior(self, cur, scope: str, key: str, digest: str) -> Outcome | None:
        cur.execute("SELECT payload_digest, outcome_payload FROM platform_audit.reservations "
                    "WHERE scope_key = %s AND idempotency_key = %s", (scope, key))
        row = cur.fetchone()
        if row is None:
            return None
        if row[0] != digest:
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                           error="IDEMPOTENCY_CONFLICT", replayed=True)
        return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED,
                       version=row[1]["version"], replayed=True)

    def _remember(self, cur, scope: str, key: str, digest: str, version: int) -> None:
        cur.execute("INSERT INTO platform_audit.reservations "
                    "(scope_key,idempotency_key,payload_digest,command_id,status,outcome_payload) "
                    "VALUES (%s,%s,%s,%s,'applied',%s)",
                    (scope, key, digest, f"cmd-{uuid4()}", Jsonb({"version": version})))

    def _append(self, cur, stream_id: str, run_id: str, actor: Actor,
                kind: EventType, payload: dict[str, Any]) -> int:
        cur.execute("INSERT INTO platform_audit.streams (stream_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (stream_id,))
        cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                    (stream_id,))
        version = cur.fetchone()[0] + 1
        event = _event(stream_id, version, run_id, actor, kind, payload)
        cur.execute("INSERT INTO platform_audit.events (event_id, stream_id, stream_version, body) "
                    "VALUES (%s, %s, %s, %s)",
                    (event.event_id, stream_id, version, Jsonb(asdict(event))))
        cur.execute("UPDATE platform_audit.streams SET version = %s WHERE stream_id = %s",
                    (version, stream_id))
        return version

    def kill(self, actor: Actor, enabled: bool, expected_version: int,
             idempotency_key: str = "", rationale: str = "") -> Outcome:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT kill_enabled, version FROM platform_audit.safety_control "
                        "WHERE id = true FOR UPDATE")
            current = cur.fetchone()
            digest = canonical_payload_digest({"enabled": enabled, "rationale": rationale})
            prior = self._prior(cur, "platform:kill", idempotency_key, digest)
            if prior is not None:
                return prior
            if current[1] != expected_version:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION", detail="Kill version changed")
            if not enabled and actor.role is not ActorRole.SRE_LEAD:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="FORBIDDEN", detail="SRE lead required to clear kill")
            cur.execute("UPDATE platform_audit.safety_control "
                        "SET kill_enabled = %s, version = version + 1 WHERE id = true",
                        (enabled,))
            self._append(cur, "platform:control", "platform", actor, EventType.CONTROL_CHANGED,
                         {"kill_enabled": enabled, "kill_version": current[1] + 1,
                          "rationale": rationale})
            self._remember(cur, "platform:kill", idempotency_key, digest, current[1] + 1)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=current[1] + 1)

    def decision(self, command: CommandRequest, actor: Actor, expected_version: int,
                 idempotency_key: str = "") -> Outcome:
        incident_id = command.incident_id or ""
        payload = command.payload
        decision = payload["decision"]
        digest = payload["action_digest"]
        plan_version = int(payload["plan_version"])
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true FOR UPDATE")
            scope = f"decision:{incident_id}"
            command_digest = canonical_payload_digest(payload)
            prior = self._prior(cur, scope, idempotency_key, command_digest)
            if prior is not None:
                return prior
            cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                        (incident_id,))
            row = cur.fetchone()
            if row is None:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="UNKNOWN_ENTITY", detail="Incident not found")
            if row[0] != expected_version:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION", detail="Incident version changed")
            if decision == "approve":
                cur.execute("SELECT 1 FROM platform_audit.events WHERE stream_id = %s "
                            "AND body->>'event_type' = 'plan_proposed' "
                            "AND body->'payload'->>'action_digest' = %s "
                            "AND (body->'payload'->>'plan_version')::bigint = %s LIMIT 1",
                            (incident_id, digest, plan_version))
                if cur.fetchone() is None:
                    return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                                   error="APPROVAL_REQUIRED", detail="Matching plan unavailable")
            version = self._append(cur, incident_id, payload.get("run_id", ""), actor,
                                   EventType.APPROVAL_DECIDED if decision != "correct"
                                   else EventType.ATTRIBUTION_CORRECTED,
                                   {"decision": decision, "action_digest": digest,
                                    "plan_version": plan_version,
                                    "expected_version": expected_version,
                                    "rationale": payload.get("rationale", "")})
            cur.execute("INSERT INTO platform_audit.safety_decisions "
                        "(incident_id, action_digest, plan_version, approved_incident_version, "
                        "decision, actor_subject, expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (incident_id, action_digest) DO UPDATE SET "
                        "plan_version = EXCLUDED.plan_version, "
                        "approved_incident_version = EXCLUDED.approved_incident_version, "
                        "decision = EXCLUDED.decision, actor_subject = EXCLUDED.actor_subject, "
                        "expires_at = EXCLUDED.expires_at",
                        (incident_id, digest, plan_version, version, decision, actor.subject,
                         payload.get("expires_at")))
            self._remember(cur, scope, idempotency_key, command_digest, version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=version)

    def control(self, command: CommandRequest, actor: Actor, expected_version: int,
                idempotency_key: str = "") -> Outcome:
        incident_id = command.incident_id or ""
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true FOR UPDATE")
            scope = f"control:{incident_id}"
            digest = canonical_payload_digest(command.payload)
            prior = self._prior(cur, scope, idempotency_key, digest)
            if prior is not None:
                return prior
            cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                        (incident_id,))
            row = cur.fetchone()
            if row is None or row[0] != expected_version:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION" if row else "UNKNOWN_ENTITY")
            version = self._append(cur, incident_id, command.run_id or "", actor,
                                   EventType.CONTROL_CHANGED,
                                   {"level": command.payload["level"],
                                    "expected_version": expected_version})
            self._remember(cur, scope, idempotency_key, digest, version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=version)

    def transition(self, command: CommandRequest, actor: Actor, expected_version: int,
                   idempotency_key: str = "") -> Outcome:
        incident_id = command.incident_id or ""
        destination = LifecycleState(command.payload["lifecycle"])
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true FOR UPDATE")
            scope = f"transition:{incident_id}"
            digest = canonical_payload_digest(command.payload)
            prior = self._prior(cur, scope, idempotency_key, digest)
            if prior is not None:
                return prior
            cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                        (incident_id,))
            row = cur.fetchone()
            if row is None or row[0] != expected_version:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION" if row else "UNKNOWN_ENTITY")
            cur.execute("SELECT body->'payload'->>'lifecycle' FROM platform_audit.events "
                        "WHERE stream_id = %s AND body->'payload' ? 'lifecycle' "
                        "ORDER BY stream_version DESC LIMIT 1", (incident_id,))
            previous = cur.fetchone()
            source = LifecycleState(previous[0]) if previous else LifecycleState.DETECTED
            if not is_legal_transition(source, destination):
                self._append(cur, incident_id, command.run_id or "", actor,
                             EventType.ACTION_REFUSED,
                             {"reason": "INVALID_TRANSITION", "from": source.value,
                              "to": destination.value})
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="INVALID_TRANSITION", version=row[0] + 1)
            version = self._append(cur, incident_id, command.run_id or "", actor,
                                   EventType.CONTROL_CHANGED,
                                   {"lifecycle": destination.value,
                                    "expected_version": expected_version})
            self._remember(cur, scope, idempotency_key, digest, version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=version)

    def reserve(self, command: CommandRequest, actor: Actor, expected_version: int,
                idempotency_key: str, guard: GuardTrace | None,
                authoritative_guard: bool, max_actions_per_hour: int,
                snapshot: SafetySnapshot | None = None) -> Outcome:
        incident_id = command.incident_id or ""
        digest = canonical_payload_digest(command.payload)
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT kill_enabled, version FROM platform_audit.safety_control "
                        "WHERE id = true FOR UPDATE")
            kill_enabled, kill_version = cur.fetchone()
            cur.execute("SELECT payload_digest, status, reason FROM platform_audit.action_admissions "
                        "WHERE incident_id = %s AND idempotency_key = %s",
                        (incident_id, idempotency_key))
            prior = cur.fetchone()
            if prior:
                if prior[0] != digest:
                    return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                                   error="IDEMPOTENCY_CONFLICT", detail="Key payload differs")
                return Outcome(f"cmd-{uuid4()}",
                               ReceiptStatus.PENDING if prior[1] == "reserved" else ReceiptStatus.REFUSED,
                               error=prior[2], replayed=True)
            cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                        (incident_id,))
            row = cur.fetchone()
            if row is None:
                reason = "UNKNOWN_ENTITY"
            elif row[0] != expected_version:
                reason = "STALE_VERSION"
            elif kill_enabled:
                reason = "KILL_SWITCH_ENABLED"
            elif not self._action_level_permits(cur, incident_id):
                reason = "AUTONOMY_LEVEL"
            elif not authoritative_guard or guard is None or guard.effective_decision is not GuardOutcome.PASS:
                reason = "SAFETY_GUARD_UNAVAILABLE"
            elif snapshot is None or snapshot.incident_version != row[0] or (
                snapshot.kill_version != kill_version or
                snapshot.kill_switch_enabled != kill_enabled or
                snapshot.actor != actor or
                snapshot.target != command.payload.get("target") or
                snapshot.target_revision != command.payload.get("target_revision")
            ):
                reason = "SAFETY_SNAPSHOT_STALE"
            elif not command.payload.get("evidence_refs"):
                reason = "EVIDENCE_MISSING"
            elif max_actions_per_hour <= 0:
                reason = "ACTION_BUDGET_EXHAUSTED"
            else:
                cur.execute("SELECT decision, approved_incident_version, expires_at "
                            "FROM platform_audit.safety_decisions "
                            "WHERE incident_id = %s AND action_digest = %s",
                            (incident_id, digest))
                approval = cur.fetchone()
                if not approval or approval[0] != "approve" or (
                    approval[2] is not None and approval[2] <= datetime.now(UTC)
                ):
                    reason = "APPROVAL_REQUIRED"
                else:
                    cur.execute("SELECT count(*) FROM platform_audit.events "
                                "WHERE stream_id = %s AND stream_version > %s "
                                "AND body->>'event_type' NOT IN ('action_refused','command_queued')",
                                (incident_id, approval[1]))
                    if cur.fetchone()[0]:
                        reason = "APPROVAL_REQUIRED"
                    else:
                        cur.execute("SELECT count(*) FROM platform_audit.action_admissions "
                                    "WHERE status = 'reserved' "
                                    "AND admitted_at > now() - interval '1 hour'")
                        reason = ("ACTION_BUDGET_EXHAUSTED"
                                  if cur.fetchone()[0] >= max_actions_per_hour else None)
            status = "refused" if reason else "reserved"
            cur.execute("INSERT INTO platform_audit.action_admissions "
                        "(incident_id, idempotency_key, payload_digest, status, reason) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (incident_id, idempotency_key, digest, status, reason))
            if row is not None:
                self._append(cur, incident_id, command.run_id or "", actor,
                             EventType.ACTION_REFUSED if reason else EventType.COMMAND_QUEUED,
                             {"reason": reason, "effect_reserved": not bool(reason),
                              "kill_version": kill_version,
                              "action_digest": digest, "external_execution": False})
            return Outcome(f"cmd-{uuid4()}",
                           ReceiptStatus.REFUSED if reason else ReceiptStatus.PENDING,
                           version=(row[0] + 1) if row is not None else None,
                           guard_trace=guard, error=reason,
                           detail="External remediation remains disabled")

    def _action_level_permits(self, cur, incident_id: str) -> bool:
        cur.execute("SELECT body->'payload'->>'level' FROM platform_audit.events "
                    "WHERE stream_id = %s AND body->>'event_type' = 'control_changed' "
                    "AND body->'payload' ? 'level' ORDER BY stream_version DESC LIMIT 1",
                    (incident_id,))
        row = cur.fetchone()
        return row is not None and row[0] in ("L2", "L3")


class MemoryAuthorization:
    """Ephemeral control records; effect reservation is always refused."""

    def __init__(self) -> None:
        self._lock = RLock()
        self.kill_enabled = True
        self.version = 0
        self._kill_keys: dict[str, tuple[str, int]] = {}

    def kill(self, actor: Actor, enabled: bool, expected_version: int,
             idempotency_key: str = "", rationale: str = "") -> Outcome:
        with self._lock:
            digest = canonical_payload_digest({"enabled": enabled, "rationale": rationale})
            prior = self._kill_keys.get(idempotency_key)
            if prior is not None:
                if prior[0] != digest:
                    return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                                   error="IDEMPOTENCY_CONFLICT", replayed=True)
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED,
                               version=prior[1], replayed=True)
            if expected_version != self.version:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION")
            if not enabled and actor.role is not ActorRole.SRE_LEAD:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="FORBIDDEN")
            self.kill_enabled = enabled
            self.version += 1
            self._kill_keys[idempotency_key] = (digest, self.version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=self.version)

    def decision(self, command: CommandRequest, actor: Actor, expected_version: int,
                 idempotency_key: str = "") -> Outcome:
        return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                       error="NON_DURABLE_MODE", detail="Approval is not durable")

    def control(self, command: CommandRequest, actor: Actor, expected_version: int,
                idempotency_key: str = "") -> Outcome:
        return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                       error="NON_DURABLE_MODE", detail="Autonomy control is not durable")

    def transition(self, command: CommandRequest, actor: Actor, expected_version: int,
                   idempotency_key: str = "") -> Outcome:
        return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                       error="NON_DURABLE_MODE", detail="Lifecycle mutation is not durable")

    def reserve(self, command: CommandRequest, actor: Actor, expected_version: int,
                idempotency_key: str, guard: GuardTrace | None,
                authoritative_guard: bool, max_actions_per_hour: int,
                snapshot: SafetySnapshot | None = None) -> Outcome:
        return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                       error="NON_DURABLE_MODE", detail="Real effects are disabled in memory mode")
