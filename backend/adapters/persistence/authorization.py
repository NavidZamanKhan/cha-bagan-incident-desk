"""Atomic PostgreSQL safety state and a fail-closed memory development ledger."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from threading import RLock
from typing import Any, Literal
from uuid import uuid4

from psycopg.types.json import Jsonb

from backend.adapters.persistence._postgres import _connect
from backend.contracts import (
    Actor,
    ActorRole,
    AutonomyLevel,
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


def _normalize_expires_at(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value)
    else:
        raise TypeError("expires_at must be an ISO-8601 timestamp")
    if parsed.tzinfo is None:
        raise ValueError("expires_at must include a timezone")
    return parsed.astimezone(UTC).isoformat()


def _approved_plan_action_digests(payload: dict[str, Any]) -> tuple[str, ...]:
    """Bind a canonical plan approval to exact ActionRequest payloads only."""
    actions = payload.get("actions")
    plan = payload.get("plan")
    revision = payload.get("target_revision")
    if (not isinstance(actions, list) or not actions or not isinstance(plan, dict)
            or not isinstance(revision, str) or not revision
            or payload.get("snapshot_target") is None
            or payload.get("action_digest") != canonical_payload_digest(actions)
            or plan.get("actions") != actions
            or plan.get("plan_id") != payload.get("plan_id")
            or plan.get("version") != payload.get("plan_version")):
        return ()
    result: list[str] = []
    for action in actions:
        if (not isinstance(action, dict)
                or action.get("target") != payload["snapshot_target"]
                or not isinstance(action.get("args"), dict)
                or not isinstance(action.get("evidence_refs"), list)
                or not action.get("evidence_refs")):
            continue
        request = {
            "plan_id": payload["plan_id"],
            "plan_version": payload["plan_version"],
            "action_id": action.get("id"),
            "target": action["target"],
            "operation": action.get("operation"),
            "args": action["args"],
            "target_revision": revision,
            "policy_version": plan.get("policy_version"),
            "evidence_refs": action["evidence_refs"],
        }
        if all(request.get(key) for key in ("action_id", "operation", "policy_version")):
            result.append(canonical_payload_digest(request))
    return tuple(dict.fromkeys(result))


_SIMULATED_DESTINATION = "remediation:simulated"

# Only domain/plan/evidence/policy/control changes invalidate an existing approval.
# Internal worker progress, queuing, execution, and refusal events never invalidate it.
_APPROVAL_INVALIDATING_EVENTS = [
    "plan_proposed",
    "plan_edited",
    "evidence_linked",
    "cause_attributed",
    "attribution_corrected",
    "approval_decided",
    "control_changed",
    "incident_resolved",
    "incident_escalated",
    "incident_reopened",
]


def make_effect_key(incident_id: str, action_digest: str, idempotency_key: str) -> str:
    """Collision-resistant effect key incorporating full incident scope, action digest, and command key."""
    return "eff-" + canonical_payload_digest({
        "incident_id": incident_id,
        "action_digest": action_digest,
        "idempotency_key": idempotency_key,
    })


@dataclass(frozen=True)
class OutboxAdmission:
    """Atomic pre-execution admission or reconciliation decision for a leased outbox row."""

    outcome: Literal["admitted", "reconcile_existing", "refused", "stale_lease"]
    outbox_id: str
    incident_id: str = ""
    run_id: str = ""
    effect_key: str = ""
    action_digest: str = ""
    kill_enabled: bool = True
    kill_version: int = 0
    attempts: int = 0
    reason: str | None = None
    command_payload: dict[str, Any] | None = None
    actor: Actor | None = None
    correlation_id: str | None = None
    traceparent: str | None = None


_correlation_id_fn: Callable[[], str | None] = lambda: None
_trace_id_fn: Callable[[], str | None] = lambda: None
_traceparent_fn: Callable[[], str | None] = lambda: None


def configure_trace_hooks(
    correlation_id_fn: Callable[[], str | None],
    trace_id_fn: Callable[[], str | None],
    traceparent_fn: Callable[[], str | None],
) -> None:
    """Wire application/telemetry trace getters without cross-adapter imports."""
    global _correlation_id_fn, _trace_id_fn, _traceparent_fn
    _correlation_id_fn = correlation_id_fn
    _trace_id_fn = trace_id_fn
    _traceparent_fn = traceparent_fn


def _event(stream_id: str, version: int, run_id: str, actor: Actor,
           kind: EventType, payload: dict[str, Any]) -> EventEnvelope:
    now = datetime.now(UTC).isoformat()
    return EventEnvelope(
        event_id=f"evt-{uuid4()}", stream_id=stream_id, stream_version=version,
        event_type=kind, schema_version=1, occurred_at=now, recorded_at=now,
        actor=actor, entity_id=stream_id,
        correlation_id=_correlation_id_fn() or f"cmd-{uuid4()}",
        run_id=run_id, payload={**payload, "trace_id": _trace_id_fn()},
    )


class PostgresAuthorization:
    """Safety mutations serialize on the global control row before incident rows."""

    def get_kill_state(self) -> dict[str, Any]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT kill_enabled, version FROM platform_audit.safety_control WHERE id = true")
            row = cur.fetchone()
            return {"kill_enabled": bool(row[0]), "version": int(row[1])}

    def _audit_refusal(
        self, cur, incident_id: str | None, command_type: str, actor: Actor,
        idempotency_key: str, reason: str, detail: str | None = None,
    ) -> None:
        cur.execute(
            "INSERT INTO platform_audit.refusal_audit "
            "(incident_id, command_type, actor_subject, idempotency_key, reason, detail) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (incident_id, command_type, actor.subject, idempotency_key, reason, detail),
        )

    def _resolve_run_id(self, cur, incident_id: str, provided: str | None) -> str:
        if provided:
            return provided
        cur.execute(
            "SELECT body->>'run_id' FROM platform_audit.events "
            "WHERE stream_id = %s ORDER BY stream_version ASC LIMIT 1",
            (incident_id,),
        )
        row = cur.fetchone()
        return row[0] if row and row[0] else ""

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

    def _remember(self, cur, scope: str, key: str, digest: str, version: int,
                  command_id: str | None = None) -> None:
        cur.execute("INSERT INTO platform_audit.reservations "
                    "(scope_key,idempotency_key,payload_digest,command_id,status,outcome_payload) "
                    "VALUES (%s,%s,%s,%s,'applied',%s)",
                    (scope, key, digest, command_id or f"cmd-{uuid4()}", Jsonb({"version": version})))

    def _append_with_id(self, cur, stream_id: str, run_id: str, actor: Actor,
                        kind: EventType, payload: dict[str, Any],
                        evidence_refs: tuple[str, ...] = ()) -> tuple[int, str]:
        cur.execute("INSERT INTO platform_audit.streams (stream_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (stream_id,))
        cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                    (stream_id,))
        version = cur.fetchone()[0] + 1
        event = _event(stream_id, version, run_id, actor, kind, payload)
        if evidence_refs:
            event = replace(event, evidence_refs=evidence_refs)
        cur.execute("INSERT INTO platform_audit.events (event_id, stream_id, stream_version, body) "
                    "VALUES (%s, %s, %s, %s)",
                    (event.event_id, stream_id, version, Jsonb(asdict(event))))
        cur.execute("UPDATE platform_audit.streams SET version = %s WHERE stream_id = %s",
                    (version, stream_id))
        return version, event.event_id

    def _append(self, cur, stream_id: str, run_id: str, actor: Actor,
                kind: EventType, payload: dict[str, Any]) -> int:
        version, _ = self._append_with_id(cur, stream_id, run_id, actor, kind, payload)
        return version

    def record_correction(
        self, command: CommandRequest, actor: Actor, expected_version: int,
        idempotency_key: str,
    ) -> Outcome:
        """Append an approved human correction to the incident's existing audit stream."""
        incident_id = command.incident_id or ""
        payload = command.payload
        digest = canonical_payload_digest(payload)
        with _connect() as conn, conn.cursor() as cur:
            scope_key = f"correction:{incident_id}"
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        (f"{len(scope_key)}:{scope_key}:{idempotency_key}",))
            cur.execute("SELECT payload_digest, command_id, outcome_payload "
                        "FROM platform_audit.reservations "
                        "WHERE scope_key = %s AND idempotency_key = %s",
                        (scope_key, idempotency_key))
            prior = cur.fetchone()
            if prior is not None:
                if prior[0] != digest:
                    return Outcome(prior[1], ReceiptStatus.REFUSED,
                                   error="IDEMPOTENCY_CONFLICT", replayed=True)
                return Outcome(prior[1], ReceiptStatus.APPLIED,
                               version=prior[2]["version"], replayed=True)
            cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                        (incident_id,))
            row = cur.fetchone()
            if row is None:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="UNKNOWN_ENTITY")
            if row[0] != expected_version:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="STALE_VERSION")
            now = datetime.now(UTC).isoformat()
            refs = tuple(payload["evidence_refs"])
            correction = {
                "id": f"corr-{uuid4()}", "scope": payload["scope"],
                "proposal_ref": payload["proposal_ref"],
                "before": payload["before"], "after": payload["after"],
                "evidence_refs": list(refs), "reviewer": actor.subject,
                "rationale": payload["rationale"].strip(),
                "feature_signature": payload["feature_signature"].strip(),
                "version": row[0] + 1, "valid_from": now,
                "supersedes": payload.get("supersedes"),
            }
            run_id = self._resolve_run_id(cur, incident_id, command.run_id)
            version, _ = self._append_with_id(
                cur, incident_id, run_id, actor, EventType.ATTRIBUTION_CORRECTED,
                correction, refs,
            )
            command_id = f"cmd-{uuid4()}"
            self._remember(cur, scope_key, idempotency_key, digest, version, command_id)
            return Outcome(command_id, ReceiptStatus.APPLIED, version=version)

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
                self._audit_refusal(cur, None, "kill", actor, idempotency_key,
                                    "STALE_VERSION", "Kill version changed")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION", detail="Kill version changed")
            if not enabled and actor.role is not ActorRole.SRE_LEAD:
                self._audit_refusal(cur, None, "kill", actor, idempotency_key,
                                    "FORBIDDEN", "SRE lead required to clear kill")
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
        try:
            expires_at = _normalize_expires_at(payload.get("expires_at"))
        except (TypeError, ValueError) as exc:
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                           error="INVALID_FIELD", detail=str(exc))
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
                self._audit_refusal(cur, incident_id, "decision", actor, idempotency_key,
                                    "UNKNOWN_ENTITY", "Incident not found")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="UNKNOWN_ENTITY", detail="Incident not found")
            if row[0] != expected_version:
                self._audit_refusal(cur, incident_id, "decision", actor, idempotency_key,
                                    "STALE_VERSION", "Incident version changed")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION", detail="Incident version changed")
            if decision == "approve":
                cur.execute("SELECT body->'payload' FROM platform_audit.events WHERE stream_id = %s "
                            "AND body->>'event_type' = 'plan_proposed' "
                            "AND body->'payload'->>'action_digest' = %s "
                            "AND (body->'payload'->>'plan_version')::bigint = %s "
                            "ORDER BY stream_version DESC LIMIT 1",
                            (incident_id, digest, plan_version))
                plan_row = cur.fetchone()
                if plan_row is None:
                    self._audit_refusal(cur, incident_id, "decision", actor, idempotency_key,
                                        "APPROVAL_REQUIRED", "Matching plan unavailable")
                    return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                                   error="APPROVAL_REQUIRED", detail="Matching plan unavailable")
            event_type = (EventType.ATTRIBUTION_CORRECTED if decision == "correct"
                          else EventType.PLAN_EDITED if decision == "edit"
                          else EventType.APPROVAL_DECIDED)
            run_id = self._resolve_run_id(cur, incident_id, command.run_id or payload.get("run_id"))
            version = self._append(cur, incident_id, run_id, actor, event_type,
                                   {"decision": decision, "action_digest": digest,
                                    "plan_version": plan_version,
                                    "expected_version": expected_version,
                                    "rationale": payload.get("rationale", "")})
            if decision != "approve":
                cur.execute("UPDATE platform_audit.safety_decisions SET decision = 'invalidated' "
                            "WHERE incident_id = %s AND decision = 'approve'",
                            (incident_id,))
            cur.execute("INSERT INTO platform_audit.safety_decisions "
                        "(incident_id, action_digest, plan_version, approved_incident_version, "
                        "decision, actor_subject, expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (incident_id, action_digest) DO UPDATE SET "
                        "plan_version = EXCLUDED.plan_version, "
                        "approved_incident_version = EXCLUDED.approved_incident_version, "
                        "decision = EXCLUDED.decision, actor_subject = EXCLUDED.actor_subject, "
                        "expires_at = EXCLUDED.expires_at",
                        (incident_id, digest, plan_version, version, decision, actor.subject,
                         expires_at))
            if decision == "approve":
                for action_digest in _approved_plan_action_digests(plan_row[0]):
                    cur.execute("INSERT INTO platform_audit.safety_decisions "
                                "(incident_id, action_digest, plan_version, approved_incident_version, "
                                "decision, actor_subject, expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                                "ON CONFLICT (incident_id, action_digest) DO UPDATE SET "
                                "plan_version = EXCLUDED.plan_version, "
                                "approved_incident_version = EXCLUDED.approved_incident_version, "
                                "decision = EXCLUDED.decision, actor_subject = EXCLUDED.actor_subject, "
                                "expires_at = EXCLUDED.expires_at",
                                (incident_id, action_digest, plan_version, version,
                                 decision, actor.subject, expires_at))
            self._remember(cur, scope, idempotency_key, command_digest, version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=version)

    def control(self, command: CommandRequest, actor: Actor, expected_version: int,
                idempotency_key: str = "") -> Outcome:
        incident_id = command.incident_id or ""
        level = AutonomyLevel(command.payload["level"])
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
                err = "STALE_VERSION" if row else "UNKNOWN_ENTITY"
                self._audit_refusal(cur, incident_id, "control", actor, idempotency_key, err)
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error=err)
            if level is AutonomyLevel.L3 and actor.role is not ActorRole.SRE_LEAD:
                self._audit_refusal(cur, incident_id, "control", actor, idempotency_key,
                                    "FORBIDDEN", "SRE lead required for L3 autonomy")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="FORBIDDEN", detail="SRE lead required for L3 autonomy")
            run_id = self._resolve_run_id(cur, incident_id, command.run_id)
            version = self._append(cur, incident_id, run_id, actor,
                                   EventType.CONTROL_CHANGED,
                                   {"level": level.value,
                                    "expected_version": expected_version})
            self._remember(cur, scope, idempotency_key, digest, version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=version)

    def _check_lifecycle_precondition(
        self, cur, incident_id: str, source: LifecycleState, destination: LifecycleState,
        payload: dict[str, Any],
    ) -> str | None:
        if destination is LifecycleState.PLANNING:
            cur.execute(
                "SELECT 1 FROM platform_audit.events WHERE stream_id = %s "
                "AND body->>'event_type' IN ('cause_attributed', 'attribution_corrected') "
                "AND body->'payload'->'learning_only' IS DISTINCT FROM 'true'::jsonb LIMIT 1",
                (incident_id,),
            )
            if cur.fetchone() is None:
                return "APPROVAL_REQUIRED"
        elif destination is LifecycleState.EXECUTING:
            cur.execute(
                "SELECT 1 FROM platform_audit.safety_decisions "
                "WHERE incident_id = %s AND decision = 'approve' LIMIT 1",
                (incident_id,),
            )
            if cur.fetchone() is None:
                return "APPROVAL_REQUIRED"
        elif destination is LifecycleState.VERIFYING:
            cur.execute(
                "SELECT 1 FROM platform_audit.events WHERE stream_id = %s "
                "AND body->>'event_type' IN ('action_executed', 'saga_step_completed') LIMIT 1",
                (incident_id,),
            )
            if cur.fetchone() is None:
                return "INVALID_TRANSITION"
        elif destination is LifecycleState.RESOLVED:
            return "VERIFICATION_REQUIRED"  # Resolution requires close_incident's provenance check.
        if (
            (source is LifecycleState.RESOLVED and destination is LifecycleState.ATTRIBUTING)
            or (source is LifecycleState.ESCALATED and destination is LifecycleState.PLANNING)
        ) and not str(payload.get("rationale", "")).strip():
            return "INVALID_FIELD"
        return None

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
                err = "STALE_VERSION" if row else "UNKNOWN_ENTITY"
                self._audit_refusal(cur, incident_id, "transition", actor, idempotency_key, err)
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error=err)
            run_id = self._resolve_run_id(cur, incident_id, command.run_id)
            cur.execute("SELECT body->'payload'->>'lifecycle' FROM platform_audit.events "
                        "WHERE stream_id = %s AND body->'payload' ? 'lifecycle' "
                        "ORDER BY stream_version DESC LIMIT 1", (incident_id,))
            previous = cur.fetchone()
            source = LifecycleState(previous[0]) if previous else LifecycleState.DETECTED
            if not is_legal_transition(source, destination):
                self._audit_refusal(cur, incident_id, "transition", actor, idempotency_key,
                                    "INVALID_TRANSITION", f"{source.value}->{destination.value}")
                self._append(cur, incident_id, run_id, actor,
                             EventType.ACTION_REFUSED,
                             {"reason": "INVALID_TRANSITION", "from": source.value,
                              "to": destination.value})
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="INVALID_TRANSITION", version=row[0] + 1)
            precondition_err = self._check_lifecycle_precondition(
                cur, incident_id, source, destination, command.payload,
            )
            if precondition_err is not None:
                self._audit_refusal(cur, incident_id, "transition", actor, idempotency_key,
                                    precondition_err, f"{source.value}->{destination.value}")
                self._append(cur, incident_id, run_id, actor,
                             EventType.ACTION_REFUSED,
                             {"reason": precondition_err, "from": source.value,
                              "to": destination.value})
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error=precondition_err, version=row[0] + 1)
            event_type = (
                EventType.INCIDENT_RESOLVED if destination is LifecycleState.RESOLVED
                else EventType.INCIDENT_ESCALATED if destination is LifecycleState.ESCALATED
                else EventType.INCIDENT_REOPENED
                if (source is LifecycleState.RESOLVED and destination is LifecycleState.ATTRIBUTING)
                else EventType.CONTROL_CHANGED
            )
            version = self._append(cur, incident_id, run_id, actor,
                                   event_type,
                                   {"lifecycle": destination.value,
                                    "expected_version": expected_version,
                                    "rationale": command.payload.get("rationale", "")})
            self._remember(cur, scope, idempotency_key, digest, version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=version)

    def reserve(self, command: CommandRequest, actor: Actor, expected_version: int,
                idempotency_key: str, guard: GuardTrace | None,
                authoritative_guard: bool, max_actions_per_hour: int,
                snapshot: SafetySnapshot | None = None,
                l3_allowlisted: bool = False) -> Outcome:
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
                self._audit_refusal(cur, incident_id, "reserve_action", actor,
                                    idempotency_key, "UNKNOWN_ENTITY", "Incident not found")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="UNKNOWN_ENTITY", detail="Incident not found")
            if row[0] != expected_version:
                self._audit_refusal(cur, incident_id, "reserve_action", actor,
                                    idempotency_key, "STALE_VERSION", "Incident version changed")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION", detail="Incident version changed")
            level = self._autonomy_level(cur, incident_id)
            if kill_enabled:
                reason = "KILL_SWITCH_ENABLED"
            elif level in (AutonomyLevel.L0, AutonomyLevel.L1) or (
                level is AutonomyLevel.L3 and not l3_allowlisted
            ):
                reason = "AUTONOMY_LEVEL"
            elif guard is not None and guard.effective_decision is GuardOutcome.HOLD:
                reason = "SAFETY_HOLD"
            elif guard is not None and guard.effective_decision is GuardOutcome.REFUSE:
                reason = "SAFETY_REFUSED"
            elif not authoritative_guard or guard is None:
                reason = "SAFETY_GUARD_UNAVAILABLE"
            elif snapshot is None or snapshot.incident_version != row[0] or (
                snapshot.kill_version != kill_version or
                snapshot.kill_switch_enabled != kill_enabled or
                snapshot.actor != actor or
                snapshot.autonomy_level is not level or
                snapshot.target != command.payload.get("target") or
                snapshot.target_revision != command.payload.get("target_revision")
            ):
                reason = "SAFETY_SNAPSHOT_STALE"
            elif not command.payload.get("evidence_refs"):
                reason = "EVIDENCE_MISSING"
            elif max_actions_per_hour <= 0:
                reason = "ACTION_BUDGET_EXHAUSTED"
            else:
                cur.execute("SELECT decision, plan_version, approved_incident_version, expires_at "
                            "FROM platform_audit.safety_decisions "
                            "WHERE incident_id = %s AND action_digest = %s",
                            (incident_id, digest))
                approval = cur.fetchone()
                req_plan_version = command.payload.get("plan_version")
                if not approval or approval[0] != "approve" or (
                    req_plan_version is not None and int(approval[1]) != int(req_plan_version)
                ) or (
                    approval[3] is not None and approval[3] <= datetime.now(UTC)
                ):
                    reason = "APPROVAL_REQUIRED"
                else:
                    cur.execute("SELECT count(*) FROM platform_audit.events "
                                "WHERE stream_id = %s AND stream_version > %s "
                                "AND body->>'event_type' = ANY(%s) "
                                "AND body->'payload'->'learning_only' IS DISTINCT FROM 'true'::jsonb",
                                (incident_id, approval[2], _APPROVAL_INVALIDATING_EVENTS))
                    if cur.fetchone()[0]:
                        reason = "APPROVAL_REQUIRED"
                    else:
                        cur.execute("SELECT count(*) FROM platform_audit.action_admissions "
                                    "WHERE status = 'reserved' "
                                    "AND admitted_at > now() - interval '1 hour'")
                        reason = ("ACTION_BUDGET_EXHAUSTED"
                                  if cur.fetchone()[0] >= max_actions_per_hour else None)
            status = "refused" if reason else "reserved"
            effect_key = make_effect_key(incident_id, digest, idempotency_key)
            cur.execute("INSERT INTO platform_audit.action_admissions "
                        "(incident_id, idempotency_key, payload_digest, status, reason) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (incident_id, idempotency_key, digest, status, reason))
            if reason is not None:
                self._audit_refusal(cur, incident_id, "reserve_action", actor,
                                    idempotency_key, reason,
                                    str([g.reason_code for g in guard.guards]) if guard
                                    else "Guard unavailable")
            run_id = self._resolve_run_id(cur, incident_id, command.run_id)
            version, event_id = self._append_with_id(
                cur, incident_id, run_id, actor,
                EventType.ACTION_REFUSED if reason else EventType.COMMAND_QUEUED,
                {"reason": reason, "effect_reserved": not bool(reason),
                 "kill_version": kill_version,
                 "action_digest": digest, "effect_key": effect_key,
                 "guard_trace": asdict(guard) if guard else None,
                 "execution_mode": "simulated", "external_execution": False},
            )
            if reason is None:
                outbox_id = f"out-{uuid4()}"
                outbox_payload = {
                    "incident_id": incident_id,
                    "run_id": run_id,
                    "action_digest": digest,
                    "idempotency_key": idempotency_key,
                    "effect_key": effect_key,
                    "execution_mode": "simulated",
                    "real_remediation_permitted": False,
                    "command": command.payload,
                    "actor_subject": actor.subject,
                    "actor_role": actor.role.value,
                    "kill_version": kill_version,
                    "correlation_id": _correlation_id_fn(),
                    "traceparent": _traceparent_fn(),
                }
                cur.execute(
                    "INSERT INTO platform_audit.outbox "
                    "(id, event_id, destination, delivery_key, payload, status, fence, attempts) "
                    "VALUES (%s, %s, %s, %s, %s, 'pending', 0, 0)",
                    (outbox_id, event_id, _SIMULATED_DESTINATION, effect_key, Jsonb(outbox_payload)),
                )
                cur.execute(
                    "INSERT INTO platform_audit.outbox_executions "
                    "(outbox_id, incident_id, effect_key, execution_mode, status, attempts, last_fence) "
                    "VALUES (%s, %s, %s, 'simulated', 'queued', 0, 0)",
                    (outbox_id, incident_id, effect_key),
                )
            return Outcome(f"cmd-{uuid4()}",
                           ReceiptStatus.REFUSED if reason else ReceiptStatus.PENDING,
                           version=version,
                           guard_trace=guard, error=reason,
                           detail="External remediation remains disabled")

    def _autonomy_level(self, cur, incident_id: str) -> AutonomyLevel:
        cur.execute("SELECT body->'payload'->>'level' FROM platform_audit.events "
                    "WHERE stream_id = %s AND body->>'event_type' = 'control_changed' "
                    "AND body->'payload' ? 'level' ORDER BY stream_version DESC LIMIT 1",
                    (incident_id,))
        row = cur.fetchone()
        return AutonomyLevel(row[0]) if row else AutonomyLevel.L0

    def admit_outbox_execution(
        self, outbox_id: str, fence: int, worker_id: str, *, l3_allowlisted: bool = False,
    ) -> OutboxAdmission:
        """Atomically verify lease, fencing, kill-switch, and approval before effect admission."""
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT kill_enabled, version FROM platform_audit.safety_control "
                        "WHERE id = true FOR UPDATE")
            kill_enabled, kill_version = cur.fetchone()
            cur.execute(
                "SELECT destination, delivery_key, payload, status, fence, worker_id, attempts, "
                "(lease_until > now()) AS lease_valid "
                "FROM platform_audit.outbox WHERE id = %s FOR UPDATE",
                (outbox_id,),
            )
            ob = cur.fetchone()
            if (ob is None or ob[3] != "leased" or int(ob[4]) != fence
                    or ob[5] != worker_id or not ob[7]):
                return OutboxAdmission("stale_lease", outbox_id, kill_enabled=bool(kill_enabled),
                                       kill_version=int(kill_version))
            destination, delivery_key, payload, _status, _fence, _wid, attempts, _valid = ob
            incident_id = str(payload.get("incident_id", ""))
            run_id = str(payload.get("run_id", ""))
            action_digest = str(payload.get("action_digest", ""))
            idempotency_key = str(payload.get("idempotency_key", ""))
            effect_key = str(payload.get("effect_key") or delivery_key)
            command_payload = dict(payload.get("command") or {})
            actor = Actor(
                subject=str(payload.get("actor_subject", "worker")),
                role=ActorRole(payload.get("actor_role", ActorRole.SYSTEM.value)),
            )

            # Explicitly isolate simulated execution; real remediation remains disabled.
            if (destination != _SIMULATED_DESTINATION
                    or payload.get("execution_mode") != "simulated"
                    or payload.get("real_remediation_permitted") is True):
                reason = "REAL_REMEDIATION_DISABLED"
                cur.execute(
                    "UPDATE platform_audit.outbox SET status = 'acked' "
                    "WHERE id = %s AND fence = %s AND worker_id = %s",
                    (outbox_id, fence, worker_id),
                )
                self._audit_refusal(cur, incident_id or None, "worker_dispatch", actor,
                                    idempotency_key, reason, "Real external remediation is disabled")
                if incident_id:
                    self._append(cur, incident_id, run_id, actor, EventType.ACTION_REFUSED,
                                 {"reason": reason, "outbox_id": outbox_id, "fence": fence,
                                  "effect_key": effect_key, "external_execution": False})
                return OutboxAdmission("refused", outbox_id, incident_id, run_id, effect_key,
                                       action_digest, bool(kill_enabled), int(kill_version),
                                       int(attempts), reason, command_payload, actor,
                                       payload.get("correlation_id"), payload.get("traceparent"))

            cur.execute(
                "SELECT admitted_at, status FROM platform_audit.outbox_executions "
                "WHERE outbox_id = %s FOR UPDATE",
                (outbox_id,),
            )
            exec_row = cur.fetchone()
            if exec_row is None:
                cur.execute(
                    "INSERT INTO platform_audit.outbox_executions "
                    "(outbox_id, incident_id, effect_key, execution_mode, status, attempts, last_fence) "
                    "VALUES (%s, %s, %s, 'simulated', 'queued', %s, %s)",
                    (outbox_id, incident_id, effect_key, int(attempts), fence),
                )
                admitted_at = None
            else:
                admitted_at = exec_row[0]

            # Previously admitted effects MUST continue reconciling even when kill switch is enabled.
            if admitted_at is not None:
                cur.execute(
                    "UPDATE platform_audit.outbox_executions "
                    "SET attempts = %s, last_fence = %s, updated_at = now() WHERE outbox_id = %s",
                    (int(attempts), fence, outbox_id),
                )
                return OutboxAdmission("reconcile_existing", outbox_id, incident_id, run_id,
                                       effect_key, action_digest, bool(kill_enabled),
                                       int(kill_version), int(attempts), None,
                                       command_payload, actor,
                                       payload.get("correlation_id"), payload.get("traceparent"))

            # Lock incident stream and revalidate kill-switch, autonomy, and approval atomically.
            cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                        (incident_id,))
            stream_row = cur.fetchone()
            reason: str | None = None
            if stream_row is None:
                reason = "UNKNOWN_ENTITY"
            elif kill_enabled:
                reason = "KILL_SWITCH_ENABLED"
            else:
                level = self._autonomy_level(cur, incident_id)
                if level in (AutonomyLevel.L0, AutonomyLevel.L1) or (
                    level is AutonomyLevel.L3 and not l3_allowlisted
                ):
                    reason = "AUTONOMY_LEVEL"
                else:
                    cur.execute(
                        "SELECT decision, plan_version, approved_incident_version, expires_at "
                        "FROM platform_audit.safety_decisions "
                        "WHERE incident_id = %s AND action_digest = %s",
                        (incident_id, action_digest),
                    )
                    approval = cur.fetchone()
                    req_pv = command_payload.get("plan_version")
                    if not approval or approval[0] != "approve" or (
                        req_pv is not None and int(approval[1]) != int(req_pv)
                    ) or (approval[3] is not None and approval[3] <= datetime.now(UTC)):
                        reason = "APPROVAL_REQUIRED"
                    else:
                        cur.execute(
                            "SELECT count(*) FROM platform_audit.events "
                            "WHERE stream_id = %s AND stream_version > %s "
                            "AND body->>'event_type' = ANY(%s) "
                            "AND body->'payload'->'learning_only' IS DISTINCT FROM 'true'::jsonb",
                            (incident_id, approval[2], _APPROVAL_INVALIDATING_EVENTS),
                        )
                        if cur.fetchone()[0]:
                            reason = "APPROVAL_REQUIRED"

            if reason is not None:
                cur.execute(
                    "UPDATE platform_audit.outbox_executions "
                    "SET status = 'refused', attempts = %s, last_fence = %s, "
                    "failure_reason = %s, updated_at = now() WHERE outbox_id = %s",
                    (int(attempts), fence, reason, outbox_id),
                )
                cur.execute(
                    "UPDATE platform_audit.outbox SET status = 'acked' "
                    "WHERE id = %s AND fence = %s AND worker_id = %s",
                    (outbox_id, fence, worker_id),
                )
                self._audit_refusal(cur, incident_id or None, "worker_dispatch", actor,
                                    idempotency_key, reason, "Revalidation refused before admission")
                if stream_row is not None:
                    self._append(cur, incident_id, run_id, actor, EventType.ACTION_REFUSED,
                                 {"reason": reason, "outbox_id": outbox_id, "fence": fence,
                                  "effect_key": effect_key, "kill_version": int(kill_version),
                                  "simulated": True, "external_execution": False})
                return OutboxAdmission("refused", outbox_id, incident_id, run_id, effect_key,
                                       action_digest, bool(kill_enabled), int(kill_version),
                                       int(attempts), reason, command_payload, actor,
                                       payload.get("correlation_id"), payload.get("traceparent"))

            cur.execute(
                "UPDATE platform_audit.outbox_executions "
                "SET status = 'admitted', admitted_at = now(), attempts = %s, "
                "last_fence = %s, updated_at = now() WHERE outbox_id = %s",
                (int(attempts), fence, outbox_id),
            )
            return OutboxAdmission("admitted", outbox_id, incident_id, run_id, effect_key,
                                   action_digest, bool(kill_enabled), int(kill_version),
                                   int(attempts), None, command_payload, actor,
                                   payload.get("correlation_id"), payload.get("traceparent"))

    def complete_outbox_execution(
        self, outbox_id: str, fence: int, worker_id: str, *,
        incident_id: str, run_id: str, actor: Actor,
        final_status: str, event_type: EventType, event_payload: dict[str, Any],
        failure_reason: str | None = None, provider_ref: str | None = None,
        reconciled: bool = False, idempotency_key: str = "",
    ) -> bool:
        """Atomically ack fenced outbox row, update execution ledger, and append audit event."""
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE platform_audit.outbox SET status = 'acked' "
                "WHERE id = %s AND fence = %s AND worker_id = %s "
                "AND status = 'leased' AND lease_until > now() RETURNING id",
                (outbox_id, fence, worker_id),
            )
            if cur.fetchone() is None:
                return False
            cur.execute(
                "UPDATE platform_audit.outbox_executions "
                "SET status = %s, last_fence = %s, failure_reason = %s, provider_ref = %s, "
                "reconciled_at = CASE WHEN %s THEN now() ELSE reconciled_at END, "
                "updated_at = now() WHERE outbox_id = %s",
                (final_status, fence, failure_reason, provider_ref, reconciled, outbox_id),
            )
            if final_status in ("refused", "failed", "ambiguous"):
                self._audit_refusal(cur, incident_id or None, "worker_execution", actor,
                                    idempotency_key, failure_reason or final_status,
                                    event_payload.get("detail"))
            if incident_id:
                self._append(cur, incident_id, run_id, actor, event_type, event_payload)
            return True

    def retry_outbox_execution(
        self, outbox_id: str, fence: int, worker_id: str, *,
        next_at: str, failure_reason: str, reset_admitted: bool = False,
    ) -> bool:
        """Atomically release fenced outbox row with backoff and update execution ledger."""
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE platform_audit.outbox SET status = 'pending', worker_id = NULL, "
                "lease_until = NULL, next_at = %s::timestamptz "
                "WHERE id = %s AND fence = %s AND worker_id = %s "
                "AND status = 'leased' AND lease_until > now() RETURNING id",
                (next_at, outbox_id, fence, worker_id),
            )
            if cur.fetchone() is None:
                return False
            cur.execute(
                "UPDATE platform_audit.outbox_executions "
                "SET status = 'retry_scheduled', last_fence = %s, failure_reason = %s, "
                "admitted_at = CASE WHEN %s THEN NULL ELSE admitted_at END, "
                "updated_at = now() WHERE outbox_id = %s",
                (fence, failure_reason, reset_admitted, outbox_id),
            )
            return True

    def record_worker_heartbeat(
        self, worker_id: str, *, status: str = "running",
        processed_delta: int = 0, failed_delta: int = 0, last_error: str | None = None,
    ) -> None:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO platform_audit.worker_heartbeats "
                "(worker_id, status, processed_count, failed_count, last_error) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (worker_id) DO UPDATE SET "
                "last_heartbeat_at = now(), status = EXCLUDED.status, "
                "processed_count = platform_audit.worker_heartbeats.processed_count + %s, "
                "failed_count = platform_audit.worker_heartbeats.failed_count + %s, "
                "last_error = COALESCE(EXCLUDED.last_error, platform_audit.worker_heartbeats.last_error)",
                (worker_id, status, processed_delta, failed_delta, last_error,
                 processed_delta, failed_delta),
            )

    def get_worker_health(self, stale_after_seconds: int = 30) -> dict[str, Any]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT "
                "count(*) FILTER (WHERE status = 'running' "
                "  AND last_heartbeat_at > now() - make_interval(secs => %s)), "
                "count(*) FILTER (WHERE status = 'running' "
                "  AND last_heartbeat_at <= now() - make_interval(secs => %s)), "
                "count(*) "
                "FROM platform_audit.worker_heartbeats",
                (stale_after_seconds, stale_after_seconds),
            )
            active, stale, total = (int(v) for v in cur.fetchone())
            cur.execute(
                "SELECT worker_id FROM platform_audit.worker_heartbeats "
                "WHERE status = 'running' "
                "AND last_heartbeat_at <= now() - make_interval(secs => %s) "
                "ORDER BY last_heartbeat_at ASC",
                (stale_after_seconds,),
            )
            stale_worker_ids = [str(row[0]) for row in cur.fetchall()]
            cur.execute(
                "SELECT "
                "count(*) FILTER (WHERE status = 'pending'), "
                "count(*) FILTER (WHERE status = 'leased') "
                "FROM platform_audit.outbox",
            )
            pending, leased = (int(v) for v in cur.fetchone())
            cur.execute(
                "SELECT id, EXTRACT(EPOCH FROM (now() - created_at)) "
                "FROM platform_audit.outbox "
                "WHERE status IN ('pending', 'leased') "
                "ORDER BY created_at ASC LIMIT 1",
            )
            oldest_row = cur.fetchone()
            oldest_outbox_id = str(oldest_row[0]) if oldest_row else None
            oldest_outbox_age = max(0.0, float(oldest_row[1])) if oldest_row else None
            cur.execute(
                "SELECT "
                "count(*) FILTER (WHERE status = 'failed'), "
                "count(*) FILTER (WHERE status = 'ambiguous') "
                "FROM platform_audit.outbox_executions",
            )
            failed, ambiguous = (int(v) for v in cur.fetchone())
        worker_status = ("healthy" if active > 0 else "stale" if stale > 0 else "none")
        return {
            "worker_status": worker_status,
            "workers_active": active,
            "workers_stale": stale,
            "workers_total": total,
            "stale_worker_ids": stale_worker_ids,
            "outbox_pending": pending,
            "outbox_leased": leased,
            "oldest_outbox_id": oldest_outbox_id,
            "oldest_outbox_age_seconds": oldest_outbox_age,
            "outbox_failed": failed,
            "outbox_ambiguous": ambiguous,
        }

    def get_autonomy_level(self, incident_id: str) -> AutonomyLevel:
        with _connect() as conn, conn.cursor() as cur:
            return self._autonomy_level(cur, incident_id)

    def safety_evidence(self, incident_id: str, action_digest: str,
                        plan_version: int | None) -> tuple[tuple[str, ...], int]:
        """Read current approval and action count; reserve rechecks both under locks."""
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT actor_subject, plan_version, approved_incident_version "
                        "FROM platform_audit.safety_decisions WHERE incident_id = %s "
                        "AND action_digest = %s AND decision = 'approve' "
                        "AND (expires_at IS NULL OR expires_at > now())",
                        (incident_id, action_digest))
            approval = cur.fetchone()
            refs: tuple[str, ...] = ()
            if approval and (plan_version is None or int(approval[1]) == plan_version):
                cur.execute("SELECT count(*) FROM platform_audit.events "
                            "WHERE stream_id = %s AND stream_version > %s "
                            "AND body->>'event_type' = ANY(%s) "
                            "AND body->'payload'->'learning_only' IS DISTINCT FROM 'true'::jsonb",
                            (incident_id, approval[2], _APPROVAL_INVALIDATING_EVENTS))
                if cur.fetchone()[0] == 0:
                    refs = (f"approval:{incident_id}:{action_digest}:{approval[0]}",)
            cur.execute("SELECT count(*) FROM platform_audit.action_admissions "
                        "WHERE status = 'reserved' AND admitted_at > now() - interval '1 hour'")
            return refs, int(cur.fetchone()[0])

    def record_proposal(
        self, command: CommandRequest, actor: Actor,
        expected_version: int | None, idempotency_key: str,
    ) -> Outcome:
        """Persist non-mutating agent/human proposal events without emitting external effects."""
        incident_id = command.incident_id or ""
        kind = command.command_type
        payload = dict(command.payload)
        with _connect() as conn, conn.cursor() as cur:
            scope = f"proposal:{incident_id}"
            digest = canonical_payload_digest({"kind": kind, "payload": payload})
            prior = self._prior(cur, scope, idempotency_key, digest)
            if prior is not None:
                return prior
            cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                        (incident_id,))
            row = cur.fetchone()
            if row is None:
                self._audit_refusal(cur, incident_id, kind, actor, idempotency_key,
                                    "UNKNOWN_ENTITY", "Incident not found")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="UNKNOWN_ENTITY", detail="Incident not found")
            if expected_version is not None and row[0] != expected_version:
                self._audit_refusal(cur, incident_id, kind, actor, idempotency_key,
                                    "STALE_VERSION", "Incident version changed")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION", detail="Incident version changed")
            run_id = self._resolve_run_id(cur, incident_id, command.run_id)
            if kind == "propose_plan":
                event_type = EventType.PLAN_PROPOSED
                action_digest = str(
                    payload.get("action_digest")
                    or canonical_payload_digest(payload.get("actions") or payload)
                )
                plan_version = int(payload.get("plan_version") or 1)
                event_payload = {
                    **payload,
                    "action_digest": action_digest,
                    "plan_version": plan_version,
                    "provisional_proposal": True,
                    "human_approved": False,
                    "external_execution": False,
                }
            elif kind == "propose_attribution":
                event_type = EventType.CAUSE_ATTRIBUTED
                event_payload = {
                    **payload,
                    "provisional_proposal": True,
                    "human_confirmed": False,
                    "external_execution": False,
                }
            else:
                event_type = EventType.APPROVAL_REQUESTED
                event_payload = {
                    **payload,
                    "provisional_proposal": True,
                    "external_execution": False,
                }
            version = self._append(cur, incident_id, run_id, actor, event_type, event_payload)
            self._remember(cur, scope, idempotency_key, digest, version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=version)

    def record_agent_step(
        self, command: CommandRequest, actor: Actor,
        expected_version: int | None, idempotency_key: str,
    ) -> Outcome:
        """Persist bounded agent TrajectoryStep via EventType.AGENT_STEP_RECORDED."""
        incident_id = command.incident_id or ""
        payload = dict(command.payload)
        with _connect() as conn, conn.cursor() as cur:
            scope = f"agent-step:{incident_id}"
            digest = canonical_payload_digest(payload)
            prior = self._prior(cur, scope, idempotency_key, digest)
            if prior is not None:
                return prior
            cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                        (incident_id,))
            row = cur.fetchone()
            if row is None:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="UNKNOWN_ENTITY", detail="Incident not found")
            if expected_version is not None and row[0] != expected_version:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION", detail="Incident version changed")
            run_id = self._resolve_run_id(cur, incident_id, command.run_id)
            version = self._append(cur, incident_id, run_id, actor,
                                   EventType.AGENT_STEP_RECORDED, payload)
            self._remember(cur, scope, idempotency_key, digest, version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=version)

    def record_verification(
        self, command: CommandRequest, actor: Actor,
        expected_version: int | None, idempotency_key: str,
    ) -> Outcome:
        """Persist independent verification record and canonical audit event."""
        incident_id = command.incident_id or ""
        payload = dict(command.payload)
        v_data = dict(payload.get("verification") or {})
        vid = str(v_data.get("id") or f"ver-{uuid4()}")
        disposition = str(v_data.get("disposition", "unknown")).lower()
        cause_removed = v_data.get("cause_removed")
        symptom_resolved = v_data.get("symptom_resolved")
        deployment_synced = payload.get("deployment_synced")
        provenance = dict(payload.get("provenance") or {})

        # Scenario M & premature-pass safeguard: never persist 'pass' unless both
        # cause_removed and symptom_resolved are explicitly True and sync is not False.
        if disposition == "pass" and (
            cause_removed is not True
            or symptom_resolved is not True
            or deployment_synced is False
            or provenance.get("source") not in ("telemetry", "fixture-replay")
            or not provenance.get("source_ref")
            or not provenance.get("source_digest")
            or tuple(provenance.get("sample_refs") or ()) != tuple(v_data.get("sli_refs") or ())
            or len(provenance.get("sample_refs") or ()) < 3
        ):
            return Outcome(
                f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                error="VERIFICATION_REQUIRED",
                detail="Passing verification requires cause, symptom, sync, and trusted post-fix provenance",
            )
        if disposition == "pass":
            try:
                observed_at = datetime.fromisoformat(str(provenance["observed_at"]))
                if (observed_at.tzinfo is None
                        or not 0 <= (datetime.now(UTC) - observed_at).total_seconds() <= 300):
                    raise ValueError("stale provenance")
            except (KeyError, TypeError, ValueError):
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="VERIFICATION_REQUIRED", detail="Post-fix provenance is stale")

        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true FOR UPDATE")
            scope = f"verification:{incident_id}"
            digest = canonical_payload_digest(payload)
            prior = self._prior(cur, scope, idempotency_key, digest)
            if prior is not None:
                return prior
            cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                        (incident_id,))
            row = cur.fetchone()
            if row is None:
                self._audit_refusal(cur, incident_id, "record_verification", actor,
                                    idempotency_key, "UNKNOWN_ENTITY", "Incident not found")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="UNKNOWN_ENTITY", detail="Incident not found")
            if expected_version is not None and row[0] != expected_version:
                self._audit_refusal(cur, incident_id, "record_verification", actor,
                                    idempotency_key, "STALE_VERSION", "Incident version changed")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION", detail="Incident version changed")

            run_id = self._resolve_run_id(cur, incident_id, command.run_id)
            if disposition == "pass":
                cur.execute(
                    "SELECT 1 FROM platform_audit.events WHERE stream_id = %s "
                    "AND body->>'event_type' = 'action_executed' "
                    "AND body->'payload'->>'effect_key' = %s LIMIT 1",
                    (incident_id, str(v_data.get("action_ref") or "")),
                )
                if cur.fetchone() is None:
                    return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                                   error="VERIFICATION_REQUIRED",
                                   detail="Referenced action was not executed for this incident")
            ev_type = (
                EventType.RECOVERY_VERIFIED if disposition == "pass"
                else EventType.VERIFICATION_FAILED if disposition == "fail"
                else EventType.STAGE_STOPPED
            )
            v_data["id"] = vid
            v_data["disposition"] = disposition
            version = self._append(cur, incident_id, run_id, actor, ev_type, {
                "verification": v_data,
                "deployment_synced": deployment_synced,
                "policy_version": str(payload.get("policy_version", "v0.1")),
                "provenance": provenance,
            })
            cur.execute(
                "INSERT INTO platform_audit.verifications "
                "(verification_id, incident_id, run_id, stream_version, action_ref, sync_ref, "
                "cause_removed, deployment_synced, symptom_resolved, hold_start, hold_end, "
                "coverage, sli_refs, disposition, remaining_gap, policy_version, provenance) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    vid, incident_id, run_id, version,
                    str(v_data.get("action_ref", "")),
                    v_data.get("sync_ref"),
                    cause_removed, deployment_synced, symptom_resolved,
                    v_data.get("hold_start"), v_data.get("hold_end"),
                    v_data.get("coverage"),
                    Jsonb(list(v_data.get("sli_refs") or [])),
                    disposition, v_data.get("remaining_gap"),
                    str(payload.get("policy_version", "v0.1")),
                    Jsonb(provenance),
                ),
            )
            self._remember(cur, scope, idempotency_key, digest, version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=version)

    def close_incident(
        self, command: CommandRequest, actor: Actor,
        expected_version: int, idempotency_key: str,
    ) -> Outcome:
        """Close an incident only from VERIFYING with a current passing verification and human rationale."""
        incident_id = command.incident_id or ""
        payload = dict(command.payload)
        verified_ref = str(payload.get("verified_ref") or "").strip()
        rationale = str(payload.get("rationale") or "").strip()
        config_version = str(payload.get("config_version") or "").strip()
        if not verified_ref or not rationale or not config_version:
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                           error="INVALID_FIELD",
                           detail="verified_ref, rationale, and config_version are required")

        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true FOR UPDATE")
            scope = f"closure:{incident_id}"
            digest = canonical_payload_digest(payload)
            prior = self._prior(cur, scope, idempotency_key, digest)
            if prior is not None:
                return prior
            cur.execute("SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
                        (incident_id,))
            row = cur.fetchone()
            if row is None:
                self._audit_refusal(cur, incident_id, "close_incident", actor,
                                    idempotency_key, "UNKNOWN_ENTITY", "Incident not found")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="UNKNOWN_ENTITY", detail="Incident not found")
            if row[0] != expected_version:
                self._audit_refusal(cur, incident_id, "close_incident", actor,
                                    idempotency_key, "STALE_VERSION", "Incident version changed")
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION", detail="Incident version changed")

            run_id = self._resolve_run_id(cur, incident_id, command.run_id)
            cur.execute("SELECT body->'payload'->>'lifecycle' FROM platform_audit.events "
                        "WHERE stream_id = %s AND body->'payload' ? 'lifecycle' "
                        "ORDER BY stream_version DESC LIMIT 1", (incident_id,))
            prev_lc = cur.fetchone()
            source_lc = LifecycleState(prev_lc[0]) if prev_lc else LifecycleState.DETECTED
            if not is_legal_transition(source_lc, LifecycleState.RESOLVED):
                self._audit_refusal(cur, incident_id, "close_incident", actor,
                                    idempotency_key, "INVALID_TRANSITION",
                                    f"Cannot close from {source_lc.value}")
                v_ref = self._append(cur, incident_id, run_id, actor, EventType.ACTION_REFUSED,
                                     {"reason": "INVALID_TRANSITION", "from": source_lc.value,
                                      "to": LifecycleState.RESOLVED.value})
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="INVALID_TRANSITION", version=v_ref,
                               detail=f"Incident must be in VERIFYING to close (got {source_lc.value})")

            cur.execute(
                "SELECT stream_version, cause_removed, deployment_synced, symptom_resolved, "
                "disposition, provenance, recorded_at, sli_refs "
                "FROM platform_audit.verifications "
                "WHERE verification_id = %s AND incident_id = %s",
                (verified_ref, incident_id),
            )
            ver_row = cur.fetchone()
            proof = dict(ver_row[5] or {}) if ver_row is not None else {}
            if (ver_row is None or ver_row[4] != "pass" or ver_row[1] is not True
                    or ver_row[3] is not True or ver_row[2] is False
                    or proof.get("source") not in ("telemetry", "fixture-replay")
                    or not proof.get("source_ref") or not proof.get("source_digest")
                    or tuple(proof.get("sample_refs") or ()) != tuple(ver_row[7] or ())
                    or ver_row[6] < datetime.now(UTC) - timedelta(minutes=15)):
                self._audit_refusal(cur, incident_id, "close_incident", actor,
                                    idempotency_key, "VERIFICATION_REQUIRED",
                                    "Referenced verification is missing or did not pass")
                v_ref = self._append(cur, incident_id, run_id, actor, EventType.ACTION_REFUSED,
                                     {"reason": "VERIFICATION_REQUIRED", "verified_ref": verified_ref})
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="VERIFICATION_REQUIRED", version=v_ref,
                               detail="Passing cause+symptom verification is required before closure")

            ver_stream_version = int(ver_row[0])
            cur.execute(
                "SELECT 1 FROM platform_audit.events "
                "WHERE stream_id = %s AND stream_version > %s "
                "AND body->>'event_type' IN ('verification_failed', 'incident_reopened', "
                "'plan_proposed', 'plan_edited', 'attribution_corrected') "
                "AND body->'payload'->'learning_only' IS DISTINCT FROM 'true'::jsonb LIMIT 1",
                (incident_id, ver_stream_version),
            )
            if cur.fetchone() is not None:
                self._audit_refusal(cur, incident_id, "close_incident", actor,
                                    idempotency_key, "VERIFICATION_REQUIRED",
                                    "Verification superseded by subsequent failure, reopen, or plan change")
                v_ref = self._append(cur, incident_id, run_id, actor, EventType.ACTION_REFUSED,
                                     {"reason": "VERIFICATION_REQUIRED", "verified_ref": verified_ref})
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="VERIFICATION_REQUIRED", version=v_ref,
                               detail="Verification is stale after subsequent regression or reopen")

            closed_at = datetime.now(UTC).isoformat()
            closure_id = f"cls-{uuid4()}"
            budget_json = payload.get("incident_budget")
            version = self._append(cur, incident_id, run_id, actor, EventType.INCIDENT_RESOLVED, {
                "lifecycle": LifecycleState.RESOLVED.value,
                "closure_id": closure_id,
                "verified_ref": verified_ref,
                "rationale": rationale,
                "config_version": config_version,
                "incident_budget": budget_json,
                "closed_at": closed_at,
                "expected_version": expected_version,
            })
            cur.execute(
                "INSERT INTO platform_audit.incident_closures "
                "(closure_id, incident_id, verified_ref, stream_version, actor_subject, "
                "actor_role, rationale, config_version, incident_budget, closed_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (closure_id, incident_id, verified_ref, version, actor.subject,
                 actor.role.value, rationale, config_version,
                 Jsonb(budget_json) if budget_json is not None else None, closed_at),
            )
            self._remember(cur, scope, idempotency_key, digest, version)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=version,
                           detail=closed_at)

    def list_closures(self, incident_id: str) -> list[dict[str, Any]]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT closure_id, verified_ref, stream_version, actor_subject, actor_role, "
                "rationale, config_version, incident_budget, closed_at "
                "FROM platform_audit.incident_closures "
                "WHERE incident_id = %s ORDER BY stream_version ASC",
                (incident_id,),
            )
            return [
                {
                    "closure_id": r[0], "verified_ref": r[1], "stream_version": int(r[2]),
                    "actor": {"subject": r[3], "role": r[4]}, "rationale": r[5],
                    "config_version": r[6], "incident_budget": r[7],
                    "at": r[8].astimezone(UTC).isoformat() if hasattr(r[8], "astimezone") else str(r[8]),
                }
                for r in cur.fetchall()
            ]


class MemoryAuthorization:
    """Ephemeral control records; effect reservation is always refused."""

    def __init__(self, store: Any = None) -> None:
        self._lock = RLock()
        self._store = store
        self.kill_enabled = True
        self.version = 0
        self._kill_keys: dict[str, tuple[str, int]] = {}
        self._proposal_keys: dict[tuple[str, str], tuple[str, int]] = {}

    def get_autonomy_level(self, incident_id: str) -> AutonomyLevel:
        return AutonomyLevel.L0

    def record_proposal(
        self, command: CommandRequest, actor: Actor,
        expected_version: int | None, idempotency_key: str,
    ) -> Outcome:
        return self._append_memory_event(command, actor, expected_version, idempotency_key,
                                         is_step=False)

    def record_agent_step(
        self, command: CommandRequest, actor: Actor,
        expected_version: int | None, idempotency_key: str,
    ) -> Outcome:
        return self._append_memory_event(command, actor, expected_version, idempotency_key,
                                         is_step=True)

    def _append_memory_event(
        self, command: CommandRequest, actor: Actor,
        expected_version: int | None, idempotency_key: str, *, is_step: bool,
    ) -> Outcome:
        incident_id = command.incident_id or ""
        kind = command.command_type
        payload = dict(command.payload)
        scope = f"{'agent-step' if is_step else 'proposal'}:{incident_id}"
        digest = canonical_payload_digest({"kind": kind, "payload": payload})
        with self._lock:
            prior = self._proposal_keys.get((scope, idempotency_key))
            if prior is not None:
                if prior[0] != digest:
                    return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                                   error="IDEMPOTENCY_CONFLICT", replayed=True)
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED,
                               version=prior[1], replayed=True)
            if self._store is None:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="NON_DURABLE_MODE", detail="Memory store unavailable")
            events = self._store.read(incident_id)
            if not events:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="UNKNOWN_ENTITY", detail="Incident not found")
            cur_ver = events[-1].stream_version
            if expected_version is not None and cur_ver != expected_version:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="STALE_VERSION", detail="Incident version changed")
            if is_step:
                ev_type = EventType.AGENT_STEP_RECORDED
                ev_payload = payload
            elif kind == "propose_plan":
                ev_type = EventType.PLAN_PROPOSED
                ev_payload = {
                    **payload,
                    "action_digest": str(payload.get("action_digest")
                                         or canonical_payload_digest(payload.get("actions") or payload)),
                    "plan_version": int(payload.get("plan_version") or 1),
                    "provisional_proposal": True,
                    "human_approved": False,
                    "external_execution": False,
                }
            elif kind == "propose_attribution":
                ev_type = EventType.CAUSE_ATTRIBUTED
                ev_payload = {**payload, "provisional_proposal": True,
                              "human_confirmed": False, "external_execution": False}
            else:
                ev_type = EventType.APPROVAL_REQUESTED
                ev_payload = {**payload, "provisional_proposal": True, "external_execution": False}
            run_id = command.run_id or events[0].run_id
            ev = _event(incident_id, cur_ver + 1, run_id, actor, ev_type, ev_payload)
            self._store.commit(incident_id, cur_ver, (ev,))
            self._proposal_keys[(scope, idempotency_key)] = (digest, cur_ver + 1)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=cur_ver + 1)

    def get_kill_state(self) -> dict[str, Any]:
        with self._lock:
            return {"kill_enabled": self.kill_enabled, "version": self.version}

    def get_worker_health(self, stale_after_seconds: int = 30) -> dict[str, Any]:
        return {
            "worker_status": "disabled-in-memory",
            "workers_active": 0,
            "workers_stale": 0,
            "workers_total": 0,
            "stale_worker_ids": [],
            "outbox_pending": 0,
            "outbox_leased": 0,
            "oldest_outbox_id": None,
            "oldest_outbox_age_seconds": None,
            "outbox_failed": 0,
            "outbox_ambiguous": 0,
        }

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

    def record_correction(self, command: CommandRequest, actor: Actor,
                          expected_version: int, idempotency_key: str) -> Outcome:
        return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                       error="NON_DURABLE_MODE", detail="Correction requires durable audit storage")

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

    def record_verification(
        self, command: CommandRequest, actor: Actor,
        expected_version: int | None, idempotency_key: str,
    ) -> Outcome:
        incident_id = command.incident_id or ""
        payload = dict(command.payload)
        v_data = dict(payload.get("verification") or {})
        disposition = str(v_data.get("disposition", "unknown")).lower()
        if disposition == "pass" and (
            v_data.get("cause_removed") is not True
            or v_data.get("symptom_resolved") is not True
            or payload.get("deployment_synced") is False
        ):
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="VERIFICATION_REQUIRED")
        if self._store is None:
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="NON_DURABLE_MODE")
        with self._lock:
            scope = f"verification:{incident_id}"
            digest = canonical_payload_digest(payload)
            prior = self._proposal_keys.get((scope, idempotency_key))
            if prior is not None:
                if prior[0] != digest:
                    return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                                   error="IDEMPOTENCY_CONFLICT", replayed=True)
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED,
                               version=prior[1], replayed=True)
            events = self._store.read(incident_id)
            if not events:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="UNKNOWN_ENTITY")
            cur_ver = events[-1].stream_version
            if expected_version is not None and cur_ver != expected_version:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="STALE_VERSION")
            ev_type = (EventType.RECOVERY_VERIFIED if disposition == "pass"
                       else EventType.VERIFICATION_FAILED if disposition == "fail"
                       else EventType.STAGE_STOPPED)
            ev = _event(incident_id, cur_ver + 1, command.run_id or events[0].run_id,
                        actor, ev_type, {"verification": v_data,
                                         "deployment_synced": payload.get("deployment_synced")})
            self._store.commit(incident_id, cur_ver, (ev,))
            self._proposal_keys[(scope, idempotency_key)] = (digest, cur_ver + 1)
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.APPLIED, version=cur_ver + 1)

    def close_incident(
        self, command: CommandRequest, actor: Actor,
        expected_version: int, idempotency_key: str,
    ) -> Outcome:
        return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                       error="NON_DURABLE_MODE", detail="Incident closure requires durable store")

    def list_closures(self, incident_id: str) -> list[dict[str, Any]]:
        return []
