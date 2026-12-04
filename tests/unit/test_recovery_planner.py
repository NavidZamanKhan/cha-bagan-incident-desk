"""Unit and pipeline tests for the canonical pure-domain plan_recovery planner."""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.adapters.persistence.memory import MemoryAuditStore
from backend.application.intake import ReplayIntake
from backend.application.pipeline import PipelineComponents, PipelineOrchestrator
from backend.contracts import (
    ActionOperation,
    Actor,
    ActorRole,
    ApprovalState,
    Attribution,
    AttributionDecision,
    AutonomyLevel,
    CandidateSet,
    CauseCandidate,
    ClockMode,
    EvidenceBundle,
    EvidenceKind,
    EvidenceRef,
    FieldFinding,
    GuardOutcome,
    IdempotencyClass,
    ImpactAssessment,
    ImpactSummary,
    InMemoryChangeEvent,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    PlanRecoveryFn,
    PlannedAction,
    Queries,
    RecoveryLadder,
    RecoveryPlan,
    RequestObservation,
    Run,
    RunReading,
    RunStatus,
    SafetySnapshot,
    Scope,
    Severity,
    SliEvaluation,
    SliMethod,
    DataQuality,
    TimeWindow,
)
from backend.domain.safety import plan_recovery
from backend.intelligence.agent.recommendations import build_candidate_actions


def _snapshot(**overrides) -> SafetySnapshot:
    defaults = dict(
        incident_id="inc-1",
        incident_version=2,
        target="ledger-service",
        target_revision="a41f9c2",
        controller_state="none",
        actor=Actor(subject="lead-1", role=ActorRole.SRE_LEAD),
        autonomy_level=AutonomyLevel.L2,
        kill_switch_enabled=False,
        kill_version=1,
        policy_version="contract-v0.1",
        evaluated_at="2026-01-15T02:05:00+00:00",
        human_change_at=None,
        emergency_change=False,
        approval_refs=(),
        evidence_refs=("snap-ref-1",),
        recent_action_count_1h=0,
    )
    defaults.update(overrides)
    return SafetySnapshot(**defaults)


def _attribution(
    *,
    decision: AttributionDecision = AttributionDecision.CONFIRMED,
    mechanism: str = "connection_pool_exhaustion",
    target: str = "ledger-service",
    field: str | None = "max_connections",
    previous: str | None = "200",
    current: str | None = "20",
    change_ref: str | None = "a41f9c2",
    evidence_refs: tuple[str, ...] = ("ev-1", "ev-2"),
) -> Attribution:
    finding = FieldFinding(
        entity=target,
        field=field or "config",
        previous=previous,
        current=current,
        change_ref=change_ref,
        evidence_refs=evidence_refs,
    )
    candidate = CauseCandidate(
        id="cand-1",
        mechanism=mechanism,
        entity=target,
        field=finding.field,
        previous=previous,
        current=current,
        change_ref=change_ref,
        fields=(finding,) if evidence_refs else (),
        score=0.95,
        support=evidence_refs,
    )
    return Attribution(
        id="attr-1",
        decision=decision,
        ranked_candidates=CandidateSet((candidate,), "v1", "causal"),
        findings=(finding,) if evidence_refs else (),
        reason="Correlated config regression.",
    )


def _impact(
    severity: Severity = Severity.SEV_1,
    routes: tuple[str, ...] = ("/v1/payments/charge",),
) -> ImpactAssessment:
    return ImpactAssessment(
        severity=severity,
        severity_reason="Short window burn exceeds threshold.",
        impact=ImpactSummary(
            observed="140/1000 failed",
            potential="30-day budget exhausted in 0.2 days",
            users_failed_requests=140,
            attempts=1000,
            amplification=1.0,
        ),
        affected_routes=routes,
    )


def test_plan_recovery_satisfies_protocol():
    assert isinstance(plan_recovery, PlanRecoveryFn)


def test_legitimate_config_regression_plan_is_pending_reversible_and_grounded():
    attr = _attribution()
    plan = plan_recovery(attr, _impact(Severity.SEV_1), {}, _snapshot())
    assert isinstance(plan, RecoveryPlan)
    assert plan.incident_id == "inc-1"
    assert plan.version == 1
    assert plan.approval_state is ApprovalState.PENDING
    assert len(plan.actions) >= 1

    revert = next(a for a in plan.actions if a.operation is ActionOperation.OPEN_REVERT_PR)
    assert revert.ladder_level is RecoveryLadder.ROLL_BACK
    assert revert.reversible is True
    assert revert.undo_description
    assert revert.requires_approval is True
    assert revert.radius == "service"
    assert revert.evidence_refs == ("ev-1", "ev-2")
    assert "snap-ref-1" not in revert.evidence_refs
    assert revert.guards is not None
    assert any(g.guard_id == "approval" and g.outcome is GuardOutcome.HOLD for g in revert.guards.guards)


def test_canary_and_retry_and_sev3_ladder_selection():
    canary_attr = _attribution(
        mechanism="canary_regression",
        field=None,
        previous=None,
        current=None,
        change_ref=None,
    )
    canary_plan = plan_recovery(
        canary_attr,
        _impact(Severity.SEV_2, ("/v1/kyc",)),
        {},
        _snapshot(target="kyc-service", target_revision=None),
    )
    assert canary_plan.actions[0].ladder_level is RecoveryLadder.QUARANTINE
    assert canary_plan.actions[0].operation is ActionOperation.QUARANTINE
    assert canary_plan.actions[0].radius == "single_route"

    retry_attr = _attribution(
        mechanism="retry_amplification",
        field=None,
        previous=None,
        current=None,
        change_ref=None,
    )
    retry_plan = plan_recovery(
        retry_attr,
        _impact(Severity.SEV_2, ("pod:payments-api-1",)),
        {},
        _snapshot(target="fx-rates-service", target_revision=None),
    )
    assert retry_plan.actions[0].ladder_level is RecoveryLadder.CIRCUIT_BREAK
    assert retry_plan.actions[0].operation is ActionOperation.CIRCUIT_BREAK
    assert retry_plan.actions[0].radius == "single_pod"

    sev3_plan = plan_recovery(_attribution(), _impact(Severity.SEV_3, ()), {}, _snapshot())
    assert [a.operation for a in sev3_plan.actions] == [ActionOperation.REQUEST_REVIEW]
    assert sev3_plan.actions[0].radius == "none"


def test_missing_unconfirmed_attribution_impact_or_evidence_fails_closed():
    with pytest.raises(ValueError, match="Confirmed attribution"):
        plan_recovery(None, _impact(), {}, _snapshot())  # type: ignore[arg-type]

    for dec in [d for d in AttributionDecision if d is not AttributionDecision.CONFIRMED]:
        with pytest.raises(ValueError, match="Confirmed attribution"):
            plan_recovery(_attribution(decision=dec), _impact(), {}, _snapshot())

    with pytest.raises(ValueError, match="Measured impact"):
        plan_recovery(_attribution(), _impact(Severity.UNATTRIBUTED), {}, _snapshot())

    with pytest.raises(ValueError, match="Insufficient evidence"):
        plan_recovery(_attribution(evidence_refs=()), _impact(), {}, _snapshot())


def test_safety_restrictions_preserved_for_human_recency_emergency_controller_budget_and_kill_switch():
    attr = _attribution()
    impact = _impact()

    # 1. Human recency hold attaches RECENT_HUMAN_CHANGE + REQUEST_REVIEW
    recent = plan_recovery(attr, impact, {}, _snapshot(human_change_at="2026-01-15T01:55:00+00:00"))
    codes = {g.reason_code for a in recent.actions if a.guards for g in a.guards.guards}
    assert "RECENT_HUMAN_CHANGE" in codes
    assert any(a.operation is ActionOperation.REQUEST_REVIEW for a in recent.actions)

    # 2. Emergency hold attaches EMERGENCY_HOLD + REQUEST_REVIEW
    emerg = plan_recovery(attr, impact, {}, _snapshot(emergency_change=True))
    ecodes = {g.reason_code for a in emerg.actions if a.guards for g in a.guards.guards}
    assert "EMERGENCY_HOLD" in ecodes
    assert any(a.operation is ActionOperation.REQUEST_REVIEW for a in emerg.actions)

    # 3. Self-heal controller: Git revert PR passes self_heal; out-of-band ROLL_BACK is dropped & escalated
    self_heal_git = plan_recovery(attr, impact, {}, _snapshot(controller_state="argocd:self_heal"))
    assert any(a.operation is ActionOperation.OPEN_REVERT_PR for a in self_heal_git.actions)

    oob_candidate = PlannedAction(
        id="act-oob",
        ladder_level=RecoveryLadder.ROLL_BACK,
        operation=ActionOperation.ROLL_BACK,
        target="ledger-service",
        args={"target": "ledger-service"},
        idempotency_class=IdempotencyClass.NON_IDEMPOTENT,
        reversible=True,
        undo_description="Re-apply config.",
        radius="service",
        expected_effect="Out-of-band rollback",
        precondition="Human approval required.",
        requires_approval=True,
        evidence_refs=("ev-1",),
        digest="d-oob",
    )
    oob_plan = plan_recovery(
        attr, impact, {}, _snapshot(controller_state="argocd:self_heal"),
        candidate_actions=(oob_candidate,),
    )
    assert all(a.operation is not ActionOperation.ROLL_BACK for a in oob_plan.actions)
    assert oob_plan.actions[0].operation is ActionOperation.ESCALATE
    assert "CONTROLLER_CONFLICT" in oob_plan.actions[0].args["reason_codes"]

    # 4. Action budget exhausted drops mutating actions -> ESCALATE only
    budget_plan = plan_recovery(attr, impact, {}, _snapshot(recent_action_count_1h=3))
    assert [a.operation for a in budget_plan.actions] == [ActionOperation.ESCALATE]
    assert "ACTION_BUDGET_EXHAUSTED" in budget_plan.actions[0].args["reason_codes"]

    # 5. Kill switch ON / L0 retains guard-annotated proposal + observe-only REQUEST_REVIEW
    ks_plan = plan_recovery(attr, impact, {}, _snapshot(kill_switch_enabled=True, autonomy_level=AutonomyLevel.L0))
    assert any(a.operation is ActionOperation.REQUEST_REVIEW for a in ks_plan.actions)
    revert_ks = next(a for a in ks_plan.actions if a.operation is ActionOperation.OPEN_REVERT_PR)
    assert revert_ks.guards is not None and revert_ks.guards.effective_decision is GuardOutcome.REFUSE

    # 6. Irreversible candidate is dropped & escalated
    irrev = replace(oob_candidate, id="act-irrev", operation=ActionOperation.QUARANTINE,
                    idempotency_class=IdempotencyClass.IRREVERSIBLE, reversible=False, undo_description="")
    irrev_plan = plan_recovery(attr, impact, {}, _snapshot(), candidate_actions=(irrev,))
    assert [a.operation for a in irrev_plan.actions] == [ActionOperation.ESCALATE]
    assert "IRREVERSIBLE_ACTION" in irrev_plan.actions[0].args["reason_codes"]

    # 7. Invented candidate evidence refs are rejected
    bad_cand = replace(oob_candidate, evidence_refs=("invented-ev-999",))
    with pytest.raises(ValueError, match="ungrounded"):
        plan_recovery(attr, impact, {}, _snapshot(), candidate_actions=(bad_cand,))


def test_g5_build_candidate_actions_feeds_plan_recovery_and_pipeline():
    from backend.application.intake import project_incident

    store = MemoryAuditStore(project_incident)
    win = TimeWindow("2026-01-15T02:00:00+00:00", "2026-01-15T02:05:00+00:00")
    run = Run("run-p1", "corrected/scenario-A.compact.json", RunReading.CORRECTED,
              "hash-1", ClockMode.REPLAY, win, win, "fixture-corrected", "v1", RunStatus.DEGRADED, 1)
    persisted, incident_id, _ = ReplayIntake(store).start(
        run, key="k-p1", metric_ids=("m1",), service="payments-api",
    )
    view = project_incident(store.read(incident_id))
    g5_cands = build_candidate_actions(
        view,
        [{"object_name": "ledger-service", "field": "max_connections",
          "previous_value": "200", "current_value": "20", "commit_sha": "a41f9c2"}],
        evidence_refs=("ev-1",),
    )
    plan = plan_recovery(_attribution(evidence_refs=("ev-1",)), _impact(), {}, _snapshot(), candidate_actions=g5_cands)
    assert plan.actions[0].operation is ActionOperation.OPEN_REVERT_PR

    # Verify PipelineOrchestrator accepts plan_recovery natively
    obs = (RequestObservation(id="r1", run_id=persisted.id, observed_at="2026-01-15T02:01:00+00:00",
                              service="payments-api", route="/v1/charge",
                              status_code=503, latency_ms=120.0, source_ref="m1", offset_s=60),)
    sli = SliEvaluation(
        "sli-1", Scope("fixture-replay", "payments-api"), 0.999, SliMethod.OCCURRENCES,
        win, 0, 1, 1, "requests", 1.0, DataQuality.MEASURED, "v1",
    )
    bundle = EvidenceBundle(
        "b-1", persisted.id, win,
        (EvidenceRef("ev-1", persisted.id, EvidenceKind.METRIC, "payments-api",
                     "fixture:MET-A1", "a" * 64, "test", DataQuality.MEASURED),),
        affected_routes=("/v1/charge",),
    )
    orch = PipelineOrchestrator(
        store,
        PipelineComponents(
            queries=Queries(InMemoryMetricsQuery(), InMemoryLogQuery(), InMemoryTraceQuery(), InMemoryChangeEvent()),
            mode="integrated",
            evaluate_sli=lambda *_a: sli,
            correlate=lambda *_a: bundle,
            measure_impact=lambda *_a: _impact(),
            attribute=lambda *_a: _attribution(evidence_refs=("ev-1",)),
            plan_recovery=plan_recovery,
        ),
    )
    progress = orch.run(persisted, incident_id, observations=obs, safety_snapshot=_snapshot(incident_id=incident_id))
    stages = {s["stage"]: s for s in progress["stages"]}
    assert stages["decide"]["status"] == "complete", progress
    assert any(e.event_type.value == "plan_proposed" for e in store.read(incident_id))
