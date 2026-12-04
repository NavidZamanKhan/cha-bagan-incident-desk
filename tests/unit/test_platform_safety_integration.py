"""Platform evidence restrictions around Tahmid's unchanged safety chain."""

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

from backend.application.commands import PlatformIncidentCommand
from backend.application.safety_context import build_safety_snapshot, planned_action_from_command
from backend.contracts import (
    Actor,
    ActorRole,
    AutonomyLevel,
    CommandRequest,
    GuardOutcome,
    Outcome,
    ReceiptStatus,
)
from backend.domain.safety import evaluate_guards

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "corrected"
ACTOR = Actor("trusted-lead", ActorRole.SRE_LEAD)


def _case(scenario: str, operation: str = "open_revert_pr"):
    fixture = json.loads((FIXTURES / f"scenario-{scenario}.compact.json").read_text())
    revisions = [r for r in fixture["config_revisions"] if r["object_name"] == "ledger-service"]
    latest = max(revisions, key=lambda r: r["committed_at"])
    ref = f"ev-run-{scenario}-change-{latest['id']}"
    command = CommandRequest("reserve_action", f"inc-{scenario}", f"run-{scenario}", payload={
        "target": "ledger-service", "target_revision": latest["commit_sha"],
        "operation": operation, "action_id": "action-1", "args": {},
        "evidence_refs": [ref], "plan_version": 1, "policy_version": "p1",
    })
    run = SimpleNamespace(id=f"run-{scenario}",
                          dataset_ref=f"corrected/scenario-{scenario}.compact.json",
                          config_version="p1",
                          original_window=SimpleNamespace(end=fixture["window"]["end"]))
    event = SimpleNamespace(stream_id=f"inc-{scenario}", run_id=run.id,
                            stream_version=4, evidence_refs=(ref,), payload={})
    return fixture, command, run, (event,)


def _snapshot(fixture, command, run, events):
    return build_safety_snapshot(command, ACTOR, run, events, fixture,
                                 AutonomyLevel.L3,
                                 {"kill_enabled": False, "version": 7},
                                 ("approved-plan",))


class _Ledger:
    def __init__(self):
        self.guard = None

    def reserve(self, command, actor, version, key, guard, authoritative, budget, snapshot):
        self.guard = guard
        return Outcome("cmd", ReceiptStatus.REFUSED, guard_trace=guard,
                       error="SAFETY_HOLD" if guard and guard.effective_decision is GuardOutcome.HOLD
                       else "SAFETY_REFUSED")


def _evaluate(fixture, command, run, events):
    ledger = _Ledger()
    service = PlatformIncidentCommand(
        SimpleNamespace(), ledger, frozenset({ACTOR.subject}),
        evaluate_guards=evaluate_guards,
        snapshot_provider=lambda c, a: _snapshot(fixture, c, run, events),
        action_provider=planned_action_from_command, authoritative_guard=True,
        max_actions_per_hour=3,
    )
    outcome = service.handle(command, ACTOR, 4, "reservation-1")
    return outcome, ledger.guard


def _guard(trace, guard_id):
    return next(g for g in trace.guards if g.guard_id == guard_id)


def test_scenario_a_unknown_controller_holds_even_for_revert_pr():
    case = _case("A")
    snapshot = _snapshot(*case)
    assert snapshot.controller_state is None
    outcome, trace = _evaluate(*case)
    assert outcome.error == "SAFETY_HOLD"
    assert _guard(trace, "platform_controller_evidence").reason_code == "CONTROLLER_STATE_UNKNOWN"
    assert _guard(trace, "self_heal").outcome is GuardOutcome.PASS


def test_scenario_g_self_heal_refuses_direct_change():
    fixture, command, run, events = _case("G", "roll_back")
    assert _snapshot(fixture, command, run, events).controller_state == "argocd:self_heal"
    outcome, trace = _evaluate(fixture, command, run, events)
    assert outcome.error == "SAFETY_REFUSED"
    assert _guard(trace, "self_heal").reason_code == "CONTROLLER_CONFLICT"


def test_scenario_g_deny_window_holds():
    fixture, command, run, events = _case("G")
    fixture["context"]["controllers"][0]["sync_window"] = "deny"
    assert _snapshot(fixture, command, run, events).controller_state == "argocd:self_heal;sync_window=deny"
    outcome, trace = _evaluate(fixture, command, run, events)
    assert outcome.error == "SAFETY_HOLD"
    assert _guard(trace, "sync_window").reason_code == "SYNC_WINDOW"


def test_explicit_controller_absence_is_known_and_missing_inventory_is_not():
    fixture, command, run, events = _case("A")
    explicit = deepcopy(fixture)
    explicit["context"]["controllers"] = []
    assert _snapshot(explicit, command, run, events).controller_state == "none"
    _, trace = _evaluate(explicit, command, run, events)
    assert trace.effective_decision is GuardOutcome.PASS
    assert all(g.guard_id != "platform_controller_evidence" for g in trace.guards)
    assert _snapshot(fixture, command, run, events).controller_state is None


def test_missing_or_stale_safety_evidence_holds():
    fixture, command, run, events = _case("G")
    assert build_safety_snapshot(command, ACTOR, run, events, fixture, AutonomyLevel.L3,
                                 {"kill_enabled": False, "version": 1}) is not None
    missing = (SimpleNamespace(**{**vars(events[0]), "evidence_refs": ()}),)
    outcome, trace = _evaluate(fixture, command, run, missing)
    assert outcome.error == "SAFETY_HOLD"
    assert _guard(trace, "platform_safety_evidence").reason_code == "SAFETY_EVIDENCE_UNAVAILABLE"
    stale = CommandRequest(command.command_type, command.incident_id, command.run_id,
                           payload={**command.payload, "target_revision": "stale-revision"})
    assert _snapshot(fixture, stale, run, events) is None


def test_trusted_actor_gate_precedes_guard_evaluation():
    fixture, command, run, events = _case("G")
    ledger = _Ledger()
    service = PlatformIncidentCommand(
        SimpleNamespace(), ledger, frozenset({ACTOR.subject}),
        evaluate_guards=evaluate_guards,
        snapshot_provider=lambda c, a: _snapshot(fixture, c, run, events),
        action_provider=planned_action_from_command, authoritative_guard=True,
    )
    foreign = Actor("foreign", ActorRole.SRE_LEAD)
    assert service.handle(command, foreign, 4, "foreign").error == "FORBIDDEN"
    assert ledger.guard is None
