import json
import re
from pathlib import Path
from backend.contracts.common import Actor
from backend.contracts.enums import (
    ActionOperation, ActorRole, ApprovalState, AttributionDecision, AutonomyLevel, GuardOutcome,
    IdempotencyClass, RecoveryLadder, Severity,
)
from backend.contracts.models import (
    Attribution, CandidateSet, CauseCandidate, FieldFinding, ImpactAssessment, ImpactSummary,
    PlannedAction, SafetySnapshot,
)
from backend.domain.safety.plan import action_digest, ladder_rank, plan_recovery

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "corrected"
TARGET = "DestinationRule/ledger-service"
AGENT = Actor("agent-local", ActorRole.AGENT)

def snapshot(scenario, level=AutonomyLevel.L3):
    data = json.loads((FIXTURES / f"scenario-{scenario}.compact.json").read_text(encoding="utf-8"))
    ctx = data["context"]
    revs = [r for r in data["config_revisions"] if r["object_name"] == "ledger-service"]
    latest = max(revs, key=lambda r: r["committed_at"])
    humans = ctx.get("human_principals")
    is_human = latest["author"] in humans if humans else latest["author"].endswith("@kolapata.example")
    ctl = next((c for c in ctx.get("controllers", []) if c.get("path") == latest["repository"]), None)
    state = None if ctl is None else f"{ctl['name']}:{'self_heal' if ctl.get('self_heal') else 'auto_sync'}"
    return SafetySnapshot(
        incident_id=f"inc-{scenario}", incident_version=1, target=TARGET,
        target_revision=latest["commit_sha"], controller_state=state, actor=AGENT,
        autonomy_level=level, kill_switch_enabled=False, kill_version=0, policy_version="p1",
        evaluated_at=ctx.get("decision_time", data["window"]["end"]),
        human_change_at=latest["committed_at"] if is_human else None,
        emergency_change=bool(re.search(ctx.get("declared_emergency_pattern", "^EMERGENCY-"), latest["message"])),
        evidence_refs=(latest["id"],),
    )

FIELDS = (
    FieldFinding(TARGET, "trafficPolicy.connectionPool.tcp.maxConnections", "200", "20", "a41f9c2", ("ev-metric-1", "ev-trace-1")),
    FieldFinding(TARGET, "trafficPolicy.connectionPool.http.http1MaxPendingRequests", "1024", "10", "a41f9c2", ("ev-log-1",)),
)

def attribution(decision=AttributionDecision.CONFIRMED, fields=FIELDS):
    cand = CauseCandidate(id="cand-1", mechanism="http1_pending_overflow", entity=TARGET, fields=fields)
    return Attribution(id="attr-1", decision=decision, ranked_candidates=CandidateSet((cand,), "v1", "mechanism"), findings=fields, reason="pool limit cut by a41f9c2")

IMPACT = ImpactAssessment(Severity.SEV_1, "142x burn", ImpactSummary("14.2% failed", "", 4260, 30000), affected_routes=("/v1/payments/charge",))

def by_ladder(plan, ladder):
    return next(a for a in plan.actions if a.ladder_level is ladder)

def test_a_plan_is_pending_ordered_and_complete():
    plan = plan_recovery(attribution(), IMPACT, {}, snapshot("A"))
    assert plan.incident_id == "inc-A" and plan.version == 1 and plan.approval_state is ApprovalState.PENDING
    ranks = [ladder_rank(a.ladder_level) for a in plan.actions]
    assert ranks == sorted(ranks)
    assert [a.ladder_level for a in plan.actions] == [RecoveryLadder.CIRCUIT_BREAK, RecoveryLadder.ROLL_BACK, RecoveryLadder.ESCALATE]
    for a in plan.actions:
        assert a.digest and a.guards is not None and a.undo_description and a.radius

def test_a_rollback_restores_both_fields_and_needs_a_human():
    rb = by_ladder(plan_recovery(attribution(), IMPACT, {}, snapshot("A")), RecoveryLadder.ROLL_BACK)
    assert rb.operation is ActionOperation.OPEN_REVERT_PR and rb.target == TARGET
    assert [(c["from"], c["to"]) for c in rb.args["changes"]] == [("20", "200"), ("10", "1024")]
    assert rb.requires_approval is True
    assert rb.guards.effective_decision is GuardOutcome.HOLD
    assert any(g.guard_id == "human_recency" and g.outcome is GuardOutcome.HOLD for g in rb.guards.guards)

def test_f_emergency_change_is_held_not_executed():
    rb = by_ladder(plan_recovery(attribution(), IMPACT, {}, snapshot("F")), RecoveryLadder.ROLL_BACK)
    assert rb.requires_approval is True
    assert rb.guards.effective_decision is not GuardOutcome.PASS
    assert any(g.guard_id == "emergency" and g.outcome is GuardOutcome.HOLD for g in rb.guards.guards)

def test_g_direct_change_refused_git_revert_still_needs_a_human():
    plan = plan_recovery(attribution(), IMPACT, {}, snapshot("G"))
    cb = by_ladder(plan, RecoveryLadder.CIRCUIT_BREAK)
    assert cb.guards.effective_decision is GuardOutcome.REFUSE
    assert next(g for g in cb.guards.guards if g.guard_id == "self_heal").outcome is GuardOutcome.REFUSE
    rb = by_ladder(plan, RecoveryLadder.ROLL_BACK)
    assert next(g for g in rb.guards.guards if g.guard_id == "self_heal").outcome is GuardOutcome.PASS
    assert rb.requires_approval is True and rb.guards.effective_decision is not GuardOutcome.PASS

def test_abstained_cause_only_escalates():
    plan = plan_recovery(attribution(AttributionDecision.ABSTAINED), IMPACT, {}, snapshot("A"))
    assert [a.ladder_level for a in plan.actions] == [RecoveryLadder.ESCALATE]
    assert plan.actions[0].requires_approval is False and plan.approval_state is ApprovalState.PENDING

def test_no_known_old_value_means_no_rollback():
    unknown = (FieldFinding(TARGET, "x.y", None, "20", "a41f9c2"),)
    plan = plan_recovery(attribution(fields=unknown), IMPACT, {}, snapshot("A"))
    assert all(a.ladder_level is not RecoveryLadder.ROLL_BACK for a in plan.actions)

def test_ai_suggestions_are_merged_deduplicated_and_reordered():
    retry = PlannedAction("x", RecoveryLadder.RETRY_WITH_BACKOFF, ActionOperation.RETRY_WITH_BACKOFF, "route:/v1/payments/charge",
    {}, IdempotencyClass.IDEMPOTENT, True, "stop retrying", "single_route", "", "", False, (), "")
    dup = PlannedAction("y", RecoveryLadder.ESCALATE, ActionOperation.ESCALATE, TARGET,
    {}, IdempotencyClass.IDEMPOTENT, True, "", "none", "", "", False, (), "")
    plan = plan_recovery(attribution(), IMPACT, {}, snapshot("A"), candidate_actions=(dup, retry))
    ladders = [a.ladder_level for a in plan.actions]
    assert ladders[0] is RecoveryLadder.RETRY_WITH_BACKOFF
    assert ladders.count(RecoveryLadder.ESCALATE) == 1

def test_same_input_same_plan_and_digests():
    p1 = plan_recovery(attribution(), IMPACT, {}, snapshot("A"))
    p2 = plan_recovery(attribution(), IMPACT, {}, snapshot("A"))
    assert p1.plan_id == p2.plan_id
    assert [a.digest for a in p1.actions] == [a.digest for a in p2.actions]
    assert all(a.digest == action_digest(a) for a in p1.actions)

def test_actions_only_cite_attribution_evidence():
    attr = attribution()
    allowed = {r for f in attr.findings for r in f.evidence_refs}
    for a in plan_recovery(attr, IMPACT, {}, snapshot("A")).actions:
        assert set(a.evidence_refs) <= allowed
