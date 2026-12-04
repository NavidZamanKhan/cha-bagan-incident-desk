"""Transactional safety state and fail-closed command admission."""

from concurrent.futures import ThreadPoolExecutor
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
            cur.execute("SELECT count(*), count(*) FILTER (WHERE destination = 'remediation:simulated') "
                        "FROM platform_audit.outbox WHERE event_id IN "
                        "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)",
                        (incident_id,))
            assert cur.fetchone() == (1, 1)
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true")
            version = cur.fetchone()[0]
        ledger.kill(actor, True, version, f"{key}-kill-restore")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.outbox_executions WHERE incident_id = %s",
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


def test_stale_non_mutation_preconditions_l0_l3_invalidation_and_concurrency():
    _install_schema()
    lead = Actor("sre-lead", ActorRole.SRE_LEAD)
    oncall = Actor("sre-oncall", ActorRole.SRE_ON_CALL)
    store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    service = PlatformIncidentCommand(store, ledger, frozenset({lead.subject, oncall.subject}))
    window = TimeWindow("2026-12-03T00:00:00Z", "2026-12-03T00:05:00Z")
    run = Run(f"run-{uuid4()}", "corrected/scenario-A.compact.json", RunReading.CORRECTED,
              "test-hash", ClockMode.REPLAY, window, window, "fixture", "test-v1",
              RunStatus.DEGRADED)
    key = f"auth-hardening-{uuid4()}"
    _, incident_id, _ = ReplayIntake(store).start(run, key=key, metric_ids=("MET-A1",))
    try:
        # Stale transition and stale reserve must NOT mutate stream version, but must audit refusal.
        stale_t = service.handle(CommandRequest("transition", incident_id, run.id,
                                                payload={"lifecycle": "ATTRIBUTING"}),
                                 lead, 99, "stale-t")
        assert stale_t.error == "STALE_VERSION" and stale_t.version is None
        assert store.load_projection(incident_id).version == 1

        stale_r = ledger.reserve(CommandRequest("reserve_action", incident_id, run.id,
                                                payload={"target": "ledger", "evidence_refs": ["MET-A1"]}),
                                 lead, 99, "stale-r", GuardTrace((), GuardOutcome.PASS), True, 1)
        assert stale_r.error == "STALE_VERSION" and stale_r.version is None
        assert store.load_projection(incident_id).version == 1

        # Concurrent transitions at version 1: exactly one APPLIED, one STALE_VERSION.
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(service.handle,
                             CommandRequest("transition", incident_id, run.id,
                                            payload={"lifecycle": "ATTRIBUTING"}),
                             lead, 1, f"race-1-{uuid4()}")
            f2 = pool.submit(service.handle,
                             CommandRequest("transition", incident_id, run.id,
                                            payload={"lifecycle": "ATTRIBUTING"}),
                             lead, 1, f"race-2-{uuid4()}")
            outcomes = [f1.result(), f2.result()]
        assert sorted(o.status.value for o in outcomes) == ["applied", "refused"]
        assert any(o.error == "STALE_VERSION" for o in outcomes)
        assert store.load_projection(incident_id).version == 2

        # Lifecycle preconditions: ATTRIBUTED -> PLANNING requires cause; VERIFYING -> RESOLVED requires verification.
        with _connect() as conn, conn.cursor() as cur:
            ledger._append(cur, incident_id, run.id, lead, EventType.CONTROL_CHANGED,
                           {"lifecycle": "ATTRIBUTED"})
        ver = store.load_projection(incident_id).version
        no_cause = service.handle(CommandRequest("transition", incident_id, run.id,
                                                 payload={"lifecycle": "PLANNING"}),
                                  lead, ver, "no-cause")
        assert no_cause.error == "APPROVAL_REQUIRED"

        # Attribution correction projects TAKEN_OVER and satisfies cause precondition.
        corr = service.handle(CommandRequest("decision", incident_id, run.id,
                                             payload={"decision": "correct",
                                                      "action_digest": "d-corr",
                                                      "plan_version": 1}),
                              lead, no_cause.version, "corr-1")
        assert corr.status is ReceiptStatus.APPLIED
        assert store.load_projection(incident_id).decision.value == "taken_over"

        # L3 requires SRE_LEAD; L3 reserve remains restricted without allowlist.
        l3_denied = service.handle(CommandRequest("control", incident_id, run.id,
                                                  payload={"level": "L3"}),
                                   oncall, corr.version, "l3-oncall")
        assert l3_denied.error == "FORBIDDEN"
        l3_ok = service.handle(CommandRequest("control", incident_id, run.id,
                                              payload={"level": "L3"}),
                               lead, corr.version, "l3-lead")
        assert l3_ok.status is ReceiptStatus.APPLIED

        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true")
            kv = cur.fetchone()[0]
        service.handle(CommandRequest("kill", None, None, payload={"enabled": False}),
                       lead, kv, f"{key}-kill-clear")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true")
            kv2 = cur.fetchone()[0]

        snap = SafetySnapshot(incident_id, l3_ok.version, "ledger", None, None, lead,
                              AutonomyLevel.L3, False, kv2, "test-policy", "2026-12-04T00:00:00Z")
        l3_restricted = ledger.reserve(
            CommandRequest("reserve_action", incident_id, run.id,
                           payload={"target": "ledger", "evidence_refs": ["MET-A1"]}),
            lead, l3_ok.version, "l3-res", GuardTrace((), GuardOutcome.PASS), True, 1, snap,
        )
        assert l3_restricted.error == "AUTONOMY_LEVEL"

        # Approval + edit invalidation:
        action_payload = {"target": "ledger", "plan_version": 1, "evidence_refs": ["MET-A1"]}
        action_digest = canonical_payload_digest(action_payload)
        with _connect() as conn, conn.cursor() as cur:
            ledger._append(cur, incident_id, run.id, lead, EventType.PLAN_PROPOSED,
                           {"action_digest": action_digest, "plan_version": 1})
        ver = store.load_projection(incident_id).version
        app_ok = service.handle(CommandRequest("decision", incident_id, run.id,
                                               payload={"decision": "approve",
                                                        "action_digest": action_digest,
                                                        "plan_version": 1}),
                                lead, ver, "app-ok")
        assert app_ok.status is ReceiptStatus.APPLIED
        edit_ok = service.handle(CommandRequest("decision", incident_id, run.id,
                                                payload={"decision": "edit",
                                                         "action_digest": action_digest,
                                                         "plan_version": 2}),
                                 lead, app_ok.version, "edit-ok")
        assert edit_ok.status is ReceiptStatus.APPLIED
        assert store.load_projection(incident_id).decision.value == "edited"
        l2_ok = service.handle(CommandRequest("control", incident_id, run.id,
                                              payload={"level": "L2"}),
                               lead, edit_ok.version, "l2-lead")
        snap2 = SafetySnapshot(incident_id, l2_ok.version, "ledger", None, None, lead,
                               AutonomyLevel.L2, False, kv2, "test-policy", "2026-12-04T00:00:00Z")
        inv_res = ledger.reserve(
            CommandRequest("reserve_action", incident_id, run.id, payload=action_payload),
            lead, l2_ok.version, "after-edit", GuardTrace((), GuardOutcome.PASS), True, 1, snap2,
        )
        assert inv_res.error == "APPROVAL_REQUIRED"

        # Premature resolution refused with VERIFICATION_REQUIRED:
        with _connect() as conn, conn.cursor() as cur:
            ledger._append(cur, incident_id, run.id, lead, EventType.CONTROL_CHANGED,
                           {"lifecycle": "VERIFYING"})
        ver = store.load_projection(incident_id).version
        premature = service.handle(CommandRequest("transition", incident_id, run.id,
                                                  payload={"lifecycle": "RESOLVED",
                                                           "rationale": "looks fine"}),
                                   lead, ver, "premature-resolve")
        assert premature.error == "VERIFICATION_REQUIRED"

        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM platform_audit.refusal_audit WHERE incident_id = %s",
                        (incident_id,))
            assert cur.fetchone()[0] >= 5
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version FROM platform_audit.safety_control WHERE id = true")
            version = cur.fetchone()[0]
        ledger.kill(lead, True, version, f"{key}-kill-restore")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.outbox_executions WHERE incident_id = %s",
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
