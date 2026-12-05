"""Pure, deterministic dependency graph builder for the Evidence Engine.

Builds a `DependencyGraph` from an `EvidenceBundle` alone or enriched with
optional raw telemetry/change records paired with their `EvidenceRef` IDs.

Architectural guarantees:
- Pure core module: imports only Python stdlib, `backend.contracts.*`, and
  `backend.intelligence.evidence.target_normalizer`. Zero I/O, zero adapters,
  zero randomness, zero wall-clock.
- Evidence integrity: every attached `evidence_ref` exists in `bundle.evidence`
  for `bundle.run_id`, and every edge endpoint exists in `graph.nodes`.
- Cross-scope isolation: rejects records with mismatched `run_id` or conflicting
  explicit `environment` / Kubernetes cluster metadata.
- Non-fabrication: never invents dependencies from co-occurrence or temporal
  proximity alone; preserves unknown/untyped topology as `GraphNodeKind.UNKNOWN`.
- Full determinism: canonical IDs via `canonical_payload_digest`, order-independent
  deduplication, and canonical sorting of nodes, edges, and `evidence_refs`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from backend.contracts.common import Scope
from backend.contracts.enums import (
    ChangeSource,
    EvidenceKind,
    GraphEdgeBasis,
    GraphEdgeRelation,
    GraphNodeKind,
    JoinMethod,
)
from backend.contracts.models import (
    ChangeRecord,
    DependencyGraph,
    EvidenceBundle,
    EvidenceRef,
    GraphEdge,
    GraphNode,
    LogRecord,
    MetricSeries,
    SpanRecord,
)
from backend.contracts.validation import canonical_payload_digest
from backend.intelligence.evidence.target_normalizer import normalize_target

_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_DNS_LABEL_RE = re.compile(rf"^{_DNS_LABEL}$")

_ENVOY_CLUSTER_RE = re.compile(
    rf"^(?:outbound|inbound)\|\d+\|(?P<subset>[^|]*)\|"
    rf"(?P<service>{_DNS_LABEL})\.(?P<namespace>{_DNS_LABEL})\.svc(?:\.cluster\.local)?$"
)
_K8S_SVC_FQDN_RE = re.compile(
    rf"^(?P<service>{_DNS_LABEL})\.(?P<namespace>{_DNS_LABEL})\.svc(?:\.cluster\.local)?$"
)
_RESOURCE_REF_RE = re.compile(r"^(?P<kind>[A-Za-z][A-Za-z0-9]*)/(?P<name>[^\s/]+)$")

_CONFIG_RESOURCE_KINDS: frozenset[str] = frozenset(
    {
        "Application",
        "AuthorizationPolicy",
        "ConfigMap",
        "DestinationRule",
        "EnvoyFilter",
        "FeatureFlag",
        "Flag",
        "Gateway",
        "HTTPRoute",
        "HorizontalPodAutoscaler",
        "Ingress",
        "NetworkPolicy",
        "PeerAuthentication",
        "PodDisruptionBudget",
        "Policy",
        "Secret",
        "ServiceEntry",
        "VirtualService",
    }
)
_WORKLOAD_RESOURCE_KINDS: frozenset[str] = frozenset(
    {
        "DaemonSet",
        "Deployment",
        "ReplicaSet",
        "Rollout",
        "StatefulSet",
    }
)
_REPLICA_RESOURCE_KINDS: frozenset[str] = frozenset({"Pod"})
_SERVICE_RESOURCE_KINDS: frozenset[str] = frozenset({"Service"})

_DIRECTIONAL_REQUEST_METRIC_PREFIXES: tuple[str, ...] = (
    "http_requests",
    "istio_requests",
    "grpc_",
    "rpc_",
)


@dataclass(frozen=True, slots=True)
class GraphTelemetryInputs:
    """Typed container of optional raw telemetry/change pairs keyed by EvidenceRef ID."""

    spans: tuple[tuple[str, SpanRecord], ...] = ()
    metrics: tuple[tuple[str, MetricSeries], ...] = ()
    logs: tuple[tuple[str, LogRecord], ...] = ()
    changes: tuple[tuple[str, ChangeRecord], ...] = ()


class _NodeAccumulator:
    """Internal mutable accumulator for deterministic GraphNode merging."""

    __slots__ = ("kind", "entity_ref", "label", "evidence_refs", "services", "namespaces")

    def __init__(self, kind: GraphNodeKind, entity_ref: str, label: str) -> None:
        self.kind = kind
        self.entity_ref = entity_ref
        self.label = label
        self.evidence_refs: set[str] = set()
        self.services: set[str] = set()
        self.namespaces: set[str] = set()


class _EdgeAccumulator:
    """Internal mutable accumulator for deterministic GraphEdge merging."""

    __slots__ = ("source_id", "target_id", "relation", "basis", "evidence_refs")

    def __init__(
        self,
        source_id: str,
        target_id: str,
        relation: GraphEdgeRelation,
        basis: GraphEdgeBasis,
    ) -> None:
        self.source_id = source_id
        self.target_id = target_id
        self.relation = relation
        self.basis = basis
        self.evidence_refs: set[str] = set()


def canonical_node_id(kind: GraphNodeKind, entity_ref: str) -> str:
    """Return a deterministic, collision-resistant canonical GraphNode ID."""
    if not isinstance(kind, GraphNodeKind):
        raise TypeError(f"kind must be GraphNodeKind, got {type(kind).__name__}")
    if not isinstance(entity_ref, str) or not entity_ref.strip():
        raise ValueError("entity_ref must be a non-empty string")
    digest = canonical_payload_digest({"kind": kind.value, "entity_ref": entity_ref})
    return f"node-{kind.value}-{digest[:12]}"


def canonical_edge_id(
    source_id: str,
    target_id: str,
    relation: GraphEdgeRelation,
    basis: GraphEdgeBasis,
) -> str:
    """Return a deterministic, collision-resistant canonical GraphEdge ID."""
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValueError("source_id must be a non-empty string")
    if not isinstance(target_id, str) or not target_id.strip():
        raise ValueError("target_id must be a non-empty string")
    if not isinstance(relation, GraphEdgeRelation):
        raise TypeError(f"relation must be GraphEdgeRelation, got {type(relation).__name__}")
    if not isinstance(basis, GraphEdgeBasis):
        raise TypeError(f"basis must be GraphEdgeBasis, got {type(basis).__name__}")
    digest = canonical_payload_digest(
        {
            "source_id": source_id,
            "target_id": target_id,
            "relation": relation.value,
            "basis": basis.value,
        }
    )
    return f"edge-{relation.value}-{basis.value}-{digest[:12]}"


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _is_unknown_token(value: str | None) -> bool:
    if value is None:
        return True
    return value.lower() in {"unknown", "none", "null", "n/a", "-"}


def _parse_envoy_cluster(raw: str | None) -> tuple[str, str] | None:
    """Parse an Istio/Envoy FQDN cluster into (service, namespace) conservatively."""
    cleaned = _clean_str(raw)
    if cleaned is None:
        return None
    match = _ENVOY_CLUSTER_RE.match(cleaned)
    if match is None:
        return None
    return match.group("service"), match.group("namespace")


def _parse_k8s_service_target(raw: str | None) -> tuple[str, str | None] | None:
    """Parse a service name or K8s service FQDN into (service, optional_namespace)."""
    cleaned = _clean_str(raw)
    if cleaned is None or _is_unknown_token(cleaned):
        return None
    fqdn_match = _K8S_SVC_FQDN_RE.match(cleaned)
    if fqdn_match is not None:
        return fqdn_match.group("service"), fqdn_match.group("namespace")
    envoy_parsed = _parse_envoy_cluster(cleaned)
    if envoy_parsed is not None:
        return envoy_parsed[0], envoy_parsed[1]
    return cleaned, None


def _parse_resource_ref(raw: str | None) -> tuple[str, str] | None:
    """Parse a canonical `<Kind>/<name>` reference if present."""
    cleaned = _clean_str(raw)
    if cleaned is None:
        return None
    match = _RESOURCE_REF_RE.match(cleaned)
    if match is None:
        return None
    return match.group("kind"), match.group("name")


def _extract_metadata_run_id(metadata: Mapping[str, Any]) -> str | None:
    return _clean_str(metadata.get("run_id"))


def _metadata_conflicts_scope(
    metadata: Mapping[str, Any],
    *,
    expected_run_id: str,
    expected_env: str | None,
    expected_cluster: str | None,
) -> bool:
    """Return True if metadata violates run_id, environment, or K8s cluster scope."""
    rec_run_id = _extract_metadata_run_id(metadata)
    if rec_run_id is not None and rec_run_id != expected_run_id:
        return True

    if expected_env is not None:
        rec_env = _clean_str(metadata.get("environment")) or _clean_str(
            metadata.get("deployment.environment")
        )
        if rec_env is not None and rec_env != expected_env:
            return True

    if expected_cluster is not None:
        rec_cluster = (
            _clean_str(metadata.get("k8s_cluster"))
            or _clean_str(metadata.get("cluster_name"))
            or _clean_str(metadata.get("k8s.cluster.name"))
        )
        if rec_cluster is not None and rec_cluster != expected_cluster:
            return True

    return False


def _ev_ref_conflicts_scope(
    ev_ref: EvidenceRef,
    *,
    expected_run_id: str,
    expected_env: str | None,
    expected_cluster: str | None,
) -> bool:
    """Return True if an EvidenceRef violates run_id or query_ref scope isolation."""
    if ev_ref.run_id != expected_run_id:
        return True
    if ev_ref.query_ref is not None and isinstance(ev_ref.query_ref.parameters, Mapping):
        q_scope = ev_ref.query_ref.parameters.get("scope")
        if isinstance(q_scope, Mapping):
            q_env = _clean_str(q_scope.get("environment"))
            if expected_env is not None and q_env is not None and q_env != expected_env:
                return True
            q_cluster = _clean_str(q_scope.get("cluster"))
            if (
                expected_cluster is not None
                and q_cluster is not None
                and q_cluster != expected_cluster
            ):
                return True
    return False


def _validate_pair_sequence(
    pairs: Sequence[tuple[str, Any]],
    *,
    name: str,
    record_type: type[Any],
) -> tuple[tuple[str, Any], ...]:
    if isinstance(pairs, (str, bytes, Mapping)) or not isinstance(pairs, Sequence):
        raise TypeError(f"{name} must be a sequence of (ev_ref_id, {record_type.__name__}) pairs")
    validated: list[tuple[str, Any]] = []
    for item in pairs:
        if (
            not isinstance(item, tuple)
            or len(item) != 2
            or not isinstance(item[0], str)
            or not isinstance(item[1], record_type)
        ):
            raise TypeError(
                f"{name} entries must be (str, {record_type.__name__}) 2-tuples"
            )
        validated.append(item)
    return tuple(validated)


def _extract_namespace(metadata: Mapping[str, Any]) -> str | None:
    return (
        _clean_str(metadata.get("k8s.namespace.name"))
        or _clean_str(metadata.get("k8s_namespace_name"))
        or _clean_str(metadata.get("namespace"))
        or _clean_str(metadata.get("service.namespace"))
    )


def _classify_change_target(
    raw_target: str | None,
    *,
    asset_path: str | None = None,
    source: ChangeSource | None = None,
) -> tuple[GraphNodeKind, str, str | None, str | None]:
    """Classify a change target into (kind, entity_ref, config_kind, target_name).

    Returns:
        - kind: GraphNodeKind for the change node itself
        - entity_ref: canonical node entity_ref
        - config_kind: resource kind when kind is CONFIGURATION (e.g. 'DestinationRule')
        - target_name: underlying object/resource name when identifiable
    """
    norm_target = normalize_target(raw_target)
    candidate = norm_target.normalized if not norm_target.is_missing else None

    if candidate is not None and _parse_resource_ref(candidate) is None and asset_path is not None:
        norm_asset = normalize_target(asset_path)
        if norm_asset.was_transformed and norm_asset.normalized is not None:
            candidate = norm_asset.normalized
    elif candidate is None and asset_path is not None:
        norm_asset = normalize_target(asset_path)
        if not norm_asset.is_missing and norm_asset.normalized is not None:
            candidate = norm_asset.normalized

    if candidate is None or _is_unknown_token(candidate):
        return GraphNodeKind.UNKNOWN, "unknown", None, None

    parsed_res = _parse_resource_ref(candidate)
    if parsed_res is not None:
        res_kind, res_name = parsed_res
        if _is_unknown_token(res_name):
            return GraphNodeKind.UNKNOWN, "unknown", None, None
        if res_kind in _CONFIG_RESOURCE_KINDS:
            return GraphNodeKind.CONFIGURATION, f"{res_kind}/{res_name}", res_kind, res_name
        if res_kind in _WORKLOAD_RESOURCE_KINDS:
            return GraphNodeKind.WORKLOAD, res_name, None, res_name
        if res_kind in _REPLICA_RESOURCE_KINDS:
            return GraphNodeKind.REPLICA, res_name, None, res_name
        if res_kind in _SERVICE_RESOURCE_KINDS:
            return GraphNodeKind.SERVICE, res_name, None, res_name
        return GraphNodeKind.CONFIGURATION, f"{res_kind}/{res_name}", res_kind, res_name

    if source is ChangeSource.FEATURE_FLAG:
        return GraphNodeKind.CONFIGURATION, f"FeatureFlag/{candidate}", "FeatureFlag", candidate

    if source is ChangeSource.GITOPS:
        return GraphNodeKind.CONFIGURATION, f"Application/{candidate}", "Application", candidate

    return GraphNodeKind.CONFIGURATION, candidate, None, candidate


def build_dependency_graph(
    bundle: EvidenceBundle,
    *,
    spans: Sequence[tuple[str, SpanRecord]] = (),
    metrics: Sequence[tuple[str, MetricSeries]] = (),
    logs: Sequence[tuple[str, LogRecord]] = (),
    changes: Sequence[tuple[str, ChangeRecord]] = (),
    telemetry: GraphTelemetryInputs | None = None,
    expected_scope: Scope | None = None,
) -> DependencyGraph:
    """Build a deterministic, evidence-backed DependencyGraph.

    Can be invoked with an `EvidenceBundle` alone (`build_dependency_graph(bundle)`)
    or enriched with raw `(ev_ref_id, record)` pairs for spans, metrics, logs,
    and configuration changes plus an optional `expected_scope`.
    """
    if not isinstance(bundle, EvidenceBundle):
        raise TypeError(f"bundle must be EvidenceBundle, got {type(bundle).__name__}")
    if expected_scope is not None and not isinstance(expected_scope, Scope):
        raise TypeError(
            f"expected_scope must be Scope or None, got {type(expected_scope).__name__}"
        )
    if telemetry is not None and not isinstance(telemetry, GraphTelemetryInputs):
        raise TypeError(
            f"telemetry must be GraphTelemetryInputs or None, got {type(telemetry).__name__}"
        )

    span_pairs = _validate_pair_sequence(spans, name="spans", record_type=SpanRecord)
    metric_pairs = _validate_pair_sequence(metrics, name="metrics", record_type=MetricSeries)
    log_pairs = _validate_pair_sequence(logs, name="logs", record_type=LogRecord)
    change_pairs = _validate_pair_sequence(changes, name="changes", record_type=ChangeRecord)

    if telemetry is not None:
        span_pairs = (
            *span_pairs,
            *_validate_pair_sequence(
                telemetry.spans, name="telemetry.spans", record_type=SpanRecord
            ),
        )
        metric_pairs = (
            *metric_pairs,
            *_validate_pair_sequence(
                telemetry.metrics, name="telemetry.metrics", record_type=MetricSeries
            ),
        )
        log_pairs = (
            *log_pairs,
            *_validate_pair_sequence(telemetry.logs, name="telemetry.logs", record_type=LogRecord),
        )
        change_pairs = (
            *change_pairs,
            *_validate_pair_sequence(
                telemetry.changes, name="telemetry.changes", record_type=ChangeRecord
            ),
        )

    expected_run_id = bundle.run_id
    expected_env = _clean_str(expected_scope.environment) if expected_scope is not None else None
    expected_cluster = _clean_str(expected_scope.cluster) if expected_scope is not None else None

    # Index valid run-scoped EvidenceRefs from the bundle.
    ev_by_id: dict[str, EvidenceRef] = {}
    for ev_ref in bundle.evidence:
        if _ev_ref_conflicts_scope(
            ev_ref,
            expected_run_id=expected_run_id,
            expected_env=expected_env,
            expected_cluster=expected_cluster,
        ):
            continue
        ev_by_id[ev_ref.id] = ev_ref

    valid_ref_ids: set[str] = set(ev_by_id.keys())

    # Pre-scan raw records for run_id / scope conflicts so rejection is
    # completely order-independent even if an ev_ref_id appears multiple times.
    rejected_ref_ids: set[str] = set()
    for ev_ref_id, span in span_pairs:
        if ev_ref_id in valid_ref_ids:
            attrs = span.attributes if isinstance(span.attributes, Mapping) else {}
            if _metadata_conflicts_scope(
                attrs,
                expected_run_id=expected_run_id,
                expected_env=expected_env,
                expected_cluster=expected_cluster,
            ):
                rejected_ref_ids.add(ev_ref_id)
    for ev_ref_id, series in metric_pairs:
        if ev_ref_id in valid_ref_ids:
            labels = series.labels if isinstance(series.labels, Mapping) else {}
            if _metadata_conflicts_scope(
                labels,
                expected_run_id=expected_run_id,
                expected_env=expected_env,
                expected_cluster=expected_cluster,
            ):
                rejected_ref_ids.add(ev_ref_id)
    for ev_ref_id, log in log_pairs:
        if ev_ref_id in valid_ref_ids:
            attrs = log.attributes if isinstance(log.attributes, Mapping) else {}
            if log.run_id != expected_run_id or _metadata_conflicts_scope(
                attrs,
                expected_run_id=expected_run_id,
                expected_env=expected_env,
                expected_cluster=expected_cluster,
            ):
                rejected_ref_ids.add(ev_ref_id)
    for ev_ref_id, change in change_pairs:
        if ev_ref_id in valid_ref_ids and change.run_id != expected_run_id:
            rejected_ref_ids.add(ev_ref_id)

    effective_valid_refs: set[str] = valid_ref_ids - rejected_ref_ids
    covered_ref_ids: set[str] = set()

    nodes: dict[tuple[GraphNodeKind, str], _NodeAccumulator] = {}
    edges: dict[tuple[str, str, GraphEdgeRelation, GraphEdgeBasis], _EdgeAccumulator] = {}

    def _add_node(
        kind: GraphNodeKind,
        entity_ref: str,
        *,
        label: str | None = None,
        ev_refs: Sequence[str] = (),
        service: str | None = None,
        namespace: str | None = None,
    ) -> str:
        key = (kind, entity_ref)
        acc = nodes.get(key)
        if acc is None:
            acc = _NodeAccumulator(kind=kind, entity_ref=entity_ref, label=label or entity_ref)
            nodes[key] = acc
        for ref_id in ev_refs:
            if ref_id in effective_valid_refs:
                acc.evidence_refs.add(ref_id)
        if service is not None and not _is_unknown_token(service):
            acc.services.add(service)
        if namespace is not None and not _is_unknown_token(namespace):
            acc.namespaces.add(namespace)
        return canonical_node_id(kind, entity_ref)

    def _add_edge(
        source_id: str,
        target_id: str,
        relation: GraphEdgeRelation,
        basis: GraphEdgeBasis,
        *,
        ev_refs: Sequence[str] = (),
    ) -> None:
        if source_id == target_id:
            return
        valid_edge_refs = [ref_id for ref_id in ev_refs if ref_id in effective_valid_refs]
        if not valid_edge_refs:
            return
        key = (source_id, target_id, relation, basis)
        acc = edges.get(key)
        if acc is None:
            acc = _EdgeAccumulator(
                source_id=source_id,
                target_id=target_id,
                relation=relation,
                basis=basis,
            )
            edges[key] = acc
        acc.evidence_refs.update(valid_edge_refs)

    # ------------------------------------------------------------------
    # Pass 1A: Raw SpanRecords
    # ------------------------------------------------------------------
    admitted_spans: list[tuple[str, SpanRecord]] = []
    for ev_ref_id, span in span_pairs:
        if ev_ref_id not in effective_valid_refs:
            continue
        covered_ref_ids.add(ev_ref_id)
        admitted_spans.append((ev_ref_id, span))

    spans_by_trace: dict[str, dict[str, list[tuple[str, SpanRecord]]]] = {}
    for ev_ref_id, span in admitted_spans:
        attrs = span.attributes if isinstance(span.attributes, Mapping) else {}
        svc = _clean_str(span.service)
        ns = _extract_namespace(attrs)
        kind_upper = (span.kind or "").strip().upper()

        if svc is None or _is_unknown_token(svc):
            svc_node_id: str | None = None
            _add_node(GraphNodeKind.UNKNOWN, "unknown", ev_refs=(ev_ref_id,))
        else:
            svc_node_id = _add_node(
                GraphNodeKind.SERVICE,
                svc,
                ev_refs=(ev_ref_id,),
                service=svc,
                namespace=ns,
            )

        workload = (
            _clean_str(attrs.get("k8s.deployment.name"))
            or _clean_str(attrs.get("k8s.workload.name"))
            or _clean_str(attrs.get("deployment"))
            or _clean_str(attrs.get("workload"))
        )
        wl_node_id: str | None = None
        if workload is not None and not _is_unknown_token(workload):
            wl_node_id = _add_node(
                GraphNodeKind.WORKLOAD,
                workload,
                ev_refs=(ev_ref_id,),
                service=svc if svc_node_id is not None else None,
                namespace=ns,
            )
            if svc_node_id is not None:
                _add_edge(
                    svc_node_id,
                    wl_node_id,
                    GraphEdgeRelation.CONTAINS,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )

        pod = _clean_str(attrs.get("k8s.pod.name")) or _clean_str(attrs.get("pod"))
        if pod is not None and not _is_unknown_token(pod):
            pod_node_id = _add_node(
                GraphNodeKind.REPLICA,
                pod,
                ev_refs=(ev_ref_id,),
                service=svc if svc_node_id is not None else None,
                namespace=ns,
            )
            if wl_node_id is not None:
                _add_edge(
                    wl_node_id,
                    pod_node_id,
                    GraphEdgeRelation.CONTAINS,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )
            elif svc_node_id is not None:
                _add_edge(
                    svc_node_id,
                    pod_node_id,
                    GraphEdgeRelation.CONTAINS,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )

        route = _clean_str(attrs.get("http.route")) or _clean_str(attrs.get("route"))
        if route is not None and not _is_unknown_token(route):
            route_node_id = _add_node(GraphNodeKind.ROUTE, route, ev_refs=(ev_ref_id,))
            if svc_node_id is not None and kind_upper not in ("CLIENT", "PRODUCER"):
                _add_edge(
                    route_node_id,
                    svc_node_id,
                    GraphEdgeRelation.ROUTES_TO,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )

        # Client spans with explicit remote target (server.address / peer.service / upstream_cluster).
        if kind_upper == "CLIENT" and svc_node_id is not None:
            upstream_parsed = _parse_envoy_cluster(attrs.get("upstream_cluster"))
            target_parsed = (
                _parse_k8s_service_target(attrs.get("server.address"))
                or _parse_k8s_service_target(attrs.get("peer.service"))
                or (
                    (upstream_parsed[0], upstream_parsed[1])
                    if upstream_parsed is not None
                    else None
                )
            )
            if target_parsed is not None:
                target_svc, target_ns = target_parsed
                if target_ns is None and upstream_parsed is not None and upstream_parsed[0] == target_svc:
                    target_ns = upstream_parsed[1]
                if not _is_unknown_token(target_svc) and target_svc != svc:
                    target_node_id = _add_node(
                        GraphNodeKind.SERVICE,
                        target_svc,
                        ev_refs=(ev_ref_id,),
                        service=target_svc,
                        namespace=target_ns,
                    )
                    _add_edge(
                        svc_node_id,
                        target_node_id,
                        GraphEdgeRelation.CALLS,
                        GraphEdgeBasis.OBSERVED,
                        ev_refs=(ev_ref_id,),
                    )

        tid = _clean_str(span.trace_id)
        sid = _clean_str(span.span_id)
        if tid is not None and sid is not None:
            spans_by_trace.setdefault(tid, {}).setdefault(sid, []).append((ev_ref_id, span))

    # Intra-trace parent-child span CALLS edges (never cross-trace, never fabricated for orphans).
    for trace_spans in spans_by_trace.values():
        for child_entries in trace_spans.values():
            for child_ev_id, child_span in child_entries:
                parent_sid = _clean_str(child_span.parent_span_id)
                if parent_sid is None or parent_sid not in trace_spans:
                    continue
                child_svc = _clean_str(child_span.service)
                if child_svc is None or _is_unknown_token(child_svc):
                    continue
                child_node_id = canonical_node_id(GraphNodeKind.SERVICE, child_svc)
                for parent_ev_id, parent_span in trace_spans[parent_sid]:
                    parent_svc = _clean_str(parent_span.service)
                    if parent_svc is None or _is_unknown_token(parent_svc):
                        continue
                    if parent_svc == child_svc:
                        continue
                    parent_node_id = canonical_node_id(GraphNodeKind.SERVICE, parent_svc)
                    _add_edge(
                        parent_node_id,
                        child_node_id,
                        GraphEdgeRelation.CALLS,
                        GraphEdgeBasis.OBSERVED,
                        ev_refs=(parent_ev_id, child_ev_id),
                    )

    # ------------------------------------------------------------------
    # Pass 1B: Raw MetricSeries
    # ------------------------------------------------------------------
    for ev_ref_id, series in metric_pairs:
        if ev_ref_id not in effective_valid_refs:
            continue
        labels = series.labels if isinstance(series.labels, Mapping) else {}
        covered_ref_ids.add(ev_ref_id)

        ns = _extract_namespace(labels)
        svc = _clean_str(labels.get("service"))
        dest_svc = _clean_str(labels.get("destination_service"))
        src_svc = _clean_str(labels.get("source_service"))
        src_label = _clean_str(labels.get("source"))
        workload = (
            _clean_str(labels.get("deployment"))
            or _clean_str(labels.get("workload"))
            or _clean_str(labels.get("rollout"))
        )
        src_workload = _clean_str(labels.get("source_workload"))
        pod = _clean_str(labels.get("pod")) or _clean_str(labels.get("k8s.pod.name"))
        route = (
            _clean_str(labels.get("http.route"))
            or _clean_str(labels.get("http_route"))
            or _clean_str(labels.get("route"))
        )
        envoy_target = _parse_envoy_cluster(labels.get("cluster"))
        app_label = _clean_str(labels.get("app"))

        any_known_entity = False

        svc_node_id: str | None = None
        if svc is not None and not _is_unknown_token(svc):
            svc_node_id = _add_node(
                GraphNodeKind.SERVICE,
                svc,
                ev_refs=(ev_ref_id,),
                service=svc,
                namespace=ns,
            )
            any_known_entity = True

        dest_node_id: str | None = None
        if dest_svc is not None and not _is_unknown_token(dest_svc):
            dest_ns = _clean_str(labels.get("destination_service_namespace"))
            dest_node_id = _add_node(
                GraphNodeKind.SERVICE,
                dest_svc,
                ev_refs=(ev_ref_id,),
                service=dest_svc,
                namespace=dest_ns,
            )
            any_known_entity = True

        envoy_target_node_id: str | None = None
        if envoy_target is not None:
            e_svc, e_ns = envoy_target
            envoy_target_node_id = _add_node(
                GraphNodeKind.SERVICE,
                e_svc,
                ev_refs=(ev_ref_id,),
                service=e_svc,
                namespace=e_ns,
            )
            any_known_entity = True

        wl_node_id: str | None = None
        if workload is not None and not _is_unknown_token(workload):
            wl_node_id = _add_node(
                GraphNodeKind.WORKLOAD,
                workload,
                ev_refs=(ev_ref_id,),
                service=svc if svc_node_id is not None else None,
                namespace=ns,
            )
            any_known_entity = True
            if svc_node_id is not None:
                _add_edge(
                    svc_node_id,
                    wl_node_id,
                    GraphEdgeRelation.CONTAINS,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )

        src_wl_node_id: str | None = None
        if src_workload is not None and not _is_unknown_token(src_workload):
            src_wl_node_id = _add_node(
                GraphNodeKind.WORKLOAD,
                src_workload,
                ev_refs=(ev_ref_id,),
                namespace=ns,
            )
            any_known_entity = True

        if pod is not None and not _is_unknown_token(pod):
            pod_node_id = _add_node(
                GraphNodeKind.REPLICA,
                pod,
                ev_refs=(ev_ref_id,),
                service=svc if svc_node_id is not None else None,
                namespace=ns,
            )
            any_known_entity = True
            if wl_node_id is not None:
                _add_edge(
                    wl_node_id,
                    pod_node_id,
                    GraphEdgeRelation.CONTAINS,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )
            elif svc_node_id is not None:
                _add_edge(
                    svc_node_id,
                    pod_node_id,
                    GraphEdgeRelation.CONTAINS,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )

        if route is not None and not _is_unknown_token(route):
            route_node_id = _add_node(GraphNodeKind.ROUTE, route, ev_refs=(ev_ref_id,))
            any_known_entity = True
            target_for_route = svc_node_id or dest_node_id
            if target_for_route is not None:
                _add_edge(
                    route_node_id,
                    target_for_route,
                    GraphEdgeRelation.ROUTES_TO,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )

        if app_label is not None and not _is_unknown_token(app_label):
            if series.name.startswith("argocd_"):
                _add_node(
                    GraphNodeKind.CONFIGURATION,
                    f"Application/{app_label}",
                    ev_refs=(ev_ref_id,),
                    namespace=ns,
                )
                any_known_entity = True

        # Directional service-to-service metrics (INFERRED; subsumed if OBSERVED exists).
        if src_svc is not None and not _is_unknown_token(src_svc):
            src_svc_node_id = _add_node(
                GraphNodeKind.SERVICE,
                src_svc,
                ev_refs=(ev_ref_id,),
                service=src_svc,
                namespace=ns,
            )
            any_known_entity = True
            dst_id = dest_node_id or svc_node_id
            if dst_id is not None and dst_id != src_svc_node_id:
                _add_edge(
                    src_svc_node_id,
                    dst_id,
                    GraphEdgeRelation.CALLS,
                    GraphEdgeBasis.INFERRED,
                    ev_refs=(ev_ref_id,),
                )
        elif (
            src_label is not None
            and not _is_unknown_token(src_label)
            and svc_node_id is not None
            and series.name.startswith(_DIRECTIONAL_REQUEST_METRIC_PREFIXES)
        ):
            src_node_id = _add_node(
                GraphNodeKind.SERVICE,
                src_label,
                ev_refs=(ev_ref_id,),
                service=src_label,
            )
            any_known_entity = True
            if src_label != svc:
                _add_edge(
                    src_node_id,
                    svc_node_id,
                    GraphEdgeRelation.CALLS,
                    GraphEdgeBasis.INFERRED,
                    ev_refs=(ev_ref_id,),
                )

        # Directional workload-to-upstream-service mesh metrics (DEPENDS_ON, INFERRED).
        if src_wl_node_id is not None and dest_node_id is not None and src_workload != dest_svc:
            _add_edge(
                src_wl_node_id,
                dest_node_id,
                GraphEdgeRelation.DEPENDS_ON,
                GraphEdgeBasis.INFERRED,
                ev_refs=(ev_ref_id,),
            )
        if (
            wl_node_id is not None
            and envoy_target_node_id is not None
            and envoy_target is not None
            and workload != envoy_target[0]
        ):
            _add_edge(
                wl_node_id,
                envoy_target_node_id,
                GraphEdgeRelation.DEPENDS_ON,
                GraphEdgeBasis.INFERRED,
                ev_refs=(ev_ref_id,),
            )

        if not any_known_entity:
            unknown_ref = _clean_str(series.name) or "unknown"
            _add_node(GraphNodeKind.UNKNOWN, unknown_ref, ev_refs=(ev_ref_id,))

    # ------------------------------------------------------------------
    # Pass 1C: Raw LogRecords
    # ------------------------------------------------------------------
    for ev_ref_id, log in log_pairs:
        if ev_ref_id not in effective_valid_refs:
            continue
        attrs = log.attributes if isinstance(log.attributes, Mapping) else {}
        covered_ref_ids.add(ev_ref_id)

        ns = _extract_namespace(attrs)
        svc = _clean_str(attrs.get("service"))
        workload = (
            _clean_str(attrs.get("k8s.deployment.name"))
            or _clean_str(attrs.get("deployment"))
            or _clean_str(attrs.get("workload"))
        )
        pod = _clean_str(attrs.get("k8s.pod.name")) or _clean_str(attrs.get("pod"))
        route = _clean_str(attrs.get("http.route")) or _clean_str(attrs.get("route"))
        upstream_parsed = _parse_envoy_cluster(attrs.get("upstream_cluster"))

        any_known_entity = False

        svc_node_id = None
        if svc is not None and not _is_unknown_token(svc):
            svc_node_id = _add_node(
                GraphNodeKind.SERVICE,
                svc,
                ev_refs=(ev_ref_id,),
                service=svc,
                namespace=ns,
            )
            any_known_entity = True

        wl_node_id = None
        if workload is not None and not _is_unknown_token(workload):
            wl_node_id = _add_node(
                GraphNodeKind.WORKLOAD,
                workload,
                ev_refs=(ev_ref_id,),
                service=svc if svc_node_id is not None else None,
                namespace=ns,
            )
            any_known_entity = True
            if svc_node_id is not None:
                _add_edge(
                    svc_node_id,
                    wl_node_id,
                    GraphEdgeRelation.CONTAINS,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )

        if pod is not None and not _is_unknown_token(pod):
            pod_node_id = _add_node(
                GraphNodeKind.REPLICA,
                pod,
                ev_refs=(ev_ref_id,),
                service=svc if svc_node_id is not None else None,
                namespace=ns,
            )
            any_known_entity = True
            if wl_node_id is not None:
                _add_edge(
                    wl_node_id,
                    pod_node_id,
                    GraphEdgeRelation.CONTAINS,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )
            elif svc_node_id is not None:
                _add_edge(
                    svc_node_id,
                    pod_node_id,
                    GraphEdgeRelation.CONTAINS,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )

        if route is not None and not _is_unknown_token(route):
            route_node_id = _add_node(GraphNodeKind.ROUTE, route, ev_refs=(ev_ref_id,))
            any_known_entity = True
            if svc_node_id is not None:
                _add_edge(
                    route_node_id,
                    svc_node_id,
                    GraphEdgeRelation.ROUTES_TO,
                    GraphEdgeBasis.OBSERVED,
                    ev_refs=(ev_ref_id,),
                )

        if upstream_parsed is not None:
            up_svc, up_ns = upstream_parsed
            up_node_id = _add_node(
                GraphNodeKind.SERVICE,
                up_svc,
                ev_refs=(ev_ref_id,),
                service=up_svc,
                namespace=up_ns,
            )
            any_known_entity = True
            if svc_node_id is not None and up_svc != svc:
                _add_edge(
                    svc_node_id,
                    up_node_id,
                    GraphEdgeRelation.DEPENDS_ON,
                    GraphEdgeBasis.INFERRED,
                    ev_refs=(ev_ref_id,),
                )

        if not any_known_entity:
            _add_node(GraphNodeKind.UNKNOWN, "unknown", ev_refs=(ev_ref_id,))

    # ------------------------------------------------------------------
    # Pass 1D: Bundle-only fallback for uncovered non-change EvidenceRefs
    # ------------------------------------------------------------------
    uncovered_change_refs: list[EvidenceRef] = []
    span_ev_service_map: dict[str, str] = {}

    for ev_ref in bundle.evidence:
        if ev_ref.id not in effective_valid_refs:
            continue
        if ev_ref.kind in (EvidenceKind.CHANGE, EvidenceKind.CONTROLLER):
            if ev_ref.id not in covered_ref_ids:
                uncovered_change_refs.append(ev_ref)
            continue
        if ev_ref.id in covered_ref_ids:
            continue

        norm = normalize_target(ev_ref.entity_ref)
        raw_entity = norm.normalized if not norm.is_missing else None
        if raw_entity is None or _is_unknown_token(raw_entity):
            _add_node(GraphNodeKind.UNKNOWN, "unknown", ev_refs=(ev_ref.id,))
            continue

        envoy_parsed = _parse_envoy_cluster(raw_entity)
        if envoy_parsed is not None:
            e_svc, e_ns = envoy_parsed
            _add_node(
                GraphNodeKind.SERVICE,
                e_svc,
                ev_refs=(ev_ref.id,),
                service=e_svc,
                namespace=e_ns,
            )
            continue

        res_parsed = _parse_resource_ref(raw_entity)
        if res_parsed is not None:
            res_kind, res_name = res_parsed
            if res_kind in _CONFIG_RESOURCE_KINDS:
                _add_node(
                    GraphNodeKind.CONFIGURATION,
                    f"{res_kind}/{res_name}",
                    ev_refs=(ev_ref.id,),
                )
            elif res_kind in _WORKLOAD_RESOURCE_KINDS:
                _add_node(GraphNodeKind.WORKLOAD, res_name, ev_refs=(ev_ref.id,))
            elif res_kind in _REPLICA_RESOURCE_KINDS:
                _add_node(GraphNodeKind.REPLICA, res_name, ev_refs=(ev_ref.id,))
            elif res_kind in _SERVICE_RESOURCE_KINDS:
                _add_node(GraphNodeKind.SERVICE, res_name, ev_refs=(ev_ref.id,), service=res_name)
            else:
                _add_node(GraphNodeKind.UNKNOWN, raw_entity, ev_refs=(ev_ref.id,))
            continue

        if raw_entity.startswith("/"):
            _add_node(GraphNodeKind.ROUTE, raw_entity, ev_refs=(ev_ref.id,))
            continue

        if ev_ref.kind in (EvidenceKind.SPAN, EvidenceKind.LOG, EvidenceKind.REQUEST):
            _add_node(
                GraphNodeKind.SERVICE,
                raw_entity,
                ev_refs=(ev_ref.id,),
                service=raw_entity,
            )
            if ev_ref.kind is EvidenceKind.SPAN:
                span_ev_service_map[ev_ref.id] = raw_entity
        elif ev_ref.kind is EvidenceKind.METRIC:
            if _DNS_LABEL_RE.match(raw_entity) is not None:
                _add_node(
                    GraphNodeKind.SERVICE,
                    raw_entity,
                    ev_refs=(ev_ref.id,),
                    service=raw_entity,
                )
            else:
                _add_node(GraphNodeKind.UNKNOWN, raw_entity, ev_refs=(ev_ref.id,))
        else:
            _add_node(GraphNodeKind.UNKNOWN, raw_entity, ev_refs=(ev_ref.id,))

    # Bundle-only exact parent-child span joins (when raw spans were not supplied).
    for join in bundle.joins:
        if join.method is not JoinMethod.EXACT:
            continue
        if "parent_span_id" not in join.matched_fields:
            continue
        if join.left_id in rejected_ref_ids or join.right_id in rejected_ref_ids:
            continue
        left_svc = span_ev_service_map.get(join.left_id)
        right_svc = span_ev_service_map.get(join.right_id)
        if (
            left_svc is not None
            and right_svc is not None
            and left_svc != right_svc
        ):
            _add_edge(
                canonical_node_id(GraphNodeKind.SERVICE, left_svc),
                canonical_node_id(GraphNodeKind.SERVICE, right_svc),
                GraphEdgeRelation.CALLS,
                GraphEdgeBasis.OBSERVED,
                ev_refs=(join.left_id, join.right_id),
            )

    # Preserve declared bundle.affected_routes without fabricating ROUTES_TO edges.
    for route in bundle.affected_routes:
        cleaned_route = _clean_str(route)
        if cleaned_route is not None and not _is_unknown_token(cleaned_route):
            _add_node(GraphNodeKind.ROUTE, cleaned_route)

    # ------------------------------------------------------------------
    # Pass 2: Configuration changes & DECLARED CONFIGURES edges
    # Snapshot observed services & workloads first for order independence.
    # ------------------------------------------------------------------
    observed_services: frozenset[str] = frozenset(
        entity_ref for (kind, entity_ref) in nodes if kind is GraphNodeKind.SERVICE
    )
    observed_workloads: frozenset[str] = frozenset(
        entity_ref for (kind, entity_ref) in nodes if kind is GraphNodeKind.WORKLOAD
    )

    def _apply_change_entry(
        ev_ref_id: str,
        raw_target: str | None,
        *,
        asset_path: str | None = None,
        source: ChangeSource | None = None,
    ) -> None:
        node_kind, entity_ref, config_kind, target_name = _classify_change_target(
            raw_target,
            asset_path=asset_path,
            source=source,
        )
        if node_kind is GraphNodeKind.UNKNOWN:
            _add_node(GraphNodeKind.UNKNOWN, entity_ref, ev_refs=(ev_ref_id,))
            return
        if node_kind is GraphNodeKind.SERVICE:
            _add_node(GraphNodeKind.SERVICE, entity_ref, ev_refs=(ev_ref_id,), service=entity_ref)
            return
        if node_kind is GraphNodeKind.WORKLOAD:
            _add_node(GraphNodeKind.WORKLOAD, entity_ref, ev_refs=(ev_ref_id,))
            return
        if node_kind is GraphNodeKind.REPLICA:
            _add_node(GraphNodeKind.REPLICA, entity_ref, ev_refs=(ev_ref_id,))
            return

        # node_kind is GraphNodeKind.CONFIGURATION
        target_node_id: str | None = None
        target_service_label: str | None = None

        if target_name is not None and not _is_unknown_token(target_name):
            if target_name in observed_services:
                target_node_id = canonical_node_id(GraphNodeKind.SERVICE, target_name)
                target_service_label = target_name
            elif target_name in observed_workloads:
                target_node_id = canonical_node_id(GraphNodeKind.WORKLOAD, target_name)
            elif config_kind == "DestinationRule" and _DNS_LABEL_RE.match(target_name) is not None:
                # DestinationRule/<svc> declares a traffic policy targeting service <svc>.
                target_node_id = _add_node(
                    GraphNodeKind.SERVICE,
                    target_name,
                    ev_refs=(ev_ref_id,),
                    service=target_name,
                )
                target_service_label = target_name

        cfg_node_id = _add_node(
            GraphNodeKind.CONFIGURATION,
            entity_ref,
            ev_refs=(ev_ref_id,),
            service=target_service_label,
        )
        if target_node_id is not None:
            _add_edge(
                cfg_node_id,
                target_node_id,
                GraphEdgeRelation.CONFIGURES,
                GraphEdgeBasis.DECLARED,
                ev_refs=(ev_ref_id,),
            )

    admitted_change_ref_ids: set[str] = set()
    for ev_ref_id, change in change_pairs:
        if ev_ref_id not in effective_valid_refs:
            continue
        admitted_change_ref_ids.add(ev_ref_id)
        covered_ref_ids.add(ev_ref_id)
        _apply_change_entry(
            ev_ref_id,
            change.target,
            asset_path=change.asset_path,
            source=change.source,
        )

    for ev_ref in uncovered_change_refs:
        if ev_ref.id in admitted_change_ref_ids or ev_ref.id not in effective_valid_refs:
            continue
        _apply_change_entry(ev_ref.id, ev_ref.entity_ref)

    # ------------------------------------------------------------------
    # Pass 3: Subsumption, invariant enforcement, and canonical sorting
    # ------------------------------------------------------------------
    # Drop nodes that lost all backing (except declared affected_routes
    # which intentionally allow empty evidence_refs).
    final_nodes: list[GraphNode] = []
    final_node_ids: set[str] = set()
    affected_route_set = {
        r for route in bundle.affected_routes if (r := _clean_str(route)) is not None
    }

    for (kind, entity_ref), acc in nodes.items():
        clean_refs = tuple(sorted(acc.evidence_refs & effective_valid_refs))
        if not clean_refs and not (kind is GraphNodeKind.ROUTE and entity_ref in affected_route_set):
            continue
        node_id = canonical_node_id(kind, entity_ref)
        resolved_service = (
            next(iter(acc.services)) if len(acc.services) == 1 else None
        )
        resolved_namespace = (
            next(iter(acc.namespaces)) if len(acc.namespaces) == 1 else None
        )
        final_nodes.append(
            GraphNode(
                id=node_id,
                kind=kind,
                entity_ref=entity_ref,
                label=acc.label,
                evidence_refs=clean_refs,
                service=resolved_service,
                namespace=resolved_namespace,
            )
        )
        final_node_ids.add(node_id)

    final_nodes.sort(key=lambda n: (n.kind.value, n.entity_ref, n.id))

    # Determine directly OBSERVED CALLS pairs so weaker INFERRED duplicates are withheld.
    observed_calls_pairs: set[tuple[str, str]] = {
        (acc.source_id, acc.target_id)
        for acc in edges.values()
        if (
            acc.relation is GraphEdgeRelation.CALLS
            and acc.basis is GraphEdgeBasis.OBSERVED
            and acc.source_id in final_node_ids
            and acc.target_id in final_node_ids
            and bool(acc.evidence_refs & effective_valid_refs)
        )
    }

    final_edges: list[GraphEdge] = []
    for acc in edges.values():
        if acc.source_id not in final_node_ids or acc.target_id not in final_node_ids:
            continue
        if (
            acc.basis is GraphEdgeBasis.INFERRED
            and acc.relation in (GraphEdgeRelation.CALLS, GraphEdgeRelation.DEPENDS_ON)
            and (acc.source_id, acc.target_id) in observed_calls_pairs
        ):
            continue
        clean_refs = tuple(sorted(acc.evidence_refs & effective_valid_refs))
        if not clean_refs:
            continue
        edge_id = canonical_edge_id(acc.source_id, acc.target_id, acc.relation, acc.basis)
        final_edges.append(
            GraphEdge(
                id=edge_id,
                source_id=acc.source_id,
                target_id=acc.target_id,
                relation=acc.relation,
                basis=acc.basis,
                evidence_refs=clean_refs,
            )
        )

    final_edges.sort(
        key=lambda e: (e.source_id, e.target_id, e.relation.value, e.basis.value, e.id)
    )

    return DependencyGraph(nodes=tuple(final_nodes), edges=tuple(final_edges))
