"""Bounded observe-plan-act-reflect agent loop (pure stdlib + backend.contracts).

Elapsed-time checks bound transitions before reasoning, after reasoning, and
immediately before tool dispatch using physical monotonic time. They cannot
preemptively interrupt a blocking adapter call; adapter-level timeouts are
enforced inside external adapters.

All untrusted model inputs and replies pass through the authoritative A6
guardrails (`backend.intelligence.agent.guardrails`), preserving original
observations and evidence bundles unmodified for auditability.
"""

import json
from collections.abc import Callable
from typing import Any

from backend.contracts import (
    AutonomyLevel,
    ChangePageWithSourceReceipts,
    Clock,
    DataQuality,
    EvidenceBundle,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    ObservationDigest,
    Page,
    RawModelReply,
    Reasoning,
    Revision,
    SeriesSet,
    TraceGraph,
    canonical_payload_digest,
)
from backend.intelligence.agent.config import AgentConfig
from backend.intelligence.agent.guardrails import (
    MAX_RAW_REPLY_BYTES,
    AgentGuardrails,
    GuardedReplyResult,
    merge_guard_traces,
    strict_parse_json_object,
)
from backend.intelligence.agent.models import (
    AgentRunState,
    AgentStopReason,
    BudgetUsage,
    ToolCategory,
)
from backend.intelligence.agent.ports import ToolRuntimeContext
from backend.intelligence.agent.tools import DEFAULT_TOOL_SPECS, ToolExecutionResult, ToolRegistry
from backend.intelligence.agent.trajectory import build_trajectory_step

_RUNTIME_STEP_SCHEMA = "runtime_step_result.v1"


def _read_evidence_refs(value: Any, run_id: str) -> tuple[str, ...]:
    """Admit source references only from typed read results bound to this run."""
    refs: list[str] = []
    if isinstance(value, SeriesSet) and value.quality is not DataQuality.UNAVAILABLE:
        refs.extend(series.labels.get("source_ref", "") for series in value.series
                    if series.labels.get("run_id") == run_id)
    elif isinstance(value, Page):
        refs.extend(item.source_ref for item in value.items
                    if getattr(item, "run_id", None) == run_id
                    and isinstance(getattr(item, "source_ref", None), str))
    elif isinstance(value, ChangePageWithSourceReceipts):
        refs.extend(item.source_ref for item in value.items if item.run_id == run_id)
    elif isinstance(value, Revision):
        refs.extend(item.source_ref for item in value.changes if item.run_id == run_id)
    elif isinstance(value, TraceGraph):
        refs.extend(span.attributes.get("source_ref", "") for span in value.spans
                    if span.attributes.get("run_id") == run_id)
    return tuple(dict.fromkeys(ref for ref in refs if isinstance(ref, str) and ref.strip()))

_REFUSAL_ERROR_CODES: frozenset[str] = frozenset(
    {
        "KILL_SWITCH_ACTIVE",
        "AUTONOMY_RESTRICTED",
        "AUTONOMY_ESCALATION",
        "GUARD_REFUSED",
        "L3_REQUIRES_REVERSIBLE_IDEMPOTENT",
        "TOOL_NOT_ALLOWED",
        "OUT_OF_POLICY_ACTION",
        "APPROVAL_REQUIRED",
        "FORBIDDEN",
    }
)

# Public alias retaining A4 compatibility while delegating to A6's authoritative result type
ParsedModelReply = GuardedReplyResult


def _guard_refusal(guard_id: str, reason_code: str, message: str) -> GuardTrace:
    return GuardTrace(
        guards=(
            GuardEntry(
                guard_id=guard_id,
                outcome=GuardOutcome.REFUSE,
                reason_code=reason_code,
                message=message,
            ),
        ),
        effective_decision=GuardOutcome.REFUSE,
    )


def parse_model_reply(
    reply: RawModelReply,
    observation: ObservationDigest,
    runtime: ToolRuntimeContext,
    step_index: int,
    *,
    config: AgentConfig | None = None,
    evidence_bundle: EvidenceBundle | None = None,
) -> ParsedModelReply:
    """Parse and validate an untrusted RawModelReply using the authoritative A6 guardrails."""
    if config is not None:
        return AgentGuardrails(config).validate_reply(
            reply,
            observation,
            runtime,
            step_index,
            evidence_bundle=evidence_bundle,
        )

    # When called standalone without an AgentConfig, build a read+propose+write spec-aligned
    # allowlist config from DEFAULT_TOOL_SPECS while still enforcing the single authoritative
    # strict JSON parser, policy-spoof check, typed schemas, evidence grounding, and write block.
    from backend.contracts import AgentBudget
    from backend.intelligence.agent.config import (
        ApprovalPolicy,
        AutonomyPolicy,
        LlmSettings,
        ReasoningSettings,
        ToolAllowlist,
    )

    default_cfg = AgentConfig(
        reasoning=ReasoningSettings(adapter="rules", llm=LlmSettings()),
        autonomy=AutonomyPolicy(default=runtime.autonomy_level, kill_switch=runtime.kill_switch_active),
        tools=ToolAllowlist(
            read=frozenset(n for n, s in DEFAULT_TOOL_SPECS.items() if s.category == ToolCategory.READ),
            propose=frozenset(
                n for n, s in DEFAULT_TOOL_SPECS.items() if s.category == ToolCategory.PROPOSE
            ),
            write=frozenset(
                n for n, s in DEFAULT_TOOL_SPECS.items() if s.category == ToolCategory.WRITE
            ),
        ),
        budgets=AgentBudget(
            max_agent_steps=12,
            max_tool_calls=30,
            max_tokens=60000,
            max_wall_clock_seconds=300.0,
            max_identical_plans=2,
            max_actions_per_hour=3,
        ),
        approvals=ApprovalPolicy(timeout_minutes=10, on_timeout="escalate"),
    )
    return AgentGuardrails(default_cfg).validate_reply(
        reply,
        observation,
        runtime,
        step_index,
        evidence_bundle=evidence_bundle,
    )


def _format_step_result(
    step_index: int,
    tool_name: str,
    status: str,
    *,
    error_code: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "schema": _RUNTIME_STEP_SCHEMA,
        "step_index": step_index,
        "tool_name": tool_name,
        "status": status,
    }
    if error_code is not None:
        payload["error_code"] = error_code
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


class AgentLoop:
    """Bounded fail-closed observe-plan-act-reflect loop with code-enforced guardrails."""

    def __init__(
        self,
        config: AgentConfig,
        reasoning: Reasoning,
        tool_registry: ToolRegistry,
        clock: Clock,
        *,
        guardrails: AgentGuardrails | None = None,
    ) -> None:
        self._config = config
        self._reasoning = reasoning
        self._registry = tool_registry
        self._clock = clock
        self._guardrails = guardrails or AgentGuardrails(config)

    def _allowed_tools_for_runtime(self, runtime: ToolRuntimeContext) -> tuple[str, ...]:
        """Expose only non-write allowlisted tools (executable remediation stays disabled until A7)."""
        killed = runtime.kill_switch_active or self._config.autonomy.kill_switch
        effective = AutonomyLevel.L0 if killed else runtime.autonomy_level
        names: list[str] = []
        for tool_name in self._registry.allowed_tool_names():
            cat = self._config.tools.category_of(tool_name)
            if cat == ToolCategory.WRITE:
                continue
            if effective == AutonomyLevel.L0 and cat != ToolCategory.READ:
                continue
            names.append(tool_name)
        return tuple(names)

    def _check_budget(
        self,
        usage: BudgetUsage,
        elapsed_s: float,
        *,
        pending_tokens: int = 0,
        pending_tool_call: bool = False,
    ) -> AgentStopReason | None:
        budgets = self._config.budgets
        if elapsed_s >= budgets.max_wall_clock_seconds:
            return AgentStopReason.TIMEOUT
        if usage.steps >= budgets.max_agent_steps:
            return AgentStopReason.BUDGET_EXHAUSTED
        if usage.tokens + pending_tokens > budgets.max_tokens:
            return AgentStopReason.BUDGET_EXHAUSTED
        if pending_tool_call and usage.tool_calls >= budgets.max_tool_calls:
            return AgentStopReason.BUDGET_EXHAUSTED
        return None

    def _refresh_runtime(
        self,
        current: ToolRuntimeContext,
        refresher: Callable[[], ToolRuntimeContext] | None,
    ) -> tuple[ToolRuntimeContext | None, str | None]:
        if refresher is None:
            return current, None
        try:
            updated = refresher()
        except Exception as exc:  # noqa: BLE001 - fail closed on injected refresher failures
            return None, f"Trusted runtime refresh failed: {type(exc).__name__}"
        if not isinstance(updated, ToolRuntimeContext):
            return None, "Trusted runtime refresher returned invalid context."
        if updated.run_context.run_id != current.run_context.run_id:
            return None, "Refreshed runtime run_id mismatch."
        if updated.incident_id != current.incident_id:
            return None, "Refreshed runtime incident_id mismatch."
        return updated, None

    def run(
        self,
        initial_observation: ObservationDigest,
        runtime: ToolRuntimeContext,
        *,
        initial_history: tuple[str, ...] = (),
        runtime_refresher: Callable[[], ToolRuntimeContext] | None = None,
        evidence_bundle: EvidenceBundle | None = None,
    ) -> AgentRunState:
        """Execute the bounded loop until stop, budget breach, or guardrail halt."""
        start_mono = self._clock.monotonic_elapsed()
        current_runtime = runtime
        obs = initial_observation
        history: list[str] = list(initial_history)

        state = AgentRunState(
            context=runtime.run_context,
            incident_id=runtime.incident_id,
            autonomy_level=runtime.autonomy_level,
            kill_switch_active=runtime.kill_switch_active or self._config.autonomy.kill_switch,
        )

        while True:
            step_index = state.usage.steps
            step_start_mono = self._clock.monotonic_elapsed()
            elapsed_s = max(0.0, step_start_mono - start_mono)

            # Keep original observation separate for audit digest; sanitize a copy for model input
            obs = ObservationDigest(
                run_id=obs.run_id,
                incident_id=obs.incident_id,
                step_index=step_index,
                summary=obs.summary,
                evidence_refs=obs.evidence_refs,
                gaps=obs.gaps,
            )
            input_digest = canonical_payload_digest(
                {
                    "run_id": obs.run_id,
                    "incident_id": obs.incident_id,
                    "step_index": step_index,
                    "evidence_refs": list(obs.evidence_refs),
                    "gaps": list(obs.gaps),
                    "history_len": len(history),
                }
            )

            # Checkpoint 1: Budget & timeout check BEFORE reasoning
            pre_breach = self._check_budget(state.usage, elapsed_s)
            if pre_breach is not None:
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=f"Halted before reasoning due to {pre_breach.value}.",
                    tool_name=None,
                    arguments=None,
                    result_ref=None,
                    error=pre_breach.value.upper(),
                    guard_trace=None,
                    duration_ms=0.0,
                    stop_reason=pre_breach.value,
                )
                return state.with_step(
                    step,
                    BudgetUsage(
                        steps=state.usage.steps,
                        tool_calls=state.usage.tool_calls,
                        tokens=state.usage.tokens,
                        wall_clock_seconds=elapsed_s,
                        actions_this_hour=state.usage.actions_this_hour,
                        plan_digests=state.usage.plan_digests,
                    ),
                    stop_reason=pre_breach,
                )

            # Input Guardrail: Sanitize ALL model-facing untrusted data (observation + previous_results)
            input_guard = self._guardrails.prepare_inputs(obs, tuple(history))
            input_trace = input_guard.guard_trace

            # Plan: Invoke injected Reasoning port with sanitized inputs only
            allowed_tools = self._allowed_tools_for_runtime(current_runtime)
            try:
                reply = self._reasoning.next_step(
                    input_guard.sanitized_observation,
                    allowed_tools,
                    self._config.budgets,
                    input_guard.sanitized_history,
                    current_runtime.run_context,
                )
            except Exception as exc:  # noqa: BLE001 - fail closed on injected reasoning failures
                now_mono = self._clock.monotonic_elapsed()
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary="Reasoning adapter raised an unhandled exception.",
                    tool_name=None,
                    arguments=None,
                    result_ref=None,
                    error=f"REASONING_ERROR: {type(exc).__name__}: {exc}",
                    guard_trace=input_trace,
                    duration_ms=(now_mono - step_start_mono) * 1000.0,
                    stop_reason=AgentStopReason.ESCALATION_REQUIRED.value,
                )
                new_usage = state.usage.with_step(wall_clock_seconds=max(0.0, now_mono - start_mono))
                return state.with_step(step, new_usage, stop_reason=AgentStopReason.ESCALATION_REQUIRED)

            in_tok = reply.usage.input_tokens
            out_tok = reply.usage.output_tokens
            step_tokens = (in_tok or 0) + (out_tok or 0)
            after_reason_mono = self._clock.monotonic_elapsed()
            elapsed_after_reason = max(0.0, after_reason_mono - start_mono)

            # Checkpoint 2: Budget & timeout check IMMEDIATELY AFTER reasoning (before any tool)
            post_reason_breach = self._check_budget(
                state.usage,
                elapsed_after_reason,
                pending_tokens=step_tokens,
            )
            if post_reason_breach is not None:
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=f"Halted after reasoning due to {post_reason_breach.value}.",
                    tool_name=None,
                    arguments=None,
                    result_ref=None,
                    error=post_reason_breach.value.upper(),
                    guard_trace=input_trace,
                    duration_ms=(after_reason_mono - step_start_mono) * 1000.0,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    stop_reason=post_reason_breach.value,
                )
                new_usage = state.usage.with_step(
                    tokens_delta=step_tokens,
                    wall_clock_seconds=elapsed_after_reason,
                )
                return state.with_step(step, new_usage, stop_reason=post_reason_breach)

            # Output, Tool & Policy Guardrails (single authoritative strict parser + schema/grounding/policy)
            parsed = self._guardrails.validate_reply(
                reply,
                obs,
                current_runtime,
                step_index,
                evidence_bundle=evidence_bundle,
            )
            combined_guard_trace = merge_guard_traces(input_trace, parsed.guard_trace)
            if parsed.action == "stop" or parsed.proposal is None:
                stop_reason = parsed.stop_reason or AgentStopReason.MALFORMED_MODEL_OUTPUT
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=parsed.reasoning_summary or stop_reason.value,
                    tool_name=None,
                    arguments=None,
                    result_ref=None,
                    error=parsed.error_detail,
                    guard_trace=combined_guard_trace,
                    duration_ms=(after_reason_mono - step_start_mono) * 1000.0,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    stop_reason=stop_reason.value,
                )
                new_usage = state.usage.with_step(
                    tokens_delta=step_tokens,
                    wall_clock_seconds=elapsed_after_reason,
                )
                return state.with_step(step, new_usage, stop_reason=stop_reason)

            proposal = parsed.proposal
            tool_cat = self._config.tools.category_of(proposal.tool_name)

            # Identical-plan loop check before dispatch
            plan_digest: str | None = None
            if proposal.tool_name == "propose_plan":
                plan_digest = canonical_payload_digest(
                    {"tool_name": proposal.tool_name, "arguments": proposal.arguments}
                )
                if state.usage.identical_plan_count(plan_digest) + 1 >= self._config.budgets.max_identical_plans:
                    msg = "Identical recovery plan proposed repeatedly; halting loop."
                    gt = merge_guard_traces(
                        input_trace,
                        _guard_refusal("repeated_plan", "REPEATED_PLAN", msg),
                    )
                    step = build_trajectory_step(
                        run_id=obs.run_id,
                        incident_id=obs.incident_id,
                        step_index=step_index,
                        input_digest=input_digest,
                        reasoning_summary=parsed.reasoning_summary,
                        tool_name=proposal.tool_name,
                        arguments=proposal.arguments,
                        result_ref=None,
                        error=msg,
                        guard_trace=gt,
                        duration_ms=(after_reason_mono - step_start_mono) * 1000.0,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        stop_reason=AgentStopReason.REPEATED_PLAN.value,
                    )
                    new_usage = state.usage.with_step(
                        tokens_delta=step_tokens,
                        wall_clock_seconds=elapsed_after_reason,
                        plan_digest=plan_digest,
                    )
                    return state.with_step(step, new_usage, stop_reason=AgentStopReason.REPEATED_PLAN)

            # Refresh trusted autonomy & kill-switch state IMMEDIATELY BEFORE tool dispatch
            refreshed_runtime, refresh_err = self._refresh_runtime(
                current_runtime, runtime_refresher
            )
            if refreshed_runtime is None:
                msg = refresh_err or "Trusted runtime state unavailable; failing closed."
                gt = merge_guard_traces(
                    input_trace,
                    _guard_refusal("kill_switch", "KILL_SWITCH_ACTIVE", msg),
                )
                now_mono = self._clock.monotonic_elapsed()
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=parsed.reasoning_summary,
                    tool_name=proposal.tool_name,
                    arguments=proposal.arguments,
                    result_ref=None,
                    error=msg,
                    guard_trace=gt,
                    duration_ms=(now_mono - step_start_mono) * 1000.0,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    stop_reason=AgentStopReason.KILL_SWITCH_ACTIVE.value,
                )
                new_usage = state.usage.with_step(
                    tokens_delta=step_tokens,
                    wall_clock_seconds=max(0.0, now_mono - start_mono),
                )
                return AgentRunState(
                    context=state.context,
                    incident_id=state.incident_id,
                    autonomy_level=AutonomyLevel.L0,
                    kill_switch_active=True,
                    usage=new_usage,
                    trajectory=state.trajectory + (step,),
                    stop_reason=AgentStopReason.KILL_SWITCH_ACTIVE,
                )

            current_runtime = refreshed_runtime
            is_killed = current_runtime.kill_switch_active or self._config.autonomy.kill_switch
            if is_killed and tool_cat != ToolCategory.READ:
                msg = "Kill switch active; non-read tool dispatch blocked."
                gt = merge_guard_traces(
                    input_trace,
                    _guard_refusal("kill_switch", "KILL_SWITCH_ACTIVE", msg),
                )
                now_mono = self._clock.monotonic_elapsed()
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=parsed.reasoning_summary,
                    tool_name=proposal.tool_name,
                    arguments=proposal.arguments,
                    result_ref=None,
                    error=msg,
                    guard_trace=gt,
                    duration_ms=(now_mono - step_start_mono) * 1000.0,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    stop_reason=AgentStopReason.KILL_SWITCH_ACTIVE.value,
                )
                new_usage = state.usage.with_step(
                    tokens_delta=step_tokens,
                    wall_clock_seconds=max(0.0, now_mono - start_mono),
                )
                return AgentRunState(
                    context=state.context,
                    incident_id=state.incident_id,
                    autonomy_level=AutonomyLevel.L0,
                    kill_switch_active=True,
                    usage=new_usage,
                    trajectory=state.trajectory + (step,),
                    stop_reason=AgentStopReason.KILL_SWITCH_ACTIVE,
                )

            # Re-verify proposal against refreshed runtime autonomy/policy before dispatch
            rechecked = self._guardrails.validate_proposal(
                proposal,
                obs,
                current_runtime,
                reasoning_summary=parsed.reasoning_summary,
                evidence_bundle=evidence_bundle,
            )
            if rechecked.proposal is None:
                now_mono = self._clock.monotonic_elapsed()
                stop_reason = rechecked.stop_reason or AgentStopReason.GUARD_REFUSED
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=parsed.reasoning_summary,
                    tool_name=proposal.tool_name,
                    arguments=proposal.arguments,
                    result_ref=None,
                    error=rechecked.error_detail,
                    guard_trace=merge_guard_traces(input_trace, rechecked.guard_trace),
                    duration_ms=(now_mono - step_start_mono) * 1000.0,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    stop_reason=stop_reason.value,
                )
                new_usage = state.usage.with_step(
                    tokens_delta=step_tokens,
                    wall_clock_seconds=max(0.0, now_mono - start_mono),
                )
                return AgentRunState(
                    context=state.context,
                    incident_id=state.incident_id,
                    autonomy_level=current_runtime.autonomy_level,
                    kill_switch_active=is_killed,
                    usage=new_usage,
                    trajectory=state.trajectory + (step,),
                    stop_reason=stop_reason,
                )

            # Checkpoint 3: Budget & timeout check IMMEDIATELY BEFORE tool dispatch
            pre_dispatch_mono = self._clock.monotonic_elapsed()
            elapsed_pre_dispatch = max(0.0, pre_dispatch_mono - start_mono)
            pre_dispatch_breach = self._check_budget(
                state.usage,
                elapsed_pre_dispatch,
                pending_tokens=step_tokens,
                pending_tool_call=True,
            )
            if pre_dispatch_breach is not None:
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=f"Halted before tool dispatch due to {pre_dispatch_breach.value}.",
                    tool_name=proposal.tool_name,
                    arguments=proposal.arguments,
                    result_ref=None,
                    error=pre_dispatch_breach.value.upper(),
                    guard_trace=input_trace,
                    duration_ms=(pre_dispatch_mono - step_start_mono) * 1000.0,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    stop_reason=pre_dispatch_breach.value,
                )
                new_usage = state.usage.with_step(
                    tokens_delta=step_tokens,
                    wall_clock_seconds=elapsed_pre_dispatch,
                )
                return state.with_step(step, new_usage, stop_reason=pre_dispatch_breach)

            # Act: Dispatch strictly through A2 ToolRegistry
            exec_res: ToolExecutionResult = self._registry.execute(proposal, current_runtime)
            end_mono = self._clock.monotonic_elapsed()
            elapsed_end = max(0.0, end_mono - start_mono)
            read_refs = (
                _read_evidence_refs(exec_res.value, current_runtime.run_context.run_id)
                if exec_res.ok and tool_cat == ToolCategory.READ else ()
            )

            if exec_res.ok:
                result_status = "ok"
                result_ref = (
                    exec_res.outcome.command_id
                    if exec_res.outcome is not None
                    else (read_refs[0] if read_refs else f"tool:{proposal.tool_name}:step-{step_index}")
                )
                error_text = None
            elif exec_res.error_code in _REFUSAL_ERROR_CODES:
                result_status = "refused"
                result_ref = None
                error_text = f"{exec_res.error_code}: {exec_res.error_detail or 'refused'}"
            else:
                result_status = "failed"
                result_ref = None
                error_text = f"{exec_res.error_code or 'TOOL_FAILED'}: {exec_res.error_detail or 'failed'}"

            # Update runtime history and observation gaps from validated tool results ONLY
            history.append(
                _format_step_result(
                    step_index,
                    proposal.tool_name,
                    result_status,
                    error_code=exec_res.error_code,
                )
            )
            next_refs = tuple(dict.fromkeys((*obs.evidence_refs, *read_refs)))
            next_gaps = (obs.gaps + (exec_res.gap.code,)
                         if exec_res.gap is not None and exec_res.gap.code not in obs.gaps
                         else obs.gaps)
            if next_refs != obs.evidence_refs or next_gaps != obs.gaps:
                obs = ObservationDigest(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index + 1,
                    summary=obs.summary,
                    evidence_refs=next_refs,
                    gaps=next_gaps,
                )

            step_guard_trace = merge_guard_traces(
                input_trace, rechecked.guard_trace, exec_res.guard_trace
            )
            step = build_trajectory_step(
                run_id=obs.run_id,
                incident_id=obs.incident_id,
                step_index=step_index,
                input_digest=input_digest,
                reasoning_summary=parsed.reasoning_summary,
                tool_name=proposal.tool_name,
                arguments=proposal.arguments,
                result_ref=result_ref,
                error=error_text,
                guard_trace=step_guard_trace,
                duration_ms=(end_mono - step_start_mono) * 1000.0,
                input_tokens=in_tok,
                output_tokens=out_tok,
                stop_reason=None,
            )
            new_usage = state.usage.with_step(
                tool_calls_delta=1,
                tokens_delta=step_tokens,
                wall_clock_seconds=elapsed_end,
                plan_digest=plan_digest,
            )
            state = AgentRunState(
                context=state.context,
                incident_id=state.incident_id,
                autonomy_level=current_runtime.autonomy_level,
                kill_switch_active=is_killed,
                usage=new_usage,
                trajectory=state.trajectory + (step,),
                stop_reason=None,
            )


__all__ = [
    "MAX_RAW_REPLY_BYTES",
    "AgentLoop",
    "ParsedModelReply",
    "parse_model_reply",
    "strict_parse_json_object",
]
