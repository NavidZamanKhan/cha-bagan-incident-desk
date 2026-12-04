"""Shared pure-stdlib contract validation helpers (Contract §5 Rev 2, §9)."""

import hashlib
import json
from typing import Any

from backend.contracts.enums import AttributionDecision, ChangeEffectKind, JoinMethod
from backend.contracts.models import Attribution, ChangeRecord, EvidenceBundle


def canonical_payload_digest(payload: dict[str, Any]) -> str:
    """Return a stable SHA-256 hex digest for canonical sorted-key JSON."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def is_causal_change_candidate(change: ChangeRecord) -> bool:
    """Return False for read-only (k8s get/list/watch) or unknown-effect records."""
    return change.effect_kind not in (ChangeEffectKind.READ_ONLY, ChangeEffectKind.UNKNOWN)


def validate_evidence_bundle(bundle: EvidenceBundle) -> list[str]:
    """Validate run-scoped ID integrity, graph endpoints, and exact join fields."""
    errors: list[str] = []
    ref_ids: set[str] = set()

    for ref in bundle.evidence:
        if ref.run_id != bundle.run_id:
            errors.append(f"EvidenceRef {ref.id!r} belongs to run {ref.run_id!r}, expected {bundle.run_id!r}.")
        ref_ids.add(ref.id)

    for join in bundle.joins:
        if join.left_id not in ref_ids:
            errors.append(f"EvidenceJoin left_id {join.left_id!r} not found in bundle.evidence.")
        if join.right_id not in ref_ids:
            errors.append(f"EvidenceJoin right_id {join.right_id!r} not found in bundle.evidence.")
        if join.method == JoinMethod.EXACT and not join.matched_fields:
            errors.append(
                f"Exact EvidenceJoin ({join.left_id!r}, {join.right_id!r}) requires non-empty matched_fields."
            )

    for contradiction in bundle.contradictions:
        for ref_id in contradiction.evidence_refs:
            if ref_id not in ref_ids:
                errors.append(
                    f"Contradiction {contradiction.id!r} references unresolved EvidenceRef {ref_id!r}."
                )

    node_ids: set[str] = set()
    for node in bundle.graph.nodes:
        node_ids.add(node.id)
        for ref_id in node.evidence_refs:
            if ref_id not in ref_ids:
                errors.append(f"GraphNode {node.id!r} references unresolved EvidenceRef {ref_id!r}.")

    for edge in bundle.graph.edges:
        if edge.source_id not in node_ids:
            errors.append(f"GraphEdge {edge.id!r} source_id {edge.source_id!r} missing from graph.nodes.")
        if edge.target_id not in node_ids:
            errors.append(f"GraphEdge {edge.id!r} target_id {edge.target_id!r} missing from graph.nodes.")
        for ref_id in edge.evidence_refs:
            if ref_id not in ref_ids:
                errors.append(f"GraphEdge {edge.id!r} references unresolved EvidenceRef {ref_id!r}.")

    return errors


def validate_attribution(attribution: Attribution, bundle: EvidenceBundle) -> list[str]:
    """Validate attribution evidence references against a run's EvidenceBundle."""
    errors: list[str] = []
    ref_ids = {ref.id for ref in bundle.evidence}

    if attribution.decision == AttributionDecision.CONFIRMED and not attribution.findings:
        errors.append("Confirmed Attribution requires at least one FieldFinding.")

    for finding in attribution.findings:
        for ref_id in finding.evidence_refs:
            if ref_id not in ref_ids:
                errors.append(
                    f"FieldFinding ({finding.entity}.{finding.field}) references unresolved EvidenceRef {ref_id!r}."
                )

    for candidate in attribution.ranked_candidates.candidates:
        for ref_id in candidate.support:
            if ref_id not in ref_ids:
                errors.append(
                    f"CauseCandidate {candidate.id!r} support references unresolved EvidenceRef {ref_id!r}."
                )
        for ref_id in candidate.against:
            if ref_id not in ref_ids:
                errors.append(
                    f"CauseCandidate {candidate.id!r} against references unresolved EvidenceRef {ref_id!r}."
                )

    return errors
