"""Docker-free unit tests for Step 11 RemediationSagaCoordinator."""

from __future__ import annotations

from pathlib import Path

from backend.adapters.persistence.saga import MemorySagaStore
from backend.adapters.remediation.simulated import PersistentSimulatedRemediation
from backend.application.saga import RemediationSagaCoordinator, SagaActionStep
from backend.contracts import (
    Actor,
    ActorRole,
    AutonomyLevel,
    CommandRequest,
    GuardOutcome,
    GuardTrace,
    ReceiptStatus,
    SafetySnapshot,
    Verification,
    VerificationDisposition,
)
from backend.domain.signals.verification import verify_recovery


def _actor() -> Actor:
    return Actor("sre-lead", ActorRole.SRE_LEAD)


def _snapshot(controller_state: str | None = None, emergency_change: bool = False) -> SafetySnapshot:
    return SafetySnapshot(
        incident_id="inc-saga-1",
        incident_version=2,
        target="ledger-service",
        target_revision="rev-1",
        controller_state=controller_state,
        actor=_actor(),
        autonomy_level=AutonomyLevel.L2,
        kill_switch_enabled=False,
        kill_version=1,
        policy_version="policy-v1",
        evaluated_at="2026-12-04T00:00:00Z",
        emergency_change=emergency_change,
    )


def _pass_guard(_action, _snap, _policy) -> GuardTrace:
    return GuardTrace((), GuardOutcome.PASS)


def test_saga_reverse_order_compensation_and_controller_conflict_escalation(tmp_path: Path):
    store = MemorySagaStore()
    provider = PersistentSimulatedRemediation(tmp_path / "unit-saga.db")
    undo_order: list[str] = []
    orig_undo = provider.undo

    def tracking_undo(receipt, effect_key, ctx):
        undo_order.append(receipt.effect_key)
        return orig_undo(receipt, effect_key, ctx)

    provider.undo = tracking_undo  # type: ignore[method-assign]

    coord = RemediationSagaCoordinator(
        store, provider,
        kill_state_provider=lambda: {"kill_enabled": False, "version": 1},
        evaluate_guards=_pass_guard,
        authoritative_guard=True,
        execution_mode="simulated",
    )
    steps = (
        SagaActionStep("step_a", CommandRequest("reserve_action", "inc-saga-1", "run-1",
                                                target="svc-a", payload={"step": "a"})),
        SagaActionStep("step_b", CommandRequest("reserve_action", "inc-saga-1", "run-1",
                                                target="svc-b", payload={"step": "b"})),
        SagaActionStep("step_c", CommandRequest("reserve_action", "inc-saga-1", "run-1",
                                                target="svc-c", payload={"step": "c"})),
    )
    # Fail step_c before external mutation -> step_b and step_a must compensate in REVERSE order!
    provider.set_fault("*", "normal", remaining=2)
    res_ok = coord.run_simulated_saga(
        "saga-rev-1", "inc-saga-1", "run-1", _actor(), steps[:2],
        snapshot=_snapshot(),
    )
    assert res_ok.saga.status == "verifying"  # Verifier absent -> fails closed
    assert res_ok.saga.symptom_resolved is None
    assert res_ok.saga.deployment_synced is None

    # Controller conflict blocks automatic compensation and escalates cleanly.
    blocked = coord.compensate(
        "saga-rev-1", _actor(), snapshot=_snapshot(controller_state="self_heal_active"),
    )
    assert blocked.saga.status == "escalated"
    assert "CONTROLLER_CONFLICT" in (blocked.saga.failure_reason or "")
    assert undo_order == []

    # Healthy controller state allows reverse-order compensation (step_b then step_a).
    comp = coord.compensate("saga-rev-1", _actor(), snapshot=_snapshot(controller_state="idle"))
    assert comp.saga.status == "compensated"
    assert len(undo_order) == 2
    assert undo_order == [res_ok.steps[1].effect_key, res_ok.steps[0].effect_key]
    assert all(s.status == "compensated" for s in comp.steps)


def test_saga_verification_keeps_cause_sync_and_symptom_distinct(tmp_path: Path):
    store = MemorySagaStore()
    provider = PersistentSimulatedRemediation(tmp_path / "unit-verify.db")

    def verifier(receipt, sync_obs, _sli, _policy) -> Verification:
        assert sync_obs is not None and sync_obs.synced is None
        return Verification(
            id="ver-1",
            action_ref=receipt.effect_key,
            cause_removed=True,
            symptom_resolved=True,
            hold_start="2026-12-03T02:05:00Z",
            hold_end="2026-12-03T02:10:00Z",
            coverage=1.0,
            sli_refs=("sli-1",),
            disposition=VerificationDisposition.PASS,
            sync_ref=None,
            remaining_gap="no_controller_sync_observed",
        )

    coord = RemediationSagaCoordinator(
        store, provider,
        kill_state_provider=lambda: {"kill_enabled": False, "version": 1},
        evaluate_guards=_pass_guard,
        verify_recovery=verifier,
        authoritative_guard=True,
        execution_mode="simulated",
    )
    step = SagaActionStep("step_1", CommandRequest("reserve_action", "inc-v", "run-v",
                                                   target="ledger", payload={"k": 1}))
    res = coord.run_simulated_saga("saga-v1", "inc-v", "run-v", _actor(), (step,), snapshot=_snapshot())
    assert res.saga.status == "verifying"
    assert res.saga.cause_removed is True
    assert res.saga.deployment_synced is None  # Still honestly None!
    assert res.saga.symptom_resolved is True
    assert res.saga.failure_reason == "INSUFFICIENT_HOLD_OR_COVERAGE"
    assert not any(e["event_type"] == "recovery_verified" for e in store.events)


def test_saga_fails_closed_when_kill_enabled_or_guard_missing(tmp_path: Path):
    store = MemorySagaStore()
    provider = PersistentSimulatedRemediation(tmp_path / "unit-closed.db")
    step = SagaActionStep("step_1", CommandRequest("reserve_action", "inc-c", "run-c",
                                                   target="ledger", payload={"k": 1}))

    # Missing authoritative guard -> fails closed.
    no_guard = RemediationSagaCoordinator(
        store, provider,
        kill_state_provider=lambda: {"kill_enabled": False, "version": 1},
        evaluate_guards=None, authoritative_guard=False, execution_mode="simulated",
    )
    assert no_guard.verify_recovery is verify_recovery
    r1 = no_guard.run_simulated_saga("saga-ng", "inc-c", "run-c", _actor(), (step,), snapshot=_snapshot())
    assert r1.saga.status == "failed" and r1.saga.failure_reason == "SAFETY_GUARD_UNAVAILABLE"
    assert provider.snapshot_all() == []

    # Active kill switch -> blocks new step admission.
    killed = RemediationSagaCoordinator(
        store, provider,
        kill_state_provider=lambda: {"kill_enabled": True, "version": 2},
        evaluate_guards=_pass_guard, authoritative_guard=True, execution_mode="simulated",
    )
    r2 = killed.run_simulated_saga("saga-kill", "inc-c", "run-c", _actor(), (step,), snapshot=_snapshot())
    assert r2.saga.status == "failed" and r2.saga.failure_reason == "KILL_SWITCH_ENABLED"
    assert provider.snapshot_all() == []
    assert r2.steps[0].status == "failed"
    assert ReceiptStatus.APPLIED.value not in str(r2.steps[0].receipt_json)
