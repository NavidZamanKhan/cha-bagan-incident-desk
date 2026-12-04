"""Unit tests for Step A2 — Typed tool registry, deep validation, and L0-L3 gates."""

import pathlib
from typing import Any
import pytest
import yaml

from backend.contracts import (
    Actor,
    ActorRole,
    ApprovalDecisionKind,
    AutonomyLevel,
    CommandRequest,
    Gap,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    HumanDecision,
    InMemoryChangeEvent,
    InMemoryIncidentCommand,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    Outcome,
    Queries,
    ReceiptStatus,
    Result,
    RunContext,
    SafetySnapshot,
    Scope,
    SeriesSet,
    SimulationClock,
    ToolProposal,
)
from backend.intelligence.agent import (
    AgentDependencies,
    AgentDependencyError,
    ApprovalCheckpoint,
    ToolCategory,
    ToolRegistry,
    ToolRuntimeContext,
    WriteExecutionPolicy,
    compute_write_action_digest,
    load_agent_config,
)

ROOT = pathlib.Path(__file__).resolve().parents[3]


class SpyIncidentCommand:
    """Spy wrapper around InMemoryIncidentCommand to verify refused tools never invoke it."""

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
                detail="Backend enforced refusal.",
            )
        return self._inner.handle(command, actor, expected_version, idempotency_key)

    def incident(self, incident_id: str) -> Any:
        return self._inner.incident(incident_id)


def _starter_config() -> Any:
    raw = yaml.safe_load(
        (ROOT / "starter" / "config" / "agent.example.yaml").read_text(encoding="utf-8")
    )
    return load_agent_config(raw)


def _run_context() -> RunContext:
    return RunContext(
        run_id="run-1",
        scope=Scope(environment="prod", service="ledger-service"),
        as_of="2026-12-02T20:05:00Z",
        config_version="v1",
        adapter_profile="fixture",
        correlation_id="corr-1",
    )


def _deps(
    cmd: SpyIncidentCommand | None = None,
    *,
    metrics: InMemoryMetricsQuery | None = None,
    evaluate_guards: Any = None,
) -> tuple[AgentDependencies, SpyIncidentCommand]:
    spy = cmd or SpyIncidentCommand()
    queries = Queries(
        metrics=metrics or InMemoryMetricsQuery(),
        logs=InMemoryLogQuery(),
        traces=InMemoryTraceQuery(),
        changes=InMemoryChangeEvent(),
    )
    deps = AgentDependencies(
        queries=queries,
        incident_command=spy,
        clock=SimulationClock(
            physical_start="2026-12-04T06:00:00Z",
            event_start="2026-12-02T20:05:00Z",
        ),
        evaluate_guards=evaluate_guards,
    )
    return deps, spy


def _proposal(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    run_id: str = "run-1",
    incident_id: str = "inc-1",
    dry_run: bool = False,
    idempotency_key: str | None = None,
) -> ToolProposal:
    return ToolProposal(
        tool_name=tool_name,
        arguments=arguments,
        run_id=run_id,
        incident_id=incident_id,
        proposal_id="prop-1",
        evidence_refs=("ev-1",),
        dry_run=dry_run,
        idempotency_key=idempotency_key,
    )


def test_agent_dependencies_rejects_privileged_actor_role() -> None:
    queries = Queries(
        metrics=InMemoryMetricsQuery(),
        logs=InMemoryLogQuery(),
        traces=InMemoryTraceQuery(),
        changes=InMemoryChangeEvent(),
    )
    with pytest.raises(AgentDependencyError, match="ActorRole.AGENT"):
        AgentDependencies(
            queries=queries,
            incident_command=SpyIncidentCommand(),
            clock=SimulationClock(),
            agent_actor=Actor(subject="sre-lead", role=ActorRole.SRE_LEAD),
        )


def test_unlisted_tool_and_cross_run_proposal_refused_without_calling_handlers() -> None:
    cfg = _starter_config()
    deps, spy = _deps()
    registry = ToolRegistry(cfg, deps)
    runtime = ToolRuntimeContext(
        run_context=_run_context(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L3,
        kill_switch_active=False,
    )

    res_unlisted = registry.execute(_proposal("kubectl_delete", {"target": "pod/a"}), runtime)
    assert not res_unlisted.ok and res_unlisted.error_code == "TOOL_NOT_ALLOWED"

    res_run = registry.execute(
        _proposal("query_metrics", {"metric_name": "err"}, run_id="run-OTHER"), runtime
    )
    assert not res_run.ok and res_run.error_code == "RUN_CONTEXT_MISMATCH"

    res_inc = registry.execute(
        _proposal("query_metrics", {"metric_name": "err"}, incident_id="inc-OTHER"), runtime
    )
    assert not res_inc.ok and res_inc.error_code == "INCIDENT_MISMATCH"
    assert len(spy.calls) == 0


def test_nested_argument_validation_and_reserved_key_spoofing_refused() -> None:
    cfg = _starter_config()
    deps, spy = _deps()
    registry = ToolRegistry(cfg, deps)
    runtime = ToolRuntimeContext(
        run_context=_run_context(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L2,
        kill_switch_active=False,
    )

    # Nested reserved trust key ("actor" inside args)
    res_spoof = registry.execute(
        _proposal(
            "apply_simulated_action",
            {
                "target": "DestinationRule/ledger-service",
                "args": {"nested": {"actor": "sre-lead"}},
                "dry_run": False,
                "idempotency_key": "k-1",
            },
        ),
        runtime,
    )
    assert not res_spoof.ok and res_spoof.error_code == "INVALID_TOOL_ARGUMENTS"

    # Excessive nesting (> 4)
    deep: dict[str, Any] = {"a": {"b": {"c": {"d": {"e": 1}}}}}
    res_depth = registry.execute(
        _proposal(
            "apply_simulated_action",
            {
                "target": "DestinationRule/ledger-service",
                "args": deep,
                "dry_run": False,
                "idempotency_key": "k-2",
            },
        ),
        runtime,
    )
    assert not res_depth.ok and res_depth.error_code == "INVALID_TOOL_ARGUMENTS"

    # NaN float
    res_nan = registry.execute(
        _proposal(
            "apply_simulated_action",
            {
                "target": "DestinationRule/ledger-service",
                "args": {"ratio": float("nan")},
                "dry_run": False,
                "idempotency_key": "k-3",
            },
        ),
        runtime,
    )
    assert not res_nan.ok and res_nan.error_code == "INVALID_TOOL_ARGUMENTS"

    # Invalid sources in list_changes
    res_src = registry.execute(_proposal("list_changes", {"sources": ["unknown_src"]}), runtime)
    assert not res_src.ok and res_src.error_code == "INVALID_TOOL_ARGUMENTS"

    # Missing dry_run / idempotency_key on write
    res_missing = registry.execute(
        _proposal("open_revert_pr", {"target": "dr/ledger", "args": {}}), runtime
    )
    assert not res_missing.ok and res_missing.error_code == "INVALID_TOOL_ARGUMENTS"
    assert len(spy.calls) == 0


def test_read_tools_dispatch_and_propagate_gaps_explicitly() -> None:
    cfg = _starter_config()
    gap = Gap(code="SOURCE_UNAVAILABLE", source="prometheus", retryable=True, detail="down")
    deps, _ = _deps(metrics=InMemoryMetricsQuery(series_result=Result.from_gap(gap)))
    registry = ToolRegistry(cfg, deps)
    runtime = ToolRuntimeContext(
        run_context=_run_context(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L0,
        kill_switch_active=True,
    )

    res_gap = registry.execute(_proposal("query_metrics", {"metric_name": "http_5xx"}), runtime)
    assert not res_gap.ok
    assert res_gap.gap == gap
    assert res_gap.error_code == "SOURCE_UNAVAILABLE"

    assert registry.execute(_proposal("query_logs", {"query": "503 UO"}), runtime).ok
    assert registry.execute(_proposal("get_trace", {"trace_id": "tr-1"}), runtime).ok
    assert registry.execute(_proposal("list_changes", {"sources": ["git", "gitops"]}), runtime).ok
    assert registry.execute(_proposal("get_revision", {"revision_ref": "a41f9c2"}), runtime).ok


def test_l0_permits_read_only_and_blocks_propose_and_dry_run_write() -> None:
    cfg = _starter_config()
    deps, spy = _deps()
    registry = ToolRegistry(cfg, deps)

    for runtime in (
        ToolRuntimeContext(
            run_context=_run_context(),
            incident_id="inc-1",
            autonomy_level=AutonomyLevel.L0,
            kill_switch_active=False,
        ),
        ToolRuntimeContext(
            run_context=_run_context(),
            incident_id="inc-1",
            autonomy_level=AutonomyLevel.L3,
            kill_switch_active=True,
        ),
    ):
        assert registry.execute(_proposal("get_trace", {"trace_id": "t-1"}), runtime).ok

        res_prop = registry.execute(
            _proposal("ask_operator", {"question": "Need 1h?", "reason": "gap"}), runtime
        )
        assert not res_prop.ok
        assert res_prop.category == ToolCategory.PROPOSE

        res_dry_write = registry.execute(
            _proposal(
                "apply_simulated_action",
                {
                    "target": "DestinationRule/ledger-service",
                    "args": {"maxConnections": 200},
                    "dry_run": True,
                    "idempotency_key": "dry-1",
                },
                dry_run=True,
                idempotency_key="dry-1",
            ),
            runtime,
        )
        assert not res_dry_write.ok
        assert res_dry_write.error_code in ("AUTONOMY_RESTRICTED", "KILL_SWITCH_ACTIVE")

    assert len(spy.calls) == 0


def test_l1_permits_proposals_and_blocks_all_writes_including_dry_run() -> None:
    cfg = _starter_config()
    deps, spy = _deps()
    registry = ToolRegistry(cfg, deps)
    runtime = ToolRuntimeContext(
        run_context=_run_context(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L1,
        kill_switch_active=False,
        expected_version=2,
    )

    res_prop = registry.execute(
        _proposal(
            "propose_attribution",
            {
                "entity": "DestinationRule/ledger-service",
                "mechanism": "http1_pending_overflow",
                "reason": "Same commit a41f9c2",
            },
        ),
        runtime,
    )
    assert res_prop.ok
    assert len(spy.calls) == 1
    assert spy.calls[0][1].role == ActorRole.AGENT

    res_dry = registry.execute(
        _proposal(
            "apply_simulated_action",
            {
                "target": "DestinationRule/ledger-service",
                "args": {},
                "dry_run": True,
                "idempotency_key": "k-l1",
            },
            dry_run=True,
            idempotency_key="k-l1",
        ),
        runtime,
    )
    assert not res_dry.ok and res_dry.error_code == "AUTONOMY_RESTRICTED"
    assert len(spy.calls) == 1


def test_l2_routes_write_to_backend_and_surfaces_approval_refusal() -> None:
    raw = yaml.safe_load(
        (ROOT / "starter" / "config" / "agent.example.yaml").read_text(encoding="utf-8")
    )
    raw["autonomy"]["per_action"]["open_revert_pr"] = "L2"
    cfg = load_agent_config(raw)

    write_policy = WriteExecutionPolicy(allow_write_dispatch=True)
    action_args = {"revision": "a41f9c2"}
    digest = compute_write_action_digest(
        "open_revert_pr", "DestinationRule/ledger-service", action_args
    )
    snapshot = SafetySnapshot(
        incident_id="inc-1",
        incident_version=4,
        target="DestinationRule/ledger-service",
        target_revision="a41f9c2",
        controller_state="healthy",
        actor=Actor(subject="agent-local", role=ActorRole.AGENT),
        autonomy_level=AutonomyLevel.L2,
        kill_switch_enabled=False,
        kill_version=1,
        policy_version="policy-v1",
        evaluated_at="2026-12-04T05:59:45Z",
    )
    checkpoint = ApprovalCheckpoint(
        plan_version=1,
        action_digest=digest,
        operation="open_revert_pr",
        target="DestinationRule/ledger-service",
        policy_version="policy-v1",
        kill_version=1,
        trusted_backend_source="backend:authorization",
        decision=HumanDecision(
            person="sre-alice",
            role=ActorRole.SRE_ON_CALL.value,
            at="2026-12-04T05:58:00Z",
            rationale="Approved revert PR",
            plan_version=1,
            action_digest=digest,
            decision=ApprovalDecisionKind.APPROVE,
            expires_at="2026-12-04T06:08:00Z",
        ),
    )

    def pass_guard(action: Any, snap: Any, pol: Any) -> GuardTrace:
        return GuardTrace(
            guards=(
                GuardEntry(
                    guard_id="human_recency",
                    outcome=GuardOutcome.PASS,
                    reason_code="OK",
                    message="Passed",
                ),
            ),
            effective_decision=GuardOutcome.PASS,
        )

    runtime = ToolRuntimeContext(
        run_context=_run_context(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L2,
        kill_switch_active=False,
        expected_version=4,
        safety_snapshot=snapshot,
        policy_version="policy-v1",
        kill_version=1,
        approval_checkpoint=checkpoint,
    )

    # Backend remains final authorization authority even after agent-side L2 prechecks pass
    spy_refuse = SpyIncidentCommand(refuse_with="APPROVAL_REQUIRED")
    deps_refuse, _ = _deps(spy_refuse, evaluate_guards=pass_guard)
    registry_refuse = ToolRegistry(cfg, deps_refuse, write_policy=write_policy)
    res_refused = registry_refuse.execute(
        _proposal(
            "open_revert_pr",
            {
                "target": "DestinationRule/ledger-service",
                "args": action_args,
                "dry_run": False,
                "idempotency_key": "rev-1",
            },
        ),
        runtime,
    )
    assert not res_refused.ok
    assert res_refused.error_code == "APPROVAL_REQUIRED"
    assert len(spy_refuse.calls) == 1
    assert spy_refuse.calls[0][1].role == ActorRole.AGENT

    deps_ok, spy_ok = _deps(SpyIncidentCommand(), evaluate_guards=pass_guard)
    res_ok = ToolRegistry(cfg, deps_ok, write_policy=write_policy).execute(
        _proposal(
            "open_revert_pr",
            {
                "target": "DestinationRule/ledger-service",
                "args": action_args,
                "dry_run": False,
                "idempotency_key": "rev-1",
            },
        ),
        runtime,
    )
    assert res_ok.ok
    assert len(spy_ok.calls) == 1


def test_l3_permits_only_reversible_idempotent_actions_passing_guards() -> None:
    raw = yaml.safe_load(
        (ROOT / "starter" / "config" / "agent.example.yaml").read_text(encoding="utf-8")
    )
    raw["autonomy"]["per_action"]["open_revert_pr"] = "L3"
    raw["autonomy"]["per_action"]["apply_simulated_action"] = "L3"
    cfg = load_agent_config(raw)
    write_policy = WriteExecutionPolicy(allow_write_dispatch=True)

    snapshot = SafetySnapshot(
        incident_id="inc-1",
        incident_version=3,
        target="DestinationRule/ledger-service",
        target_revision="a41f9c2",
        controller_state="healthy",
        actor=Actor(subject="agent-local", role=ActorRole.AGENT),
        autonomy_level=AutonomyLevel.L3,
        kill_switch_enabled=False,
        kill_version=1,
        policy_version="policy-v1",
        evaluated_at="2026-12-04T05:59:45Z",
    )
    runtime = ToolRuntimeContext(
        run_context=_run_context(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L3,
        kill_switch_active=False,
        expected_version=3,
        safety_snapshot=snapshot,
        policy_version="policy-v1",
        kill_version=1,
    )

    def hold_guard(action: Any, snap: Any, pol: Any) -> GuardTrace:
        return GuardTrace(
            guards=(
                GuardEntry(
                    guard_id="human_recency",
                    outcome=GuardOutcome.HOLD,
                    reason_code="RECENT_HUMAN_CHANGE",
                    message="Human edit 22m ago",
                ),
            ),
            effective_decision=GuardOutcome.HOLD,
        )

    def pass_guard(action: Any, snap: Any, pol: Any) -> GuardTrace:
        return GuardTrace(
            guards=(
                GuardEntry(
                    guard_id="human_recency",
                    outcome=GuardOutcome.PASS,
                    reason_code="OK",
                    message="Passed",
                ),
            ),
            effective_decision=GuardOutcome.PASS,
        )

    # Non-idempotent open_revert_pr is blocked at L3 without calling IncidentCommand
    deps_hold, spy_hold = _deps(evaluate_guards=hold_guard)
    reg_hold = ToolRegistry(cfg, deps_hold, write_policy=write_policy)
    res_non_idem = reg_hold.execute(
        _proposal(
            "open_revert_pr",
            {
                "target": "DestinationRule/ledger-service",
                "args": {},
                "dry_run": False,
                "idempotency_key": "k-pr",
            },
        ),
        runtime,
    )
    assert not res_non_idem.ok
    assert res_non_idem.error_code == "L3_REQUIRES_REVERSIBLE_IDEMPOTENT"
    assert len(spy_hold.calls) == 0

    # Idempotent apply_simulated_action blocked when guard holds
    res_guard_hold = reg_hold.execute(
        _proposal(
            "apply_simulated_action",
            {
                "target": "DestinationRule/ledger-service",
                "args": {"action": "refresh"},
                "dry_run": False,
                "idempotency_key": "k-sim-1",
            },
        ),
        runtime,
    )
    assert not res_guard_hold.ok and res_guard_hold.error_code == "GUARD_REFUSED"
    assert len(spy_hold.calls) == 0

    # Idempotent apply_simulated_action succeeds when guard passes
    deps_pass, spy_pass = _deps(evaluate_guards=pass_guard)
    res_pass = ToolRegistry(cfg, deps_pass, write_policy=write_policy).execute(
        _proposal(
            "apply_simulated_action",
            {
                "target": "DestinationRule/ledger-service",
                "args": {"action": "refresh"},
                "dry_run": False,
                "idempotency_key": "k-sim-2",
            },
        ),
        runtime,
    )
    assert res_pass.ok
    assert len(spy_pass.calls) == 1
    assert spy_pass.calls[0][1].role == ActorRole.AGENT
