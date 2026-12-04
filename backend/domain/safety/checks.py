from backend.contracts.enums import ActionOperation, AutonomyLevel, GuardOutcome, IdempotencyClass
from backend.domain.safety.helpers import (
    OUT_OF_BAND, approved, approver_role, mutates, parse_controller_state, parse_time, passed, result,
)

HOLD, REFUSE = GuardOutcome.HOLD, GuardOutcome.REFUSE

def human_recency(action, snap, policy):
    gid, role = "human_recency", approver_role(action.target)
    if not mutates(action) or snap.human_change_at is None:
        return passed(gid, "No recent human change to protect.", snap)
    changed, now = parse_time(snap.human_change_at), parse_time(snap.evaluated_at)
    if changed is None or now is None or now < changed:
        return result(gid, HOLD, "RECENT_HUMAN_CHANGE", "Change time unreadable or in the future; holding.", snap, role)
    age, limit = (now - changed).total_seconds() / 60, float(policy["human_change_hold_minutes"])
    if age >= limit:
        return passed(gid, f"Last human change was {age:.0f} min ago (limit {limit:.0f}).", snap)
    if approved(snap):
        return passed(gid, f"Human changed it {age:.0f} min ago; a named human approved.", snap)
    return result(gid, HOLD, "RECENT_HUMAN_CHANGE", f"A human changed {action.target} {age:.0f} min ago (limit {limit:.0f}). Waiting for approval.", snap, role)


def emergency(action, snap, policy):
    gid = "emergency"
    if not mutates(action) or not snap.emergency_change:
        return passed(gid, "Not a declared emergency change.", snap)
    if approved(snap):
        return passed(gid, "Emergency change; a named human approved.", snap)
    return result(gid, HOLD, "EMERGENCY_HOLD", "Declared emergency change. A human owns it; waiting for approval.", snap, approver_role(action.target))


def self_heal(action, snap, policy):
    gid = "self_heal"
    if not mutates(action):
        return passed(gid, "Action changes nothing.", snap)

    ctl = parse_controller_state(snap.controller_state)
    if not ctl.known:
        if approved(snap):
            return passed(gid, "Controller state unknown; a named human approved.", snap)
        return result(gid, HOLD, "CONTROLLER_CONFLICT", "Controller state unknown; cannot prove the change will sync and not be reverted.", snap, "mesh_owner")

    if action.operation is ActionOperation.OPEN_REVERT_PR:
        return passed(gid, "Change goes through Git; the controller will sync it, not fight it.", snap)
    if ctl.self_heal and action.operation in OUT_OF_BAND:
        return result(gid, REFUSE, "CONTROLLER_CONFLICT",
        f"Controller '{ctl.name}' has self-heal on {action.target}; a direct change would be " "reverted and flap. Use a Git revert PR or escalate.", snap, "mesh_owner")
    return passed(gid, "No self-heal controller will revert this.", snap)

def sync_window(action, snap, policy):
    gid = "sync_window"
    ctl = parse_controller_state(snap.controller_state)
    if mutates(action) and ctl.known and ctl.deny_window:
        return result(gid, HOLD, "SYNC_WINDOW", f"'{ctl.name}' is in a deny sync window.", snap, "mesh_owner")
    return passed(gid, "No deny sync window active.", snap)

def idempotency(action, snap, policy):
    gid = "idempotency"
    if not mutates(action):
        return passed(gid, "Action changes nothing.", snap)
    problems = []
    if action.idempotency_class is not IdempotencyClass.IDEMPOTENT:
        problems.append(f"action is {action.idempotency_class.value}")
    if not action.reversible:
        problems.append("action cannot be undone")
    if not action.undo_description.strip():
        problems.append("no reversibility assessment")
    if not problems:
        return passed(gid, "Idempotent and reversible.", snap)
    text = "; ".join(problems).capitalize()
    if approved(snap):
        return passed(gid, f"{text}; a named human approved.", snap)
    return result(gid, HOLD, "APPROVAL_REQUIRED", f"{text}. Needs approval.", snap, approver_role(action.target))

def blast_radius(action, snap, policy):
    gid = "blast_radius"
    radius = (action.radius or "").strip().lower() or "unknown"
    if not mutates(action) or radius in {r.lower() for r in policy["auto_radius"]}:
        return passed(gid, f"Blast radius '{radius}' is small enough.", snap)
    if approved(snap):
        return passed(gid, f"Blast radius '{radius}'; a named human approved.", snap)
    return result(gid, HOLD, "APPROVAL_REQUIRED", f"Blast radius '{radius}' is too wide without approval.", snap, approver_role(action.target))

def action_budget(action, snap, policy):
    gid, limit, used = "action_budget", int(policy["max_actions_per_hour"]), snap.recent_action_count_1h
    if mutates(action) and used >= limit:
        return result(gid, REFUSE, "ACTION_BUDGET_EXHAUSTED", f"{used} actions in the last hour (limit {limit}). Stopping and escalating.", snap, "sre_on_call")
    return passed(gid, f"{used} of {limit} hourly actions used.", snap)

def autonomy(action, snap, policy):
    gid, level = "autonomy", snap.autonomy_level
    if not mutates(action):
        return passed(gid, "Action changes nothing; allowed at every level.", snap)
    if snap.kill_switch_enabled or level is AutonomyLevel.L0:
        return result(gid, REFUSE, "AUTONOMY_LEVEL", "Kill switch on or L0: observe only.", snap, "sre_lead")
    safe_l3 = (action.operation.value in set(policy["l3_operations"])
               and action.idempotency_class is IdempotencyClass.IDEMPOTENT and action.reversible)
    if level is AutonomyLevel.L3 and safe_l3:
        return passed(gid, f"L3: '{action.operation.value}' is allowlisted and safe.", snap)
    if approved(snap):
        return passed(gid, f"{level.value}: a named human approved.", snap)
    return result(gid, HOLD, "AUTONOMY_LEVEL", f"{level.value}: '{action.operation.value}' needs approval.",  snap, approver_role(action.target))


def approval(action, snap, policy):
    gid = "approval"
    if not mutates(action) or not action.requires_approval or approved(snap):
        return passed(gid, "Approval not needed or already given.", snap)
    return result(gid, HOLD, "APPROVAL_REQUIRED", "Plan requires approval; none recorded.",  snap, approver_role(action.target))