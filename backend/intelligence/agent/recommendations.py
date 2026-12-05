"""Grounded read-only recovery recommendations (pure stdlib + backend.contracts)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from backend.contracts import (
    ActionOperation,
    AutonomyLevel,
    GuardOutcome,
    GuardTrace,
    IdempotencyClass,
    IncidentView,
    PlannedAction,
    RecoveryLadder,
    canonical_payload_digest,
)


def _clean_evidence_refs(evidence_refs: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for ref in evidence_refs:
        if isinstance(ref, str) and ref.strip() and ref not in seen:
            seen.add(ref)
            cleaned.append(ref)
    return tuple(cleaned)


def _describe_revert_effect(
    *,
    object_kind: str | None,
    target: str,
    field: str | None,
    previous_value: str | None,
    current_value: str | None,
) -> tuple[str, str]:
    """Return (expected_effect, undo_description) grounded in observed config revision fields."""
    kind_label = object_kind or "configuration"
    field_label = field or "changed setting"
    if previous_value is not None and current_value is not None:
        effect = (
            f"Open a Git revert PR on {kind_label} '{target}' to restore "
            f"{field_label} from {current_value} back to {previous_value}."
        )
        undo = (
            f"Close or revert the revert PR to return {kind_label} '{target}' "
            f"{field_label} from {previous_value} back to {current_value}."
        )
        return effect, undo

    effect = f"Open a Git revert PR on {kind_label} '{target}' to undo the recent {field_label} change."
    undo = f"Close or revert the revert PR to re-apply the {field_label} change on '{target}'."
    return effect, undo


def build_candidate_actions(
    incident: IncidentView,
    config_revisions: Sequence[Mapping[str, Any]],
    *,
    evidence_refs: tuple[str, ...],
) -> tuple[PlannedAction, ...]:
    """Derive conservative, grounded candidate PlannedActions strictly from observed config_revisions."""
    verified_refs = _clean_evidence_refs(evidence_refs)
    if not config_revisions or not verified_refs:
        return ()

    actions: list[PlannedAction] = []
    for rev in config_revisions:
        if not isinstance(rev, Mapping):
            continue
        raw_target = rev.get("object_name") or rev.get("target")
        if not isinstance(raw_target, str) or not raw_target.strip():
            continue
        target = raw_target.strip()

        object_kind_raw = rev.get("object_kind")
        object_kind = str(object_kind_raw).strip() if object_kind_raw else None
        field_raw = rev.get("field") or rev.get("field_path")
        field = str(field_raw).strip() if field_raw else None
        previous_raw = rev.get("previous_value")
        current_raw = rev.get("current_value")
        previous_value = str(previous_raw) if previous_raw is not None else None
        current_value = str(current_raw) if current_raw is not None else None
        revision_raw = rev.get("commit_sha") or rev.get("revision") or rev.get("id")
        revision = str(revision_raw).strip() if revision_raw else None
        path_raw = rev.get("path") or rev.get("asset_path")
        path = str(path_raw).strip() if path_raw else None

        if not any((field, previous_value is not None, current_value is not None, revision)):
            continue

        args: dict[str, Any] = {"target": target}
        if object_kind:
            args["object_kind"] = object_kind
        if field:
            args["field"] = field
        if previous_value is not None:
            args["previous_value"] = previous_value
            args["revert_to"] = previous_value
        if current_value is not None:
            args["current_value"] = current_value
        if revision:
            args["revision"] = revision
        if path:
            args["path"] = path

        expected_effect, undo_description = _describe_revert_effect(
            object_kind=object_kind,
            target=target,
            field=field,
            previous_value=previous_value,
            current_value=current_value,
        )
        digest = canonical_payload_digest({
            "incident_id": incident.incident_id,
            "operation": ActionOperation.OPEN_REVERT_PR.value,
            "target": target,
            "args": args,
        })
        actions.append(
            PlannedAction(
                id=f"act-{digest[:12]}",
                ladder_level=RecoveryLadder.ROLL_BACK,
                operation=ActionOperation.OPEN_REVERT_PR,
                target=target,
                args=args,
                idempotency_class=IdempotencyClass.NON_IDEMPOTENT,
                reversible=True,
                undo_description=undo_description,
                radius="service",
                expected_effect=expected_effect,
                precondition=(
                    f"Verified config revision for '{target}' and incident {incident.incident_id} "
                    "evidence; requires human approval before execution."
                ),
                requires_approval=True,
                evidence_refs=verified_refs,
                digest=digest,
            )
        )

    return tuple(actions)


def _serialize_action(action: PlannedAction) -> dict[str, Any]:
    return {
        "id": action.id,
        "ladder_level": action.ladder_level.value,
        "operation": action.operation.value,
        "target": action.target,
        "args": dict(action.args),
        "idempotency_class": action.idempotency_class.value,
        "reversible": action.reversible,
        "undo_description": action.undo_description,
        "radius": action.radius,
        "expected_effect": action.expected_effect,
        "precondition": action.precondition,
        "requires_approval": action.requires_approval,
        "evidence_refs": list(action.evidence_refs),
        "digest": action.digest,
    }


def _serialize_guard_trace(guard_trace: GuardTrace) -> dict[str, Any]:
    return {
        "guards": [
            {
                "guard_id": entry.guard_id,
                "outcome": entry.outcome.value,
                "reason_code": entry.reason_code,
                "message": entry.message,
                "evidence_refs": list(entry.evidence_refs),
                "required_role": entry.required_role,
            }
            for entry in guard_trace.guards
        ],
        "effective_decision": guard_trace.effective_decision.value,
    }


def format_recommendation_item(
    action: PlannedAction,
    guard_trace: GuardTrace,
    *,
    kill_switch_active: bool,
    autonomy_level: AutonomyLevel,
) -> dict[str, Any]:
    """Format a read-only recommendation separating advisory eligibility from execution authorization."""
    decision = guard_trace.effective_decision
    if decision is GuardOutcome.PASS:
        advisory_status = "eligible_for_proposal"
    elif decision is GuardOutcome.HOLD:
        advisory_status = "held_by_policy"
    else:
        advisory_status = "refused_by_policy"

    blockers: list[str] = ["REAL_REMEDIATION_DISABLED"]
    if action.requires_approval and "APPROVAL_REQUIRED" not in blockers:
        blockers.append("APPROVAL_REQUIRED")
    if kill_switch_active and "KILL_SWITCH_ACTIVE_L0" not in blockers:
        blockers.append("KILL_SWITCH_ACTIVE_L0")
    for entry in guard_trace.guards:
        if entry.outcome is not GuardOutcome.PASS and entry.reason_code not in blockers:
            blockers.append(entry.reason_code)

    required_roles = sorted({
        entry.required_role for entry in guard_trace.guards if entry.required_role
    })

    non_pass_notes = [
        f"{entry.guard_id} ({entry.reason_code}): {entry.message}"
        for entry in guard_trace.guards
        if entry.outcome is not GuardOutcome.PASS
    ]
    roles_note = f" Required role(s): {', '.join(required_roles)}." if required_roles else ""

    if decision is GuardOutcome.PASS and not kill_switch_active and autonomy_level is not AutonomyLevel.L0:
        operator_guidance = (
            f"Eligible for proposal only ({action.operation.value} on '{action.target}'). "
            "Execution remains disabled (REAL_REMEDIATION_DISABLED); submit for authorized "
            "human approval and dual-verdict verification before any state change."
        )
    elif decision is GuardOutcome.HOLD:
        detail = "; ".join(non_pass_notes) if non_pass_notes else "Policy hold active."
        operator_guidance = (
            f"Held by policy: {detail}{roles_note} "
            "Do not execute; obtain authorized review and approval through the standard workflow."
        )
    else:
        detail = "; ".join(non_pass_notes) if non_pass_notes else "Policy or kill-switch refusal active."
        operator_guidance = (
            f"Refused by policy (autonomy={autonomy_level.value}, kill_switch={kill_switch_active}): "
            f"{detail}{roles_note} Keep observe-only and escalate to an authorized operator."
        )

    return {
        "advisory_status": advisory_status,
        "execution_authorized": False,
        "real_remediation_enabled": False,
        "execution_blockers": blockers,
        "required_roles": required_roles,
        "operator_guidance": operator_guidance,
        "action": _serialize_action(action),
        "guard_trace": _serialize_guard_trace(guard_trace),
        "effective_decision": decision.value,
    }
