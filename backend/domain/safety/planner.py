"""Canonical pure-domain recovery planner (`PlanRecoveryFn`)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from backend.contracts import canonical_payload_digest
from backend.contracts.enums import (
    ActionOperation,
    ApprovalState,
    AttributionDecision,
    GuardOutcome,
    IdempotencyClass,
    RecoveryLadder,
    Severity,
)
from backend.contracts.models import (
    Attribution,
    CauseCandidate,
    FieldFinding,
    GuardEntry,
    GuardTrace,
    ImpactAssessment,
    PlannedAction,
    RecoveryPlan,
    SafetySnapshot,
)
from backend.domain.safety.chain import evaluate_guards
from backend.domain.safety.helpers import approver_role, mutates

LADDER_ORDER: dict[RecoveryLadder, int] = {
    RecoveryLadder.RETRY_WITH_BACKOFF: 0,
    RecoveryLadder.REFRESH: 1,
    RecoveryLadder.CIRCUIT_BREAK: 2,
    RecoveryLadder.FALL_BACK: 3,
    RecoveryLadder.ROLL_BACK: 4,
    RecoveryLadder.QUARANTINE: 5,
    RecoveryLadder.ESCALATE: 6,
}

_STRUCTURALLY_UNSAFE_REFUSALS: frozenset[str] = frozenset(
    {"CONTROLLER_CONFLICT", "ACTION_BUDGET_EXHAUSTED"}
)


def _dedupe_refs(refs: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for ref in refs:
        if isinstance(ref, str) and ref.strip() and ref not in seen:
            seen.add(ref)
            ordered.append(ref)
    return tuple(ordered)


def _grounded_attribution_refs(attribution: Attribution) -> tuple[str, ...]:
    """Collect deduplicated evidence refs strictly from validated attribution artifacts."""
    refs: list[str] = []
    for finding in attribution.findings:
        refs.extend(finding.evidence_refs)
    for candidate in attribution.ranked_candidates.candidates:
        refs.extend(candidate.support)
        for field in candidate.fields:
            refs.extend(field.evidence_refs)
    return _dedupe_refs(tuple(refs))


def _primary_attribution_details(
    attribution: Attribution,
    snapshot: SafetySnapshot,
) -> tuple[str, str, str | None, str | None, str | None, str | None]:
    """Return (target, mechanism, field, previous, current, change_ref)."""
    primary_candidate: CauseCandidate | None = (
        attribution.ranked_candidates.candidates[0]
        if attribution.ranked_candidates.candidates
        else None
    )
    primary_finding: FieldFinding | None = (
        attribution.findings[0]
        if attribution.findings
        else (primary_candidate.fields[0] if primary_candidate and primary_candidate.fields else None)
    )

    target = snapshot.target.strip()
    if primary_finding is not None and primary_finding.entity.strip():
        target = primary_finding.entity.strip()
    elif primary_candidate is not None and primary_candidate.entity.strip():
        target = primary_candidate.entity.strip()

    mechanism = (
        primary_candidate.mechanism.strip().lower()
        if primary_candidate is not None and primary_candidate.mechanism.strip()
        else "unknown"
    )
    field = (
        primary_finding.field.strip()
        if primary_finding is not None and primary_finding.field
        else (primary_candidate.field.strip() if primary_candidate and primary_candidate.field else None)
    )
    previous = (
        primary_finding.previous
        if primary_finding is not None and primary_finding.previous is not None
        else (primary_candidate.previous if primary_candidate else None)
    )
    current = (
        primary_finding.current
        if primary_finding is not None and primary_finding.current is not None
        else (primary_candidate.current if primary_candidate else None)
    )
    change_ref = (
        primary_finding.change_ref
        if primary_finding is not None and primary_finding.change_ref
        else (
            primary_candidate.change_ref
            if primary_candidate and primary_candidate.change_ref
            else snapshot.target_revision
        )
    )
    return target, mechanism, field, previous, current, change_ref


def _compute_radius(impact: ImpactAssessment, target: str) -> str:
    if impact.severity is Severity.SEV_3:
        return "none"
    if impact.severity is Severity.SEV_2:
        if any(route.startswith("pod:") for route in impact.affected_routes):
            return "single_pod"
        if len(impact.affected_routes) == 1:
            return "single_route"
    if target.startswith(("DestinationRule/", "VirtualService/", "PeerAuthentication/")):
        return "service"
    return "service"


def _build_action(
    *,
    incident_id: str,
    ladder_level: RecoveryLadder,
    operation: ActionOperation,
    target: str,
    args: dict[str, Any],
    idempotency_class: IdempotencyClass,
    reversible: bool,
    undo_description: str,
    radius: str,
    expected_effect: str,
    precondition: str,
    requires_approval: bool,
    evidence_refs: tuple[str, ...],
) -> PlannedAction:
    digest = canonical_payload_digest(
        {
            "incident_id": incident_id,
            "ladder_level": ladder_level.value,
            "operation": operation.value,
            "target": target,
            "args": args,
        }
    )
    return PlannedAction(
        id=f"act-{digest[:12]}",
        ladder_level=ladder_level,
        operation=operation,
        target=target,
        args=dict(args),
        idempotency_class=idempotency_class,
        reversible=reversible,
        undo_description=undo_description,
        radius=radius,
        expected_effect=expected_effect,
        precondition=precondition,
        requires_approval=requires_approval,
        evidence_refs=evidence_refs,
        digest=digest,
    )


def _synthesize_default_actions(
    *,
    attribution: Attribution,
    impact: ImpactAssessment,
    snapshot: SafetySnapshot,
    grounded_refs: tuple[str, ...],
) -> tuple[PlannedAction, ...]:
    target, mechanism, field, previous, current, change_ref = _primary_attribution_details(
        attribution, snapshot
    )
    radius = _compute_radius(impact, target)

    if impact.severity is Severity.SEV_3:
        return (
            _build_action(
                incident_id=snapshot.incident_id,
                ladder_level=RecoveryLadder.ESCALATE,
                operation=ActionOperation.REQUEST_REVIEW,
                target=target,
                args={"target": target, "severity": impact.severity.value, "reason": impact.severity_reason},
                idempotency_class=IdempotencyClass.IDEMPOTENT,
                reversible=True,
                undo_description="Read-only review request; no infrastructure mutation required.",
                radius="none",
                expected_effect="Trigger operator review without mutating production configuration.",
                precondition=f"Measured SEV-3 impact on {target}.",
                requires_approval=True,
                evidence_refs=grounded_refs,
            ),
        )

    if change_ref is not None or previous is not None:
        args: dict[str, Any] = {"target": target}
        rev = snapshot.target_revision or change_ref
        if rev:
            args["target_revision"] = rev
        if change_ref:
            args["change_ref"] = change_ref
        if field:
            args["field"] = field
        if previous is not None:
            args["previous_value"] = previous
            args["revert_to"] = previous
        if current is not None:
            args["current_value"] = current
        field_desc = field or "configuration"
        if previous is not None and current is not None:
            effect = f"Open a Git revert PR on '{target}' to restore {field_desc} from {current} to {previous}."
            undo = f"Close or revert the revert PR to return '{target}' {field_desc} to {current}."
        else:
            effect = f"Open a Git revert PR on '{target}' to roll back {field_desc} change ({rev or 'latest'})."
            undo = f"Close or revert the revert PR to re-apply the {field_desc} change on '{target}'."
        return (
            _build_action(
                incident_id=snapshot.incident_id,
                ladder_level=RecoveryLadder.ROLL_BACK,
                operation=ActionOperation.OPEN_REVERT_PR,
                target=target,
                args=args,
                idempotency_class=IdempotencyClass.NON_IDEMPOTENT,
                reversible=True,
                undo_description=undo,
                radius=radius,
                expected_effect=effect,
                precondition=f"Confirmed attribution {attribution.id} and human approval before execution.",
                requires_approval=True,
                evidence_refs=grounded_refs,
            ),
        )

    if "canary" in mechanism:
        return (
            _build_action(
                incident_id=snapshot.incident_id,
                ladder_level=RecoveryLadder.QUARANTINE,
                operation=ActionOperation.QUARANTINE,
                target=target,
                args={"target": target, "mechanism": mechanism},
                idempotency_class=IdempotencyClass.IDEMPOTENT,
                reversible=True,
                undo_description=f"Remove quarantine label/weight override on '{target}' once verified.",
                radius=radius,
                expected_effect=f"Shift traffic away from degraded canary subset on '{target}'.",
                precondition=f"Confirmed canary attribution {attribution.id} and human approval.",
                requires_approval=True,
                evidence_refs=grounded_refs,
            ),
        )

    if any(token in mechanism for token in ("retry", "amplification", "overload")):
        return (
            _build_action(
                incident_id=snapshot.incident_id,
                ladder_level=RecoveryLadder.CIRCUIT_BREAK,
                operation=ActionOperation.CIRCUIT_BREAK,
                target=target,
                args={"target": target, "mechanism": mechanism},
                idempotency_class=IdempotencyClass.IDEMPOTENT,
                reversible=True,
                undo_description=f"Restore previous circuit-breaker / retry policy on '{target}'.",
                radius=radius,
                expected_effect=f"Cap retry amplification and shed excess load toward '{target}'.",
                precondition=f"Confirmed overload/retry attribution {attribution.id} and human approval.",
                requires_approval=True,
                evidence_refs=grounded_refs,
            ),
        )

    return (
        _build_action(
            incident_id=snapshot.incident_id,
            ladder_level=RecoveryLadder.ESCALATE,
            operation=ActionOperation.ESCALATE,
            target=target,
            args={"target": target, "mechanism": mechanism},
            idempotency_class=IdempotencyClass.IDEMPOTENT,
            reversible=True,
            undo_description="No automated change applied; escalation is informational.",
            radius="none",
            expected_effect=f"Escalate incident on '{target}' to {approver_role(target)} for manual triage.",
            precondition=f"Confirmed attribution {attribution.id}; no automated remediation selected.",
            requires_approval=True,
            evidence_refs=grounded_refs,
        ),
    )


def _escalation_action(
    *,
    snapshot: SafetySnapshot,
    operation: ActionOperation,
    target: str,
    reason_codes: tuple[str, ...],
    required_role: str,
    detail: str,
    grounded_refs: tuple[str, ...],
    policy: dict[str, Any],
) -> PlannedAction:
    base = _build_action(
        incident_id=snapshot.incident_id,
        ladder_level=RecoveryLadder.ESCALATE,
        operation=operation,
        target=target,
        args={
            "target": target,
            "reason_codes": list(reason_codes),
            "required_role": required_role,
        },
        idempotency_class=IdempotencyClass.IDEMPOTENT,
        reversible=True,
        undo_description="Non-mutating review/escalation step; no state change to undo.",
        radius="none",
        expected_effect=detail,
        precondition=f"Escalate to {required_role} ({', '.join(reason_codes) or 'SAFETY_HOLD'}).",
        requires_approval=True,
        evidence_refs=grounded_refs,
    )
    trace = evaluate_guards(base, snapshot, policy)
    return replace(base, guards=trace)


def plan_recovery(
    attribution: Attribution,
    impact: ImpactAssessment,
    policy: dict[str, Any],
    snapshot: SafetySnapshot,
    candidate_actions: tuple[PlannedAction, ...] = (),
) -> RecoveryPlan:
    """Plan ordered, safety-checked, evidence-grounded recovery actions."""
    if not isinstance(attribution, Attribution) or attribution.decision is not AttributionDecision.CONFIRMED:
        raise ValueError("Confirmed attribution is required to plan recovery")
    if not isinstance(impact, ImpactAssessment) or impact.severity is Severity.UNATTRIBUTED:
        raise ValueError("Measured impact assessment is required to plan recovery")
    if (
        not isinstance(snapshot, SafetySnapshot)
        or not snapshot.incident_id.strip()
        or not snapshot.target.strip()
    ):
        raise ValueError("Valid SafetySnapshot is required to plan recovery")

    grounded_refs = _grounded_attribution_refs(attribution)
    if not grounded_refs:
        raise ValueError("Insufficient evidence: confirmed attribution carries no grounded evidence references")
    grounded_set = set(grounded_refs)

    validated_candidates: list[PlannedAction] = []
    if candidate_actions:
        for candidate in candidate_actions:
            if not isinstance(candidate, PlannedAction):
                raise ValueError("All candidate_actions must be PlannedAction instances")
            cand_refs = _dedupe_refs(candidate.evidence_refs)
            if not cand_refs or not set(cand_refs) <= grounded_set:
                continue
            digest = candidate.digest.strip() if candidate.digest and candidate.digest.strip() else canonical_payload_digest(
                {
                    "incident_id": snapshot.incident_id,
                    "ladder_level": candidate.ladder_level.value,
                    "operation": candidate.operation.value,
                    "target": candidate.target,
                    "args": candidate.args,
                }
            )
            validated_candidates.append(
                replace(
                    candidate,
                    evidence_refs=cand_refs,
                    digest=digest,
                    requires_approval=True,
                )
            )
        if not validated_candidates:
            raise ValueError("Candidate actions contain ungrounded or empty evidence references")
    else:
        validated_candidates.extend(
            _synthesize_default_actions(
                attribution=attribution,
                impact=impact,
                snapshot=snapshot,
                grounded_refs=grounded_refs,
            )
        )

    final_actions: list[PlannedAction] = []
    for candidate in validated_candidates:
        trace: GuardTrace = evaluate_guards(candidate, snapshot, policy)
        if not mutates(candidate):
            final_actions.append(replace(candidate, requires_approval=True, guards=trace))
            continue

        refuses: list[GuardEntry] = [g for g in trace.guards if g.outcome is GuardOutcome.REFUSE]
        holds: list[GuardEntry] = [g for g in trace.guards if g.outcome is GuardOutcome.HOLD]
        refuse_codes = tuple(dict.fromkeys(g.reason_code for g in refuses))
        hold_codes = tuple(dict.fromkeys(g.reason_code for g in holds))

        structurally_unsafe = (
            bool(set(refuse_codes) & _STRUCTURALLY_UNSAFE_REFUSALS)
            or candidate.idempotency_class is IdempotencyClass.IRREVERSIBLE
            or not candidate.reversible
            or not candidate.undo_description.strip()
        )
        if structurally_unsafe:
            reasons = list(refuse_codes)
            if candidate.idempotency_class is IdempotencyClass.IRREVERSIBLE or not candidate.reversible:
                reasons.append("IRREVERSIBLE_ACTION")
            elif not candidate.undo_description.strip():
                reasons.append("MISSING_UNDO_DESCRIPTION")
            role = next((g.required_role for g in refuses if g.required_role), None) or approver_role(candidate.target)
            reason_summary = "; ".join(g.message for g in refuses) or "Candidate action is irreversible or lacks undo steps."
            final_actions.append(
                _escalation_action(
                    snapshot=snapshot,
                    operation=ActionOperation.ESCALATE,
                    target=candidate.target,
                    reason_codes=tuple(dict.fromkeys(reasons)),
                    required_role=role,
                    detail=f"Dropped unsafe action '{candidate.operation.value}' on '{candidate.target}': {reason_summary}",
                    grounded_refs=candidate.evidence_refs,
                    policy=policy,
                )
            )
            continue

        # Structurally reversible action: retain with explicit GuardTrace & approval requirement.
        precondition = candidate.precondition
        if "AUTONOMY_LEVEL" in refuse_codes:
            precondition = f"Blocked by kill switch or L0 autonomy ({precondition})"
        final_actions.append(
            replace(
                candidate,
                requires_approval=True,
                precondition=precondition,
                guards=trace,
            )
        )

        if "AUTONOMY_LEVEL" in refuse_codes:
            role = next((g.required_role for g in refuses if g.required_role), None) or "sre_lead"
            final_actions.append(
                _escalation_action(
                    snapshot=snapshot,
                    operation=ActionOperation.REQUEST_REVIEW,
                    target=candidate.target,
                    reason_codes=refuse_codes,
                    required_role=role,
                    detail=f"Kill switch or L0 active: observe-only review requested for '{candidate.target}'.",
                    grounded_refs=candidate.evidence_refs,
                    policy=policy,
                )
            )
        elif hold_codes:
            role = next((g.required_role for g in holds if g.required_role), None) or approver_role(candidate.target)
            hold_detail = "; ".join(g.message for g in holds)
            final_actions.append(
                _escalation_action(
                    snapshot=snapshot,
                    operation=ActionOperation.REQUEST_REVIEW,
                    target=candidate.target,
                    reason_codes=hold_codes,
                    required_role=role,
                    detail=f"Safety hold active for '{candidate.target}' ({', '.join(hold_codes)}): {hold_detail}",
                    grounded_refs=candidate.evidence_refs,
                    policy=policy,
                )
            )

    if not final_actions:
        final_actions.append(
            _escalation_action(
                snapshot=snapshot,
                operation=ActionOperation.ESCALATE,
                target=snapshot.target,
                reason_codes=("NO_SAFE_ACTION",),
                required_role=approver_role(snapshot.target),
                detail=f"No safe automated action available for '{snapshot.target}'; escalate to human operator.",
                grounded_refs=grounded_refs,
                policy=policy,
            )
        )

    deduped: dict[tuple[ActionOperation, str, str], PlannedAction] = {}
    for act in final_actions:
        deduped.setdefault((act.operation, act.target, act.digest), act)

    ordered_actions = tuple(
        sorted(
            deduped.values(),
            key=lambda a: (LADDER_ORDER[a.ladder_level], a.operation.value, a.target, a.id),
        )
    )
    plan_digest = canonical_payload_digest(
        {
            "incident_id": snapshot.incident_id,
            "attribution_id": attribution.id,
            "severity": impact.severity.value,
            "action_digests": [a.digest for a in ordered_actions],
        }
    )
    policy_version = snapshot.policy_version or str(policy.get("config_version") or "contract-v0.1")
    return RecoveryPlan(
        plan_id=f"plan-{plan_digest[:12]}",
        version=1,
        incident_id=snapshot.incident_id,
        actions=ordered_actions,
        proposer="domain:recovery-planner",
        policy_version=policy_version,
        approval_state=ApprovalState.PENDING,
    )
