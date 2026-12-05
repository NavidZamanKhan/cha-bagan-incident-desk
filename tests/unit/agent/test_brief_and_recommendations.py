"""Unit tests for deterministic Read-Only Incident Brief (G3) and Grounded Recovery Recommendations (G5)."""

from __future__ import annotations

from backend.contracts import (
    ActionOperation,
    Actor,
    ActorRole,
    Attribution,
    AttributionDecision,
    AutonomyLevel,
    CandidateSet,
    CauseCandidate,
    EventEnvelope,
    EventType,
    FieldFinding,
    GuardOutcome,
    HumanDecisionState,
    IdempotencyClass,
    ImpactSummary,
    IncidentView,
    LifecycleState,
    PlannedAction,
    ProcessingStatus,
    RecoveryLadder,
    SafetySnapshot,
    Scope,
    Severity,
)
from backend.domain.safety import evaluate_guards
from backend.intelligence.agent.brief import build_incident_brief
from backend.intelligence.agent.recommendations import (
    build_candidate_actions,
    format_recommendation_item,
)


def _actor(subject: str = "system", role: ActorRole = ActorRole.SYSTEM) -> Actor:
    return Actor(subject=subject, role=role)


def _event(
    *,
    event_id: str,
    version: int,
    event_type: EventType,
    payload: dict | None = None,
    evidence_refs: tuple[str, ...] = (),
    run_id: str = "run-1",
    incident_id: str = "inc-1",
) -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id,
        stream_id=incident_id,
        stream_version=version,
        event_type=event_type,
        schema_version=1,
        occurred_at="2026-12-03T02:10:00+00:00",
        recorded_at="2026-12-03T02:10:01+00:00",
        actor=_actor(),
        entity_id=incident_id,
        correlation_id=run_id,
        run_id=run_id,
        payload=payload or {},
        evidence_refs=evidence_refs,
    )


def _incident(
    *,
    severity: Severity = Severity.SEV_1,
    lifecycle: LifecycleState = LifecycleState.ATTRIBUTED,
    impact: ImpactSummary | None = None,
    attribution: Attribution | None = None,
    gaps: tuple[str, ...] = (),
    degraded_sources: tuple[str, ...] = (),
    sli_refs: tuple[str, ...] = ("ev-sli-1",),
) -> IncidentView:
    return IncidentView(
        incident_id="inc-1",
        run_id="run-1",
        as_of="2026-12-03T02:10:05+00:00",
        version=4,
        lifecycle=lifecycle,
        processing=ProcessingStatus.COMPLETED,
        decision=HumanDecisionState.PENDING,
        severity=severity,
        severity_reason="Measured error budget burn",
        scope=Scope(environment="prod", service="payments-api", route="/v1/pay"),
        impact=impact,
        sli_refs=sli_refs,
        attribution=attribution,
        gaps=gaps,
        degraded_sources=degraded_sources,
    )


def test_build_incident_brief_measured_sev1_with_attribution() -> None:
    attr = Attribution(
        id="attr-1",
        decision=AttributionDecision.CONFIRMED,
        ranked_candidates=CandidateSet(
            candidates=(
                CauseCandidate(
                    id="cand-1",
                    mechanism="connection_pool_exhaustion",
                    entity="ledger-service",
                    field="trafficPolicy.connectionPool.tcp.maxConnections",
                    previous="1024",
                    current="128",
                    change_ref="ev-chg-1",
                    support=("ev-metric-1",),
                ),
            ),
            ranking_version="v1",
            ranking_basis="ordinal",
        ),
        findings=(
            FieldFinding(
                entity="ledger-service",
                field="trafficPolicy.connectionPool.tcp.maxConnections",
                previous="1024",
                current="128",
                change_ref="ev-chg-1",
                evidence_refs=("ev-chg-1",),
            ),
        ),
        reason="DestinationRule maxConnections tightened prior to pool exhaustion.",
    )
    inc = _incident(
        severity=Severity.SEV_1,
        lifecycle=LifecycleState.AWAITING_APPROVAL,
        impact=ImpactSummary(
            observed="503 upstream connect errors on /v1/pay",
            potential="Checkout failures across merchants",
            users_failed_requests=84,
            attempts=120,
            merchant_count=12,
            amplification=1.43,
        ),
        attribution=attr,
    )
    events = (
        _event(event_id="evt-1", version=1, event_type=EventType.INCIDENT_DETECTED, evidence_refs=("ev-metric-1",)),
        _event(event_id="evt-2", version=2, event_type=EventType.CAUSE_ATTRIBUTED, evidence_refs=("ev-chg-1", "ev-metric-1")),
    )
    sli_summary = {
        "good": 316,
        "bad": 84,
        "total": 400,
        "tiers": [
            {
                "tier_name": "page_fast",
                "burn_short": 14.4,
                "burn_long": None,
                "threshold": 14.4,
            }
        ],
        "exclusions": [{"reason": "healthcheck"}],
    }

    brief = build_incident_brief(inc, events, provenance="live", sli_summary=sli_summary)

    assert brief["incident_id"] == "inc-1"
    assert brief["run_id"] == "run-1"
    assert brief["provenance"] == "live"
    assert brief["generated_by"] == "deterministic"
    assert brief["version"] == 4
    assert "SEV-1" in brief["problem"]
    assert "84/400" in brief["problem"]
    assert "14.4" in brief["problem"]
    assert "1 exclusion(s)" in brief["problem"]
    assert "503 upstream connect errors" in brief["impact"]
    assert "amplification=1.43x" in brief["impact"]
    assert "Confirmed cause: ledger-service" in brief["cause"]
    assert "1024 -> 128" in brief["cause"]
    assert any("burn_long is None" in item for item in brief["uncertainty"])
    assert "approval" in brief["next_action"].lower()
    assert brief["evidence_refs"] == ["ev-sli-1", "ev-metric-1", "ev-chg-1"]


def test_build_incident_brief_canary_sev2_with_learning_review_and_severity_event() -> None:
    inc = _incident(
        severity=Severity.SEV_2,
        lifecycle=LifecycleState.ATTRIBUTING,
        impact=None,
        attribution=None,
        gaps=("TRACE_NOT_FOUND",),
        degraded_sources=("tempo",),
        sli_refs=(),
    )
    events = (
        _event(event_id="evt-1", version=1, event_type=EventType.INCIDENT_DETECTED, evidence_refs=("ev-req-1",)),
        _event(
            event_id="evt-2",
            version=2,
            event_type=EventType.SEVERITY_CHANGED,
            payload={
                "severity": "SEV-2",
                "impact": {
                    "observed": "Canary 500s on kyc-service",
                    "potential": "KYC verification delays",
                    "users_failed_requests": None,
                    "attempts": None,
                    "amplification": None,
                },
            },
        ),
    )
    learning_review = {
        "selected_ref": "evt-1:TRACE_NOT_FOUND",
        "options": [
            {
                "ref": "evt-1:TRACE_NOT_FOUND",
                "gap": "TRACE_NOT_FOUND",
                "question": "Can you retrieve the missing trace linked to the affected request log?",
                "evidence_refs": ["ev-req-1"],
            }
        ],
    }

    brief = build_incident_brief(
        inc,
        events,
        provenance="fixture",
        sli_summary={"good": None, "bad": None, "total": None, "tiers": []},
        learning_review=learning_review,
    )

    assert "SEV-2" in brief["problem"]
    assert "partial or unmeasured" in brief["problem"]
    assert "Canary 500s on kyc-service" in brief["impact"]
    assert "failed requests=0" not in brief["impact"]
    assert "ATTRIBUTOR_UNAVAILABLE" in brief["cause"]
    assert any("ATTRIBUTOR_UNAVAILABLE" in u for u in brief["uncertainty"])
    assert any("TRACE_NOT_FOUND" in u for u in brief["uncertainty"])
    assert any("tempo" in u for u in brief["uncertainty"])
    assert any("missing trace" in u for u in brief["uncertainty"])
    assert brief["evidence_refs"] == ["ev-req-1"]


def test_build_incident_brief_missing_sli_persisted_agent_step_and_l0_kill_switch() -> None:
    inc = _incident(
        severity=Severity.UNATTRIBUTED,
        lifecycle=LifecycleState.DETECTED,
        impact=None,
        attribution=None,
        sli_refs=(),
    )
    events = (
        _event(event_id="evt-1", version=1, event_type=EventType.INCIDENT_DETECTED, evidence_refs=("ev-syn-1",)),
        _event(
            event_id="evt-2",
            version=2,
            event_type=EventType.AGENT_STEP_RECORDED,
            payload={
                "reasoning_summary": "Observed retry amplification on fx-rates-service.",
                "evidence_refs": ["ev-syn-1", "ev-syn-2"],
            },
        ),
        _event(
            event_id="evt-3",
            version=3,
            event_type=EventType.CONTROL_CHANGED,
            payload={"kill_switch_enabled": True, "autonomy_level": "L0"},
        ),
    )

    brief = build_incident_brief(inc, events, provenance="synthetic_generated", sli_summary=None)

    assert "SLI is unmeasured" in brief["problem"]
    assert brief["impact"] == "Impact metrics not yet measured"
    assert "unconfirmed agent observation" in brief["cause"].lower()
    assert "ATTRIBUTOR_UNAVAILABLE" in brief["cause"]
    assert "Observed retry amplification on fx-rates-service." in brief["cause"]
    assert any("SLI_UNMEASURED" in u for u in brief["uncertainty"])
    assert "kill switch" in brief["next_action"].lower()
    assert "bypass" not in brief["next_action"].lower()
    assert brief["evidence_refs"] == ["ev-syn-1", "ev-syn-2"]


def test_build_candidate_actions_requires_grounded_revisions_and_evidence() -> None:
    inc = _incident()
    revisions = [
        {
            "id": "CFG-1",
            "object_kind": "DestinationRule",
            "object_name": "ledger-service",
            "field": "trafficPolicy.connectionPool.tcp.maxConnections",
            "previous_value": "1024",
            "current_value": "128",
            "commit_sha": "abc1234",
            "path": "mesh/destinationrules/ledger-service.yaml",
        }
    ]

    assert build_candidate_actions(inc, [], evidence_refs=("ev-1",)) == ()
    assert build_candidate_actions(inc, revisions, evidence_refs=()) == ()
    assert build_candidate_actions(inc, [{"id": "CFG-NO-TARGET", "field": "x"}], evidence_refs=("ev-1",)) == ()

    actions = build_candidate_actions(inc, revisions, evidence_refs=("ev-1", "ev-1", "ev-2"))
    assert len(actions) == 1
    act = actions[0]
    assert act.ladder_level is RecoveryLadder.ROLL_BACK
    assert act.operation is ActionOperation.OPEN_REVERT_PR
    assert act.idempotency_class is IdempotencyClass.NON_IDEMPOTENT
    assert act.requires_approval is True
    assert act.reversible is True
    assert act.target == "ledger-service"
    assert act.evidence_refs == ("ev-1", "ev-2")
    assert "128" in act.expected_effect and "1024" in act.expected_effect
    assert act.undo_description


def test_format_recommendation_item_pass_hold_refuse_and_never_authorizes_execution() -> None:
    inc = _incident()
    revisions = [
        {
            "id": "CFG-2",
            "object_kind": "VirtualService",
            "object_name": "fx-rates-service",
            "field": "http[0].retries.attempts",
            "previous_value": "0",
            "current_value": "2",
            "commit_sha": "def5678",
        }
    ]
    action = build_candidate_actions(inc, revisions, evidence_refs=("ev-1",))[0]

    # 1. PASS case (authorized human approval recorded, L2, no kill switch, argocd synced)
    snap_pass = SafetySnapshot(
        incident_id="inc-1",
        incident_version=4,
        target="fx-rates-service",
        target_revision="def5678",
        controller_state="argocd:synced",
        actor=_actor("lead-1", ActorRole.SRE_LEAD),
        autonomy_level=AutonomyLevel.L2,
        kill_switch_enabled=False,
        kill_version=1,
        policy_version="policy-v1",
        evaluated_at="2026-12-03T02:10:05+00:00",
        approval_refs=("apr-1",),
        evidence_refs=("ev-1",),
    )
    trace_pass = evaluate_guards(action, snap_pass)
    rec_pass = format_recommendation_item(
        action, trace_pass, kill_switch_active=False, autonomy_level=AutonomyLevel.L2
    )
    assert trace_pass.effective_decision is GuardOutcome.PASS
    assert rec_pass["advisory_status"] == "eligible_for_proposal"
    assert rec_pass["execution_authorized"] is False
    assert rec_pass["real_remediation_enabled"] is False
    assert "REAL_REMEDIATION_DISABLED" in rec_pass["execution_blockers"]
    assert "APPROVAL_REQUIRED" in rec_pass["execution_blockers"]

    # 2. HOLD case (EMERGENCY_HOLD and RECENT_HUMAN_CHANGE)
    snap_hold = SafetySnapshot(
        incident_id="inc-1",
        incident_version=4,
        target="fx-rates-service",
        target_revision="def5678",
        controller_state="argocd:synced",
        actor=_actor("oncall-1", ActorRole.SRE_ON_CALL),
        autonomy_level=AutonomyLevel.L2,
        kill_switch_enabled=False,
        kill_version=1,
        policy_version="policy-v1",
        evaluated_at="2026-12-03T02:10:05+00:00",
        human_change_at="2026-12-03T02:05:05+00:00",
        emergency_change=True,
        approval_refs=(),
        evidence_refs=("ev-1",),
    )
    trace_hold = evaluate_guards(action, snap_hold)
    rec_hold = format_recommendation_item(
        action, trace_hold, kill_switch_active=False, autonomy_level=AutonomyLevel.L2
    )
    assert trace_hold.effective_decision is GuardOutcome.HOLD
    assert rec_hold["advisory_status"] == "held_by_policy"
    assert rec_hold["execution_authorized"] is False
    assert rec_hold["real_remediation_enabled"] is False
    assert "EMERGENCY_HOLD" in rec_hold["execution_blockers"]
    assert "RECENT_HUMAN_CHANGE" in rec_hold["execution_blockers"]
    assert rec_hold["required_roles"]

    # 3. REFUSE case (kill switch active / L0)
    snap_refuse = SafetySnapshot(
        incident_id="inc-1",
        incident_version=4,
        target="fx-rates-service",
        target_revision="def5678",
        controller_state="argocd:synced",
        actor=_actor("agent-local", ActorRole.AGENT),
        autonomy_level=AutonomyLevel.L0,
        kill_switch_enabled=True,
        kill_version=2,
        policy_version="policy-v1",
        evaluated_at="2026-12-03T02:10:05+00:00",
        evidence_refs=("ev-1",),
    )
    trace_refuse = evaluate_guards(action, snap_refuse)
    rec_refuse = format_recommendation_item(
        action, trace_refuse, kill_switch_active=True, autonomy_level=AutonomyLevel.L0
    )
    assert trace_refuse.effective_decision is GuardOutcome.REFUSE
    assert rec_refuse["advisory_status"] == "refused_by_policy"
    assert rec_refuse["execution_authorized"] is False
    assert rec_refuse["real_remediation_enabled"] is False
    assert "KILL_SWITCH_ACTIVE_L0" in rec_refuse["execution_blockers"]
    assert "AUTONOMY_LEVEL" in rec_refuse["execution_blockers"]
    assert "sre_lead" in rec_refuse["required_roles"]

    # 4. REFUSE case with CONTROLLER_CONFLICT (out-of-band mutation against self-heal controller)
    oob_action = PlannedAction(
        id="act-oob",
        ladder_level=RecoveryLadder.ROLL_BACK,
        operation=ActionOperation.ROLL_BACK,
        target="fx-rates-service",
        args={"target": "fx-rates-service"},
        idempotency_class=IdempotencyClass.NON_IDEMPOTENT,
        reversible=True,
        undo_description="Undo rollback",
        radius="service",
        expected_effect="Direct rollback",
        precondition="Test",
        requires_approval=True,
        evidence_refs=("ev-1",),
        digest="deadbeef",
    )
    snap_ctl = SafetySnapshot(
        incident_id="inc-1",
        incident_version=4,
        target="fx-rates-service",
        target_revision="def5678",
        controller_state="argocd:self_heal=true",
        actor=_actor("oncall-1", ActorRole.SRE_ON_CALL),
        autonomy_level=AutonomyLevel.L2,
        kill_switch_enabled=False,
        kill_version=1,
        policy_version="policy-v1",
        evaluated_at="2026-12-03T02:10:05+00:00",
        approval_refs=("apr-1",),
        evidence_refs=("ev-1",),
    )
    trace_ctl = evaluate_guards(oob_action, snap_ctl)
    rec_ctl = format_recommendation_item(
        oob_action, trace_ctl, kill_switch_active=False, autonomy_level=AutonomyLevel.L2
    )
    assert trace_ctl.effective_decision is GuardOutcome.REFUSE
    assert rec_ctl["advisory_status"] == "refused_by_policy"
    assert "CONTROLLER_CONFLICT" in rec_ctl["execution_blockers"]
    assert "mesh_owner" in rec_ctl["required_roles"]
    assert rec_ctl["execution_authorized"] is False
    assert rec_ctl["real_remediation_enabled"] is False
