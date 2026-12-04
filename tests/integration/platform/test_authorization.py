"""Transactional safety state and fail-closed command admission."""

from uuid import uuid4

from backend.adapters.persistence._postgres import PostgresAuditStore, _connect, _install_schema
from backend.adapters.persistence.authorization import PostgresAuthorization
from backend.application.commands import PlatformIncidentCommand
from backend.application.intake import ReplayIntake, project_incident
from backend.contracts import (
    Actor,
    ActorRole,
    AutonomyLevel,
    ClockMode,
    CommandRequest,
    EventType,
    GuardOutcome,
    GuardTrace,
    LifecycleState,
    ReceiptStatus,
    Run,
    RunReading,
    RunStatus,
    SafetySnapshot,
    TimeWindow,
    canonical_payload_digest,
)


def test_kill_lifecycle_decision_and_refusal_are_durable():
    _install_schema()
    actor = Actor("sre-test", ActorRole.SRE_LEAD)
    foreign = Actor("forged", ActorRole.SRE_LEAD)
    store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    service = PlatformIncidentCommand(store, ledger, frozenset({actor.subject}))
    window = TimeWindow("2026-12-03T00:00:00Z", "2026-12-03T00:05:00Z")
    run = Run(f"run-{uuid4()}", "corrected/scenario-A.compact.json", RunReading.CORRECTED,
              "test-hash", ClockMode.REPLAY, window, window, "fixture", "test-v1",
              RunStatus.DEGRADED)
    key = f"auth-test-{uuid4()}"
    _, incident_id, _ = ReplayIntake(store).start(run, key=key, metric_ids=("MET-A1",))
    try:
        forged = service.handle(CommandRequest("control", incident_id, run.id,
                                               payload={"level": "L2"}), foreign, 1, "forged")
        assert forged.status is ReceiptStatus.REFUSED and forged.error == "FORBIDDEN"
        changed = service.handle(CommandRequest("transition", incident_id, run.id,
                                                payload={"lifecycle": "ATTRIBUTING"}),
                                 actor, 1, "transition-1")
        assert changed.status is ReceiptStatus.APPLIED
        assert service.handle(CommandRequest("transition", incident_id, run.id,
                                             payload={"lifecycle": "ATTRIBUTING"}),
                              actor, 1, "transition-1").replayed is True
        assert store.load_projection(incident_id).lifecycle is LifecycleState.ATTRIBUTING
        invalid = service.handle(CommandRequest("transition", incident_id, run.id,
                                                payload={"lifecycle": "RESOLVED"}),
                                 actor, changed.version, "transition-2")
        assert invalid.error == "INVALID_TRANSITION"
        assert store.load_projection(incident_id).lifecycle is LifecycleState.ATTRIBUTING
        level = service.handle(CommandRequest("control", incident_id, run.id,
                                              payload={"level": "L2"}),
                               actor, invalid.version, "control-1")
        assert level.status is ReceiptStatus.APPLIED
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true")
            kill_version = cur.fetchone()[0]
        cleared = service.handle(CommandRequest("kill", None, None, payload={"enabled": False}),
                                 actor, kill_version, f"{key}-kill-clear")
        assert cleared.status is ReceiptStatus.APPLIED
        assert service.handle(CommandRequest("kill", None, None, payload={"enabled": False}),
                              actor, kill_version, f"{key}-kill-clear").replayed is True
        action = CommandRequest("reserve_action", incident_id, run.id,
                                payload={"target": "ledger", "evidence_refs": ["MET-A1"]})
        refused = service.handle(action, actor, level.version, "effect-1")
        assert refused.error == "SAFETY_GUARD_UNAVAILABLE"
        replay = service.handle(action, actor, level.version, "effect-1")
        assert replay.replayed is True and replay.status is ReceiptStatus.REFUSED
        decision = service.handle(CommandRequest("decision", incident_id, run.id,
                                                  payload={"decision": "reject",
                                                           "action_digest": "digest-x",
                                                           "plan_version": 1}),
                                  actor, refused.version, "reject-1")
        assert decision.status is ReceiptStatus.APPLIED
        assert service.handle(CommandRequest("decision", incident_id, run.id,
                                             payload={"decision": "reject",
                                                      "action_digest": "digest-x",
                                                      "plan_version": 1}),
                              actor, refused.version, "reject-1").replayed is True
        assert store.load_projection(incident_id).decision.value == "rejected"
        action_payload = {"target": "ledger", "evidence_refs": ["MET-A1"]}
        action_digest = canonical_payload_digest(action_payload)
        with _connect() as conn, conn.cursor() as cur:
            ledger._append(cur, incident_id, run.id, actor, EventType.PLAN_PROPOSED,
                           {"action_digest": action_digest, "plan_version": 1})
        plan_version = store.load_projection(incident_id).version
        approval = service.handle(CommandRequest("decision", incident_id, run.id,
                                                 payload={"decision": "approve",
                                                          "action_digest": action_digest,
                                                          "plan_version": 1}),
                                  actor, plan_version, "approve-1")
        assert approval.status is ReceiptStatus.APPLIED
        guard = GuardTrace((), GuardOutcome.PASS)
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true")
            active_kill_version = cur.fetchone()[0]

        def snapshot_for(version: int, target: str = "ledger") -> SafetySnapshot:
            return SafetySnapshot(
                incident_id, version, target, None, None, actor, AutonomyLevel.L2,
                False, active_kill_version, "test-policy", "2026-12-04T00:00:00Z",
            )

        stale_guard = ledger.reserve(CommandRequest("reserve_action", incident_id, run.id,
                                                     payload=action_payload),
                                     actor, approval.version, "stale-guard", guard, True, 1,
                                     snapshot_for(approval.version - 1))
        assert stale_guard.error == "SAFETY_SNAPSHOT_STALE"
        mismatched = ledger.reserve(CommandRequest("reserve_action", incident_id, run.id,
                                                    payload={"target": "other",
                                                             "evidence_refs": ["MET-A1"]}),
                                    actor, stale_guard.version, "wrong-digest", guard, True, 1,
                                    snapshot_for(stale_guard.version, "other"))
        assert mismatched.error == "APPROVAL_REQUIRED"
        exhausted = ledger.reserve(CommandRequest("reserve_action", incident_id, run.id,
                                                   payload=action_payload),
                                   actor, mismatched.version, "zero-budget", guard, True, 0,
                                   snapshot_for(mismatched.version))
        assert exhausted.error == "ACTION_BUDGET_EXHAUSTED"
        reserved = ledger.reserve(CommandRequest("reserve_action", incident_id, run.id,
                                                  payload=action_payload),
                                  actor, exhausted.version, "one-budget", guard, True, 1,
                                  snapshot_for(exhausted.version))
        assert reserved.status is ReceiptStatus.PENDING
        assert ledger.reserve(CommandRequest("reserve_action", incident_id, run.id,
                                             payload=action_payload),
                              actor, exhausted.version, "one-budget", guard, True, 1,
                              snapshot_for(exhausted.version)).replayed
        over_budget = ledger.reserve(CommandRequest("reserve_action", incident_id, run.id,
                                                     payload=action_payload),
                                     actor, reserved.version, "two-budget", guard, True, 1,
                                     snapshot_for(reserved.version))
        assert over_budget.error == "ACTION_BUDGET_EXHAUSTED"
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT status, reason FROM platform_audit.action_admissions "
                        "WHERE incident_id = %s AND idempotency_key = %s",
                        (incident_id, "effect-1"))
            assert cur.fetchone() == ("refused", "SAFETY_GUARD_UNAVAILABLE")
            cur.execute("SELECT count(*) FROM platform_audit.outbox WHERE event_id IN "
                        "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)",
                        (incident_id,))
            assert cur.fetchone()[0] == 0
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true")
            version = cur.fetchone()[0]
        ledger.kill(actor, True, version, f"{key}-kill-restore")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.action_admissions WHERE incident_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM platform_audit.safety_decisions WHERE incident_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'replay-intake' "
                        "AND idempotency_key = %s", (key,))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s,%s)",
                        (f"transition:{incident_id}", f"control:{incident_id}",
                         f"decision:{incident_id}"))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'platform:kill' "
                        "AND idempotency_key IN (%s,%s)",
                        (f"{key}-kill-clear", f"{key}-kill-restore"))
            cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (incident_id,))
            cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (incident_id,))
