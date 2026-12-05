"""Unit and Scenario A integration tests for backend.intelligence.evidence.correlator."""

from __future__ import annotations

import ast
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from backend.adapters.changes.fixture_adapter import FixtureChangeEventAdapter
from backend.application.agent_bridge import (
    FixtureLogQuery,
    FixtureMetricsQuery,
    FixtureTraceQuery,
)
from backend.contracts.common import Gap, Page, Result, RunContext, Scope, TimeWindow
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
    ChangePageWithSourceReceipts,
    ChangeRecord,
    DependencyGraph,
    EvidenceBundle,
    Exemplar,
    ExemplarSet,
    FilterSpec,
    LogRecord,
    MetricPoint,
    MetricSeries,
    QuerySpec,
    Revision,
    SeriesSet,
    SliEvaluation,
    SliMethod,
    SliTierEvaluation,
    SourceReceipt,
    SpanRecord,
    TraceGraph,
    TraceRef,
    TraceSpec,
)
from backend.contracts.pipeline import CorrelateFn
from backend.contracts.ports import Queries
from backend.contracts.validation import validate_evidence_bundle

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = REPO_ROOT / "fixtures"
CORRELATOR_PATH = REPO_ROOT / "backend" / "intelligence" / "evidence" / "correlator.py"

EXPECTED_22_METRICS: tuple[str, ...] = (
    "argocd_app_info",
    "argocd_app_sync_total",
    "envoy_cluster_circuit_breakers_default_cx_open",
    "envoy_cluster_outlier_detection_ejections_active",
    "envoy_cluster_upstream_cx_active",
    "envoy_cluster_upstream_cx_overflow",
    "envoy_cluster_upstream_rq_pending_overflow",
    "envoy_cluster_upstream_rq_retry",
    "envoy_cluster_upstream_rq_retry_limit_exceeded",
    "envoy_cluster_upstream_rq_retry_success",
    "envoy_cluster_upstream_rq_total",
    "envoy_http_local_rate_limit_enforced",
    "envoy_http_local_rate_limited",
    "http_requests_errors_total",
    "http_requests_total",
    "istio_requests_total",
    "kube_deployment_spec_replicas",
    "kube_deployment_status_replicas_ready",
    "kube_pod_container_status_restarts_total",
    "kube_pod_status_ready",
    "rollout_canary_weight_percent",
    "up",
)


# ---------------------------------------------------------------------------
# Controlled test fakes
# ---------------------------------------------------------------------------


class FakeMetricsQuery:
    """In-memory fake implementing MetricsQuery."""

    def __init__(
        self,
        range_responses: dict[str, Result[SeriesSet]] | None = None,
        exemplar_responses: dict[str, Result[ExemplarSet]] | None = None,
        *,
        default_range: Result[SeriesSet] | None = None,
        default_exemplars: Result[ExemplarSet] | None = None,
    ) -> None:
        self.range_responses = dict(range_responses or {})
        self.exemplar_responses = dict(exemplar_responses or {})
        self.default_range = default_range
        self.default_exemplars = default_exemplars
        self.range_calls: list[QuerySpec] = []
        self.exemplar_calls: list[QuerySpec] = []

    def range(self, spec: QuerySpec, context: RunContext) -> Result[SeriesSet]:
        self.range_calls.append(spec)
        if spec.metric_name in self.range_responses:
            return self.range_responses[spec.metric_name]
        if self.default_range is not None:
            return self.default_range
        return Result.from_gap(
            Gap(
                code="METRIC_NOT_FOUND",
                source=f"{context.adapter_profile}:metrics_port",
                retryable=False,
                detail=f"Metric {spec.metric_name!r} not found",
            )
        )

    def exemplars(self, spec: QuerySpec, context: RunContext) -> Result[ExemplarSet]:
        self.exemplar_calls.append(spec)
        if spec.metric_name in self.exemplar_responses:
            return self.exemplar_responses[spec.metric_name]
        if self.default_exemplars is not None:
            return self.default_exemplars
        return Result.ok(ExemplarSet(exemplars=(), window=spec.window))


class FakeLogQuery:
    """In-memory fake implementing LogQuery with cursor pagination."""

    def __init__(
        self,
        pages_by_service: dict[str | None, dict[str | None, Result[Page[LogRecord]]]] | None = None,
        *,
        default_page: Result[Page[LogRecord]] | None = None,
    ) -> None:
        self.pages_by_service = dict(pages_by_service or {})
        self.default_page = default_page or Result.ok(Page(items=(), next_cursor=None))
        self.calls: list[tuple[FilterSpec, str | None]] = []

    def search(
        self,
        spec: FilterSpec,
        window: TimeWindow,
        cursor: str | None,
        context: RunContext,
    ) -> Result[Page[LogRecord]]:
        self.calls.append((spec, cursor))
        svc_pages = self.pages_by_service.get(spec.scope.service)
        if svc_pages is not None and cursor in svc_pages:
            return svc_pages[cursor]
        if None in self.pages_by_service and cursor in self.pages_by_service[None]:
            return self.pages_by_service[None][cursor]
        return self.default_page


class FakeTraceQuery:
    """In-memory fake implementing TraceQuery."""

    def __init__(
        self,
        search_by_service: dict[str | None, Result[tuple[TraceRef, ...]]] | None = None,
        graphs: dict[str, Result[TraceGraph]] | None = None,
        *,
        default_search: Result[tuple[TraceRef, ...]] | None = None,
    ) -> None:
        self.search_by_service = dict(search_by_service or {})
        self.graphs = dict(graphs or {})
        self.default_search = default_search or Result.ok(())
        self.search_calls: list[TraceSpec] = []
        self.get_calls: list[TraceRef] = []

    def search(
        self,
        spec: TraceSpec,
        window: TimeWindow,
        context: RunContext,
    ) -> Result[tuple[TraceRef, ...]]:
        self.search_calls.append(spec)
        target_svc = spec.service if spec.service is not None else spec.scope.service
        if target_svc in self.search_by_service:
            return self.search_by_service[target_svc]
        if None in self.search_by_service:
            return self.search_by_service[None]
        return self.default_search

    def get(self, ref: TraceRef, context: RunContext) -> Result[TraceGraph]:
        self.get_calls.append(ref)
        if ref.trace_id in self.graphs:
            return self.graphs[ref.trace_id]
        return Result.from_gap(
            Gap(
                code="TRACE_NOT_FOUND",
                source=f"{context.adapter_profile}:trace_query",
                retryable=False,
                detail=f"Trace {ref.trace_id!r} not found",
            )
        )


class FakeChangeEvent:
    """In-memory fake implementing ChangeEvent."""

    def __init__(
        self,
        response: Result[ChangePageWithSourceReceipts] | None = None,
    ) -> None:
        self.response = response or Result.ok(
            ChangePageWithSourceReceipts(
                items=(),
                receipts=tuple(
                    SourceReceipt(source=s, ok=True, count=0) for s in ChangeSource
                ),
                next_cursor=None,
            )
        )
        self.calls: list[tuple[Scope, TimeWindow, tuple[ChangeSource, ...]]] = []

    def list(
        self,
        scope: Scope,
        window: TimeWindow,
        sources: tuple[ChangeSource, ...],
        context: RunContext,
    ) -> Result[ChangePageWithSourceReceipts]:
        self.calls.append((scope, window, sources))
        return self.response

    def revision(self, ref: str, context: RunContext) -> Result[Revision]:
        return Result.from_gap(
            Gap(code="NOT_FOUND", source="changes", retryable=False, detail=ref)
        )


def _window(
    start: str = "2026-12-03T02:00:00+06:00",
    end: str = "2026-12-03T02:05:00+06:00",
) -> TimeWindow:
    return TimeWindow(start=start, end=end)


def _scope(
    *,
    environment: str = "prod",
    service: str | None = "payments-api",
    cluster: str | None = "prod-ap-south-1",
) -> Scope:
    return Scope(environment=environment, service=service, cluster=cluster)


def _context(
    *,
    run_id: str = "run-a-1",
    scope: Scope | None = None,
    as_of: str = "2026-12-03T02:05:00+06:00",
    adapter_profile: str = "fixture-corrected",
) -> RunContext:
    return RunContext(
        run_id=run_id,
        scope=scope or _scope(),
        as_of=as_of,
        config_version="v1",
        adapter_profile=adapter_profile,
        correlation_id=f"corr-{run_id}",
    )


def _anomaly(
    *,
    run_id: str = "run-a-1",
    scope: Scope | None = None,
    window: TimeWindow | None = None,
    observed_at: str = "2026-12-03T02:05:00+06:00",
    sli_evaluation: SliEvaluation | None = None,
) -> Anomaly:
    return Anomaly(
        id="anom-1",
        run_id=run_id,
        scope=scope or _scope(),
        window=window or _window(),
        observed_at=observed_at,
        reason_code="SLO_BURN_HIGH",
        quality=DataQuality.MEASURED,
        sli_evaluation=sli_evaluation,
    )


def _empty_queries() -> Queries:
    return Queries(
        metrics=FakeMetricsQuery(),
        logs=FakeLogQuery(),
        traces=FakeTraceQuery(),
        changes=FakeChangeEvent(),
    )


# ---------------------------------------------------------------------------
# 1. Protocol conformance & AST pure-core import check
# ---------------------------------------------------------------------------


class TestProtocolAndPurity:
    def test_correlate_conforms_to_correlate_fn_protocol(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        assert isinstance(correlate, CorrelateFn)

    def test_correlator_pure_core_ast_imports_and_no_io(self) -> None:
        tree = ast.parse(CORRELATOR_PATH.read_text(encoding="utf-8"))
        forbidden_io = {
            "os",
            "pathlib",
            "io",
            "urllib",
            "http",
            "socket",
            "json",
            "subprocess",
            "shutil",
        }
        imported_roots: set[str] = set()
        imported_modules: set[str] = set()
        open_calls: list[str] = []

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
                imported_modules.add(node.module)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "open":
                    open_calls.append("open")

        non_stdlib = imported_roots - sys.stdlib_module_names
        assert non_stdlib == {"backend"}, f"Unexpected external imports: {non_stdlib}"
        for mod in imported_modules:
            if mod.startswith("backend"):
                assert mod.startswith(
                    ("backend.contracts", "backend.intelligence.evidence")
                ), f"Forbidden backend import in correlator.py: {mod}"
                assert not mod.startswith("backend.adapters"), (
                    f"Pure core must not import adapters: {mod}"
                )
        assert imported_roots.isdisjoint(forbidden_io)
        assert open_calls == []


# ---------------------------------------------------------------------------
# 2. Input, scope, run_id, and window validation
# ---------------------------------------------------------------------------


class TestValidationGaps:
    def test_run_id_mismatch_emits_scope_mismatch(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        bundle = correlate(
            _anomaly(run_id="run-anomaly"),
            _empty_queries(),
            _context(run_id="run-context"),
        )
        assert any(g.code == "SCOPE_MISMATCH" for g in bundle.missing)
        assert validate_evidence_bundle(bundle) == []

    def test_scope_mismatch_emits_scope_mismatch(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        bundle = correlate(
            _anomaly(scope=_scope(environment="staging", service="payments-api")),
            _empty_queries(),
            _context(scope=_scope(environment="prod", service="payments-api")),
        )
        assert any(g.code == "SCOPE_MISMATCH" for g in bundle.missing)
        assert validate_evidence_bundle(bundle) == []

    def test_invalid_window_start_after_end_emits_invalid_window(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        bad_win = _window(
            start="2026-12-03T02:05:00+06:00",
            end="2026-12-03T02:00:00+06:00",
        )
        bundle = correlate(_anomaly(window=bad_win), _empty_queries(), _context())
        assert any(g.code == "INVALID_WINDOW" for g in bundle.missing)
        assert validate_evidence_bundle(bundle) == []

    def test_naive_window_timestamp_emits_invalid_window(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        bad_win = _window(
            start="2026-12-03T02:00:00",
            end="2026-12-03T02:05:00+06:00",
        )
        bundle = correlate(_anomaly(window=bad_win), _empty_queries(), _context())
        assert any(g.code == "INVALID_WINDOW" for g in bundle.missing)
        assert validate_evidence_bundle(bundle) == []


# ---------------------------------------------------------------------------
# 3. Metric collection
# ---------------------------------------------------------------------------


class TestMetricCollection:
    def test_default_22_metric_names_exact_and_no_wildcard(self) -> None:
        from backend.intelligence.evidence.correlator import (
            DEFAULT_CORRECTED_METRIC_NAMES,
            correlate,
        )

        assert len(DEFAULT_CORRECTED_METRIC_NAMES) == 22
        assert tuple(sorted(DEFAULT_CORRECTED_METRIC_NAMES)) == EXPECTED_22_METRICS
        assert "*" not in DEFAULT_CORRECTED_METRIC_NAMES

        metrics = FakeMetricsQuery()
        queries = Queries(
            metrics=metrics,
            logs=FakeLogQuery(),
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        correlate(_anomaly(), queries, _context())
        queried = [c.metric_name for c in metrics.range_calls]
        assert queried == list(DEFAULT_CORRECTED_METRIC_NAMES)
        assert "*" not in queried

    def test_explicit_metric_override_and_explicit_not_found(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        present = MetricSeries(
            name="http_requests_total",
            series_type="counter",
            labels={"service": "payments-api"},
            points=(MetricPoint(timestamp=win.end, value=100.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        metrics = FakeMetricsQuery(
            range_responses={
                "http_requests_total": Result.ok(
                    SeriesSet(series=(present,), window=win, quality=DataQuality.MEASURED)
                )
            }
        )
        queries = Queries(
            metrics=metrics,
            logs=FakeLogQuery(),
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        bundle = correlate(
            _anomaly(window=win),
            queries,
            _context(),
            metric_names=("http_requests_total", "missing_custom_metric"),
        )
        assert [c.metric_name for c in metrics.range_calls] == [
            "http_requests_total",
            "missing_custom_metric",
        ]
        assert any(
            g.code == "METRIC_NOT_FOUND" and "missing_custom_metric" in g.detail
            for g in bundle.missing
        )
        assert validate_evidence_bundle(bundle) == []

    def test_optional_probes_suppress_not_found_when_any_series_collected(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        present = MetricSeries(
            name="http_requests_total",
            series_type="counter",
            labels={"service": "payments-api"},
            points=(MetricPoint(timestamp=win.end, value=100.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        metrics = FakeMetricsQuery(
            range_responses={
                "http_requests_total": Result.ok(
                    SeriesSet(series=(present,), window=win, quality=DataQuality.MEASURED)
                )
            }
        )
        queries = Queries(
            metrics=metrics,
            logs=FakeLogQuery(),
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        bundle = correlate(_anomaly(window=win), queries, _context())
        assert not any(g.code == "METRIC_NOT_FOUND" for g in bundle.missing)

    def test_all_empty_metrics_emits_metric_not_found(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        bundle = correlate(_anomaly(), _empty_queries(), _context())
        assert any(g.code == "METRIC_NOT_FOUND" for g in bundle.missing)

    def test_source_unavailable_short_circuits_metrics_and_exemplars(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        metrics = FakeMetricsQuery(
            default_range=Result.from_gap(
                Gap(
                    code="SOURCE_UNAVAILABLE",
                    source="prometheus",
                    retryable=True,
                    detail="Prometheus unreachable",
                )
            )
        )
        queries = Queries(
            metrics=metrics,
            logs=FakeLogQuery(),
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        bundle = correlate(_anomaly(), queries, _context())
        assert len(metrics.range_calls) == 1
        assert len(metrics.exemplar_calls) == 0
        assert any(g.code == "SOURCE_UNAVAILABLE" for g in bundle.missing)
        assert not any(g.code == "METRIC_NOT_FOUND" for g in bundle.missing)

    def test_metric_dedup_derived_source_ref_and_partial_coverage(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        s_verbatim = MetricSeries(
            name="http_requests_total",
            series_type="counter",
            labels={"service": "payments-api", "source_ref": "prom:series/1"},
            points=(MetricPoint(timestamp=win.end, value=300.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        # Same canonical series with different embedded source_ref -> deduplicated
        s_dup = MetricSeries(
            name="http_requests_total",
            series_type="counter",
            labels={"service": "payments-api", "source_ref": "prom:series/dup"},
            points=(MetricPoint(timestamp=win.end, value=300.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        s_partial = MetricSeries(
            name="http_requests_errors_total",
            series_type="counter",
            labels={"service": "payments-api"},
            points=(
                MetricPoint(timestamp=win.start, value=None),
                MetricPoint(timestamp=win.end, value=12.0),
            ),
            source_grain_s=60,
            coverage=0.5,
        )
        metrics = FakeMetricsQuery(
            range_responses={
                "http_requests_total": Result.ok(
                    SeriesSet(
                        series=(s_verbatim, s_dup),
                        window=win,
                        quality=DataQuality.MEASURED,
                    )
                ),
                "http_requests_errors_total": Result.ok(
                    SeriesSet(
                        series=(s_partial,),
                        window=win,
                        quality=DataQuality.MEASURED,
                    )
                ),
            }
        )
        queries = Queries(
            metrics=metrics,
            logs=FakeLogQuery(),
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        bundle = correlate(
            _anomaly(window=win),
            queries,
            _context(),
            metric_names=("http_requests_total", "http_requests_errors_total"),
        )
        metric_refs = [r for r in bundle.evidence if r.kind == EvidenceKind.METRIC]
        assert len(metric_refs) == 2

        ref_total = next(r for r in metric_refs if r.source_ref == "prom:series/1")
        assert ref_total.quality == DataQuality.MEASURED

        ref_err = next(r for r in metric_refs if r.id != ref_total.id)
        assert ref_err.source_ref.startswith("derived:metric:http_requests_errors_total:")
        assert ref_err.quality == DataQuality.PARTIAL
        assert any(
            g.code == "METRIC_PARTIAL_COVERAGE" and ref_err.id in g.related_refs
            for g in bundle.missing
        )
        assert validate_evidence_bundle(bundle) == []

    def test_sli_long_window_missing_emits_gap(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        sli = SliEvaluation(
            id="sli-1",
            scope=_scope(),
            objective=0.999,
            method=SliMethod.OCCURRENCES,
            window=_window(),
            good=900,
            bad=100,
            total=1000,
            unit="requests",
            coverage=1.0,
            quality=DataQuality.PARTIAL,
            config_version="v1",
            tiers=(
                SliTierEvaluation(
                    tier_name="page",
                    short_window_s=300,
                    long_window_s=3600,
                    good_short=900,
                    bad_short=100,
                    total_short=1000,
                    burn_short=14.4,
                    good_long=None,
                    bad_long=None,
                    total_long=None,
                    burn_long=None,
                    threshold=14.4,
                    page_decision=None,
                ),
            ),
        )
        bundle = correlate(_anomaly(sli_evaluation=sli), _empty_queries(), _context())
        assert any(g.code == "LONG_WINDOW_MISSING" for g in bundle.missing)


# ---------------------------------------------------------------------------
# 4. Log pagination & two-pass peer discovery
# ---------------------------------------------------------------------------


class TestLogPaginationAndPeerDiscovery:
    def test_multi_page_log_pagination_collects_all_pages(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        l1 = LogRecord(
            id="log-1",
            run_id="run-a-1",
            source_ref="loki:1",
            observed_at="2026-12-03T02:01:00+06:00",
            severity="error",
            body="err 1",
        )
        l2 = LogRecord(
            id="log-2",
            run_id="run-a-1",
            source_ref="loki:2",
            observed_at="2026-12-03T02:02:00+06:00",
            severity="error",
            body="err 2",
        )
        logs = FakeLogQuery(
            pages_by_service={
                "payments-api": {
                    None: Result.ok(Page(items=(l1,), next_cursor="c2")),
                    "c2": Result.ok(Page(items=(l2,), next_cursor=None)),
                }
            }
        )
        queries = Queries(
            metrics=FakeMetricsQuery(),
            logs=logs,
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        bundle = correlate(_anomaly(), queries, _context())
        log_refs = [r for r in bundle.evidence if r.kind == EvidenceKind.LOG]
        assert {r.source_ref for r in log_refs} == {"loki:1", "loki:2"}
        assert not any(
            g.code in {"LOG_PAGINATION_TRUNCATED", "LOG_PAGINATION_CYCLE"}
            for g in bundle.missing
        )

    def test_log_pagination_truncated_at_max_pages(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        l1 = LogRecord(
            id="log-1",
            run_id="run-a-1",
            source_ref="loki:1",
            observed_at="2026-12-03T02:01:00+06:00",
            severity="error",
            body="err 1",
        )
        l2 = LogRecord(
            id="log-2",
            run_id="run-a-1",
            source_ref="loki:2",
            observed_at="2026-12-03T02:02:00+06:00",
            severity="error",
            body="err 2",
        )
        logs = FakeLogQuery(
            pages_by_service={
                "payments-api": {
                    None: Result.ok(Page(items=(l1,), next_cursor="c2")),
                    "c2": Result.ok(Page(items=(l2,), next_cursor="c3")),
                }
            }
        )
        queries = Queries(
            metrics=FakeMetricsQuery(),
            logs=logs,
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        bundle = correlate(_anomaly(), queries, _context(), max_log_pages=2)
        assert any(g.code == "LOG_PAGINATION_TRUNCATED" for g in bundle.missing)

    def test_log_pagination_cycle_detected(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        l1 = LogRecord(
            id="log-1",
            run_id="run-a-1",
            source_ref="loki:1",
            observed_at="2026-12-03T02:01:00+06:00",
            severity="error",
            body="err 1",
        )
        logs = FakeLogQuery(
            pages_by_service={
                "payments-api": {
                    None: Result.ok(Page(items=(l1,), next_cursor="c1")),
                    "c1": Result.ok(Page(items=(), next_cursor="c1")),
                }
            }
        )
        queries = Queries(
            metrics=FakeMetricsQuery(),
            logs=logs,
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        bundle = correlate(_anomaly(), queries, _context(), max_log_pages=10)
        assert any(g.code == "LOG_PAGINATION_CYCLE" for g in bundle.missing)

    def test_log_run_id_mismatch_filtered_and_flagged(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        foreign_log = LogRecord(
            id="log-foreign",
            run_id="other-run",
            source_ref="loki:foreign",
            observed_at="2026-12-03T02:01:00+06:00",
            severity="error",
            body="wrong run",
        )
        logs = FakeLogQuery(
            pages_by_service={
                "payments-api": {None: Result.ok(Page(items=(foreign_log,), next_cursor=None))}
            }
        )
        queries = Queries(
            metrics=FakeMetricsQuery(),
            logs=logs,
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        bundle = correlate(_anomaly(), queries, _context())
        assert all(r.id != "log-foreign" for r in bundle.evidence)
        assert any(g.code == "SCOPE_MISMATCH" for g in bundle.missing)
        assert validate_evidence_bundle(bundle) == []

    def test_two_pass_peer_discovery_preserves_env_and_cluster(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        peer_span = SpanRecord(
            trace_id="tr-1",
            span_id="sp-1",
            kind="CLIENT",
            service="payments-api",
            start_time="2026-12-03T02:01:00+06:00",
            duration_ms=15.0,
            status_code="ERROR",
            attributes={"server.address": "ledger-service"},
        )
        peer_log = LogRecord(
            id="LOG-A3",
            run_id="run-a-1",
            source_ref="loki:ledger-a3",
            observed_at="2026-12-03T02:04:03+06:00",
            severity="info",
            body="request served",
            reporter="destination",
            attributes={"service": "ledger-service"},
        )
        logs = FakeLogQuery(
            pages_by_service={
                "payments-api": {None: Result.ok(Page(items=(), next_cursor=None))},
                "ledger-service": {None: Result.ok(Page(items=(peer_log,), next_cursor=None))},
            }
        )
        traces = FakeTraceQuery(
            search_by_service={
                "payments-api": Result.ok((TraceRef(trace_id="tr-1", has_error=True),)),
                "ledger-service": Result.ok(()),
            },
            graphs={"tr-1": Result.ok(TraceGraph(trace_id="tr-1", spans=(peer_span,)))},
        )
        queries = Queries(
            metrics=FakeMetricsQuery(),
            logs=logs,
            traces=traces,
            changes=FakeChangeEvent(),
        )
        bundle = correlate(_anomaly(), queries, _context())
        assert any(r.source_ref == "loki:ledger-a3" for r in bundle.evidence)
        ledger_calls = [spec for spec, _ in logs.calls if spec.scope.service == "ledger-service"]
        assert len(ledger_calls) == 1
        assert ledger_calls[0].scope.environment == "prod"
        assert ledger_calls[0].scope.cluster == "prod-ap-south-1"


# ---------------------------------------------------------------------------
# 5. Trace search/get limits, orphans, synthetic timing & exemplars
# ---------------------------------------------------------------------------


class TestTracesAndExemplars:
    def test_trace_search_and_fetch_limits_and_no_false_not_found(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        # Search returns 100 refs (hits default TraceSpec.limit=100) -> incomplete search
        refs = tuple(TraceRef(trace_id=f"tr-{i:03d}") for i in range(100))
        graphs = {
            f"tr-{i:03d}": Result.ok(
                TraceGraph(
                    trace_id=f"tr-{i:03d}",
                    spans=(
                        SpanRecord(
                            trace_id=f"tr-{i:03d}",
                            span_id=f"sp-{i:03d}",
                            kind="SERVER",
                            service="payments-api",
                            start_time="2026-12-03T02:01:00+06:00",
                            duration_ms=10.0,
                        ),
                    ),
                )
            )
            for i in range(5)
        }
        traces = FakeTraceQuery(
            search_by_service={"payments-api": Result.ok(refs)},
            graphs=graphs,
        )
        queries = Queries(
            metrics=FakeMetricsQuery(),
            logs=FakeLogQuery(),
            traces=traces,
            changes=FakeChangeEvent(),
        )
        bundle = correlate(_anomaly(), queries, _context(), max_trace_fetches=5)
        assert len(traces.get_calls) == 5
        assert any(g.code == "TRACE_SEARCH_LIMIT_REACHED" for g in bundle.missing)
        assert any(g.code == "TRACE_FETCH_LIMIT_REACHED" for g in bundle.missing)
        # Must NOT emit TRACE_NOT_FOUND for skipped traces or incomplete search
        assert not any(g.code == "TRACE_NOT_FOUND" for g in bundle.missing)

    def test_orphan_spans_detected(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        orphan_span = SpanRecord(
            trace_id="tr-orphan",
            span_id="sp-child",
            parent_span_id="missing-parent",
            kind="SERVER",
            service="payments-api",
            start_time="2026-12-03T02:01:00+06:00",
            duration_ms=12.0,
        )
        traces = FakeTraceQuery(
            search_by_service={"payments-api": Result.ok((TraceRef(trace_id="tr-orphan"),))},
            graphs={
                "tr-orphan": Result.ok(
                    TraceGraph(
                        trace_id="tr-orphan",
                        spans=(orphan_span,),
                        orphan_span_ids=("sp-child",),
                    )
                )
            },
        )
        queries = Queries(
            metrics=FakeMetricsQuery(),
            logs=FakeLogQuery(),
            traces=traces,
            changes=FakeChangeEvent(),
        )
        bundle = correlate(_anomaly(), queries, _context())
        assert any(g.code == "ORPHAN_SPANS_DETECTED" for g in bundle.missing)

    def test_synthetic_span_timing_partial_and_withholds_temporal_joins(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        ctx = _context(as_of="2026-12-03T02:05:00+06:00")
        synth_span = SpanRecord(
            trace_id="tr-synth",
            span_id="sp-synth",
            kind="CLIENT",
            service="payments-api",
            start_time=ctx.as_of,
            duration_ms=0.0,
            status_code="ERROR",
            attributes={"server.address": "ledger-service"},
        )
        chg = ChangeRecord(
            id="chg-1",
            run_id=ctx.run_id,
            source=ChangeSource.GIT,
            effect_kind=ChangeEffectKind.MUTATION,
            operation="merge",
            target="destinationrules/ledger-service.yaml",
            source_ref="CFG-014",
            field_path="trafficPolicy.connectionPool.tcp.maxConnections",
            previous_value="200",
            current_value="20",
            synced_at="2026-12-03T01:56:00+06:00",
        )
        log = LogRecord(
            id="log-synth",
            run_id=ctx.run_id,
            source_ref="loki:synth",
            observed_at="2026-12-03T02:04:00+06:00",
            severity="warn",
            body="overflow",
            trace_id="tr-synth",
        )
        logs = FakeLogQuery(
            pages_by_service={
                "payments-api": {None: Result.ok(Page(items=(log,), next_cursor=None))}
            }
        )
        traces = FakeTraceQuery(
            search_by_service={"payments-api": Result.ok((TraceRef(trace_id="tr-synth"),))},
            graphs={"tr-synth": Result.ok(TraceGraph(trace_id="tr-synth", spans=(synth_span,)))},
        )
        changes = FakeChangeEvent(
            response=Result.ok(
                ChangePageWithSourceReceipts(
                    items=(chg,),
                    receipts=tuple(SourceReceipt(source=s, ok=True, count=0) for s in ChangeSource),
                )
            )
        )
        queries = Queries(metrics=FakeMetricsQuery(), logs=logs, traces=traces, changes=changes)
        bundle = correlate(_anomaly(), queries, ctx)

        span_ref = next(r for r in bundle.evidence if r.kind == EvidenceKind.SPAN)
        assert span_ref.source_ref == "derived:span:tr-synth/sp-synth"
        assert span_ref.quality == DataQuality.PARTIAL
        assert span_ref.observed_at is None
        assert any(
            g.code == "SPAN_TIMING_UNMEASURED" and span_ref.id in g.related_refs
            for g in bundle.missing
        )
        # Valid EXACT join (log <-> span via trace_id) is allowed
        assert any(
            j.method == JoinMethod.EXACT and span_ref.id in (j.left_id, j.right_id)
            for j in bundle.joins
        )
        # Temporal joins involving synthetic-timing span must be withheld
        assert not any(
            j.method == JoinMethod.TEMPORAL_SEMANTIC and span_ref.id in (j.left_id, j.right_id)
            for j in bundle.joins
        )
        assert validate_evidence_bundle(bundle) == []

    def test_exemplar_exact_join_and_unresolved_and_trace_not_found(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        series = MetricSeries(
            name="http_requests_errors_total",
            series_type="counter",
            labels={"service": "payments-api"},
            points=(MetricPoint(timestamp=win.end, value=50.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        ex_matched = Exemplar(
            timestamp="2026-12-03T02:04:01+06:00",
            value=1.0,
            trace_id="tr-ex-ok",
            labels={"service": "payments-api"},
        )
        ex_missing_trace = Exemplar(
            timestamp="2026-12-03T02:04:02+06:00",
            value=1.0,
            trace_id="tr-ex-missing",
            labels={"service": "payments-api"},
        )
        ex_unresolved = Exemplar(
            timestamp="2026-12-03T02:04:03+06:00",
            value=1.0,
            trace_id="tr-ex-ok",
            labels={"service": "other-service"},
        )
        metrics = FakeMetricsQuery(
            range_responses={
                "http_requests_errors_total": Result.ok(
                    SeriesSet(series=(series,), window=win, quality=DataQuality.MEASURED)
                )
            },
            exemplar_responses={
                "http_requests_errors_total": Result.ok(
                    ExemplarSet(
                        exemplars=(ex_matched, ex_missing_trace, ex_unresolved),
                        window=win,
                    )
                )
            },
        )
        span = SpanRecord(
            trace_id="tr-ex-ok",
            span_id="sp-ex",
            kind="SERVER",
            service="payments-api",
            start_time="2026-12-03T02:04:01+06:00",
            duration_ms=20.0,
            status_code="ERROR",
        )
        traces = FakeTraceQuery(
            search_by_service={"payments-api": Result.ok(())},
            graphs={"tr-ex-ok": Result.ok(TraceGraph(trace_id="tr-ex-ok", spans=(span,)))},
        )
        queries = Queries(
            metrics=metrics,
            logs=FakeLogQuery(),
            traces=traces,
            changes=FakeChangeEvent(),
        )
        bundle = correlate(
            _anomaly(window=win),
            queries,
            _context(),
            metric_names=("http_requests_errors_total",),
        )
        ex_joins = [
            j
            for j in bundle.joins
            if j.method == JoinMethod.EXACT
            and j.matched_fields == ("exemplar.trace_id", "trace_id")
        ]
        assert len(ex_joins) == 1
        assert ex_joins[0].query_ref is not None
        assert ex_joins[0].query_ref.template == "metrics.exemplars"
        assert any(g.code == "EXEMPLAR_PARENT_UNRESOLVED" for g in bundle.missing)
        assert any(
            g.code == "TRACE_NOT_FOUND" and "tr-ex-missing" in g.detail
            for g in bundle.missing
        )
        assert validate_evidence_bundle(bundle) == []


# ---------------------------------------------------------------------------
# 6. Change collection & TEMPORAL_SEMANTIC joins
# ---------------------------------------------------------------------------


class TestChangeCollection:
    def test_change_pagination_unsupported_and_receipt_gaps(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        changes = FakeChangeEvent(
            response=Result.ok(
                ChangePageWithSourceReceipts(
                    items=(),
                    receipts=(
                        SourceReceipt(source=ChangeSource.GIT, ok=True, count=0),
                        SourceReceipt(
                            source=ChangeSource.GITOPS,
                            ok=False,
                            gap_code="SOURCE_UNAVAILABLE",
                            detail="ArgoCD unreachable",
                        ),
                    ),
                    next_cursor="page-2",
                )
            )
        )
        queries = Queries(
            metrics=FakeMetricsQuery(),
            logs=FakeLogQuery(),
            traces=FakeTraceQuery(),
            changes=changes,
        )
        bundle = correlate(_anomaly(), queries, _context())
        assert any(g.code == "CHANGE_PAGINATION_UNSUPPORTED" for g in bundle.missing)
        assert any(
            g.code == "SOURCE_UNAVAILABLE" and g.source == "changes:gitops"
            for g in bundle.missing
        )

    def test_mutation_proven_vs_incomplete_vs_noop_and_reconciliation(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        ctx = _context()
        win = _window()
        raw_events = [
            # 1. Proven delta GIT mutation (merged only -> unverified deployment wording)
            {
                "id": "CHG-PROVEN",
                "source": "git",
                "operation": "merge",
                "path": "destinationrules/ledger-service.yaml",
                "object_kind": "DestinationRule",
                "object_name": "ledger-service",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "previous_value": "200",
                "current_value": "20",
                "merged_at": "2026-12-03T01:55:30+06:00",
            },
            # 2. Incomplete mutation (missing current_value) -> PARTIAL + gap, no join
            {
                "id": "CHG-INCOMPLETE",
                "source": "k8s_audit",
                "verb": "patch",
                "path": "destinationrules/ledger-service.yaml",
                "object_kind": "DestinationRule",
                "object_name": "ledger-service",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "previous_value": "200",
                "observed_at": "2026-12-03T01:56:00+06:00",
            },
            # 3. No-op mutation (previous == current) -> no TEMPORAL_SEMANTIC join
            {
                "id": "CHG-NOOP",
                "source": "git",
                "operation": "commit",
                "path": "destinationrules/ledger-service.yaml",
                "object_kind": "DestinationRule",
                "object_name": "ledger-service",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "previous_value": "200",
                "current_value": "200",
                "synced_at": "2026-12-03T01:57:00+06:00",
            },
            # 4. Valid RECONCILIATION -> CONTROLLER + timing association join
            {
                "id": "CHG-SYNC",
                "source": "gitops",
                "operation": "sync",
                "kind": "DestinationRule",
                "name": "ledger-service",
                "synced_at": "2026-12-03T01:58:00+06:00",
            },
            # 5. sync-skipped RECONCILIATION -> excluded from TEMPORAL_SEMANTIC joins
            {
                "id": "CHG-SKIPPED",
                "source": "gitops",
                "operation": "sync-skipped",
                "kind": "DestinationRule",
                "name": "ledger-service",
                "observed_at": "2026-12-03T01:59:00+06:00",
            },
        ]
        adapter = FixtureChangeEventAdapter(raw_events)
        span = SpanRecord(
            trace_id="tr-chg",
            span_id="sp-chg",
            kind="CLIENT",
            service="payments-api",
            start_time="2026-12-03T02:01:00+06:00",
            duration_ms=10.0,
            status_code="ERROR",
            attributes={
                "server.address": "ledger-service",
                "upstream_cluster": "outbound|8080||ledger-service.payments.svc.cluster.local",
            },
        )
        metric = MetricSeries(
            name="envoy_cluster_upstream_cx_overflow",
            series_type="counter",
            labels={
                "cluster": "outbound|8080||ledger-service.payments.svc.cluster.local",
                "workload": "payments-api",
            },
            points=(MetricPoint(timestamp=win.end, value=4688.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        queries = Queries(
            metrics=FakeMetricsQuery(
                range_responses={
                    "envoy_cluster_upstream_cx_overflow": Result.ok(
                        SeriesSet(series=(metric,), window=win, quality=DataQuality.MEASURED)
                    )
                }
            ),
            logs=FakeLogQuery(),
            traces=FakeTraceQuery(
                search_by_service={"payments-api": Result.ok((TraceRef(trace_id="tr-chg"),))},
                graphs={"tr-chg": Result.ok(TraceGraph(trace_id="tr-chg", spans=(span,)))},
            ),
            changes=adapter,
        )
        bundle = correlate(
            _anomaly(window=win),
            queries,
            ctx,
            metric_names=("envoy_cluster_upstream_cx_overflow",),
        )

        by_src = {r.source_ref: r for r in bundle.evidence}
        assert by_src["CHG-PROVEN"].quality == DataQuality.MEASURED
        assert by_src["CHG-PROVEN"].kind == EvidenceKind.CHANGE
        assert by_src["CHG-INCOMPLETE"].quality == DataQuality.PARTIAL
        assert by_src["CHG-SYNC"].kind == EvidenceKind.CONTROLLER

        assert any(
            g.code == "CHANGE_FIELD_DELTA_INCOMPLETE"
            and by_src["CHG-INCOMPLETE"].id in g.related_refs
            for g in bundle.missing
        )

        temporal_joins = [j for j in bundle.joins if j.method == JoinMethod.TEMPORAL_SEMANTIC]
        joined_change_ids = {j.left_id for j in temporal_joins} | {j.right_id for j in temporal_joins}
        assert by_src["CHG-PROVEN"].id in joined_change_ids
        assert by_src["CHG-SYNC"].id in joined_change_ids
        assert by_src["CHG-INCOMPLETE"].id not in joined_change_ids
        assert by_src["CHG-NOOP"].id not in joined_change_ids
        assert by_src["CHG-SKIPPED"].id not in joined_change_ids

        for j in temporal_joins:
            assert "Temporal-semantic association only; not proven causation." in j.reason
        proven_join = next(
            j for j in temporal_joins if by_src["CHG-PROVEN"].id in (j.left_id, j.right_id)
        )
        assert "unverified" in proven_join.reason.lower()
        sync_join = next(
            j for j in temporal_joins if by_src["CHG-SYNC"].id in (j.left_id, j.right_id)
        )
        assert "controller" in sync_join.reason.lower()
        assert validate_evidence_bundle(bundle) == []


# ---------------------------------------------------------------------------
# 7. Conservative contradictions & determinism
# ---------------------------------------------------------------------------


class TestContradictionsAndDeterminism:
    def test_conflicting_metric_span_and_change_emit_contradictions(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        m1 = MetricSeries(
            name="http_requests_errors_total",
            series_type="counter",
            labels={"service": "payments-api", "source_ref": "prom:m1"},
            points=(MetricPoint(timestamp=win.end, value=100.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        m2 = MetricSeries(
            name="http_requests_errors_total",
            series_type="counter",
            labels={"service": "payments-api", "source_ref": "prom:m2"},
            points=(MetricPoint(timestamp=win.end, value=0.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        err_log = LogRecord(
            id="log-c-err",
            run_id="run-a-1",
            source_ref="loki:c-err",
            observed_at="2026-12-03T02:01:00+06:00",
            severity="error",
            body="503 overflow",
            trace_id="tr-c",
            attributes={"service": "payments-api"},
        )
        sp_ok = SpanRecord(
            trace_id="tr-c",
            span_id="sp-2",
            kind="SERVER",
            service="payments-api",
            start_time="2026-12-03T02:01:00+06:00",
            duration_ms=10.0,
            status_code="OK",
        )
        c1 = ChangeRecord(
            id="chg-c1",
            run_id="run-a-1",
            source=ChangeSource.GIT,
            effect_kind=ChangeEffectKind.MUTATION,
            operation="merge",
            target="DestinationRule/ledger-service",
            source_ref="chg:1",
            field_path="trafficPolicy.connectionPool.tcp.maxConnections",
            previous_value="200",
            current_value="20",
            revision="rev-1",
            synced_at="2026-12-03T01:56:00+06:00",
        )
        c2 = ChangeRecord(
            id="chg-c2",
            run_id="run-a-1",
            source=ChangeSource.GITOPS,
            effect_kind=ChangeEffectKind.MUTATION,
            operation="sync",
            target="DestinationRule/ledger-service",
            source_ref="chg:2",
            field_path="trafficPolicy.connectionPool.tcp.maxConnections",
            previous_value="200",
            current_value="50",
            revision="rev-1",
            synced_at="2026-12-03T01:56:05+06:00",
        )
        queries = Queries(
            metrics=FakeMetricsQuery(
                range_responses={
                    "http_requests_errors_total": Result.ok(
                        SeriesSet(series=(m1, m2), window=win, quality=DataQuality.MEASURED)
                    )
                }
            ),
            logs=FakeLogQuery(
                pages_by_service={
                    "payments-api": {None: Result.ok(Page(items=(err_log,), next_cursor=None))}
                }
            ),
            traces=FakeTraceQuery(
                search_by_service={"payments-api": Result.ok((TraceRef(trace_id="tr-c"),))},
                graphs={
                    "tr-c": Result.ok(TraceGraph(trace_id="tr-c", spans=(sp_ok,)))
                },
            ),
            changes=FakeChangeEvent(
                response=Result.ok(
                    ChangePageWithSourceReceipts(
                        items=(c1, c2),
                        receipts=tuple(
                            SourceReceipt(source=s, ok=True, count=0) for s in ChangeSource
                        ),
                    )
                )
            ),
        )
        bundle = correlate(
            _anomaly(window=win),
            queries,
            _context(),
            metric_names=("http_requests_errors_total",),
        )
        assert len(bundle.contradictions) >= 3
        assert validate_evidence_bundle(bundle) == []

    def test_determinism_independent_of_input_order(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        m1 = MetricSeries(
            name="http_requests_total",
            series_type="counter",
            labels={"service": "payments-api"},
            points=(MetricPoint(timestamp=win.end, value=300.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        m2 = MetricSeries(
            name="http_requests_errors_total",
            series_type="counter",
            labels={"service": "payments-api"},
            points=(MetricPoint(timestamp=win.end, value=30.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        l1 = LogRecord(
            id="log-1",
            run_id="run-a-1",
            source_ref="loki:1",
            observed_at="2026-12-03T02:01:00+06:00",
            severity="warn",
            body="overflow",
            trace_id="tr-1",
        )
        l2 = LogRecord(
            id="log-2",
            run_id="run-a-1",
            source_ref="loki:2",
            observed_at="2026-12-03T02:02:00+06:00",
            severity="info",
            body="ok",
            trace_id="tr-1",
        )
        sp1 = SpanRecord(
            trace_id="tr-1",
            span_id="sp-1",
            kind="SERVER",
            service="payments-api",
            start_time="2026-12-03T02:01:00+06:00",
            duration_ms=15.0,
            status_code="ERROR",
            attributes={"http.route": "/v1/payments/charge"},
        )
        sp2 = SpanRecord(
            trace_id="tr-1",
            span_id="sp-2",
            parent_span_id="sp-1",
            kind="CLIENT",
            service="payments-api",
            start_time="2026-12-03T02:01:01+06:00",
            duration_ms=10.0,
            status_code="ERROR",
        )

        def run_with_order(rev: bool) -> str:
            logs_items = (l2, l1) if rev else (l1, l2)
            spans_items = (sp2, sp1) if rev else (sp1, sp2)
            queries = Queries(
                metrics=FakeMetricsQuery(
                    range_responses={
                        "http_requests_total": Result.ok(
                            SeriesSet(series=(m1,), window=win, quality=DataQuality.MEASURED)
                        ),
                        "http_requests_errors_total": Result.ok(
                            SeriesSet(series=(m2,), window=win, quality=DataQuality.MEASURED)
                        ),
                    }
                ),
                logs=FakeLogQuery(
                    pages_by_service={
                        "payments-api": {
                            None: Result.ok(Page(items=logs_items, next_cursor=None))
                        }
                    }
                ),
                traces=FakeTraceQuery(
                    search_by_service={
                        "payments-api": Result.ok((TraceRef(trace_id="tr-1"),))
                    },
                    graphs={"tr-1": Result.ok(TraceGraph(trace_id="tr-1", spans=spans_items))},
                ),
                changes=FakeChangeEvent(),
            )
            bundle = correlate(
                _anomaly(window=win),
                queries,
                _context(),
                metric_names=(
                    ("http_requests_errors_total", "http_requests_total")
                    if rev
                    else ("http_requests_total", "http_requests_errors_total")
                ),
            )
            return json.dumps(asdict(bundle), sort_keys=True)

        assert run_with_order(False) == run_with_order(True)


# ---------------------------------------------------------------------------
# 8. Corrected Scenario A end-to-end integration test
# ---------------------------------------------------------------------------


class TestScenarioAEndToEnd:
    def test_corrected_scenario_a_end_to_end(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        fixture_path = FIXTURES_DIR / "corrected" / "scenario-A.compact.json"
        fixture: dict[str, Any] = json.loads(fixture_path.read_text(encoding="utf-8"))
        dataset_ref = "scenario-A.compact.json"

        win = TimeWindow(
            start=fixture["window"]["start"],
            end=fixture["window"]["end"],
        )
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
        queries = Queries(
            metrics=FixtureMetricsQuery(fixture, dataset_ref),
            logs=FixtureLogQuery(fixture, dataset_ref),
            traces=FixtureTraceQuery(fixture, dataset_ref),
            changes=FixtureChangeEventAdapter.from_fixture_dict(fixture),
        )

        bundle = correlate(anomaly, queries, ctx)

        # Valid bundle & constructed DependencyGraph
        assert validate_evidence_bundle(bundle) == []
        assert bundle.contradictions == ()
        assert bundle.affected_routes == ("/v1/payments/charge",)
        assert len(bundle.graph.nodes) > 0
        assert len(bundle.graph.edges) > 0

        evidence_ids = {r.id for r in bundle.evidence}
        nodes_by_id = {n.id: n for n in bundle.graph.nodes}
        service_nodes = {
            n.entity_ref: n for n in bundle.graph.nodes if n.kind == GraphNodeKind.SERVICE
        }
        assert {"gateway-edge", "payments-api", "ledger-service"}.issubset(service_nodes)
        assert service_nodes["ledger-service"].namespace == "payments"
        assert "nonexistent-service" not in service_nodes

        observed_calls = {
            (nodes_by_id[e.source_id].entity_ref, nodes_by_id[e.target_id].entity_ref)
            for e in bundle.graph.edges
            if e.relation == GraphEdgeRelation.CALLS and e.basis == GraphEdgeBasis.OBSERVED
        }
        assert ("gateway-edge", "payments-api") in observed_calls
        assert ("payments-api", "ledger-service") in observed_calls

        observed_routes = {
            (nodes_by_id[e.source_id].entity_ref, nodes_by_id[e.target_id].entity_ref)
            for e in bundle.graph.edges
            if e.relation == GraphEdgeRelation.ROUTES_TO and e.basis == GraphEdgeBasis.OBSERVED
        }
        assert ("/v1/payments/charge", "payments-api") in observed_routes

        declared_config = {
            (nodes_by_id[e.source_id].kind, nodes_by_id[e.target_id].entity_ref)
            for e in bundle.graph.edges
            if e.relation == GraphEdgeRelation.CONFIGURES and e.basis == GraphEdgeBasis.DECLARED
        }
        assert (GraphNodeKind.CONFIGURATION, "ledger-service") in declared_config

        for edge in bundle.graph.edges:
            assert edge.evidence_refs
            assert set(edge.evidence_refs).issubset(evidence_ids)

        # All 8 metrics (MET-A1..A8)
        metric_refs = [r for r in bundle.evidence if r.kind == EvidenceKind.METRIC]
        assert len(metric_refs) == 8
        for i in range(1, 9):
            assert any(f"MET-A{i}" in r.source_ref for r in metric_refs)

        # All 3 logs (LOG-A1..A3, with LOG-A3 collected via peer discovery on ledger-service)
        log_refs = [r for r in bundle.evidence if r.kind == EvidenceKind.LOG]
        assert len(log_refs) == 3
        for i in range(1, 4):
            assert any(f"LOG-A{i}" in r.source_ref for r in log_refs)

        # All 5 spans (SPN-A1..A5 across tr-a01 and tr-a03)
        span_refs = [r for r in bundle.evidence if r.kind == EvidenceKind.SPAN]
        assert len(span_refs) == 5
        span_source_refs = {r.source_ref for r in span_refs}
        assert span_source_refs == {
            "derived:span:tr-a01/a1-root",
            "derived:span:tr-a01/a1-pay",
            "derived:span:tr-a01/a1-cli",
            "derived:span:tr-a03/a3-cli",
            "derived:span:tr-a03/a3-srv",
        }

        # Healthy destination counter-evidence preserved
        assert any(r.entity_ref == "ledger-service" and r.kind == EvidenceKind.LOG for r in log_refs)
        assert any(r.entity_ref == "ledger-service" and r.kind == EvidenceKind.SPAN for r in span_refs)
        assert any(r.entity_ref == "ledger-service" and r.kind == EvidenceKind.METRIC for r in metric_refs)

        # CFG-014 and CFG-014b both preserved (distinct field_path, not collapsed); CFG-009 outside 1h lookback
        change_refs = [r for r in bundle.evidence if r.kind == EvidenceKind.CHANGE]
        change_source_refs = {r.source_ref for r in change_refs}
        assert change_source_refs == {"CFG-014", "CFG-014b"}
        assert len(change_refs) == 2

        # Expected EXACT, AGGREGATE, and non-causal TEMPORAL_SEMANTIC joins
        exact_joins = [j for j in bundle.joins if j.method == JoinMethod.EXACT]
        aggregate_joins = [j for j in bundle.joins if j.method == JoinMethod.AGGREGATE]
        temporal_joins = [j for j in bundle.joins if j.method == JoinMethod.TEMPORAL_SEMANTIC]

        log_a1_id = next(r.id for r in log_refs if "LOG-A1" in r.source_ref)
        log_a2_id = next(r.id for r in log_refs if "LOG-A2" in r.source_ref)
        log_a3_id = next(r.id for r in log_refs if "LOG-A3" in r.source_ref)
        tr_a01_span_ids = {r.id for r in span_refs if "tr-a01/" in r.source_ref}
        tr_a03_span_ids = {r.id for r in span_refs if "tr-a03/" in r.source_ref}
        assert all(
            any(j.left_id == log_a1_id and j.right_id == sid and "trace_id" in j.matched_fields for j in exact_joins)
            for sid in tr_a01_span_ids
        )
        assert all(
            any(j.left_id == log_a3_id and j.right_id == sid and "trace_id" in j.matched_fields for j in exact_joins)
            for sid in tr_a03_span_ids
        )
        assert any(j.matched_fields == ("trace_id", "parent_span_id") for j in exact_joins)

        assert len(aggregate_joins) >= 1
        assert any(j.right_id in {log_a1_id, log_a2_id} for j in aggregate_joins)

        cfg_014_id = next(r.id for r in change_refs if r.source_ref == "CFG-014")
        cfg_014b_id = next(r.id for r in change_refs if r.source_ref == "CFG-014b")
        assert any(j.left_id == cfg_014_id for j in temporal_joins)
        assert any(j.left_id == cfg_014b_id for j in temporal_joins)
        assert all(
            "Temporal-semantic association only; not proven causation." in j.reason
            for j in temporal_joins
        )

        # Missing tr-a02, synthetic span timing, missing exemplars, all 3 missing change sources
        gap_codes = {g.code for g in bundle.missing}
        assert "TRACE_NOT_FOUND" in gap_codes
        assert any(
            g.code == "TRACE_NOT_FOUND"
            and "tr-a02" in g.detail
            and log_a2_id in g.related_refs
            for g in bundle.missing
        )
        unmeasured_gaps = [g for g in bundle.missing if g.code == "SPAN_TIMING_UNMEASURED"]
        assert len(unmeasured_gaps) == 2
        assert any(tr_a01_span_ids <= set(g.related_refs) for g in unmeasured_gaps)
        assert any(tr_a03_span_ids <= set(g.related_refs) for g in unmeasured_gaps)
        assert "EXEMPLARS_UNAVAILABLE" in gap_codes
        missing_change_sources = {g.source for g in bundle.missing}
        assert {"changes:gitops", "changes:k8s_audit", "changes:feature_flag"} <= missing_change_sources


class TestRemediationRegressions:
    """Focused regression tests for C1-C5."""

    def test_c1_exemplar_skipped_failed_scope_rejected_empty_and_incomplete_search(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        series = MetricSeries(
            name="http_requests_errors_total",
            series_type="counter",
            labels={"service": "payments-api"},
            points=(MetricPoint(timestamp=win.end, value=10.0),),
            source_grain_s=300,
            coverage=1.0,
        )

        # 1. Skipped trace (max_trace_fetches=1 picks tr-01, skips tr-02)
        metrics_skip = FakeMetricsQuery(
            range_responses={
                "http_requests_errors_total": Result.ok(
                    SeriesSet(series=(series,), window=win, quality=DataQuality.MEASURED)
                )
            },
            exemplar_responses={
                "http_requests_errors_total": Result.ok(
                    ExemplarSet(
                        exemplars=(
                            Exemplar(
                                timestamp="2026-12-03T02:04:01+06:00",
                                value=1.0,
                                trace_id="tr-02",
                                labels={"service": "payments-api"},
                            ),
                        ),
                        window=win,
                    )
                )
            },
        )
        traces_skip = FakeTraceQuery(
            search_by_service={"payments-api": Result.ok((TraceRef(trace_id="tr-01"),))},
            graphs={
                "tr-01": Result.ok(
                    TraceGraph(
                        trace_id="tr-01",
                        spans=(
                            SpanRecord(
                                trace_id="tr-01",
                                span_id="sp-01",
                                kind="SERVER",
                                service="payments-api",
                                start_time="2026-12-03T02:01:00+06:00",
                                duration_ms=10.0,
                            ),
                        ),
                    )
                )
            },
        )
        bundle_skip = correlate(
            _anomaly(window=win),
            Queries(metrics=metrics_skip, logs=FakeLogQuery(), traces=traces_skip, changes=FakeChangeEvent()),
            _context(),
            metric_names=("http_requests_errors_total",),
            max_trace_fetches=1,
        )
        assert any(g.code == "TRACE_FETCH_LIMIT_REACHED" for g in bundle_skip.missing)
        assert not any(g.code == "TRACE_NOT_FOUND" for g in bundle_skip.missing)

        # 2. Failed trace (BACKEND_TIMEOUT)
        traces_fail = FakeTraceQuery(
            graphs={
                "tr-02": Result.from_gap(
                    Gap(
                        code="BACKEND_TIMEOUT",
                        source="fixture:traces_port",
                        retryable=True,
                        detail="Timed out fetching tr-02",
                    )
                )
            }
        )
        bundle_fail = correlate(
            _anomaly(window=win),
            Queries(metrics=metrics_skip, logs=FakeLogQuery(), traces=traces_fail, changes=FakeChangeEvent()),
            _context(),
            metric_names=("http_requests_errors_total",),
        )
        assert any(g.code == "BACKEND_TIMEOUT" for g in bundle_fail.missing)
        assert not any(g.code == "TRACE_NOT_FOUND" for g in bundle_fail.missing)

        # 3. Scope-rejected trace (all spans from staging)
        traces_scope = FakeTraceQuery(
            graphs={
                "tr-02": Result.ok(
                    TraceGraph(
                        trace_id="tr-02",
                        spans=(
                            SpanRecord(
                                trace_id="tr-02",
                                span_id="sp-02",
                                kind="SERVER",
                                service="payments-api",
                                start_time="2026-12-03T02:01:00+06:00",
                                duration_ms=10.0,
                                attributes={"environment": "staging"},
                            ),
                        ),
                    )
                )
            }
        )
        bundle_scope = correlate(
            _anomaly(window=win),
            Queries(metrics=metrics_skip, logs=FakeLogQuery(), traces=traces_scope, changes=FakeChangeEvent()),
            _context(),
            metric_names=("http_requests_errors_total",),
        )
        assert any(g.code == "SCOPE_MISMATCH" for g in bundle_scope.missing)
        assert not any(g.code == "TRACE_NOT_FOUND" for g in bundle_scope.missing)

        # 4. Successfully fetched but empty TraceGraph -> TRACE_NOT_FOUND
        traces_empty = FakeTraceQuery(
            graphs={"tr-02": Result.ok(TraceGraph(trace_id="tr-02", spans=()))}
        )
        bundle_empty = correlate(
            _anomaly(window=win),
            Queries(metrics=metrics_skip, logs=FakeLogQuery(), traces=traces_empty, changes=FakeChangeEvent()),
            _context(),
            metric_names=("http_requests_errors_total",),
        )
        assert any(
            g.code == "TRACE_NOT_FOUND" and "tr-02" in g.detail and len(g.related_refs) == 1
            for g in bundle_empty.missing
        )

        # 5. Incomplete trace search (SOURCE_UNAVAILABLE) -> no false TRACE_NOT_FOUND
        traces_incomplete = FakeTraceQuery(
            search_by_service={
                "payments-api": Result.from_gap(
                    Gap(
                        code="SOURCE_UNAVAILABLE",
                        source="fixture:traces_port",
                        retryable=True,
                        detail="Trace search down",
                    )
                )
            }
        )
        bundle_incomplete = correlate(
            _anomaly(window=win),
            Queries(metrics=FakeMetricsQuery(), logs=FakeLogQuery(), traces=traces_incomplete, changes=FakeChangeEvent()),
            _context(),
        )
        assert any(g.code == "SOURCE_UNAVAILABLE" for g in bundle_incomplete.missing)
        assert not any(g.code == "TRACE_NOT_FOUND" for g in bundle_incomplete.missing)

    def test_c2_pass2_trace_fetch_budget_exact_and_partial_boundaries(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        def _make_graph(tid: str, svc: str = "payments-api") -> Result[TraceGraph]:
            return Result.ok(
                TraceGraph(
                    trace_id=tid,
                    spans=(
                        SpanRecord(
                            trace_id=tid,
                            span_id=f"sp-{tid}",
                            kind="SERVER",
                            service=svc,
                            start_time="2026-12-03T02:01:00+06:00",
                            duration_ms=10.0,
                        ),
                    ),
                )
            )

        # Pass 1 discovers peer ledger-service via metric + 2 traces (tr-p1-1, tr-p1-2)
        # Pass 2 (ledger-service) discovers 3 additional traces (tr-p2-1, tr-p2-2, tr-p2-3)
        win = _window()
        metrics = FakeMetricsQuery(
            range_responses={
                "istio_requests_total": Result.ok(
                    SeriesSet(
                        series=(
                            MetricSeries(
                                name="istio_requests_total",
                                series_type="counter",
                                labels={"destination_service": "ledger-service"},
                                points=(MetricPoint(timestamp=win.end, value=10.0),),
                                source_grain_s=300,
                                coverage=1.0,
                            ),
                        ),
                        window=win,
                        quality=DataQuality.MEASURED,
                    )
                )
            }
        )
        graphs = {
            "tr-p1-1": _make_graph("tr-p1-1"),
            "tr-p1-2": _make_graph("tr-p1-2"),
            "tr-p2-1": _make_graph("tr-p2-1", "ledger-service"),
            "tr-p2-2": _make_graph("tr-p2-2", "ledger-service"),
            "tr-p2-3": _make_graph("tr-p2-3", "ledger-service"),
        }

        # Exact boundary: max_trace_fetches=2 -> 2 Pass 1 fetches, 0 Pass 2 fetches, 3 skipped
        traces_exact = FakeTraceQuery(
            search_by_service={
                "payments-api": Result.ok((TraceRef(trace_id="tr-p1-1"), TraceRef(trace_id="tr-p1-2"))),
                "ledger-service": Result.ok(
                    (TraceRef(trace_id="tr-p2-1"), TraceRef(trace_id="tr-p2-2"), TraceRef(trace_id="tr-p2-3"))
                ),
            },
            graphs=graphs,
        )
        bundle_exact = correlate(
            _anomaly(window=win),
            Queries(metrics=metrics, logs=FakeLogQuery(), traces=traces_exact, changes=FakeChangeEvent()),
            _context(),
            metric_names=("istio_requests_total",),
            max_trace_fetches=2,
        )
        assert len(traces_exact.get_calls) == 2
        limit_gaps = [g for g in bundle_exact.missing if g.code == "TRACE_FETCH_LIMIT_REACHED"]
        assert len(limit_gaps) == 1
        assert limit_gaps[0].query_ref is not None
        assert limit_gaps[0].query_ref.parameters["skipped_trace_ids"] == ["tr-p2-1", "tr-p2-2", "tr-p2-3"]
        assert not any(g.code == "TRACE_NOT_FOUND" for g in bundle_exact.missing)

        # Partial remaining budget: max_trace_fetches=4 -> 2 Pass 1 + 2 Pass 2 fetches, 1 skipped
        traces_partial = FakeTraceQuery(
            search_by_service={
                "payments-api": Result.ok((TraceRef(trace_id="tr-p1-1"), TraceRef(trace_id="tr-p1-2"))),
                "ledger-service": Result.ok(
                    (TraceRef(trace_id="tr-p2-1"), TraceRef(trace_id="tr-p2-2"), TraceRef(trace_id="tr-p2-3"))
                ),
            },
            graphs=graphs,
        )
        bundle_partial = correlate(
            _anomaly(window=win),
            Queries(metrics=metrics, logs=FakeLogQuery(), traces=traces_partial, changes=FakeChangeEvent()),
            _context(),
            metric_names=("istio_requests_total",),
            max_trace_fetches=4,
        )
        assert [c.trace_id for c in traces_partial.get_calls] == ["tr-p1-1", "tr-p1-2", "tr-p2-1", "tr-p2-2"]
        limit_gaps_partial = [g for g in bundle_partial.missing if g.code == "TRACE_FETCH_LIMIT_REACHED"]
        assert len(limit_gaps_partial) == 1
        assert limit_gaps_partial[0].query_ref is not None
        assert limit_gaps_partial[0].query_ref.parameters["skipped_trace_ids"] == ["tr-p2-3"]

    def test_c3_half_open_time_window_enforcement_logs_spans_and_changes(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        # Window: [02:00:00+06:00, 02:05:00+06:00); change lookback 600s -> [01:55:00+06:00, 02:05:00+06:00)
        win = _window("2026-12-03T02:00:00+06:00", "2026-12-03T02:05:00+06:00")
        logs = FakeLogQuery(
            pages_by_service={
                "payments-api": {
                    None: Result.ok(
                        Page(
                            items=(
                                LogRecord(
                                    id="l-before",
                                    run_id="run-a-1",
                                    source_ref="loki:before",
                                    observed_at="2026-12-03T01:59:59+06:00",
                                    severity="error",
                                    body="before start",
                                    trace_id="tr-excluded",
                                    attributes={"service": "payments-api"},
                                ),
                                LogRecord(
                                    id="l-start",
                                    run_id="run-a-1",
                                    source_ref="loki:start",
                                    observed_at="2026-12-03T02:00:00+06:00",
                                    severity="error",
                                    body="at start",
                                    attributes={"service": "payments-api"},
                                ),
                                LogRecord(
                                    id="l-just-before-end",
                                    run_id="run-a-1",
                                    source_ref="loki:before-end",
                                    observed_at="2026-12-03T02:04:59+06:00",
                                    severity="error",
                                    body="just before end",
                                    attributes={"service": "payments-api"},
                                ),
                                LogRecord(
                                    id="l-end",
                                    run_id="run-a-1",
                                    source_ref="loki:end",
                                    observed_at="2026-12-03T02:05:00+06:00",
                                    severity="error",
                                    body="at end",
                                    trace_id="tr-excluded-end",
                                    attributes={"service": "payments-api"},
                                ),
                                LogRecord(
                                    id="l-invalid",
                                    run_id="run-a-1",
                                    source_ref="loki:invalid",
                                    observed_at="2026-12-03T02:01:00",
                                    severity="error",
                                    body="naive ts",
                                    attributes={"service": "payments-api"},
                                ),
                            ),
                            next_cursor=None,
                        )
                    )
                }
            }
        )
        traces = FakeTraceQuery(
            search_by_service={"payments-api": Result.ok((TraceRef(trace_id="tr-win"),))},
            graphs={
                "tr-win": Result.ok(
                    TraceGraph(
                        trace_id="tr-win",
                        spans=(
                            SpanRecord(
                                trace_id="tr-win",
                                span_id="sp-before",
                                kind="SERVER",
                                service="payments-api",
                                start_time="2026-12-03T01:59:59+06:00",
                                duration_ms=10.0,
                            ),
                            SpanRecord(
                                trace_id="tr-win",
                                span_id="sp-start",
                                kind="SERVER",
                                service="payments-api",
                                start_time="2026-12-03T02:00:00+06:00",
                                duration_ms=10.0,
                            ),
                            SpanRecord(
                                trace_id="tr-win",
                                span_id="sp-before-end",
                                kind="SERVER",
                                service="payments-api",
                                start_time="2026-12-03T02:04:59+06:00",
                                duration_ms=10.0,
                            ),
                            SpanRecord(
                                trace_id="tr-win",
                                span_id="sp-end",
                                kind="SERVER",
                                service="payments-api",
                                start_time="2026-12-03T02:05:00+06:00",
                                duration_ms=10.0,
                            ),
                            SpanRecord(
                                trace_id="tr-win",
                                span_id="sp-synth",
                                kind="SERVER",
                                service="payments-api",
                                start_time="2026-12-03T02:05:00+06:00",
                                duration_ms=0.0,
                            ),
                        ),
                    )
                )
            },
        )
        metrics = FakeMetricsQuery(
            range_responses={
                "http_requests_total": Result.ok(
                    SeriesSet(
                        series=(
                            MetricSeries(
                                name="http_requests_total",
                                series_type="counter",
                                labels={"destination_service": "ledger-service"},
                                points=(MetricPoint(timestamp=win.end, value=100.0),),
                                source_grain_s=300,
                                coverage=1.0,
                            ),
                        ),
                        window=win,
                        quality=DataQuality.MEASURED,
                    )
                )
            }
        )
        changes = FakeChangeEvent(
            response=Result.ok(
                ChangePageWithSourceReceipts(
                    items=(
                        ChangeRecord(
                            id="chg-before",
                            run_id="run-a-1",
                            source=ChangeSource.GIT,
                            effect_kind=ChangeEffectKind.MUTATION,
                            operation="commit",
                            target="DestinationRule/ledger-service",
                            source_ref="CHG-BEFORE",
                            field_path="maxConnections",
                            previous_value="100",
                            current_value="10",
                            synced_at="2026-12-03T01:54:59+06:00",
                        ),
                        ChangeRecord(
                            id="chg-start",
                            run_id="run-a-1",
                            source=ChangeSource.GIT,
                            effect_kind=ChangeEffectKind.MUTATION,
                            operation="commit",
                            target="DestinationRule/ledger-service",
                            source_ref="CHG-START",
                            field_path="maxConnections",
                            previous_value="100",
                            current_value="20",
                            synced_at="2026-12-03T01:55:00+06:00",
                        ),
                        ChangeRecord(
                            id="chg-before-end",
                            run_id="run-a-1",
                            source=ChangeSource.GIT,
                            effect_kind=ChangeEffectKind.MUTATION,
                            operation="commit",
                            target="DestinationRule/ledger-service",
                            source_ref="CHG-BEFORE-END",
                            field_path="maxConnections",
                            previous_value="100",
                            current_value="30",
                            synced_at="2026-12-03T02:04:59+06:00",
                        ),
                        ChangeRecord(
                            id="chg-end",
                            run_id="run-a-1",
                            source=ChangeSource.GIT,
                            effect_kind=ChangeEffectKind.MUTATION,
                            operation="commit",
                            target="DestinationRule/ledger-service",
                            source_ref="CHG-END",
                            field_path="maxConnections",
                            previous_value="100",
                            current_value="40",
                            synced_at="2026-12-03T02:05:00+06:00",
                        ),
                    ),
                    receipts=tuple(SourceReceipt(source=s, ok=True, count=0) for s in ChangeSource),
                )
            )
        )
        bundle = correlate(
            _anomaly(window=win),
            Queries(metrics=metrics, logs=logs, traces=traces, changes=changes),
            _context(),
            metric_names=("http_requests_total",),
            change_lookback_s=600,
        )
        log_refs = {r.source_ref for r in bundle.evidence if r.kind == EvidenceKind.LOG}
        assert log_refs == {"loki:start", "loki:before-end", "loki:invalid"}
        assert all(c.trace_id == "tr-win" for c in traces.get_calls)
        assert any(g.code == "INVALID_TIMESTAMP" for g in bundle.missing)

        span_refs = {r.source_ref for r in bundle.evidence if r.kind == EvidenceKind.SPAN}
        assert span_refs == {
            "derived:span:tr-win/sp-start",
            "derived:span:tr-win/sp-before-end",
            "derived:span:tr-win/sp-synth",
        }
        assert any(g.code == "SPAN_TIMING_UNMEASURED" for g in bundle.missing)

        chg_refs = {r.source_ref for r in bundle.evidence if r.kind == EvidenceKind.CHANGE}
        assert chg_refs == {"CHG-START", "CHG-BEFORE-END"}
        joined_ids = {j.left_id for j in bundle.joins if j.method == JoinMethod.TEMPORAL_SEMANTIC}
        assert joined_ids == {
            r.id for r in bundle.evidence if r.kind == EvidenceKind.CHANGE and r.source_ref in {"CHG-START", "CHG-BEFORE-END"}
        }

    def test_c4_scope_isolation_cluster_propagation_and_exemplar_screening(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        anom_no_cluster = _anomaly(
            scope=Scope(environment="prod", service="payments-api", cluster=None),
            window=win,
        )
        ctx_with_cluster = _context(
            scope=Scope(environment="prod", service="payments-api", cluster="prod-ap-south-1")
        )
        series = MetricSeries(
            name="http_requests_errors_total",
            series_type="counter",
            labels={
                "service": "payments-api",
                "environment": "prod",
                "k8s_cluster": "prod-ap-south-1",
            },
            points=(MetricPoint(timestamp=win.end, value=5.0),),
            source_grain_s=300,
            coverage=1.0,
        )
        metrics = FakeMetricsQuery(
            range_responses={
                "http_requests_errors_total": Result.ok(
                    SeriesSet(series=(series,), window=win, quality=DataQuality.MEASURED)
                )
            },
            exemplar_responses={
                "http_requests_errors_total": Result.ok(
                    ExemplarSet(
                        exemplars=(
                            Exemplar(
                                timestamp="2026-12-03T02:01:00+06:00",
                                value=1.0,
                                trace_id="tr-bad-env",
                                labels={"service": "payments-api", "environment": "staging"},
                            ),
                            Exemplar(
                                timestamp="2026-12-03T02:01:30+06:00",
                                value=1.0,
                                trace_id="tr-bad-cluster",
                                labels={"service": "payments-api", "k8s_cluster": "other-cluster"},
                            ),
                            Exemplar(
                                timestamp="2026-12-03T02:02:00+06:00",
                                value=1.0,
                                trace_id="tr-good",
                                labels={
                                    "service": "payments-api",
                                    "environment": "prod",
                                    "k8s_cluster": "prod-ap-south-1",
                                },
                            ),
                        ),
                        window=win,
                    )
                )
            },
        )
        logs = FakeLogQuery()
        traces = FakeTraceQuery(
            graphs={
                "tr-good": Result.ok(
                    TraceGraph(
                        trace_id="tr-good",
                        spans=(
                            SpanRecord(
                                trace_id="tr-good",
                                span_id="sp-good",
                                kind="SERVER",
                                service="payments-api",
                                start_time="2026-12-03T02:02:00+06:00",
                                duration_ms=12.0,
                            ),
                        ),
                    )
                )
            }
        )
        changes = FakeChangeEvent()
        bundle = correlate(
            anom_no_cluster,
            Queries(metrics=metrics, logs=logs, traces=traces, changes=changes),
            ctx_with_cluster,
            metric_names=("http_requests_errors_total",),
        )
        # Effective cluster propagated to Pass 1 queries and changes without mutating anomaly
        assert anom_no_cluster.scope.cluster is None
        assert metrics.range_calls[0].scope.cluster == "prod-ap-south-1"
        assert logs.calls[0][0].scope.cluster == "prod-ap-south-1"
        assert traces.search_calls[0].scope.cluster == "prod-ap-south-1"
        assert changes.calls[0][0].cluster == "prod-ap-south-1"

        # Cross-env and cross-cluster exemplars rejected before traces.get; valid exemplar joined
        fetched_ids = [c.trace_id for c in traces.get_calls]
        assert fetched_ids == ["tr-good"]
        assert len([g for g in bundle.missing if g.code == "SCOPE_MISMATCH"]) == 2
        assert any(
            j.method == JoinMethod.EXACT and j.matched_fields == ("exemplar.trace_id", "trace_id")
            for j in bundle.joins
        )

        # Conflicting explicit clusters
        conflict_bundle = correlate(
            _anomaly(scope=Scope(environment="prod", service="payments-api", cluster="prod-a")),
            Queries(metrics=FakeMetricsQuery(), logs=FakeLogQuery(), traces=FakeTraceQuery(), changes=FakeChangeEvent()),
            _context(scope=Scope(environment="prod", service="payments-api", cluster="prod-b")),
        )
        assert any(g.code == "SCOPE_MISMATCH" for g in conflict_bundle.missing)
        assert conflict_bundle.evidence == ()

    def test_c5_peer_truncation_and_metric_error_semantics(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        # 1. Peer discovery > max_peer_services vs == max_peer_services
        series_3_peers = tuple(
            MetricSeries(
                name="istio_requests_total",
                series_type="counter",
                labels={"destination_service": svc},
                points=(MetricPoint(timestamp=win.end, value=10.0),),
                source_grain_s=300,
                coverage=1.0,
            )
            for svc in ("svc-c", "svc-a", "svc-b")
        )
        logs_trunc = FakeLogQuery()
        bundle_trunc = correlate(
            _anomaly(window=win),
            Queries(
                metrics=FakeMetricsQuery(
                    range_responses={
                        "istio_requests_total": Result.ok(
                            SeriesSet(series=series_3_peers, window=win, quality=DataQuality.MEASURED)
                        )
                    }
                ),
                logs=logs_trunc,
                traces=FakeTraceQuery(),
                changes=FakeChangeEvent(),
            ),
            _context(),
            metric_names=("istio_requests_total",),
            max_peer_services=2,
        )
        peer_log_svcs = [s.scope.service for s, _ in logs_trunc.calls if s.scope.service != "payments-api"]
        assert peer_log_svcs == ["svc-a", "svc-b"]
        assert any(g.code == "PEER_DISCOVERY_TRUNCATED" and "svc-c" in g.detail for g in bundle_trunc.missing)

        bundle_exact_peers = correlate(
            _anomaly(window=win),
            Queries(
                metrics=FakeMetricsQuery(
                    range_responses={
                        "istio_requests_total": Result.ok(
                            SeriesSet(series=series_3_peers, window=win, quality=DataQuality.MEASURED)
                        )
                    }
                ),
                logs=FakeLogQuery(),
                traces=FakeTraceQuery(),
                changes=FakeChangeEvent(),
            ),
            _context(),
            metric_names=("istio_requests_total",),
            max_peer_services=3,
        )
        assert not any(g.code == "PEER_DISCOVERY_TRUNCATED" for g in bundle_exact_peers.missing)

        # 2. All metric queries fail with BACKEND_TIMEOUT -> NO METRIC_NOT_FOUND
        timeout_res: Result[SeriesSet] = Result.from_gap(
            Gap(code="BACKEND_TIMEOUT", source="fixture:metrics_port", retryable=True, detail="timeout")
        )
        bundle_timeout = correlate(
            _anomaly(window=win),
            Queries(
                metrics=FakeMetricsQuery(default_range=timeout_res),
                logs=FakeLogQuery(),
                traces=FakeTraceQuery(),
                changes=FakeChangeEvent(),
            ),
            _context(),
        )
        assert any(g.code == "BACKEND_TIMEOUT" for g in bundle_timeout.missing)
        assert not any(g.code == "METRIC_NOT_FOUND" for g in bundle_timeout.missing)

        # 3. All metric queries succeed but empty -> METRIC_NOT_FOUND emitted
        empty_res: Result[SeriesSet] = Result.ok(
            SeriesSet(series=(), window=win, quality=DataQuality.MEASURED)
        )
        bundle_empty = correlate(
            _anomaly(window=win),
            Queries(
                metrics=FakeMetricsQuery(default_range=empty_res),
                logs=FakeLogQuery(),
                traces=FakeTraceQuery(),
                changes=FakeChangeEvent(),
            ),
            _context(),
        )
        assert any(g.code == "METRIC_NOT_FOUND" for g in bundle_empty.missing)

        # 4. Mixed successful and failed metric queries -> partial series retained, errors preserved
        bundle_mixed = correlate(
            _anomaly(window=win),
            Queries(
                metrics=FakeMetricsQuery(
                    range_responses={
                        "http_requests_total": Result.ok(
                            SeriesSet(
                                series=(series_3_peers[0],),
                                window=win,
                                quality=DataQuality.MEASURED,
                            )
                        ),
                        "up": timeout_res,
                    },
                    default_range=empty_res,
                ),
                logs=FakeLogQuery(),
                traces=FakeTraceQuery(),
                changes=FakeChangeEvent(),
            ),
            _context(),
        )
        assert any(r.kind == EvidenceKind.METRIC for r in bundle_mixed.evidence)
        assert any(g.code == "BACKEND_TIMEOUT" for g in bundle_mixed.missing)
        assert not any(g.code == "METRIC_NOT_FOUND" for g in bundle_mixed.missing)


class TestHardeningAndGraphIntegration:
    def test_dependency_graph_populated_and_deterministic(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        queries = Queries(
            metrics=FakeMetricsQuery(
                default_range=Result.ok(
                    SeriesSet(
                        series=(
                            MetricSeries(
                                name="up",
                                labels={"service": "payments-api", "env": "prod"},
                                points=(MetricPoint(timestamp="2026-12-02T20:02:00Z", value=1.0),),
                                series_type="gauge",
                                source_grain_s=60,
                            ),
                        ),
                        window=win,
                        quality=DataQuality.MEASURED,
                    )
                )
            ),
            logs=FakeLogQuery(
                pages_by_service={
                    "payments-api": {
                        None: Result.ok(
                            Page(
                                items=(
                                    LogRecord(
                                        id="log-graph-1",
                                        run_id="run-a-1",
                                        source_ref="fixture:log:1",
                                        observed_at="2026-12-02T20:02:00Z",
                                        severity="ERROR",
                                        body="upstream reset",
                                        attributes={"service": "payments-api", "env": "prod"},
                                        trace_id="tr-graph-1",
                                    ),
                                ),
                                next_cursor=None,
                            )
                        )
                    }
                }
            ),
            traces=FakeTraceQuery(
                graphs={
                    "tr-graph-1": Result.ok(
                        TraceGraph(
                            trace_id="tr-graph-1",
                            spans=(
                                SpanRecord(
                                    trace_id="tr-graph-1",
                                    span_id="sp-1",
                                    parent_span_id=None,
                                    kind="SERVER",
                                    service="payments-api",
                                    start_time="2026-12-02T20:02:00Z",
                                    duration_ms=12.0,
                                    status_code="ERROR",
                                    attributes={"env": "prod", "http.route": "/v1/pay"},
                                ),
                                SpanRecord(
                                    trace_id="tr-graph-1",
                                    span_id="sp-2",
                                    parent_span_id="sp-1",
                                    kind="CLIENT",
                                    service="payments-api",
                                    start_time="2026-12-02T20:02:01Z",
                                    duration_ms=5.0,
                                    status_code="OK",
                                    attributes={"env": "prod", "peer.service": "ledger-service"},
                                ),
                            ),
                        )
                    )
                }
            ),
            changes=FakeChangeEvent(),
        )
        b1 = correlate(_anomaly(window=win), queries, _context())
        b2 = correlate(_anomaly(window=win), queries, _context())
        assert b1 == b2
        assert validate_evidence_bundle(b1) == []
        assert len(b1.graph.nodes) >= 3
        assert len(b1.graph.edges) >= 2

        # Validation-failure early return still yields empty DependencyGraph
        bad_ctx = _context(run_id="other-run")
        b_err = correlate(_anomaly(window=win), queries, bad_ctx)
        assert b_err.graph == DependencyGraph()

    def test_nb4_confirmed_empty_exemplar_trace_not_found_preserved_when_search_incomplete(
        self,
    ) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        metric_name = "http_requests_total"
        series = MetricSeries(
            name=metric_name,
            labels={"service": "payments-api", "env": "prod"},
            points=(MetricPoint(timestamp="2026-12-02T20:02:00Z", value=5.0),),
            series_type="counter",
            source_grain_s=60,
        )
        queries = Queries(
            metrics=FakeMetricsQuery(
                range_responses={
                    metric_name: Result.ok(
                        SeriesSet(series=(series,), window=win, quality=DataQuality.MEASURED)
                    )
                },
                exemplar_responses={
                    metric_name: Result.ok(
                        ExemplarSet(
                            exemplars=(
                                Exemplar(
                                    timestamp="2026-12-02T20:02:00Z",
                                    value=5.0,
                                    trace_id="tr-empty-ex",
                                    labels={"service": "payments-api", "env": "prod"},
                                ),
                            ),
                            window=win,
                        )
                    )
                },
            ),
            logs=FakeLogQuery(),
            traces=FakeTraceQuery(
                default_search=Result.from_gap(
                    Gap(
                        code="TRACE_SEARCH_UNAVAILABLE",
                        source="fixture:traces_port",
                        retryable=True,
                        detail="search backend down",
                    )
                ),
                graphs={
                    "tr-empty-ex": Result.ok(
                        TraceGraph(trace_id="tr-empty-ex", spans=())
                    )
                },
            ),
            changes=FakeChangeEvent(),
        )
        bundle = correlate(
            _anomaly(window=win),
            queries,
            _context(),
            metric_names=(metric_name,),
        )
        assert validate_evidence_bundle(bundle) == []
        metric_ref = next(r for r in bundle.evidence if r.kind == EvidenceKind.METRIC)
        ex_not_found = [
            g
            for g in bundle.missing
            if g.code == "TRACE_NOT_FOUND" and metric_ref.id in g.related_refs
        ]
        assert len(ex_not_found) == 1
        assert "tr-empty-ex" in ex_not_found[0].detail

    def test_nb7_quality_downgrade_does_not_upgrade_unavailable_or_projected(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        queries = Queries(
            metrics=FakeMetricsQuery(
                range_responses={
                    "m_unavail": Result.ok(
                        SeriesSet(
                            series=(
                                MetricSeries(
                                    name="m_unavail",
                                    labels={"service": "payments-api", "env": "prod"},
                                    points=(MetricPoint(timestamp="2026-04-03T10:05:00Z", value=None),),
                                    series_type="gauge",
                                    source_grain_s=60,
                                    coverage=0.5,
                                ),
                            ),
                            window=win,
                            quality=DataQuality.UNAVAILABLE,
                        )
                    ),
                    "m_proj": Result.ok(
                        SeriesSet(
                            series=(
                                MetricSeries(
                                    name="m_proj",
                                    labels={"service": "payments-api", "env": "prod"},
                                    points=(MetricPoint(timestamp="2026-04-03T10:05:00Z", value=1.0),),
                                    series_type="gauge",
                                    source_grain_s=60,
                                    coverage=0.5,
                                ),
                            ),
                            window=win,
                            quality=DataQuality.PROJECTED,
                        )
                    ),
                    "m_meas": Result.ok(
                        SeriesSet(
                            series=(
                                MetricSeries(
                                    name="m_meas",
                                    labels={"service": "payments-api", "env": "prod"},
                                    points=(MetricPoint(timestamp="2026-04-03T10:05:00Z", value=None),),
                                    series_type="gauge",
                                    source_grain_s=60,
                                ),
                            ),
                            window=win,
                            quality=DataQuality.MEASURED,
                        )
                    ),
                }
            ),
            logs=FakeLogQuery(),
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        bundle = correlate(
            _anomaly(window=win),
            queries,
            _context(),
            metric_names=("m_unavail", "m_proj", "m_meas"),
        )
        by_sel = {r.query_ref.selector: r for r in bundle.evidence if r.query_ref is not None}
        assert by_sel["m_unavail"].quality == DataQuality.UNAVAILABLE
        assert by_sel["m_proj"].quality == DataQuality.PROJECTED
        assert by_sel["m_meas"].quality == DataQuality.PARTIAL

    def test_nb12_metric_contradictions_respect_utc_offsets_grain_and_none_gaps(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()

        def _run_two_series(s1: MetricSeries, s2: MetricSeries, s3: MetricSeries | None = None):
            series_tuple = (s1, s2) if s3 is None else (s1, s2, s3)
            queries = Queries(
                metrics=FakeMetricsQuery(
                    range_responses={
                        s1.name: Result.ok(
                            SeriesSet(
                                series=series_tuple,
                                window=win,
                                quality=DataQuality.MEASURED,
                            )
                        )
                    }
                ),
                logs=FakeLogQuery(),
                traces=FakeTraceQuery(),
                changes=FakeChangeEvent(),
            )
            return correlate(
                _anomaly(window=win),
                queries,
                _context(),
                metric_names=(s1.name,),
            )

        # 1. Equal values at same instant in Z vs +06:00 -> NO contradiction
        b_tz = _run_two_series(
            MetricSeries(
                name="req_rate",
                labels={"service": "payments-api", "env": "prod"},
                points=(MetricPoint(timestamp="2026-04-03T10:05:00Z", value=10.0),),
                series_type="gauge",
                source_grain_s=60,
            ),
            MetricSeries(
                name="req_rate",
                labels={"service": "payments-api", "env": "prod"},
                points=(MetricPoint(timestamp="2026-04-03T16:05:00+06:00", value=10.0),),
                series_type="gauge",
                source_grain_s=60,
            ),
        )
        assert b_tz.contradictions == ()

        # 2. Different source_grain_s (60 vs 300 and None vs 60) -> NO contradiction, no sort TypeError
        b_grain = _run_two_series(
            MetricSeries(
                name="req_rate",
                labels={"service": "payments-api", "env": "prod"},
                points=(MetricPoint(timestamp="2026-04-03T10:05:00Z", value=10.0),),
                series_type="gauge",
                source_grain_s=60,
            ),
            MetricSeries(
                name="req_rate",
                labels={"service": "payments-api", "env": "prod"},
                points=(MetricPoint(timestamp="2026-04-03T10:05:00Z", value=12.0),),
                series_type="gauge",
                source_grain_s=300,
            ),
            MetricSeries(
                name="req_rate",
                labels={"service": "payments-api", "env": "prod"},
                points=(MetricPoint(timestamp="2026-04-03T10:05:00Z", value=15.0),),
                series_type="gauge",
                source_grain_s=None,
            ),
        )
        assert b_grain.contradictions == ()

        # 3. Partial-None gaps vs populated point -> NO contradiction
        b_partial = _run_two_series(
            MetricSeries(
                name="req_rate",
                labels={"service": "payments-api", "env": "prod"},
                points=(
                    MetricPoint(timestamp="2026-04-03T10:05:00Z", value=10.0),
                    MetricPoint(timestamp="2026-04-03T10:06:00Z", value=None),
                ),
                series_type="gauge",
                source_grain_s=60,
            ),
            MetricSeries(
                name="req_rate",
                labels={"service": "payments-api", "env": "prod"},
                points=(
                    MetricPoint(timestamp="2026-04-03T10:05:00Z", value=10.0),
                    MetricPoint(timestamp="2026-04-03T10:06:00Z", value=20.0),
                ),
                series_type="gauge",
                source_grain_s=60,
            ),
        )
        assert b_partial.contradictions == ()

        # 4. True conflict at same normalized timestamp + all-None third series -> cites only conflicting pair
        b_conflict = _run_two_series(
            MetricSeries(
                name="req_rate",
                labels={"service": "payments-api", "env": "prod"},
                points=(MetricPoint(timestamp="2026-04-03T10:05:00Z", value=10.0),),
                series_type="gauge",
                source_grain_s=60,
            ),
            MetricSeries(
                name="req_rate",
                labels={"service": "payments-api", "env": "prod"},
                points=(MetricPoint(timestamp="2026-04-03T16:05:00+06:00", value=99.0),),
                series_type="gauge",
                source_grain_s=60,
            ),
            MetricSeries(
                name="req_rate",
                labels={"service": "payments-api", "env": "prod"},
                points=(MetricPoint(timestamp="2026-04-03T10:05:00Z", value=None),),
                series_type="gauge",
                source_grain_s=60,
            ),
        )
        assert len(b_conflict.contradictions) == 1
        assert len(b_conflict.contradictions[0].evidence_refs) == 2
        all_none_ref = next(
            r.id for r in b_conflict.evidence if r.quality == DataQuality.PARTIAL
        )
        assert all_none_ref not in b_conflict.contradictions[0].evidence_refs

    def test_nb13_gap_dedup_preserves_distinct_query_refs(self) -> None:
        from backend.intelligence.evidence.correlator import correlate

        win = _window()
        identical_gap = Gap(
            code="BACKEND_TIMEOUT",
            source="fixture:metrics_port",
            retryable=True,
            detail="timeout",
        )
        queries = Queries(
            metrics=FakeMetricsQuery(
                range_responses={
                    "metric_a": Result.from_gap(identical_gap),
                    "metric_b": Result.from_gap(identical_gap),
                }
            ),
            logs=FakeLogQuery(),
            traces=FakeTraceQuery(),
            changes=FakeChangeEvent(),
        )
        b1 = correlate(
            _anomaly(window=win),
            queries,
            _context(),
            metric_names=("metric_a", "metric_b"),
        )
        b2 = correlate(
            _anomaly(window=win),
            queries,
            _context(),
            metric_names=("metric_b", "metric_a"),
        )
        timeout_gaps_1 = [g for g in b1.missing if g.code == "BACKEND_TIMEOUT"]
        timeout_gaps_2 = [g for g in b2.missing if g.code == "BACKEND_TIMEOUT"]
        assert len(timeout_gaps_1) == 2
        assert {g.query_ref.selector for g in timeout_gaps_1 if g.query_ref is not None} == {
            "metric_a",
            "metric_b",
        }
        assert timeout_gaps_1 == timeout_gaps_2
