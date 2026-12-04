import json
import re
from dataclasses import replace
from pathlib import Path
from backend.contracts.common import Actor
from backend.contracts.enums import (
    ActionOperation, ActorRole, AutonomyLevel, GuardOutcome, IdempotencyClass, RecoveryLadder,
)
from backend.contracts.models import PlannedAction, SafetySnapshot
from backend.domain.safety import SAFETY_CHAIN, evaluate_guards, parse_controller_state, primary_reason

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "corrected"
TARGET = "DestinationRule/ledger-service"
AGENT = Actor("agent-local", ActorRole.AGENT)

def snapshot_from_fixture(scenario, level=AutonomyLevel.L3):
    data = json.loads((FIXTURES / f"scenario-{scenario}.compact.json").read_text(encoding="utf-8"))
    ctx = data["context"]
    revs = [r for r in data["config_revisions"] if r["object_name"] == "ledger-service"]
    latest = max(revs, key=lambda r: r["committed_at"])
    humans = ctx.get("human_principals")
    is_human = latest["author"] in humans if humans else latest["author"].endswith("@kolapata.example")
    pattern = ctx.get("declared_emergency_pattern", "^EMERGENCY-")
    ctl = next((c for c in ctx.get("controllers", []) if c.get("path") == latest["repository"]), None)
    state = None if ctl is None else f"{ctl['name']}:{'self_heal' if ctl.get('self_heal') else 'auto_sync'}"
    return SafetySnapshot(
        incident_id=f"inc-{scenario}", incident_version=1, target=TARGET,
        target_revision=latest["commit_sha"], controller_state=state, actor=AGENT,
        autonomy_level=level, kill_switch_enabled=False, kill_version=0, policy_version="p1",
        evaluated_at=ctx.get("decision_time", data["window"]["end"]),
        human_change_at=latest["committed_at"] if is_human else None,
        emergency_change=bool(re.search(pattern, latest["message"])),
        evidence_refs=(latest["id"],),
    )

def action(op=ActionOperation.APPLY_SIMULATED_ACTION, ladder=RecoveryLadder.ROLL_BACK,
    idem=IdempotencyClass.IDEMPOTENT, reversible=True, radius="single_object", requires_approval=False):
    return PlannedAction(
        id="ACT-1", ladder_level=ladder, operation=op, target=TARGET,
        args={"field": "trafficPolicy.connectionPool.tcp.maxConnections", "value": "200"},
        idempotency_class=idem, reversible=reversible, undo_description="set the field back to 20",
        radius=radius, expected_effect="pool back to 200", precondition="field == 20",
        requires_approval=requires_approval, evidence_refs=(), digest="d1",
    )

def by_id(trace, gid):
    return next(g for g in trace.guards if g.guard_id == gid)

def test_chain_order_is_fixed():
    names = [g.__name__ for g in SAFETY_CHAIN]
    assert names == ["human_recency", "emergency", "self_heal", "sync_window", "idempotency", "blast_radius", "action_budget", "autonomy", "approval"]

def test_a_recent_human_change_holds_rollback():
    t = evaluate_guards(action(), snapshot_from_fixture("A"), {})
    assert t.effective_decision is GuardOutcome.HOLD
    assert primary_reason(t).reason_code == "RECENT_HUMAN_CHANGE"
    assert "10 min" in by_id(t, "human_recency").message

def test_f_emergency_and_recent_human_both_recorded():
    t = evaluate_guards(action(op=ActionOperation.OPEN_REVERT_PR), snapshot_from_fixture("F"), {})
    assert t.effective_decision is GuardOutcome.HOLD
    assert "22 min" in by_id(t, "human_recency").message
    assert by_id(t, "emergency").reason_code == "EMERGENCY_HOLD"
    assert primary_reason(t).guard_id == "human_recency"

def test_f_approval_releases_hold():
    snap = replace(snapshot_from_fixture("F"), approval_refs=("APR-1",))
    assert evaluate_guards(action(op=ActionOperation.OPEN_REVERT_PR), snap, {}).effective_decision is GuardOutcome.PASS

def test_g_self_heal_refuses_direct_change_and_names_controller():
    t = evaluate_guards(action(), snapshot_from_fixture("G"), {})
    g = by_id(t, "self_heal")
    assert t.effective_decision is GuardOutcome.REFUSE
    assert g.reason_code == "CONTROLLER_CONFLICT" and "argocd" in g.message
    assert by_id(t, "human_recency").outcome is GuardOutcome.PASS

def test_g_approval_cannot_override_self_heal():
    snap = replace(snapshot_from_fixture("G"), approval_refs=("APR-1",))
    assert evaluate_guards(action(), snap, {}).effective_decision is GuardOutcome.REFUSE

def test_g_git_revert_pr_does_not_fight_controller():
    t = evaluate_guards(action(op=ActionOperation.OPEN_REVERT_PR), snapshot_from_fixture("G"), {})
    assert by_id(t, "self_heal").outcome is GuardOutcome.PASS

def test_unknown_controller_state_holds():
    snap = replace(snapshot_from_fixture("G"), controller_state=None)
    assert by_id(evaluate_guards(action(), snap, {}), "self_heal").outcome is GuardOutcome.HOLD

def test_deny_sync_window_holds():
    snap = replace(snapshot_from_fixture("G"), controller_state="argocd:auto_sync;sync_window=deny")
    t = evaluate_guards(action(op=ActionOperation.OPEN_REVERT_PR), snap, {})
    assert by_id(t, "sync_window").reason_code == "SYNC_WINDOW"

def test_l3_runs_safe_allowlisted_action_alone():
    snap = replace(snapshot_from_fixture("G"), controller_state="none")
    act = action(op=ActionOperation.RETRY_WITH_BACKOFF, ladder=RecoveryLadder.RETRY_WITH_BACKOFF, radius="single_route")
    assert evaluate_guards(act, snap, {}).effective_decision is GuardOutcome.PASS

def test_same_action_held_at_l2_passes_at_l3():
    base = replace(snapshot_from_fixture("G"), controller_state="none")
    act = action(op=ActionOperation.RETRY_WITH_BACKOFF, ladder=RecoveryLadder.RETRY_WITH_BACKOFF, radius="single_route")
    l2 = evaluate_guards(act, replace(base, autonomy_level=AutonomyLevel.L2), {})
    assert l2.effective_decision is GuardOutcome.HOLD
    assert primary_reason(l2).reason_code == "AUTONOMY_LEVEL"
    assert evaluate_guards(act, base, {}).effective_decision is GuardOutcome.PASS

def test_non_idempotent_held_with_reason():
    snap = replace(snapshot_from_fixture("G"), controller_state="none")
    g = by_id(evaluate_guards(action(idem=IdempotencyClass.NON_IDEMPOTENT, reversible=False), snap, {}), "idempotency")
    assert g.outcome is GuardOutcome.HOLD and "non_idempotent" in g.message

def test_kill_switch_refuses_even_at_l3():
    snap = replace(snapshot_from_fixture("G"), controller_state="none", kill_switch_enabled=True)
    act = action(op=ActionOperation.RETRY_WITH_BACKOFF, radius="single_route")
    assert by_id(evaluate_guards(act, snap, {}), "autonomy").outcome is GuardOutcome.REFUSE

def test_action_budget_used_up_refuses():
    snap = replace(snapshot_from_fixture("G"), controller_state="none", recent_action_count_1h=3)
    assert by_id(evaluate_guards(action(), snap, {}), "action_budget").outcome is GuardOutcome.REFUSE

def test_escalate_always_allowed_even_when_killed():
    snap = replace(snapshot_from_fixture("F"), kill_switch_enabled=True)
    act = action(op=ActionOperation.ESCALATE, ladder=RecoveryLadder.ESCALATE)
    assert evaluate_guards(act, snap, {}).effective_decision is GuardOutcome.PASS

def test_hold_window_comes_from_config():
    t = evaluate_guards(action(), snapshot_from_fixture("A"), {"safety": {"human_change_hold_minutes": 5}})
    assert by_id(t, "human_recency").outcome is GuardOutcome.PASS

def test_bad_timestamp_holds_not_passes():
    snap = replace(snapshot_from_fixture("A"), human_change_at="not-a-time")
    assert by_id(evaluate_guards(action(), snap, {}), "human_recency").outcome is GuardOutcome.HOLD

def test_parse_controller_state():
    assert parse_controller_state("argocd:self_heal").self_heal
    assert not parse_controller_state("argocd:auto_sync").self_heal
    assert not parse_controller_state(None).known
    assert parse_controller_state("none").known

def test_unknown_controller_holds_even_git_pr():
    snap = replace(snapshot_from_fixture("G"), controller_state=None)
    t = evaluate_guards(action(op=ActionOperation.OPEN_REVERT_PR), snap, {})
    assert by_id(t, "self_heal").outcome is GuardOutcome.HOLD