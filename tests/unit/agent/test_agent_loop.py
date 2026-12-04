"""Unit & regression tests for Step A4 — Bounded agent loop and trajectory."""

import json
import pathlib
from typing import Any
import yaml

from backend.adapters.reasoning import (
    RulesReasoningAdapter,
    format_runtime_attribution,
    format_runtime_plan_candidates,
)
from backend.contracts import (
    Actor,
    ActorRole,
    AgentBudget,
    AutonomyLevel,
    CommandRequest,
    Gap,
    GuardOutcome,
    InMemoryChangeEvent,
    InMemoryIncidentCommand,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    ObservationDigest,
    Outcome,
    Queries,
    RawModelReply,
    Result,
    RunContext,
    Scope,
    SimulationClock,
    TokenUsage,
)
from backend.intelligence.agent import (
    AgentLoop,
    AgentStopReason,
    AgentDependencies,
    MAX_RAW_REPLY_BYTES,
    REDACTED,
    ToolRegistry,
    ToolRuntimeContext,
    load_agent_config,
)

ROOT = pathlib.Path(__file__).resolve().parents[3]


class SpyCommand:
    """Counts all IncidentCommand.handle invocations."""

    def __init__(self) -> None:
        self._inner = InMemoryIncidentCommand()
        self.calls: list[tuple[CommandRequest, Actor, int | None, str]] = []

    def handle(
        self,
        command: CommandRequest,
        actor: Actor,
        expected_version: int | None,
        idempotency_key: str,
    ) -> Outcome:
        self.calls.append((command, actor, expected_version, idempotency_key))
        return self._inner.handle(command, actor, expected_version, idempotency_key)

    def incident(self, incident_id: str) -> Any:
        return self._inner.incident(incident_id)


class ScriptedReasoning:
    """Deterministic scripted Reasoning port double for adversarial & budget tests."""

    def __init__(
        self,
        replies: list[RawModelReply | Exception],
        *,
        on_step: Any = None,
    ) -> None:
        self._replies = list(replies)
        self._on_step = on_step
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
        if self._on_step is not None:
            self._on_step(idx)
        item = self._replies[min(idx, len(self._replies) - 1)]
        if isinstance(item, Exception):
            raise item
        return item


def _cfg(**budget_overrides: Any) -> Any:
    raw = yaml.safe_load(
        (ROOT / "starter" / "config" / "agent.example.yaml").read_text(encoding="utf-8")
    )
    raw["budgets"].update(budget_overrides)
    return load_agent_config(raw)


def _ctx() -> RunContext:
    return RunContext(
        run_id="run-1",
        scope=Scope(environment="prod", service="ledger-service"),
        as_of="2026-12-02T20:05:00Z",
        config_version="v1",
        adapter_profile="fixture",
        correlation_id="corr-1",
    )


def _obs(
    *,
    evidence_refs: tuple[str, ...] = ("ev-met-1", "ev-log-1", "ev-chg-1"),
    gaps: tuple[str, ...] = (),
) -> ObservationDigest:
    return ObservationDigest(
        run_id="run-1",
        incident_id="inc-1",
        step_index=0,
        summary="Elevated 503 UO rate on ledger-service",
        evidence_refs=evidence_refs,
        gaps=gaps,
    )


def _harness(
    reasoning: Any,
    *,
    cfg: Any = None,
    clock: SimulationClock | None = None,
    metrics: InMemoryMetricsQuery | None = None,
) -> tuple[AgentLoop, SpyCommand, SimulationClock]:
    config = cfg or _cfg()
    sim_clock = clock or SimulationClock(
        physical_start="2026-12-04T06:00:00Z",
        event_start="2026-12-02T20:00:00Z",
    )
    spy = SpyCommand()
    queries = Queries(
        metrics=metrics or InMemoryMetricsQuery(),
        logs=InMemoryLogQuery(),
        traces=InMemoryTraceQuery(),
        changes=InMemoryChangeEvent(),
    )
    deps = AgentDependencies(queries=queries, incident_command=spy, clock=sim_clock)
    registry = ToolRegistry(config, deps)
    return AgentLoop(config, reasoning, registry, sim_clock), spy, sim_clock


def test_loop_with_rules_adapter_l0_read_only_completes_cleanly() -> None:
    loop, spy, _ = _harness(RulesReasoningAdapter())
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L0,
        kill_switch_active=False,
    )

    state = loop.run(_obs(), runtime)
    assert state.stop_reason == AgentStopReason.COMPLETED
    assert len(spy.calls) == 0
    assert state.usage.tool_calls == 3
    assert [s.tool_name for s in state.trajectory[:3]] == [
        "query_metrics",
        "query_logs",
        "list_changes",
    ]
    assert state.trajectory[-1].stop_reason == "completed"


def test_loop_with_rules_adapter_l1_grounded_attribution_and_plan() -> None:
    loop, spy, _ = _harness(RulesReasoningAdapter())
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L1,
        kill_switch_active=False,
        expected_version=2,
    )
    initial_history = (
        format_runtime_attribution(
            decision="confirmed",
            entity="DestinationRule/ledger-service",
            mechanism="http1_pending_overflow",
            reason="Commit tightened connection pool limits.",
            evidence_refs=("ev-met-1", "ev-chg-1"),
        ),
        format_runtime_plan_candidates(
            attribution_confirmed=True,
            reason="Propose human-reviewed revert PR.",
            actions=({"operation": "open_revert_pr", "target": "DestinationRule/ledger-service"},),
            evidence_refs=("ev-chg-1",),
        ),
    )

    state = loop.run(_obs(), runtime, initial_history=initial_history)
    assert state.stop_reason == AgentStopReason.COMPLETED
    assert [c[0].command_type for c in spy.calls] == ["propose_attribution", "propose_plan"]
    assert all(c[1].role == ActorRole.AGENT for c in spy.calls)


def test_mid_run_kill_switch_activation_and_refresher_failure_fail_closed() -> None:
    # Step 0 reads metrics; before step 1's proposal, kill switch activates via refresher
    replies = [
        RawModelReply(
            raw_text=json.dumps(
                {
                    "action": "tool_call",
                    "tool_name": "query_metrics",
                    "arguments": {"metric_name": "http_requests_total"},
                    "evidence_refs": ["ev-met-1"],
                    "reasoning_summary": "Check metrics",
                }
            ),
            adapter="test",
            model="test",
        ),
        RawModelReply(
            raw_text=json.dumps(
                {
                    "action": "tool_call",
                    "tool_name": "propose_attribution",
                    "arguments": {
                        "entity": "DestinationRule/ledger-service",
                        "mechanism": "http1_pending_overflow",
                        "reason": "Evidence linked",
                    },
                    "evidence_refs": ["ev-met-1"],
                    "reasoning_summary": "Propose attribution",
                }
            ),
            adapter="test",
            model="test",
        ),
    ]
    loop, spy, _ = _harness(ScriptedReasoning(replies))
    runtime_active = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L1,
        kill_switch_active=False,
    )
    runtime_killed = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L1,
        kill_switch_active=True,
    )
    refresh_calls = 0

    def refresher() -> ToolRuntimeContext:
        nonlocal refresh_calls
        refresh_calls += 1
        return runtime_active if refresh_calls == 1 else runtime_killed

    state = loop.run(_obs(), runtime_active, runtime_refresher=refresher)
    assert state.stop_reason == AgentStopReason.KILL_SWITCH_ACTIVE
    assert state.kill_switch_active is True
    assert state.effective_autonomy() == AutonomyLevel.L0
    assert len(spy.calls) == 0
    assert state.trajectory[-1].guard_trace is not None
    assert state.trajectory[-1].guard_trace.effective_decision == GuardOutcome.REFUSE

    # Unavailable refresher fails closed before dispatching anything
    loop2, spy2, _ = _harness(ScriptedReasoning(replies))

    def broken_refresher() -> ToolRuntimeContext:
        raise RuntimeError("control store down")

    state2 = loop2.run(_obs(), runtime_active, runtime_refresher=broken_refresher)
    assert state2.stop_reason == AgentStopReason.KILL_SWITCH_ACTIVE
    assert len(spy2.calls) == 0


def test_post_reasoning_token_and_wall_clock_budget_exhaustion_blocks_tool_dispatch() -> None:
    tool_reply = RawModelReply(
        raw_text=json.dumps(
            {
                "action": "tool_call",
                "tool_name": "propose_attribution",
                "arguments": {
                    "entity": "DestinationRule/ledger-service",
                    "mechanism": "http1_pending_overflow",
                    "reason": "Test",
                },
                "evidence_refs": ["ev-met-1"],
                "reasoning_summary": "Over budget",
            }
        ),
        adapter="llm",
        model="test",
        usage=TokenUsage(input_tokens=60, output_tokens=50),
    )
    # Token budget = 100; reply uses 110 -> must halt AFTER reasoning and BEFORE tool dispatch
    loop, spy, _ = _harness(ScriptedReasoning([tool_reply]), cfg=_cfg(max_tokens=100))
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L1,
        kill_switch_active=False,
    )
    state = loop.run(_obs(), runtime)
    assert state.stop_reason == AgentStopReason.BUDGET_EXHAUSTED
    assert len(spy.calls) == 0
    assert state.trajectory[-1].stop_reason == "budget_exhausted"

    # Physical wall-clock timeout occurring during reasoning blocks tool dispatch;
    # advancing simulated event time does NOT trigger timeout.
    clock = SimulationClock(
        physical_start="2026-12-04T06:00:00Z",
        event_start="2026-12-02T20:00:00Z",
    )
    clock.advance_event(7200)  # +2h event time must NOT cause physical timeout

    def slow_step(_idx: int) -> None:
        clock.advance_physical(35.0)  # exceeds max_wall_clock_seconds=30

    loop_t, spy_t, _ = _harness(
        ScriptedReasoning([tool_reply], on_step=slow_step),
        cfg=_cfg(max_wall_clock_seconds=30),
        clock=clock,
    )
    state_t = loop_t.run(_obs(), runtime)
    assert state_t.stop_reason == AgentStopReason.TIMEOUT
    assert len(spy_t.calls) == 0
    assert state_t.trajectory[-1].stop_reason == "timeout"


def test_malformed_oversized_duplicate_key_nan_and_exception_fail_closed() -> None:
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L1,
        kill_switch_active=False,
    )
    bad_payloads = [
        "{not valid json",
        '{"action":"stop","action":"tool_call"}',  # duplicate JSON key
        '{"action":"tool_call","tool_name":"query_metrics","arguments":{"x":NaN},"evidence_refs":[]}',
        "{" + (" " * (MAX_RAW_REPLY_BYTES + 16)) + "}",  # oversized
    ]
    for raw_text in bad_payloads:
        loop, spy, _ = _harness(
            ScriptedReasoning([RawModelReply(raw_text=raw_text, adapter="llm", model="m")])
        )
        state = loop.run(_obs(), runtime)
        assert state.stop_reason == AgentStopReason.MALFORMED_MODEL_OUTPUT
        assert len(spy.calls) == 0
        assert len(state.trajectory) == 1
        assert state.trajectory[0].stop_reason == "malformed_model_output"

    # Adapter exception
    loop_exc, spy_exc, _ = _harness(
        ScriptedReasoning([RuntimeError("Authorization: Bearer sk-secret123456789012345")])
    )
    state_exc = loop_exc.run(_obs(), runtime)
    assert state_exc.stop_reason == AgentStopReason.ESCALATION_REQUIRED
    assert len(spy_exc.calls) == 0
    assert "sk-secret123456789012345" not in (state_exc.trajectory[0].error or "")
    assert REDACTED in (state_exc.trajectory[0].error or "")


def test_write_remediation_disabled_in_a4_and_invented_evidence_blocked() -> None:
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L3,
        kill_switch_active=False,
    )
    # Write tool blocked unconditionally in A4
    write_reply = RawModelReply(
        raw_text=json.dumps(
            {
                "action": "tool_call",
                "tool_name": "open_revert_pr",
                "arguments": {
                    "target": "DestinationRule/ledger-service",
                    "args": {},
                    "dry_run": False,
                    "idempotency_key": "k-1",
                },
                "evidence_refs": ["ev-chg-1"],
                "reasoning_summary": "Attempt revert",
            }
        ),
        adapter="llm",
        model="m",
    )
    loop_w, spy_w, _ = _harness(ScriptedReasoning([write_reply]))
    state_w = loop_w.run(_obs(), runtime)
    assert state_w.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_w.calls) == 0
    assert state_w.trajectory[0].guard_trace is not None

    # Invented evidence_id blocked before dispatch
    inv_reply = RawModelReply(
        raw_text=json.dumps(
            {
                "action": "tool_call",
                "tool_name": "query_metrics",
                "arguments": {"metric_name": "http_requests_total"},
                "evidence_refs": ["ev-INVENTED-404"],
                "reasoning_summary": "Fake ref",
            }
        ),
        adapter="llm",
        model="m",
    )
    loop_i, spy_i, _ = _harness(ScriptedReasoning([inv_reply]))
    state_i = loop_i.run(_obs(), runtime)
    assert state_i.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_i.calls) == 0
    assert state_i.trajectory[0].guard_trace is not None


def test_repeated_identical_plan_and_secret_redaction_in_trajectory() -> None:
    plan_reply = RawModelReply(
        raw_text=json.dumps(
            {
                "action": "tool_call",
                "tool_name": "propose_plan",
                "arguments": {
                    "actions": [{"operation": "open_revert_pr", "target": "DestinationRule/ledger-service"}],
                    "reason": "Revert using api_key=supersecret999 and Bearer tok_abc1234567890",
                },
                "evidence_refs": ["ev-chg-1"],
                "reasoning_summary": "Proposing plan with password=mysecretpass",
            }
        ),
        adapter="llm",
        model="m",
    )
    loop, spy, _ = _harness(
        ScriptedReasoning([plan_reply, plan_reply]),
        cfg=_cfg(max_identical_plans=2),
    )
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L1,
        kill_switch_active=False,
    )

    state = loop.run(_obs(), runtime)
    assert state.stop_reason == AgentStopReason.REPEATED_PLAN
    assert len(spy.calls) == 1  # first succeeded, second halted before dispatch
    step0 = state.trajectory[0]
    assert "supersecret999" not in json.dumps(step0.arguments)
    assert "tok_abc1234567890" not in json.dumps(step0.arguments)
    assert "mysecretpass" not in step0.reasoning_summary
    assert REDACTED in step0.reasoning_summary


def test_query_gap_updates_observation_gaps_and_escalates_cleanly() -> None:
    gap = Gap(code="PROMETHEUS_DOWN", source="prometheus", retryable=True, detail="503")
    loop, spy, _ = _harness(
        RulesReasoningAdapter(),
        metrics=InMemoryMetricsQuery(series_result=Result.from_gap(gap)),
    )
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L1,
        kill_switch_active=False,
    )
    state = loop.run(_obs(), runtime)
    assert state.stop_reason == AgentStopReason.ESCALATION_REQUIRED
    assert state.trajectory[0].tool_name == "query_metrics"
    assert "PROMETHEUS_DOWN" in (state.trajectory[0].error or "")
    # RulesReasoningAdapter asks operator then escalates; never proposes attribution/plan
    assert [c[0].command_type for c in spy.calls] == ["ask_operator"]
