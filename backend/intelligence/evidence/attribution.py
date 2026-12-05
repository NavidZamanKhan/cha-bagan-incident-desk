"""Deterministic Causal Attribution Engine (Increment 2 — Step 4).

Implements ``attribute(bundle, changes, precedents, context) -> Attribution``
conforming to ``backend.contracts.pipeline.AttributeFn`` using only pure Python
stdlib, ``backend.contracts.*``, and
``backend.intelligence.evidence.target_normalizer``.

Design invariants:
- Zero I/O, zero adapter imports, zero randomness, zero wall-clock calls.
- Non-probabilistic deterministic ordinal ranking (never calibrated probabilities).
- Conservative change eligibility: excludes READ_ONLY, UNKNOWN, RECONCILIATION
  (context only; never an independent root mutation), no-ops, and incomplete
  field deltas.
- Preserves distinct field-level changes as separate ``FieldFinding`` records.
- Distinguishes ``committed_at``, ``merged_at``, ``synced_at``, and
  ``observed_at``; never treats Git authoring time as verified application time.
- Never automatically returns ``AttributionDecision.CONFIRMED``.
- Guarantees every cited ``EvidenceRef`` ID resolves in ``bundle.evidence``
  and belongs to ``bundle.run_id``.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any

from backend.contracts.common import RunContext, Scope
from backend.contracts.enums import (
    AttributionDecision,
    ChangeEffectKind,
    ChangeSource,
    EvidenceKind,
    GraphEdgeBasis,
    JoinMethod,
)
from backend.contracts.models import (
    Attribution,
    CandidateSet,
    CauseCandidate,
    ChangeRecord,
    Contradiction,
    Correction,
    DependencyGraph,
    EvidenceBundle,
    EvidenceGap,
    EvidenceJoin,
    EvidenceRef,
    FieldFinding,
    GraphEdge,
    GraphNode,
    Precedents,
    RankingFeature,
)
from backend.contracts.validation import (
    canonical_payload_digest,
    is_causal_change_candidate,
)
from backend.intelligence.evidence.target_normalizer import (
    NormalizedTimestamp,
    TimestampStatus,
    normalize_target,
    normalize_timestamp,
)

RANKING_VERSION = "ordinal-v1"
RANKING_BASIS = (
    "deterministic_ordinal_feature_sum "
    "(non-probabilistic relative ranking; uncalibrated and not a probability)"
)

_TELEMETRY_KINDS = frozenset(
    {
        EvidenceKind.REQUEST,
        EvidenceKind.METRIC,
        EvidenceKind.LOG,
        EvidenceKind.SPAN,
    }
)

_UNAPPLIED_RECONCILIATION_OPS = frozenset(
    {"sync-skipped", "skipped", "failed", "error", "aborted"}
)
_UNAPPLIED_RECONCILIATION_TOKENS = ("skip", "fail", "error", "abort")

_BLOCKING_GAP_CODES = frozenset(
    {
        "INVALID_WINDOW",
        "RUN_ID_MISMATCH",
        "TELEMETRY_UNAVAILABLE",
        "REQUIRED_TELEMETRY_MISSING",
        "EVIDENCE_UNAVAILABLE",
        "INSUFFICIENT_EVIDENCE",
        "CHANGE_HISTORY_UNAVAILABLE",
        "CROSS_RUN_CONTAMINATION",
        "EVIDENCE_CORRUPTED",
    }
)

_FAULT_METRIC_TOKENS = (
    "overflow",
    "circuit_breaker",
    "cx_open",
    "error",
    "ejection",
    "retry",
    "rate_limit",
    "restart",
    "drop",
    "timeout",
    "fail",
    "5xx",
    "reject",
    "latency",
    "duration",
)

_HEALTH_METRIC_EXACT = frozenset(
    {
        "up",
        "kube_deployment_status_replicas_ready",
        "kube_pod_status_ready",
    }
)
_HEALTH_METRIC_TOKENS = (
    "replicas_ready",
    "status_ready",
    "healthy",
    "readiness",
    "liveness",
)

_HEALTHY_REF_TOKENS = (
    "healthy",
    "status_200",
    "200_ok",
    "ok_only",
    "ready",
)

_DURATION_RE = re.compile(
    r"^\s*(?P<num>[+-]?\d+(?:\.\d+)?)\s*(?P<unit>ms|s|m|h)?\s*$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Internal structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ParsedChange:
    record: ChangeRecord
    norm_entity: str
    target_service: str
    field_path: str
    change_ref: str
    ev_ref_ids: tuple[str, ...]
    committed: NormalizedTimestamp
    merged: NormalizedTimestamp
    synced: NormalizedTimestamp
    observed: NormalizedTimestamp
    application_dt: datetime | None
    application_stage: str | None
    lifecycle_dt: datetime | None
    lifecycle_stage: str | None
    invalid_timestamp_fields: tuple[tuple[str, str, TimestampStatus], ...]


@dataclass(frozen=True, slots=True)
class _ReconciliationContext:
    record: ChangeRecord
    norm_entity: str
    target_service: str
    ev_ref_ids: tuple[str, ...]
    is_unapplied: bool
    synced_dt: datetime | None
    synced_stage: str | None


@dataclass(frozen=True, slots=True)
class _GraphEvidence:
    connected: bool
    basis: GraphEdgeBasis | None
    hops: int | None
    related_services: frozenset[str]
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _EvaluatedCandidate:
    candidate: CauseCandidate
    has_supporting_telemetry: bool
    temporal_relation: str
    has_unapplied_reconciliation: bool
    application_verified: bool
    matched_precedent_ids: tuple[str, ...]
    contradiction_count: int
    healthy_counter_count: int
    telemetry_kinds: tuple[str, ...]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _entity_service(norm_entity: str) -> str:
    if "/" in norm_entity:
        return norm_entity.split("/", 1)[-1].strip()
    return norm_entity.strip()


def _parse_numeric_magnitude(raw: str | None) -> float | None:
    """Parse plain numbers or simple duration strings (ms/s/m/h) to comparable floats."""
    cleaned = _clean_str(raw)
    if cleaned is None:
        return None
    match = _DURATION_RE.match(cleaned)
    if match is None:
        return None
    num = float(match.group("num"))
    unit = (match.group("unit") or "").lower()
    if unit == "ms":
        return num / 1000.0
    if unit == "m":
        return num * 60.0
    if unit == "h":
        return num * 3600.0
    return num


_NEUTRAL_BASELINE_METRICS = frozenset(
    {
        "http_requests_total",
        "kube_deployment_spec_replicas",
    }
)


def _metric_name_of(ref: EvidenceRef) -> str | None:
    if ref.kind is not EvidenceKind.METRIC:
        return None
    if ref.query_ref is not None:
        sel = _clean_str(ref.query_ref.selector)
        if sel is not None:
            return sel
        param_name = _clean_str(ref.query_ref.parameters.get("metric_name"))
        if param_name is not None:
            return param_name
    return _clean_str(ref.source_ref)


def _is_health_metric(metric_name: str | None) -> bool:
    if metric_name is None:
        return False
    low = metric_name.lower()
    if low in _HEALTH_METRIC_EXACT:
        return True
    if any(tok in low for tok in _FAULT_METRIC_TOKENS):
        return False
    return any(tok in low for tok in _HEALTH_METRIC_TOKENS)


def _is_fault_metric(metric_name: str | None) -> bool:
    if metric_name is None:
        return False
    low = metric_name.lower()
    return any(tok in low for tok in _FAULT_METRIC_TOKENS)


def _is_unapplied_reconciliation(operation: str) -> bool:
    op = operation.strip().lower()
    if op in _UNAPPLIED_RECONCILIATION_OPS:
        return True
    return any(tok in op for tok in _UNAPPLIED_RECONCILIATION_TOKENS)


def _dedup_gaps(gaps: Sequence[EvidenceGap]) -> tuple[EvidenceGap, ...]:
    seen: set[tuple[str, str, str, tuple[str, ...]]] = set()
    ordered: list[EvidenceGap] = []
    for gap in gaps:
        key = (gap.code, gap.source, gap.detail, gap.related_refs)
        if key not in seen:
            seen.add(key)
            ordered.append(gap)
    ordered.sort(key=lambda g: (g.code, g.source, g.detail, g.related_refs))
    return tuple(ordered)


def _validate_inputs(
    bundle: EvidenceBundle,
    changes: Sequence[ChangeRecord],
    precedents: Precedents,
    context: RunContext,
) -> None:
    if not isinstance(bundle, EvidenceBundle):
        raise TypeError(f"bundle must be EvidenceBundle, got {type(bundle).__name__}")
    if isinstance(changes, (str, bytes)) or not isinstance(changes, Sequence):
        raise TypeError(f"changes must be a sequence of ChangeRecord, got {type(changes).__name__}")
    for idx, chg in enumerate(changes):
        if not isinstance(chg, ChangeRecord):
            raise TypeError(
                f"changes[{idx}] must be ChangeRecord, got {type(chg).__name__}"
            )
    if not isinstance(precedents, Precedents):
        raise TypeError(f"precedents must be Precedents, got {type(precedents).__name__}")
    if not isinstance(context, RunContext):
        raise TypeError(f"context must be RunContext, got {type(context).__name__}")


def _is_blocking_bundle_gap(gap: EvidenceGap) -> bool:
    if gap.code in _BLOCKING_GAP_CODES:
        return True
    if gap.code == "SCOPE_MISMATCH":
        if gap.source in {"correlator", "attribution", "bundle"}:
            return True
        if not gap.detail.startswith("Excluded "):
            return True
    return False


# ---------------------------------------------------------------------------
# Change classification & parsing
# ---------------------------------------------------------------------------


def _match_change_evidence_refs(
    rec: ChangeRecord,
    change_refs_by_source_ref: dict[str, tuple[str, ...]],
    valid_ref_ids: set[str],
) -> tuple[str, ...]:
    matched: set[str] = set()
    src = _clean_str(rec.source_ref)
    if src is not None and src in change_refs_by_source_ref:
        matched.update(change_refs_by_source_ref[src])
    if rec.id in valid_ref_ids:
        matched.add(rec.id)
    return tuple(sorted(matched))


def _parse_change_timestamps(
    rec: ChangeRecord,
) -> tuple[
    NormalizedTimestamp,
    NormalizedTimestamp,
    NormalizedTimestamp,
    NormalizedTimestamp,
    datetime | None,
    str | None,
    datetime | None,
    str | None,
    tuple[tuple[str, str, TimestampStatus], ...],
]:
    committed = normalize_timestamp(rec.committed_at)
    merged = normalize_timestamp(rec.merged_at)
    synced = normalize_timestamp(rec.synced_at)
    observed = normalize_timestamp(rec.observed_at)

    invalid_fields: list[tuple[str, str, TimestampStatus]] = []
    for name, raw, norm in (
        ("committed_at", rec.committed_at, committed),
        ("merged_at", rec.merged_at, merged),
        ("synced_at", rec.synced_at, synced),
        ("observed_at", rec.observed_at, observed),
    ):
        if _clean_str(raw) is not None and not norm.is_valid:
            invalid_fields.append((name, str(raw), norm.status))

    # Verified application timestamp: NEVER treat Git committed_at/merged_at as applied!
    application_dt: datetime | None = None
    application_stage: str | None = None
    if synced.is_valid and synced.utc_datetime is not None:
        application_dt = synced.utc_datetime
        application_stage = "synced_at"
    elif (
        rec.source in (ChangeSource.K8S_AUDIT, ChangeSource.FEATURE_FLAG)
        and observed.is_valid
        and observed.utc_datetime is not None
    ):
        application_dt = observed.utc_datetime
        application_stage = "observed_at"

    # Reference lifecycle timestamp (distinct from verified application time)
    if rec.source is ChangeSource.GIT:
        stage_order = (
            ("synced_at", synced),
            ("merged_at", merged),
            ("committed_at", committed),
            ("observed_at", observed),
        )
    elif rec.source is ChangeSource.GITOPS:
        stage_order = (
            ("synced_at", synced),
            ("observed_at", observed),
            ("merged_at", merged),
            ("committed_at", committed),
        )
    else:
        stage_order = (
            ("observed_at", observed),
            ("synced_at", synced),
            ("merged_at", merged),
            ("committed_at", committed),
        )

    lifecycle_dt: datetime | None = None
    lifecycle_stage: str | None = None
    for stage_name, norm in stage_order:
        if norm.is_valid and norm.utc_datetime is not None:
            lifecycle_dt = norm.utc_datetime
            lifecycle_stage = stage_name
            break

    return (
        committed,
        merged,
        synced,
        observed,
        application_dt,
        application_stage,
        lifecycle_dt,
        lifecycle_stage,
        tuple(invalid_fields),
    )


def _classify_changes(
    changes: Sequence[ChangeRecord],
    expected_run_id: str,
    change_refs_by_source_ref: dict[str, tuple[str, ...]],
    valid_ref_ids: set[str],
) -> tuple[
    list[_ParsedChange],
    list[_ReconciliationContext],
    list[EvidenceGap],
    dict[str, int],
]:
    """Conservatively classify changes into proven mutations, reconciliation context, and exclusions."""
    proven_mutations: list[_ParsedChange] = []
    reconciliations: list[_ReconciliationContext] = []
    extra_gaps: list[EvidenceGap] = []
    counts: dict[str, int] = {
        "cross_run": 0,
        "read_only": 0,
        "unknown": 0,
        "reconciliation_ok": 0,
        "reconciliation_unapplied": 0,
        "noop": 0,
        "incomplete_mutation": 0,
        "proven_mutation": 0,
    }

    seen_mutation_keys: set[str] = set()
    seen_recon_keys: set[str] = set()

    # Sort deterministically before dedup so input order never changes results
    canonical_changes = sorted(
        changes,
        key=lambda c: (
            c.run_id,
            c.source.value,
            c.effect_kind.value,
            c.target,
            c.field_path or "",
            c.revision or "",
            c.source_ref,
            c.id,
        ),
    )

    for rec in canonical_changes:
        if rec.run_id != expected_run_id:
            counts["cross_run"] += 1
            continue

        if rec.effect_kind is ChangeEffectKind.READ_ONLY:
            counts["read_only"] += 1
            continue

        if rec.effect_kind is ChangeEffectKind.UNKNOWN:
            counts["unknown"] += 1
            continue

        ev_ref_ids = _match_change_evidence_refs(rec, change_refs_by_source_ref, valid_ref_ids)
        norm_target_res = normalize_target(rec.target)
        norm_entity = norm_target_res.normalized

        if rec.effect_kind is ChangeEffectKind.RECONCILIATION:
            unapplied = _is_unapplied_reconciliation(rec.operation)
            synced_norm = normalize_timestamp(rec.synced_at)
            obs_norm = normalize_timestamp(rec.observed_at)
            synced_dt: datetime | None = None
            synced_stage: str | None = None
            if not unapplied:
                if synced_norm.is_valid and synced_norm.utc_datetime is not None:
                    synced_dt = synced_norm.utc_datetime
                    synced_stage = "synced_at"
                elif obs_norm.is_valid and obs_norm.utc_datetime is not None:
                    synced_dt = obs_norm.utc_datetime
                    synced_stage = "observed_at"
                counts["reconciliation_ok"] += 1
            else:
                counts["reconciliation_unapplied"] += 1

            if norm_entity is not None:
                rkey = canonical_payload_digest(
                    {
                        "entity": norm_entity,
                        "op": rec.operation,
                        "revision": rec.revision,
                        "source_ref": rec.source_ref,
                        "synced_at": rec.synced_at,
                        "observed_at": rec.observed_at,
                    }
                )
                if rkey not in seen_recon_keys:
                    seen_recon_keys.add(rkey)
                    reconciliations.append(
                        _ReconciliationContext(
                            record=rec,
                            norm_entity=norm_entity,
                            target_service=_entity_service(norm_entity),
                            ev_ref_ids=ev_ref_ids,
                            is_unapplied=unapplied,
                            synced_dt=synced_dt,
                            synced_stage=synced_stage,
                        )
                    )
            continue

        # Must be MUTATION and pass shared contract predicate
        if rec.effect_kind is not ChangeEffectKind.MUTATION or not is_causal_change_candidate(rec):
            counts["unknown"] += 1
            continue

        field_path = _clean_str(rec.field_path)
        has_both_vals = rec.previous_value is not None and rec.current_value is not None
        if field_path is not None and has_both_vals and rec.previous_value == rec.current_value:
            counts["noop"] += 1
            continue

        if norm_entity is None or field_path is None or not has_both_vals:
            counts["incomplete_mutation"] += 1
            extra_gaps.append(
                EvidenceGap(
                    code="CHANGE_FIELD_DELTA_INCOMPLETE",
                    source=f"changes:{rec.source.value}",
                    detail=(
                        f"Mutation {rec.source_ref!r} lacks complete target/field_path/"
                        "previous_value/current_value delta; excluded from causal candidates."
                    ),
                    retryable=False,
                    related_refs=ev_ref_ids,
                )
            )
            continue

        mkey = canonical_payload_digest(
            {
                "entity": norm_entity,
                "source": rec.source.value,
                "field_path": field_path,
                "previous_value": rec.previous_value,
                "current_value": rec.current_value,
                "revision": rec.revision,
                "change_record_id": rec.change_record_id,
                "source_ref": rec.source_ref,
            }
        )
        if mkey in seen_mutation_keys:
            continue
        seen_mutation_keys.add(mkey)

        (
            committed,
            merged,
            synced,
            observed,
            application_dt,
            application_stage,
            lifecycle_dt,
            lifecycle_stage,
            invalid_ts,
        ) = _parse_change_timestamps(rec)

        change_ref = (
            _clean_str(rec.revision)
            or _clean_str(rec.change_record_id)
            or _clean_str(rec.source_ref)
            or rec.id
        )

        proven_mutations.append(
            _ParsedChange(
                record=rec,
                norm_entity=norm_entity,
                target_service=_entity_service(norm_entity),
                field_path=field_path,
                change_ref=change_ref,
                ev_ref_ids=ev_ref_ids,
                committed=committed,
                merged=merged,
                synced=synced,
                observed=observed,
                application_dt=application_dt,
                application_stage=application_stage,
                lifecycle_dt=lifecycle_dt,
                lifecycle_stage=lifecycle_stage,
                invalid_timestamp_fields=invalid_ts,
            )
        )
        counts["proven_mutation"] += 1

    return proven_mutations, reconciliations, extra_gaps, counts


# ---------------------------------------------------------------------------
# DependencyGraph analysis (consumes bundle.graph DTO only)
# ---------------------------------------------------------------------------


def _analyze_graph(
    graph: DependencyGraph,
    norm_entity: str,
    target_service: str,
    scope_service: str | None,
    affected_routes: tuple[str, ...],
    valid_ref_ids: set[str],
) -> _GraphEvidence:
    """Inspect bundle.graph (if non-empty) for topology connectivity and edge basis."""
    if not graph.nodes and not graph.edges:
        return _GraphEvidence(
            connected=False,
            basis=None,
            hops=None,
            related_services=frozenset(),
            evidence_refs=(),
        )

    nodes_by_id: dict[str, GraphNode] = {n.id: n for n in graph.nodes}
    adj: dict[str, list[tuple[str, GraphEdge]]] = {}
    for edge in graph.edges:
        if edge.source_id in nodes_by_id and edge.target_id in nodes_by_id:
            adj.setdefault(edge.source_id, []).append((edge.target_id, edge))
            adj.setdefault(edge.target_id, []).append((edge.source_id, edge))

    # Deterministic adjacency ordering
    for nid in adj:
        adj[nid].sort(key=lambda item: (item[0], item[1].id))

    start_nodes: set[str] = set()
    goal_nodes: set[str] = set()
    affected_route_set = set(affected_routes)

    for node in graph.nodes:
        n_norm = normalize_target(node.entity_ref).normalized or node.entity_ref
        n_svc = _clean_str(node.service) or _entity_service(n_norm)
        if n_norm == norm_entity or n_svc == target_service or node.label == target_service:
            start_nodes.add(node.id)
        if scope_service is not None and (
            n_svc == scope_service or n_norm == scope_service or node.label == scope_service
        ):
            goal_nodes.add(node.id)
        if node.entity_ref in affected_route_set or node.label in affected_route_set:
            goal_nodes.add(node.id)

    if not start_nodes:
        return _GraphEvidence(
            connected=False,
            basis=None,
            hops=None,
            related_services=frozenset(),
            evidence_refs=(),
        )

    # Collect immediate related services & BFS up to 4 hops to reach scope/route goals
    max_hops = 4
    related_services: set[str] = set()
    collected_refs: set[str] = set()

    for sid in sorted(start_nodes):
        node = nodes_by_id[sid]
        for ref_id in node.evidence_refs:
            if ref_id in valid_ref_ids:
                collected_refs.add(ref_id)
        if _clean_str(node.service):
            related_services.add(str(node.service).strip())

    # BFS finding shortest path to any goal_node while tracking strongest edge basis
    best_hops: int | None = None
    best_basis: GraphEdgeBasis | None = None
    basis_rank = {
        GraphEdgeBasis.OBSERVED: 3,
        GraphEdgeBasis.DECLARED: 2,
        GraphEdgeBasis.INFERRED: 1,
    }

    if start_nodes & goal_nodes:
        best_hops = 0
        best_basis = GraphEdgeBasis.OBSERVED

    queue: deque[tuple[str, int, tuple[GraphEdge, ...]]] = deque()
    visited_depth: dict[str, int] = {}
    for sid in sorted(start_nodes):
        queue.append((sid, 0, ()))
        visited_depth[sid] = 0

    while queue:
        curr_id, depth, path_edges = queue.popleft()
        if depth >= max_hops:
            continue
        for nxt_id, edge in adj.get(curr_id, ()):
            nxt_node = nodes_by_id[nxt_id]
            nxt_svc = _clean_str(nxt_node.service) or _entity_service(
                normalize_target(nxt_node.entity_ref).normalized or nxt_node.entity_ref
            )
            if depth <= 1 and nxt_svc:
                related_services.add(nxt_svc)
            new_edges = path_edges + (edge,)
            new_depth = depth + 1

            if nxt_id in goal_nodes:
                # Weakest basis along the path determines effective path proof strength
                # unless an OBSERVED traffic edge connects caller and target.
                edge_bases = [e.basis for e in new_edges]
                if GraphEdgeBasis.OBSERVED in edge_bases:
                    # Observed traffic edge present (even if config->svc edge is declared)
                    path_basis = GraphEdgeBasis.OBSERVED
                elif all(b is GraphEdgeBasis.DECLARED for b in edge_bases):
                    path_basis = GraphEdgeBasis.DECLARED
                else:
                    path_basis = GraphEdgeBasis.INFERRED

                if (
                    best_hops is None
                    or new_depth < best_hops
                    or (
                        new_depth == best_hops
                        and best_basis is not None
                        and basis_rank[path_basis] > basis_rank[best_basis]
                    )
                ):
                    best_hops = new_depth
                    best_basis = path_basis

                for e in new_edges:
                    for ref_id in e.evidence_refs:
                        if ref_id in valid_ref_ids:
                            collected_refs.add(ref_id)
                for ref_id in nxt_node.evidence_refs:
                    if ref_id in valid_ref_ids:
                        collected_refs.add(ref_id)

            prev_depth = visited_depth.get(nxt_id)
            if prev_depth is None or new_depth < prev_depth:
                visited_depth[nxt_id] = new_depth
                queue.append((nxt_id, new_depth, new_edges))

    connected = best_hops is not None
    # Also retain direct CONFIGURES/CALLS edge refs if node exists in graph
    if not connected:
        for sid in sorted(start_nodes):
            for _, edge in adj.get(sid, ()):
                for ref_id in edge.evidence_refs:
                    if ref_id in valid_ref_ids:
                        collected_refs.add(ref_id)

    return _GraphEvidence(
        connected=connected,
        basis=best_basis,
        hops=best_hops,
        related_services=frozenset(related_services),
        evidence_refs=tuple(sorted(collected_refs)),
    )


# ---------------------------------------------------------------------------
# Evidence resolution: support, against, missing
# ---------------------------------------------------------------------------


def _build_join_index(
    joins: Sequence[EvidenceJoin],
    valid_ref_ids: set[str],
) -> tuple[
    dict[str, list[EvidenceJoin]],
    dict[str, list[EvidenceJoin]],
    dict[str, list[EvidenceJoin]],
]:
    by_left: dict[str, list[EvidenceJoin]] = {}
    by_right: dict[str, list[EvidenceJoin]] = {}
    undirected: dict[str, list[EvidenceJoin]] = {}
    for join in joins:
        if join.left_id not in valid_ref_ids or join.right_id not in valid_ref_ids:
            continue
        by_left.setdefault(join.left_id, []).append(join)
        by_right.setdefault(join.right_id, []).append(join)
        undirected.setdefault(join.left_id, []).append(join)
        undirected.setdefault(join.right_id, []).append(join)
    return by_left, by_right, undirected


def _collect_candidate_evidence(
    norm_entity: str,
    target_service: str,
    change_ev_ids: set[str],
    recon_contexts: Sequence[_ReconciliationContext],
    graph_ev: _GraphEvidence,
    refs_by_id: dict[str, EvidenceRef],
    joins_by_left: dict[str, list[EvidenceJoin]],
    joins_undirected: dict[str, list[EvidenceJoin]],
    contradictions: Sequence[Contradiction],
    bundle_missing: Sequence[EvidenceGap],
    scope_service: str | None,
) -> tuple[
    tuple[str, ...],
    tuple[str, ...],
    tuple[EvidenceGap, ...],
    int,
    int,
    int,
    set[str],
]:
    """Resolve supporting refs, counter-evidence/contradictions, and relevant gaps.

    Returns:
        (support_ids, against_ids, missing_gaps, join_anchor_count,
         contradiction_count, healthy_counter_count, support_metric_names)
    """
    valid_ref_ids = set(refs_by_id.keys())
    support_ids: set[str] = set(change_ev_ids & valid_ref_ids)
    against_ids: set[str] = set()
    healthy_counter_ids: set[str] = set()
    join_anchor_count = 0

    # Add reconciliation evidence refs: applied -> support, unapplied -> against
    for recon in recon_contexts:
        for rid in recon.ev_ref_ids:
            if rid not in valid_ref_ids:
                continue
            if recon.is_unapplied:
                against_ids.add(rid)
            else:
                support_ids.add(rid)

    # 1. Start from TEMPORAL_SEMANTIC joins leaving this candidate's change refs
    temporal_linked_metrics: set[str] = set()
    fault_anchor_ids: set[str] = set()
    health_metric_ids: set[str] = set()

    for chg_ref_id in sorted(change_ev_ids):
        for join in joins_by_left.get(chg_ref_id, ()):
            if join.method is JoinMethod.TEMPORAL_SEMANTIC:
                target_id = join.right_id
                target_ref = refs_by_id.get(target_id)
                if target_ref is None:
                    continue
                join_anchor_count += 1
                m_name = _metric_name_of(target_ref)
                if target_ref.kind is EvidenceKind.METRIC and _is_health_metric(m_name):
                    health_metric_ids.add(target_id)
                else:
                    temporal_linked_metrics.add(target_id)
                    fault_anchor_ids.add(target_id)

    # 2. Expand AGGREGATE joins from temporal-linked metrics to logs, and EXACT joins to spans
    aggregate_linked_logs: set[str] = set()
    for mid in sorted(temporal_linked_metrics):
        for join in joins_undirected.get(mid, ()):
            other_id = join.right_id if join.left_id == mid else join.left_id
            other_ref = refs_by_id.get(other_id)
            if other_ref is None:
                continue
            if join.method is JoinMethod.AGGREGATE:
                join_anchor_count += 1
                fault_anchor_ids.add(other_id)
                if other_ref.kind is EvidenceKind.LOG:
                    aggregate_linked_logs.add(other_id)
            elif join.method is JoinMethod.EXACT:
                join_anchor_count += 1
                fault_anchor_ids.add(other_id)

    # Expand EXACT joins (trace_id / parent_span_id) transitively from fault logs & metrics
    fault_component: set[str] = set(fault_anchor_ids)
    bfs: deque[str] = deque(sorted(fault_component))
    while bfs:
        curr = bfs.popleft()
        for join in joins_undirected.get(curr, ()):
            if join.method is not JoinMethod.EXACT:
                continue
            nxt = join.right_id if join.left_id == curr else join.left_id
            if nxt in valid_ref_ids and nxt not in fault_component:
                fault_component.add(nxt)
                bfs.append(nxt)

    # 3. Also consider direct entity/service/graph-matched telemetry when joins are sparse
    #    (e.g., when ChangeRecord was passed directly or bundle.graph connects caller -> target)
    relevant_services: set[str] = {target_service}
    for fid in fault_component:
        fref = refs_by_id.get(fid)
        if fref is not None and fref.kind in (EvidenceKind.LOG, EvidenceKind.SPAN):
            relevant_services.add(_entity_service(fref.entity_ref))
    if graph_ev.connected:
        relevant_services.update(graph_ev.related_services)
        if scope_service is not None:
            relevant_services.add(scope_service)

    # Identify health metrics on target_service (healthy destination counter-evidence)
    for rid, ref in sorted(refs_by_id.items()):
        if ref.kind is EvidenceKind.METRIC:
            m_name = _metric_name_of(ref)
            ref_svc = _entity_service(normalize_target(ref.entity_ref).normalized or ref.entity_ref)
            if ref_svc == target_service and _is_health_metric(m_name):
                # Health metric not aggregate-joined to fault logs is healthy destination counter-evidence
                agg_to_fault = any(
                    j.method is JoinMethod.AGGREGATE
                    and (j.right_id in fault_component or j.left_id in fault_component)
                    for j in joins_undirected.get(rid, ())
                )
                if not agg_to_fault:
                    health_metric_ids.add(rid)
                    continue
            if rid in fault_component:
                support_ids.add(rid)
            elif (
                m_name is not None
                and m_name.lower() in _NEUTRAL_BASELINE_METRICS
            ):
                continue
            elif _is_fault_metric(m_name) and (
                ref_svc == target_service
                or (ref_svc in relevant_services and (bool(fault_component) or graph_ev.connected))
            ):
                support_ids.add(rid)
                fault_component.add(rid)
            elif ref_svc == target_service and not _is_health_metric(m_name):
                support_ids.add(rid)
                fault_component.add(rid)

    # Classify logs, spans, and request evidence refs
    has_fault_telemetry_component = any(
        refs_by_id[rid].kind in _TELEMETRY_KINDS for rid in fault_component if rid in refs_by_id
    )

    for rid, ref in sorted(refs_by_id.items()):
        if ref.kind not in (EvidenceKind.LOG, EvidenceKind.SPAN, EvidenceKind.REQUEST):
            continue
        ref_norm = normalize_target(ref.entity_ref).normalized or ref.entity_ref
        ref_svc = _entity_service(ref_norm)
        src_low = ref.source_ref.lower()
        explicitly_healthy = any(tok in src_low for tok in _HEALTHY_REF_TOKENS)

        if rid in fault_component and not explicitly_healthy:
            support_ids.add(rid)
            continue

        # Destination-side logs/spans disjoint from an active fault component -> healthy destination counter-evidence
        if ref_svc == target_service:
            if explicitly_healthy:
                healthy_counter_ids.add(rid)
                continue
            if has_fault_telemetry_component:
                healthy_counter_ids.add(rid)
                # Also collect spans/logs in the same EXACT-joined healthy trace
                h_bfs: deque[str] = deque([rid])
                while h_bfs:
                    h_curr = h_bfs.popleft()
                    for join in joins_undirected.get(h_curr, ()):
                        if join.method is not JoinMethod.EXACT:
                            continue
                        h_nxt = join.right_id if join.left_id == h_curr else join.left_id
                        if (
                            h_nxt in valid_ref_ids
                            and h_nxt not in fault_component
                            and h_nxt not in healthy_counter_ids
                        ):
                            healthy_counter_ids.add(h_nxt)
                            h_bfs.append(h_nxt)
                continue
            # No separate fault component yet: direct target telemetry is supporting evidence
            support_ids.add(rid)
            continue

        # Caller/graph-connected telemetry when graph connects caller -> target
        if graph_ev.connected and ref_svc in relevant_services and not explicitly_healthy:
            if rid not in healthy_counter_ids:
                support_ids.add(rid)

    # Incorporate graph evidence refs (excluding any already classified as healthy counter-evidence)
    for gref in graph_ev.evidence_refs:
        if gref in valid_ref_ids and gref not in healthy_counter_ids and gref not in against_ids:
            g_obj = refs_by_id[gref]
            if g_obj.kind is EvidenceKind.METRIC and _is_health_metric(_metric_name_of(g_obj)):
                healthy_counter_ids.add(gref)
            else:
                support_ids.add(gref)

    healthy_counter_ids.update(health_metric_ids)
    # Never let a healthy counter-evidence ref also sit in support
    support_ids -= healthy_counter_ids
    against_ids |= healthy_counter_ids

    # 4. Contradictions: retain any contradiction overlapping candidate refs or entity/service
    candidate_scope_refs = support_ids | against_ids | change_ev_ids
    relevant_contradiction_count = 0
    for con in sorted(contradictions, key=lambda c: (c.id, c.claim)):
        con_valid_refs = [r for r in con.evidence_refs if r in valid_ref_ids]
        if not con_valid_refs:
            continue
        overlaps_refs = any(r in candidate_scope_refs for r in con_valid_refs)
        overlaps_entity = any(
            _entity_service(
                normalize_target(refs_by_id[r].entity_ref).normalized or refs_by_id[r].entity_ref
            )
            == target_service
            or (
                normalize_target(refs_by_id[r].entity_ref).normalized
                or refs_by_id[r].entity_ref
            )
            == norm_entity
            for r in con_valid_refs
        )
        if overlaps_refs or overlaps_entity:
            relevant_contradiction_count += 1
            against_ids.update(con_valid_refs)

    # 5. Collect relevant bundle-level EvidenceGaps
    candidate_gaps: list[EvidenceGap] = []
    all_candidate_refs = support_ids | against_ids | change_ev_ids
    for gap in bundle_missing:
        if not gap.related_refs or any(r in all_candidate_refs for r in gap.related_refs):
            candidate_gaps.append(gap)

    support_metric_names: set[str] = set()
    for rid in support_ids:
        ref = refs_by_id.get(rid)
        if ref is not None and ref.kind is EvidenceKind.METRIC:
            mn = _metric_name_of(ref)
            if mn is not None:
                support_metric_names.add(mn.lower())

    return (
        tuple(sorted(support_ids)),
        tuple(sorted(against_ids)),
        _dedup_gaps(candidate_gaps),
        join_anchor_count,
        relevant_contradiction_count,
        len(healthy_counter_ids),
        support_metric_names,
    )


# ---------------------------------------------------------------------------
# Mechanism & Precedent evaluation
# ---------------------------------------------------------------------------


def _infer_mechanism(
    findings: Sequence[FieldFinding],
    source: ChangeSource,
    support_metric_names: set[str],
) -> tuple[str, str]:
    """Infer deterministic mechanism name and alignment strength ('direct'/'partial'/'none')."""
    field_text = " ".join(f.field.lower() for f in findings)
    metric_text = " ".join(sorted(support_metric_names))

    any_tightened = False
    any_loosened = False
    for f in findings:
        prev_num = _parse_numeric_magnitude(f.previous)
        curr_num = _parse_numeric_magnitude(f.current)
        if prev_num is not None and curr_num is not None:
            if curr_num < prev_num:
                any_tightened = True
            elif curr_num > prev_num:
                any_loosened = True

    if any(
        tok in field_text
        for tok in ("connectionpool", "maxconnections", "maxpendingrequests", "http1maxpendingrequests")
    ):
        has_tcp_conn = "maxconnections" in field_text
        has_pending = "pending" in field_text
        if has_tcp_conn and has_pending:
            mech = "connection_pool_and_pending_queue_overflow"
        elif has_pending:
            mech = "http_pending_queue_overflow"
        else:
            mech = "connection_pool_exhaustion"

        has_pool_metric = any(
            tok in metric_text
            for tok in ("overflow", "circuit_breaker", "cx_open", "cx_active", "istio_requests")
        )
        if any_tightened and has_pool_metric:
            return mech, "direct"
        if any_tightened or has_pool_metric:
            return mech, "partial" if not any_loosened else "none"
        return mech, "none"

    if "timeout" in field_text:
        has_to_metric = any(tok in metric_text for tok in ("timeout", "error", "latency", "duration"))
        if any_tightened and has_to_metric:
            return "request_timeout_misconfiguration", "direct"
        return "request_timeout_misconfiguration", "partial" if has_to_metric else "none"

    if "retry" in field_text or "retries" in field_text:
        has_retry_metric = any(tok in metric_text for tok in ("retry", "error"))
        return "retry_policy_amplification", "direct" if has_retry_metric else "partial"

    if "ratelimit" in field_text or "rate_limit" in field_text or "tokenbucket" in field_text:
        has_rl_metric = any(tok in metric_text for tok in ("rate_limit", "429", "error"))
        return "rate_limit_enforcement", "direct" if has_rl_metric else "partial"

    if "outlier" in field_text or "ejection" in field_text:
        has_ej_metric = any(tok in metric_text for tok in ("ejection", "outlier", "error"))
        return "outlier_detection_ejection", "direct" if has_ej_metric else "partial"

    if any(tok in field_text for tok in ("weight", "canary", "subset", "route")):
        has_canary_metric = any(tok in metric_text for tok in ("canary", "error", "istio_requests"))
        return "traffic_routing_or_canary_shift", "direct" if has_canary_metric else "partial"

    if any(tok in field_text for tok in ("replicas", "limits", "memory", "cpu")):
        has_cap_metric = any(tok in metric_text for tok in ("replica", "restart", "error"))
        if any_tightened and has_cap_metric:
            return "capacity_or_resource_reduction", "direct"
        return "capacity_or_resource_change", "partial" if has_cap_metric else "none"

    if source is ChangeSource.FEATURE_FLAG:
        return "feature_flag_configuration_change", "partial" if support_metric_names else "none"

    return "configuration_mutation", "partial" if support_metric_names else "none"


def _active_in_scope_precedents(
    precedents: Precedents,
    context: RunContext,
    bundle_affected_routes: tuple[str, ...],
) -> tuple[Correction, ...]:
    """Filter Precedents.corrections to active, non-superseded, in-scope corrections."""
    superseded_ids: set[str] = {
        str(_clean_str(c.supersedes))
        for c in precedents.corrections
        if _clean_str(c.supersedes) is not None
    }

    as_of_norm = normalize_timestamp(context.as_of)
    as_of_dt = as_of_norm.utc_datetime if as_of_norm.is_valid else None
    ctx_env = _clean_str(context.scope.environment)
    ctx_cluster = _clean_str(context.scope.cluster)

    active: list[Correction] = []
    for corr in precedents.corrections:
        if corr.id in superseded_ids:
            continue
        if _clean_str(corr.reviewer) is None or _clean_str(corr.feature_signature) is None:
            continue
        # Validate valid_from timestamp and ensure correction is effective by context.as_of
        vf_norm = normalize_timestamp(corr.valid_from)
        if not vf_norm.is_valid or vf_norm.utc_datetime is None:
            continue
        if as_of_dt is not None and vf_norm.utc_datetime > as_of_dt:
            continue
        # Environment scope isolation
        corr_env = _clean_str(corr.scope.environment)
        if ctx_env is None or corr_env is None or corr_env != ctx_env:
            continue
        # Cluster scope isolation
        corr_cluster = _clean_str(corr.scope.cluster)
        if ctx_cluster is not None and corr_cluster is not None and corr_cluster != ctx_cluster:
            continue
        # Route scope isolation (when correction is route-scoped and routes are known)
        corr_route = _clean_str(corr.scope.route)
        if corr_route is not None:
            known_routes = set(bundle_affected_routes)
            if _clean_str(context.scope.route) is not None:
                known_routes.add(str(_clean_str(context.scope.route)))
            if known_routes and corr_route not in known_routes:
                continue
        active.append(corr)

    active.sort(key=lambda c: (-c.version, c.id))
    return tuple(active)


def _match_precedents_for_candidate(
    active_precedents: Sequence[Correction],
    norm_entity: str,
    target_service: str,
    findings: Sequence[FieldFinding],
    mechanism: str,
    scope_service: str | None,
    graph_related_services: frozenset[str],
) -> tuple[Correction, ...]:
    """Match active in-scope precedents to a candidate using technical feature signatures."""
    allowed_services = {target_service}
    if scope_service is not None:
        allowed_services.add(scope_service)
    allowed_services.update(graph_related_services)

    entity_low = norm_entity.lower()
    svc_low = target_service.lower()
    mech_low = mechanism.lower()
    field_lows = [f.field.lower() for f in findings]
    field_leaves = [fl.rsplit(".", 1)[-1] for fl in field_lows]

    matched: list[Correction] = []
    for corr in active_precedents:
        corr_svc = _clean_str(corr.scope.service)
        if corr_svc is not None and corr_svc not in allowed_services:
            continue

        sig_low = corr.feature_signature.lower()
        after_vals = " ".join(str(v).lower() for v in corr.after.values() if v is not None)
        combined = f"{sig_low} {after_vals}"

        field_hit = any(fl in combined or leaf in combined for fl, leaf in zip(field_lows, field_leaves))
        entity_hit = entity_low in combined or svc_low in combined
        mech_hit = mech_low in combined

        if field_hit or (entity_hit and mech_hit) or (entity_hit and corr_svc is not None):
            matched.append(corr)

    matched.sort(key=lambda c: (-c.version, c.id))
    return tuple(matched)


# ---------------------------------------------------------------------------
# Temporal evaluation & deterministic ordinal scoring
# ---------------------------------------------------------------------------


def _evaluate_temporal_relation(
    eff_dt: datetime | None,
    win_start_dt: datetime | None,
    win_end_dt: datetime | None,
) -> tuple[str, float, str]:
    """Return (relation_code, ordinal_contribution, human_description)."""
    if eff_dt is None or win_start_dt is None or win_end_dt is None:
        return (
            "unknown",
            0.0,
            "Temporal ordering unknown (missing/invalid timestamp or window).",
        )
    if eff_dt >= win_end_dt:
        lag_s = int((eff_dt - win_end_dt).total_seconds())
        return (
            "after_window",
            -5.0,
            f"Observed {lag_s}s after anomaly window end; contradicts causal precedence.",
        )
    if eff_dt <= win_start_dt:
        lead_s = int((win_start_dt - eff_dt).total_seconds())
        if lead_s <= 3600:
            return (
                "precedes_within_1h",
                2.5,
                (
                    f"Precedes anomaly window start by {lead_s}s "
                    "(temporal association alone does not prove causation)."
                ),
            )
        if lead_s <= 86400:
            return (
                "precedes_within_24h",
                1.0,
                (
                    f"Precedes anomaly window start by {lead_s}s "
                    "(temporal association alone does not prove causation)."
                ),
            )
        return (
            "precedes_older_than_24h",
            0.25,
            (
                f"Precedes anomaly window start by {lead_s}s (>24h earlier; "
                "weak temporal proximity)."
            ),
        )
    offset_s = int((eff_dt - win_start_dt).total_seconds())
    return (
        "during_window",
        1.5,
        (
            f"Occurred {offset_s}s after anomaly window start "
            "(temporal association alone does not prove causation)."
        ),
    )


def _rank_candidates(
    evaluated: Sequence[_EvaluatedCandidate],
) -> tuple[_EvaluatedCandidate, ...]:
    """Private deterministic ordinal ranker: strongest score first, ties broken by candidate ID."""
    return tuple(
        sorted(
            evaluated,
            key=lambda e: (
                -(e.candidate.score if e.candidate.score is not None else float("-inf")),
                e.candidate.id,
            ),
        )
    )


# ---------------------------------------------------------------------------
# Candidate construction
# ---------------------------------------------------------------------------


def _build_evaluated_candidates(
    bundle: EvidenceBundle,
    proven_mutations: Sequence[_ParsedChange],
    reconciliations: Sequence[_ReconciliationContext],
    active_precedents: Sequence[Correction],
    context: RunContext,
    refs_by_id: dict[str, EvidenceRef],
    win_start_dt: datetime | None,
    win_end_dt: datetime | None,
    extra_change_gaps: Sequence[EvidenceGap] = (),
) -> tuple[_EvaluatedCandidate, ...]:
    valid_ref_ids = set(refs_by_id.keys())
    joins_by_left, _, joins_undirected = _build_join_index(bundle.joins, valid_ref_ids)
    scope_service = _clean_str(context.scope.service)

    # Group proven mutations by (norm_entity, source, group_kind, group_key)
    groups: dict[tuple[str, str, str, str], list[_ParsedChange]] = {}
    for chg in proven_mutations:
        rev = _clean_str(chg.record.revision)
        chg_rec_id = _clean_str(chg.record.change_record_id)
        if rev is not None:
            gkey = (chg.norm_entity, chg.record.source.value, "rev", rev)
        elif chg_rec_id is not None:
            gkey = (chg.norm_entity, chg.record.source.value, "chg_rec", chg_rec_id)
        else:
            gkey = (chg.norm_entity, chg.record.source.value, "single", chg.record.id)
        groups.setdefault(gkey, []).append(chg)

    evaluated_list: list[_EvaluatedCandidate] = []

    for gkey in sorted(groups.keys()):
        norm_entity, source_val, _, group_ident = gkey
        members = groups[gkey]
        source_enum = members[0].record.source
        target_service = _entity_service(norm_entity)
        change_ref = members[0].change_ref

        # Build distinct FieldFindings (never collapse separate field changes!)
        findings: list[FieldFinding] = []
        change_ev_ids: set[str] = set()
        candidate_specific_gaps: list[EvidenceGap] = []

        for m in members:
            change_ev_ids.update(m.ev_ref_ids)
            findings.append(
                FieldFinding(
                    entity=norm_entity,
                    field=m.field_path,
                    previous=m.record.previous_value,
                    current=m.record.current_value,
                    change_ref=m.change_ref,
                    evidence_refs=m.ev_ref_ids,
                )
            )
            for ts_field, raw_val, ts_status in m.invalid_timestamp_fields:
                candidate_specific_gaps.append(
                    EvidenceGap(
                        code="INVALID_TIMESTAMP",
                        source=f"changes:{m.record.source.value}",
                        detail=(
                            f"Change {m.record.source_ref!r} has invalid/naive {ts_field} "
                            f"{raw_val!r} ({ts_status.value})."
                        ),
                        retryable=False,
                        related_refs=m.ev_ref_ids,
                    )
                )

        findings.sort(
            key=lambda f: (
                f.entity,
                f.field,
                f.change_ref,
                f.previous or "",
                f.current or "",
                f.evidence_refs,
            )
        )
        findings_tuple = tuple(findings)

        # Match reconciliation context records for this target/revision
        group_revisions = {
            _clean_str(m.record.revision)
            for m in members
            if _clean_str(m.record.revision) is not None
        }
        matching_recons: list[_ReconciliationContext] = []
        for recon in reconciliations:
            entity_match = (
                recon.norm_entity == norm_entity or recon.target_service == target_service
            )
            if not entity_match:
                continue
            r_rev = _clean_str(recon.record.revision)
            if r_rev is not None and group_revisions and r_rev not in group_revisions:
                continue
            matching_recons.append(recon)

        # Determine verified application time vs authoring/merge time
        direct_app_dts = [
            (m.application_dt, m.application_stage)
            for m in members
            if m.application_dt is not None and m.application_stage is not None
        ]
        recon_ok_dts = [
            (r.synced_dt, r.synced_stage)
            for r in matching_recons
            if not r.is_unapplied and r.synced_dt is not None and r.synced_stage is not None
        ]
        unapplied_recons = [r for r in matching_recons if r.is_unapplied]
        has_unapplied_recon = bool(unapplied_recons)

        for ur in unapplied_recons:
            candidate_specific_gaps.append(
                EvidenceGap(
                    code="RECONCILIATION_NOT_APPLIED",
                    source=f"changes:{ur.record.source.value}",
                    detail=(
                        f"Reconciliation {ur.record.source_ref!r} on {ur.norm_entity!r} "
                        f"reported unapplied operation {ur.record.operation!r}; "
                        "application to cluster is not established."
                    ),
                    retryable=False,
                    related_refs=ur.ev_ref_ids,
                )
            )

        application_verified = False
        app_feature_val: str
        app_contrib: float
        eff_dt: datetime | None = None

        if direct_app_dts:
            direct_app_dts.sort(key=lambda item: (item[0], item[1]))
            eff_dt, eff_stage = direct_app_dts[0]
            application_verified = True
            if eff_stage == "synced_at":
                app_feature_val = "synced_at_verified"
                app_contrib = 3.0
            else:
                app_feature_val = "observed_at_verified"
                app_contrib = 3.0
        elif recon_ok_dts:
            recon_ok_dts.sort(key=lambda item: (item[0], item[1]))
            eff_dt, _ = recon_ok_dts[0]
            application_verified = True
            app_feature_val = "reconciliation_synced_corroborated"
            app_contrib = 2.5
        else:
            # No verified synced_at / cluster application time!
            lifecycle_dts = [
                (m.lifecycle_dt, m.lifecycle_stage)
                for m in members
                if m.lifecycle_dt is not None and m.lifecycle_stage is not None
            ]
            if lifecycle_dts:
                lifecycle_dts.sort(key=lambda item: (item[0], item[1]))
                eff_dt, stage = lifecycle_dts[0]
                if stage == "merged_at":
                    app_feature_val = "merged_at_only_unverified"
                    app_contrib = 0.5
                elif stage == "committed_at":
                    app_feature_val = "committed_at_only_unverified"
                    app_contrib = 0.25
                else:
                    app_feature_val = f"{stage}_only_unverified"
                    app_contrib = 0.25
                candidate_specific_gaps.append(
                    EvidenceGap(
                        code="APPLICATION_SYNC_UNVERIFIED",
                        source=f"changes:{source_val}",
                        detail=(
                            f"Change {change_ref!r} on {norm_entity!r} has only {stage} "
                            "(synced_at missing); cluster deployment/application time is unverified."
                        ),
                        retryable=False,
                        related_refs=tuple(sorted(change_ev_ids & valid_ref_ids)),
                    )
                )
            else:
                eff_dt = None
                app_feature_val = "missing_or_invalid_timestamp"
                app_contrib = 0.0
                candidate_specific_gaps.append(
                    EvidenceGap(
                        code="CHANGE_TIMESTAMP_MISSING",
                        source=f"changes:{source_val}",
                        detail=(
                            f"Change {change_ref!r} on {norm_entity!r} has no valid "
                            "timezone-aware lifecycle timestamp."
                        ),
                        retryable=False,
                        related_refs=tuple(sorted(change_ev_ids & valid_ref_ids)),
                    )
                )

        # Evaluate temporal relation against bundle.window
        temporal_rel, temporal_contrib, temporal_desc = _evaluate_temporal_relation(
            eff_dt, win_start_dt, win_end_dt
        )
        if temporal_rel == "after_window":
            candidate_specific_gaps.append(
                EvidenceGap(
                    code="CHANGE_AFTER_ANOMALY_WINDOW",
                    source=f"changes:{source_val}",
                    detail=(
                        f"Change {change_ref!r} on {norm_entity!r} occurred after "
                        f"anomaly window end {bundle.window.end!r}."
                    ),
                    retryable=False,
                    related_refs=tuple(sorted(change_ev_ids & valid_ref_ids)),
                )
            )

        # Inspect bundle.graph (empty or populated)
        graph_ev = _analyze_graph(
            bundle.graph,
            norm_entity,
            target_service,
            scope_service,
            bundle.affected_routes,
            valid_ref_ids,
        )

        # Collect support, against, missing, joins, contradictions
        (
            support_ids,
            against_ids,
            bundle_gaps,
            join_anchor_count,
            contradiction_count,
            healthy_counter_count,
            support_metric_names,
        ) = _collect_candidate_evidence(
            norm_entity,
            target_service,
            change_ev_ids,
            matching_recons,
            graph_ev,
            refs_by_id,
            joins_by_left,
            joins_undirected,
            bundle.contradictions,
            (*bundle.missing, *extra_change_gaps),
            scope_service,
        )

        # Supporting telemetry refs (non-change telemetry)
        telemetry_support_ids = tuple(
            rid
            for rid in support_ids
            if rid in refs_by_id and refs_by_id[rid].kind in _TELEMETRY_KINDS
        )
        telemetry_kinds = tuple(
            sorted({refs_by_id[rid].kind.value for rid in telemetry_support_ids})
        )
        has_supporting_telemetry = len(telemetry_support_ids) > 0

        # Infer mechanism & mechanistic telemetry alignment
        mechanism, mech_alignment = _infer_mechanism(
            findings_tuple, source_enum, support_metric_names
        )

        # Evaluate active in-scope precedents (explanatory RankingFeature only)
        matched_precedents = _match_precedents_for_candidate(
            active_precedents,
            norm_entity,
            target_service,
            findings_tuple,
            mechanism,
            scope_service,
            graph_ev.related_services,
        )
        matched_precedent_ids = tuple(c.id for c in matched_precedents)

        # Merge candidate-specific gaps with relevant bundle gaps
        all_missing = _dedup_gaps([*bundle_gaps, *candidate_specific_gaps])

        # Compute deterministic ordinal RankingFeatures
        # 1. Proven field deltas
        field_delta_contrib = min(4.0, 2.0 + max(0, len(findings_tuple) - 1) * 1.0)
        f_deltas = RankingFeature(
            name="proven_field_deltas",
            value=len(findings_tuple),
            evidence_refs=tuple(sorted(change_ev_ids & valid_ref_ids)),
            contribution=field_delta_contrib,
        )

        # 2. Application timing verification
        f_app_timing = RankingFeature(
            name="application_timing_verification",
            value=app_feature_val,
            evidence_refs=tuple(sorted(change_ev_ids & valid_ref_ids)),
            contribution=app_contrib,
        )

        # 3. Temporal precedence
        f_temporal = RankingFeature(
            name="temporal_precedence",
            value=f"{temporal_rel}: {temporal_desc}",
            evidence_refs=tuple(sorted(change_ev_ids & valid_ref_ids)),
            contribution=temporal_contrib,
        )

        # 4. Supporting telemetry evidence
        if has_supporting_telemetry:
            kind_pts = len(telemetry_kinds) * 1.5
            join_pts = min(2.0, join_anchor_count * 0.5)
            extra_pts = min(1.5, max(0, len(telemetry_support_ids) - len(telemetry_kinds)) * 0.25)
            telemetry_contrib = round(2.0 + kind_pts + join_pts + extra_pts, 4)
        else:
            telemetry_contrib = -6.0
        f_telemetry = RankingFeature(
            name="supporting_telemetry_evidence",
            value={
                "count": len(telemetry_support_ids),
                "kinds": list(telemetry_kinds),
                "join_anchors": join_anchor_count,
            },
            evidence_refs=telemetry_support_ids,
            contribution=telemetry_contrib,
        )

        # 5. Mechanism-telemetry alignment
        if not has_supporting_telemetry:
            mech_contrib = 0.0
            mech_val = "no_supporting_telemetry"
        elif mech_alignment == "direct":
            mech_contrib = 2.5
            mech_val = f"direct:{mechanism}"
        elif mech_alignment == "partial":
            mech_contrib = 1.0
            mech_val = f"partial:{mechanism}"
        else:
            mech_contrib = 0.0
            mech_val = f"unaligned:{mechanism}"
        f_mech = RankingFeature(
            name="mechanism_telemetry_alignment",
            value=mech_val,
            evidence_refs=telemetry_support_ids,
            contribution=mech_contrib,
        )

        # 6. Dependency graph alignment
        if not bundle.graph.nodes and not bundle.graph.edges:
            graph_contrib = 0.0
            graph_val: Any = "graph_empty"
        elif graph_ev.connected and graph_ev.basis is not None and graph_ev.hops is not None:
            if graph_ev.basis is GraphEdgeBasis.OBSERVED:
                graph_contrib = max(1.0, 2.0 - max(0, graph_ev.hops - 1) * 0.25)
            elif graph_ev.basis is GraphEdgeBasis.DECLARED:
                graph_contrib = 1.0
            else:
                graph_contrib = 0.5
            graph_val = {
                "connected": True,
                "basis": graph_ev.basis.value,
                "hops": graph_ev.hops,
            }
        else:
            graph_contrib = 0.0
            graph_val = "no_graph_path"
        f_graph = RankingFeature(
            name="dependency_graph_alignment",
            value=graph_val,
            evidence_refs=graph_ev.evidence_refs,
            contribution=graph_contrib,
        )

        # 7. Counter-evidence & contradictions
        counter_penalty = 0.0
        if contradiction_count > 0:
            counter_penalty -= contradiction_count * 2.0
        if has_unapplied_recon:
            counter_penalty -= 3.0
        if healthy_counter_count > 0:
            counter_penalty -= 0.25
        f_counter = RankingFeature(
            name="counter_evidence_and_contradictions",
            value={
                "contradictions": contradiction_count,
                "healthy_destination_refs": healthy_counter_count,
                "unapplied_reconciliations": len(unapplied_recons),
            },
            evidence_refs=against_ids,
            contribution=round(counter_penalty, 4),
        )

        # 8. Approved precedent relevance (explanatory only; never manufactures evidence)
        if matched_precedent_ids:
            prec_contrib = 1.0
            prec_val: Any = {
                "matched_corrections": list(matched_precedent_ids),
                "note": "explanatory precedent similarity only; does not prove causation",
            }
        else:
            prec_contrib = 0.0
            prec_val = "none"
        f_precedent = RankingFeature(
            name="precedent_relevance",
            value=prec_val,
            evidence_refs=(),
            contribution=prec_contrib,
        )

        # 9. Candidate-specific provenance gap penalty
        unique_cand_gaps = _dedup_gaps(candidate_specific_gaps)
        gap_penalty = -min(2.0, len(unique_cand_gaps) * 0.5) if unique_cand_gaps else 0.0
        f_gaps = RankingFeature(
            name="provenance_gaps_penalty",
            value=[g.code for g in unique_cand_gaps],
            evidence_refs=(),
            contribution=round(gap_penalty, 4),
        )

        features = (
            f_deltas,
            f_app_timing,
            f_temporal,
            f_telemetry,
            f_mech,
            f_graph,
            f_counter,
            f_precedent,
            f_gaps,
        )
        total_score = round(
            sum(f.contribution for f in features if f.contribution is not None), 4
        )

        cand_digest = canonical_payload_digest(
            {
                "run_id": bundle.run_id,
                "entity": norm_entity,
                "source": source_val,
                "group_ident": group_ident,
                "change_ref": change_ref,
                "fields": [
                    {
                        "entity": f.entity,
                        "field": f.field,
                        "previous": f.previous,
                        "current": f.current,
                        "change_ref": f.change_ref,
                    }
                    for f in findings_tuple
                ],
            }
        )
        candidate_id = f"cand-{bundle.run_id}-{cand_digest[:12]}"

        single_field = findings_tuple[0] if len(findings_tuple) == 1 else None
        candidate = CauseCandidate(
            id=candidate_id,
            mechanism=mechanism,
            entity=norm_entity,
            field=single_field.field if single_field is not None else None,
            previous=single_field.previous if single_field is not None else None,
            current=single_field.current if single_field is not None else None,
            change_ref=change_ref,
            fields=findings_tuple,
            score=total_score,
            features=features,
            support=support_ids,
            against=against_ids,
            missing=all_missing,
        )

        evaluated_list.append(
            _EvaluatedCandidate(
                candidate=candidate,
                has_supporting_telemetry=has_supporting_telemetry,
                temporal_relation=temporal_rel,
                has_unapplied_reconciliation=has_unapplied_recon,
                application_verified=application_verified,
                matched_precedent_ids=matched_precedent_ids,
                contradiction_count=contradiction_count,
                healthy_counter_count=healthy_counter_count,
                telemetry_kinds=telemetry_kinds,
            )
        )

    return _rank_candidates(evaluated_list)


# ---------------------------------------------------------------------------
# Explanation synthesis
# ---------------------------------------------------------------------------


def _format_field_summary(findings: Sequence[FieldFinding]) -> str:
    return "; ".join(f"{f.field}: {f.previous!r} -> {f.current!r}" for f in findings)


def _build_proposed_explanation(
    ranked: Sequence[_EvaluatedCandidate],
) -> tuple[str, str | None]:
    top_ev = ranked[0]
    top = top_ev.candidate
    field_summary = _format_field_summary(top.fields)

    parts: list[str] = [
        (
            f"Proposed hypothesis (deterministic ordinal score={top.score}; "
            "non-probabilistic, awaiting human confirmation): "
            f"{top.entity} change {top.change_ref!r} ({top.mechanism}) modified "
            f"{len(top.fields)} field(s): {field_summary}."
        ),
        (
            f"Support: {len(top.support)} EvidenceRef(s) across telemetry kinds "
            f"{list(top_ev.telemetry_kinds)}."
        ),
    ]

    if top_ev.application_verified:
        parts.append(
            f"Timing: application verified ({top_ev.temporal_relation}; "
            "temporal association alone does not prove causation)."
        )
    else:
        parts.append(
            f"Timing: deployment/sync application unverified ({top_ev.temporal_relation}; "
            "only authoring/merge time observed)."
        )

    if top.against:
        parts.append(
            f"Counter-evidence retained ({len(top.against)} EvidenceRef(s): "
            f"{top_ev.healthy_counter_count} healthy destination ref(s), "
            f"{top_ev.contradiction_count} contradiction(s))."
        )
    else:
        parts.append("Counter-evidence: none observed.")

    if top.missing:
        gap_codes = sorted({g.code for g in top.missing})
        parts.append(f"Missing/degraded evidence gaps ({len(top.missing)}): {', '.join(gap_codes)}.")

    if top_ev.matched_precedent_ids:
        parts.append(
            f"Explanatory precedent(s) matched: {', '.join(top_ev.matched_precedent_ids)}."
        )

    alternative: str | None = None
    if len(ranked) > 1:
        runner_ev = ranked[1]
        runner = runner_ev.candidate
        parts.append(
            f"Outranks runner-up {runner.entity} ({runner.change_ref!r}, "
            f"ordinal score={runner.score}) due to stronger combined provenance, "
            "timing verification, and telemetry/mechanism alignment."
        )
        alternative = (
            f"Runner-up candidate {runner.id}: {runner.entity} ({runner.change_ref!r}, "
            f"mechanism={runner.mechanism}, ordinal score={runner.score}, "
            f"fields={_format_field_summary(runner.fields)})."
        )
    elif top.against or top.missing:
        alternative = (
            "No competing eligible mutation candidate; review retained counter-evidence "
            "and missing gaps before operator confirmation."
        )

    return " ".join(parts), alternative


def _build_abstained_explanation(
    reasons: Sequence[str],
    ranked: Sequence[_EvaluatedCandidate],
    change_counts: dict[str, int],
) -> tuple[str, str | None]:
    context_notes: list[str] = []
    if change_counts.get("read_only", 0) > 0:
        context_notes.append(f"{change_counts['read_only']} read-only event(s) excluded")
    if change_counts.get("unknown", 0) > 0:
        context_notes.append(f"{change_counts['unknown']} unknown-effect change(s) withheld")
    if change_counts.get("reconciliation_ok", 0) > 0:
        context_notes.append(
            f"{change_counts['reconciliation_ok']} reconciliation event(s) held as controller context only"
        )
    if change_counts.get("reconciliation_unapplied", 0) > 0:
        context_notes.append(
            f"{change_counts['reconciliation_unapplied']} failed/skipped reconciliation(s) cannot claim application"
        )
    if change_counts.get("noop", 0) > 0:
        context_notes.append(f"{change_counts['noop']} no-op change(s) excluded")
    if change_counts.get("incomplete_mutation", 0) > 0:
        context_notes.append(
            f"{change_counts['incomplete_mutation']} incomplete mutation(s) missing field/before/after excluded"
        )
    if change_counts.get("cross_run", 0) > 0:
        context_notes.append(f"{change_counts['cross_run']} cross-run change(s) ignored")

    body_parts = ["Abstained from causal attribution: " + "; ".join(reasons) + "."]
    if context_notes:
        body_parts.append("Change screening summary: " + "; ".join(context_notes) + ".")
    body_parts.append(
        "Review question: Can an operator supply complete in-run telemetry, "
        "verified sync/application timestamps, or a proven configuration field delta "
        "to establish a causal hypothesis?"
    )

    alternative: str | None = None
    if ranked:
        top = ranked[0].candidate
        alternative = (
            f"Unverified lead {top.id} ({top.entity}, {top.change_ref!r}, "
            f"ordinal score={top.score}) withheld from proposal due to insufficient evidence."
        )
    elif context_notes:
        alternative = "Only non-causal or incomplete change context observed; manual investigation required."

    return " ".join(body_parts), alternative


def _make_attribution_id(
    bundle: EvidenceBundle,
    decision: AttributionDecision,
    candidates: Sequence[CauseCandidate],
    findings: Sequence[FieldFinding],
) -> str:
    digest = canonical_payload_digest(
        {
            "bundle_id": bundle.id,
            "run_id": bundle.run_id,
            "decision": decision.value,
            "ranking_version": RANKING_VERSION,
            "candidate_ids": [c.id for c in candidates],
            "finding_keys": [
                [f.entity, f.field, f.previous, f.current, f.change_ref]
                for f in findings
            ],
        }
    )
    return f"attr-{bundle.run_id}-{digest[:12]}"


# ---------------------------------------------------------------------------
# Public AttributeFn entrypoint
# ---------------------------------------------------------------------------


def attribute(
    bundle: EvidenceBundle,
    changes: tuple[ChangeRecord, ...],
    precedents: Precedents,
    context: RunContext,
) -> Attribution:
    """Rank causal candidates from correlated evidence and normalized changes.

    Conforms to ``backend.contracts.pipeline.AttributeFn``.
    Returns ``AttributionDecision.PROPOSED`` or ``AttributionDecision.ABSTAINED``;
    never automatically returns ``AttributionDecision.CONFIRMED``.
    """
    _validate_inputs(bundle, changes, precedents, context)

    empty_counts: dict[str, int] = {}

    # 1. Strict run isolation check
    if bundle.run_id != context.run_id:
        reason, alternative = _build_abstained_explanation(
            [
                f"EvidenceBundle run_id {bundle.run_id!r} does not match "
                f"RunContext run_id {context.run_id!r}"
            ],
            (),
            empty_counts,
        )
        return Attribution(
            id=_make_attribution_id(bundle, AttributionDecision.ABSTAINED, (), ()),
            decision=AttributionDecision.ABSTAINED,
            ranked_candidates=CandidateSet(
                candidates=(),
                ranking_version=RANKING_VERSION,
                ranking_basis=RANKING_BASIS,
            ),
            findings=(),
            reason=reason,
            alternative=alternative,
            reviewer=None,
            correction_ref=None,
        )

    # 2. Index only in-run EvidenceRefs from bundle.evidence (guarantees validate_attribution == [])
    refs_by_id: dict[str, EvidenceRef] = {}
    cross_run_ref_count = 0
    for ref in bundle.evidence:
        if ref.run_id != bundle.run_id:
            cross_run_ref_count += 1
            continue
        refs_by_id[ref.id] = ref

    if not refs_by_id:
        reasons = ["EvidenceBundle contains no valid in-run EvidenceRef records"]
        if cross_run_ref_count > 0:
            reasons.append(
                f"ignored {cross_run_ref_count} cross-run EvidenceRef(s) not matching run {bundle.run_id!r}"
            )
        reason, alternative = _build_abstained_explanation(reasons, (), empty_counts)
        return Attribution(
            id=_make_attribution_id(bundle, AttributionDecision.ABSTAINED, (), ()),
            decision=AttributionDecision.ABSTAINED,
            ranked_candidates=CandidateSet(
                candidates=(),
                ranking_version=RANKING_VERSION,
                ranking_basis=RANKING_BASIS,
            ),
            findings=(),
            reason=reason,
            alternative=alternative,
            reviewer=None,
            correction_ref=None,
        )

    # 3. Validate bundle window
    win_start_norm = normalize_timestamp(bundle.window.start)
    win_end_norm = normalize_timestamp(bundle.window.end)
    valid_window = (
        win_start_norm.is_valid
        and win_start_norm.utc_datetime is not None
        and win_end_norm.is_valid
        and win_end_norm.utc_datetime is not None
        and win_start_norm.utc_datetime <= win_end_norm.utc_datetime
    )
    win_start_dt = win_start_norm.utc_datetime if valid_window else None
    win_end_dt = win_end_norm.utc_datetime if valid_window else None

    # 4. Build lookup of change/controller EvidenceRefs by source_ref
    change_refs_tmp: dict[str, list[str]] = {}
    for ref in refs_by_id.values():
        if ref.kind in (EvidenceKind.CHANGE, EvidenceKind.CONTROLLER):
            src = _clean_str(ref.source_ref)
            if src is not None:
                change_refs_tmp.setdefault(src, []).append(ref.id)
    change_refs_by_source_ref = {k: tuple(sorted(set(v))) for k, v in change_refs_tmp.items()}

    # 5. Classify changes conservatively
    proven_mutations, reconciliations, extra_change_gaps, change_counts = _classify_changes(
        changes,
        bundle.run_id,
        change_refs_by_source_ref,
        set(refs_by_id.keys()),
    )

    # 6. Filter active in-scope precedents
    active_precedents = _active_in_scope_precedents(
        precedents, context, bundle.affected_routes
    )

    # 7. Build and deterministically rank candidates
    ranked_eval = _build_evaluated_candidates(
        bundle,
        proven_mutations,
        reconciliations,
        active_precedents,
        context,
        refs_by_id,
        win_start_dt,
        win_end_dt,
        extra_change_gaps,
    )
    ranked_candidates = tuple(e.candidate for e in ranked_eval)

    # 8. Evaluate abstention policy (NEVER auto-CONFIRMED)
    blocking_gaps = [g for g in bundle.missing if _is_blocking_bundle_gap(g)]
    abstention_reasons: list[str] = []

    if not valid_window:
        abstention_reasons.append(
            f"invalid anomaly window [{bundle.window.start!r}, {bundle.window.end!r})"
        )
    if blocking_gaps:
        codes = sorted({g.code for g in blocking_gaps})
        abstention_reasons.append(
            f"unresolved blocking evidence gap(s): {', '.join(codes)}"
        )
    if not ranked_eval:
        abstention_reasons.append(
            "no eligible proven-mutation configuration change candidates found"
        )
    else:
        top_ev = ranked_eval[0]
        if not top_ev.has_supporting_telemetry:
            abstention_reasons.append(
                f"top candidate {top_ev.candidate.entity} ({top_ev.candidate.change_ref!r}) "
                "lacks supporting telemetry evidence (change or precedent alone cannot prove causation)"
            )
        if top_ev.temporal_relation == "after_window":
            abstention_reasons.append(
                f"top candidate {top_ev.candidate.entity} ({top_ev.candidate.change_ref!r}) "
                "occurred after the anomaly window ended"
            )
        if top_ev.temporal_relation == "unknown":
            abstention_reasons.append(
                f"top candidate {top_ev.candidate.entity} ({top_ev.candidate.change_ref!r}) "
                "lacks a valid timezone-aware timestamp to establish temporal ordering"
            )
        if top_ev.has_unapplied_reconciliation and not top_ev.application_verified:
            abstention_reasons.append(
                f"top candidate {top_ev.candidate.entity} ({top_ev.candidate.change_ref!r}) "
                "has failed/skipped reconciliation and no verified cluster application"
            )

    if abstention_reasons:
        reason, alternative = _build_abstained_explanation(
            abstention_reasons, ranked_eval, change_counts
        )
        return Attribution(
            id=_make_attribution_id(
                bundle, AttributionDecision.ABSTAINED, ranked_candidates, ()
            ),
            decision=AttributionDecision.ABSTAINED,
            ranked_candidates=CandidateSet(
                candidates=ranked_candidates,
                ranking_version=RANKING_VERSION,
                ranking_basis=RANKING_BASIS,
            ),
            findings=(),
            reason=reason,
            alternative=alternative,
            reviewer=None,
            correction_ref=None,
        )

    top_ev = ranked_eval[0]
    top_findings = top_ev.candidate.fields
    reason, alternative = _build_proposed_explanation(ranked_eval)
    top_correction_ref = (
        top_ev.matched_precedent_ids[0] if top_ev.matched_precedent_ids else None
    )

    return Attribution(
        id=_make_attribution_id(
            bundle, AttributionDecision.PROPOSED, ranked_candidates, top_findings
        ),
        decision=AttributionDecision.PROPOSED,
        ranked_candidates=CandidateSet(
            candidates=ranked_candidates,
            ranking_version=RANKING_VERSION,
            ranking_basis=RANKING_BASIS,
        ),
        findings=top_findings,
        reason=reason,
        alternative=alternative,
        reviewer=None,
        correction_ref=top_correction_ref,
    )
