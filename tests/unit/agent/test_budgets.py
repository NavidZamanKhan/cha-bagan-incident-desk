"""Unit & regression tests for Step A8 — Budget, timeout, and reliability controls."""

from dataclasses import replace
import json
import pathlib
from typing import Any
import yaml

from backend.adapters.reasoning import (
    HttpResponse,
    LLMReasoningAdapter,
    LlmAdapterConfig,
    RulesReasoningAdapter,
)
from backend.contracts import (
    Actor,
    ActorRole,
    AgentBudget,
    AutonomyLevel,
    CommandRequest,
    EffectReceipt,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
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
    TokenUsage,
)
from backend.intelligence.agent import (
    AgentDependencies,
    AgentLoop,
    AgentStopReason,
    BudgetTracker,
    PlatformActionWindow,
    ToolRegistry,
    ToolRuntimeContext,
    WriteExecutionPolicy,
    estimate_conservative_tokens,
    load_agent_config,
)

ROOT = pathlib.Path(__file__).resolve().parents[3]


class SpyCommand:
    """Spy IncidentCommand supporting scripted outcomes (applied, unknown, refused)."""

    def __init__(self, *, outcomes: list[Outcome] | None = None) -> None:
        self._inner = InMemoryIncidentCommand()
        self._outcomes = list(outcomes or [])
        self.calls: list[tuple[CommandRequest, Actor, int | None, str]] = []

    def handle(
        self,
        command: CommandRequest,
        actor: Actor,
        expected_version: int | None,
        idempotency_key: str,
    ) -> Outcome:
        idx = len(self.calls)
        self.calls.append((command, actor, expected_version, idempotency_key))
        if idx < len(self._outcomes):
            return self._outcomes[idx]
        return self._inner.handle(command, actor, expected_version, idempotency_key)

    def incident(self, incident_id: str) -> Any:
        return self._inner.incident(incident_id)


class ScriptedReasoning:
    """Deterministic scripted reasoning adapter recording received budgets & deadlines."""

    def __init__(self, replies: list[RawModelReply], *, on_step: Any = None) -> None:
        self._replies = list(replies)
        self._on_step = on_step
        self.calls = 0
        self.seen_budgets: list[AgentBudget] = []
        self.seen_deadlines: list[float | None] = []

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
        self.seen_budgets.append(budget)
        self.seen_deadlines.append(context.deadline_s)
        if self._on_step is not None:
            self._on_step(idx)
        return self._replies[min(idx, len(self._replies) - 1)]


def _cfg(**budget_overrides: Any) -> Any:
    raw = yaml.safe_load(
        (ROOT / "starter" / "config" / "agent.example.yaml").read_text(encoding="utf-8")
    )
    raw["autonomy"]["per_action"]["apply_simulated_action"] = "L3"
    raw["budgets"].update(budget_overrides)
    return load_agent_config(raw)


def _ctx(run_id: str = "run-a8", deadline_s: float | None = None) -> RunContext:
    return RunContext(
        run_id=run_id,
        scope=Scope(environment="prod", service="ledger-service"),
        as_of="2026-12-03T02:05:00Z",
        config_version="v1",
        adapter_profile="fixture",
        correlation_id="corr-a8",
        deadline_s=deadline_s,
    )


def _clock() -> SimulationClock:
    return SimulationClock(
        physical_start="2026-12-04T06:00:00Z",
        event_start="2026-12-03T02:05:00Z",
    )


def _obs(incident_id: str = "inc-a8", run_id: str = "run-a8") -> ObservationDigest:
    return ObservationDigest(
        run_id=run_id,
        incident_id=incident_id,
        step_index=0,
        summary="Elevated 503 UO rate on ledger-service",
        evidence_refs=("MET-A4", "CFG-014"),
    )


def _pass_guard(action: Any, snap: Any, pol: Any) -> GuardTrace:
    return GuardTrace(
        guards=(
            GuardEntry(
                guard_id="domain_safety",
                outcome=GuardOutcome.PASS,
                reason_code="OK",
                message="Guards passed.",
            ),
        ),
        effective_decision=GuardOutcome.PASS,
    )


def _snapshot(
    *,
    incident_id: str = "inc-a8",
    evaluated_at: str = "2026-12-04T05:59:50Z",
    recent_action_count_1h: int = 0,
    autonomy: AutonomyLevel = AutonomyLevel.L3,
) -> SafetySnapshot:
    return SafetySnapshot(
        incident_id=incident_id,
        incident_version=2,
        target="DestinationRule/ledger-service",
        target_revision="a41f9c2",
        controller_state="healthy",
        actor=Actor(subject="agent-local", role=ActorRole.AGENT),
        autonomy_level=autonomy,
        kill_switch_enabled=False,
        kill_version=1,
        policy_version="policy-v1",
        evaluated_at=evaluated_at,
        recent_action_count_1h=recent_action_count_1h,
    )


def _read_reply(
    *,
    adapter: str = "ollama",
    usage: TokenUsage | None = None,
) -> RawModelReply:
    return RawModelReply(
        raw_text=json.dumps(
            {
                "action": "tool_call",
                "tool_name": "query_metrics",
                "arguments": {"metric_name": "http_requests_total"},
                "evidence_refs": ["MET-A4"],
                "reasoning_summary": "Querying metrics",
            }
        ),
        adapter=adapter,
        model="qwen2.5",
        usage=usage or TokenUsage(input_tokens=10, output_tokens=10),
    )


def _write_reply(*, idem: str = "idem-1", action: str = "refresh") -> RawModelReply:
    return RawModelReply(
        raw_text=json.dumps(
            {
                "action": "tool_call",
                "tool_name": "apply_simulated_action",
                "arguments": {
                    "target": "DestinationRule/ledger-service",
                    "args": {"action": action},
                    "dry_run": False,
                    "idempotency_key": idem,
                },
                "evidence_refs": ["CFG-014"],
                "reasoning_summary": f"Apply simulated {action}",
            }
        ),
        adapter="ollama",
        model="qwen2.5",
        usage=TokenUsage(input_tokens=20, output_tokens=20),
    )


def _harness(
    reasoning: Any,
    *,
    cfg: Any = None,
    clock: SimulationClock | None = None,
    write_policy: WriteExecutionPolicy | None = None,
    platform_window: PlatformActionWindow | None = None,
    outcomes: list[Outcome] | None = None,
) -> tuple[AgentLoop, SpyCommand, SimulationClock]:
    config = cfg or _cfg()
    sim_clock = clock or _clock()
    spy = SpyCommand(outcomes=outcomes)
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
        evaluate_guards=_pass_guard,
    )
    policy = write_policy or WriteExecutionPolicy()
    registry = ToolRegistry(config, deps, write_policy=policy)
    loop = AgentLoop(
        config,
        reasoning,
        registry,
        sim_clock,
        write_policy=policy,
        platform_action_window=platform_window,
    )
    return loop, spy, sim_clock


def test_step_tool_call_token_wall_clock_and_repeated_write_limits() -> None:
    runtime_l0 = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a8",
        autonomy_level=AutonomyLevel.L0,
        kill_switch_active=False,
    )

    # 1. max_agent_steps
    loop_s, _, _ = _harness(ScriptedReasoning([_read_reply()]), cfg=_cfg(max_agent_steps=2))
    st_s = loop_s.run(_obs(), runtime_l0)
    assert st_s.stop_reason == AgentStopReason.BUDGET_EXHAUSTED
    assert st_s.usage.steps == 2
    assert st_s.trajectory[-1].guard_trace is not None
    assert st_s.trajectory[-1].guard_trace.guards[-1].reason_code == "MAX_AGENT_STEPS"

    # 2. max_tool_calls
    loop_tc, _, _ = _harness(
        ScriptedReasoning([_read_reply()]), cfg=_cfg(max_agent_steps=10, max_tool_calls=2)
    )
    st_tc = loop_tc.run(_obs(), runtime_l0)
    assert st_tc.stop_reason == AgentStopReason.BUDGET_EXHAUSTED
    assert st_tc.usage.tool_calls == 2
    assert st_tc.trajectory[-1].guard_trace is not None
    assert st_tc.trajectory[-1].guard_trace.guards[-1].reason_code == "MAX_TOOL_CALLS"

    # 3. Physical wall-clock timeout (advancing simulated event time does NOT trigger timeout)
    clock = _clock()
    clock.advance_event(10800)  # +3h event time must NOT trigger physical timeout
    loop_w, _, _ = _harness(
        ScriptedReasoning([_read_reply()], on_step=lambda _i: clock.advance_physical(11.0)),
        cfg=_cfg(max_wall_clock_seconds=10.0),
        clock=clock,
    )
    st_w = loop_w.run(_obs(), runtime_l0)
    assert st_w.stop_reason == AgentStopReason.TIMEOUT
    assert st_w.trajectory[-1].guard_trace is not None
    assert st_w.trajectory[-1].guard_trace.guards[-1].reason_code == "WALL_CLOCK_TIMEOUT"

    # 4. Repeated identical write plan caught even when idempotency_key changes
    enabled = WriteExecutionPolicy(allow_write_dispatch=True)
    runtime_l3 = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a8",
        autonomy_level=AutonomyLevel.L3,
        kill_switch_active=False,
        expected_version=2,
        safety_snapshot=_snapshot(recent_action_count_1h=0),
        policy_version="policy-v1",
        kill_version=1,
    )
    loop_rep, spy_rep, _ = _harness(
        ScriptedReasoning([_write_reply(idem="k-1"), _write_reply(idem="k-2")]),
        cfg=_cfg(max_identical_plans=2, max_actions_per_hour=5),
        write_policy=enabled,
    )
    st_rep = loop_rep.run(_obs(), runtime_l3)
    assert st_rep.stop_reason == AgentStopReason.REPEATED_PLAN
    assert len(spy_rep.calls) == 1
    assert st_rep.trajectory[-1].guard_trace is not None
    assert st_rep.trajectory[-1].guard_trace.guards[-1].reason_code == "REPEATED_PLAN"


def test_unknown_llm_token_usage_charged_conservatively_and_never_zero() -> None:
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a8",
        autonomy_level=AutonomyLevel.L0,
        kill_switch_active=False,
    )
    # Guaranteed byte-level upper bound (>= 1 token per UTF-8 byte for punctuation & multi-byte UTF-8)
    dense_text = "{}[]!@#$%^&*()—চা-বাগান-503"
    assert estimate_conservative_tokens(dense_text) >= len(dense_text.encode("utf-8"))

    # LLM adapter reports TokenUsage(None, None); tight max_tokens MUST NOT silently treat as 0
    unmetered_reply = _read_reply(
        adapter="ollama",
        usage=TokenUsage(input_tokens=None, output_tokens=None),
    )
    loop, _, _ = _harness(ScriptedReasoning([unmetered_reply]), cfg=_cfg(max_tokens=200))
    state = loop.run(_obs(), runtime)
    assert state.stop_reason == AgentStopReason.BUDGET_EXHAUSTED
    assert state.usage.tokens >= len(unmetered_reply.raw_text.encode("utf-8")) + 256
    assert state.usage.tool_calls == 0  # halted before tool dispatch
    # TrajectoryStep remains honest (None) rather than fabricating metered counts
    assert state.trajectory[0].input_tokens is None
    assert state.trajectory[0].output_tokens is None
    assert state.trajectory[0].guard_trace is not None
    assert state.trajectory[0].guard_trace.guards[-1].reason_code == "MAX_TOKENS"

    # Negative token counts fail closed
    bad_tok_reply = _read_reply(adapter="ollama", usage=TokenUsage(input_tokens=-5, output_tokens=10))
    loop_bad, _, _ = _harness(ScriptedReasoning([bad_tok_reply]))
    state_bad = loop_bad.run(_obs(), runtime)
    assert state_bad.stop_reason == AgentStopReason.BUDGET_EXHAUSTED
    assert state_bad.trajectory[0].guard_trace is not None
    assert state_bad.trajectory[0].guard_trace.guards[-1].reason_code == "INVALID_TOKEN_USAGE"

    # Offline deterministic RulesReasoningAdapter (adapter="rules") still completes with 0 LLM tokens
    loop_rules, _, _ = _harness(RulesReasoningAdapter(), cfg=_cfg(max_tokens=10))
    state_rules = loop_rules.run(_obs(), runtime)
    assert state_rules.stop_reason == AgentStopReason.COMPLETED
    assert state_rules.usage.tokens == 0


def test_hourly_action_quota_authoritative_snapshot_fail_closed_and_local_window() -> None:
    enabled = WriteExecutionPolicy(allow_write_dispatch=True)
    base_runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a8",
        autonomy_level=AutonomyLevel.L3,
        kill_switch_active=False,
        expected_version=2,
        safety_snapshot=_snapshot(recent_action_count_1h=0),
        policy_version="policy-v1",
        kill_version=1,
    )

    # 1. Missing SafetySnapshot fails closed for writes
    loop_none, spy_none, _ = _harness(ScriptedReasoning([_write_reply()]), write_policy=enabled)
    st_none = loop_none.run(_obs(), replace(base_runtime, safety_snapshot=None))
    assert st_none.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_none.calls) == 0
    assert "SAFETY_SNAPSHOT_MISSING" in (st_none.trajectory[0].error or "")

    # 2. Invalid negative authoritative recent_action_count_1h fails closed
    loop_neg, spy_neg, _ = _harness(ScriptedReasoning([_write_reply()]), write_policy=enabled)
    st_neg = loop_neg.run(
        _obs(), replace(base_runtime, safety_snapshot=_snapshot(recent_action_count_1h=-1))
    )
    assert st_neg.stop_reason == AgentStopReason.GUARD_REFUSED
    assert len(spy_neg.calls) == 0
    assert "ACTION_QUOTA_UNAVAILABLE" in (st_neg.trajectory[0].error or "")

    # 3. Authoritative backend snapshot count >= max_actions_per_hour blocks even when local count is 0
    loop_auth, spy_auth, _ = _harness(
        ScriptedReasoning([_write_reply()]),
        cfg=_cfg(max_actions_per_hour=3),
        write_policy=enabled,
    )
    st_auth = loop_auth.run(
        _obs(), replace(base_runtime, safety_snapshot=_snapshot(recent_action_count_1h=3))
    )
    assert st_auth.stop_reason == AgentStopReason.BUDGET_EXHAUSTED
    assert len(spy_auth.calls) == 0
    assert st_auth.trajectory[0].guard_trace is not None
    assert st_auth.trajectory[0].guard_trace.guards[-1].reason_code == "ACTION_RATE_LIMIT_EXCEEDED"

    # 4. Shared supplementary local window across concurrent incidents enforces hourly cap,
    #    and physical +3601s clears expired entries (simulated event time does NOT clear them).
    shared_window = PlatformActionWindow()
    clock = _clock()
    loop_a, spy_a, _ = _harness(
        ScriptedReasoning(
            [
                _write_reply(idem="k-a1", action="refresh-1"),
                _write_reply(idem="k-a2", action="refresh-2"),
                RawModelReply(
                    raw_text=json.dumps({"action": "stop", "stop_reason": "completed", "evidence_refs": []}),
                    adapter="ollama",
                    model="m",
                    usage=TokenUsage(input_tokens=5, output_tokens=5),
                ),
            ]
        ),
        cfg=_cfg(max_actions_per_hour=2),
        clock=clock,
        write_policy=enabled,
        platform_window=shared_window,
    )
    st_a = loop_a.run(_obs(), base_runtime)
    assert st_a.stop_reason == AgentStopReason.COMPLETED
    assert len(spy_a.calls) == 2

    # Advancing simulated event time +7200s must NOT expire local physical 1h window
    clock.advance_event(7200)
    assert shared_window.local_count(clock.monotonic_elapsed()) == 2

    # Second incident sharing the same supplementary window is blocked before dispatch
    loop_b, spy_b, _ = _harness(
        ScriptedReasoning([_write_reply(idem="k-b1", action="refresh-3")]),
        cfg=_cfg(max_actions_per_hour=2),
        clock=clock,
        write_policy=enabled,
        platform_window=shared_window,
    )
    rt_b = ToolRuntimeContext(
        run_context=_ctx(run_id="run-b"),
        incident_id="inc-b",
        autonomy_level=AutonomyLevel.L3,
        kill_switch_active=False,
        expected_version=2,
        safety_snapshot=_snapshot(incident_id="inc-b", recent_action_count_1h=0),
        policy_version="policy-v1",
        kill_version=1,
    )
    st_b = loop_b.run(_obs(incident_id="inc-b", run_id="run-b"), rt_b)
    assert st_b.stop_reason == AgentStopReason.BUDGET_EXHAUSTED
    assert len(spy_b.calls) == 0

    # Advancing physical clock by +3601s expires the old window entries
    clock.advance_physical(3601.0)
    assert shared_window.local_count(clock.monotonic_elapsed()) == 0


def test_remaining_physical_execution_budget_reaches_llm_adapter_every_request() -> None:
    clock = _clock()
    observed_timeouts: list[float] = []

    def fake_transport(url: str, headers: Any, body: bytes, timeout_s: float, max_bytes: int) -> HttpResponse:
        observed_timeouts.append(timeout_s)
        # Step 0 takes 12.5s physical time; step 1 takes 8.0s physical time (exhausts 20s budget)
        if len(observed_timeouts) == 1:
            clock.advance_physical(12.5)
        else:
            clock.advance_physical(8.0)
        model_json = json.dumps(
            {
                "action": "tool_call",
                "tool_name": "query_metrics",
                "arguments": {"metric_name": "http_requests_total"},
                "evidence_refs": ["MET-A4"],
                "reasoning_summary": "Check metrics",
            }
        )
        ollama_resp = json.dumps(
            {
                "message": {"content": model_json},
                "prompt_eval_count": 20,
                "eval_count": 15,
            }
        ).encode("utf-8")
        return HttpResponse(status_code=200, body=ollama_resp)

    # Note: LLMReasoningAdapter is created WITHOUT clock or remaining_budget_fn —
    # AgentLoop MUST still propagate shrinking remaining physical budget on EVERY request!
    llm_cfg = LlmAdapterConfig(
        provider="ollama",
        model="qwen2.5",
        endpoint="http://localhost:11434",
        timeout_seconds=30.0,
    )
    llm_adapter = LLMReasoningAdapter(llm_cfg, transport=fake_transport)
    loop, _, _ = _harness(
        llm_adapter,
        cfg=_cfg(max_wall_clock_seconds=20.0),
        clock=clock,
    )
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a8",
        autonomy_level=AutonomyLevel.L0,
        kill_switch_active=False,
    )

    state = loop.run(_obs(), runtime)
    assert state.stop_reason == AgentStopReason.TIMEOUT
    assert len(observed_timeouts) == 2
    assert observed_timeouts[0] == 20.0
    assert observed_timeouts[1] == 7.5  # 20.0 - 12.5s elapsed!


def test_ambiguous_external_effect_never_auto_retries_even_when_idempotent() -> None:
    enabled = WriteExecutionPolicy(allow_write_dispatch=True)
    runtime_l3 = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-a8",
        autonomy_level=AutonomyLevel.L3,
        kill_switch_active=False,
        expected_version=2,
        safety_snapshot=_snapshot(recent_action_count_1h=0),
        policy_version="policy-v1",
        kill_version=1,
    )

    # apply_simulated_action is nominally IdempotencyClass.IDEMPOTENT,
    # yet ReceiptStatus.UNKNOWN MUST halt immediately for reconciliation (zero auto-retry!).
    unknown_outcome = Outcome(
        command_id="cmd-unknown-1",
        status=ReceiptStatus.UNKNOWN,
        receipt=EffectReceipt(
            command_id="cmd-unknown-1",
            status=ReceiptStatus.UNKNOWN,
            effect_key="eff-1",
            target="DestinationRule/ledger-service",
        ),
        error="AMBIGUOUS_EFFECT",
        detail="Transport timed out after remote write submission",
    )
    loop, spy, _ = _harness(
        ScriptedReasoning(
            [
                _write_reply(idem="idem-amb-1", action="refresh-1"),
                _write_reply(idem="idem-amb-2", action="refresh-2"),
            ]
        ),
        write_policy=enabled,
        outcomes=[unknown_outcome],
    )

    state = loop.run(_obs(), runtime_l3)
    assert state.stop_reason == AgentStopReason.ESCALATION_REQUIRED
    assert len(spy.calls) == 1  # NEVER automatically retried!
    assert state.trajectory[-1].guard_trace is not None
    assert state.trajectory[-1].guard_trace.effective_decision == GuardOutcome.HOLD
    assert any(
        g.reason_code == "AMBIGUOUS_EFFECT_RECONCILIATION_REQUIRED"
        for g in state.trajectory[-1].guard_trace.guards
    )

    # Verify BudgetTracker also refuses subsequent writes after ambiguous halt
    tracker = BudgetTracker(_cfg().budgets, _clock())
    assert tracker.check_ambiguous_effect(
        category=ToolRegistry(_cfg(), AgentDependencies(
            queries=Queries(
                metrics=InMemoryMetricsQuery(),
                logs=InMemoryLogQuery(),
                traces=InMemoryTraceQuery(),
                changes=InMemoryChangeEvent(),
            ),
            incident_command=SpyCommand(),
            clock=_clock(),
        ))._specs["apply_simulated_action"].category,
        outcome=unknown_outcome,
        error_code="AMBIGUOUS_EFFECT",
    ) is not None
