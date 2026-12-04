"""Tests for shared DTOs, Result/Gap, and Akib's Revision 2 evidence seam."""

from dataclasses import FrozenInstanceError
import pytest

from backend.contracts import (
    Anomaly,
    Attribution,
    AttributionDecision,
    CandidateSet,
    CauseCandidate,
    ChangeEffectKind,
    ChangeRecord,
    ChangeSource,
    Contradiction,
    DataQuality,
    DependencyGraph,
    EvidenceBundle,
    EvidenceGap,
    EvidenceJoin,
    EvidenceKind,
    EvidenceRef,
    FieldFinding,
    Gap,
    GraphEdge,
    GraphEdgeBasis,
    GraphEdgeRelation,
    GraphNode,
    GraphNodeKind,
    JoinMethod,
    Precedents,
    Result,
    RunContext,
    Scope,
    TimeWindow,
    is_causal_change_candidate,
    validate_attribution,
    validate_evidence_bundle,
)


def _ctx() -> RunContext:
    return RunContext(
        run_id="run-1",
        scope=Scope(environment="prod", service="ledger-service"),
        as_of="2026-12-02T20:05:00Z",
        config_version="v1",
        adapter_profile="fixture",
        correlation_id="corr-1",
    )


def test_result_ok_and_gap_semantics() -> None:
    ok_empty = Result.ok(())
    assert ok_empty.is_ok and not ok_empty.is_gap
    assert ok_empty.value == ()

    ok_none = Result.ok(None)
    assert ok_none.is_ok and ok_none.value is None

    gap_res: Result[str] = Result.from_gap(
        Gap(code="SOURCE_UNAVAILABLE", source="loki", retryable=True, detail="timeout")
    )
    assert gap_res.is_gap and not gap_res.is_ok
    assert gap_res.gap is not None and gap_res.gap.code == "SOURCE_UNAVAILABLE"


def test_dtos_are_frozen() -> None:
    ctx = _ctx()
    with pytest.raises(FrozenInstanceError):
        ctx.run_id = "other"  # type: ignore[misc]


def test_evidence_bundle_and_corrected_a_dual_findings() -> None:
    ctx = _ctx()
    ev_met = EvidenceRef(
        id="ev-met-1",
        run_id=ctx.run_id,
        kind=EvidenceKind.METRIC,
        entity_ref="ledger-service",
        source_ref="prom:1",
        raw_digest="d1",
        adapter="fixture",
        quality=DataQuality.PARTIAL,
    )
    ev_chg = EvidenceRef(
        id="ev-chg-1",
        run_id=ctx.run_id,
        kind=EvidenceKind.CHANGE,
        entity_ref="DestinationRule/ledger-service",
        source_ref="git:a41f9c2",
        raw_digest="d2",
        adapter="fixture",
        quality=DataQuality.MEASURED,
    )
    bundle = EvidenceBundle(
        id="eb-1",
        run_id=ctx.run_id,
        window=TimeWindow(start="2026-12-02T20:00:00Z", end="2026-12-02T20:05:00Z", step_s=1),
        evidence=(ev_met, ev_chg),
        joins=(
            EvidenceJoin(
                left_id="ev-met-1",
                right_id="ev-chg-1",
                method=JoinMethod.TEMPORAL_SEMANTIC,
                matched_fields=(),
                reason="Change precedes pending overflow",
            ),
        ),
        missing=(
            EvidenceGap(
                code="LONG_WINDOW_MISSING",
                source="metrics",
                detail="1h window unavailable in compact fixture",
                retryable=False,
            ),
        ),
        contradictions=(
            Contradiction(
                id="con-1",
                claim="Pod crash",
                evidence_refs=("ev-met-1",),
                reason="All replicas Ready",
            ),
        ),
        graph=DependencyGraph(
            nodes=(
                GraphNode(
                    id="n-svc",
                    kind=GraphNodeKind.SERVICE,
                    entity_ref="ledger-service",
                    label="ledger-service",
                    evidence_refs=("ev-met-1",),
                ),
                GraphNode(
                    id="n-cfg",
                    kind=GraphNodeKind.CONFIGURATION,
                    entity_ref="DestinationRule/ledger-service",
                    label="DestinationRule/ledger-service",
                    evidence_refs=("ev-chg-1",),
                ),
            ),
            edges=(
                GraphEdge(
                    id="edge-1",
                    source_id="n-cfg",
                    target_id="n-svc",
                    relation=GraphEdgeRelation.CONFIGURES,
                    basis=GraphEdgeBasis.DECLARED,
                    evidence_refs=("ev-chg-1",),
                ),
            ),
        ),
        affected_routes=("/v1/payments/authorize",),
    )
    assert validate_evidence_bundle(bundle) == []

    findings = (
        FieldFinding(
            entity="DestinationRule/ledger-service",
            field="trafficPolicy.connectionPool.tcp.maxConnections",
            previous="200",
            current="20",
            change_ref="a41f9c2",
            evidence_refs=("ev-chg-1",),
        ),
        FieldFinding(
            entity="DestinationRule/ledger-service",
            field="trafficPolicy.connectionPool.http.http1MaxPendingRequests",
            previous="1024",
            current="10",
            change_ref="a41f9c2",
            evidence_refs=("ev-chg-1",),
        ),
    )
    attribution = Attribution(
        id="attr-1",
        decision=AttributionDecision.CONFIRMED,
        ranked_candidates=CandidateSet(
            candidates=(
                CauseCandidate(
                    id="cand-1",
                    mechanism="http1_pending_overflow",
                    entity="DestinationRule/ledger-service",
                    change_ref="a41f9c2",
                    fields=findings,
                    score=0.95,
                    support=("ev-met-1", "ev-chg-1"),
                ),
            ),
            ranking_version="v1",
            ranking_basis="deterministic_features",
        ),
        findings=findings,
        reason="Same commit tightened both tcp.maxConnections and http1MaxPendingRequests.",
    )
    assert validate_attribution(attribution, bundle) == []

    anomaly = Anomaly(
        id="anom-1",
        run_id=ctx.run_id,
        scope=ctx.scope,
        window=bundle.window,
        observed_at=ctx.as_of,
        reason_code="HIGH_SHORT_BURN",
        quality=DataQuality.PARTIAL,
    )
    precedents = Precedents(corrections=(), version="v1")
    assert anomaly.run_id == ctx.run_id
    assert precedents.version == "v1"


def test_evidence_validation_rejects_cross_run_dangling_and_empty_exact_join() -> None:
    bad_ref = EvidenceRef(
        id="ev-other",
        run_id="run-OTHER",
        kind=EvidenceKind.LOG,
        entity_ref="ledger-service",
        source_ref="loki:1",
        raw_digest="x",
        adapter="fixture",
        quality=DataQuality.MEASURED,
    )
    bundle = EvidenceBundle(
        id="eb-bad",
        run_id="run-1",
        window=TimeWindow(start="2026-12-02T20:00:00Z", end="2026-12-02T20:05:00Z"),
        evidence=(bad_ref,),
        joins=(
            EvidenceJoin(
                left_id="ev-other",
                right_id="ev-missing",
                method=JoinMethod.EXACT,
                matched_fields=(),
                reason="bad exact join",
            ),
        ),
        graph=DependencyGraph(
            nodes=(),
            edges=(
                GraphEdge(
                    id="e-bad",
                    source_id="missing-src",
                    target_id="missing-dst",
                    relation=GraphEdgeRelation.CALLS,
                    basis=GraphEdgeBasis.OBSERVED,
                ),
            ),
        ),
    )
    errors = validate_evidence_bundle(bundle)
    assert any("run-OTHER" in e for e in errors)
    assert any("ev-missing" in e for e in errors)
    assert any("matched_fields" in e for e in errors)
    assert any("missing-src" in e for e in errors)


def test_read_only_k8s_audit_excluded_as_causal_candidate() -> None:
    ro = ChangeRecord(
        id="chg-ro",
        run_id="run-1",
        source=ChangeSource.K8S_AUDIT,
        effect_kind=ChangeEffectKind.READ_ONLY,
        operation="get",
        target="DestinationRule/ledger-service",
        source_ref="audit:1",
    )
    mut = ChangeRecord(
        id="chg-mut",
        run_id="run-1",
        source=ChangeSource.GIT,
        effect_kind=ChangeEffectKind.MUTATION,
        operation="commit",
        target="DestinationRule/ledger-service",
        source_ref="git:a41f9c2",
    )
    assert not is_causal_change_candidate(ro)
    assert is_causal_change_candidate(mut)
