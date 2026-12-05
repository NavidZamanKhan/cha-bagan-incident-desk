"""Unit and Scenario A integration tests for backend.intelligence.evidence.dependency_graph."""

from __future__ import annotations

import ast
import copy
import json
import sys
from dataclasses import replace
from pathlib import Path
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
    DependencyGraph,
    EvidenceBundle,
    EvidenceJoin,
    EvidenceRef,
    FilterSpec,
    GraphEdge,
    GraphNode,
    LogRecord,
    MetricPoint,
    MetricSeries,
    QueryRef,
    QuerySpec,
    SpanRecord,
    TraceRef,
    TraceSpec,
)
from backend.contracts.ports import Queries
from backend.contracts.validation import canonical_payload_digest, validate_evidence_bundle
from backend.intelligence.evidence.correlator import (
    ALL_CHANGE_SOURCES,
    DEFAULT_CORRECTED_METRIC_NAMES,
    correlate,
)
from backend.intelligence.evidence.dependency_graph import (
    GraphTelemetryInputs,
    build_dependency_graph,
    canonical_edge_id,
    canonical_node_id,
)
from backend.intelligence.evidence.target_normalizer import build_change_window

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = REPO_ROOT / "fixtures"
MODULE_PATH = (
    REPO_ROOT / "backend" / "intelligence" / "evidence" / "dependency_graph.py"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _window(
    start: str = "2026-12-03T02:00:00+06:00",
    end: str = "2026-12-03T02:05:00+06:00",
) -> TimeWindow:
    return TimeWindow(start=start, end=end)


def _ev_ref(
    ref_id: str,
    *,
    run_id: str = "run-1",
    kind: EvidenceKind = EvidenceKind.SPAN,
    entity_ref: str = "payments-api",
    source_ref: str | None = None,
    query_ref: QueryRef | None = None,
) -> EvidenceRef:
    return EvidenceRef(
        id=ref_id,
        run_id=run_id,
        kind=kind,
        entity_ref=entity_ref,
        source_ref=source_ref or f"src:{ref_id}",
        raw_digest=canonical_payload_digest({"id": ref_id, "entity_ref": entity_ref}),
        adapter="test-adapter",
        quality=DataQuality.MEASURED,
        observed_at="2026-12-02T20:04:01Z",
        query_ref=query_ref,
    )


def _bundle(
    *,
    run_id: str = "run-1",
    evidence: tuple[EvidenceRef, ...] = (),
    joins: tuple[EvidenceJoin, ...] = (),
    affected_routes: tuple[str, ...] = (),
) -> EvidenceBundle:
    return EvidenceBundle(
        id=f"eb-{run_id}-test",
        run_id=run_id,
        window=_window(),
        evidence=evidence,
        joins=joins,
        affected_routes=affected_routes,
    )


def _span(
    *,
    trace_id: str = "tr-1",
    span_id: str = "sp-1",
    kind: str = "SERVER",
    service: str = "payments-api",
    parent_span_id: str | None = None,
    status_code: str | None = "OK",
    attributes: dict[str, Any] | None = None,
) -> SpanRecord:
    return SpanRecord(
        trace_id=trace_id,
        span_id=span_id,
        kind=kind,
        service=service,
        start_time="2026-12-03T02:02:00+06:00",
        duration_ms=15.0,
        parent_span_id=parent_span_id,
        status_code=status_code,
        attributes=dict(attributes or {}),
    )


def _metric(
    name: str,
    labels: dict[str, str],
    *,
    value: float = 1.0,
) -> MetricSeries:
    return MetricSeries(
        name=name,
        series_type="counter",
        labels=dict(labels),
        points=(MetricPoint(timestamp="2026-12-03T02:05:00+06:00", value=value),),
        source_grain_s=300,
        coverage=1.0,
    )


def _log(
    log_id: str = "log-1",
    *,
    run_id: str = "run-1",
    attributes: dict[str, Any] | None = None,
    reporter: str | None = "source",
    trace_id: str | None = None,
    body: str = "log message",
) -> LogRecord:
    return LogRecord(
        id=log_id,
        run_id=run_id,
        source_ref=f"fixture:log/{log_id}",
        observed_at="2026-12-03T02:04:01+06:00",
        severity="warn",
        body=body,
        reporter=reporter,
        trace_id=trace_id,
        attributes=dict(attributes or {}),
    )


def _change(
    chg_id: str = "chg-1",
    *,
    run_id: str = "run-1",
    source: ChangeSource = ChangeSource.GIT,
    effect_kind: ChangeEffectKind = ChangeEffectKind.MUTATION,
    operation: str = "modify",
    target: str = "DestinationRule/ledger-service",
    asset_path: str | None = "destinationrules/ledger-service.yaml",
    field_path: str | None = "trafficPolicy.connectionPool.tcp.maxConnections",
    previous_value: str | None = "200",
    current_value: str | None = "20",
) -> ChangeRecord:
    return ChangeRecord(
        id=chg_id,
        run_id=run_id,
        source=source,
        effect_kind=effect_kind,
        operation=operation,
        target=target,
        source_ref=f"fixture:chg/{chg_id}",
        asset_path=asset_path,
        field_path=field_path,
        previous_value=previous_value,
        current_value=current_value,
        committed_at="2026-12-03T01:55:00+06:00",
        synced_at="2026-12-03T01:56:00+06:00",
    )


def _nodes_by_key(graph: DependencyGraph) -> dict[tuple[GraphNodeKind, str], GraphNode]:
    return {(n.kind, n.entity_ref): n for n in graph.nodes}


def _edges_by_triple(
    graph: DependencyGraph,
) -> dict[tuple[str, str, GraphEdgeRelation, GraphEdgeBasis], GraphEdge]:
    id_to_label = {n.id: f"{n.kind.value}:{n.entity_ref}" for n in graph.nodes}
    return {
        (id_to_label[e.source_id], id_to_label[e.target_id], e.relation, e.basis): e
        for e in graph.edges
    }


# ---------------------------------------------------------------------------
# 1. AST purity & architectural boundaries
# ---------------------------------------------------------------------------


class TestAstPurity:
    def test_dependency_graph_is_pure_core_module(self) -> None:
        source = MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(MODULE_PATH))

        forbidden_roots = {
            "os",
            "pathlib",
            "io",
            "subprocess",
            "socket",
            "urllib",
            "http",
            "requests",
            "httpx",
            "random",
            "time",
            "datetime",
            "uuid",
            "shutil",
            "tempfile",
            "glob",
        }
        imported_roots: set[str] = set()
        imported_modules: set[str] = set()
        forbidden_calls: list[str] = []

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
                imported_modules.add(node.module)
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "open":
                    forbidden_calls.append("open")
                elif isinstance(node.func, ast.Attribute) and node.func.attr in {
                    "now",
                    "utcnow",
                    "today",
                    "uuid4",
                    "random",
                }:
                    forbidden_calls.append(node.func.attr)

        non_stdlib = imported_roots - sys.stdlib_module_names
        assert non_stdlib == {"backend"}, f"Unexpected external imports: {non_stdlib}"
        for mod in imported_modules:
            if mod.startswith("backend"):
                assert mod.startswith(
                    (
                        "backend.contracts",
                        "backend.intelligence.evidence.target_normalizer",
                    )
                ), f"Forbidden backend import in dependency_graph.py: {mod}"
                assert not mod.startswith("backend.adapters")

        assert imported_roots.isdisjoint(forbidden_roots), (
            f"Forbidden stdlib imports: {imported_roots & forbidden_roots}"
        )
        assert forbidden_calls == [], f"Forbidden calls found: {forbidden_calls}"


# ---------------------------------------------------------------------------
# 2. Empty inputs & input validation
# ---------------------------------------------------------------------------


class TestEmptyAndValidation:
    def test_empty_bundle_produces_empty_valid_graph(self) -> None:
        b = _bundle()
        graph = build_dependency_graph(b)
        assert graph == DependencyGraph(nodes=(), edges=())
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_invalid_inputs_raise_type_or_value_error(self) -> None:
        b = _bundle()
        with pytest.raises(TypeError):
            build_dependency_graph("not-a-bundle")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            build_dependency_graph(b, expected_scope="prod")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            build_dependency_graph(b, telemetry="bad")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            build_dependency_graph(b, spans=[("ev-1", "not-a-span")])  # type: ignore[list-item]
        with pytest.raises(TypeError):
            build_dependency_graph(b, metrics="not-a-seq")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            canonical_node_id("service", "payments-api")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            canonical_node_id(GraphNodeKind.SERVICE, "   ")
        with pytest.raises(ValueError):
            canonical_edge_id(
                "",
                "node-b",
                GraphEdgeRelation.CALLS,
                GraphEdgeBasis.OBSERVED,
            )


# ---------------------------------------------------------------------------
# 3. Parent-child trace CALLS, deduplication, duplicate services, orphan spans
# ---------------------------------------------------------------------------


class TestTraceCallsAndDeduplication:
    def test_parent_child_trace_calls_and_no_self_loop(self) -> None:
        ev1 = _ev_ref("ev-s1", kind=EvidenceKind.SPAN, entity_ref="gateway-edge")
        ev2 = _ev_ref("ev-s2", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev3 = _ev_ref("ev-s3", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev4 = _ev_ref("ev-s4", kind=EvidenceKind.SPAN, entity_ref="ledger-service")
        b = _bundle(evidence=(ev1, ev2, ev3, ev4))

        spans = (
            ("ev-s1", _span(trace_id="t1", span_id="a", kind="SERVER", service="gateway-edge")),
            (
                "ev-s2",
                _span(
                    trace_id="t1",
                    span_id="b",
                    parent_span_id="a",
                    kind="SERVER",
                    service="payments-api",
                ),
            ),
            (
                "ev-s3",
                _span(
                    trace_id="t1",
                    span_id="c",
                    parent_span_id="b",
                    kind="CLIENT",
                    service="payments-api",
                ),
            ),
            (
                "ev-s4",
                _span(
                    trace_id="t1",
                    span_id="d",
                    parent_span_id="c",
                    kind="SERVER",
                    service="ledger-service",
                ),
            ),
        )

        graph = build_dependency_graph(b, spans=spans)
        edges = _edges_by_triple(graph)
        assert set(edges.keys()) == {
            (
                "service:gateway-edge",
                "service:payments-api",
                GraphEdgeRelation.CALLS,
                GraphEdgeBasis.OBSERVED,
            ),
            (
                "service:payments-api",
                "service:ledger-service",
                GraphEdgeRelation.CALLS,
                GraphEdgeBasis.OBSERVED,
            ),
        }
        assert edges[
            (
                "service:gateway-edge",
                "service:payments-api",
                GraphEdgeRelation.CALLS,
                GraphEdgeBasis.OBSERVED,
            )
        ].evidence_refs == ("ev-s1", "ev-s2")
        assert edges[
            (
                "service:payments-api",
                "service:ledger-service",
                GraphEdgeRelation.CALLS,
                GraphEdgeBasis.OBSERVED,
            )
        ].evidence_refs == ("ev-s3", "ev-s4")
        # No self-loop payments-api -> payments-api
        assert all(e.source_id != e.target_id for e in graph.edges)
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_cross_trace_same_span_id_not_linked(self) -> None:
        ev1 = _ev_ref("ev-s1", kind=EvidenceKind.SPAN, entity_ref="gateway-edge")
        ev2 = _ev_ref("ev-s2", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        b = _bundle(evidence=(ev1, ev2))

        spans = (
            ("ev-s1", _span(trace_id="tr-1", span_id="shared-id", service="gateway-edge")),
            (
                "ev-s2",
                _span(
                    trace_id="tr-2",
                    span_id="child-id",
                    parent_span_id="shared-id",
                    service="payments-api",
                ),
            ),
        )
        graph = build_dependency_graph(b, spans=spans)
        assert graph.edges == ()
        assert set(_nodes_by_key(graph).keys()) == {
            (GraphNodeKind.SERVICE, "gateway-edge"),
            (GraphNodeKind.SERVICE, "payments-api"),
        }
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_multiple_spans_and_client_server_address_deduplicated(self) -> None:
        ev1 = _ev_ref("ev-s1", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev2 = _ev_ref("ev-s2", kind=EvidenceKind.SPAN, entity_ref="ledger-service")
        ev3 = _ev_ref("ev-s3", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev4 = _ev_ref("ev-s4", kind=EvidenceKind.SPAN, entity_ref="ledger-service")
        ev5 = _ev_ref("ev-s5", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        b = _bundle(evidence=(ev1, ev2, ev3, ev4, ev5))

        spans = (
            ("ev-s1", _span(trace_id="t1", span_id="p1", kind="CLIENT", service="payments-api")),
            ("ev-s2", _span(trace_id="t1", span_id="c1", parent_span_id="p1", service="ledger-service")),
            ("ev-s3", _span(trace_id="t2", span_id="p2", kind="CLIENT", service="payments-api")),
            ("ev-s4", _span(trace_id="t2", span_id="c2", parent_span_id="p2", service="ledger-service")),
            (
                "ev-s5",
                _span(
                    trace_id="t3",
                    span_id="p3",
                    kind="CLIENT",
                    service="payments-api",
                    attributes={
                        "server.address": "ledger-service",
                        "upstream_cluster": "outbound|8080||ledger-service.payments.svc.cluster.local",
                    },
                ),
            ),
        )
        graph = build_dependency_graph(b, spans=spans)
        assert len(graph.edges) == 1
        edge = graph.edges[0]
        assert edge.relation is GraphEdgeRelation.CALLS
        assert edge.basis is GraphEdgeBasis.OBSERVED
        assert edge.evidence_refs == ("ev-s1", "ev-s2", "ev-s3", "ev-s4", "ev-s5")

        nodes = _nodes_by_key(graph)
        assert nodes[(GraphNodeKind.SERVICE, "ledger-service")].namespace == "payments"
        assert nodes[(GraphNodeKind.SERVICE, "payments-api")].evidence_refs == (
            "ev-s1",
            "ev-s3",
            "ev-s5",
        )
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_duplicate_services_across_telemetry_merge_and_conflicting_ns_is_none(self) -> None:
        ev_s = _ev_ref("ev-s1", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev_m = _ev_ref("ev-m1", kind=EvidenceKind.METRIC, entity_ref="payments-api")
        ev_l = _ev_ref("ev-l1", kind=EvidenceKind.LOG, entity_ref="payments-api")
        b = _bundle(evidence=(ev_s, ev_m, ev_l))

        # Consistent namespace -> preserved
        graph_consistent = build_dependency_graph(
            b,
            spans=(
                (
                    "ev-s1",
                    _span(service="payments-api", attributes={"k8s.namespace.name": "payments"}),
                ),
            ),
            metrics=(("ev-m1", _metric("http_requests_total", {"service": "payments-api"})),),
            logs=(("ev-l1", _log(attributes={"service": "payments-api", "namespace": "payments"})),),
        )
        assert len(graph_consistent.nodes) == 1
        svc_node = graph_consistent.nodes[0]
        assert svc_node.kind is GraphNodeKind.SERVICE
        assert svc_node.entity_ref == "payments-api"
        assert svc_node.namespace == "payments"
        assert svc_node.evidence_refs == ("ev-l1", "ev-m1", "ev-s1")

        # Conflicting namespaces -> None (deterministic, order-independent)
        graph_conflict = build_dependency_graph(
            b,
            spans=(
                (
                    "ev-s1",
                    _span(service="payments-api", attributes={"k8s.namespace.name": "ns-a"}),
                ),
            ),
            logs=(("ev-l1", _log(attributes={"service": "payments-api", "namespace": "ns-b"})),),
        )
        nodes = _nodes_by_key(graph_conflict)
        assert nodes[(GraphNodeKind.SERVICE, "payments-api")].namespace is None
        assert validate_evidence_bundle(replace(b, graph=graph_conflict)) == []

    def test_orphan_span_preserves_own_node_without_fabricating_parent(self) -> None:
        ev1 = _ev_ref("ev-orphan", kind=EvidenceKind.SPAN, entity_ref="ledger-service")
        b = _bundle(evidence=(ev1,))
        orphan = _span(
            trace_id="tr-orphan",
            span_id="child-1",
            parent_span_id="missing-parent-999",
            kind="SERVER",
            service="ledger-service",
            attributes={"http.route": "/v1/ledger/post"},
        )
        graph = build_dependency_graph(b, spans=(("ev-orphan", orphan),))
        nodes = _nodes_by_key(graph)
        assert set(nodes.keys()) == {
            (GraphNodeKind.SERVICE, "ledger-service"),
            (GraphNodeKind.ROUTE, "/v1/ledger/post"),
        }
        edges = _edges_by_triple(graph)
        # Only ROUTES_TO from its own explicit route; NO fabricated CALLS edge!
        assert set(edges.keys()) == {
            (
                "route:/v1/ledger/post",
                "service:ledger-service",
                GraphEdgeRelation.ROUTES_TO,
                GraphEdgeBasis.OBSERVED,
            )
        }
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_bundle_only_mode_reconstructs_exact_parent_span_calls(self) -> None:
        ev1 = _ev_ref("ev-s1", kind=EvidenceKind.SPAN, entity_ref="gateway-edge")
        ev2 = _ev_ref("ev-s2", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        join = EvidenceJoin(
            left_id="ev-s1",
            right_id="ev-s2",
            method=JoinMethod.EXACT,
            matched_fields=("trace_id", "parent_span_id"),
            reason="Exact parent-child span link.",
        )
        b = _bundle(evidence=(ev1, ev2), joins=(join,), affected_routes=("/v1/payments/charge",))
        graph = build_dependency_graph(b)
        edges = _edges_by_triple(graph)
        assert set(edges.keys()) == {
            (
                "service:gateway-edge",
                "service:payments-api",
                GraphEdgeRelation.CALLS,
                GraphEdgeBasis.OBSERVED,
            )
        }
        # Route node preserved from affected_routes without fabricating ROUTES_TO
        nodes = _nodes_by_key(graph)
        assert (GraphNodeKind.ROUTE, "/v1/payments/charge") in nodes
        assert nodes[(GraphNodeKind.ROUTE, "/v1/payments/charge")].evidence_refs == ()
        assert validate_evidence_bundle(replace(b, graph=graph)) == []


# ---------------------------------------------------------------------------
# 4. Missing topology metadata & UNKNOWN preservation
# ---------------------------------------------------------------------------


class TestUnknownPreservation:
    def test_missing_topology_metadata_preserved_as_unknown(self) -> None:
        ev_sp = _ev_ref("ev-sp", kind=EvidenceKind.SPAN, entity_ref="unknown")
        ev_m = _ev_ref("ev-m", kind=EvidenceKind.METRIC, entity_ref="custom_gauge")
        ev_l = _ev_ref("ev-l", kind=EvidenceKind.LOG, entity_ref="unknown")
        ev_c = _ev_ref("ev-c", kind=EvidenceKind.CHANGE, entity_ref="unknown")
        ev_op = _ev_ref("ev-op", kind=EvidenceKind.OPERATOR, entity_ref="operator-note-42")
        b = _bundle(evidence=(ev_sp, ev_m, ev_l, ev_c, ev_op))

        graph = build_dependency_graph(
            b,
            spans=(("ev-sp", _span(service="")),),
            metrics=(("ev-m", _metric("custom_gauge", {"foo": "bar"})),),
            logs=(("ev-l", _log(attributes={})),),
            changes=(("ev-c", _change(target="unknown", asset_path=None)),),
        )
        nodes = _nodes_by_key(graph)
        assert all(n.kind is GraphNodeKind.UNKNOWN for n in graph.nodes)
        assert (GraphNodeKind.UNKNOWN, "unknown") in nodes
        assert nodes[(GraphNodeKind.UNKNOWN, "unknown")].evidence_refs == (
            "ev-c",
            "ev-l",
            "ev-sp",
        )
        assert (GraphNodeKind.UNKNOWN, "custom_gauge") in nodes
        assert (GraphNodeKind.UNKNOWN, "operator-note-42") in nodes
        assert graph.edges == ()
        assert validate_evidence_bundle(replace(b, graph=graph)) == []


# ---------------------------------------------------------------------------
# 5. Cross-scope isolation
# ---------------------------------------------------------------------------


class TestCrossScopeIsolation:
    def test_rejects_mismatched_run_id_environment_and_k8s_cluster(self) -> None:
        scope = Scope(environment="prod", cluster="prod-ap-south-1")

        ev_good_sp = _ev_ref("ev-good-sp", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev_bad_env_sp = _ev_ref("ev-bad-env-sp", kind=EvidenceKind.SPAN, entity_ref="staging-svc")
        ev_bad_cls_m = _ev_ref("ev-bad-cls-m", kind=EvidenceKind.METRIC, entity_ref="other-svc")
        ev_bad_run_log = _ev_ref("ev-bad-run-log", kind=EvidenceKind.LOG, entity_ref="foreign-log")
        ev_bad_run_chg = _ev_ref(
            "ev-bad-run-chg", kind=EvidenceKind.CHANGE, entity_ref="DestinationRule/foreign"
        )
        ev_bad_qref = _ev_ref(
            "ev-bad-qref",
            kind=EvidenceKind.LOG,
            entity_ref="staging-only",
            query_ref=QueryRef(
                backend="test",
                template="logs.search",
                parameters={"scope": {"environment": "staging"}},
            ),
        )
        ev_envoy_m = _ev_ref(
            "ev-envoy-m",
            kind=EvidenceKind.METRIC,
            entity_ref="payments-api",
        )

        b = _bundle(
            run_id="run-prod-1",
            evidence=(
                replace(ev_good_sp, run_id="run-prod-1"),
                replace(ev_bad_env_sp, run_id="run-prod-1"),
                replace(ev_bad_cls_m, run_id="run-prod-1"),
                replace(ev_bad_run_log, run_id="run-prod-1"),
                replace(ev_bad_run_chg, run_id="run-prod-1"),
                replace(ev_bad_qref, run_id="run-prod-1"),
                replace(ev_envoy_m, run_id="run-prod-1"),
            ),
        )

        graph = build_dependency_graph(
            b,
            spans=(
                (
                    "ev-good-sp",
                    _span(
                        service="payments-api",
                        attributes={
                            "run_id": "run-prod-1",
                            "environment": "prod",
                            "k8s_cluster": "prod-ap-south-1",
                        },
                    ),
                ),
                (
                    "ev-bad-env-sp",
                    _span(
                        service="staging-svc",
                        attributes={"environment": "staging"},
                    ),
                ),
            ),
            metrics=(
                (
                    "ev-bad-cls-m",
                    _metric(
                        "http_requests_total",
                        {"service": "other-svc", "k8s_cluster": "prod-eu-west-1"},
                    ),
                ),
                # Envoy `cluster` label must NOT be confused with k8s_cluster!
                (
                    "ev-envoy-m",
                    _metric(
                        "envoy_cluster_upstream_cx_overflow",
                        {
                            "workload": "payments-api",
                            "cluster": "outbound|8080||ledger-service.payments.svc.cluster.local",
                            "environment": "prod",
                            "k8s_cluster": "prod-ap-south-1",
                        },
                    ),
                ),
            ),
            logs=(
                (
                    "ev-bad-run-log",
                    _log(run_id="run-other-999", attributes={"service": "foreign-log"}),
                ),
            ),
            changes=(
                (
                    "ev-bad-run-chg",
                    _change(run_id="run-other-999", target="DestinationRule/foreign"),
                ),
            ),
            expected_scope=scope,
        )

        nodes = _nodes_by_key(graph)
        # Rejected entities must NOT appear even via bundle-level fallback!
        assert (GraphNodeKind.SERVICE, "staging-svc") not in nodes
        assert (GraphNodeKind.SERVICE, "other-svc") not in nodes
        assert (GraphNodeKind.SERVICE, "foreign-log") not in nodes
        assert (GraphNodeKind.CONFIGURATION, "DestinationRule/foreign") not in nodes
        assert (GraphNodeKind.SERVICE, "staging-only") not in nodes

        # Admitted entities ARE present (including Envoy cluster target)
        assert (GraphNodeKind.SERVICE, "payments-api") in nodes
        assert (GraphNodeKind.WORKLOAD, "payments-api") in nodes
        assert (GraphNodeKind.SERVICE, "ledger-service") in nodes
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_cross_run_evidence_ref_inside_bundle_excluded_from_graph(self) -> None:
        ev_ok = _ev_ref("ev-ok", run_id="run-1", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev_bad = _ev_ref("ev-bad", run_id="run-2", kind=EvidenceKind.SPAN, entity_ref="rogue-svc")
        b = _bundle(run_id="run-1", evidence=(ev_ok, ev_bad))

        graph = build_dependency_graph(b)
        nodes = _nodes_by_key(graph)
        assert set(nodes.keys()) == {(GraphNodeKind.SERVICE, "payments-api")}
        for n in graph.nodes:
            assert "ev-bad" not in n.evidence_refs


# ---------------------------------------------------------------------------
# 6. Configuration CONFIGURES, CONTAINS, ROUTES_TO, DEPENDS_ON, withheld edges
# ---------------------------------------------------------------------------


class TestTopologyRelations:
    def test_configuration_configures_declared_and_no_fabricated_service(self) -> None:
        ev_sp = _ev_ref("ev-sp", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev_dr_path = _ev_ref("ev-dr1", kind=EvidenceKind.CHANGE, entity_ref="destinationrules/ledger-service.yaml")
        ev_dr_bare = _ev_ref("ev-dr2", kind=EvidenceKind.CHANGE, entity_ref="ledger-service")
        ev_vs_matched = _ev_ref("ev-vs1", kind=EvidenceKind.CHANGE, entity_ref="virtualservices/payments-api.yaml")
        ev_vs_unmatched = _ev_ref("ev-vs2", kind=EvidenceKind.CHANGE, entity_ref="virtualservices/payments-to-ledger.yaml")
        ev_ef_unmatched = _ev_ref("ev-ef1", kind=EvidenceKind.CHANGE, entity_ref="envoyfilters/gateway-local-ratelimit.yaml")
        ev_ff = _ev_ref("ev-ff1", kind=EvidenceKind.CHANGE, entity_ref="checkout_v2")
        b = _bundle(
            evidence=(
                ev_sp,
                ev_dr_path,
                ev_dr_bare,
                ev_vs_matched,
                ev_vs_unmatched,
                ev_ef_unmatched,
                ev_ff,
            )
        )

        graph = build_dependency_graph(
            b,
            spans=(("ev-sp", _span(service="payments-api")),),
            changes=(
                (
                    "ev-dr1",
                    _change(
                        chg_id="c1",
                        target="destinationrules/ledger-service.yaml",
                        asset_path="destinationrules/ledger-service.yaml",
                    ),
                ),
                (
                    "ev-dr2",
                    _change(
                        chg_id="c2",
                        target="ledger-service",
                        asset_path="destinationrules/ledger-service.yaml",
                    ),
                ),
                (
                    "ev-vs1",
                    _change(
                        chg_id="c3",
                        target="virtualservices/payments-api.yaml",
                        asset_path="virtualservices/payments-api.yaml",
                    ),
                ),
                (
                    "ev-vs2",
                    _change(
                        chg_id="c4",
                        target="virtualservices/payments-to-ledger.yaml",
                        asset_path="virtualservices/payments-to-ledger.yaml",
                    ),
                ),
                (
                    "ev-ef1",
                    _change(
                        chg_id="c5",
                        target="envoyfilters/gateway-local-ratelimit.yaml",
                        asset_path="envoyfilters/gateway-local-ratelimit.yaml",
                    ),
                ),
                (
                    "ev-ff1",
                    _change(
                        chg_id="c6",
                        source=ChangeSource.FEATURE_FLAG,
                        target="checkout_v2",
                        asset_path=None,
                    ),
                ),
            ),
        )

        nodes = _nodes_by_key(graph)
        edges = _edges_by_triple(graph)

        # DestinationRule/ledger-service deduplicates both changes and targets ledger-service
        assert nodes[(GraphNodeKind.CONFIGURATION, "DestinationRule/ledger-service")].evidence_refs == (
            "ev-dr1",
            "ev-dr2",
        )
        assert (
            "configuration:DestinationRule/ledger-service",
            "service:ledger-service",
            GraphEdgeRelation.CONFIGURES,
            GraphEdgeBasis.DECLARED,
        ) in edges
        assert edges[
            (
                "configuration:DestinationRule/ledger-service",
                "service:ledger-service",
                GraphEdgeRelation.CONFIGURES,
                GraphEdgeBasis.DECLARED,
            )
        ].evidence_refs == ("ev-dr1", "ev-dr2")

        # VirtualService/payments-api targets observed payments-api
        assert (
            "configuration:VirtualService/payments-api",
            "service:payments-api",
            GraphEdgeRelation.CONFIGURES,
            GraphEdgeBasis.DECLARED,
        ) in edges

        # Unmatched VirtualService / EnvoyFilter / FeatureFlag keep CONFIGURATION node
        # WITHOUT fabricating fake SERVICE nodes or CONFIGURES edges!
        assert (GraphNodeKind.CONFIGURATION, "VirtualService/payments-to-ledger") in nodes
        assert (GraphNodeKind.SERVICE, "payments-to-ledger") not in nodes
        assert (GraphNodeKind.CONFIGURATION, "EnvoyFilter/gateway-local-ratelimit") in nodes
        assert (GraphNodeKind.SERVICE, "gateway-local-ratelimit") not in nodes
        assert (GraphNodeKind.CONFIGURATION, "FeatureFlag/checkout_v2") in nodes
        assert (GraphNodeKind.SERVICE, "checkout_v2") not in nodes

        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_contains_service_workload_and_replica(self) -> None:
        ev_sp = _ev_ref("ev-sp", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev_m = _ev_ref("ev-m", kind=EvidenceKind.METRIC, entity_ref="payments-api")
        ev_l = _ev_ref("ev-l", kind=EvidenceKind.LOG, entity_ref="ledger-service")
        b = _bundle(evidence=(ev_sp, ev_m, ev_l))

        graph = build_dependency_graph(
            b,
            spans=(
                (
                    "ev-sp",
                    _span(
                        service="payments-api",
                        attributes={
                            "k8s.deployment.name": "payments-api-v2",
                            "k8s.pod.name": "payments-api-v2-7d9f8c-x4k2p",
                        },
                    ),
                ),
            ),
            metrics=(
                (
                    "ev-m",
                    _metric(
                        "kube_pod_status_ready",
                        {
                            "deployment": "payments-api-v2",
                            "pod": "payments-api-v2-7d9f8c-9z1aa",
                        },
                    ),
                ),
            ),
            logs=(
                (
                    "ev-l",
                    _log(
                        attributes={
                            "service": "ledger-service",
                            "k8s.pod.name": "ledger-service-abc12",
                        }
                    ),
                ),
            ),
        )

        edges = _edges_by_triple(graph)
        assert set(edges.keys()) == {
            (
                "service:payments-api",
                "workload:payments-api-v2",
                GraphEdgeRelation.CONTAINS,
                GraphEdgeBasis.OBSERVED,
            ),
            (
                "workload:payments-api-v2",
                "replica:payments-api-v2-7d9f8c-x4k2p",
                GraphEdgeRelation.CONTAINS,
                GraphEdgeBasis.OBSERVED,
            ),
            (
                "workload:payments-api-v2",
                "replica:payments-api-v2-7d9f8c-9z1aa",
                GraphEdgeRelation.CONTAINS,
                GraphEdgeBasis.OBSERVED,
            ),
            (
                "service:ledger-service",
                "replica:ledger-service-abc12",
                GraphEdgeRelation.CONTAINS,
                GraphEdgeBasis.OBSERVED,
            ),
        }
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_routes_to_only_from_non_client_spans_and_explicit_metrics(self) -> None:
        ev_srv = _ev_ref("ev-srv", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev_cli = _ev_ref("ev-cli", kind=EvidenceKind.SPAN, entity_ref="gateway-edge")
        ev_m = _ev_ref("ev-m", kind=EvidenceKind.METRIC, entity_ref="payments-api")
        b = _bundle(evidence=(ev_srv, ev_cli, ev_m))

        graph = build_dependency_graph(
            b,
            spans=(
                (
                    "ev-srv",
                    _span(
                        kind="SERVER",
                        service="payments-api",
                        attributes={"http.route": "/v1/payments/charge"},
                    ),
                ),
                (
                    "ev-cli",
                    _span(
                        kind="CLIENT",
                        service="gateway-edge",
                        attributes={"http.route": "/v1/payments/status"},
                    ),
                ),
            ),
            metrics=(
                (
                    "ev-m",
                    _metric(
                        "http_requests_total",
                        {"service": "payments-api", "route": "/v1/payments/refund"},
                    ),
                ),
            ),
        )

        edges = _edges_by_triple(graph)
        assert (
            "route:/v1/payments/charge",
            "service:payments-api",
            GraphEdgeRelation.ROUTES_TO,
            GraphEdgeBasis.OBSERVED,
        ) in edges
        assert (
            "route:/v1/payments/refund",
            "service:payments-api",
            GraphEdgeRelation.ROUTES_TO,
            GraphEdgeBasis.OBSERVED,
        ) in edges
        # CLIENT span must NOT emit ROUTES_TO gateway-edge
        assert (
            "route:/v1/payments/status",
            "service:gateway-edge",
            GraphEdgeRelation.ROUTES_TO,
            GraphEdgeBasis.OBSERVED,
        ) not in edges
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_unsupported_inferred_edges_withheld(self) -> None:
        """Co-occurring services, temporal-semantic joins, aggregate joins, and
        log-span trace joins must NEVER fabricate dependency edges."""
        ev_a = _ev_ref("ev-a", kind=EvidenceKind.LOG, entity_ref="kyc-service")
        ev_b = _ev_ref("ev-b", kind=EvidenceKind.LOG, entity_ref="fx-rates-service")
        ev_m = _ev_ref("ev-m", kind=EvidenceKind.METRIC, entity_ref="kyc-service")
        ev_sp = _ev_ref("ev-sp", kind=EvidenceKind.SPAN, entity_ref="settlement-service")
        ev_c = _ev_ref("ev-c", kind=EvidenceKind.CHANGE, entity_ref="EnvoyFilter/unrelated-filter")

        joins = (
            EvidenceJoin(
                left_id="ev-a",
                right_id="ev-sp",
                method=JoinMethod.EXACT,
                matched_fields=("trace_id",),
                reason="Exact trace_id match between log and span.",
            ),
            EvidenceJoin(
                left_id="ev-m",
                right_id="ev-a",
                method=JoinMethod.AGGREGATE,
                matched_fields=("service", "reporter"),
                reason="Aggregate alignment.",
            ),
            EvidenceJoin(
                left_id="ev-c",
                right_id="ev-m",
                method=JoinMethod.TEMPORAL_SEMANTIC,
                matched_fields=("entity_ref", "effective_timestamp"),
                reason="Temporal-semantic association only; not proven causation.",
            ),
        )
        b = _bundle(evidence=(ev_a, ev_b, ev_m, ev_sp, ev_c), joins=joins)

        graph = build_dependency_graph(
            b,
            logs=(
                ("ev-a", _log(log_id="l1", trace_id="tr-x", attributes={"service": "kyc-service"})),
                ("ev-b", _log(log_id="l2", trace_id="tr-x", attributes={"service": "fx-rates-service"})),
            ),
            metrics=(("ev-m", _metric("http_requests_total", {"service": "kyc-service"})),),
            spans=(("ev-sp", _span(trace_id="tr-x", span_id="s1", service="settlement-service")),),
            changes=(("ev-c", _change(target="EnvoyFilter/unrelated-filter", asset_path=None)),),
        )
        assert graph.edges == ()
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_inferred_calls_and_depends_on_subsumed_by_observed_calls(self) -> None:
        ev_m = _ev_ref("ev-m", kind=EvidenceKind.METRIC, entity_ref="payments-api")
        ev_l = _ev_ref("ev-l", kind=EvidenceKind.LOG, entity_ref="payments-api")
        b_no_spans = _bundle(evidence=(ev_m, ev_l))

        # Without spans: INFERRED edges are preserved with accurate basis
        graph_inferred = build_dependency_graph(
            b_no_spans,
            metrics=(
                (
                    "ev-m",
                    _metric(
                        "http_requests_total",
                        {"source": "gateway-edge", "service": "payments-api"},
                    ),
                ),
            ),
            logs=(
                (
                    "ev-l",
                    _log(
                        attributes={
                            "service": "payments-api",
                            "upstream_cluster": "outbound|8080||ledger-service.payments.svc.cluster.local",
                        }
                    ),
                ),
            ),
        )
        inferred_edges = _edges_by_triple(graph_inferred)
        assert set(inferred_edges.keys()) == {
            (
                "service:gateway-edge",
                "service:payments-api",
                GraphEdgeRelation.CALLS,
                GraphEdgeBasis.INFERRED,
            ),
            (
                "service:payments-api",
                "service:ledger-service",
                GraphEdgeRelation.DEPENDS_ON,
                GraphEdgeBasis.INFERRED,
            ),
        }

        # With spans observing both pairs: OBSERVED subsumes INFERRED duplicates
        ev_s1 = _ev_ref("ev-s1", kind=EvidenceKind.SPAN, entity_ref="gateway-edge")
        ev_s2 = _ev_ref("ev-s2", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev_s3 = _ev_ref("ev-s3", kind=EvidenceKind.SPAN, entity_ref="ledger-service")
        b_with_spans = _bundle(evidence=(ev_m, ev_l, ev_s1, ev_s2, ev_s3))

        graph_observed = build_dependency_graph(
            b_with_spans,
            spans=(
                ("ev-s1", _span(trace_id="t1", span_id="a", service="gateway-edge")),
                ("ev-s2", _span(trace_id="t1", span_id="b", parent_span_id="a", service="payments-api")),
                ("ev-s3", _span(trace_id="t1", span_id="c", parent_span_id="b", service="ledger-service")),
            ),
            metrics=(
                (
                    "ev-m",
                    _metric(
                        "http_requests_total",
                        {"source": "gateway-edge", "service": "payments-api"},
                    ),
                ),
            ),
            logs=(
                (
                    "ev-l",
                    _log(
                        attributes={
                            "service": "payments-api",
                            "upstream_cluster": "outbound|8080||ledger-service.payments.svc.cluster.local",
                        }
                    ),
                ),
            ),
        )
        obs_edges = _edges_by_triple(graph_observed)
        assert set(obs_edges.keys()) == {
            (
                "service:gateway-edge",
                "service:payments-api",
                GraphEdgeRelation.CALLS,
                GraphEdgeBasis.OBSERVED,
            ),
            (
                "service:payments-api",
                "service:ledger-service",
                GraphEdgeRelation.CALLS,
                GraphEdgeBasis.OBSERVED,
            ),
        }
        assert validate_evidence_bundle(replace(b_with_spans, graph=graph_observed)) == []


# ---------------------------------------------------------------------------
# 7. Deterministic IDs independent of input order & non-mutation
# ---------------------------------------------------------------------------


class TestDeterminism:
    def test_identical_graph_and_ids_independent_of_input_order(self) -> None:
        ev1 = _ev_ref("ev-s1", kind=EvidenceKind.SPAN, entity_ref="gateway-edge")
        ev2 = _ev_ref("ev-s2", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        ev3 = _ev_ref("ev-s3", kind=EvidenceKind.SPAN, entity_ref="ledger-service")
        ev4 = _ev_ref("ev-m1", kind=EvidenceKind.METRIC, entity_ref="payments-api")
        ev5 = _ev_ref("ev-c1", kind=EvidenceKind.CHANGE, entity_ref="DestinationRule/ledger-service")

        spans = (
            ("ev-s1", _span(trace_id="t1", span_id="a", kind="SERVER", service="gateway-edge", attributes={"http.route": "/v1/payments/charge"})),
            ("ev-s2", _span(trace_id="t1", span_id="b", parent_span_id="a", kind="SERVER", service="payments-api", attributes={"http.route": "/v1/payments/charge"})),
            ("ev-s3", _span(trace_id="t1", span_id="c", parent_span_id="b", kind="SERVER", service="ledger-service")),
        )
        metrics = (
            ("ev-m1", _metric("envoy_cluster_upstream_cx_overflow", {"workload": "payments-api", "cluster": "outbound|8080||ledger-service.payments.svc.cluster.local"})),
        )
        changes = (("ev-c1", _change(target="DestinationRule/ledger-service")),)

        b_fwd = _bundle(evidence=(ev1, ev2, ev3, ev4, ev5))
        b_rev = _bundle(evidence=(ev5, ev4, ev3, ev2, ev1))

        snapshot = copy.deepcopy((spans, metrics, changes))

        g_fwd = build_dependency_graph(b_fwd, spans=spans, metrics=metrics, changes=changes)
        g_rev = build_dependency_graph(
            b_rev,
            telemetry=GraphTelemetryInputs(
                spans=tuple(reversed(spans)),
                metrics=tuple(reversed(metrics)),
                changes=tuple(reversed(changes)),
            ),
        )

        assert g_fwd == g_rev
        assert (spans, metrics, changes) == snapshot

        # Verify canonical IDs match canonical_node_id / canonical_edge_id helpers
        for n in g_fwd.nodes:
            assert n.id == canonical_node_id(n.kind, n.entity_ref)
        for e in g_fwd.edges:
            assert e.id == canonical_edge_id(e.source_id, e.target_id, e.relation, e.basis)
        assert validate_evidence_bundle(replace(b_fwd, graph=g_fwd)) == []


# ---------------------------------------------------------------------------
# 8. Invalid / dangling evidence references rejected
# ---------------------------------------------------------------------------


class TestEvidenceIntegrity:
    def test_dangling_evidence_refs_rejected_and_bundle_validates_cleanly(self) -> None:
        ev_valid = _ev_ref("ev-valid", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        b = _bundle(
            evidence=(ev_valid,),
            joins=(
                EvidenceJoin(
                    left_id="ev-valid",
                    right_id="ev-dangling-join",
                    method=JoinMethod.EXACT,
                    matched_fields=("trace_id", "parent_span_id"),
                    reason="Dangling right_id.",
                ),
            ),
        )

        graph = build_dependency_graph(
            b,
            spans=(
                ("ev-valid", _span(trace_id="t1", span_id="s1", service="payments-api")),
                (
                    "ev-dangling-span",
                    _span(
                        trace_id="t1",
                        span_id="s2",
                        parent_span_id="s1",
                        service="ghost-service",
                    ),
                ),
                ("", _span(trace_id="t1", span_id="s3", service="empty-ref-service")),
            ),
            metrics=(
                ("ev-dangling-metric", _metric("http_requests_total", {"service": "ghost-metric"})),
            ),
            logs=(("ev-dangling-log", _log(attributes={"service": "ghost-log"})),),
            changes=(
                ("ev-dangling-change", _change(target="DestinationRule/ghost-cfg")),
            ),
        )

        nodes = _nodes_by_key(graph)
        assert set(nodes.keys()) == {(GraphNodeKind.SERVICE, "payments-api")}
        assert graph.edges == ()

        # Build a clean bundle (without the synthetic bad join) to assert graph itself is 100% valid
        clean_bundle = _bundle(evidence=(ev_valid,))
        assert validate_evidence_bundle(replace(clean_bundle, graph=graph)) == []


# ---------------------------------------------------------------------------
# 9. Corrected Scenario A end-to-end graph validation
# ---------------------------------------------------------------------------


class TestScenarioAEndToEnd:
    def test_scenario_a_bundle_only_and_enriched_graphs(self) -> None:
        scenario_path = FIXTURES_DIR / "corrected" / "scenario-A.compact.json"
        fixture = json.loads(scenario_path.read_text(encoding="utf-8"))
        dataset_ref = "corrected/scenario-A.compact.json"

        win = TimeWindow(
            start=fixture["window"]["start"],
            end=fixture["window"]["end"],
        )
        scope = Scope(environment="prod", service="payments-api")
        context = RunContext(
            run_id="run-scen-a",
            scope=scope,
            as_of=win.end,
            config_version="cfg-test-1",
            adapter_profile="fixture",
            correlation_id="corr-scen-a",
        )
        anomaly = Anomaly(
            id="anom-scen-a",
            run_id="run-scen-a",
            scope=scope,
            window=win,
            observed_at=win.end,
            reason_code="SLO_BURN",
            quality=DataQuality.MEASURED,
        )

        metrics_q = FixtureMetricsQuery(fixture, dataset_ref)
        logs_q = FixtureLogQuery(fixture, dataset_ref)
        traces_q = FixtureTraceQuery(fixture, dataset_ref)
        changes_q = FixtureChangeEventAdapter.from_fixture_dict(fixture, environment="prod")

        bundle = correlate(
            anomaly,
            Queries(metrics=metrics_q, logs=logs_q, traces=traces_q, changes=changes_q),
            context,
        )
        assert validate_evidence_bundle(bundle) == []

        # --- Mode 1: Bundle-only build_dependency_graph(bundle) ---
        graph_bundle_only = build_dependency_graph(bundle, expected_scope=scope)
        assert validate_evidence_bundle(replace(bundle, graph=graph_bundle_only)) == []

        bo_edges = _edges_by_triple(graph_bundle_only)
        assert (
            "service:gateway-edge",
            "service:payments-api",
            GraphEdgeRelation.CALLS,
            GraphEdgeBasis.OBSERVED,
        ) in bo_edges
        assert (
            "service:payments-api",
            "service:ledger-service",
            GraphEdgeRelation.CALLS,
            GraphEdgeBasis.OBSERVED,
        ) in bo_edges
        assert (
            "configuration:DestinationRule/ledger-service",
            "service:ledger-service",
            GraphEdgeRelation.CONFIGURES,
            GraphEdgeBasis.DECLARED,
        ) in bo_edges

        # --- Mode 2: Enriched with raw telemetry/change pairs from the adapters ---
        # Match raw adapter records to their canonical EvidenceRefs in `bundle.evidence`.
        span_pairs: list[tuple[str, SpanRecord]] = []
        span_ref_by_source = {
            r.source_ref: r.id for r in bundle.evidence if r.kind is EvidenceKind.SPAN
        }
        trace_refs_res = traces_q.search(TraceSpec(scope=scope, service=None, limit=100), win, context)
        assert trace_refs_res.is_ok and trace_refs_res.value is not None
        for tref in trace_refs_res.value:
            tg_res = traces_q.get(TraceRef(trace_id=tref.trace_id), context)
            assert tg_res.is_ok and tg_res.value is not None
            for sp in tg_res.value.spans:
                derived_src = f"derived:span:{sp.trace_id}/{sp.span_id}"
                if derived_src in span_ref_by_source:
                    span_pairs.append((span_ref_by_source[derived_src], sp))

        metric_pairs: list[tuple[str, MetricSeries]] = []
        metric_ref_by_source = {
            r.source_ref: r.id for r in bundle.evidence if r.kind is EvidenceKind.METRIC
        }
        for svc in ("payments-api", "ledger-service", "gateway-edge"):
            svc_scope = Scope(environment="prod", service=svc)
            for m_name in DEFAULT_CORRECTED_METRIC_NAMES:
                m_res = metrics_q.range(QuerySpec(metric_name=m_name, scope=svc_scope, window=win), context)
                if m_res.is_ok and m_res.value is not None:
                    for series in m_res.value.series:
                        src_ref = series.labels.get("source_ref")
                        if src_ref and src_ref in metric_ref_by_source:
                            metric_pairs.append((metric_ref_by_source[src_ref], series))

        log_pairs: list[tuple[str, LogRecord]] = []
        log_ref_by_source = {
            r.source_ref: r.id for r in bundle.evidence if r.kind is EvidenceKind.LOG
        }
        for svc in ("payments-api", "ledger-service", "gateway-edge"):
            svc_scope = Scope(environment="prod", service=svc)
            l_res = logs_q.search(FilterSpec(scope=svc_scope, limit=100), win, None, context)
            if l_res.is_ok and l_res.value is not None:
                for rec in l_res.value.items:
                    if rec.source_ref in log_ref_by_source:
                        log_pairs.append((log_ref_by_source[rec.source_ref], rec))

        change_pairs: list[tuple[str, ChangeRecord]] = []
        chg_ref_by_source = {
            r.source_ref: r.id
            for r in bundle.evidence
            if r.kind in (EvidenceKind.CHANGE, EvidenceKind.CONTROLLER)
        }
        chg_win = build_change_window(win, 3600)
        c_res = changes_q.list(scope, chg_win, ALL_CHANGE_SOURCES, context)
        assert c_res.is_ok and c_res.value is not None
        for rec in c_res.value.items:
            if rec.source_ref in chg_ref_by_source:
                change_pairs.append((chg_ref_by_source[rec.source_ref], rec))

        graph_enriched = build_dependency_graph(
            bundle,
            spans=tuple(span_pairs),
            metrics=tuple(metric_pairs),
            logs=tuple(log_pairs),
            changes=tuple(change_pairs),
            expected_scope=scope,
        )
        assert validate_evidence_bundle(replace(bundle, graph=graph_enriched)) == []

        nodes = _nodes_by_key(graph_enriched)
        edges = _edges_by_triple(graph_enriched)

        # Required Scenario A relationships:
        assert (
            "service:gateway-edge",
            "service:payments-api",
            GraphEdgeRelation.CALLS,
            GraphEdgeBasis.OBSERVED,
        ) in edges
        assert (
            "service:payments-api",
            "service:ledger-service",
            GraphEdgeRelation.CALLS,
            GraphEdgeBasis.OBSERVED,
        ) in edges
        assert (
            "route:/v1/payments/charge",
            "service:payments-api",
            GraphEdgeRelation.ROUTES_TO,
            GraphEdgeBasis.OBSERVED,
        ) in edges
        assert (
            "configuration:DestinationRule/ledger-service",
            "service:ledger-service",
            GraphEdgeRelation.CONFIGURES,
            GraphEdgeBasis.DECLARED,
        ) in edges

        # Exact SERVICE->SERVICE CALLS edges (no fabricated calls):
        service_calls = {
            (src, dst)
            for (src, dst, rel, basis) in edges
            if rel is GraphEdgeRelation.CALLS
            and src.startswith("service:")
            and dst.startswith("service:")
        }
        assert service_calls == {
            ("service:gateway-edge", "service:payments-api"),
            ("service:payments-api", "service:ledger-service"),
        }

        # Namespace enrichment from Envoy upstream_cluster
        assert nodes[(GraphNodeKind.SERVICE, "ledger-service")].namespace == "payments"

        # Unobserved Scenario A context services MUST NOT be fabricated into the graph
        unobserved_services = {
            "kyc-service",
            "fx-rates-service",
            "fx-rates-cache",
            "settlement-service",
            "notification-service",
        }
        observed_entity_refs = {n.entity_ref for n in graph_enriched.nodes}
        assert observed_entity_refs.isdisjoint(unobserved_services)
        # Unobserved routes from request_observations (not in spans) must NOT be fabricated
        assert "/v1/payments/status" not in observed_entity_refs
        assert "/v1/payments/refund" not in observed_entity_refs


# ---------------------------------------------------------------------------
# 10. Additional resource kinds, workload DestinationRule, and edge-case isolation
# ---------------------------------------------------------------------------


class TestAdditionalEdgeCases:
    def test_destination_rule_targets_observed_workload_when_service_absent(self) -> None:
        ev_m = _ev_ref("ev-m", kind=EvidenceKind.METRIC, entity_ref="ledger-service-canary")
        ev_c = _ev_ref(
            "ev-c",
            kind=EvidenceKind.CHANGE,
            entity_ref="DestinationRule/ledger-service-canary",
        )
        b = _bundle(evidence=(ev_m, ev_c))

        graph = build_dependency_graph(
            b,
            metrics=(
                (
                    "ev-m",
                    _metric(
                        "kube_deployment_status_replicas_ready",
                        {"deployment": "ledger-service-canary"},
                    ),
                ),
            ),
            changes=(
                (
                    "ev-c",
                    _change(
                        target="DestinationRule/ledger-service-canary",
                        asset_path="destinationrules/ledger-service-canary.yaml",
                    ),
                ),
            ),
        )
        edges = _edges_by_triple(graph)
        assert (
            "configuration:DestinationRule/ledger-service-canary",
            "workload:ledger-service-canary",
            GraphEdgeRelation.CONFIGURES,
            GraphEdgeBasis.DECLARED,
        ) in edges
        assert (GraphNodeKind.SERVICE, "ledger-service-canary") not in _nodes_by_key(graph)
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_k8s_resource_changes_and_argocd_metrics_classify_accurately(self) -> None:
        ev_dep = _ev_ref("ev-dep", kind=EvidenceKind.CHANGE, entity_ref="Deployment/payments-api")
        ev_pod = _ev_ref("ev-pod", kind=EvidenceKind.CHANGE, entity_ref="Pod/payments-api-xyz")
        ev_svc = _ev_ref("ev-svc", kind=EvidenceKind.CHANGE, entity_ref="Service/ledger-service")
        ev_gitops = _ev_ref("ev-gitops", kind=EvidenceKind.CONTROLLER, entity_ref="infra-mesh")
        ev_argo = _ev_ref("ev-argo", kind=EvidenceKind.METRIC, entity_ref="infra-mesh")
        b = _bundle(evidence=(ev_dep, ev_pod, ev_svc, ev_gitops, ev_argo))

        graph = build_dependency_graph(
            b,
            changes=(
                ("ev-dep", _change(chg_id="c1", target="Deployment/payments-api", asset_path=None)),
                ("ev-pod", _change(chg_id="c2", target="Pod/payments-api-xyz", asset_path=None)),
                ("ev-svc", _change(chg_id="c3", target="Service/ledger-service", asset_path=None)),
                (
                    "ev-gitops",
                    _change(
                        chg_id="c4",
                        source=ChangeSource.GITOPS,
                        effect_kind=ChangeEffectKind.RECONCILIATION,
                        target="infra-mesh",
                        asset_path=None,
                    ),
                ),
            ),
            metrics=(
                ("ev-argo", _metric("argocd_app_info", {"app": "infra-mesh", "auto_sync": "true"})),
            ),
        )
        nodes = _nodes_by_key(graph)
        assert (GraphNodeKind.WORKLOAD, "payments-api") in nodes
        assert (GraphNodeKind.REPLICA, "payments-api-xyz") in nodes
        assert (GraphNodeKind.SERVICE, "ledger-service") in nodes
        assert (GraphNodeKind.CONFIGURATION, "Application/infra-mesh") in nodes
        assert nodes[(GraphNodeKind.CONFIGURATION, "Application/infra-mesh")].evidence_refs == (
            "ev-argo",
            "ev-gitops",
        )
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

    def test_duplicate_ev_ref_with_one_conflicting_scope_rejected_order_independently(self) -> None:
        ev1 = _ev_ref("ev-dup", kind=EvidenceKind.SPAN, entity_ref="payments-api")
        b = _bundle(evidence=(ev1,))
        good = ("ev-dup", _span(service="payments-api", attributes={"environment": "prod"}))
        bad = ("ev-dup", _span(service="payments-api", attributes={"environment": "staging"}))
        scope = Scope(environment="prod")

        g1 = build_dependency_graph(b, spans=(good, bad), expected_scope=scope)
        g2 = build_dependency_graph(b, spans=(bad, good), expected_scope=scope)
        assert g1 == DependencyGraph(nodes=(), edges=())
        assert g2 == g1
        assert validate_evidence_bundle(replace(b, graph=g1)) == []

    def test_bundle_only_parses_typed_entity_refs_and_envoy_clusters(self) -> None:
        ev_cluster = _ev_ref(
            "ev-1",
            kind=EvidenceKind.METRIC,
            entity_ref="outbound|8080||ledger-service.payments.svc.cluster.local",
        )
        ev_svc = _ev_ref("ev-2", kind=EvidenceKind.LOG, entity_ref="Service/payments-api")
        ev_wl = _ev_ref("ev-3", kind=EvidenceKind.LOG, entity_ref="Deployment/payments-api")
        ev_pod = _ev_ref("ev-4", kind=EvidenceKind.LOG, entity_ref="Pod/payments-api-1")
        ev_route = _ev_ref("ev-5", kind=EvidenceKind.REQUEST, entity_ref="/v1/payments/charge")
        b = _bundle(evidence=(ev_cluster, ev_svc, ev_wl, ev_pod, ev_route))

        graph = build_dependency_graph(b)
        nodes = _nodes_by_key(graph)
        assert (GraphNodeKind.SERVICE, "ledger-service") in nodes
        assert nodes[(GraphNodeKind.SERVICE, "ledger-service")].namespace == "payments"
        assert (GraphNodeKind.SERVICE, "payments-api") in nodes
        assert (GraphNodeKind.WORKLOAD, "payments-api") in nodes
        assert (GraphNodeKind.REPLICA, "payments-api-1") in nodes
        assert (GraphNodeKind.ROUTE, "/v1/payments/charge") in nodes
        assert graph.edges == ()
        assert validate_evidence_bundle(replace(b, graph=graph)) == []

