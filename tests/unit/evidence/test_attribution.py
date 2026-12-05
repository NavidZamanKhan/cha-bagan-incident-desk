"""Comprehensive unit and Scenario A integration tests for attribution.py."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
from typing import Any

import pytest

from backend.adapters.changes.fixture_adapter import FixtureChangeEventAdapter
from backend.application.agent_bridge import (
    FixtureLogQuery,
    FixtureMetricsQuery,
    FixtureTraceQuery,
)
from backend.contracts.common import RunContext, Scope, TimeWindow
from backend.contracts.enums import (
    AttributionDecision,
    ChangeEffectKind,
    ChangeSource,
    DataQuality,
    EvidenceKind,
    GraphEdgeBasis,
    GraphEdgeRelation,
    GraphNodeKind,
    JoinMethod,
)
from backend.contracts.models import (
    Anomaly,
    ChangeRecord,
    Contradiction,
    Correction,
    DependencyGraph,
    EvidenceBundle,
    EvidenceGap,
    EvidenceJoin,
    EvidenceRef,
    GraphEdge,
    GraphNode,
    Precedents,
    QueryRef,
)
from backend.contracts.pipeline import AttributeFn
from backend.contracts.ports import Queries
from backend.contracts.validation import validate_attribution, validate_evidence_bundle
from backend.intelligence.evidence.attribution import (
    RANKING_BASIS,
    RANKING_VERSION,
    attribute,
)
from backend.intelligence.evidence.correlator import correlate

REPO_ROOT = Path(__file__).resolve().parents[3]
ATTRIBUTION_PATH = REPO_ROOT / "backend" / "intelligence" / "evidence" / "attribution.py"
SCENARIO_A_PATH = REPO_ROOT / "fixtures" / "corrected" / "scenario-A.compact.json"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _window(
    start: str = "2026-12-03T02:00:00+06:00",
    end: str = "2026-12-03T02:05:00+06:00",
) -> TimeWindow:
    return TimeWindow(start=start, end=end)


def _scope(
    *,
    environment: str = "prod",
    service: str | None = "payments-api",
    cluster: str | None = None,
    route: str | None = None,
) -> Scope:
    return Scope(environment=environment, service=service, cluster=cluster, route=route)


def _context(
    *,
    run_id: str = "run-1",
    scope: Scope | None = None,
    as_of: str = "2026-12-03T02:05:00+06:00",
) -> RunContext:
    return RunContext(
        run_id=run_id,
        scope=scope or _scope(),
        as_of=as_of,
        config_version="v1",
        adapter_profile="fixture-corrected",
        correlation_id="corr-1",
    )


def _ev(
    ev_id: str,
    *,
    run_id: str = "run-1",
    kind: EvidenceKind = EvidenceKind.METRIC,
    entity_ref: str = "ledger-service",
    source_ref: str = "src:1",
    observed_at: str | None = "2026-12-02T20:04:00Z",
    selector: str | None = None,
    quality: DataQuality = DataQuality.MEASURED,
) -> EvidenceRef:
    qref = (
        QueryRef(backend="fixture:metrics", template="metrics.range", selector=selector)
        if selector is not None
        else None
    )
    return EvidenceRef(
        id=ev_id,
        run_id=run_id,
        kind=kind,
        entity_ref=entity_ref,
        source_ref=source_ref,
        raw_digest=f"dig-{ev_id}",
        adapter="fixture",
        quality=quality,
        observed_at=observed_at,
        query_ref=qref,
    )


def _change(
    chg_id: str = "chg-1",
    *,
    run_id: str = "run-1",
    source: ChangeSource = ChangeSource.GIT,
    effect_kind: ChangeEffectKind = ChangeEffectKind.MUTATION,
    operation: str = "commit",
    target: str = "DestinationRule/ledger-service",
    source_ref: str = "CFG-014",
    field_path: str | None = "trafficPolicy.connectionPool.tcp.maxConnections",
    previous_value: str | None = "200",
    current_value: str | None = "20",
    committed_at: str | None = "2026-12-03T01:55:00+06:00",
    merged_at: str | None = "2026-12-03T01:55:30+06:00",
    synced_at: str | None = "2026-12-03T01:56:00+06:00",
    observed_at: str | None = None,
    revision: str | None = "a41f9c2",
    change_record_id: str | None = None,
) -> ChangeRecord:
    return ChangeRecord(
        id=chg_id,
        run_id=run_id,
        source=source,
        effect_kind=effect_kind,
        operation=operation,
        target=target,
        source_ref=source_ref,
        field_path=field_path,
        previous_value=previous_value,
        current_value=current_value,
        committed_at=committed_at,
        merged_at=merged_at,
        synced_at=synced_at,
        observed_at=observed_at,
        author="farhana@kolapata.example",
        revision=revision,
        change_record_id=change_record_id,
    )


def _standard_bundle(
    *,
    run_id: str = "run-1",
    window: TimeWindow | None = None,
    extra_evidence: tuple[EvidenceRef, ...] = (),
    extra_joins: tuple[EvidenceJoin, ...] = (),
    missing: tuple[EvidenceGap, ...] = (),
    contradictions: tuple[Contradiction, ...] = (),
    graph: DependencyGraph | None = None,
    affected_routes: tuple[str, ...] = ("/v1/payments/charge",),
) -> EvidenceBundle:
    ev_chg = _ev(
        "ev-chg-1",
        run_id=run_id,
        kind=EvidenceKind.CHANGE,
        entity_ref="DestinationRule/ledger-service",
        source_ref="CFG-014",
        observed_at="2026-12-02T19:56:00Z",
    )
    ev_met = _ev(
        "ev-met-overflow",
        run_id=run_id,
        kind=EvidenceKind.METRIC,
        entity_ref="payments-api",
        source_ref="MET-A3",
        selector="envoy_cluster_upstream_cx_overflow",
    )
    ev_log = _ev(
        "ev-log-err",
        run_id=run_id,
        kind=EvidenceKind.LOG,
        entity_ref="payments-api",
        source_ref="LOG-A1",
    )
    ev_span = _ev(
        "ev-span-err",
        run_id=run_id,
        kind=EvidenceKind.SPAN,
        entity_ref="payments-api",
        source_ref="derived:span:tr-a01/a1-cli",
    )
    joins = (
        EvidenceJoin(
            left_id="ev-chg-1",
            right_id="ev-met-overflow",
            method=JoinMethod.TEMPORAL_SEMANTIC,
            matched_fields=("entity_ref", "effective_timestamp"),
            reason="Temporal-semantic association only; not proven causation.",
        ),
        EvidenceJoin(
            left_id="ev-met-overflow",
            right_id="ev-log-err",
            method=JoinMethod.AGGREGATE,
            matched_fields=("reporter", "service", "upstream_cluster"),
            reason="Aggregate dimension alignment.",
        ),
        EvidenceJoin(
            left_id="ev-log-err",
            right_id="ev-span-err",
            method=JoinMethod.EXACT,
            matched_fields=("trace_id",),
            reason="Exact trace_id match.",
        ),
        *extra_joins,
    )
    return EvidenceBundle(
        id=f"eb-{run_id}-base",
        run_id=run_id,
        window=window or _window(),
        evidence=(ev_chg, ev_met, ev_log, ev_span, *extra_evidence),
        joins=joins,
        missing=missing,
        contradictions=contradictions,
        graph=graph or DependencyGraph(),
        affected_routes=affected_routes,
    )


def _feature_by_name(candidate: Any, name: str) -> Any:
    for feat in candidate.features:
        if feat.name == name:
            return feat
    raise AssertionError(f"Feature {name!r} not found on candidate {candidate.id}")


# ---------------------------------------------------------------------------
# 1. Protocol conformance, input validation, and AST purity
# ---------------------------------------------------------------------------


class TestProtocolAndPurity:
    def test_attribute_conforms_to_attribute_fn_protocol(self) -> None:
        assert isinstance(attribute, AttributeFn)

    def test_invalid_argument_types_raise_type_error(self) -> None:
        bundle = _standard_bundle()
        ctx = _context()
        prec = Precedents()
        with pytest.raises(TypeError):
            attribute("not-a-bundle", (), prec, ctx)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            attribute(bundle, "not-a-sequence", prec, ctx)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            attribute(bundle, ("not-a-change",), prec, ctx)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            attribute(bundle, (), "not-precedents", ctx)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            attribute(bundle, (), prec, "not-context")  # type: ignore[arg-type]

    def test_ast_pure_core_boundary(self) -> None:
        source = ATTRIBUTION_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(ATTRIBUTION_PATH))

        allowed_stdlib = set(sys.stdlib_module_names)
        forbidden_stdlib = {
            "os",
            "sys",
            "pathlib",
            "random",
            "secrets",
            "time",
            "uuid",
            "http",
            "urllib",
            "socket",
            "subprocess",
            "io",
            "tempfile",
            "shutil",
            "sqlite3",
            "logging",
        }
        forbidden_internal = {
            "backend.intelligence.evidence.dependency_graph",
            "backend.intelligence.evidence.correlator",
            "backend.intelligence.evidence.change_classifier",
        }

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    assert alias.name not in forbidden_internal
                    assert top not in forbidden_stdlib
                    assert (
                        top in allowed_stdlib
                        or alias.name.startswith("backend.contracts")
                        or alias.name == "backend.intelligence.evidence.target_normalizer"
                    ), f"Disallowed import: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                top = mod.split(".", 1)[0]
                assert mod not in forbidden_internal
                assert not mod.startswith("backend.adapters"), f"Adapter import forbidden: {mod}"
                assert top not in forbidden_stdlib, f"Forbidden stdlib import: {mod}"
                assert (
                    top in allowed_stdlib
                    or mod.startswith("backend.contracts")
                    or mod == "backend.intelligence.evidence.target_normalizer"
                ), f"Disallowed from-import: {mod}"
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    assert node.func.id != "open", "Direct file I/O forbidden"
                elif isinstance(node.func, ast.Attribute):
                    assert node.func.attr not in {"now", "utcnow", "today", "monotonic", "time"}


# ---------------------------------------------------------------------------
# 2. Conservative change eligibility
# ---------------------------------------------------------------------------


class TestChangeEligibility:
    def test_proven_field_delta_and_target_normalization(self) -> None:
        bundle = _standard_bundle()
        chg = _change(target="destinationrules/ledger-service.yaml")
        attr = attribute(bundle, (chg,), Precedents(), _context())

        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.PROPOSED
        assert attr.reviewer is None
        assert len(attr.findings) == 1
        f = attr.findings[0]
        assert f.entity == "DestinationRule/ledger-service"
        assert f.field == "trafficPolicy.connectionPool.tcp.maxConnections"
        assert f.previous == "200"
        assert f.current == "20"
        assert f.change_ref == "a41f9c2"
        assert f.evidence_refs == ("ev-chg-1",)

    def test_noop_change_excluded(self) -> None:
        bundle = _standard_bundle()
        noop = _change(previous_value="200", current_value="200")
        attr = attribute(bundle, (noop,), Precedents(), _context())

        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.ABSTAINED
        assert attr.ranked_candidates.candidates == ()
        assert attr.findings == ()
        assert "no-op" in attr.reason.lower()

    @pytest.mark.parametrize(
        "field_path,prev_val,curr_val",
        [
            (None, "200", "20"),
            ("   ", "200", "20"),
            ("trafficPolicy.connectionPool.tcp.maxConnections", None, "20"),
            ("trafficPolicy.connectionPool.tcp.maxConnections", "200", None),
            (None, None, None),
        ],
    )
    def test_incomplete_mutation_excluded(
        self,
        field_path: str | None,
        prev_val: str | None,
        curr_val: str | None,
    ) -> None:
        bundle = _standard_bundle()
        incomplete = _change(
            field_path=field_path,
            previous_value=prev_val,
            current_value=curr_val,
        )
        attr = attribute(bundle, (incomplete,), Precedents(), _context())

        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.ABSTAINED
        assert attr.ranked_candidates.candidates == ()
        assert attr.findings == ()

    def test_read_only_events_never_root_candidates(self) -> None:
        bundle = _standard_bundle()
        ro_changes = (
            _change(
                "chg-ro-1",
                source=ChangeSource.K8S_AUDIT,
                effect_kind=ChangeEffectKind.READ_ONLY,
                operation="get",
                source_ref="K8S-1",
                observed_at="2026-12-03T01:56:00+06:00",
            ),
            _change(
                "chg-ro-2",
                source=ChangeSource.K8S_AUDIT,
                effect_kind=ChangeEffectKind.READ_ONLY,
                operation="list",
                source_ref="K8S-2",
                observed_at="2026-12-03T01:56:05+06:00",
            ),
            _change(
                "chg-ro-3",
                source=ChangeSource.K8S_AUDIT,
                effect_kind=ChangeEffectKind.READ_ONLY,
                operation="watch",
                source_ref="K8S-3",
                observed_at="2026-12-03T01:56:10+06:00",
            ),
        )
        attr = attribute(bundle, ro_changes, Precedents(), _context())

        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.ABSTAINED
        assert attr.ranked_candidates.candidates == ()
        assert "read-only" in attr.reason.lower()

    def test_unknown_effect_never_proven_mutation(self) -> None:
        bundle = _standard_bundle()
        unk = _change(effect_kind=ChangeEffectKind.UNKNOWN, operation="mystery-op")
        attr = attribute(bundle, (unk,), Precedents(), _context())

        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.ABSTAINED
        assert attr.ranked_candidates.candidates == ()
        assert "unknown-effect" in attr.reason.lower()

    def test_reconciliation_alone_never_independent_root_mutation(self) -> None:
        bundle = _standard_bundle()
        recon = _change(
            "chg-recon",
            source=ChangeSource.GITOPS,
            effect_kind=ChangeEffectKind.RECONCILIATION,
            operation="sync",
            source_ref="ARGO-1",
            synced_at="2026-12-03T01:56:00+06:00",
        )
        attr = attribute(bundle, (recon,), Precedents(), _context())

        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.ABSTAINED
        assert attr.ranked_candidates.candidates == ()
        assert "reconciliation" in attr.reason.lower()

    def test_successful_reconciliation_corroborates_git_commit_only_mutation(self) -> None:
        ev_recon = _ev(
            "ev-recon-ok",
            kind=EvidenceKind.CONTROLLER,
            entity_ref="DestinationRule/ledger-service",
            source_ref="ARGO-SYNC-1",
            observed_at="2026-12-02T19:56:00Z",
        )
        bundle = _standard_bundle(extra_evidence=(ev_recon,))
        git_commit_only = _change(
            "chg-git-1",
            committed_at="2026-12-03T01:55:00+06:00",
            merged_at=None,
            synced_at=None,
            observed_at=None,
        )
        recon_ok = _change(
            "chg-recon-1",
            source=ChangeSource.GITOPS,
            effect_kind=ChangeEffectKind.RECONCILIATION,
            operation="sync",
            source_ref="ARGO-SYNC-1",
            field_path=None,
            previous_value=None,
            current_value=None,
            committed_at=None,
            merged_at=None,
            synced_at="2026-12-03T01:56:00+06:00",
            revision="a41f9c2",
        )

        attr_without_recon = attribute(bundle, (git_commit_only,), Precedents(), _context())
        attr_with_recon = attribute(bundle, (git_commit_only, recon_ok), Precedents(), _context())

        assert validate_attribution(attr_without_recon, bundle) == []
        assert validate_attribution(attr_with_recon, bundle) == []
        assert attr_with_recon.decision is AttributionDecision.PROPOSED
        c_no = attr_without_recon.ranked_candidates.candidates[0]
        c_yes = attr_with_recon.ranked_candidates.candidates[0]
        assert c_yes.score is not None and c_no.score is not None
        assert c_yes.score > c_no.score
        assert _feature_by_name(c_yes, "application_timing_verification").value == (
            "reconciliation_synced_corroborated"
        )
        assert "ev-recon-ok" in c_yes.support
        assert not any(g.code == "APPLICATION_SYNC_UNVERIFIED" for g in c_yes.missing)

    @pytest.mark.parametrize("bad_op", ["sync-skipped", "skipped", "failed", "error", "aborted"])
    def test_failed_or_skipped_reconciliation_never_claims_application(self, bad_op: str) -> None:
        ev_recon = _ev(
            "ev-recon-bad",
            kind=EvidenceKind.CONTROLLER,
            entity_ref="DestinationRule/ledger-service",
            source_ref="ARGO-BAD",
            observed_at="2026-12-02T19:56:00Z",
        )
        bundle = _standard_bundle(extra_evidence=(ev_recon,))
        git_commit_only = _change(
            "chg-git-1",
            committed_at="2026-12-03T01:55:00+06:00",
            merged_at=None,
            synced_at=None,
        )
        recon_bad = _change(
            "chg-recon-bad",
            source=ChangeSource.GITOPS,
            effect_kind=ChangeEffectKind.RECONCILIATION,
            operation=bad_op,
            source_ref="ARGO-BAD",
            field_path=None,
            previous_value=None,
            current_value=None,
            committed_at=None,
            merged_at=None,
            synced_at="2026-12-03T01:56:00+06:00",
            revision="a41f9c2",
        )

        attr = attribute(bundle, (git_commit_only, recon_bad), Precedents(), _context())
        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.ABSTAINED
        assert attr.findings == ()
        cand = attr.ranked_candidates.candidates[0]
        assert "ev-recon-bad" in cand.against
        assert "ev-recon-bad" not in cand.support
        assert any(g.code == "RECONCILIATION_NOT_APPLIED" for g in cand.missing)

    def test_reconciliation_with_field_delta_still_never_root_candidate(self) -> None:
        bundle = _standard_bundle()
        recon_with_diff = _change(
            "chg-recon-diff",
            source=ChangeSource.GITOPS,
            effect_kind=ChangeEffectKind.RECONCILIATION,
            operation="sync",
            source_ref="ARGO-DIFF",
            field_path="trafficPolicy.connectionPool.tcp.maxConnections",
            previous_value="200",
            current_value="20",
            synced_at="2026-12-03T01:56:00+06:00",
        )
        attr = attribute(bundle, (recon_with_diff,), Precedents(), _context())
        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.ABSTAINED
        assert attr.ranked_candidates.candidates == ()


# ---------------------------------------------------------------------------
# 3. Timestamp semantics
# ---------------------------------------------------------------------------


class TestTimestampSemantics:
    def test_missing_and_invalid_timestamps_surface_gaps_and_abstain(self) -> None:
        bundle = _standard_bundle()
        missing_ts = _change(committed_at=None, merged_at=None, synced_at=None, observed_at=None)
        attr_missing = attribute(bundle, (missing_ts,), Precedents(), _context())
        assert validate_attribution(attr_missing, bundle) == []
        assert attr_missing.decision is AttributionDecision.ABSTAINED
        cand_m = attr_missing.ranked_candidates.candidates[0]
        assert any(g.code == "CHANGE_TIMESTAMP_MISSING" for g in cand_m.missing)

        naive_ts = _change(
            committed_at="2026-12-03T01:55:00",  # naive
            merged_at="2026-12-03T01:55:30-00:00",  # unknown offset
            synced_at="not-a-timestamp",  # invalid
            observed_at=None,
        )
        attr_naive = attribute(bundle, (naive_ts,), Precedents(), _context())
        assert validate_attribution(attr_naive, bundle) == []
        assert attr_naive.decision is AttributionDecision.ABSTAINED
        cand_n = attr_naive.ranked_candidates.candidates[0]
        gap_codes = {g.code for g in cand_n.missing}
        assert "INVALID_TIMESTAMP" in gap_codes
        assert "CHANGE_TIMESTAMP_MISSING" in gap_codes

    def test_git_committed_at_only_vs_merged_at_vs_synced_at_ranking(self) -> None:
        ev_chg_commit = _ev(
            "ev-chg-commit",
            kind=EvidenceKind.CHANGE,
            entity_ref="DestinationRule/ledger-service",
            source_ref="CFG-COMMIT",
            observed_at="2026-12-02T19:55:00Z",
        )
        ev_chg_merged = _ev(
            "ev-chg-merged",
            kind=EvidenceKind.CHANGE,
            entity_ref="DestinationRule/ledger-service",
            source_ref="CFG-MERGED",
            observed_at="2026-12-02T19:55:30Z",
        )
        bundle = _standard_bundle(
            extra_evidence=(ev_chg_commit, ev_chg_merged),
            extra_joins=(
                EvidenceJoin(
                    left_id="ev-chg-commit",
                    right_id="ev-met-overflow",
                    method=JoinMethod.TEMPORAL_SEMANTIC,
                    matched_fields=("entity_ref", "effective_timestamp"),
                    reason="Temporal-semantic association only; not proven causation.",
                ),
                EvidenceJoin(
                    left_id="ev-chg-merged",
                    right_id="ev-met-overflow",
                    method=JoinMethod.TEMPORAL_SEMANTIC,
                    matched_fields=("entity_ref", "effective_timestamp"),
                    reason="Temporal-semantic association only; not proven causation.",
                ),
            ),
        )
        c_synced = _change(
            "chg-synced",
            source_ref="CFG-014",
            revision="rev-synced",
            committed_at="2026-12-03T01:55:00+06:00",
            merged_at="2026-12-03T01:55:30+06:00",
            synced_at="2026-12-03T01:56:00+06:00",
        )
        c_merged = _change(
            "chg-merged",
            source_ref="CFG-MERGED",
            revision="rev-merged",
            committed_at="2026-12-03T01:55:00+06:00",
            merged_at="2026-12-03T01:55:30+06:00",
            synced_at=None,
        )
        c_commit = _change(
            "chg-commit",
            source_ref="CFG-COMMIT",
            revision="rev-commit",
            committed_at="2026-12-03T01:55:00+06:00",
            merged_at=None,
            synced_at=None,
        )

        attr = attribute(bundle, (c_commit, c_merged, c_synced), Precedents(), _context())
        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.PROPOSED

        ordered = attr.ranked_candidates.candidates
        assert [c.change_ref for c in ordered] == ["rev-synced", "rev-merged", "rev-commit"]
        assert ordered[0].score > ordered[1].score > ordered[2].score  # type: ignore[operator]
        assert not any(g.code == "APPLICATION_SYNC_UNVERIFIED" for g in ordered[0].missing)
        assert any(g.code == "APPLICATION_SYNC_UNVERIFIED" for g in ordered[1].missing)
        assert any(g.code == "APPLICATION_SYNC_UNVERIFIED" for g in ordered[2].missing)
        assert "outranks runner-up" in attr.reason.lower()
        assert attr.alternative is not None and "rev-merged" in attr.alternative

    def test_change_after_anomaly_window_abstains(self) -> None:
        bundle = _standard_bundle()
        late = _change(
            committed_at="2026-12-03T02:06:00+06:00",
            merged_at="2026-12-03T02:06:30+06:00",
            synced_at="2026-12-03T02:07:00+06:00",
        )
        attr = attribute(bundle, (late,), Precedents(), _context())
        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.ABSTAINED
        cand = attr.ranked_candidates.candidates[0]
        assert any(g.code == "CHANGE_AFTER_ANOMALY_WINDOW" for g in cand.missing)
        assert _feature_by_name(cand, "temporal_precedence").contribution < 0

    @pytest.mark.parametrize("src", [ChangeSource.K8S_AUDIT, ChangeSource.FEATURE_FLAG])
    def test_live_observed_at_verified_for_k8s_audit_and_feature_flag(
        self, src: ChangeSource
    ) -> None:
        bundle = _standard_bundle()
        live_chg = _change(
            f"chg-{src.value}",
            source=src,
            operation="patch" if src is ChangeSource.K8S_AUDIT else "toggle",
            committed_at=None,
            merged_at=None,
            synced_at=None,
            observed_at="2026-12-03T01:56:00+06:00",
        )
        attr = attribute(bundle, (live_chg,), Precedents(), _context())
        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.PROPOSED
        cand = attr.ranked_candidates.candidates[0]
        assert _feature_by_name(cand, "application_timing_verification").value == (
            "observed_at_verified"
        )
        assert not any(g.code == "APPLICATION_SYNC_UNVERIFIED" for g in cand.missing)


# ---------------------------------------------------------------------------
# 4. Dual findings, support, counter-evidence, contradictions, missing gaps
# ---------------------------------------------------------------------------


class TestEvidenceAndCounterEvidence:
    def test_multiple_field_changes_in_one_commit_remain_distinct_findings(self) -> None:
        ev_chg_2 = _ev(
            "ev-chg-2",
            kind=EvidenceKind.CHANGE,
            entity_ref="DestinationRule/ledger-service",
            source_ref="CFG-014b",
            observed_at="2026-12-02T19:56:00Z",
        )
        bundle = _standard_bundle(
            extra_evidence=(ev_chg_2,),
            extra_joins=(
                EvidenceJoin(
                    left_id="ev-chg-2",
                    right_id="ev-met-overflow",
                    method=JoinMethod.TEMPORAL_SEMANTIC,
                    matched_fields=("entity_ref", "effective_timestamp"),
                    reason="Temporal-semantic association only; not proven causation.",
                ),
            ),
        )
        c1 = _change(
            "chg-1",
            source_ref="CFG-014",
            field_path="trafficPolicy.connectionPool.tcp.maxConnections",
            previous_value="200",
            current_value="20",
            revision="a41f9c2",
        )
        c2 = _change(
            "chg-2",
            source_ref="CFG-014b",
            field_path="trafficPolicy.connectionPool.http.http1MaxPendingRequests",
            previous_value="1024",
            current_value="10",
            revision="a41f9c2",
        )

        attr = attribute(bundle, (c1, c2), Precedents(), _context())
        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.PROPOSED
        assert len(attr.ranked_candidates.candidates) == 1
        cand = attr.ranked_candidates.candidates[0]
        assert cand.field is None  # not collapsed into one field string
        assert len(cand.fields) == 2
        assert len(attr.findings) == 2
        by_field = {f.field: f for f in attr.findings}
        assert by_field["trafficPolicy.connectionPool.tcp.maxConnections"].previous == "200"
        assert by_field["trafficPolicy.connectionPool.tcp.maxConnections"].current == "20"
        assert by_field["trafficPolicy.connectionPool.tcp.maxConnections"].evidence_refs == ("ev-chg-1",)
        assert by_field["trafficPolicy.connectionPool.http.http1MaxPendingRequests"].previous == "1024"
        assert by_field["trafficPolicy.connectionPool.http.http1MaxPendingRequests"].current == "10"
        assert by_field["trafficPolicy.connectionPool.http.http1MaxPendingRequests"].evidence_refs == ("ev-chg-2",)
        assert cand.mechanism == "connection_pool_and_pending_queue_overflow"

    def test_healthy_destination_counter_evidence_and_contradictions(self) -> None:
        ev_ready = _ev(
            "ev-met-ready",
            kind=EvidenceKind.METRIC,
            entity_ref="ledger-service",
            source_ref="MET-A8",
            selector="kube_deployment_status_replicas_ready",
        )
        ev_healthy_log = _ev(
            "ev-log-healthy",
            kind=EvidenceKind.LOG,
            entity_ref="ledger-service",
            source_ref="LOG-A3",
        )
        ev_healthy_span = _ev(
            "ev-span-healthy",
            kind=EvidenceKind.SPAN,
            entity_ref="ledger-service",
            source_ref="derived:span:tr-a03/a3-srv",
        )
        contradiction = Contradiction(
            id="con-run-1-abc",
            claim="Trace tr-a01 on payments-api shows both error log and OK-only spans.",
            evidence_refs=("ev-log-err", "ev-span-err"),
            reason="Incompatible outcomes on same trace/service.",
        )
        missing_gap = EvidenceGap(
            code="TRACE_NOT_FOUND",
            source="fixture:traces",
            detail="Trace tr-a02 absent from fixture",
            retryable=False,
            related_refs=("ev-log-err",),
        )
        bundle_clean = _standard_bundle(
            extra_evidence=(ev_ready, ev_healthy_log, ev_healthy_span),
            extra_joins=(
                EvidenceJoin(
                    left_id="ev-chg-1",
                    right_id="ev-met-ready",
                    method=JoinMethod.TEMPORAL_SEMANTIC,
                    matched_fields=("entity_ref", "effective_timestamp"),
                    reason="Temporal-semantic association only; not proven causation.",
                ),
                EvidenceJoin(
                    left_id="ev-log-healthy",
                    right_id="ev-span-healthy",
                    method=JoinMethod.EXACT,
                    matched_fields=("trace_id",),
                    reason="Exact trace_id match.",
                ),
            ),
            missing=(missing_gap,),
        )
        bundle_contradicted = _standard_bundle(
            extra_evidence=(ev_ready, ev_healthy_log, ev_healthy_span),
            extra_joins=bundle_clean.joins[3:],
            missing=(missing_gap,),
            contradictions=(contradiction,),
        )

        attr_clean = attribute(bundle_clean, (_change(),), Precedents(), _context())
        attr_con = attribute(bundle_contradicted, (_change(),), Precedents(), _context())

        assert validate_attribution(attr_clean, bundle_clean) == []
        assert validate_attribution(attr_con, bundle_contradicted) == []

        c_clean = attr_clean.ranked_candidates.candidates[0]
        assert {"ev-met-ready", "ev-log-healthy", "ev-span-healthy"} <= set(c_clean.against)
        assert "ev-met-ready" not in c_clean.support
        assert "ev-log-healthy" not in c_clean.support
        assert {"ev-chg-1", "ev-met-overflow", "ev-log-err", "ev-span-err"} <= set(c_clean.support)
        assert any(g.code == "TRACE_NOT_FOUND" for g in c_clean.missing)

        c_con = attr_con.ranked_candidates.candidates[0]
        assert {"ev-log-err", "ev-span-err"} <= set(c_con.against)
        assert c_con.score < c_clean.score  # type: ignore[operator]
        assert _feature_by_name(c_con, "counter_evidence_and_contradictions").value["contradictions"] == 1


# ---------------------------------------------------------------------------
# 5. Empty graph vs populated DependencyGraph
# ---------------------------------------------------------------------------


class TestDependencyGraphIntegration:
    def test_empty_graph_vs_populated_observed_and_declared_graph(self) -> None:
        # Telemetry is on payments-api with NO TEMPORAL_SEMANTIC join to DestinationRule/ledger-service
        ev_chg = _ev(
            "ev-chg-1",
            kind=EvidenceKind.CHANGE,
            entity_ref="DestinationRule/ledger-service",
            source_ref="CFG-014",
        )
        ev_met_pay = _ev(
            "ev-met-pay",
            kind=EvidenceKind.METRIC,
            entity_ref="payments-api",
            source_ref="MET-A3",
            selector="envoy_cluster_upstream_cx_overflow",
        )
        ev_met_ledger = _ev(
            "ev-met-ledger",
            kind=EvidenceKind.METRIC,
            entity_ref="ledger-service",
            source_ref="MET-A7",
            selector="istio_requests_total",
        )
        nodes = (
            GraphNode(
                id="n-dr",
                kind=GraphNodeKind.CONFIGURATION,
                entity_ref="DestinationRule/ledger-service",
                label="DestinationRule/ledger-service",
                evidence_refs=("ev-chg-1",),
                service="ledger-service",
            ),
            GraphNode(
                id="n-ledger",
                kind=GraphNodeKind.SERVICE,
                entity_ref="ledger-service",
                label="ledger-service",
                evidence_refs=("ev-met-ledger",),
                service="ledger-service",
            ),
            GraphNode(
                id="n-pay",
                kind=GraphNodeKind.SERVICE,
                entity_ref="payments-api",
                label="payments-api",
                evidence_refs=("ev-met-pay",),
                service="payments-api",
            ),
        )
        declared_graph = DependencyGraph(
            nodes=nodes,
            edges=(
                GraphEdge(
                    id="e-cfg",
                    source_id="n-dr",
                    target_id="n-ledger",
                    relation=GraphEdgeRelation.CONFIGURES,
                    basis=GraphEdgeBasis.DECLARED,
                    evidence_refs=("ev-chg-1",),
                ),
                GraphEdge(
                    id="e-calls-decl",
                    source_id="n-pay",
                    target_id="n-ledger",
                    relation=GraphEdgeRelation.CALLS,
                    basis=GraphEdgeBasis.DECLARED,
                    evidence_refs=(),
                ),
            ),
        )
        observed_graph = DependencyGraph(
            nodes=nodes,
            edges=(
                declared_graph.edges[0],
                GraphEdge(
                    id="e-calls-obs",
                    source_id="n-pay",
                    target_id="n-ledger",
                    relation=GraphEdgeRelation.CALLS,
                    basis=GraphEdgeBasis.OBSERVED,
                    evidence_refs=("ev-met-pay",),
                ),
            ),
        )

        def _make_bundle(g: DependencyGraph) -> EvidenceBundle:
            return EvidenceBundle(
                id="eb-graph",
                run_id="run-1",
                window=_window(),
                evidence=(ev_chg, ev_met_pay, ev_met_ledger),
                graph=g,
            )

        b_empty = _make_bundle(DependencyGraph())
        b_decl = _make_bundle(declared_graph)
        b_obs = _make_bundle(observed_graph)

        assert validate_evidence_bundle(b_decl) == []
        assert validate_evidence_bundle(b_obs) == []

        a_empty = attribute(b_empty, (_change(),), Precedents(), _context())
        a_decl = attribute(b_decl, (_change(),), Precedents(), _context())
        a_obs = attribute(b_obs, (_change(),), Precedents(), _context())

        assert validate_attribution(a_empty, b_empty) == []
        assert validate_attribution(a_decl, b_decl) == []
        assert validate_attribution(a_obs, b_obs) == []

        c_empty = a_empty.ranked_candidates.candidates[0]
        c_decl = a_decl.ranked_candidates.candidates[0]
        c_obs = a_obs.ranked_candidates.candidates[0]

        assert _feature_by_name(c_empty, "dependency_graph_alignment").value == "graph_empty"
        assert _feature_by_name(c_decl, "dependency_graph_alignment").value["basis"] == "declared"
        assert _feature_by_name(c_obs, "dependency_graph_alignment").value["basis"] == "observed"
        assert c_obs.score > c_decl.score > c_empty.score  # type: ignore[operator]
        assert "ev-met-pay" in c_obs.support


# ---------------------------------------------------------------------------
# 6. Precedents: relevance, supersession, scope, and non-sufficiency
# ---------------------------------------------------------------------------


class TestPrecedents:
    def _corr(
        self,
        cid: str,
        *,
        scope: Scope | None = None,
        signature: str = "DestinationRule/ledger-service:maxConnections:connection_pool",
        version: int = 1,
        valid_from: str = "2026-12-01T00:00:00Z",
        supersedes: str | None = None,
        evidence_refs: tuple[str, ...] = ("ev-old-run-999",),
    ) -> Correction:
        return Correction(
            id=cid,
            scope=scope or _scope(environment="prod", service="payments-api"),
            before={"entity": "ledger-service"},
            after={"entity": "DestinationRule/ledger-service", "field": "maxConnections"},
            evidence_refs=evidence_refs,
            reviewer="sre-lead@kolapata.example",
            rationale="Confirmed mesh connection pool exhaustion pattern.",
            feature_signature=signature,
            version=version,
            valid_from=valid_from,
            supersedes=supersedes,
        )

    def test_active_precedent_adds_explanatory_feature_without_leaking_prior_refs(self) -> None:
        bundle = _standard_bundle()
        corr_old = self._corr("corr-v1", version=1)
        corr_new = self._corr("corr-v2", version=2, supersedes="corr-v1")
        corr_wrong_env = self._corr(
            "corr-staging",
            scope=_scope(environment="staging", service="payments-api"),
        )
        corr_wrong_svc = self._corr(
            "corr-billing",
            scope=_scope(environment="prod", service="billing-service"),
        )
        corr_future = self._corr(
            "corr-future",
            valid_from="2026-12-05T00:00:00Z",
        )
        prec = Precedents(
            corrections=(corr_old, corr_new, corr_wrong_env, corr_wrong_svc, corr_future),
            version="v2",
        )

        attr_no_prec = attribute(bundle, (_change(),), Precedents(), _context())
        attr_prec = attribute(bundle, (_change(),), prec, _context())

        assert validate_attribution(attr_prec, bundle) == []
        assert attr_prec.decision is AttributionDecision.PROPOSED
        assert attr_prec.correction_ref == "corr-v2"

        c_prec = attr_prec.ranked_candidates.candidates[0]
        c_base = attr_no_prec.ranked_candidates.candidates[0]
        feat = _feature_by_name(c_prec, "precedent_relevance")
        assert feat.value["matched_corrections"] == ["corr-v2"]
        assert feat.contribution == 1.0
        assert feat.evidence_refs == ()
        assert "ev-old-run-999" not in c_prec.support
        assert "ev-old-run-999" not in c_prec.against
        assert c_prec.score == pytest.approx((c_base.score or 0.0) + 1.0)

    def test_precedent_supersession_chain_and_cluster_route_scope_filtering(self) -> None:
        bundle = _standard_bundle(affected_routes=("/v1/payments/charge",))
        ctx = _context(
            scope=_scope(
                environment="prod",
                service="payments-api",
                cluster="prod-ap-south-1",
                route="/v1/payments/charge",
            )
        )
        c1 = self._corr("corr-1", version=1)
        c2 = self._corr("corr-2", version=2, supersedes="corr-1")
        c3 = self._corr(
            "corr-3",
            version=3,
            supersedes="corr-2",
            scope=_scope(
                environment="prod",
                service="payments-api",
                cluster="prod-ap-south-1",
                route="/v1/payments/charge",
            ),
        )
        c_wrong_cluster = self._corr(
            "corr-other-cluster",
            scope=_scope(
                environment="prod",
                service="payments-api",
                cluster="prod-eu-west-1",
            ),
        )
        c_wrong_route = self._corr(
            "corr-other-route",
            scope=_scope(
                environment="prod",
                service="payments-api",
                cluster="prod-ap-south-1",
                route="/v1/payments/refund",
            ),
        )
        prec = Precedents(corrections=(c1, c2, c3, c_wrong_cluster, c_wrong_route))
        attr = attribute(bundle, (_change(),), prec, ctx)
        assert validate_attribution(attr, bundle) == []
        assert attr.correction_ref == "corr-3"
        feat = _feature_by_name(attr.ranked_candidates.candidates[0], "precedent_relevance")
        assert feat.value["matched_corrections"] == ["corr-3"]

    def test_precedent_alone_cannot_overcome_missing_telemetry(self) -> None:
        # Bundle has ONLY change ref and zero telemetry refs
        ev_chg = _ev(
            "ev-chg-1",
            kind=EvidenceKind.CHANGE,
            entity_ref="DestinationRule/ledger-service",
            source_ref="CFG-014",
        )
        bundle = EvidenceBundle(
            id="eb-no-tel",
            run_id="run-1",
            window=_window(),
            evidence=(ev_chg,),
        )
        prec = Precedents(corrections=(self._corr("corr-v1"),))
        attr = attribute(bundle, (_change(),), prec, _context())

        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.ABSTAINED
        assert attr.findings == ()
        assert attr.correction_ref is None


# ---------------------------------------------------------------------------
# 7. Determinism, input-order invariance, abstention, cross-run, never CONFIRMED
# ---------------------------------------------------------------------------


class TestDeterminismAbstentionAndIsolation:
    def test_ranking_determinism_and_input_order_invariance(self) -> None:
        ev_chg_2 = _ev(
            "ev-chg-2",
            kind=EvidenceKind.CHANGE,
            entity_ref="DestinationRule/kyc-service",
            source_ref="CFG-KYC",
            observed_at="2026-12-02T19:56:00Z",
        )
        ev_met_kyc = _ev(
            "ev-met-kyc",
            kind=EvidenceKind.METRIC,
            entity_ref="kyc-service",
            source_ref="MET-KYC",
            selector="http_requests_errors_total",
        )
        ev_ready = _ev(
            "ev-met-ready",
            kind=EvidenceKind.METRIC,
            entity_ref="ledger-service",
            source_ref="MET-A8",
            selector="kube_deployment_status_replicas_ready",
        )
        gap1 = EvidenceGap(code="EXEMPLARS_UNAVAILABLE", source="m", detail="no exemplars", retryable=False)
        gap2 = EvidenceGap(code="TRACE_NOT_FOUND", source="t", detail="no tr-2", retryable=False)
        con1 = Contradiction(id="con-1", claim="c1", evidence_refs=("ev-met-kyc",), reason="r1")
        corr1 = Correction(
            id="corr-1",
            scope=_scope(),
            before={},
            after={"entity": "DestinationRule/ledger-service"},
            evidence_refs=(),
            reviewer="sre-lead",
            rationale="r",
            feature_signature="maxConnections",
            version=1,
            valid_from="2026-12-01T00:00:00Z",
        )
        corr2 = Correction(
            id="corr-2",
            scope=_scope(),
            before={},
            after={"entity": "DestinationRule/kyc-service"},
            evidence_refs=(),
            reviewer="sre-lead",
            rationale="r",
            feature_signature="timeout",
            version=1,
            valid_from="2026-12-01T00:00:00Z",
        )

        bundle_a = _standard_bundle(
            extra_evidence=(ev_chg_2, ev_met_kyc, ev_ready),
            extra_joins=(
                EvidenceJoin(
                    left_id="ev-chg-2",
                    right_id="ev-met-kyc",
                    method=JoinMethod.TEMPORAL_SEMANTIC,
                    matched_fields=("entity_ref", "effective_timestamp"),
                    reason="Temporal-semantic association only; not proven causation.",
                ),
            ),
            missing=(gap1, gap2),
            contradictions=(con1,),
        )
        # Reversed order of every collection in bundle, changes, and precedents
        bundle_b = EvidenceBundle(
            id=bundle_a.id,
            run_id=bundle_a.run_id,
            window=bundle_a.window,
            evidence=tuple(reversed(bundle_a.evidence)),
            joins=tuple(reversed(bundle_a.joins)),
            missing=tuple(reversed(bundle_a.missing)),
            contradictions=tuple(reversed(bundle_a.contradictions)),
            graph=bundle_a.graph,
            affected_routes=bundle_a.affected_routes,
        )
        chg1 = _change("chg-1", source_ref="CFG-014", revision="rev-1")
        chg2 = _change(
            "chg-2",
            target="DestinationRule/kyc-service",
            source_ref="CFG-KYC",
            field_path="spec.http.timeout",
            previous_value="5s",
            current_value="100ms",
            revision="rev-2",
        )

        attr_a = attribute(bundle_a, (chg1, chg2), Precedents(corrections=(corr1, corr2)), _context())
        attr_b = attribute(bundle_b, (chg2, chg1), Precedents(corrections=(corr2, corr1)), _context())

        assert attr_a == attr_b
        assert attr_a.ranked_candidates.ranking_version == RANKING_VERSION
        assert attr_a.ranked_candidates.ranking_basis == RANKING_BASIS
        assert "non-probabilistic" in attr_a.ranked_candidates.ranking_basis.lower()
        assert validate_attribution(attr_a, bundle_a) == []

    def test_tie_breaking_uses_stable_candidate_id_independent_of_input_order(self) -> None:
        ev_c1 = _ev("ev-c1", kind=EvidenceKind.CHANGE, entity_ref="DestinationRule/svc-alpha", source_ref="C1")
        ev_c2 = _ev("ev-c2", kind=EvidenceKind.CHANGE, entity_ref="DestinationRule/svc-beta", source_ref="C2")
        ev_m1 = _ev("ev-m1", kind=EvidenceKind.METRIC, entity_ref="svc-alpha", source_ref="M1", selector="http_requests_errors_total")
        ev_m2 = _ev("ev-m2", kind=EvidenceKind.METRIC, entity_ref="svc-beta", source_ref="M2", selector="http_requests_errors_total")
        bundle = EvidenceBundle(
            id="eb-tie",
            run_id="run-1",
            window=_window(),
            evidence=(ev_c1, ev_c2, ev_m1, ev_m2),
            joins=(
                EvidenceJoin(
                    left_id="ev-c1",
                    right_id="ev-m1",
                    method=JoinMethod.TEMPORAL_SEMANTIC,
                    matched_fields=("entity_ref",),
                    reason="Temporal-semantic association only; not proven causation.",
                ),
                EvidenceJoin(
                    left_id="ev-c2",
                    right_id="ev-m2",
                    method=JoinMethod.TEMPORAL_SEMANTIC,
                    matched_fields=("entity_ref",),
                    reason="Temporal-semantic association only; not proven causation.",
                ),
            ),
        )
        c_alpha = _change("chg-a", target="DestinationRule/svc-alpha", source_ref="C1", revision="r-a")
        c_beta = _change("chg-b", target="DestinationRule/svc-beta", source_ref="C2", revision="r-b")

        attr_1 = attribute(bundle, (c_alpha, c_beta), Precedents(), _context())
        attr_2 = attribute(bundle, (c_beta, c_alpha), Precedents(), _context())
        assert attr_1 == attr_2
        cands = attr_1.ranked_candidates.candidates
        assert len(cands) == 2
        assert cands[0].score == cands[1].score
        assert cands[0].id < cands[1].id

    def test_scope_mismatch_bundle_blocking_vs_single_record_exclusion(self) -> None:
        # Bundle-level correlator SCOPE_MISMATCH -> ABSTAINED
        b_block = _standard_bundle(
            missing=(
                EvidenceGap(
                    code="SCOPE_MISMATCH",
                    source="correlator",
                    detail="Anomaly environment 'staging' does not match RunContext environment 'prod'.",
                    retryable=False,
                ),
            )
        )
        attr_block = attribute(b_block, (_change(),), Precedents(), _context())
        assert validate_attribution(attr_block, b_block) == []
        assert attr_block.decision is AttributionDecision.ABSTAINED

        # Single-record exclusion SCOPE_MISMATCH alongside valid evidence -> PROPOSED with gap retained
        b_excl = _standard_bundle(
            missing=(
                EvidenceGap(
                    code="SCOPE_MISMATCH",
                    source="metrics",
                    detail="Excluded metrics record with environment 'staging'; expected 'prod'.",
                    retryable=False,
                ),
            )
        )
        attr_excl = attribute(b_excl, (_change(),), Precedents(), _context())
        assert validate_attribution(attr_excl, b_excl) == []
        assert attr_excl.decision is AttributionDecision.PROPOSED
        assert any(g.code == "SCOPE_MISMATCH" for g in attr_excl.ranked_candidates.candidates[0].missing)

    def test_abstention_on_run_mismatch_empty_bundle_blocking_gap_and_invalid_window(self) -> None:
        bundle = _standard_bundle()

        # 1. run_id mismatch
        attr_run = attribute(bundle, (_change(),), Precedents(), _context(run_id="run-OTHER"))
        assert validate_attribution(attr_run, bundle) == []
        assert attr_run.decision is AttributionDecision.ABSTAINED
        assert attr_run.findings == ()

        # 2. Empty bundle evidence
        empty_bundle = EvidenceBundle(id="eb-empty", run_id="run-1", window=_window(), evidence=())
        attr_empty = attribute(empty_bundle, (_change(),), Precedents(), _context())
        assert validate_attribution(attr_empty, empty_bundle) == []
        assert attr_empty.decision is AttributionDecision.ABSTAINED

        # 3. Blocking gap in bundle.missing
        blocked_bundle = _standard_bundle(
            missing=(
                EvidenceGap(
                    code="TELEMETRY_UNAVAILABLE",
                    source="metrics_port",
                    detail="All telemetry backends unavailable",
                    retryable=True,
                ),
            )
        )
        attr_blocked = attribute(blocked_bundle, (_change(),), Precedents(), _context())
        assert validate_attribution(attr_blocked, blocked_bundle) == []
        assert attr_blocked.decision is AttributionDecision.ABSTAINED
        assert "TELEMETRY_UNAVAILABLE" in attr_blocked.reason

        # 4. Invalid window
        bad_win_bundle = _standard_bundle(
            window=TimeWindow(start="2026-12-03T02:05:00+06:00", end="2026-12-03T02:00:00+06:00")
        )
        attr_win = attribute(bad_win_bundle, (_change(),), Precedents(), _context())
        assert validate_attribution(attr_win, bad_win_bundle) == []
        assert attr_win.decision is AttributionDecision.ABSTAINED

    def test_never_automatically_confirmed(self) -> None:
        # Even with strong dual findings, verified sync, observed graph, and active precedent
        bundle = _standard_bundle()
        prec = Precedents(
            corrections=(
                Correction(
                    id="corr-1",
                    scope=_scope(),
                    before={},
                    after={"entity": "DestinationRule/ledger-service"},
                    evidence_refs=(),
                    reviewer="sre-lead",
                    rationale="Verified",
                    feature_signature="maxConnections",
                    version=1,
                    valid_from="2026-12-01T00:00:00Z",
                ),
            )
        )
        attr = attribute(bundle, (_change(),), prec, _context())
        assert attr.decision is AttributionDecision.PROPOSED
        assert attr.decision is not AttributionDecision.CONFIRMED
        assert attr.reviewer is None

    def test_cross_run_and_dangling_references_ignored_and_validation_clean(self) -> None:
        cross_run_ev = _ev("ev-foreign", run_id="run-OTHER", kind=EvidenceKind.METRIC)
        bundle = _standard_bundle(
            extra_evidence=(cross_run_ev,),
            extra_joins=(
                EvidenceJoin(
                    left_id="ev-chg-1",
                    right_id="ev-dangling-999",
                    method=JoinMethod.TEMPORAL_SEMANTIC,
                    matched_fields=("entity_ref",),
                    reason="Dangling right_id",
                ),
            ),
            contradictions=(
                Contradiction(
                    id="con-dangling",
                    claim="Dangling ref",
                    evidence_refs=("ev-dangling-999", "ev-foreign"),
                    reason="Invalid refs",
                ),
            ),
        )
        foreign_change = _change("chg-foreign", run_id="run-OTHER", source_ref="CFG-FOREIGN")
        in_run_change = _change("chg-ok", run_id="run-1", source_ref="CFG-014")

        attr = attribute(bundle, (foreign_change, in_run_change), Precedents(), _context())
        assert validate_attribution(attr, bundle) == []
        assert len(attr.ranked_candidates.candidates) == 1
        cand = attr.ranked_candidates.candidates[0]
        assert "ev-foreign" not in cand.support
        assert "ev-foreign" not in cand.against
        assert "ev-dangling-999" not in cand.support
        assert "ev-dangling-999" not in cand.against

        # Bundle containing ONLY cross-run evidence -> ABSTAINED
        only_foreign_bundle = EvidenceBundle(
            id="eb-foreign",
            run_id="run-1",
            window=_window(),
            evidence=(cross_run_ev,),
        )
        attr_foreign = attribute(only_foreign_bundle, (in_run_change,), Precedents(), _context())
        assert validate_attribution(attr_foreign, only_foreign_bundle) == []
        assert attr_foreign.decision is AttributionDecision.ABSTAINED


# ---------------------------------------------------------------------------
# 8. Corrected Scenario A end-to-end (correlate() + attribute())
# ---------------------------------------------------------------------------


class TestScenarioAEndToEnd:
    def _run_scenario_a(
        self,
        *,
        include_cfg_009: bool = False,
        reverse_changes: bool = False,
    ) -> tuple[EvidenceBundle, Any]:
        fixture = json.loads(SCENARIO_A_PATH.read_text(encoding="utf-8"))
        dataset_ref = "fixtures/corrected/scenario-A.compact.json"
        win = TimeWindow(start=fixture["window"]["start"], end=fixture["window"]["end"])
        scope = Scope(environment="prod", service="payments-api")
        ctx = RunContext(
            run_id="run-scenario-a",
            scope=scope,
            as_of=win.end,
            config_version="v1",
            adapter_profile="fixture-corrected",
            correlation_id="corr-scenario-a",
        )
        anomaly = Anomaly(
            id="anom-scenario-a",
            run_id="run-scenario-a",
            scope=scope,
            window=win,
            observed_at=win.end,
            reason_code="SLO_BURN_HIGH",
            quality=DataQuality.MEASURED,
        )
        chg_adapter = FixtureChangeEventAdapter.from_fixture_dict(fixture)
        queries = Queries(
            metrics=FixtureMetricsQuery(fixture, dataset_ref),
            logs=FixtureLogQuery(fixture, dataset_ref),
            traces=FixtureTraceQuery(fixture, dataset_ref),
            changes=chg_adapter,
        )
        bundle = correlate(anomaly, queries, ctx)
        assert validate_evidence_bundle(bundle) == []

        chg_win = (
            TimeWindow(start="2026-11-20T00:00:00+06:00", end=win.end)
            if include_cfg_009
            else TimeWindow(start="2026-12-03T01:00:00+06:00", end=win.end)
        )
        chg_res = chg_adapter.list(scope, chg_win, tuple(ChangeSource), ctx)
        assert chg_res.is_ok and chg_res.value is not None
        changes = chg_res.value.items
        if reverse_changes:
            changes = tuple(reversed(changes))

        attribution = attribute(bundle, changes, Precedents(), ctx)
        return bundle, attribution

    def test_scenario_a_correlate_and_attribute_dual_findings_and_counter_evidence(self) -> None:
        bundle, attr = self._run_scenario_a()

        assert validate_attribution(attr, bundle) == []
        assert attr.decision is AttributionDecision.PROPOSED
        assert attr.reviewer is None
        assert len(attr.ranked_candidates.candidates) == 1

        top = attr.ranked_candidates.candidates[0]
        assert top.entity == "DestinationRule/ledger-service"
        assert top.change_ref == "a41f9c2"
        assert top.mechanism == "connection_pool_and_pending_queue_overflow"
        assert top.field is None
        assert len(top.fields) == 2
        assert len(attr.findings) == 2

        by_field = {f.field: f for f in attr.findings}
        assert set(by_field.keys()) == {
            "trafficPolicy.connectionPool.tcp.maxConnections",
            "trafficPolicy.connectionPool.http.http1MaxPendingRequests",
        }
        tcp_f = by_field["trafficPolicy.connectionPool.tcp.maxConnections"]
        http_f = by_field["trafficPolicy.connectionPool.http.http1MaxPendingRequests"]
        assert (tcp_f.previous, tcp_f.current, tcp_f.change_ref) == ("200", "20", "a41f9c2")
        assert (http_f.previous, http_f.current, http_f.change_ref) == ("1024", "10", "a41f9c2")
        assert len(tcp_f.evidence_refs) == 1 and len(http_f.evidence_refs) == 1
        assert tcp_f.evidence_refs != http_f.evidence_refs

        # Verify supporting telemetry vs healthy destination counter-evidence
        refs_by_id = {r.id: r for r in bundle.evidence}
        support_sources = {refs_by_id[rid].source_ref for rid in top.support}
        against_sources = {refs_by_id[rid].source_ref for rid in top.against}

        assert "CFG-014" in support_sources and "CFG-014b" in support_sources
        assert any("MET-A3" in s for s in support_sources)
        assert any("MET-A4" in s for s in support_sources)
        assert any("MET-A6" in s for s in support_sources)
        assert any("MET-A7" in s for s in support_sources)
        assert any("LOG-A1" in s for s in support_sources)
        assert any("LOG-A2" in s for s in support_sources)
        assert any("tr-a01/a1-cli" in s for s in support_sources)

        # Healthy destination counter-evidence (MET-A8, LOG-A3, tr-a03) retained in against
        assert any("MET-A8" in s for s in against_sources)
        assert any("LOG-A3" in s for s in against_sources)
        assert any("tr-a03/a3-srv" in s for s in against_sources)
        assert not (set(top.support) & set(top.against))

        # All Scenario A gaps retained
        gap_codes = {g.code for g in top.missing}
        assert {"TRACE_NOT_FOUND", "SPAN_TIMING_UNMEASURED", "EXEMPLARS_UNAVAILABLE", "SOURCE_NOT_IN_FIXTURE"} <= gap_codes

    def test_scenario_a_with_historical_cfg_009_ranks_a41f9c2_first_and_is_order_invariant(self) -> None:
        bundle_fwd, attr_fwd = self._run_scenario_a(include_cfg_009=True, reverse_changes=False)
        bundle_rev, attr_rev = self._run_scenario_a(include_cfg_009=True, reverse_changes=True)

        assert validate_attribution(attr_fwd, bundle_fwd) == []
        assert attr_fwd == attr_rev
        assert attr_fwd.decision is AttributionDecision.PROPOSED
        assert len(attr_fwd.ranked_candidates.candidates) == 2

        top, runner = attr_fwd.ranked_candidates.candidates
        assert top.change_ref == "a41f9c2"
        assert runner.change_ref == "7c21e0b"
        assert top.score > runner.score  # type: ignore[operator]
        assert any(g.code == "APPLICATION_SYNC_UNVERIFIED" for g in runner.missing)
        assert attr_fwd.alternative is not None and "7c21e0b" in attr_fwd.alternative
