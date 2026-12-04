from typing import Any
from backend.contracts.enums import GuardOutcome
from backend.contracts.models import GuardEntry, GuardTrace, PlannedAction, SafetySnapshot
from backend.domain.safety.checks import (
    action_budget, approval, autonomy, blast_radius, emergency,
    human_recency, idempotency, self_heal, sync_window,
)
from backend.domain.safety.helpers import Check, load_policy, result

SAFETY_CHAIN: tuple[Check, ...] = (
    human_recency, emergency, self_heal, sync_window, idempotency,
    blast_radius, action_budget, autonomy, approval,
)

def combine(entries: tuple[GuardEntry, ...]) -> GuardOutcome:
    outcomes = {e.outcome for e in entries}
    if GuardOutcome.REFUSE in outcomes:
        return GuardOutcome.REFUSE
    if GuardOutcome.HOLD in outcomes:
        return GuardOutcome.HOLD
    return GuardOutcome.PASS

def evaluate_guards(action: PlannedAction, snapshot: SafetySnapshot, policy: dict[str, Any] | None = None) -> GuardTrace:
    rules = load_policy(policy)
    entries = []
    for check in SAFETY_CHAIN:
        try:
            entries.append(check(action, snapshot, rules))
        except Exception as exc:
            entries.append(result(check.__name__, GuardOutcome.HOLD, "GUARD_ERROR", f"Check failed ({type(exc).__name__}); holding.", snapshot))
    trace = tuple(entries)
    return GuardTrace(guards=trace, effective_decision=combine(trace))

def primary_reason(trace: GuardTrace) -> GuardEntry | None:
    return next((e for e in trace.guards if e.outcome is not GuardOutcome.PASS), None)