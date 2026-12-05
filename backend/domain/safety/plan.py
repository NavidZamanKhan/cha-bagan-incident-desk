from dataclasses import asdict, replace
from hashlib import sha256
from typing import Any
from backend.contracts.enums import (
    ActionOperation, ApprovalState, AttributionDecision, GuardOutcome, IdempotencyClass, RecoveryLadder,
)
from backend.contracts.models import (
    Attribution, CauseCandidate, FieldFinding, ImpactAssessment, PlannedAction, RecoveryPlan, SafetySnapshot,
)
from backend.contracts.validation import canonical_payload_digest
from backend.domain.safety.chain import evaluate_guards

LADDER_ORDER: tuple[RecoveryLadder, ...] = tuple(RecoveryLadder) 
NON_MUTATING = {ActionOperation.ESCALATE, ActionOperation.REQUEST_REVIEW}
GIT_REMEDIATION = {ActionOperation.OPEN_REVERT_PR}  

def ladder_rank(level: RecoveryLadder) -> int:
    return LADDER_ORDER.index(level)

def action_digest(action: PlannedAction) -> str:
    body = asdict(replace(action, digest="", guards=None))
    for key in ("digest", "guards", "requires_approval"):
        body.pop(key)
    return canonical_payload_digest(body)

def top_candidate(attribution: Attribution) -> CauseCandidate | None:
    if attribution.decision is AttributionDecision.ABSTAINED:
        return None
    return next(iter(attribution.ranked_candidates.candidates), None)

def changed_fields(candidate: CauseCandidate) -> tuple[FieldFinding, ...]:
    fields = candidate.fields or (
        (FieldFinding(candidate.entity, candidate.field, candidate.previous, candidate.current, candidate.change_ref or ""),)
        if candidate.field else ()
    )
    return tuple(f for f in fields if f.previous is not None)

def evidence_refs(attribution: Attribution, candidate: CauseCandidate | None) -> tuple[str, ...]:
    findings = (*(candidate.fields if candidate else ()), *attribution.findings)
    return tuple(dict.fromkeys(ref for f in findings for ref in f.evidence_refs))


def _action(ladder, op, target, args, idem, reversible, undo, radius, effect, precondition, refs) -> PlannedAction:
    return PlannedAction(
        id="", ladder_level=ladder, operation=op, target=target, args=args,
        idempotency_class=idem, reversible=reversible, undo_description=undo, radius=radius,
        expected_effect=effect, precondition=precondition, requires_approval=False,
        evidence_refs=refs, digest="",
    )

def escalate_action(target: str, reason: str, refs: tuple[str, ...]) -> PlannedAction:
    return _action(RecoveryLadder.ESCALATE, ActionOperation.ESCALATE, target, {"reason": reason},
    IdempotencyClass.IDEMPOTENT, True, "Nothing to undo; a human takes over.", "none", "A human owns the next decision.", "Always allowed.", refs)

def proposed_actions(attribution: Attribution, impact: ImpactAssessment, snap: SafetySnapshot) -> list[PlannedAction]:
    candidate = top_candidate(attribution)
    refs = evidence_refs(attribution, candidate)
    if candidate is None:
        return [escalate_action(snap.target, f"No supported cause: {attribution.reason}", refs)]

    actions: list[PlannedAction] = []
    fields = changed_fields(candidate)
    route = impact.affected_routes[0] if impact.affected_routes else None

    if fields and route:
        actions.append(_action(
            RecoveryLadder.CIRCUIT_BREAK, ActionOperation.CIRCUIT_BREAK, f"route:{route}",
            {"route": route, "upstream": candidate.entity},
            IdempotencyClass.IDEMPOTENT, True, "Remove the circuit breaker on this route.",
            "single_route", f"Fail fast on {route} instead of queueing while the fix waits.",
            "Route still exists.", refs))

    if fields:
        actions.append(_action(
            RecoveryLadder.ROLL_BACK, ActionOperation.OPEN_REVERT_PR, candidate.entity,
            {"changes": [{"field": f.field, "from": f.current, "to": f.previous, "change_ref": f.change_ref} for f in fields]},
            IdempotencyClass.IDEMPOTENT, True, "Merge a revert of this revert PR.",
            "single_object", f"Restore {candidate.entity} to its values before {fields[0].change_ref}.",
            "; ".join(f"{f.field} == {f.current}" for f in fields), refs))

    actions.append(escalate_action(candidate.entity, f"Owner review of {candidate.mechanism}.", refs))
    return actions

def merge_candidates(base: list[PlannedAction], extra: tuple[PlannedAction, ...]) -> list[PlannedAction]:
    seen: set[tuple[Any, ...]] = set()
    merged: list[PlannedAction] = []
    for a in (*base, *extra):
        key = (a.ladder_level, a.operation, a.target)
        if key not in seen:
            seen.add(key)
            merged.append(a)
    return sorted(merged, key=lambda a: ladder_rank(a.ladder_level))  

def needs_approval(action: PlannedAction, outcome: GuardOutcome) -> bool:
    if action.operation in NON_MUTATING:
        return False
    if action.operation in GIT_REMEDIATION or action.requires_approval:
        return True
    safe_alone = (action.idempotency_class is IdempotencyClass.IDEMPOTENT and action.reversible and outcome is GuardOutcome.PASS)
    return not safe_alone

def plan_recovery(
    attribution: Attribution,
    impact: ImpactAssessment,
    policy: dict[str, Any],
    snapshot: SafetySnapshot,
    candidate_actions: tuple[PlannedAction, ...] = (),
) -> RecoveryPlan:
    plan_id = "plan-" + sha256(f"{snapshot.incident_id}:{attribution.id}".encode()).hexdigest()[:12]
    actions = merge_candidates(proposed_actions(attribution, impact, snapshot), candidate_actions)

    final: list[PlannedAction] = []
    for i, raw in enumerate(actions, start=1):
        a = replace(raw, id=f"{plan_id}-a{i}", guards=None)
        a = replace(a, digest=action_digest(a))
        trace = evaluate_guards(a, snapshot, policy)
        final.append(replace(a, guards=trace, requires_approval=needs_approval(a, trace.effective_decision)))

    return RecoveryPlan(
        plan_id=plan_id, version=1, incident_id=snapshot.incident_id, actions=tuple(final),
        proposer="domain.plan_recovery", policy_version=snapshot.policy_version,
        approval_state=ApprovalState.PENDING,
    )
