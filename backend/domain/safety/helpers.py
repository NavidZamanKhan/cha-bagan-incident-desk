from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from backend.contracts.enums import ActionOperation, GuardOutcome
from backend.contracts.models import GuardEntry, PlannedAction, SafetySnapshot

Check = Callable[[PlannedAction, SafetySnapshot, dict[str, Any]], GuardEntry]

DEFAULT_POLICY: dict[str, Any] = {
    "human_change_hold_minutes": 30,
    "max_actions_per_hour": 3,
    "l3_operations": ["retry_with_backoff", "refresh", "circuit_break"],
    "auto_radius": ["single_route", "single_replica", "single_pod", "single_object"],
}

def load_policy(policy: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_POLICY)
    if policy:
        if isinstance(policy.get("safety"), dict):
            merged.update(policy["safety"])
        merged.update({k: v for k, v in policy.items() if k in DEFAULT_POLICY})
    return merged

NON_MUTATING = {ActionOperation.ESCALATE, ActionOperation.REQUEST_REVIEW}
OUT_OF_BAND = {
    ActionOperation.APPLY_SIMULATED_ACTION, ActionOperation.ROLL_BACK, ActionOperation.CIRCUIT_BREAK,
    ActionOperation.FALL_BACK, ActionOperation.QUARANTINE, ActionOperation.REFRESH,
}

def mutates(action: PlannedAction) -> bool:
    return action.operation not in NON_MUTATING

def approved(snap: SafetySnapshot) -> bool:
    return bool(snap.approval_refs)

def approver_role(target: str) -> str:
    mesh = ("DestinationRule/", "VirtualService/", "PeerAuthentication/")
    return "mesh_owner" if target.startswith(mesh) else "sre_on_call"

def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

@dataclass(frozen=True)
class ControllerInfo:
    known: bool
    name: str | None = None
    self_heal: bool = False
    deny_window: bool = False

def parse_controller_state(state: str | None) -> ControllerInfo:
    if state is None or not state.strip():
        return ControllerInfo(known=False)
    text = state.strip().lower()
    if text in ("none", "absent", "manual"):
        return ControllerInfo(known=True)
    head, _, rest = text.partition(";")
    name, _, mode = head.partition(":")
    if not name.strip():
        return ControllerInfo(known=False)
    flags = {mode.strip()} | {p.strip() for p in rest.split(";") if p.strip()}
    self_heal = any(f.replace("-", "_") in ("self_heal", "self_heal=true", "selfheal") for f in flags)
    deny = any(f in ("sync_window=deny", "deny_window") for f in flags)
    return ControllerInfo(True, name.strip(), self_heal, deny)


def result(check_id: str, outcome: GuardOutcome, code: str, message: str,
    snap: SafetySnapshot, role: str | None = None) -> GuardEntry:
    return GuardEntry(check_id, outcome, code, message, tuple(snap.evidence_refs), role)

def passed(check_id: str, message: str, snap: SafetySnapshot) -> GuardEntry:
    return result(check_id, GuardOutcome.PASS, "OK", message, snap)