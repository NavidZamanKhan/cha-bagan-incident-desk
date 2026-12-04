"""Unit & regression tests for Step A7 — Autonomy (L0-L3), checkpoints, guards, and kill switch."""

from dataclasses import replace
import json
import pathlib
from typing import Any
import pytest
import yaml

from backend.contracts import (
    Actor,
    ActorRole,
    AgentBudget,
    ApprovalDecisionKind,
    AutonomyLevel,
    CommandRequest,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    HumanDecision,
    InMemoryChangeEvent,
    InMemoryIncidentCommand,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    ObservationDigest,
    Outcome,
    Queries,
    RawModelReply,
    ReceiptStatus,
    RunContext,
    SafetySnapshot,
    Scope,
    SimulationClock,
    ToolProposal,
)
from backend.intelligence.agent import (
    AgentDependencies,
    AgentGuardrails,
    AgentLoop,
    AgentStopReason,
    ApprovalCheckpoint,
    AutonomyController,
    ToolRegistry,
    ToolRuntimeContext,
    WriteExecutionPolicy,
    compute_write_action_digest,
    load_agent_config,
)

ROOT = pathlib.Path(__file__).resolve().parents[3]


class SpyCommand:
    """Records IncidentCommand.handle calls and optionally simulates backend refusals."""

    def __init__(self, *, refuse_with: str | None = None) -> None:
        self._inner = InMemoryIncidentCommand()
        self._refuse_with = refuse_with
        self.calls: list[tuple[CommandRequest, Actor, int | None, str]] = []

    def handle(
        self,
        command: CommandRequest,
        actor: Actor,
        expected_version: int | None,
        idempotency_key: str,
    ) -> Outcome:
        self.calls.append((command, actor, expected_version, idempotency_key))
        if self._refuse_with is not None:
            return Outcome(
                command_id=f"cmd-{idempotency_key}",
                status=ReceiptStatus.REFUSED,
                error=self._refuse_with,
                detail="Authoritative backend refused action admission.",
            )
        return self._inner.handle(command, actor, expected_version, idempotency_key)

    def incident(self, incident_id: str) -> Any:
        return self._inner.incident(incident_id)


class ScriptedReasoning:
    """Deterministic scripted reasoning adapter for loop-level A7 regression tests."""

    def __init__(self, replies: list[RawModelReply]) -> None:
        self._replies = list(replies)
        self.calls = 0

    def next_step(
        self,
        observation: ObservationDigest,
        allowed_tools: tuple[str, ...],
        budget: AgentBudget,
        previous_results: tuple[str, ...],
        context: RunContext,
    ) -> RawModelReply:
        idx = self.calls
        self.calls += 1
        return self._replies[min(idx, len(self._replies) - 1)]


def _cfg(*, open_revert_level: str = "L2", sim_action_level: str = "L3") -> Any:
    raw = yaml.safe_load(
        (ROOT / "starter" / "config" / "agent.example.yaml").read_text(encoding="utf-8")
    )
    raw["autonomy"]["per_action"]["open_revert_pr"] = open_revert_level
    raw["autonomy"]["per_action"]["apply_simulated_action"] = sim_action_level
    return load_agent_config(raw)


def _ctx() -> RunContext:
    return RunContext(
        run_id="run-a7",
        scope=Scope(environment="prod", service="ledger-service"),
        as_of="2026-12-03T02:05:00Z",
        config_version="v1",
        adapter_profile="fixture",
        correlation_id="corr-a7",
    )


def _clock() -> SimulationClock:
    return SimulationClock(
        physical_start="2026-12-04T06:00:00Z",
        event_start="2026-12-03T02:05:00Z",
    )


def _obs() -> ObservationDigest:
    return ObservationDigest(
        run_id="run-a7",
        incident_id="inc-a7",
        step_index=0,
        summary="503 UO rate spike on ledger-service",
        evidence_refs=("MET-A4", "CFG-014"),
    )


def _pass_guard(action: Any, snap: Any, pol: Any) -> GuardTrace:
    return GuardTrace(
        guards=(
            GuardEntry(
                guard_id="domain_safety",
                outcome=GuardOutcome.PASS,
                reason_code="OK",
                message="All domain safety guards passed.",
            ),
        ),
        effective_decision=GuardOutcome.PASS,
    )


def _hold_guard(action: Any, snap: Any, pol: Any) -> GuardTrace:
    return GuardTrace(
        guards=(
            GuardEntry(
                guard_id="human_recency",
                outcome=GuardOutcome.HOLD,
                reason_code="RECENT_HUMAN_CHANGE",
                message="Recent human emergency edit 22m ago.",
            ),
        ),
        effective_decision=GuardOutcome.HOLD,
    )


def _snapshot(
    *,
    autonomy: AutonomyLevel = AutonomyLevel.L2,
    evaluated_at: str = "2026-12-04T05:59:45Z",
    kill_switch_enabled: bool = False,
    kill_version: int = 1,
    policy_version: str = "policy-v1",
    incident_version: int = 5,
    target: str = "DestinationRule/ledger-service",
    emergency_change: bool = False,
    approval_refs: tuple[str, ...] = ("apr-1",),
) -> SafetySnapshot:
    return SafetySnapshot(
        incident_id="inc-a7",
        incident_version=incident_version,
        target=target,
        target_revision="a41f9c2",
        controller_state="healthy",
        actor=Actor(subject="agent-local", role=ActorRole.AGENT),
        autonomy_level=autonomy,
        kill_switch_enabled=kill_switch_enabled,
        kill_version=kill_version,
        policy_version=policy_version,
        evaluated_at=evaluated_at,
        emergency_change=emergency_change,
        approval_refs=approval_refs,
    )


def _checkpoint(
    *,
    operation: str = "open_revert_pr",
    target: str = "DestinationRule/ledger-service",
    args: dict[str, Any] | None = None,
    plan_version: int = 1,
    policy_version: str = "policy-v1",
    kill_version: int = 1,
    person: str = "sre-alice",
    role: str = ActorRole.SRE_ON_CALL.value,
    decision_kind: ApprovalDecisionKind = ApprovalDecisionKind.APPROVE,
    decided_at: str = "2026-12-04T05:58:00Z",
    expires_at: str | None = "2026-12-04T06:08:00Z",
    trusted_backend_source: str | None = "backend:authorization",
    requested_at: str | None = None,
    include_decision: bool = True,
    consumed_digests: frozenset[str] = frozenset(),
    operator_taken_over: bool = False,
) -> ApprovalCheckpoint:
    action_args = {"maxConnections": 200} if args is None else args
    digest = compute_write_action_digest(operation, target, action_args)
    decision = (
        HumanDecision(
            person=person,
            role=role,
            at=decided_at,
            rationale="Verified diff and approved",
            plan_version=plan_version,
            action_digest=digest,
            decision=decision_kind,
            expires_at=expires_at,
        )
        if include_decision
        else None
    )
    return ApprovalCheckpoint(
        plan_version=plan_version,
        action_digest=digest,
        operation=operation,
        target=target,
        policy_version=policy_version,
        kill_version=kill_version,
        requested_at=requested_at,
        decision=decision,
        trusted_backend_source=trusted_backend_source,
        consumed_digests=consumed_digests,
        operator_taken_over=operator_taken_over,
    )


def _write_reply(
    tool_name: str = "open_revert_pr",
    *,
    target: str = "DestinationRule/ledger-service",
    args: dict[str, Any] | None = None,
    idem: str = "idem-a7-1",
    approval_ref: str | None = "apr-1",
) -> RawModelReply:
    payload_args: dict[str, Any] = {
        "target": target,
        "args": {"maxConnections": 200} if args is None else args,
        "dry_run": False,
        "idempotency_key": idem,
    }
    if approval_ref is not None:
        payload_args["approval_ref"] = approval_ref
    return RawModelReply(
        raw_text=json.dumps(
            {
                "action": "tool_call",
                "tool_name": tool_name,
                "arguments": payload_args,
                "evidence_refs": ["CFG-014"],
                "reasoning_summary": f"Dispatching {tool_name}",
            }
        ),
        adapter="llm",
        model="m",
    )


def _harness(
    reasoning: Any,
    *,
    write_policy: WriteExecutionPolicy | None = None,
    evaluate_guards: Any = _pass_guard,
    refuse_backend_with: str | None = None,
    clock: SimulationClock | None = None,
    trusted_approver_subjects: frozenset[str] | None = None,
) -> tuple[AgentLoop, ToolRegistry, SpyCommand, SimulationClock]:
    cfg = _cfg()
    sim_clock = clock or _clock()
    spy = SpyCommand(refuse_with=refuse_backend_with)
    queries = Queries(
        metrics=InMemoryMetricsQuery(),
        logs=InMemoryLogQuery(),
        traces=InMemoryTraceQuery(),
        changes=InMemoryChangeEvent(),
    )
    deps = AgentDependencies(
        queries=queries,
        incident_command=spy,
        clock=sim_clock,
        evaluate_guards=evaluate_guards,
    )
    policy = write_policy or WriteExecutionPolicy()
    controller = AutonomyController(
        cfg,
        sim_clock,
        write_policy=policy,
        trusted_approver_subjects=trusted_approver_subjects,
    )
    registry = ToolRegistry(cfg, deps, autonomy_controller=controller)
    loop = AgentLoop(cfg, reasoning, registry, sim_clock, write_policy=policy)
    return loop, registry, spy, sim_clock


def test_consistent_write_enablement_policy_and_real_remediation_locked_off() -> None:
    with pytest.raises(ValueError, match="Real external remediation is disabled"):
        WriteExecutionPolicy(allow_write_dispatch=True, allow_real_remediation=True)

    # Default policy disables writes across AgentLoop, ToolRegistry, AgentGuardrails, and AutonomyController
    loop, registry, spy, _ = _harness(ScriptedReasoning([_write_reply()]))
    assert loop.write_policy.allow_write_dispatch is False
    assert registry.write_policy == loop.write_policy
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a7",
        autonomy_level=AutonomyLevel.L2,
        kill_switch_active=False,
        expected_version=5,
        safety_snapshot=_snapshot(),
        policy_version="policy-v1",
        kill_version=1,
        approval_checkpoint=_checkpoint(),
    )
    state = loop.run(_obs(), runtime)
    assert state.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy.calls) == 0

    # Conflicting policies across AgentLoop, ToolRegistry, and AgentGuardrails raise ValueError
    cfg = _cfg()
    sim_clock = _clock()
    deps = AgentDependencies(
        queries=Queries(
            metrics=InMemoryMetricsQuery(),
            logs=InMemoryLogQuery(),
            traces=InMemoryTraceQuery(),
            changes=InMemoryChangeEvent(),
        ),
        incident_command=SpyCommand(),
        clock=sim_clock,
        evaluate_guards=_pass_guard,
    )
    reg_disabled = ToolRegistry(cfg, deps, write_policy=WriteExecutionPolicy(allow_write_dispatch=False))
    with pytest.raises(ValueError, match="conflicts"):
        AgentLoop(
            cfg,
            ScriptedReasoning([]),
            reg_disabled,
            sim_clock,
            write_policy=WriteExecutionPolicy(allow_write_dispatch=True),
        )
    with pytest.raises(ValueError, match="conflicts"):
        AgentLoop(
            cfg,
            ScriptedReasoning([]),
            reg_disabled,
            sim_clock,
            guardrails=AgentGuardrails(cfg, write_policy=WriteExecutionPolicy(allow_write_dispatch=True)),
        )


def test_missing_l2_and_l3_guards_or_simulated_guards_fail_closed() -> None:
    enabled = WriteExecutionPolicy(allow_write_dispatch=True)
    runtime_l2 = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a7",
        autonomy_level=AutonomyLevel.L2,
        kill_switch_active=False,
        expected_version=5,
        safety_snapshot=_snapshot(autonomy=AutonomyLevel.L2),
        policy_version="policy-v1",
        kill_version=1,
        approval_checkpoint=_checkpoint(),
    )

    # 1. Missing evaluate_guards at L2 fails closed
    loop_no_guard, _, spy_no_guard, _ = _harness(
        ScriptedReasoning([_write_reply()]),
        write_policy=enabled,
        evaluate_guards=None,
    )
    state_no_guard = loop_no_guard.run(_obs(), runtime_l2)
    assert state_no_guard.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_no_guard.calls) == 0
    assert "GUARD_UNAVAILABLE" in (state_no_guard.trajectory[0].error or "")

    # 2. Missing SafetySnapshot at L2 fails closed
    loop_no_snap, _, spy_no_snap, _ = _harness(
        ScriptedReasoning([_write_reply()]),
        write_policy=enabled,
        evaluate_guards=_pass_guard,
    )
    state_no_snap = loop_no_snap.run(_obs(), replace(runtime_l2, safety_snapshot=None))
    assert state_no_snap.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_no_snap.calls) == 0
    assert "SAFETY_SNAPSHOT_MISSING" in (state_no_snap.trajectory[0].error or "")

    # 3. Domain guard HOLD at L2 blocks even with valid human approval
    loop_hold, _, spy_hold, _ = _harness(
        ScriptedReasoning([_write_reply()]),
        write_policy=enabled,
        evaluate_guards=_hold_guard,
    )
    state_hold = loop_hold.run(_obs(), runtime_l2)
    assert state_hold.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_hold.calls) == 0
    assert "GUARD_REFUSED" in (state_hold.trajectory[0].error or "")

    # 4. Simulated GuardTrace is rejected as non-authoritative
    class SimulatedGuardTrace(GuardTrace):
        simulated = True

    def sim_guard(action: Any, snap: Any, pol: Any) -> GuardTrace:
        return SimulatedGuardTrace(guards=(), effective_decision=GuardOutcome.PASS)

    loop_sim, _, spy_sim, _ = _harness(
        ScriptedReasoning([_write_reply("apply_simulated_action")]),
        write_policy=enabled,
        evaluate_guards=sim_guard,
    )
    runtime_l3 = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a7",
        autonomy_level=AutonomyLevel.L3,
        kill_switch_active=False,
        expected_version=5,
        safety_snapshot=_snapshot(autonomy=AutonomyLevel.L3),
        policy_version="policy-v1",
        kill_version=1,
    )
    state_sim = loop_sim.run(_obs(), runtime_l3)
    assert state_sim.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_sim.calls) == 0
    assert "GUARD_NOT_AUTHORITATIVE" in (state_sim.trajectory[0].error or "")

    # 5. Missing evaluate_guards at L3 fails closed
    loop_l3_missing, _, spy_l3_missing, _ = _harness(
        ScriptedReasoning([_write_reply("apply_simulated_action")]),
        write_policy=enabled,
        evaluate_guards=None,
    )
    state_l3 = loop_l3_missing.run(_obs(), runtime_l3)
    assert state_l3.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_l3_missing.calls) == 0


def test_stale_future_dated_and_mismatched_safety_snapshots_rejected() -> None:
    enabled = WriteExecutionPolicy(allow_write_dispatch=True)
    base_runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a7",
        autonomy_level=AutonomyLevel.L3,
        kill_switch_active=False,
        expected_version=5,
        safety_snapshot=_snapshot(autonomy=AutonomyLevel.L3),
        policy_version="policy-v1",
        kill_version=1,
    )

    bad_snapshots = [
        # Stale (5 minutes old vs 60s max age; clock is 06:00:00Z)
        (_snapshot(autonomy=AutonomyLevel.L3, evaluated_at="2026-12-04T05:55:00Z"), "SAFETY_SNAPSHOT_STALE"),
        # Future-dated (+2 minutes ahead of clock)
        (_snapshot(autonomy=AutonomyLevel.L3, evaluated_at="2026-12-04T06:02:00Z"), "SAFETY_SNAPSHOT_FUTURE_DATED"),
        # Naive timestamp without timezone
        (_snapshot(autonomy=AutonomyLevel.L3, evaluated_at="2026-12-04T05:59:45"), "SAFETY_SNAPSHOT_INVALID_TIMESTAMP"),
        # Target mismatch
        (_snapshot(autonomy=AutonomyLevel.L3, target="DestinationRule/other-svc"), "SAFETY_SNAPSHOT_MISMATCH"),
        # Stale incident version
        (_snapshot(autonomy=AutonomyLevel.L3, incident_version=4), "SAFETY_SNAPSHOT_STALE"),
        # Policy version drift
        (_snapshot(autonomy=AutonomyLevel.L3, policy_version="policy-v2"), "POLICY_VERSION_CHANGED"),
        # Kill version drift
        (_snapshot(autonomy=AutonomyLevel.L3, kill_version=2), "KILL_VERSION_CHANGED"),
        # Emergency hold active at L3
        (_snapshot(autonomy=AutonomyLevel.L3, emergency_change=True), "EMERGENCY_HOLD"),
    ]

    for bad_snap, expected_code in bad_snapshots:
        loop, _, spy, _ = _harness(
            ScriptedReasoning([_write_reply("apply_simulated_action")]),
            write_policy=enabled,
        )
        state = loop.run(_obs(), replace(base_runtime, safety_snapshot=bad_snap))
        assert len(spy.calls) == 0
        assert expected_code in (state.trajectory[0].error or "")


def test_l2_approval_binding_trust_timeout_and_replay_protection() -> None:
    enabled = WriteExecutionPolicy(allow_write_dispatch=True)
    base_runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a7",
        autonomy_level=AutonomyLevel.L2,
        kill_switch_active=False,
        expected_version=5,
        safety_snapshot=_snapshot(autonomy=AutonomyLevel.L2),
        policy_version="policy-v1",
        kill_version=1,
    )

    bad_checkpoints = [
        # Untrusted backend source
        (_checkpoint(trusted_backend_source="model:self"), "APPROVAL_UNTRUSTED_SOURCE", AgentStopReason.GUARD_REFUSED),
        # Non-human role ("agent")
        (_checkpoint(role=ActorRole.AGENT.value), "APPROVAL_UNTRUSTED_ROLE", AgentStopReason.GUARD_REFUSED),
        # Arguments changed vs approved digest
        (_checkpoint(args={"maxConnections": 500}), "APPROVAL_DIGEST_MISMATCH", AgentStopReason.GUARD_REFUSED),
        # Target mismatch
        (_checkpoint(target="DestinationRule/other"), "APPROVAL_TARGET_MISMATCH", AgentStopReason.GUARD_REFUSED),
        # Operation mismatch
        (_checkpoint(operation="apply_simulated_action"), "APPROVAL_ACTION_MISMATCH", AgentStopReason.GUARD_REFUSED),
        # Policy version changed after approval
        (_checkpoint(policy_version="policy-v0"), "POLICY_VERSION_CHANGED", AgentStopReason.GUARD_REFUSED),
        # Kill version changed after approval
        (_checkpoint(kill_version=0), "KILL_VERSION_CHANGED", AgentStopReason.KILL_SWITCH_ACTIVE),
        # Plan edited -> prior approval invalidated
        (_checkpoint(decision_kind=ApprovalDecisionKind.EDIT), "APPROVAL_INVALIDATED", AgentStopReason.ESCALATION_REQUIRED),
        # Approval expired -> escalates (never auto-approve)
        (_checkpoint(expires_at="2026-12-04T05:59:59Z"), "APPROVAL_EXPIRED", AgentStopReason.ESCALATION_REQUIRED),
        # Future-dated approval decision
        (_checkpoint(decided_at="2026-12-04T06:02:00Z"), "APPROVAL_FUTURE_DATED", AgentStopReason.GUARD_REFUSED),
        # Pending approval timed out (>= 10 min) -> escalates (never auto-approve)
        (
            _checkpoint(include_decision=False, requested_at="2026-12-04T05:49:00Z"),
            "APPROVAL_TIMEOUT",
            AgentStopReason.ESCALATION_REQUIRED,
        ),
    ]

    for cp, expected_code, expected_stop in bad_checkpoints:
        loop, _, spy, _ = _harness(ScriptedReasoning([_write_reply()]), write_policy=enabled)
        state = loop.run(_obs(), replace(base_runtime, approval_checkpoint=cp))
        assert state.stop_reason == expected_stop
        assert len(spy.calls) == 0
        assert expected_code in (state.trajectory[0].error or "")

    # Approval replay protection: first L2 dispatch succeeds via IncidentCommand;
    # replaying the same approval on a subsequent run is refused with APPROVAL_REPLAYED
    # and zero second call.
    valid_cp = _checkpoint()
    stop_reply = RawModelReply(
        raw_text=json.dumps({"action": "stop", "stop_reason": "completed", "evidence_refs": []}),
        adapter="llm",
        model="m",
    )
    loop_replay, _, spy_replay, _ = _harness(
        ScriptedReasoning([_write_reply(idem="idem-first"), stop_reply, _write_reply(idem="idem-replay")]),
        write_policy=enabled,
        trusted_approver_subjects=frozenset({"sre-alice"}),
    )
    state_first = loop_replay.run(_obs(), replace(base_runtime, approval_checkpoint=valid_cp))
    assert state_first.stop_reason == AgentStopReason.COMPLETED
    assert len(spy_replay.calls) == 1
    assert spy_replay.calls[0][3] == "idem-first"

    state_replay = loop_replay.run(_obs(), replace(base_runtime, approval_checkpoint=valid_cp))
    assert state_replay.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_replay.calls) == 1
    assert "APPROVAL_REPLAYED" in (state_replay.trajectory[-1].error or "")

    # Already-consumed digest in checkpoint is also refused immediately
    consumed_cp = _checkpoint(consumed_digests=frozenset({valid_cp.action_digest or ""}))
    loop_c, _, spy_c, _ = _harness(ScriptedReasoning([_write_reply()]), write_policy=enabled)
    state_c = loop_c.run(_obs(), replace(base_runtime, approval_checkpoint=consumed_cp))
    assert state_c.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_c.calls) == 0
    assert "APPROVAL_REPLAYED" in (state_c.trajectory[0].error or "")


def test_kill_switch_immediately_before_dispatch_and_backend_final_authority() -> None:
    enabled = WriteExecutionPolicy(allow_write_dispatch=True)
    read_reply = RawModelReply(
        raw_text=json.dumps(
            {
                "action": "tool_call",
                "tool_name": "query_metrics",
                "arguments": {"metric_name": "http_requests_total"},
                "evidence_refs": ["MET-A4"],
                "reasoning_summary": "Read metrics first",
            }
        ),
        adapter="llm",
        model="m",
    )
    write_reply = _write_reply("apply_simulated_action")

    runtime_l3 = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a7",
        autonomy_level=AutonomyLevel.L3,
        kill_switch_active=False,
        expected_version=5,
        safety_snapshot=_snapshot(autonomy=AutonomyLevel.L3, kill_switch_enabled=False),
        policy_version="policy-v1",
        kill_version=1,
    )
    runtime_killed_snapshot = replace(
        runtime_l3,
        safety_snapshot=_snapshot(autonomy=AutonomyLevel.L3, kill_switch_enabled=True, kill_version=2),
        kill_version=2,
    )

    # 1. Kill switch activates via refreshed SafetySnapshot immediately before step 1 write dispatch
    refresh_count = 0

    def refresher() -> ToolRuntimeContext:
        nonlocal refresh_count
        refresh_count += 1
        return runtime_l3 if refresh_count == 1 else runtime_killed_snapshot

    loop_kill, _, spy_kill, _ = _harness(
        ScriptedReasoning([read_reply, write_reply]),
        write_policy=enabled,
    )
    state_kill = loop_kill.run(_obs(), runtime_l3, runtime_refresher=refresher)
    assert state_kill.stop_reason == AgentStopReason.KILL_SWITCH_ACTIVE
    assert state_kill.kill_switch_active is True
    assert state_kill.effective_autonomy() == AutonomyLevel.L0
    assert len(spy_kill.calls) == 0
    assert state_kill.trajectory[-1].guard_trace is not None
    assert state_kill.trajectory[-1].guard_trace.effective_decision == GuardOutcome.REFUSE

    # 2. Operator takeover forces L0 and blocks dispatch
    loop_takeover, _, spy_takeover, _ = _harness(
        ScriptedReasoning([write_reply]),
        write_policy=enabled,
    )
    state_takeover = loop_takeover.run(
        _obs(),
        replace(runtime_l3, approval_checkpoint=_checkpoint(operator_taken_over=True)),
    )
    assert state_takeover.stop_reason == AgentStopReason.AUTONOMY_RESTRICTED
    assert len(spy_takeover.calls) == 0

    # 3. Backend remains final authorization authority: even when agent-side L3 checks PASS,
    #    Sakib's backend FORBIDDEN refusal terminates the loop without bypassing admission.
    loop_backend_refuse, _, spy_backend, _ = _harness(
        ScriptedReasoning([write_reply]),
        write_policy=enabled,
        refuse_backend_with="FORBIDDEN",
    )
    state_backend = loop_backend_refuse.run(_obs(), runtime_l3)
    assert state_backend.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_backend.calls) == 1
    assert "FORBIDDEN" in (state_backend.trajectory[0].error or "")
