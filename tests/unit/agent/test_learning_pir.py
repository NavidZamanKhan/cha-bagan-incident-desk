"""Unit tests for Step A10 — R14 correction precedent reuse, calibration, and grounded PIR."""

import ast
from dataclasses import FrozenInstanceError
import pathlib
import sys

import pytest

from backend.contracts import (
    Actor,
    ActorRole,
    Attribution,
    AttributionDecision,
    BudgetBasis,
    CandidateSet,
    CauseCandidate,
    Correction,
    EffectReceipt,
    ErrorBudget,
    EventEnvelope,
    EventType,
    FieldFinding,
    HumanDecisionState,
    ImpactSummary,
    IncidentView,
    LifecycleState,
    Precedents,
    ProcessingStatus,
    RankingFeature,
    ReceiptStatus,
    Scope,
    Severity,
    Verification,
    VerificationDisposition,
)
from backend.intelligence.agent.learning import (
    CalibrationMetrics,
    LabelledRunOutcome,
    PrecedentMatch,
    active_corrections,
    build_feature_signature,
    compute_calibration,
    match_precedents,
)
from backend.intelligence.agent.pir import (
    UngroundedCitationError,
    generate_post_incident_review,
)

ROOT = pathlib.Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_correction(
    corr_id: str,
    *,
    scope: Scope,
    feature_signature: str,
    version: int = 1,
    valid_from: str = "2026-12-01T00:00:00Z",
    supersedes: str | None = None,
    evidence_refs: tuple[str, ...] = ("ev-1",),
) -> Correction:
    return Correction(
        id=corr_id,
        scope=scope,
        before={"cause": "old"},
        after={"cause": "new"},
        evidence_refs=evidence_refs,
        reviewer="sre-lead",
        rationale="Verified operator correction",
        feature_signature=feature_signature,
        version=version,
        valid_from=valid_from,
        supersedes=supersedes,
    )


def _make_event(
    event_id: str,
    *,
    incident_id: str = "inc-1",
    run_id: str = "run-1",
    stream_version: int = 1,
    recorded_at: str = "2026-12-04T10:00:00Z",
    event_type: EventType = EventType.INCIDENT_DETECTED,
    evidence_refs: tuple[str, ...] = (),
) -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id,
        stream_id=incident_id,
        stream_version=stream_version,
        event_type=event_type,
        schema_version=1,
        occurred_at="2026-12-02T20:00:00Z",
        recorded_at=recorded_at,
        actor=Actor(subject="system", role=ActorRole.SYSTEM),
        entity_id=incident_id,
        correlation_id="corr-1",
        run_id=run_id,
        evidence_refs=evidence_refs,
    )


def _make_incident(
    *,
    incident_id: str = "inc-1",
    run_id: str = "run-1",
    lifecycle: LifecycleState = LifecycleState.RESOLVED,
    severity: Severity = Severity.SEV_1,
    severity_reason: str = "Checkout 5xx burn > 14.4x",
    impact: ImpactSummary | None = None,
    budget: ErrorBudget | None = None,
    attribution: Attribution | None = None,
    verification: Verification | None = None,
    gaps: tuple[str, ...] = (),
    degraded_sources: tuple[str, ...] = (),
) -> IncidentView:
    return IncidentView(
        incident_id=incident_id,
        run_id=run_id,
        as_of="2026-12-02T20:15:00Z",
        version=4,
        lifecycle=lifecycle,
        processing=ProcessingStatus.COMPLETED,
        decision=HumanDecisionState.CONFIRMED,
        severity=severity,
        severity_reason=severity_reason,
        scope=Scope(environment="prod", service="checkout", route="/api/pay"),
        impact=impact,
        attribution=attribution,
        verification=verification,
        budget=budget,
        gaps=gaps,
        degraded_sources=degraded_sources,
    )


def _make_attribution(
    *,
    decision: AttributionDecision = AttributionDecision.CONFIRMED,
    finding_refs: tuple[str, ...] = ("ev-1",),
    support_refs: tuple[str, ...] = ("ev-2",),
    against_refs: tuple[str, ...] = (),
    reason: str = "Timeout lowered from 5000ms to 100ms in virtualservice.",
    alternative: str | None = None,
) -> Attribution:
    finding = FieldFinding(
        entity="checkout-vs",
        field="spec.http[0].timeout",
        previous="5000ms",
        current="100ms",
        change_ref="chg-1",
        evidence_refs=finding_refs,
    )
    candidate = CauseCandidate(
        id="cand-1",
        mechanism="timeout_reduction",
        entity="checkout-vs",
        field="spec.http[0].timeout",
        previous="5000ms",
        current="100ms",
        change_ref="chg-1",
        fields=(finding,),
        score=9.5,
        features=(
            RankingFeature(
                name="temporal_overlap",
                value=True,
                evidence_refs=support_refs,
                contribution=5.0,
            ),
        ),
        support=support_refs,
        against=against_refs,
    )
    return Attribution(
        id="attr-1",
        decision=decision,
        ranked_candidates=CandidateSet(
            candidates=(candidate,),
            ranking_version="r1",
            ranking_basis="deterministic_ordinal",
        ),
        findings=(finding,) if decision != AttributionDecision.ABSTAINED else (),
        reason=reason,
        alternative=alternative,
    )


# ---------------------------------------------------------------------------
# 1. Correction precedent reuse tests (learning.py)
# ---------------------------------------------------------------------------


def test_build_feature_signature_is_canonical_and_deterministic() -> None:
    s1 = Scope(
        environment="  PROD ",
        service="Checkout",
        route="/API/Pay",
        merchant="M-1",
        cluster="us-east-1",
        subset="canary",
    )
    s2 = Scope(
        environment="prod",
        service="checkout",
        route="/api/pay",
        merchant="m-1",
        cluster="us-east-1",
        subset="canary",
    )
    sig1 = build_feature_signature(s1, mechanism=" Retry_Storm ", field=" spec.retries ")
    sig2 = build_feature_signature(s2, mechanism="retry_storm", field="spec.retries")
    assert sig1 == sig2
    assert sig1 == (
        "env=prod|service=checkout|route=/api/pay|merchant=m-1|"
        "cluster=us-east-1|subset=canary|mechanism=retry_storm|field=spec.retries"
    )

    with pytest.raises(ValueError, match="Scope.environment"):
        build_feature_signature(Scope(environment="   "))


def test_active_corrections_filters_supersession_chains_and_orders_deterministically() -> None:
    scope = Scope(environment="prod", service="checkout")
    c1 = _make_correction("corr-1", scope=scope, feature_signature="sig-a", version=1)
    c2 = _make_correction(
        "corr-2", scope=scope, feature_signature="sig-a", version=2, supersedes="corr-1"
    )
    c3 = _make_correction(
        "corr-3", scope=scope, feature_signature="sig-a", version=3, supersedes="corr-2"
    )
    c_other_b = _make_correction("corr-b", scope=scope, feature_signature="sig-b", version=2)
    c_other_a = _make_correction("corr-a", scope=scope, feature_signature="sig-c", version=2)

    precedents_fwd = Precedents(corrections=(c1, c2, c3, c_other_b, c_other_a))
    precedents_rev = Precedents(corrections=(c_other_a, c_other_b, c3, c2, c1))

    active_fwd = active_corrections(precedents_fwd)
    active_rev = active_corrections(precedents_rev)

    assert [c.id for c in active_fwd] == ["corr-3", "corr-a", "corr-b"]
    assert active_fwd == active_rev


def test_match_precedents_enforces_environment_and_scope_isolation() -> None:
    sig = build_feature_signature(
        Scope(environment="prod", service="checkout", route="/api/pay"),
        mechanism="timeout",
        field="timeout_ms",
    )
    staging_same_sig = _make_correction(
        "corr-staging",
        scope=Scope(environment="staging", service="checkout", route="/api/pay"),
        feature_signature=sig,
        version=5,
    )
    other_service = _make_correction(
        "corr-other-svc",
        scope=Scope(environment="prod", service="billing", route="/api/pay"),
        feature_signature=sig,
        version=5,
    )
    other_route = _make_correction(
        "corr-other-route",
        scope=Scope(environment="prod", service="checkout", route="/api/refund"),
        feature_signature=sig,
        version=5,
    )
    prod_valid = _make_correction(
        "corr-prod-ok",
        scope=Scope(environment="prod", service="checkout", route="/api/pay"),
        feature_signature=sig,
        version=1,
    )

    precedents = Precedents(
        corrections=(staging_same_sig, other_service, other_route, prod_valid)
    )
    query_scope = Scope(environment="prod", service="checkout", route="/api/pay")

    matches = match_precedents(precedents, query_scope, feature_signature=sig)
    assert len(matches) == 1
    assert matches[0].correction.id == "corr-prod-ok"
    assert matches[0].signature_exact is True
    assert matches[0].matched_fields == ("environment", "service", "route")

    # Blank environment never matches anything
    assert match_precedents(precedents, Scope(environment=""), feature_signature=sig) == ()


def test_match_precedents_deterministic_ranking_and_limit() -> None:
    query_scope = Scope(
        environment="prod",
        service="checkout",
        route="/api/pay",
        merchant="m-1",
        cluster="c-1",
        subset="v2",
    )
    target_sig = build_feature_signature(query_scope, mechanism="retry_storm")

    # Superseded exact match must be ignored completely
    superseded_exact = _make_correction(
        "corr-old",
        scope=query_scope,
        feature_signature=target_sig,
        version=1,
    )
    # Exact signature, 2 matched fields (env, service) -> rank #2 (behind exact+3 fields)
    exact_2_fields = _make_correction(
        "corr-exact-2",
        scope=Scope(environment="prod", service="checkout"),
        feature_signature=target_sig,
        version=10,
        supersedes="corr-old",
    )
    # Exact signature, 3 matched fields -> rank #1
    exact_3_fields = _make_correction(
        "corr-exact-3",
        scope=Scope(environment="prod", service="checkout", route="/api/pay"),
        feature_signature=target_sig,
        version=1,
    )
    # Non-exact signature, 6 matched fields -> rank #3
    scope_6_fields = _make_correction(
        "corr-scope-6",
        scope=query_scope,
        feature_signature="other-sig",
        version=1,
    )
    # Non-exact signature, 3 matched fields, version 3 -> rank #4
    scope_3_v3 = _make_correction(
        "corr-scope-3-v3",
        scope=Scope(environment="prod", service="checkout", route="/api/pay"),
        feature_signature="other-sig-2",
        version=3,
    )
    # Non-exact signature, 3 matched fields, version 2, tie-break by id -> rank #5 vs #6
    scope_3_v2_a = _make_correction(
        "corr-scope-3-v2-a",
        scope=Scope(environment="prod", service="checkout", route="/api/pay"),
        feature_signature="other-sig-3",
        version=2,
    )
    scope_3_v2_b = _make_correction(
        "corr-scope-3-v2-b",
        scope=Scope(environment="prod", service="checkout", route="/api/pay"),
        feature_signature="other-sig-4",
        version=2,
    )

    precedents = Precedents(
        corrections=(
            scope_3_v2_b,
            superseded_exact,
            scope_6_fields,
            scope_3_v2_a,
            exact_2_fields,
            scope_3_v3,
            exact_3_fields,
        )
    )

    all_matches = match_precedents(
        precedents, query_scope, feature_signature=target_sig, limit=10
    )
    assert [m.correction.id for m in all_matches] == [
        "corr-exact-3",
        "corr-exact-2",
        "corr-scope-6",
        "corr-scope-3-v3",
        "corr-scope-3-v2-a",
        "corr-scope-3-v2-b",
    ]
    assert all_matches[0].signature_exact is True
    assert all_matches[2].signature_exact is False
    assert len(all_matches[2].matched_fields) == 6
    assert all_matches[0].match_score > all_matches[1].match_score > all_matches[2].match_score

    # Limit respected
    top_3 = match_precedents(precedents, query_scope, feature_signature=target_sig, limit=3)
    assert len(top_3) == 3
    assert [m.correction.id for m in top_3] == [
        "corr-exact-3",
        "corr-exact-2",
        "corr-scope-6",
    ]
    assert match_precedents(precedents, query_scope, limit=0) == ()

    # PrecedentMatch is frozen
    with pytest.raises(FrozenInstanceError):
        top_3[0].match_score = 0.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# 2. Calibration math tests (learning.py)
# ---------------------------------------------------------------------------


def test_compute_calibration_empty_and_zero_denominators_return_none() -> None:
    empty = compute_calibration(())
    assert isinstance(empty, CalibrationMetrics)
    assert empty.total_runs == 0
    assert empty.labelled_page_runs == 0
    assert empty.page_tp == 0
    assert empty.page_fp == 0
    assert empty.page_tn == 0
    assert empty.page_fn == 0
    assert empty.page_precision is None
    assert empty.page_recall is None
    assert empty.labelled_attribution_runs == 0
    assert empty.attribution_hits == 0
    assert empty.attribution_accuracy is None
    assert empty.abstention_count == 0
    assert empty.labelled_severity_runs == 0
    assert empty.severity_hits == 0
    assert empty.severity_accuracy is None
    assert empty.grounded_checks == 0
    assert empty.grounded_passes == 0
    assert empty.grounded_rate is None
    assert empty.unlabelled_runs == 0

    # Only true negatives -> precision denom (tp+fp)=0 and recall denom (tp+fn)=0 => None
    tn_only = compute_calibration(
        (
            LabelledRunOutcome(
                run_id="r-tn-1",
                predicted_page=False,
                actual_page=False,
                predicted_cause=None,
                actual_cause=None,
            ),
            LabelledRunOutcome(
                run_id="r-tn-2",
                predicted_page=False,
                actual_page=False,
                predicted_cause=None,
                actual_cause=None,
            ),
        )
    )
    assert tn_only.labelled_page_runs == 2
    assert tn_only.page_tn == 2
    assert tn_only.page_precision is None
    assert tn_only.page_recall is None
    assert tn_only.unlabelled_runs == 0


def test_compute_calibration_mixed_labelled_abstained_and_unlabelled_runs() -> None:
    outcomes = (
        # Run 1: TP page, exact attribution hit (case/space normalized), severity hit, grounded pass
        LabelledRunOutcome(
            run_id="r-1",
            predicted_page=True,
            actual_page=True,
            predicted_cause=" Timeout_Reduction ",
            actual_cause="timeout_reduction",
            predicted_severity=Severity.SEV_1,
            actual_severity=Severity.SEV_1,
            abstained=False,
            evidence_grounded=True,
            label_source="postmortem",
        ),
        # Run 2: FP page, attribution miss, severity miss, grounded fail
        LabelledRunOutcome(
            run_id="r-2",
            predicted_page=True,
            actual_page=False,
            predicted_cause="wrong_cause",
            actual_cause="retry_storm",
            predicted_severity=Severity.SEV_1,
            actual_severity=Severity.SEV_2,
            abstained=False,
            evidence_grounded=False,
            label_source="postmortem",
        ),
        # Run 3: FN page, abstained attribution (not counted as hit or miss), severity hit, grounded pass
        LabelledRunOutcome(
            run_id="r-3",
            predicted_page=False,
            actual_page=True,
            predicted_cause=None,
            actual_cause="dns_failure",
            predicted_severity=Severity.SEV_2,
            actual_severity=Severity.SEV_2,
            abstained=True,
            evidence_grounded=True,
            label_source="operator_review",
        ),
        # Run 4: TN page, attribution hit, no severity label, no grounding check
        LabelledRunOutcome(
            run_id="r-4",
            predicted_page=False,
            actual_page=False,
            predicted_cause="no_incident",
            actual_cause="no_incident",
            predicted_severity=Severity.SEV_3,
            actual_severity=None,
            abstained=False,
            evidence_grounded=None,
        ),
        # Run 5: Completely unlabelled run -> must increment unlabelled_runs and never hit/miss
        LabelledRunOutcome(
            run_id="r-5",
            predicted_page=True,
            actual_page=None,
            predicted_cause="something",
            actual_cause=None,
            predicted_severity=Severity.SEV_1,
            actual_severity=None,
            abstained=False,
            evidence_grounded=None,
        ),
        # Run 6: Unlabelled abstained run with grounding check only
        LabelledRunOutcome(
            run_id="r-6",
            predicted_page=None,
            actual_page=None,
            predicted_cause=None,
            actual_cause="   ",
            abstained=True,
            evidence_grounded=True,
        ),
    )

    metrics = compute_calibration(outcomes)
    assert metrics.total_runs == 6
    assert metrics.unlabelled_runs == 2

    # Paging: TP=1 (r-1), FP=1 (r-2), FN=1 (r-3), TN=1 (r-4)
    assert metrics.labelled_page_runs == 4
    assert metrics.page_tp == 1
    assert metrics.page_fp == 1
    assert metrics.page_tn == 1
    assert metrics.page_fn == 1
    assert metrics.page_precision == pytest.approx(0.5)
    assert metrics.page_recall == pytest.approx(0.5)

    # Attribution: r-1 hit, r-2 miss, r-4 hit; r-3 abstained; r-5 & r-6 unlabelled
    assert metrics.labelled_attribution_runs == 3
    assert metrics.attribution_hits == 2
    assert metrics.attribution_accuracy == pytest.approx(2 / 3)
    assert metrics.abstention_count == 2

    # Severity: r-1 hit, r-2 miss, r-3 hit
    assert metrics.labelled_severity_runs == 3
    assert metrics.severity_hits == 2
    assert metrics.severity_accuracy == pytest.approx(2 / 3)

    # Grounding: r-1 pass, r-2 fail, r-3 pass, r-6 pass
    assert metrics.grounded_checks == 4
    assert metrics.grounded_passes == 3
    assert metrics.grounded_rate == pytest.approx(0.75)

    with pytest.raises(ValueError, match="run_id"):
        LabelledRunOutcome(
            run_id="   ",
            predicted_page=None,
            actual_page=None,
            predicted_cause=None,
            actual_cause=None,
        )


# ---------------------------------------------------------------------------
# 3. Grounded Post-Incident Review tests (pir.py)
# ---------------------------------------------------------------------------


def test_pir_verifies_events_and_orders_timeline_deterministically() -> None:
    incident = _make_incident(
        impact=ImpactSummary(
            observed="5xx spike on /api/pay",
            potential="Payment failures",
            users_failed_requests=120,
            attempts=340,
            merchant_count=3,
            amplification=2.83,
        ),
        budget=ErrorBudget(
            horizon_s=2592000,
            allowance=0.001,
            spent=0.0002,
            remaining=0.0008,
            basis=BudgetBasis.MEASURED,
        ),
        attribution=_make_attribution(finding_refs=("ev-1",), support_refs=("ev-2",)),
        verification=Verification(
            id="ver-1",
            action_ref="cmd-1",
            cause_removed=True,
            symptom_resolved=True,
            hold_start="2026-12-02T20:10:00Z",
            hold_end="2026-12-02T20:15:00Z",
            coverage=1.0,
            sli_refs=("sli-1",),
            disposition=VerificationDisposition.PASS,
        ),
    )
    # Intentionally unsorted events with same stream_version tie-broken by recorded_at then event_id
    events = (
        _make_event("evt-3", stream_version=3, recorded_at="2026-12-04T10:00:03Z", evidence_refs=("ev-3",)),
        _make_event("evt-2b", stream_version=2, recorded_at="2026-12-04T10:00:02Z", evidence_refs=("ev-2",)),
        _make_event("evt-2a", stream_version=2, recorded_at="2026-12-04T10:00:02Z", evidence_refs=("ev-1",)),
        _make_event("evt-1", stream_version=1, recorded_at="2026-12-04T10:00:01Z", evidence_refs=("ev-1",)),
    )
    receipt = EffectReceipt(
        command_id="cmd-1",
        status=ReceiptStatus.APPLIED,
        effect_key="eff-1",
        target="checkout-vs",
        evidence_refs=("ev-3",),
    )
    correction = _make_correction(
        "corr-1",
        scope=incident.scope,
        feature_signature="sig-1",
        evidence_refs=("ev-2",),
    )

    pir = generate_post_incident_review(
        incident,
        events,
        verified_evidence_refs={"ev-1", "ev-2", "ev-3"},
        receipts=(receipt,),
        corrections=(correction,),
        strict_citations=True,
    )

    assert pir.incident_id == "inc-1"
    assert pir.run_id == "run-1"
    assert pir.timeline_event_ids == ("evt-1", "evt-2a", "evt-2b", "evt-3")
    assert pir.evidence_refs == ("ev-1", "ev-2", "ev-3")
    assert pir.impact == incident.impact
    assert pir.budget == incident.budget
    assert pir.verification == incident.verification
    assert pir.actions == (receipt,)
    assert pir.corrections == (correction,)
    assert pir.gaps == ()
    assert "checkout-vs.spec.http[0].timeout" in pir.causal_narrative
    assert "Verification: passed" in pir.causal_narrative
    assert "corr-1" in pir.causal_narrative


def test_pir_rejects_events_from_other_incident_or_run() -> None:
    incident = _make_incident(incident_id="inc-1", run_id="run-1")

    with pytest.raises(ValueError, match="entity="):
        generate_post_incident_review(
            incident,
            (_make_event("evt-bad", incident_id="inc-other", run_id="run-1"),),
        )

    with pytest.raises(ValueError, match="run_id="):
        generate_post_incident_review(
            incident,
            (_make_event("evt-bad", incident_id="inc-1", run_id="run-other"),),
        )


def test_pir_strict_citations_raises_on_invented_ref_and_non_strict_excludes_with_gap() -> None:
    incident = _make_incident(
        attribution=_make_attribution(
            finding_refs=("ev-1", "ev-invented-finding"),
            support_refs=("ev-2",),
        )
    )
    events = (_make_event("evt-1", evidence_refs=("ev-1",)),)
    receipt = EffectReceipt(
        command_id="cmd-1",
        status=ReceiptStatus.APPLIED,
        effect_key="eff-1",
        target="checkout-vs",
        evidence_refs=("ev-1", "ev-invented-receipt"),
    )
    correction = _make_correction(
        "corr-1",
        scope=incident.scope,
        feature_signature="sig-1",
        evidence_refs=("ev-2", "ev-invented-corr"),
    )

    with pytest.raises(UngroundedCitationError) as exc_info:
        generate_post_incident_review(
            incident,
            events,
            verified_evidence_refs={"ev-1", "ev-2"},
            receipts=(receipt,),
            corrections=(correction,),
            strict_citations=True,
        )
    assert "ev-invented-finding" in exc_info.value.ungrounded_refs
    assert "ev-invented-receipt" in exc_info.value.ungrounded_refs
    assert "ev-invented-corr" in exc_info.value.ungrounded_refs

    # Non-strict drops all ungrounded citations everywhere and appends explicit gap codes
    pir = generate_post_incident_review(
        incident,
        events,
        verified_evidence_refs={"ev-1", "ev-2"},
        receipts=(receipt,),
        corrections=(correction,),
        strict_citations=False,
    )
    assert pir.evidence_refs == ("ev-1", "ev-2")
    assert pir.actions[0].evidence_refs == ("ev-1",)
    assert pir.corrections[0].evidence_refs == ("ev-2",)
    assert "UNGROUNDED_CITATION_EXCLUDED:ev-invented-finding" in pir.gaps
    assert "UNGROUNDED_CITATION_EXCLUDED:ev-invented-receipt" in pir.gaps
    assert "UNGROUNDED_CITATION_EXCLUDED:ev-invented-corr" in pir.gaps


def test_pir_without_supplied_verified_refs_grounds_against_events_and_receipts_only() -> None:
    incident = _make_incident(
        attribution=_make_attribution(
            finding_refs=("ev-event", "ev-unseen"),
            support_refs=("ev-receipt",),
        )
    )
    events = (_make_event("evt-1", evidence_refs=("ev-event",)),)
    receipt = EffectReceipt(
        command_id="cmd-1",
        status=ReceiptStatus.APPLIED,
        effect_key="eff-1",
        target="checkout-vs",
        evidence_refs=("ev-receipt",),
    )

    pir = generate_post_incident_review(
        incident,
        events,
        verified_evidence_refs=None,
        receipts=(receipt,),
        strict_citations=True,
    )
    assert pir.evidence_refs == ("ev-event", "ev-receipt")
    assert "ev-unseen" not in pir.evidence_refs
    assert "UNGROUNDED_CITATION_EXCLUDED:ev-unseen" in pir.gaps


def test_pir_preserves_none_and_never_claims_passed_verification_or_invented_cause() -> None:
    incident = _make_incident(
        lifecycle=LifecycleState.NEEDS_REVIEW,
        severity=Severity.UNATTRIBUTED,
        impact=None,
        budget=None,
        attribution=None,
        verification=None,
        gaps=("LOG_SOURCE_TIMEOUT",),
        degraded_sources=("loki",),
    )

    pir = generate_post_incident_review(
        incident,
        (),
        verified_evidence_refs=(),
        strict_citations=True,
    )

    assert pir.impact is None
    assert pir.budget is None
    assert pir.verification is None
    assert pir.timeline_event_ids == ()
    assert pir.evidence_refs == ()
    assert "LOG_SOURCE_TIMEOUT" in pir.gaps
    assert "DEGRADED_SOURCE:loki" in pir.gaps
    assert "MISSING_TIMELINE_EVENTS" in pir.gaps
    assert "MISSING_ATTRIBUTION" in pir.gaps
    assert "MISSING_IMPACT_SUMMARY" in pir.gaps
    assert "MISSING_ERROR_BUDGET" in pir.gaps
    assert "MISSING_VERIFICATION" in pir.gaps
    assert "Attribution: unavailable" in pir.causal_narrative
    assert "Verification: not performed" in pir.causal_narrative
    assert "Verification: passed" not in pir.causal_narrative

    # Incomplete verification (cause_removed=None) must NOT claim passed
    incomplete_ver = Verification(
        id="ver-inc",
        action_ref="cmd-1",
        cause_removed=None,
        symptom_resolved=True,
        hold_start="2026-12-02T20:10:00Z",
        hold_end=None,
        coverage=0.5,
        sli_refs=("sli-1",),
        disposition=VerificationDisposition.HOLD,
        remaining_gap="HOLD_WINDOW_OPEN",
    )
    inc_ver = _make_incident(
        lifecycle=LifecycleState.VERIFYING,
        attribution=_make_attribution(
            decision=AttributionDecision.ABSTAINED,
            finding_refs=(),
            support_refs=(),
            reason="Missing trace evidence",
            alternative="Collect mesh traces",
        ),
        verification=incomplete_ver,
    )
    pir_inc = generate_post_incident_review(inc_ver, (), verified_evidence_refs=())
    assert pir_inc.verification is incomplete_ver
    assert "ATTRIBUTION_ABSTAINED" in pir_inc.gaps
    assert "VERIFICATION_INCOMPLETE" in pir_inc.gaps
    assert "HOLD_WINDOW_OPEN" in pir_inc.gaps
    assert "Attribution: abstained" in pir_inc.causal_narrative
    assert "Verification: passed" not in pir_inc.causal_narrative
    assert "cause_removed=unknown" in pir_inc.causal_narrative


# ---------------------------------------------------------------------------
# 4. Pure-core AST import boundary test (AGENTS.md §3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("filename", ["learning.py", "pir.py"])
def test_learning_and_pir_pure_core_ast_imports(filename: str) -> None:
    path = ROOT / "backend" / "intelligence" / "agent" / filename
    assert path.exists(), f"Missing expected module {path}"

    allowed_top = set(sys.stdlib_module_names) | {"backend"}
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in allowed_top, f"{filename} imports forbidden {alias.name!r}"
                if top == "backend":
                    assert alias.name.startswith(
                        ("backend.contracts", "backend.intelligence.agent")
                    ), f"{filename} imports forbidden backend module {alias.name!r}"
        elif isinstance(node, ast.ImportFrom):
            if node.module is None:
                continue
            top = node.module.split(".")[0]
            assert top in allowed_top, f"{filename} imports forbidden {node.module!r}"
            if top == "backend":
                assert node.module.startswith(
                    ("backend.contracts", "backend.intelligence.agent")
                ), f"{filename} imports forbidden backend module {node.module!r}"
