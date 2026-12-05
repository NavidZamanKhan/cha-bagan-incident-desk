"""Assemble conservative safety inputs from one verified replay run."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.contracts import (
    ActionOperation,
    Actor,
    AutonomyLevel,
    CommandRequest,
    EventEnvelope,
    IdempotencyClass,
    PlannedAction,
    RecoveryLadder,
    Run,
    SafetySnapshot,
    canonical_payload_digest,
)


def planned_action_from_command(command: CommandRequest) -> PlannedAction | None:
    payload = command.payload
    try:
        operation = ActionOperation(payload["operation"])
    except (KeyError, ValueError):
        return None
    target = payload.get("target")
    if not isinstance(target, str) or not target:
        return None
    # The API does not attest reversibility or blast radius. Until a verified
    # plan supplies those facts, require the named human approval.
    return PlannedAction(
        id=str(payload.get("action_id") or "unidentified"),
        ladder_level=RecoveryLadder.ESCALATE,
        operation=operation, target=target, args=dict(payload.get("args") or {}),
        idempotency_class=IdempotencyClass.NON_IDEMPOTENT,
        reversible=False, undo_description="", radius="unknown",
        expected_effect="unverified", precondition="unverified",
        requires_approval=True,
        evidence_refs=tuple(payload.get("evidence_refs") or ()),
        digest=canonical_payload_digest(payload),
    )


def _controller_state(context: dict[str, Any], repository: str) -> str | None:
    controllers = context.get("controllers")
    if controllers == []:
        return "none"  # Explicit, verified inventory says no controller exists.
    if not isinstance(controllers, list):
        return None
    matches = [item for item in controllers if isinstance(item, dict)
               and item.get("path") == repository]
    if len(matches) != 1:
        return None
    ctl = matches[0]
    if (ctl.get("name") != "argocd" or not isinstance(ctl.get("self_heal"), bool)
            or not isinstance(ctl.get("auto_sync"), bool)
            or not (ctl["self_heal"] or ctl["auto_sync"])):
        return None
    state = "argocd:self_heal" if ctl["self_heal"] else "argocd:auto_sync"
    window = ctl.get("sync_window")
    if window is None:
        return state
    if window == "deny":
        return f"{state};sync_window=deny"
    if window == "allow":
        return state
    return None


def build_safety_snapshot(
    command: CommandRequest, actor: Actor, run: Run,
    events: tuple[EventEnvelope, ...], fixture: dict[str, Any],
    autonomy: AutonomyLevel, kill_state: dict[str, Any],
    approval_refs: tuple[str, ...] = (), recent_actions: int = 0,
) -> SafetySnapshot | None:
    if not events or command.incident_id != events[0].stream_id or run.id != events[0].run_id:
        return None
    if command.run_id is not None and command.run_id != run.id:
        return None
    target = command.payload.get("target")
    revision = command.payload.get("target_revision")
    refs = tuple(command.payload.get("evidence_refs") or ())
    persisted_refs = {ref for event in events if event.run_id == run.id
                      for ref in (*event.evidence_refs, *(event.payload.get("evidence_refs") or ())) }
    if not target or not revision or not refs or not set(refs) <= persisted_refs:
        return None
    def matches_target(item: dict[str, Any]) -> bool:
        name = item.get("object_name")
        kind = item.get("object_kind")
        return name == target or (isinstance(kind, str) and isinstance(name, str)
                                  and f"{kind}/{name}" == target)

    candidates = [item for item in fixture.get("config_revisions", ())
                  if matches_target(item) and item.get("commit_sha") == revision]
    if not candidates:
        return None
    try:
        observed = max(datetime.fromisoformat(item["committed_at"]) for item in candidates)
        as_of = datetime.fromisoformat(run.original_window.end)
    except (KeyError, TypeError, ValueError):
        return None
    if observed > as_of:
        return None
    latest_for_target = [item for item in fixture.get("config_revisions", ())
                         if matches_target(item)
                         and item.get("committed_at") and
                         datetime.fromisoformat(item["committed_at"]) <= as_of]
    if not latest_for_target or max(item["committed_at"] for item in latest_for_target) != max(
        item["committed_at"] for item in candidates
    ):
        return None
    repositories = {item.get("repository") for item in candidates}
    controller = (_controller_state(fixture.get("context") or {}, repositories.pop())
                  if len(repositories) == 1 else None)
    human_change = max((item["committed_at"] for item in candidates
                        if item.get("author", "").endswith("@kolapata.example")), default=None)
    source_refs = tuple(f"fixture:{run.dataset_ref}#config_revisions/{item['id']}"
                        for item in candidates)
    if controller is not None:
        source_refs += (f"fixture:{run.dataset_ref}#context/controllers",)
    return SafetySnapshot(
        incident_id=command.incident_id, incident_version=events[-1].stream_version,
        target=target, target_revision=revision, controller_state=controller,
        actor=actor, autonomy_level=autonomy,
        kill_switch_enabled=bool(kill_state["kill_enabled"]),
        kill_version=int(kill_state["version"]),
        policy_version=str(command.payload.get("policy_version") or run.config_version),
        evaluated_at=run.original_window.end, human_change_at=human_change,
        emergency_change=any(bool(item.get("is_emergency")) for item in candidates),
        approval_refs=approval_refs, evidence_refs=tuple(dict.fromkeys((*refs, *source_refs))),
        recent_action_count_1h=recent_actions,
    )
