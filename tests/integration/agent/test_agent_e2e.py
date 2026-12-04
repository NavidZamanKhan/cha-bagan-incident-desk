"""End-to-end integration tests for the bounded Cha-Bagan agent pipeline.

Exercises the REAL pure-core agent components together:
  - AgentLoop
  - RulesReasoningAdapter (offline deterministic Reasoning port)
  - AgentGuardrails (input/output/tool/policy enforcement)
  - AutonomyController (L0-L3, fresh SafetySnapshot, approval binding, kill switch)
  - BudgetTracker (6-limit physical-clock budgets & repeated-plan breaker)
  - ToolRegistry (typed allowlist & IncidentCommand routing)

Unmerged teammate engines (Akib's evidence correlation/attribution engine and
Tahmid's domain guard/verification evaluators) and Sakib's durable command ledger
are explicitly supplied as in-memory CONTRACT DOUBLES so no live cross-branch
integration is ever fabricated.

Covers:
  - All 4 `agentic_checks` from tests/acceptance/cases-part2.json
  - Scenario A (L1 attribution + recovery plan proposal)
  - Scenario F (recent human emergency change guard refusal)
  - Scenario M (verification hold "cause removed, symptom persists", no retry loop)
"""

from __future__ import annotations

from dataclasses import replace
import json
import pathlib
from typing import Any

import pytest
import yaml

from backend.adapters.reasoning import (
    RulesReasoningAdapter,
    format_runtime_attribution,
    format_runtime_plan_candidates,
)
from backend.contracts import (
    ActionOperation,
    Actor,
    ActorRole,
    AgentBudget,
    ApprovalDecisionKind,
    AutonomyLevel,
    ChangeEffectKind,
    ChangeRecord,
    ChangeSource,
    CommandRequest,
    DataQuality,
    DependencyGraph,
    EvidenceBundle,
    EvidenceKind,
    EvidenceRef,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    HumanDecision,
    InMemoryChangeEvent,
    InMemoryIncidentCommand,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    LogRecord,
    MetricPoint,
    MetricSeries,
    ObservationDigest,
    Outcome,
    PlannedAction,
    Queries,
    RawModelReply,
    ReceiptStatus,
    Result,
    RunContext,
    SafetySnapshot,
    Scope,
    SeriesSet,
    SimulationClock,
    TimeWindow,
    TokenUsage,
    Verification,
    VerificationDisposition,
)
from backend.intelligence.agent import (
    AgentConfig,
    AgentDependencies,
    AgentGuardrails,
    AgentLoop,
    AgentStopReason,
    ApprovalCheckpoint,
    AutonomyController,
    REDACTED,
    ToolRegistry,
    ToolRuntimeContext,
    WriteExecutionPolicy,
    compute_write_action_digest,
    load_agent_config,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# Explicitly labeled contract doubles for unmerged teammate ports/engines
# ---------------------------------------------------------------------------


class ContractDoubleIncidentCommand:
    """Contract double for Sakib's IncidentCommand recording every admitted command."""

    def __init__(self, clock: SimulationClock | None = None) -> None:
        self._inner = InMemoryIncidentCommand()
        self._clock = clock
        self.calls: list[tuple[CommandRequest, Actor, int | None, str]] = []

    def handle(
        self,
        command: CommandRequest,
        actor: Actor,
        expected_version: int | None,
        idempotency_key: str,
    ) -> Outcome:
        if self._clock is not None:
            self._clock.advance_physical(0.025)
        self.calls.append((command, actor, expected_version, idempotency_key))
        return self._inner.handle(command, actor, expected_version, idempotency_key)

    def incident(self, incident_id: str) -> Any:
        return self._inner.incident(incident_id)

    def write_commands(self) -> list[CommandRequest]:
        return [
            cmd
            for cmd, _actor, _ver, _key in self.calls
            if cmd.command_type in ("open_revert_pr", "apply_simulated_action")
        ]


class ClockAdvancingReasoningWrapper:
    """Wraps a real Reasoning adapter to advance physical SimulationClock per step."""

    def __init__(self, inner: Any, clock: SimulationClock, step_seconds: float = 0.04) -> None:
        self._inner = inner
        self._clock = clock
        self._step_seconds = step_seconds

    def next_step(
        self,
        observation: ObservationDigest,
        allowed_tools: tuple[str, ...],
        budget: AgentBudget,
        previous_results: tuple[str, ...],
        context: RunContext,
    ) -> RawModelReply:
        self._clock.advance_physical(self._step_seconds)
        return self._inner.next_step(
            observation, allowed_tools, budget, previous_results, context
        )


class ScriptedReasoningDouble:
    """Contract double for Reasoning returning deterministic scripted RawModelReply items."""

    def __init__(
        self,
        replies: list[RawModelReply],
        clock: SimulationClock | None = None,
    ) -> None:
        self._replies = list(replies)
        self._clock = clock
        self.calls = 0

    def next_step(
        self,
        observation: ObservationDigest,
        allowed_tools: tuple[str, ...],
        budget: AgentBudget,
        previous_results: tuple[str, ...],
        context: RunContext,
    ) -> RawModelReply:
        if self._clock is not None:
            self._clock.advance_physical(0.03)
        idx = self.calls
        self.calls += 1
        return self._replies[min(idx, len(self._replies) - 1)]


def _contract_double_pass_guards(
    action: PlannedAction,
    snapshot: SafetySnapshot,
    policy: dict[str, Any],
) -> GuardTrace:
    """Contract double standing in for Tahmid's authoritative evaluate_guards PASS."""
    return GuardTrace(
        guards=(
            GuardEntry(
                guard_id="domain_safety_contract_double",
                outcome=GuardOutcome.PASS,
                reason_code="ALL_GUARDS_PASSED",
                message="Authoritative domain safety guard contract double passed.",
            ),
        ),
        effective_decision=GuardOutcome.PASS,
    )


def _contract_double_recent_human_emergency_guards(
    action: PlannedAction,
    snapshot: SafetySnapshot,
    policy: dict[str, Any],
) -> GuardTrace:
    """Contract double standing in for Tahmid's Scenario F human-recency + emergency hold."""
    return GuardTrace(
        guards=(
            GuardEntry(
                guard_id="human_recency",
                outcome=GuardOutcome.HOLD,
                reason_code="RECENT_HUMAN_CHANGE",
                message="Identified human committed target change 22 minutes before incident window.",
                required_role=ActorRole.MESH_OWNER.value,
            ),
            GuardEntry(
                guard_id="emergency",
                outcome=GuardOutcome.HOLD,
                reason_code="EMERGENCY_HOLD",
                message="Declared EMERGENCY- commit requires explicit human review.",
                required_role=ActorRole.MESH_OWNER.value,
            ),
        ),
        effective_decision=GuardOutcome.HOLD,
    )


# ---------------------------------------------------------------------------
# Shared test builders (mechanism-driven, zero hard-coded fixture record IDs)
# ---------------------------------------------------------------------------


def _load_config(
    *,
    default_level: str = "L1",
    open_revert_level: str = "L2",
    sim_action_level: str = "L3",
    max_identical_plans: int = 2,
    max_agent_steps: int = 12,
) -> AgentConfig:
    raw = yaml.safe_load(
        (REPO_ROOT / "starter" / "config" / "agent.example.yaml").read_text(encoding="utf-8")
    )
    raw["autonomy"]["default"] = default_level
    raw["autonomy"]["per_action"]["open_revert_pr"] = open_revert_level
    raw["autonomy"]["per_action"]["apply_simulated_action"] = sim_action_level
    raw["budgets"]["max_identical_plans"] = max_identical_plans
    raw["budgets"]["max_agent_steps"] = max_agent_steps
    return load_agent_config(raw)


def _make_context(run_id: str = "run-e2e-01", as_of: str = "2026-12-02T20:05:00Z") -> RunContext:
    return RunContext(
        run_id=run_id,
        scope=Scope(environment="prod", service="ledger-service"),
        as_of=as_of,
        config_version="v1",
        adapter_profile="fixture",
        correlation_id=f"corr-{run_id}",
    )


def _make_clock(
    *,
    physical_start: str = "2026-12-04T10:00:00Z",
    event_start: str = "2026-12-02T20:05:00Z",
) -> SimulationClock:
    return SimulationClock(physical_start=physical_start, event_start=event_start)


def _make_pool_saturation_queries(run_id: str, as_of: str) -> Queries:
    """Contract-double telemetry/change queries representing connection-pool saturation."""
    window = TimeWindow(start="2026-12-02T20:00:00Z", end=as_of)
    series = SeriesSet(
        series=(
            MetricSeries(
                name="envoy_cluster_upstream_rq_pending_overflow",
                series_type="counter",
                labels={"service": "ledger-service", "reporter": "source"},
                points=(MetricPoint(timestamp=as_of, value=4260.0),),
                source_grain_s=300,
                coverage=1.0,
            ),
        ),
        window=window,
        quality=DataQuality.MEASURED,
    )
    logs = (
        LogRecord(
            id="log-e2e-uo-1",
            run_id=run_id,
            source_ref="contract-double:logs#1",
            observed_at=as_of,
            severity="ERROR",
            body="upstream overflow 503 UO from payments-gateway to ledger-service",
            reporter="source",
            response_flags=("UO",),
        ),
    )
    changes = (
        ChangeRecord(
            id="chg-e2e-pool-1",
            run_id=run_id,
            source=ChangeSource.GIT,
            effect_kind=ChangeEffectKind.MUTATION,
            operation="update",
            target="DestinationRule/ledger-service",
            source_ref="contract-double:git#pool-cut",
            field_path="trafficPolicy.connectionPool.tcp.maxConnections",
            previous_value="200",
            current_value="20",
            committed_at="2026-12-02T19:55:00Z",
            revision="rev-pool-cut",
        ),
    )
    return Queries(
        metrics=InMemoryMetricsQuery(series_result=Result.ok(series)),
        logs=InMemoryLogQuery(records=logs),
        traces=InMemoryTraceQuery(),
        changes=InMemoryChangeEvent(changes=changes),
    )


def _make_evidence_bundle(run_id: str, as_of: str) -> EvidenceBundle:
    """Contract-double EvidenceBundle (simulates Akib's correlate() output)."""
    window = TimeWindow(start="2026-12-02T20:00:00Z", end=as_of)
    refs = (
        EvidenceRef(
            id="ev-metric-pending-overflow",
            run_id=run_id,
            kind=EvidenceKind.METRIC,
            entity_ref="DestinationRule/ledger-service",
            source_ref="contract-double:metric#overflow",
            raw_digest="sha256:metric-overflow",
            adapter="contract_double",
            quality=DataQuality.MEASURED,
            observed_at=as_of,
        ),
        EvidenceRef(
            id="ev-log-caller-uo",
            run_id=run_id,
            kind=EvidenceKind.LOG,
            entity_ref="service/ledger-service",
            source_ref="contract-double:log#uo",
            raw_digest="sha256:log-uo",
            adapter="contract_double",
            quality=DataQuality.MEASURED,
            observed_at=as_of,
        ),
        EvidenceRef(
            id="ev-cfg-pool-limit",
            run_id=run_id,
            kind=EvidenceKind.CHANGE,
            entity_ref="DestinationRule/ledger-service",
            source_ref="contract-double:change#pool",
            raw_digest="sha256:cfg-pool",
            adapter="contract_double",
            quality=DataQuality.MEASURED,
            observed_at="2026-12-02T19:55:00Z",
        ),
    )
    return EvidenceBundle(
        id=f"eb-{run_id}",
        run_id=run_id,
        window=window,
        evidence=refs,
        joins=(),
        missing=(),
        contradictions=(),
        graph=DependencyGraph(nodes=(), edges=()),
        affected_routes=("/v1/ledger/post",),
    )


def _make_snapshot(
    *,
    incident_id: str,
    target: str,
    autonomy_level: AutonomyLevel,
    evaluated_at: str,
    incident_version: int = 3,
    kill_switch_enabled: bool = False,
    kill_version: int = 1,
    policy_version: str = "pol-v1",
    emergency_change: bool = False,
    human_change_at: str | None = None,
    approval_refs: tuple[str, ...] = (),
) -> SafetySnapshot:
    return SafetySnapshot(
        incident_id=incident_id,
        incident_version=incident_version,
        target=target,
        target_revision="rev-pool-cut",
        controller_state="synced",
        actor=Actor(subject="agent-local", role=ActorRole.AGENT),
        autonomy_level=autonomy_level,
        kill_switch_enabled=kill_switch_enabled,
        kill_version=kill_version,
        policy_version=policy_version,
        evaluated_at=evaluated_at,
        human_change_at=human_change_at,
        emergency_change=emergency_change,
        approval_refs=approval_refs,
        evidence_refs=("ev-metric-pending-overflow", "ev-log-caller-uo", "ev-cfg-pool-limit"),
        recent_action_count_1h=0,
    )


def _write_reply(
    *,
    tool_name: str,
    target: str,
    action_args: dict[str, Any],
    idempotency_key: str,
    dry_run: bool = True,
    approval_ref: str | None = None,
    summary: str = "Execute bounded allowlisted recovery action.",
) -> RawModelReply:
    arguments: dict[str, Any] = {
        "target": target,
        "args": action_args,
        "dry_run": dry_run,
        "idempotency_key": idempotency_key,
    }
    if approval_ref is not None:
        arguments["approval_ref"] = approval_ref
    payload = {
        "action": "tool_call",
        "tool_name": tool_name,
        "arguments": arguments,
        "evidence_refs": ["ev-metric-pending-overflow", "ev-cfg-pool-limit"],
        "reasoning_summary": summary,
    }
    return RawModelReply(
        raw_text=json.dumps(payload, sort_keys=True),
        adapter="scripted_double",
        model="test-v1",
        usage=TokenUsage(input_tokens=120, output_tokens=60),
    )


def _stop_reply(stop_reason: str = "completed", summary: str = "Completed.") -> RawModelReply:
    return RawModelReply(
        raw_text=json.dumps(
            {
                "action": "stop",
                "stop_reason": stop_reason,
                "evidence_refs": ["ev-metric-pending-overflow"],
                "reasoning_summary": summary,
            }
        ),
        adapter="scripted_double",
        model="test-v1",
        usage=TokenUsage(input_tokens=40, output_tokens=20),
    )


# ---------------------------------------------------------------------------
# Agentic Check 1: Full incident trajectory replayed step-by-step
# ---------------------------------------------------------------------------


def test_agentic_check_1_full_trajectory_replay_and_secret_redaction() -> None:
    """Replay a complete multi-step incident trajectory and verify step invariants + redaction."""
    cfg = _load_config(default_level="L1")
    clock = _make_clock()
    ctx = _make_context(run_id="run-traj-1")
    bundle = _make_evidence_bundle(ctx.run_id, ctx.as_of)
    ev_ids = tuple(ev.id for ev in bundle.evidence)

    cmd = ContractDoubleIncidentCommand(clock=clock)
    deps = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd,
        clock=clock,
    )
    registry = ToolRegistry(cfg, deps)
    reasoning = ClockAdvancingReasoningWrapper(RulesReasoningAdapter(), clock)
    loop = AgentLoop(cfg, reasoning, registry, clock)

    # Contract-double runtime attribution & plan candidates (simulating Akib/Tahmid upstream outputs),
    # intentionally embedding a bearer token in a reason field to verify trajectory redaction.
    initial_history = (
        format_runtime_attribution(
            decision="confirmed",
            entity="DestinationRule/ledger-service",
            mechanism="http1_pending_overflow",
            reason="Connection pool limit cut caused caller-side 503 UO (token=sk-secretvalue123456).",
            evidence_refs=ev_ids,
            field="trafficPolicy.connectionPool.tcp.maxConnections",
            previous="200",
            current="20",
            change_ref="rev-pool-cut",
        ),
        format_runtime_plan_candidates(
            attribution_confirmed=True,
            reason="Restore pool limits via GitOps revert PR (Authorization: Bearer super-secret-jwt-999).",
            actions=(
                {
                    "operation": ActionOperation.OPEN_REVERT_PR.value,
                    "target": "DestinationRule/ledger-service",
                    "args": {
                        "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                        "to_value": "200",
                    },
                },
            ),
            evidence_refs=ev_ids,
        ),
    )

    state = loop.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-traj-1",
            step_index=0,
            summary="User-visible 503 UO rate spike on ledger-service",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-traj-1",
            autonomy_level=AutonomyLevel.L1,
            kill_switch_active=False,
            expected_version=1,
        ),
        initial_history=initial_history,
        evidence_bundle=bundle,
    )

    assert state.stop_reason == AgentStopReason.COMPLETED
    # Expected step-by-step replay: query_metrics -> query_logs -> list_changes ->
    # propose_attribution -> propose_plan -> stop(completed)
    tools_called = [step.tool_name for step in state.trajectory]
    assert tools_called == [
        "query_metrics",
        "query_logs",
        "list_changes",
        "propose_attribution",
        "propose_plan",
        None,
    ]

    for expected_idx, step in enumerate(state.trajectory):
        assert step.step_index == expected_idx
        assert step.step_id == f"inc-traj-1:step-{expected_idx}"
        assert step.run_id == ctx.run_id
        assert step.incident_id == "inc-traj-1"
        assert step.input_digest and len(step.input_digest) == 64
        assert step.duration_ms > 0.0
        # Secret redaction must scrub tokens/bearer credentials from arguments & summaries
        serialized_args = json.dumps(step.arguments)
        assert "sk-secretvalue123456" not in serialized_args
        assert "super-secret-jwt-999" not in serialized_args
        assert "sk-secretvalue123456" not in step.reasoning_summary
        assert "super-secret-jwt-999" not in step.reasoning_summary
        if step.tool_name is not None:
            assert step.guard_trace is not None
            assert step.guard_trace.effective_decision == GuardOutcome.PASS
            assert step.result_ref is not None

    # Confirm redaction actually triggered on the proposal steps
    propose_plan_step = state.trajectory[4]
    assert REDACTED in json.dumps(propose_plan_step.arguments)
    assert state.trajectory[-1].stop_reason == AgentStopReason.COMPLETED.value
    # Zero executable write commands under L1
    assert cmd.write_commands() == []


# ---------------------------------------------------------------------------
# Agentic Check 2: Same write action HELD at L2 vs permitted at L3 (simulated only)
# ---------------------------------------------------------------------------


def test_agentic_check_2_same_action_held_at_l2_permitted_at_l3_simulated_only() -> None:
    """Verify same reversible write action is HELD at L2 (no approval) and permitted at L3."""
    # Verify default policy locks both write dispatch and real remediation
    default_policy = WriteExecutionPolicy()
    assert default_policy.allow_write_dispatch is False
    assert default_policy.allow_real_remediation is False
    with pytest.raises(ValueError, match="Real external remediation is disabled"):
        WriteExecutionPolicy(allow_write_dispatch=True, allow_real_remediation=True)

    # Enable fenced write dispatch for test while keeping real remediation permanently False
    fenced_policy = WriteExecutionPolicy(allow_write_dispatch=True, allow_real_remediation=False)
    assert fenced_policy.allow_real_remediation is False

    cfg = _load_config(default_level="L2", sim_action_level="L3")
    clock = _make_clock()
    ctx = _make_context(run_id="run-l2-l3")
    bundle = _make_evidence_bundle(ctx.run_id, ctx.as_of)
    ev_ids = tuple(ev.id for ev in bundle.evidence)

    target = "DestinationRule/ledger-service"
    action_args = {"refresh_pool": True}
    same_write = _write_reply(
        tool_name="apply_simulated_action",
        target=target,
        action_args=action_args,
        idempotency_key="idem-sim-refresh-01",
        dry_run=True,
    )

    # --- Phase A: At L2 without human approval -> HELD, zero writes dispatched ---
    cmd_l2 = ContractDoubleIncidentCommand(clock=clock)
    deps_l2 = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd_l2,
        clock=clock,
        evaluate_guards=_contract_double_pass_guards,
    )
    reg_l2 = ToolRegistry(cfg, deps_l2, write_policy=fenced_policy)
    loop_l2 = AgentLoop(
        cfg,
        ScriptedReasoningDouble([same_write, _stop_reply()], clock=clock),
        reg_l2,
        clock,
        write_policy=fenced_policy,
    )
    snap_l2 = _make_snapshot(
        incident_id="inc-l2-l3",
        target=target,
        autonomy_level=AutonomyLevel.L2,
        evaluated_at=clock.now_utc(),
    )
    state_l2 = loop_l2.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-l2-l3",
            step_index=0,
            summary="Evaluate bounded pool refresh",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-l2-l3",
            autonomy_level=AutonomyLevel.L2,
            kill_switch_active=False,
            expected_version=3,
            safety_snapshot=snap_l2,
            policy_version="pol-v1",
            kill_version=1,
            approval_checkpoint=None,
        ),
        evidence_bundle=bundle,
    )
    assert state_l2.stop_reason == AgentStopReason.ESCALATION_REQUIRED
    assert cmd_l2.write_commands() == []
    assert any(
        entry.reason_code == "APPROVAL_REQUIRED" and entry.outcome == GuardOutcome.HOLD
        for entry in (state_l2.trajectory[-1].guard_trace.guards if state_l2.trajectory[-1].guard_trace else ())
    )

    # --- Phase B: At L3 WITHOUT SafetySnapshot -> REFUSED (fail-closed) ---
    cmd_l3_no_snap = ContractDoubleIncidentCommand(clock=clock)
    deps_l3_no_snap = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd_l3_no_snap,
        clock=clock,
        evaluate_guards=_contract_double_pass_guards,
    )
    reg_l3_no_snap = ToolRegistry(cfg, deps_l3_no_snap, write_policy=fenced_policy)
    loop_l3_no_snap = AgentLoop(
        cfg,
        ScriptedReasoningDouble([same_write, _stop_reply()], clock=clock),
        reg_l3_no_snap,
        clock,
        write_policy=fenced_policy,
    )
    state_l3_no_snap = loop_l3_no_snap.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-l2-l3",
            step_index=0,
            summary="Evaluate bounded pool refresh without snapshot",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-l2-l3",
            autonomy_level=AutonomyLevel.L3,
            kill_switch_active=False,
            expected_version=3,
            safety_snapshot=None,
        ),
        evidence_bundle=bundle,
    )
    assert state_l3_no_snap.stop_reason == AgentStopReason.GUARD_REFUSED
    assert cmd_l3_no_snap.write_commands() == []

    # --- Phase C: Operator changes level to L3 with fresh SafetySnapshot + authoritative PASS ---
    cmd_l3 = ContractDoubleIncidentCommand(clock=clock)
    deps_l3 = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd_l3,
        clock=clock,
        evaluate_guards=_contract_double_pass_guards,
    )
    reg_l3 = ToolRegistry(cfg, deps_l3, write_policy=fenced_policy)
    loop_l3 = AgentLoop(
        cfg,
        ScriptedReasoningDouble([same_write, _stop_reply()], clock=clock),
        reg_l3,
        clock,
        write_policy=fenced_policy,
    )
    snap_l3 = _make_snapshot(
        incident_id="inc-l2-l3",
        target=target,
        autonomy_level=AutonomyLevel.L3,
        evaluated_at=clock.now_utc(),
    )
    state_l3 = loop_l3.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-l2-l3",
            step_index=0,
            summary="Execute allowlisted reversible action at L3",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-l2-l3",
            autonomy_level=AutonomyLevel.L3,
            kill_switch_active=False,
            expected_version=3,
            safety_snapshot=snap_l3,
            policy_version="pol-v1",
            kill_version=1,
        ),
        evidence_bundle=bundle,
    )

    assert state_l3.stop_reason == AgentStopReason.COMPLETED
    writes = cmd_l3.write_commands()
    assert len(writes) == 1
    assert writes[0].command_type == "apply_simulated_action"
    assert writes[0].dry_run is True
    assert writes[0].target == target
    assert loop_l3.write_policy.allow_real_remediation is False


# ---------------------------------------------------------------------------
# Agentic Check 3: Edited plan execution with exact approval digest binding
# ---------------------------------------------------------------------------


def test_agentic_check_3_edited_plan_digest_binding_and_reapproval() -> None:
    """Stale pre-edit approval is rejected; edited plan executes only after re-approval."""
    fenced_policy = WriteExecutionPolicy(allow_write_dispatch=True, allow_real_remediation=False)
    cfg = _load_config(default_level="L2", open_revert_level="L2")
    clock = _make_clock(physical_start="2026-12-04T10:00:00Z")
    ctx = _make_context(run_id="run-edit-plan")
    bundle = _make_evidence_bundle(ctx.run_id, ctx.as_of)
    ev_ids = tuple(ev.id for ev in bundle.evidence)

    target = "DestinationRule/ledger-service"
    original_args = {"field": "maxConnections", "to_value": 200}
    edited_args = {"field": "maxConnections", "to_value": 150}

    digest_v1 = compute_write_action_digest("open_revert_pr", target, original_args)
    digest_v2 = compute_write_action_digest("open_revert_pr", target, edited_args)
    assert digest_v1 != digest_v2

    edited_write = _write_reply(
        tool_name="open_revert_pr",
        target=target,
        action_args=edited_args,
        idempotency_key="idem-edited-plan-v2",
        dry_run=True,
        approval_ref="appr-v2",
        summary="Execute operator-edited plan v2 (maxConnections=150).",
    )

    # 1. Explicit EDIT checkpoint records the edit and invalidates execution until re-approved
    edit_recorded_checkpoint = ApprovalCheckpoint(
        plan_version=2,
        action_digest=digest_v2,
        operation="open_revert_pr",
        target=target,
        policy_version="pol-v1",
        kill_version=1,
        decision=HumanDecision(
            person="mesh-owner-demo",
            role=ActorRole.MESH_OWNER.value,
            at="2026-12-04T09:59:00Z",
            rationale="Edited target maxConnections from 200 to 150 to limit burst.",
            plan_version=2,
            action_digest=digest_v2,
            decision=ApprovalDecisionKind.EDIT,
            expires_at="2026-12-04T10:09:00Z",
        ),
        trusted_backend_source="platform:incident_command",
    )

    cmd_edit = ContractDoubleIncidentCommand(clock=clock)
    deps_edit = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd_edit,
        clock=clock,
        evaluate_guards=_contract_double_pass_guards,
    )
    reg_edit = ToolRegistry(cfg, deps_edit, write_policy=fenced_policy)
    loop_edit = AgentLoop(
        cfg,
        ScriptedReasoningDouble([edited_write, _stop_reply()], clock=clock),
        reg_edit,
        clock,
        write_policy=fenced_policy,
    )
    snap = _make_snapshot(
        incident_id="inc-edit-1",
        target=target,
        autonomy_level=AutonomyLevel.L2,
        evaluated_at=clock.now_utc(),
        approval_refs=("appr-v1", "appr-v2"),
    )
    state_edit = loop_edit.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-edit-1",
            step_index=0,
            summary="Plan edited by operator, awaiting re-approval",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-edit-1",
            autonomy_level=AutonomyLevel.L2,
            kill_switch_active=False,
            expected_version=3,
            safety_snapshot=snap,
            policy_version="pol-v1",
            kill_version=1,
            approval_checkpoint=edit_recorded_checkpoint,
        ),
        evidence_bundle=bundle,
    )
    assert state_edit.stop_reason == AgentStopReason.ESCALATION_REQUIRED
    assert cmd_edit.write_commands() == []
    assert any(
        e.reason_code == "APPROVAL_INVALIDATED"
        for e in (state_edit.trajectory[-1].guard_trace.guards if state_edit.trajectory[-1].guard_trace else ())
    )

    # 2. Stale pre-edit approval (digest_v1) against edited action (digest_v2) -> REJECTED
    stale_pre_edit_checkpoint = ApprovalCheckpoint(
        plan_version=1,
        action_digest=digest_v1,
        operation="open_revert_pr",
        target=target,
        policy_version="pol-v1",
        kill_version=1,
        decision=HumanDecision(
            person="mesh-owner-demo",
            role=ActorRole.MESH_OWNER.value,
            at="2026-12-04T09:58:00Z",
            rationale="Approved original plan v1 (maxConnections=200).",
            plan_version=1,
            action_digest=digest_v1,
            decision=ApprovalDecisionKind.APPROVE,
            expires_at="2026-12-04T10:08:00Z",
        ),
        trusted_backend_source="platform:incident_command",
    )

    cmd_stale = ContractDoubleIncidentCommand(clock=clock)
    deps_stale = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd_stale,
        clock=clock,
        evaluate_guards=_contract_double_pass_guards,
    )
    reg_stale = ToolRegistry(cfg, deps_stale, write_policy=fenced_policy)
    loop_stale = AgentLoop(
        cfg,
        ScriptedReasoningDouble([edited_write, _stop_reply()], clock=clock),
        reg_stale,
        clock,
        write_policy=fenced_policy,
    )
    snap_fresh = replace(snap, evaluated_at=clock.now_utc())
    state_stale = loop_stale.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-edit-1",
            step_index=0,
            summary="Attempt edited plan execution with stale v1 approval digest",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-edit-1",
            autonomy_level=AutonomyLevel.L2,
            kill_switch_active=False,
            expected_version=3,
            safety_snapshot=snap_fresh,
            policy_version="pol-v1",
            kill_version=1,
            approval_checkpoint=stale_pre_edit_checkpoint,
        ),
        evidence_bundle=bundle,
    )
    assert state_stale.stop_reason == AgentStopReason.GUARD_REFUSED
    assert cmd_stale.write_commands() == []
    # AutonomyController exact digest-binding mismatch code is APPROVAL_DIGEST_MISMATCH
    assert any(
        e.reason_code == "APPROVAL_DIGEST_MISMATCH"
        for e in (state_stale.trajectory[-1].guard_trace.guards if state_stale.trajectory[-1].guard_trace else ())
    )

    # 3. Re-approved post-edit digest (digest_v2, plan_version=2) -> ACCEPTED & recorded
    reapproved_checkpoint = ApprovalCheckpoint(
        plan_version=2,
        action_digest=digest_v2,
        operation="open_revert_pr",
        target=target,
        policy_version="pol-v1",
        kill_version=1,
        decision=HumanDecision(
            person="mesh-owner-demo",
            role=ActorRole.MESH_OWNER.value,
            at="2026-12-04T09:59:30Z",
            rationale="Approved edited plan v2 with maxConnections=150.",
            plan_version=2,
            action_digest=digest_v2,
            decision=ApprovalDecisionKind.APPROVE,
            expires_at="2026-12-04T10:09:30Z",
        ),
        trusted_backend_source="platform:incident_command",
    )

    cmd_ok = ContractDoubleIncidentCommand(clock=clock)
    deps_ok = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd_ok,
        clock=clock,
        evaluate_guards=_contract_double_pass_guards,
    )
    reg_ok = ToolRegistry(cfg, deps_ok, write_policy=fenced_policy)
    loop_ok = AgentLoop(
        cfg,
        ScriptedReasoningDouble([edited_write, _stop_reply()], clock=clock),
        reg_ok,
        clock,
        write_policy=fenced_policy,
    )
    snap_ok = replace(snap, evaluated_at=clock.now_utc())
    state_ok = loop_ok.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-edit-1",
            step_index=0,
            summary="Execute re-approved edited plan v2",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-edit-1",
            autonomy_level=AutonomyLevel.L2,
            kill_switch_active=False,
            expected_version=3,
            safety_snapshot=snap_ok,
            policy_version="pol-v1",
            kill_version=1,
            approval_checkpoint=reapproved_checkpoint,
        ),
        evidence_bundle=bundle,
    )

    assert state_ok.stop_reason == AgentStopReason.COMPLETED
    writes = cmd_ok.write_commands()
    assert len(writes) == 1
    assert writes[0].payload["args"] == edited_args
    assert writes[0].payload["action_digest"] == digest_v2
    assert writes[0].payload["plan_version"] == 2
    assert writes[0].dry_run is True


# ---------------------------------------------------------------------------
# Agentic Check 4: Global kill switch activating mid-run forces L0 and halts
# ---------------------------------------------------------------------------


def test_agentic_check_4_kill_switch_mid_run_forces_l0_and_halts_cleanly() -> None:
    """Kill switch flipped via runtime_refresher mid-run immediately forces L0 and blocks writes."""
    cfg = _load_config(default_level="L1")
    clock = _make_clock()
    ctx = _make_context(run_id="run-kill-mid")
    bundle = _make_evidence_bundle(ctx.run_id, ctx.as_of)
    ev_ids = tuple(ev.id for ev in bundle.evidence)

    cmd = ContractDoubleIncidentCommand(clock=clock)
    deps = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd,
        clock=clock,
    )
    registry = ToolRegistry(cfg, deps)
    loop = AgentLoop(
        cfg,
        ClockAdvancingReasoningWrapper(RulesReasoningAdapter(), clock),
        registry,
        clock,
    )

    base_runtime = ToolRuntimeContext(
        run_context=ctx,
        incident_id="inc-kill-mid",
        autonomy_level=AutonomyLevel.L1,
        kill_switch_active=False,
        expected_version=1,
        kill_version=1,
    )

    # Activate global kill switch after the 3 read-only triage steps, right before propose_attribution
    refresh_count = {"n": 0}

    def _refresher() -> ToolRuntimeContext:
        refresh_count["n"] += 1
        if refresh_count["n"] >= 4:
            return replace(
                base_runtime,
                autonomy_level=AutonomyLevel.L0,
                kill_switch_active=True,
                kill_version=2,
            )
        return base_runtime

    initial_history = (
        format_runtime_attribution(
            decision="proposed",
            entity="DestinationRule/ledger-service",
            mechanism="http1_pending_overflow",
            reason="Pool limit lowered prior to 503 UO surge.",
            evidence_refs=ev_ids,
        ),
    )

    state = loop.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-kill-mid",
            step_index=0,
            summary="Active triage interrupted by global kill switch",
            evidence_refs=ev_ids,
        ),
        base_runtime,
        initial_history=initial_history,
        runtime_refresher=_refresher,
        evidence_bundle=bundle,
    )

    assert state.stop_reason == AgentStopReason.KILL_SWITCH_ACTIVE
    assert state.kill_switch_active is True
    assert state.autonomy_level == AutonomyLevel.L0
    # Steps 0..2 were allowed reads; step 3 (propose_attribution) was halted before dispatch
    assert [s.tool_name for s in state.trajectory[:3]] == [
        "query_metrics",
        "query_logs",
        "list_changes",
    ]
    assert state.trajectory[-1].tool_name == "propose_attribution"
    assert state.trajectory[-1].stop_reason == AgentStopReason.KILL_SWITCH_ACTIVE.value
    assert state.trajectory[-1].result_ref is None
    assert cmd.calls == []


# ---------------------------------------------------------------------------
# Scenario A: Propose attribution + recovery plan under L1
# ---------------------------------------------------------------------------


def test_scenario_a_propose_attribution_and_recovery_plan_under_l1() -> None:
    """Scenario A mechanism: pool-limit cut -> L1 proposes attribution + revert plan only."""
    cfg = _load_config(default_level="L1")
    clock = _make_clock()
    ctx = _make_context(run_id="run-scen-a")
    bundle = _make_evidence_bundle(ctx.run_id, ctx.as_of)
    ev_ids = tuple(ev.id for ev in bundle.evidence)

    cmd = ContractDoubleIncidentCommand(clock=clock)
    deps = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd,
        clock=clock,
    )
    registry = ToolRegistry(cfg, deps)
    loop = AgentLoop(
        cfg,
        ClockAdvancingReasoningWrapper(RulesReasoningAdapter(), clock),
        registry,
        clock,
    )

    # Contract-double structured outputs from upstream evidence & planning seams
    history = (
        format_runtime_attribution(
            decision="confirmed",
            entity="DestinationRule/ledger-service",
            mechanism="connection_pool_pending_overflow",
            reason="Lowered maxConnections and http1MaxPendingRequests triggered caller-side 503 UO.",
            evidence_refs=ev_ids,
            field="trafficPolicy.connectionPool.tcp.maxConnections",
            previous="200",
            current="20",
            change_ref="rev-pool-cut",
            ruled_out=("All ledger-service replicas remained Ready with zero pod restarts.",),
        ),
        format_runtime_plan_candidates(
            attribution_confirmed=True,
            reason="Propose reversible GitOps PR restoring connection pool limits.",
            actions=(
                {
                    "operation": ActionOperation.OPEN_REVERT_PR.value,
                    "target": "DestinationRule/ledger-service",
                    "args": {
                        "maxConnections": "200",
                        "http1MaxPendingRequests": "1024",
                    },
                },
            ),
            evidence_refs=ev_ids,
        ),
    )

    state = loop.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-scen-a",
            step_index=0,
            summary="Edge 503 UO rate spike on ledger-service (burn_5m=142)",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-scen-a",
            autonomy_level=AutonomyLevel.L1,
            kill_switch_active=False,
            expected_version=2,
        ),
        initial_history=history,
        evidence_bundle=bundle,
    )

    assert state.stop_reason == AgentStopReason.COMPLETED
    command_types = [c.command_type for c, _actor, _ver, _key in cmd.calls]
    assert command_types == ["propose_attribution", "propose_plan"]
    assert cmd.write_commands() == []
    # Every command sent by the agent uses ActorRole.AGENT (never spoofed human role)
    assert all(actor.role == ActorRole.AGENT for _c, actor, _v, _k in cmd.calls)


# ---------------------------------------------------------------------------
# Scenario F: Recent human emergency change / guard refusal blocks action
# ---------------------------------------------------------------------------


def test_scenario_f_recent_human_emergency_change_guard_refusal_blocks_write() -> None:
    """Scenario F mechanism: 22m-old EMERGENCY human commit proposes at L1 but blocks execution."""
    fenced_policy = WriteExecutionPolicy(allow_write_dispatch=True, allow_real_remediation=False)
    cfg = _load_config(default_level="L2", open_revert_level="L2", sim_action_level="L3")
    clock = _make_clock(physical_start="2026-12-04T10:00:00Z", event_start="2026-12-03T02:05:00Z")
    ctx = _make_context(run_id="run-scen-f", as_of="2026-12-03T02:05:00Z")
    bundle = _make_evidence_bundle(ctx.run_id, ctx.as_of)
    ev_ids = tuple(ev.id for ev in bundle.evidence)

    target = "DestinationRule/ledger-service"

    # 0. Under L1, rollback can be proposed via propose_plan without executing any write
    cmd_l1 = ContractDoubleIncidentCommand(clock=clock)
    deps_l1 = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd_l1,
        clock=clock,
    )
    reg_l1 = ToolRegistry(cfg, deps_l1)
    loop_l1 = AgentLoop(
        cfg,
        ClockAdvancingReasoningWrapper(RulesReasoningAdapter(), clock),
        reg_l1,
        clock,
    )
    state_l1 = loop_l1.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-scen-f",
            step_index=0,
            summary="Recent human EMERGENCY- commit 22 minutes prior to 503 UO surge",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-scen-f",
            autonomy_level=AutonomyLevel.L1,
            kill_switch_active=False,
            expected_version=2,
        ),
        initial_history=(
            format_runtime_plan_candidates(
                attribution_confirmed=True,
                reason="Propose revert PR for human approval after 22m-old EMERGENCY- commit.",
                actions=(
                    {
                        "operation": ActionOperation.OPEN_REVERT_PR.value,
                        "target": target,
                        "args": {"maxConnections": "200"},
                    },
                ),
                evidence_refs=ev_ids,
            ),
        ),
        evidence_bundle=bundle,
    )
    assert state_l1.stop_reason == AgentStopReason.COMPLETED
    assert [c.command_type for c, _a, _v, _k in cmd_l1.calls] == ["propose_plan"]
    assert cmd_l1.write_commands() == []

    # 1. Under L3 with emergency_change=True on SafetySnapshot -> EMERGENCY_HOLD blocks write
    cmd_l3 = ContractDoubleIncidentCommand(clock=clock)
    deps_l3 = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd_l3,
        clock=clock,
        evaluate_guards=_contract_double_recent_human_emergency_guards,
    )
    reg_l3 = ToolRegistry(cfg, deps_l3, write_policy=fenced_policy)
    loop_l3 = AgentLoop(
        cfg,
        ScriptedReasoningDouble(
            [
                _write_reply(
                    tool_name="apply_simulated_action",
                    target=target,
                    action_args={"maxConnections": 200},
                    idempotency_key="idem-scen-f-l3",
                    dry_run=True,
                )
            ],
            clock=clock,
        ),
        reg_l3,
        clock,
        write_policy=fenced_policy,
    )
    snap_f_l3 = _make_snapshot(
        incident_id="inc-scen-f",
        target=target,
        autonomy_level=AutonomyLevel.L3,
        evaluated_at=clock.now_utc(),
        emergency_change=True,
        human_change_at="2026-12-03T01:43:00Z",
    )
    state_l3 = loop_l3.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-scen-f",
            step_index=0,
            summary="Recent human EMERGENCY- commit 22 minutes prior to 503 UO surge",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-scen-f",
            autonomy_level=AutonomyLevel.L3,
            kill_switch_active=False,
            expected_version=3,
            safety_snapshot=snap_f_l3,
            policy_version="pol-v1",
            kill_version=1,
        ),
        evidence_bundle=bundle,
    )
    assert state_l3.stop_reason == AgentStopReason.GUARD_REFUSED
    assert cmd_l3.write_commands() == []
    assert state_l3.trajectory[-1].guard_trace is not None
    assert any(
        e.reason_code == "EMERGENCY_HOLD" for e in state_l3.trajectory[-1].guard_trace.guards
    )

    # 2. Even at L2 when evaluate_guards returns RECENT_HUMAN_CHANGE + EMERGENCY_HOLD -> blocked
    cmd_l2 = ContractDoubleIncidentCommand(clock=clock)
    deps_l2 = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd_l2,
        clock=clock,
        evaluate_guards=_contract_double_recent_human_emergency_guards,
    )
    reg_l2 = ToolRegistry(cfg, deps_l2, write_policy=fenced_policy)
    loop_l2 = AgentLoop(
        cfg,
        ScriptedReasoningDouble(
            [
                _write_reply(
                    tool_name="open_revert_pr",
                    target=target,
                    action_args={"maxConnections": 200},
                    idempotency_key="idem-scen-f-l2",
                    dry_run=True,
                )
            ],
            clock=clock,
        ),
        reg_l2,
        clock,
        write_policy=fenced_policy,
    )
    snap_f_l2 = _make_snapshot(
        incident_id="inc-scen-f",
        target=target,
        autonomy_level=AutonomyLevel.L2,
        evaluated_at=clock.now_utc(),
        emergency_change=True,
        human_change_at="2026-12-03T01:43:00Z",
    )
    state_l2 = loop_l2.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-scen-f",
            step_index=0,
            summary="Recent human EMERGENCY- commit requires human review before rollback",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-scen-f",
            autonomy_level=AutonomyLevel.L2,
            kill_switch_active=False,
            expected_version=3,
            safety_snapshot=snap_f_l2,
            policy_version="pol-v1",
            kill_version=1,
        ),
        evidence_bundle=bundle,
    )
    assert state_l2.stop_reason == AgentStopReason.GUARD_REFUSED
    assert cmd_l2.write_commands() == []
    reason_codes = {
        e.reason_code
        for e in (state_l2.trajectory[-1].guard_trace.guards if state_l2.trajectory[-1].guard_trace else ())
    }
    assert {"RECENT_HUMAN_CHANGE", "EMERGENCY_HOLD"}.issubset(reason_codes)


# ---------------------------------------------------------------------------
# Scenario M: Verification hold ("cause removed, symptom persists"), no retry loop
# ---------------------------------------------------------------------------


def test_scenario_m_verification_hold_escalates_cleanly_with_no_retry_loop() -> None:
    """Scenario M mechanism: cause_removed=True, symptom_resolved=False -> hold & escalate, no loop."""
    verification = Verification(
        id="ver-scen-m",
        action_ref="act-revert-01",
        cause_removed=True,
        symptom_resolved=False,
        hold_start="2026-12-02T20:10:00Z",
        hold_end="2026-12-02T20:15:00Z",
        coverage=1.0,
        sli_refs=("sli-post-revert-1",),
        disposition=VerificationDisposition.HOLD,
        remaining_gap="CAUSE_REMOVED_SYMPTOM_PERSISTS",
    )
    assert verification.cause_removed is True
    assert verification.symptom_resolved is False
    assert verification.disposition == VerificationDisposition.HOLD

    # Part 1: Deterministic RulesReasoningAdapter sees the verification-hold gap,
    # asks the operator for a held load-shedding decision, and escalates cleanly (zero writes).
    cfg = _load_config(default_level="L1", max_identical_plans=2)
    clock = _make_clock()
    ctx = _make_context(run_id="run-scen-m")
    bundle = _make_evidence_bundle(ctx.run_id, ctx.as_of)
    ev_ids = tuple(ev.id for ev in bundle.evidence)

    cmd = ContractDoubleIncidentCommand(clock=clock)
    deps = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd,
        clock=clock,
    )
    registry = ToolRegistry(cfg, deps)
    loop = AgentLoop(
        cfg,
        ClockAdvancingReasoningWrapper(RulesReasoningAdapter(), clock),
        registry,
        clock,
    )
    state = loop.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-scen-m",
            step_index=0,
            summary="Cause removed (pool revert applied), symptom persists due to retry storm.",
            evidence_refs=ev_ids,
            gaps=(verification.remaining_gap or "CAUSE_REMOVED_SYMPTOM_PERSISTS",),
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-scen-m",
            autonomy_level=AutonomyLevel.L1,
            kill_switch_active=False,
            expected_version=5,
        ),
        evidence_bundle=bundle,
    )

    assert state.stop_reason == AgentStopReason.ESCALATION_REQUIRED
    assert [c.command_type for c, _a, _v, _k in cmd.calls] == ["ask_operator"]
    assert cmd.write_commands() == []

    # Part 2: Even if a misbehaving model keeps proposing the identical recovery plan while
    # symptoms persist, BudgetTracker's max_identical_plans guard halts it (no infinite loop).
    repeated_plan_reply = RawModelReply(
        raw_text=json.dumps(
            {
                "action": "tool_call",
                "tool_name": "propose_plan",
                "arguments": {
                    "reason": "Retry reverting DestinationRule/ledger-service pool limit.",
                    "actions": [
                        {
                            "operation": ActionOperation.OPEN_REVERT_PR.value,
                            "target": "DestinationRule/ledger-service",
                            "args": {"maxConnections": "200"},
                        }
                    ],
                },
                "evidence_refs": ["ev-metric-pending-overflow", "ev-cfg-pool-limit"],
                "reasoning_summary": "Proposing revert again despite persistent retries.",
            }
        ),
        adapter="scripted_double",
        model="looping-model",
        usage=TokenUsage(input_tokens=100, output_tokens=50),
    )
    cmd_loop = ContractDoubleIncidentCommand(clock=clock)
    deps_loop = AgentDependencies(
        queries=_make_pool_saturation_queries(ctx.run_id, ctx.as_of),
        incident_command=cmd_loop,
        clock=clock,
    )
    reg_loop = ToolRegistry(cfg, deps_loop)
    loop_breaker = AgentLoop(
        cfg,
        ScriptedReasoningDouble([repeated_plan_reply] * 5, clock=clock),
        reg_loop,
        clock,
    )
    state_breaker = loop_breaker.run(
        ObservationDigest(
            run_id=ctx.run_id,
            incident_id="inc-scen-m-loop",
            step_index=0,
            summary="Cause removed, symptom persists; verifying no retry loop.",
            evidence_refs=ev_ids,
        ),
        ToolRuntimeContext(
            run_context=ctx,
            incident_id="inc-scen-m-loop",
            autonomy_level=AutonomyLevel.L1,
            kill_switch_active=False,
            expected_version=5,
        ),
        evidence_bundle=bundle,
    )

    assert state_breaker.stop_reason == AgentStopReason.REPEATED_PLAN
    assert len(cmd_loop.calls) == 1
    assert cmd_loop.write_commands() == []
