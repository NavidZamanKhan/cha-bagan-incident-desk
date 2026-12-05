"""Deterministic Evidence Correlation Engine (Increment 2 — Step 3).

Implements `correlate(anomaly, queries, context) -> EvidenceBundle` conforming
to `backend.contracts.pipeline.CorrelateFn` using only pure Python stdlib,
`backend.contracts`, `backend.intelligence.evidence.target_normalizer`, and
`backend.intelligence.evidence.dependency_graph`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Any

from backend.contracts.common import Gap, RunContext, Scope, TimeWindow
from backend.contracts.enums import (
    ChangeEffectKind,
    ChangeSource,
    DataQuality,
    EvidenceKind,
    JoinMethod,
)
from backend.contracts.models import (
    Anomaly,
    ChangeRecord,
    Contradiction,
    DependencyGraph,
    EvidenceBundle,
    EvidenceGap,
    EvidenceJoin,
    EvidenceRef,
    Exemplar,
    FilterSpec,
    LogRecord,
    MetricSeries,
    QueryRef,
    QuerySpec,
    SpanRecord,
    TraceRef,
    TraceSpec,
)
from backend.contracts.ports import Queries
from backend.contracts.validation import (
    canonical_payload_digest,
    is_causal_change_candidate,
)
from backend.intelligence.evidence.dependency_graph import build_dependency_graph
from backend.intelligence.evidence.target_normalizer import (
    build_change_window,
    normalize_target,
    normalize_timestamp,
)


def _gap_query_ref_key(qref: QueryRef | None) -> tuple[str, str, str, str]:
    """Return a canonical, deterministic identity key for an EvidenceGap.query_ref."""
    if qref is None:
        return ("", "", "", "")
    return (
        qref.backend,
        qref.template,
        qref.selector or "",
        canonical_payload_digest(
            {
                "parameters": dict(qref.parameters),
                "original_window": (
                    qref.original_window.start,
                    qref.original_window.end,
                ),
                "mapped_window": (
                    (qref.mapped_window.start, qref.mapped_window.end)
                    if qref.mapped_window is not None
                    else None
                ),
                "result_fingerprint": qref.result_fingerprint,
            }
        ),
    )

DEFAULT_CORRECTED_METRIC_NAMES: tuple[str, ...] = (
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

ALL_CHANGE_SOURCES: tuple[ChangeSource, ...] = tuple(ChangeSource)
_UNAPPLIED_RECONCILIATION_OPS = frozenset(
    {"sync-skipped", "skipped", "failed", "error", "aborted"}
)
_NON_CAUSAL_MANDATORY_PHRASE = "Temporal-semantic association only; not proven causation."


@dataclass(frozen=True, slots=True)
class _CollectedMetric:
    ev_ref: EvidenceRef
    series: MetricSeries
    clean_labels: dict[str, str]
    window_start: datetime | None
    window_end: datetime | None


@dataclass(frozen=True, slots=True)
class _CollectedLog:
    ev_ref: EvidenceRef
    record: LogRecord
    observed_dt: datetime | None


@dataclass(frozen=True, slots=True)
class _CollectedSpan:
    ev_ref: EvidenceRef
    span: SpanRecord
    observed_dt: datetime | None
    is_synthetic_timing: bool


@dataclass(frozen=True, slots=True)
class _CollectedChange:
    ev_ref: EvidenceRef
    record: ChangeRecord
    effective_dt: datetime | None
    timestamp_stage: str | None
    is_proven_mutation: bool
    is_reconciliation: bool


@dataclass(frozen=True, slots=True)
class _CollectedExemplar:
    metric_name: str
    exemplar: Exemplar
    query_ref: QueryRef


@dataclass(frozen=True, slots=True)
class _MetricScopeOutcome:
    backend_unavailable: bool
    any_series: bool
    any_query_error: bool
    any_successful_empty: bool


@dataclass(frozen=True, slots=True)
class _TraceFetchOutcome:
    spans: list[_CollectedSpan]
    attempted_trace_ids: set[str]
    fetched_trace_ids: set[str]
    empty_trace_ids: set[str]
    failed_trace_ids: set[str]
    scope_rejected_trace_ids: set[str]
    window_excluded_trace_ids: set[str]
    skipped_trace_ids: set[str]


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _short_digest(payload: dict[str, Any]) -> str:
    return canonical_payload_digest(payload)


def _normalize_scope_dict(scope: Scope) -> dict[str, Any]:
    return {k: v for k, v in asdict(scope).items() if v is not None}


def _validate_metric_names(metric_names: Sequence[str] | None) -> tuple[tuple[str, ...], bool]:
    if metric_names is None:
        return DEFAULT_CORRECTED_METRIC_NAMES, False
    if isinstance(metric_names, (str, bytes)) or not isinstance(metric_names, Sequence):
        raise TypeError("metric_names must be a sequence of non-empty strings or None")
    deduped: list[str] = []
    seen: set[str] = set()
    for item in metric_names:
        if not isinstance(item, str) or not item.strip() or item.strip() == "*":
            raise ValueError(
                f"metric_names entries must be concrete non-empty metric names, got {item!r}"
            )
        cleaned = item.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            deduped.append(cleaned)
    return tuple(deduped), True


def _validate_inputs(
    anomaly: Anomaly,
    queries: Queries,
    context: RunContext,
    change_lookback_s: int,
    max_log_pages: int,
    max_trace_fetches: int,
    max_peer_services: int,
) -> None:
    if not isinstance(anomaly, Anomaly):
        raise TypeError(f"anomaly must be Anomaly, got {type(anomaly).__name__}")
    if not isinstance(queries, Queries):
        raise TypeError(f"queries must be Queries, got {type(queries).__name__}")
    if not isinstance(context, RunContext):
        raise TypeError(f"context must be RunContext, got {type(context).__name__}")
    if isinstance(change_lookback_s, bool) or not isinstance(change_lookback_s, int) or change_lookback_s < 0:
        raise ValueError("change_lookback_s must be a non-negative integer")
    if isinstance(max_log_pages, bool) or not isinstance(max_log_pages, int) or max_log_pages < 1:
        raise ValueError("max_log_pages must be an integer >= 1")
    if isinstance(max_trace_fetches, bool) or not isinstance(max_trace_fetches, int) or max_trace_fetches < 0:
        raise ValueError("max_trace_fetches must be a non-negative integer")
    if isinstance(max_peer_services, bool) or not isinstance(max_peer_services, int) or max_peer_services < 0:
        raise ValueError("max_peer_services must be a non-negative integer")


def _check_isolation_and_window(
    anomaly: Anomaly,
    context: RunContext,
) -> tuple[EvidenceGap | None, datetime | None, datetime | None, datetime | None]:
    if anomaly.run_id != context.run_id:
        return (
            EvidenceGap(
                code="SCOPE_MISMATCH",
                source="correlator",
                detail=(
                    f"Anomaly run_id {anomaly.run_id!r} does not match "
                    f"RunContext run_id {context.run_id!r}."
                ),
                retryable=False,
            ),
            None,
            None,
            None,
        )

    anom_env = _clean_str(anomaly.scope.environment)
    ctx_env = _clean_str(context.scope.environment)
    if anom_env is None or ctx_env is None or anom_env != ctx_env:
        return (
            EvidenceGap(
                code="SCOPE_MISMATCH",
                source="correlator",
                detail=(
                    f"Anomaly environment {anomaly.scope.environment!r} does not match "
                    f"RunContext environment {context.scope.environment!r}."
                ),
                retryable=False,
            ),
            None,
            None,
            None,
        )

    anom_cluster = _clean_str(anomaly.scope.cluster)
    ctx_cluster = _clean_str(context.scope.cluster)
    if anom_cluster is not None and ctx_cluster is not None and anom_cluster != ctx_cluster:
        return (
            EvidenceGap(
                code="SCOPE_MISMATCH",
                source="correlator",
                detail=(
                    f"Anomaly cluster {anomaly.scope.cluster!r} conflicts with "
                    f"RunContext cluster {context.scope.cluster!r}."
                ),
                retryable=False,
            ),
            None,
            None,
            None,
        )

    start_norm = normalize_timestamp(anomaly.window.start)
    end_norm = normalize_timestamp(anomaly.window.end)
    if (
        not start_norm.is_valid
        or start_norm.utc_datetime is None
        or not end_norm.is_valid
        or end_norm.utc_datetime is None
        or start_norm.utc_datetime > end_norm.utc_datetime
    ):
        return (
            EvidenceGap(
                code="INVALID_WINDOW",
                source="correlator",
                detail=(
                    f"Anomaly window [{anomaly.window.start!r}, {anomaly.window.end!r}) "
                    "is invalid or lacks timezone offsets."
                ),
                retryable=False,
            ),
            None,
            None,
            None,
        )

    as_of_norm = normalize_timestamp(context.as_of)
    as_of_dt = as_of_norm.utc_datetime if as_of_norm.is_valid else None
    return None, start_norm.utc_datetime, end_norm.utc_datetime, as_of_dt


def _record_explicit_metadata_mismatch(
    metadata: dict[str, Any],
    context: RunContext,
    expected_env: str,
    expected_cluster: str | None,
    source_name: str,
    gaps: list[EvidenceGap],
    *,
    query_ref: QueryRef | None = None,
) -> bool:
    rec_env = _clean_str(metadata.get("environment"))
    if rec_env is not None and rec_env != expected_env:
        gaps.append(
            EvidenceGap(
                code="SCOPE_MISMATCH",
                source=source_name,
                detail=(
                    f"Excluded {source_name} record with environment {rec_env!r}; "
                    f"expected {expected_env!r}."
                ),
                retryable=False,
                query_ref=query_ref,
            )
        )
        return True
    rec_k8s_cluster = _clean_str(metadata.get("k8s_cluster")) or _clean_str(
        metadata.get("cluster_name")
    )
    if (
        expected_cluster is not None
        and rec_k8s_cluster is not None
        and rec_k8s_cluster != expected_cluster
    ):
        gaps.append(
            EvidenceGap(
                code="SCOPE_MISMATCH",
                source=source_name,
                detail=(
                    f"Excluded {source_name} record with cluster {rec_k8s_cluster!r}; "
                    f"expected {expected_cluster!r}."
                ),
                retryable=False,
                query_ref=query_ref,
            )
        )
        return True
    return False


def _metric_entity_ref(clean_labels: dict[str, str], fallback_service: str | None, series_name: str) -> str:
    for key in (
        "service",
        "destination_service",
        "deployment",
        "workload",
        "source_workload",
        "pod",
        "cluster",
        "rollout",
        "app",
    ):
        val = _clean_str(clean_labels.get(key))
        if val is not None:
            return val
    return _clean_str(fallback_service) or series_name


def _collect_metrics_for_scope(
    scope: Scope,
    anomaly: Anomaly,
    queries: Queries,
    context: RunContext,
    metric_list: tuple[str, ...],
    explicit_metrics: bool,
    seen_series_digests: set[str],
    collected_metrics: list[_CollectedMetric],
    collected_exemplars: list[_CollectedExemplar],
    gaps: list[EvidenceGap],
    expected_env: str,
    expected_cluster: str | None,
    *,
    query_exemplars: bool,
) -> _MetricScopeOutcome:
    """Query metrics.range (and optionally exemplars) for one scope."""
    backend_id = f"{context.adapter_profile}:metrics_port"
    any_series_in_scope = False
    any_query_error = False
    any_successful_empty = False
    exemplars_unavailable = False

    for name in metric_list:
        spec = QuerySpec(metric_name=name, scope=scope, window=anomaly.window)
        qref = QueryRef(
            backend=backend_id,
            template="metrics.range",
            parameters={"metric_name": name, "scope": _normalize_scope_dict(scope)},
            original_window=anomaly.window,
            mapped_window=anomaly.window,
            selector=name,
        )
        res = queries.metrics.range(spec, context)
        if res.is_gap and res.gap is not None:
            gap = res.gap
            if gap.code == "SOURCE_UNAVAILABLE":
                gaps.append(
                    EvidenceGap(
                        code=gap.code,
                        source=gap.source,
                        detail=gap.detail,
                        retryable=gap.retryable,
                        query_ref=qref,
                    )
                )
                return _MetricScopeOutcome(
                    backend_unavailable=True,
                    any_series=any_series_in_scope,
                    any_query_error=True,
                    any_successful_empty=any_successful_empty,
                )
            if gap.code == "METRIC_NOT_FOUND":
                any_successful_empty = True
                if explicit_metrics:
                    gaps.append(
                        EvidenceGap(
                            code=gap.code,
                            source=gap.source,
                            detail=gap.detail,
                            retryable=gap.retryable,
                            query_ref=qref,
                        )
                    )
                continue
            any_query_error = True
            gaps.append(
                EvidenceGap(
                    code=gap.code,
                    source=gap.source,
                    detail=gap.detail,
                    retryable=gap.retryable,
                    query_ref=qref,
                )
            )
            continue

        series_set = res.value
        if series_set is None or not series_set.series:
            any_successful_empty = True
            if explicit_metrics:
                gaps.append(
                    EvidenceGap(
                        code="METRIC_NOT_FOUND",
                        source=backend_id,
                        detail=f"No metric series returned for {name!r}.",
                        retryable=False,
                        query_ref=qref,
                    )
                )
            continue

        any_series_in_scope = True
        win_start_norm = normalize_timestamp(series_set.window.start)
        win_end_norm = normalize_timestamp(series_set.window.end)
        win_start_dt = win_start_norm.utc_datetime if win_start_norm.is_valid else None
        win_end_dt = win_end_norm.utc_datetime if win_end_norm.is_valid else None
        mapped_window = TimeWindow(
            start=win_start_norm.normalized_utc or series_set.window.start,
            end=win_end_norm.normalized_utc or series_set.window.end,
            step_s=series_set.window.step_s,
        )

        matched_for_exemplar = False
        for series in series_set.series:
            raw_source_ref = _clean_str(series.labels.get("source_ref"))
            clean_labels = {
                str(k): str(v) for k, v in series.labels.items() if k != "source_ref"
            }
            if _record_explicit_metadata_mismatch(
                clean_labels, context, expected_env, expected_cluster, "metrics", gaps
            ):
                continue

            payload = {
                "name": series.name,
                "series_type": series.series_type,
                "labels": clean_labels,
                "points": [{"timestamp": p.timestamp, "value": p.value} for p in series.points],
                "source_grain_s": series.source_grain_s,
                "coverage": series.coverage,
            }
            digest = _short_digest(payload)
            if digest in seen_series_digests:
                continue
            seen_series_digests.add(digest)
            matched_for_exemplar = True

            source_ref = raw_source_ref or f"derived:metric:{series.name}:{digest[:12]}"
            ev_id = f"ev-{context.run_id}-metric-{digest[:12]}"
            entity_ref = _metric_entity_ref(clean_labels, scope.service, series.name)

            obs_ts: str | None = None
            has_invalid_ts = False
            if series.points:
                last_ts_norm = normalize_timestamp(series.points[-1].timestamp)
                if last_ts_norm.is_valid:
                    obs_ts = last_ts_norm.normalized_utc
                else:
                    has_invalid_ts = True

            partial_cov = series.coverage is not None and series.coverage < 1.0
            has_null_pt = any(p.value is None for p in series.points)
            empty_pts = len(series.points) == 0
            degraded = partial_cov or has_null_pt or empty_pts or has_invalid_ts
            quality = (
                DataQuality.PARTIAL
                if series_set.quality is DataQuality.MEASURED and degraded
                else series_set.quality
            )

            item_qref = QueryRef(
                backend=backend_id,
                template="metrics.range",
                parameters={"metric_name": name, "scope": _normalize_scope_dict(scope)},
                original_window=anomaly.window,
                mapped_window=mapped_window,
                selector=name,
                result_fingerprint=digest[:12],
            )
            ev_ref = EvidenceRef(
                id=ev_id,
                run_id=context.run_id,
                kind=EvidenceKind.METRIC,
                entity_ref=entity_ref,
                source_ref=source_ref,
                raw_digest=digest,
                adapter=context.adapter_profile,
                quality=quality,
                observed_at=obs_ts,
                window=mapped_window,
                query_ref=item_qref,
            )
            collected_metrics.append(
                _CollectedMetric(
                    ev_ref=ev_ref,
                    series=series,
                    clean_labels=clean_labels,
                    window_start=win_start_dt,
                    window_end=win_end_dt,
                )
            )
            if partial_cov or has_null_pt:
                gaps.append(
                    EvidenceGap(
                        code="METRIC_PARTIAL_COVERAGE",
                        source=backend_id,
                        detail=(
                            f"Metric {series.name!r} has partial coverage "
                            f"(coverage={series.coverage!r}, null_points={has_null_pt})."
                        ),
                        retryable=False,
                        related_refs=(ev_id,),
                        query_ref=item_qref,
                    )
                )

        if query_exemplars and matched_for_exemplar and not exemplars_unavailable:
            ex_qref = QueryRef(
                backend=backend_id,
                template="metrics.exemplars",
                parameters={"metric_name": name, "scope": _normalize_scope_dict(scope)},
                original_window=anomaly.window,
                mapped_window=anomaly.window,
                selector=name,
            )
            ex_res = queries.metrics.exemplars(spec, context)
            if ex_res.is_gap and ex_res.gap is not None:
                ex_gap = ex_res.gap
                gaps.append(
                    EvidenceGap(
                        code=ex_gap.code,
                        source=ex_gap.source,
                        detail=ex_gap.detail,
                        retryable=ex_gap.retryable,
                        query_ref=ex_qref,
                    )
                )
                if ex_gap.code in ("EXEMPLARS_UNAVAILABLE", "SOURCE_UNAVAILABLE"):
                    exemplars_unavailable = True
            elif ex_res.value is not None:
                for ex in ex_res.value.exemplars:
                    if _record_explicit_metadata_mismatch(
                        dict(ex.labels),
                        context,
                        expected_env,
                        expected_cluster,
                        backend_id,
                        gaps,
                        query_ref=ex_qref,
                    ):
                        continue
                    collected_exemplars.append(
                        _CollectedExemplar(
                            metric_name=name, exemplar=ex, query_ref=ex_qref
                        )
                    )

    return _MetricScopeOutcome(
        backend_unavailable=False,
        any_series=any_series_in_scope,
        any_query_error=any_query_error,
        any_successful_empty=any_successful_empty,
    )


def _collect_logs_for_scope(
    scope: Scope,
    anomaly: Anomaly,
    queries: Queries,
    context: RunContext,
    max_log_pages: int,
    win_start: datetime,
    win_end: datetime,
    seen_log_digests: set[str],
    collected_logs: list[_CollectedLog],
    discovered_trace_ids: set[str],
    gaps: list[EvidenceGap],
    expected_env: str,
    expected_cluster: str | None,
) -> None:
    backend_id = f"{context.adapter_profile}:logs_port"
    cursor: str | None = None
    seen_cursors: set[str] = set()
    pages = 0

    while pages < max_log_pages:
        pages += 1
        spec = FilterSpec(scope=scope, query=None, severity=None, limit=100)
        qref = QueryRef(
            backend=backend_id,
            template="logs.search",
            parameters={
                "scope": _normalize_scope_dict(scope),
                "cursor": cursor,
                "limit": spec.limit,
            },
            original_window=anomaly.window,
            mapped_window=anomaly.window,
        )
        res = queries.logs.search(spec, anomaly.window, cursor, context)
        if res.is_gap and res.gap is not None:
            gaps.append(
                EvidenceGap(
                    code=res.gap.code,
                    source=res.gap.source,
                    detail=res.gap.detail,
                    retryable=res.gap.retryable,
                    query_ref=qref,
                )
            )
            return
        page = res.value
        if page is None:
            return

        for rec in page.items:
            if rec.run_id != context.run_id:
                gaps.append(
                    EvidenceGap(
                        code="SCOPE_MISMATCH",
                        source=backend_id,
                        detail=(
                            f"Excluded LogRecord {rec.id!r} belonging to run "
                            f"{rec.run_id!r}, expected {context.run_id!r}."
                        ),
                        retryable=False,
                    )
                )
                continue
            if _record_explicit_metadata_mismatch(
                dict(rec.attributes),
                context,
                expected_env,
                expected_cluster,
                "logs",
                gaps,
            ):
                continue

            payload = {
                "id": rec.id,
                "source_ref": rec.source_ref,
                "observed_at": rec.observed_at,
                "severity": rec.severity,
                "body": rec.body,
                "reporter": rec.reporter,
                "trace_id": rec.trace_id,
                "request_id": rec.request_id,
                "response_flags": list(rec.response_flags),
                "attributes": dict(rec.attributes),
            }
            digest = _short_digest(payload)
            if digest in seen_log_digests:
                continue
            seen_log_digests.add(digest)

            ts_norm = normalize_timestamp(rec.observed_at)
            if ts_norm.is_valid and ts_norm.utc_datetime is not None:
                if not (win_start <= ts_norm.utc_datetime < win_end):
                    continue
                obs_utc: str | None = ts_norm.normalized_utc
                obs_dt: datetime | None = ts_norm.utc_datetime
                quality = DataQuality.MEASURED
            else:
                obs_utc = None
                obs_dt = None
                quality = DataQuality.PARTIAL
                gaps.append(
                    EvidenceGap(
                        code="INVALID_TIMESTAMP",
                        source=backend_id,
                        detail=(
                            f"LogRecord {rec.source_ref!r} has invalid or naive "
                            f"observed_at {rec.observed_at!r} ({ts_norm.status.value})."
                        ),
                        retryable=False,
                        query_ref=qref,
                    )
                )

            entity_ref = (
                _clean_str(rec.attributes.get("service"))
                or _clean_str(scope.service)
                or "unknown"
            )
            ev_id = f"ev-{context.run_id}-log-{digest[:12]}"
            ev_ref = EvidenceRef(
                id=ev_id,
                run_id=context.run_id,
                kind=EvidenceKind.LOG,
                entity_ref=entity_ref,
                source_ref=rec.source_ref,
                raw_digest=digest,
                adapter=context.adapter_profile,
                quality=quality,
                observed_at=obs_utc,
                query_ref=qref,
            )
            collected_logs.append(
                _CollectedLog(ev_ref=ev_ref, record=rec, observed_dt=obs_dt)
            )
            tid = _clean_str(rec.trace_id)
            if tid is not None:
                discovered_trace_ids.add(tid)

        next_cursor = page.next_cursor
        if next_cursor is None:
            return
        if next_cursor == cursor or next_cursor in seen_cursors:
            gaps.append(
                EvidenceGap(
                    code="LOG_PAGINATION_CYCLE",
                    source=backend_id,
                    detail=f"Log search returned repeated cursor {next_cursor!r}.",
                    retryable=False,
                    query_ref=qref,
                )
            )
            return
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    gaps.append(
        EvidenceGap(
            code="LOG_PAGINATION_TRUNCATED",
            source=backend_id,
            detail=f"Log search reached max_log_pages={max_log_pages} with remaining cursor.",
            retryable=True,
        )
    )


def _search_traces_for_scope(
    scope: Scope,
    anomaly: Anomaly,
    queries: Queries,
    context: RunContext,
    discovered_trace_ids: set[str],
    gaps: list[EvidenceGap],
) -> bool:
    backend_id = f"{context.adapter_profile}:traces_port"
    spec = TraceSpec(scope=scope, service=scope.service, limit=100)
    qref = QueryRef(
        backend=backend_id,
        template="traces.search",
        parameters={"scope": _normalize_scope_dict(scope), "limit": spec.limit},
        original_window=anomaly.window,
        mapped_window=anomaly.window,
    )
    res = queries.traces.search(spec, anomaly.window, context)
    if res.is_gap and res.gap is not None:
        gaps.append(
            EvidenceGap(
                code=res.gap.code,
                source=res.gap.source,
                detail=res.gap.detail,
                retryable=res.gap.retryable,
                query_ref=qref,
            )
        )
        return True
    refs = res.value or ()
    for tref in refs:
        tid = _clean_str(tref.trace_id)
        if tid is not None:
            discovered_trace_ids.add(tid)
    if len(refs) >= spec.limit:
        gaps.append(
            EvidenceGap(
                code="TRACE_SEARCH_LIMIT_REACHED",
                source=backend_id,
                detail=f"Trace search reached TraceSpec.limit={spec.limit}.",
                retryable=True,
                query_ref=qref,
            )
        )
        return True
    return False


def _collect_traces(
    candidate_trace_ids: set[str],
    anomaly: Anomaly,
    queries: Queries,
    context: RunContext,
    remaining_budget: int,
    win_start: datetime,
    win_end: datetime,
    as_of_dt: datetime | None,
    log_refs_by_trace: dict[str, list[str]],
    seen_span_digests: set[str],
    gaps: list[EvidenceGap],
    expected_env: str,
    expected_cluster: str | None,
) -> _TraceFetchOutcome:
    """Fetch bounded TraceGraphs and classify per-trace outcomes."""
    backend_id = f"{context.adapter_profile}:traces_port"
    ordered_ids = sorted(candidate_trace_ids)
    budget = max(0, remaining_budget)
    to_fetch = ordered_ids[:budget]
    skipped = set(ordered_ids[budget:])

    collected_spans: list[_CollectedSpan] = []
    attempted_trace_ids: set[str] = set()
    fetched_trace_ids: set[str] = set()
    empty_trace_ids: set[str] = set()
    failed_trace_ids: set[str] = set()
    scope_rejected_trace_ids: set[str] = set()
    window_excluded_trace_ids: set[str] = set()

    for tid in to_fetch:
        attempted_trace_ids.add(tid)
        qref = QueryRef(
            backend=backend_id,
            template="traces.get",
            parameters={"trace_id": tid},
            original_window=anomaly.window,
            mapped_window=anomaly.window,
            selector=tid,
        )
        res = queries.traces.get(TraceRef(trace_id=tid), context)
        if res.is_gap and res.gap is not None:
            related = tuple(sorted(set(log_refs_by_trace.get(tid, ()))))
            gaps.append(
                EvidenceGap(
                    code=res.gap.code,
                    source=res.gap.source,
                    detail=res.gap.detail,
                    retryable=res.gap.retryable,
                    related_refs=related,
                    query_ref=qref,
                )
            )
            if res.gap.code == "TRACE_NOT_FOUND":
                empty_trace_ids.add(tid)
            else:
                failed_trace_ids.add(tid)
            continue

        graph = res.value
        if graph is None or not graph.spans:
            empty_trace_ids.add(tid)
            related = tuple(sorted(set(log_refs_by_trace.get(tid, ()))))
            gaps.append(
                EvidenceGap(
                    code="TRACE_NOT_FOUND",
                    source=backend_id,
                    detail=f"Trace {tid!r} returned no spans.",
                    retryable=False,
                    related_refs=related,
                    query_ref=qref,
                )
            )
            continue

        present_span_ids = {s.span_id for s in graph.spans}
        span_ref_id_by_span_id: dict[str, str] = {}
        synthetic_span_ref_ids: list[str] = []
        admitted_count = 0
        scope_rejected_count = 0
        window_excluded_count = 0

        for span in graph.spans:
            if _record_explicit_metadata_mismatch(
                dict(span.attributes),
                context,
                expected_env,
                expected_cluster,
                backend_id,
                gaps,
                query_ref=qref,
            ):
                scope_rejected_count += 1
                continue

            ts_norm = normalize_timestamp(span.start_time)
            is_synthetic = (
                span.duration_ms == 0.0
                and (
                    span.start_time == context.as_of
                    or (
                        as_of_dt is not None
                        and ts_norm.is_valid
                        and ts_norm.utc_datetime == as_of_dt
                    )
                )
            )

            if is_synthetic:
                obs_utc: str | None = None
                obs_dt: datetime | None = None
                quality = DataQuality.PARTIAL
            elif ts_norm.is_valid and ts_norm.utc_datetime is not None:
                if not (win_start <= ts_norm.utc_datetime < win_end):
                    window_excluded_count += 1
                    continue
                obs_utc = ts_norm.normalized_utc
                obs_dt = ts_norm.utc_datetime
                quality = DataQuality.MEASURED
            else:
                obs_utc = None
                obs_dt = None
                quality = DataQuality.PARTIAL

            payload = {
                "trace_id": span.trace_id,
                "span_id": span.span_id,
                "parent_span_id": span.parent_span_id,
                "kind": span.kind,
                "service": span.service,
                "start_time": span.start_time,
                "duration_ms": span.duration_ms,
                "status_code": span.status_code,
                "attributes": dict(span.attributes),
            }
            digest = _short_digest(payload)
            if digest in seen_span_digests:
                admitted_count += 1
                continue
            seen_span_digests.add(digest)

            if not is_synthetic and not (ts_norm.is_valid and ts_norm.utc_datetime is not None):
                gaps.append(
                    EvidenceGap(
                        code="INVALID_TIMESTAMP",
                        source=backend_id,
                        detail=(
                            f"Span {span.trace_id}/{span.span_id} has invalid "
                            f"start_time {span.start_time!r} ({ts_norm.status.value})."
                        ),
                        retryable=False,
                        query_ref=qref,
                    )
                )

            ev_id = f"ev-{context.run_id}-span-{digest[:12]}"
            span_ref_id_by_span_id[span.span_id] = ev_id
            if is_synthetic:
                synthetic_span_ref_ids.append(ev_id)

            entity_ref = normalize_target(span.service).normalized or _clean_str(span.service) or "unknown"
            ev_ref = EvidenceRef(
                id=ev_id,
                run_id=context.run_id,
                kind=EvidenceKind.SPAN,
                entity_ref=entity_ref,
                source_ref=f"derived:span:{span.trace_id}/{span.span_id}",
                raw_digest=digest,
                adapter=context.adapter_profile,
                quality=quality,
                observed_at=obs_utc,
                query_ref=qref,
            )
            collected_spans.append(
                _CollectedSpan(
                    ev_ref=ev_ref,
                    span=span,
                    observed_dt=obs_dt,
                    is_synthetic_timing=is_synthetic,
                )
            )
            admitted_count += 1

        if admitted_count > 0:
            fetched_trace_ids.add(tid)
            if synthetic_span_ref_ids:
                gaps.append(
                    EvidenceGap(
                        code="SPAN_TIMING_UNMEASURED",
                        source=backend_id,
                        detail=(
                            f"Trace {tid!r} spans have unmeasured synthetic timing "
                            "(start_time matches context.as_of with duration_ms=0.0)."
                        ),
                        retryable=False,
                        related_refs=tuple(sorted(set(synthetic_span_ref_ids))),
                        query_ref=qref,
                    )
                )

            orphan_sids = set(graph.orphan_span_ids) | {
                s.span_id
                for s in graph.spans
                if s.parent_span_id and s.parent_span_id not in present_span_ids
            }
            if orphan_sids:
                orphan_ev_refs = tuple(
                    sorted(
                        span_ref_id_by_span_id[sid]
                        for sid in orphan_sids
                        if sid in span_ref_id_by_span_id
                    )
                )
                if orphan_ev_refs:
                    gaps.append(
                        EvidenceGap(
                            code="ORPHAN_SPANS_DETECTED",
                            source=backend_id,
                            detail=f"Trace {tid!r} contains orphan span(s): {', '.join(sorted(orphan_sids))}.",
                            retryable=False,
                            related_refs=orphan_ev_refs,
                            query_ref=qref,
                        )
                    )
        elif scope_rejected_count > 0:
            scope_rejected_trace_ids.add(tid)
        elif window_excluded_count > 0:
            window_excluded_trace_ids.add(tid)

    return _TraceFetchOutcome(
        spans=collected_spans,
        attempted_trace_ids=attempted_trace_ids,
        fetched_trace_ids=fetched_trace_ids,
        empty_trace_ids=empty_trace_ids,
        failed_trace_ids=failed_trace_ids,
        scope_rejected_trace_ids=scope_rejected_trace_ids,
        window_excluded_trace_ids=window_excluded_trace_ids,
        skipped_trace_ids=skipped,
    )


def _discover_peer_services(
    primary_service: str | None,
    metrics: Sequence[_CollectedMetric],
    spans: Sequence[_CollectedSpan],
    max_peer_services: int,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    candidates: set[str] = set()
    for m in metrics:
        for key in ("destination_service", "deployment", "source"):
            val = _clean_str(m.clean_labels.get(key))
            if val is not None and val != primary_service:
                candidates.add(val)
    for sp in spans:
        svc = _clean_str(sp.span.service)
        if svc is not None and svc != primary_service:
            candidates.add(svc)
        srv_addr = _clean_str(sp.span.attributes.get("server.address"))
        if srv_addr is not None and srv_addr != primary_service:
            candidates.add(srv_addr)
    sorted_candidates = tuple(sorted(candidates))
    if max_peer_services <= 0:
        return (), sorted_candidates
    return sorted_candidates[:max_peer_services], sorted_candidates[max_peer_services:]


def _effective_change_timestamp(
    record: ChangeRecord,
) -> tuple[datetime | None, str | None, str | None]:
    """Return (utc_dt, stage_name, normalized_utc) using source-specific precedence."""
    if record.source is ChangeSource.GIT:
        order = ("synced_at", "merged_at", "committed_at", "observed_at")
    elif record.source is ChangeSource.GITOPS:
        order = ("synced_at", "observed_at")
    else:
        order = ("observed_at",)

    for stage in order:
        raw_ts = getattr(record, stage, None)
        if raw_ts is None:
            continue
        norm = normalize_timestamp(raw_ts)
        if norm.is_valid and norm.utc_datetime is not None:
            return norm.utc_datetime, stage, norm.normalized_utc
    return None, None, None


def _collect_changes(
    effective_scope: Scope,
    anomaly: Anomaly,
    queries: Queries,
    context: RunContext,
    change_lookback_s: int,
    gaps: list[EvidenceGap],
) -> tuple[list[_CollectedChange], datetime | None]:
    backend_id = f"{context.adapter_profile}:changes_port"
    change_window = build_change_window(anomaly.window, change_lookback_s)
    change_start_dt = normalize_timestamp(change_window.start).utc_datetime
    change_end_dt = normalize_timestamp(change_window.end).utc_datetime
    qref = QueryRef(
        backend=backend_id,
        template="changes.list",
        parameters={
            "scope": _normalize_scope_dict(effective_scope),
            "sources": [s.value for s in ALL_CHANGE_SOURCES],
            "lookback_s": change_lookback_s,
        },
        original_window=anomaly.window,
        mapped_window=change_window,
    )
    res = queries.changes.list(effective_scope, change_window, ALL_CHANGE_SOURCES, context)
    if res.is_gap and res.gap is not None:
        gaps.append(
            EvidenceGap(
                code=res.gap.code,
                source=res.gap.source,
                detail=res.gap.detail,
                retryable=res.gap.retryable,
                query_ref=qref,
            )
        )
        return [], change_start_dt

    page = res.value
    if page is None:
        return [], change_start_dt

    if page.next_cursor is not None:
        gaps.append(
            EvidenceGap(
                code="CHANGE_PAGINATION_UNSUPPORTED",
                source=backend_id,
                detail="ChangeEvent.list returned next_cursor, but the port accepts no cursor.",
                retryable=False,
                query_ref=qref,
            )
        )

    for receipt in page.receipts:
        if not receipt.ok or receipt.gap_code is not None:
            gaps.append(
                EvidenceGap(
                    code=receipt.gap_code or "CHANGE_SOURCE_UNAVAILABLE",
                    source=f"changes:{receipt.source.value}",
                    detail=receipt.detail
                    or f"Change source {receipt.source.value!r} reported ok={receipt.ok}.",
                    retryable=False,
                    query_ref=qref,
                )
            )

    collected: list[_CollectedChange] = []
    seen_digests: set[str] = set()
    for rec in page.items:
        if rec.run_id != context.run_id:
            gaps.append(
                EvidenceGap(
                    code="SCOPE_MISMATCH",
                    source=backend_id,
                    detail=(
                        f"Excluded ChangeRecord {rec.id!r} belonging to run "
                        f"{rec.run_id!r}, expected {context.run_id!r}."
                    ),
                    retryable=False,
                    query_ref=qref,
                )
            )
            continue

        payload = {
            "id": rec.id,
            "source": rec.source.value,
            "effect_kind": rec.effect_kind.value,
            "operation": rec.operation,
            "target": rec.target,
            "source_ref": rec.source_ref,
            "asset_path": rec.asset_path,
            "field_path": rec.field_path,
            "previous_value": rec.previous_value,
            "current_value": rec.current_value,
            "committed_at": rec.committed_at,
            "merged_at": rec.merged_at,
            "synced_at": rec.synced_at,
            "observed_at": rec.observed_at,
            "author": rec.author,
            "revision": rec.revision,
            "change_record_id": rec.change_record_id,
            "signature": rec.signature,
            "is_emergency": rec.is_emergency,
        }
        digest = _short_digest(payload)
        if digest in seen_digests:
            continue
        seen_digests.add(digest)

        eff_dt, stage, eff_utc = _effective_change_timestamp(rec)
        if (
            eff_dt is not None
            and change_start_dt is not None
            and change_end_dt is not None
            and not (change_start_dt <= eff_dt < change_end_dt)
        ):
            continue
        norm_entity = normalize_target(rec.target).normalized or rec.target
        kind = (
            EvidenceKind.CONTROLLER
            if rec.effect_kind is ChangeEffectKind.RECONCILIATION
            else EvidenceKind.CHANGE
        )
        ev_id = f"ev-{context.run_id}-change-{digest[:12]}"

        is_mutation = rec.effect_kind is ChangeEffectKind.MUTATION
        is_reconciliation = rec.effect_kind is ChangeEffectKind.RECONCILIATION
        has_field = bool(_clean_str(rec.field_path))
        has_both_vals = rec.previous_value is not None and rec.current_value is not None
        is_noop = has_field and has_both_vals and rec.previous_value == rec.current_value
        is_proven_mutation = (
            is_causal_change_candidate(rec)
            and is_mutation
            and has_field
            and has_both_vals
            and not is_noop
        )
        is_incomplete_mutation = is_mutation and not is_noop and not is_proven_mutation
        eligible_reconciliation = (
            is_causal_change_candidate(rec)
            and is_reconciliation
            and rec.operation.lower() not in _UNAPPLIED_RECONCILIATION_OPS
        )

        quality = (
            DataQuality.PARTIAL
            if (eff_dt is None or is_incomplete_mutation)
            else DataQuality.MEASURED
        )

        ev_ref = EvidenceRef(
            id=ev_id,
            run_id=context.run_id,
            kind=kind,
            entity_ref=norm_entity,
            source_ref=rec.source_ref,
            raw_digest=digest,
            adapter=context.adapter_profile,
            quality=quality,
            observed_at=eff_utc,
            query_ref=qref,
        )
        collected.append(
            _CollectedChange(
                ev_ref=ev_ref,
                record=rec,
                effective_dt=eff_dt,
                timestamp_stage=stage,
                is_proven_mutation=is_proven_mutation,
                is_reconciliation=eligible_reconciliation,
            )
        )

        if eff_dt is None and (is_proven_mutation or eligible_reconciliation):
            gaps.append(
                EvidenceGap(
                    code="CHANGE_TIMESTAMP_MISSING",
                    source=f"changes:{rec.source.value}",
                    detail=(
                        f"ChangeRecord {rec.source_ref!r} lacks a valid timezone-aware "
                        "lifecycle timestamp; temporal-semantic join withheld."
                    ),
                    retryable=False,
                    related_refs=(ev_id,),
                    query_ref=qref,
                )
            )
        if is_incomplete_mutation:
            gaps.append(
                EvidenceGap(
                    code="CHANGE_FIELD_DELTA_INCOMPLETE",
                    source=f"changes:{rec.source.value}",
                    detail=(
                        f"Mutation {rec.source_ref!r} lacks complete field_path/"
                        "previous_value/current_value delta; retained as context only."
                    ),
                    retryable=False,
                    related_refs=(ev_id,),
                    query_ref=qref,
                )
            )

    return collected, change_start_dt


def _resolve_exemplar_parent(
    ex: _CollectedExemplar,
    metrics: Sequence[_CollectedMetric],
) -> _CollectedMetric | None:
    clean_ex_labels = {
        str(k): str(v) for k, v in ex.exemplar.labels.items() if k != "source_ref"
    }
    same_name = [m for m in metrics if m.series.name == ex.metric_name]
    if not same_name:
        return None
    exact = [m for m in same_name if m.clean_labels == clean_ex_labels]
    if len(exact) == 1:
        return exact[0]
    subset_matches = [
        m
        for m in same_name
        if all(m.clean_labels.get(k) == v for k, v in clean_ex_labels.items())
    ]
    if len(subset_matches) == 1:
        return subset_matches[0]
    return None


def _metric_matches_log(m: _CollectedMetric, log: _CollectedLog) -> tuple[str, ...]:
    if m.series.source_grain_s <= 0 or m.window_start is None or m.window_end is None:
        return ()
    if log.observed_dt is None or not (m.window_start <= log.observed_dt < m.window_end):
        return ()

    matched: list[str] = []
    m_cluster = _clean_str(m.clean_labels.get("cluster"))
    l_cluster = _clean_str(log.record.attributes.get("upstream_cluster"))
    if m_cluster is not None and l_cluster is not None and m_cluster == l_cluster:
        matched.append("upstream_cluster")

    m_rep = _clean_str(m.clean_labels.get("reporter"))
    l_rep = _clean_str(log.record.reporter)
    if m_rep is not None and l_rep is not None and m_rep == l_rep:
        matched.append("reporter")

    m_flag = _clean_str(m.clean_labels.get("response_flags"))
    if m_flag is not None and m_flag in log.record.response_flags:
        matched.append("response_flags")

    l_svc = _clean_str(log.record.attributes.get("service"))
    m_svc = _clean_str(m.clean_labels.get("service")) or _clean_str(
        m.clean_labels.get("source_workload")
    ) or _clean_str(m.clean_labels.get("workload"))
    if m_svc is not None and l_svc is not None and m_svc == l_svc:
        matched.append("service")

    if not matched:
        return ()
    # Require either cluster alignment or service+signal alignment
    if "upstream_cluster" in matched or ("service" in matched and len(matched) >= 2):
        return tuple(sorted(set(matched)))
    return ()


def _build_joins(
    metrics: Sequence[_CollectedMetric],
    logs: Sequence[_CollectedLog],
    spans: Sequence[_CollectedSpan],
    changes: Sequence[_CollectedChange],
    exemplars: Sequence[_CollectedExemplar],
    change_win_start: datetime | None,
    win_end: datetime,
    attempted_trace_ids: set[str],
    empty_trace_ids: set[str],
    failed_trace_ids: set[str],
    scope_rejected_trace_ids: set[str],
    window_excluded_trace_ids: set[str],
    skipped_trace_ids: set[str],
    trace_search_incomplete: bool,
    gaps: list[EvidenceGap],
) -> list[EvidenceJoin]:
    joins: list[EvidenceJoin] = []
    seen_keys: set[tuple[str, str, JoinMethod, tuple[str, ...]]] = set()

    def _add_join(join: EvidenceJoin) -> None:
        key = (join.left_id, join.right_id, join.method, join.matched_fields)
        if key not in seen_keys:
            seen_keys.add(key)
            joins.append(join)

    spans_by_trace: dict[str, list[_CollectedSpan]] = {}
    for sp in spans:
        spans_by_trace.setdefault(sp.span.trace_id, []).append(sp)

    # 1. EXACT: Log <-> Span on trace_id / request_id
    for lg in logs:
        tid = _clean_str(lg.record.trace_id)
        if tid is not None and tid in spans_by_trace:
            for sp in spans_by_trace[tid]:
                fields = ["trace_id"]
                l_req = _clean_str(lg.record.request_id)
                s_req = _clean_str(sp.span.attributes.get("request_id"))
                if l_req is not None and s_req is not None and l_req == s_req:
                    fields.append("request_id")
                _add_join(
                    EvidenceJoin(
                        left_id=lg.ev_ref.id,
                        right_id=sp.ev_ref.id,
                        method=JoinMethod.EXACT,
                        matched_fields=tuple(fields),
                        reason=f"Exact trace_id match ({tid}) between log and span.",
                    )
                )

    # 2. EXACT: Intra-trace parent_span_id -> span_id
    for tid, trace_spans in spans_by_trace.items():
        by_sid = {sp.span.span_id: sp for sp in trace_spans}
        for sp in trace_spans:
            psid = _clean_str(sp.span.parent_span_id)
            if psid is not None and psid in by_sid:
                parent_sp = by_sid[psid]
                _add_join(
                    EvidenceJoin(
                        left_id=parent_sp.ev_ref.id,
                        right_id=sp.ev_ref.id,
                        method=JoinMethod.EXACT,
                        matched_fields=("trace_id", "parent_span_id"),
                        reason=f"Exact parent-child span link within trace {tid}.",
                    )
                )

    # 3. EXACT: Exemplar -> parent MetricSeries <-> SpanRecord
    for ex in exemplars:
        tid = _clean_str(ex.exemplar.trace_id)
        if tid is None:
            continue
        parent_m = _resolve_exemplar_parent(ex, metrics)
        if parent_m is None:
            gaps.append(
                EvidenceGap(
                    code="EXEMPLAR_PARENT_UNRESOLVED",
                    source=ex.query_ref.backend,
                    detail=(
                        f"Exemplar for metric {ex.metric_name!r} (trace_id={tid!r}) "
                        "could not be uniquely matched to a collected MetricSeries."
                    ),
                    retryable=False,
                    query_ref=ex.query_ref,
                )
            )
            continue
        matching_spans = spans_by_trace.get(tid, [])
        if not matching_spans:
            confirmed_empty = (
                tid in attempted_trace_ids
                and tid in empty_trace_ids
                and tid not in failed_trace_ids
                and tid not in skipped_trace_ids
                and tid not in scope_rejected_trace_ids
                and tid not in window_excluded_trace_ids
            )
            if confirmed_empty:
                gaps.append(
                    EvidenceGap(
                        code="TRACE_NOT_FOUND",
                        source=ex.query_ref.backend,
                        detail=f"Exemplar trace_id {tid!r} has no matching fetched spans.",
                        retryable=False,
                        related_refs=(parent_m.ev_ref.id,),
                        query_ref=ex.query_ref,
                    )
                )
            continue
        for sp in matching_spans:
            _add_join(
                EvidenceJoin(
                    left_id=parent_m.ev_ref.id,
                    right_id=sp.ev_ref.id,
                    method=JoinMethod.EXACT,
                    matched_fields=("exemplar.trace_id", "trace_id"),
                    reason=f"Exact exemplar trace_id match ({tid}) anchored to parent metric series.",
                    query_ref=ex.query_ref,
                )
            )

    # 4. AGGREGATE: MetricSeries <-> LogRecord
    for m in metrics:
        for lg in logs:
            matched_fields = _metric_matches_log(m, lg)
            if matched_fields:
                _add_join(
                    EvidenceJoin(
                        left_id=m.ev_ref.id,
                        right_id=lg.ev_ref.id,
                        method=JoinMethod.AGGREGATE,
                        matched_fields=matched_fields,
                        reason=(
                            f"Aggregate window ({m.series.source_grain_s}s) and dimension "
                            f"alignment on {', '.join(matched_fields)}."
                        ),
                    )
                )

    # 5. TEMPORAL_SEMANTIC: Eligible ChangeRecord -> aligned Metric / Log
    cluster_to_services: dict[str, set[str]] = {}
    for sp in spans:
        uc = _clean_str(sp.span.attributes.get("upstream_cluster"))
        sa = _clean_str(sp.span.attributes.get("server.address"))
        if uc is not None and sa is not None:
            cluster_to_services.setdefault(uc, set()).add(sa)

    for chg in changes:
        if not (chg.is_proven_mutation or chg.is_reconciliation):
            continue
        if chg.effective_dt is None or chg.effective_dt >= win_end:
            continue
        if change_win_start is not None and chg.effective_dt < change_win_start:
            continue

        entity = chg.ev_ref.entity_ref
        entity_svc = entity.split("/", 1)[-1] if "/" in entity else entity
        stage_note = (
            "actual deployment/sync is unverified (only "
            f"{chg.timestamp_stage} observed)"
            if chg.record.source is ChangeSource.GIT
            and chg.timestamp_stage in ("committed_at", "merged_at")
            else f"observed via {chg.timestamp_stage}"
        )
        if chg.is_reconciliation:
            base_reason = (
                f"Controller reconciliation timing association ({stage_note}; "
                "not an independent root mutation; reconciliation outcome unverified). "
                f"{_NON_CAUSAL_MANDATORY_PHRASE}"
            )
        else:
            base_reason = (
                f"Change to {entity} field {chg.record.field_path!r} precedes/overlaps "
                f"anomaly window ({stage_note}). {_NON_CAUSAL_MANDATORY_PHRASE}"
            )

        for m in metrics:
            m_cluster = _clean_str(m.clean_labels.get("cluster"))
            m_dest = _clean_str(m.clean_labels.get("destination_service"))
            m_dep = _clean_str(m.clean_labels.get("deployment"))
            m_app = _clean_str(m.clean_labels.get("app"))
            cluster_svcs = cluster_to_services.get(m_cluster or "", set())

            aligned = (
                m_dest == entity_svc
                or m_dep == entity_svc
                or m_app == entity_svc
                or entity_svc in cluster_svcs
                or m.ev_ref.entity_ref == entity
            )
            if aligned:
                _add_join(
                    EvidenceJoin(
                        left_id=chg.ev_ref.id,
                        right_id=m.ev_ref.id,
                        method=JoinMethod.TEMPORAL_SEMANTIC,
                        matched_fields=("entity_ref", "effective_timestamp"),
                        reason=base_reason,
                    )
                )

    return joins


def _detect_contradictions(
    run_id: str,
    metrics: Sequence[_CollectedMetric],
    logs: Sequence[_CollectedLog],
    spans: Sequence[_CollectedSpan],
    changes: Sequence[_CollectedChange],
) -> list[Contradiction]:
    contradictions: list[Contradiction] = []

    # 1. Conflicting non-null values for identical (metric_name, clean_labels, window, source_grain_s)
    #    at the exact same normalized UTC timestamp.
    by_metric_key: dict[
        tuple[str, tuple[tuple[str, str], ...], str, str, int | None],
        list[_CollectedMetric],
    ] = {}
    for m in metrics:
        win = m.ev_ref.window
        key = (
            m.series.name,
            tuple(sorted(m.clean_labels.items())),
            win.start if win else "",
            win.end if win else "",
            m.series.source_grain_s,
        )
        by_metric_key.setdefault(key, []).append(m)

    for (m_name, _, _, _, _), group in sorted(
        by_metric_key.items(),
        key=lambda item: (
            item[0][0],
            item[0][1],
            item[0][2],
            item[0][3],
            -1 if item[0][4] is None else item[0][4],
        ),
    ):
        points_by_ts: dict[str, dict[float, set[str]]] = {}
        for m in group:
            for p in m.series.points:
                if p.value is None:
                    continue
                norm = normalize_timestamp(p.timestamp)
                ts_key = (
                    norm.normalized_utc
                    if norm.is_valid and norm.normalized_utc is not None
                    else p.timestamp
                )
                points_by_ts.setdefault(ts_key, {}).setdefault(float(p.value), set()).add(
                    m.ev_ref.id
                )

        conflicting_refs: set[str] = set()
        for val_map in points_by_ts.values():
            if len(val_map) > 1:
                ts_refs = {ref_id for ref_ids in val_map.values() for ref_id in ref_ids}
                if len(ts_refs) > 1:
                    conflicting_refs.update(ts_refs)

        if conflicting_refs:
            refs = tuple(sorted(conflicting_refs))
            cid = f"con-{run_id}-{_short_digest({'type': 'metric', 'refs': list(refs)})[:12]}"
            contradictions.append(
                Contradiction(
                    id=cid,
                    claim=f"Conflicting values reported for metric {m_name!r} over same window/labels.",
                    evidence_refs=refs,
                    reason="Multiple series with identical identity report incompatible point values.",
                )
            )

    # 2. Same trace_id + same service: error log vs OK-only spans
    spans_by_trace_svc: dict[tuple[str, str], list[_CollectedSpan]] = {}
    for sp in spans:
        spans_by_trace_svc.setdefault((sp.span.trace_id, sp.span.service), []).append(sp)

    for lg in logs:
        tid = _clean_str(lg.record.trace_id)
        l_svc = _clean_str(lg.record.attributes.get("service"))
        if tid is None or l_svc is None:
            continue
        is_err_log = lg.record.severity.lower() in ("error", "fatal", "critical") or (
            lg.record.severity.lower() == "warn"
            and any(f != "-" for f in lg.record.response_flags)
        )
        if not is_err_log:
            continue
        svc_spans = spans_by_trace_svc.get((tid, l_svc), [])
        if svc_spans and all((s.span.status_code or "").upper() == "OK" for s in svc_spans):
            refs = tuple(sorted([lg.ev_ref.id, *(s.ev_ref.id for s in svc_spans)]))
            cid = f"con-{run_id}-{_short_digest({'type': 'trace_log', 'refs': list(refs)})[:12]}"
            contradictions.append(
                Contradiction(
                    id=cid,
                    claim=f"Trace {tid!r} on {l_svc!r} shows both error log and OK-only spans.",
                    evidence_refs=refs,
                    reason="Same trace_id and service report incompatible error/OK outcomes.",
                )
            )

    # 3. Same (entity_ref, field_path, revision) conflicting current_value
    by_chg_key: dict[tuple[str, str, str], list[_CollectedChange]] = {}
    for chg in changes:
        fp = _clean_str(chg.record.field_path)
        rev = _clean_str(chg.record.revision)
        if fp is not None and rev is not None and chg.record.current_value is not None:
            by_chg_key.setdefault((chg.ev_ref.entity_ref, fp, rev), []).append(chg)

    for (entity, fp, rev), group in sorted(by_chg_key.items()):
        distinct_cur = {c.record.current_value for c in group}
        if len(distinct_cur) > 1:
            refs = tuple(sorted(c.ev_ref.id for c in group))
            cid = f"con-{run_id}-{_short_digest({'type': 'change', 'refs': list(refs)})[:12]}"
            contradictions.append(
                Contradiction(
                    id=cid,
                    claim=f"Conflicting current values for {entity}.{fp} at revision {rev!r}.",
                    evidence_refs=refs,
                    reason="Multiple change records for the same entity/field/revision disagree.",
                )
            )

    return contradictions


def _extract_affected_routes(
    anomaly: Anomaly,
    spans: Sequence[_CollectedSpan],
) -> tuple[str, ...]:
    routes: set[str] = set()
    if _clean_str(anomaly.scope.route) is not None:
        routes.add(str(anomaly.scope.route).strip())
    for sp in spans:
        route = _clean_str(sp.span.attributes.get("http.route"))
        if route is not None:
            routes.add(route)
    return tuple(sorted(routes))


def correlate(
    anomaly: Anomaly,
    queries: Queries,
    context: RunContext,
    *,
    metric_names: Sequence[str] | None = None,
    change_lookback_s: int = 3600,
    max_log_pages: int = 10,
    max_trace_fetches: int = 50,
    max_peer_services: int = 8,
) -> EvidenceBundle:
    """Correlate metrics, logs, traces, and changes into a deterministic EvidenceBundle."""
    _validate_inputs(
        anomaly,
        queries,
        context,
        change_lookback_s,
        max_log_pages,
        max_trace_fetches,
        max_peer_services,
    )
    metric_list, explicit_metrics = _validate_metric_names(metric_names)

    bundle_id = (
        f"eb-{context.run_id}-"
        f"{_short_digest({'anomaly': anomaly.id, 'start': anomaly.window.start, 'end': anomaly.window.end, 'scope': _normalize_scope_dict(anomaly.scope)})[:12]}"
    )

    iso_gap, win_start_dt, win_end_dt, as_of_dt = _check_isolation_and_window(anomaly, context)
    if iso_gap is not None or win_start_dt is None or win_end_dt is None:
        return EvidenceBundle(
            id=bundle_id,
            run_id=context.run_id,
            window=anomaly.window,
            missing=(iso_gap,) if iso_gap is not None else (),
            graph=DependencyGraph(),
        )

    expected_env = anomaly.scope.environment.strip()
    expected_cluster = _clean_str(anomaly.scope.cluster) or _clean_str(
        context.scope.cluster
    )
    effective_scope = Scope(
        environment=expected_env,
        service=anomaly.scope.service,
        route=anomaly.scope.route,
        merchant=anomaly.scope.merchant,
        pod=anomaly.scope.pod,
        reporter=anomaly.scope.reporter,
        cluster=expected_cluster,
        subset=anomaly.scope.subset,
    )

    gaps: list[EvidenceGap] = []
    if anomaly.sli_evaluation is not None and any(
        tier.burn_long is None for tier in anomaly.sli_evaluation.tiers
    ):
        gaps.append(
            EvidenceGap(
                code="LONG_WINDOW_MISSING",
                source=f"sli:{anomaly.sli_evaluation.id}",
                detail="One or more SLI evaluation tiers have burn_long=None.",
                retryable=False,
            )
        )

    # Pass 1: Primary scope
    seen_series_digests: set[str] = set()
    collected_metrics: list[_CollectedMetric] = []
    collected_exemplars: list[_CollectedExemplar] = []
    p1_metric_outcome = _collect_metrics_for_scope(
        effective_scope,
        anomaly,
        queries,
        context,
        metric_list,
        explicit_metrics,
        seen_series_digests,
        collected_metrics,
        collected_exemplars,
        gaps,
        expected_env,
        expected_cluster,
        query_exemplars=True,
    )
    metrics_unavailable = p1_metric_outcome.backend_unavailable
    any_metrics_collected = p1_metric_outcome.any_series
    any_metric_query_error = p1_metric_outcome.any_query_error
    any_metric_successful_empty = p1_metric_outcome.any_successful_empty

    seen_log_digests: set[str] = set()
    collected_logs: list[_CollectedLog] = []
    discovered_trace_ids: set[str] = set()
    _collect_logs_for_scope(
        effective_scope,
        anomaly,
        queries,
        context,
        max_log_pages,
        win_start_dt,
        win_end_dt,
        seen_log_digests,
        collected_logs,
        discovered_trace_ids,
        gaps,
        expected_env,
        expected_cluster,
    )

    trace_search_incomplete = _search_traces_for_scope(
        effective_scope, anomaly, queries, context, discovered_trace_ids, gaps
    )
    for ex in collected_exemplars:
        tid = _clean_str(ex.exemplar.trace_id)
        if tid is not None:
            discovered_trace_ids.add(tid)

    log_refs_by_trace: dict[str, list[str]] = {}
    for lg in collected_logs:
        tid = _clean_str(lg.record.trace_id)
        if tid is not None:
            log_refs_by_trace.setdefault(tid, []).append(lg.ev_ref.id)

    seen_span_digests: set[str] = set()
    p1_traces = _collect_traces(
        discovered_trace_ids,
        anomaly,
        queries,
        context,
        max_trace_fetches,
        win_start_dt,
        win_end_dt,
        as_of_dt,
        log_refs_by_trace,
        seen_span_digests,
        gaps,
        expected_env,
        expected_cluster,
    )
    collected_spans = list(p1_traces.spans)
    all_attempted_traces = set(p1_traces.attempted_trace_ids)
    all_fetched_traces = set(p1_traces.fetched_trace_ids)
    all_empty_traces = set(p1_traces.empty_trace_ids)
    all_failed_traces = set(p1_traces.failed_trace_ids)
    all_scope_rejected_traces = set(p1_traces.scope_rejected_trace_ids)
    all_window_excluded_traces = set(p1_traces.window_excluded_trace_ids)
    all_skipped_traces = set(p1_traces.skipped_trace_ids)

    # Pass 2: Bounded evidence-guided peer discovery (preserving environment & cluster)
    peers, omitted_peers = _discover_peer_services(
        _clean_str(effective_scope.service),
        collected_metrics,
        collected_spans,
        max_peer_services,
    )
    if omitted_peers:
        gaps.append(
            EvidenceGap(
                code="PEER_DISCOVERY_TRUNCATED",
                source="correlator",
                detail=(
                    f"Peer discovery capped at max_peer_services={max_peer_services}; "
                    f"omitted {len(omitted_peers)} candidate peer(s): {', '.join(omitted_peers)}."
                ),
                retryable=True,
            )
        )

    peer_trace_ids: set[str] = set()
    for peer_svc in peers:
        peer_scope = Scope(
            environment=expected_env,
            service=peer_svc,
            cluster=expected_cluster,
        )
        if not metrics_unavailable:
            peer_outcome = _collect_metrics_for_scope(
                peer_scope,
                anomaly,
                queries,
                context,
                metric_list,
                False,
                seen_series_digests,
                collected_metrics,
                collected_exemplars,
                gaps,
                expected_env,
                expected_cluster,
                query_exemplars=False,
            )
            metrics_unavailable = metrics_unavailable or peer_outcome.backend_unavailable
            any_metrics_collected = any_metrics_collected or peer_outcome.any_series
            any_metric_query_error = any_metric_query_error or peer_outcome.any_query_error
            any_metric_successful_empty = (
                any_metric_successful_empty or peer_outcome.any_successful_empty
            )

        _collect_logs_for_scope(
            peer_scope,
            anomaly,
            queries,
            context,
            max_log_pages,
            win_start_dt,
            win_end_dt,
            seen_log_digests,
            collected_logs,
            peer_trace_ids,
            gaps,
            expected_env,
            expected_cluster,
        )
        if _search_traces_for_scope(
            peer_scope, anomaly, queries, context, peer_trace_ids, gaps
        ):
            trace_search_incomplete = True

    remaining_trace_ids = (
        peer_trace_ids
        - discovered_trace_ids
        - all_attempted_traces
        - all_skipped_traces
    )
    if remaining_trace_ids:
        log_refs_by_trace = {}
        for lg in collected_logs:
            tid = _clean_str(lg.record.trace_id)
            if tid is not None:
                log_refs_by_trace.setdefault(tid, []).append(lg.ev_ref.id)
        remaining_budget = max(0, max_trace_fetches - len(all_attempted_traces))
        p2_traces = _collect_traces(
            remaining_trace_ids,
            anomaly,
            queries,
            context,
            remaining_budget,
            win_start_dt,
            win_end_dt,
            as_of_dt,
            log_refs_by_trace,
            seen_span_digests,
            gaps,
            expected_env,
            expected_cluster,
        )
        collected_spans.extend(p2_traces.spans)
        all_attempted_traces |= p2_traces.attempted_trace_ids
        all_fetched_traces |= p2_traces.fetched_trace_ids
        all_empty_traces |= p2_traces.empty_trace_ids
        all_failed_traces |= p2_traces.failed_trace_ids
        all_scope_rejected_traces |= p2_traces.scope_rejected_trace_ids
        all_window_excluded_traces |= p2_traces.window_excluded_trace_ids
        all_skipped_traces |= p2_traces.skipped_trace_ids

    if all_skipped_traces:
        skipped_sorted = sorted(all_skipped_traces)
        skipped_related = tuple(
            sorted(
                {
                    ref_id
                    for tid in skipped_sorted
                    for ref_id in log_refs_by_trace.get(tid, ())
                }
            )
        )
        traces_backend = f"{context.adapter_profile}:traces_port"
        gaps.append(
            EvidenceGap(
                code="TRACE_FETCH_LIMIT_REACHED",
                source=traces_backend,
                detail=(
                    f"Trace fetch capped at max_trace_fetches={max_trace_fetches}; "
                    f"skipped {len(skipped_sorted)} trace(s): {', '.join(skipped_sorted)}."
                ),
                retryable=True,
                related_refs=skipped_related,
                query_ref=QueryRef(
                    backend=traces_backend,
                    template="traces.get",
                    parameters={
                        "max_trace_fetches": max_trace_fetches,
                        "skipped_trace_ids": skipped_sorted,
                    },
                    original_window=anomaly.window,
                    mapped_window=anomaly.window,
                ),
            )
        )

    if (
        not explicit_metrics
        and not metrics_unavailable
        and not any_metrics_collected
        and not any_metric_query_error
        and any_metric_successful_empty
    ):
        gaps.append(
            EvidenceGap(
                code="METRIC_NOT_FOUND",
                source=f"{context.adapter_profile}:metrics_port",
                detail="No metric series returned for any queried metric name.",
                retryable=False,
            )
        )

    # Changes
    collected_changes, change_win_start = _collect_changes(
        effective_scope, anomaly, queries, context, change_lookback_s, gaps
    )

    # Prune search-derived TRACE_NOT_FOUND gaps before _build_joins so confirmed-empty
    # exemplar TRACE_NOT_FOUND gaps (which carry parent metric related_refs) are preserved.
    if trace_search_incomplete:
        gaps = [
            g
            for g in gaps
            if not (
                g.code == "TRACE_NOT_FOUND"
                and (g.query_ref is None or g.query_ref.selector not in all_empty_traces)
            )
        ]

    # Joins & Contradictions
    joins = _build_joins(
        collected_metrics,
        collected_logs,
        collected_spans,
        collected_changes,
        collected_exemplars,
        change_win_start,
        win_end_dt,
        all_attempted_traces,
        all_empty_traces,
        all_failed_traces,
        all_scope_rejected_traces,
        all_window_excluded_traces,
        all_skipped_traces,
        trace_search_incomplete,
        gaps,
    )
    contradictions = _detect_contradictions(
        context.run_id,
        collected_metrics,
        collected_logs,
        collected_spans,
        collected_changes,
    )

    all_evidence: list[EvidenceRef] = [
        *(m.ev_ref for m in collected_metrics),
        *(l.ev_ref for l in collected_logs),
        *(s.ev_ref for s in collected_spans),
        *(c.ev_ref for c in collected_changes),
    ]
    all_evidence.sort(
        key=lambda r: (r.kind.value, r.observed_at or "", r.source_ref, r.id)
    )

    joins.sort(key=lambda j: (j.method.value, j.left_id, j.right_id, j.matched_fields))

    dedup_gaps: list[EvidenceGap] = []
    seen_gap_keys: set[tuple[str, str, str, tuple[str, ...], tuple[str, str, str, str]]] = set()
    for g in gaps:
        q_key = _gap_query_ref_key(g.query_ref)
        g_key = (g.code, g.source, g.detail, g.related_refs, q_key)
        if g_key not in seen_gap_keys:
            seen_gap_keys.add(g_key)
            dedup_gaps.append(g)
    dedup_gaps.sort(
        key=lambda g: (
            g.source,
            g.code,
            g.detail,
            g.related_refs,
            _gap_query_ref_key(g.query_ref),
        )
    )

    contradictions.sort(key=lambda c: (c.id, c.claim))

    base_bundle = EvidenceBundle(
        id=bundle_id,
        run_id=context.run_id,
        window=anomaly.window,
        evidence=tuple(all_evidence),
        joins=tuple(joins),
        missing=tuple(dedup_gaps),
        contradictions=tuple(contradictions),
        graph=DependencyGraph(),
        affected_routes=_extract_affected_routes(anomaly, collected_spans),
    )
    graph = build_dependency_graph(
        base_bundle,
        spans=tuple((s.ev_ref.id, s.span) for s in collected_spans),
        metrics=tuple((m.ev_ref.id, m.series) for m in collected_metrics),
        logs=tuple((l.ev_ref.id, l.record) for l in collected_logs),
        changes=tuple((c.ev_ref.id, c.record) for c in collected_changes),
        expected_scope=effective_scope,
    )
    return replace(base_bundle, graph=graph)
