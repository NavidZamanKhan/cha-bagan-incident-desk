"""Local Step 15 probe: authorized simulated effect across API containers."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from uuid import uuid4

from backend.adapters.persistence._postgres import PostgresAuditStore, _connect
from backend.adapters.persistence.authorization import PostgresAuthorization, make_effect_key
from backend.adapters.remediation.simulated import PersistentSimulatedRemediation
from backend.application.commands import PlatformIncidentCommand
from backend.application.intake import project_incident
from backend.contracts import (
    Actor,
    ActorRole,
    AutonomyLevel,
    CommandRequest,
    EventType,
    GuardOutcome,
    GuardTrace,
    ReceiptStatus,
    SafetySnapshot,
    canonical_payload_digest,
)


def _payload(store: PostgresAuditStore, incident_id: str) -> tuple[str, dict]:
    first = store.read(incident_id)[0]
    return first.run_id, {
        "target": "ledger", "plan_version": 1,
        "evidence_refs": [first.evidence_refs[0]],
    }


def main() -> None:
    operation, incident_id, key = sys.argv[1:4]
    store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    lead = Actor("step15-probe-lead", ActorRole.SRE_LEAD)
    if operation == "restore":
        kill = ledger.get_kill_state()
        if not kill["kill_enabled"]:
            restored = ledger.kill(lead, True, kill["version"], f"{key}-kill-restore-{uuid4()}")
            assert restored.status is ReceiptStatus.APPLIED
        print(json.dumps({"kill_enabled": ledger.get_kill_state()["kill_enabled"]}))
        return
    run_id, payload = _payload(store, incident_id)
    digest = canonical_payload_digest(payload)
    effect_key = make_effect_key(incident_id, digest, key)

    if operation == "prepare":
        service = PlatformIncidentCommand(store, ledger, frozenset({lead.subject}))
        version = store.load_projection(incident_id).version
        controlled = service.handle(
            CommandRequest("control", incident_id, run_id, payload={"level": "L2"}),
            lead, version, f"{key}-control",
        )
        assert controlled.status is ReceiptStatus.APPLIED
        with _connect() as conn, conn.cursor() as cur:
            ledger._append(cur, incident_id, run_id, lead, EventType.PLAN_PROPOSED,
                           {"action_digest": digest, "plan_version": 1})
        version = store.load_projection(incident_id).version
        approved = service.handle(
            CommandRequest("decision", incident_id, run_id, payload={
                "decision": "approve", "action_digest": digest, "plan_version": 1,
            }), lead, version, f"{key}-approve",
        )
        assert approved.status is ReceiptStatus.APPLIED
        kill = ledger.get_kill_state()
        if kill["kill_enabled"]:
            cleared = ledger.kill(lead, False, kill["version"], f"{key}-kill-clear")
            assert cleared.status is ReceiptStatus.APPLIED
        print(json.dumps({"version": approved.version, "effect_key": effect_key}))
    elif operation == "reserve":
        version = int(sys.argv[4])
        kill = ledger.get_kill_state()
        snap = SafetySnapshot(
            incident_id, version, "ledger", None, None, lead, AutonomyLevel.L2,
            False, kill["version"], "step15-probe", datetime.now(UTC).isoformat(),
        )
        result = ledger.reserve(
            CommandRequest("reserve_action", incident_id, run_id, payload=payload),
            lead, version, key, GuardTrace((), GuardOutcome.PASS), True, 100000, snap,
        )
        assert result.status is ReceiptStatus.PENDING, (result.error, result.detail)
        print(json.dumps({"status": result.status.value, "replayed": result.replayed,
                          "effect_key": effect_key}))
    elif operation == "status":
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM platform_audit.action_admissions "
                        "WHERE incident_id = %s AND idempotency_key = %s", (incident_id, key))
            admissions = cur.fetchone()[0]
            cur.execute("SELECT status FROM platform_audit.outbox "
                        "WHERE payload->>'effect_key' = %s", (effect_key,))
            outbox = [row[0] for row in cur.fetchall()]
            cur.execute("SELECT status FROM platform_audit.outbox_executions "
                        "WHERE effect_key = %s", (effect_key,))
            execution = cur.fetchone()
            cur.execute("SELECT count(*) FROM platform_audit.events "
                        "WHERE stream_id = %s AND body->>'event_type' = 'action_executed' "
                        "AND body->'payload'->>'effect_key' = %s", (incident_id, effect_key))
            events = cur.fetchone()[0]
        provider_path = os.getenv("CHA_BAGAN_SIM_PROVIDER_DB")
        effects = (PersistentSimulatedRemediation(provider_path).execution_count(effect_key)
                   if provider_path else None)
        print(json.dumps({"admissions": admissions, "outbox": outbox,
                          "execution": execution[0] if execution else None,
                          "action_events": events, "effects": effects}))
    elif operation == "cleanup":
        if not key.startswith("step15-effect-"):
            raise ValueError("Only Step 15 probe effects may be cleaned")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM platform_audit.action_admissions "
                        "WHERE incident_id = %s AND idempotency_key = %s",
                        (incident_id, key))
            if cur.fetchone() is None:
                raise ValueError("Probe admission does not match the incident")
            cur.execute("DELETE FROM platform_audit.notification_deliveries WHERE incident_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM platform_audit.platform_alerts WHERE incident_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM platform_audit.outbox WHERE event_id IN "
                        "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)",
                        (incident_id,))
            cur.execute("DELETE FROM platform_audit.refusal_audit WHERE incident_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM platform_audit.action_admissions WHERE incident_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM platform_audit.safety_decisions WHERE incident_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s,%s)",
                        (f"pipeline:{incident_id}", f"control:{incident_id}",
                         f"decision:{incident_id}"))
            cur.execute("DELETE FROM platform_audit.reservations "
                        "WHERE scope_key = 'replay-intake' "
                        "AND outcome_payload->>'incident_id' = %s", (incident_id,))
            cur.execute("DELETE FROM platform_audit.reservations "
                        "WHERE scope_key = 'platform:kill' AND idempotency_key LIKE %s",
                        (f"{key}-%",))
            cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s",
                        (incident_id,))
        provider_path = os.getenv("CHA_BAGAN_SIM_PROVIDER_DB")
        if provider_path:
            with sqlite3.connect(provider_path) as db:
                db.execute("DELETE FROM effects WHERE effect_key = ?", (effect_key,))
        print(json.dumps({"cleaned": incident_id}))
    else:
        raise ValueError("Unknown probe operation")


if __name__ == "__main__":
    main()
