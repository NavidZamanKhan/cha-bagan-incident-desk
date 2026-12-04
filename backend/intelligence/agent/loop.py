"""Bounded observe-plan-act-reflect agent loop (pure stdlib + backend.contracts).

Elapsed-time checks bound transitions before reasoning, after reasoning, and
immediately before tool dispatch using physical monotonic time. They cannot
preemptively interrupt a blocking adapter call; adapter-level timeouts are
enforced inside external adapters in subsequent steps.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from typing import Any

from backend.contracts import (
    AutonomyLevel,
    Clock,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    ObservationDigest,
    RawModelReply,
    Reasoning,
    ToolProposal,
    canonical_payload_digest,
)
from backend.intelligence.agent.config import AgentConfig
from backend.intelligence.agent.models import (
    AgentRunState,
    AgentStopReason,
    BudgetUsage,
    ToolCategory,
)
from backend.intelligence.agent.ports import ToolRuntimeContext
from backend.intelligence.agent.tools import ToolExecutionResult, ToolRegistry
from backend.intelligence.agent.trajectory import build_trajectory_step

MAX_RAW_REPLY_BYTES = 32_768
_RUNTIME_STEP_SCHEMA = "runtime_step_result.v1"

_REFUSAL_ERROR_CODES: frozenset[str] = frozenset(
    {
        "KILL_SWITCH_ACTIVE",
        "AUTONOMY_RESTRICTED",
        "GUARD_REFUSED",
        "L3_REQUIRES_REVERSIBLE_IDEMPOTENT",
        "TOOL_NOT_ALLOWED",
        "APPROVAL_REQUIRED",
        "FORBIDDEN",
    }
)


@dataclass(frozen=True)
class ParsedModelReply:
    """Result of validating an untrusted RawModelReply at the agent boundary."""

    action: str | None = None
    proposal: ToolProposal | None = None
    stop_reason: AgentStopReason | None = None
    reasoning_summary: str = ""
    error_code: str | None = None
    error_detail: str | None = None
    guard_trace: GuardTrace | None = None


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _reject_invalid_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON numeric constant: {value!r}")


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
) -> ParsedModelReply:
    """Strictly parse and validate an untrusted RawModelReply (fail closed)."""
    if not isinstance(reply.raw_text, str):
        return ParsedModelReply(
            stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
            error_code="MALFORMED_MODEL_OUTPUT",
            error_detail="Model reply raw_text is not a string.",
        )

    encoded_size = len(reply.raw_text.encode("utf-8", errors="replace"))
    if encoded_size > MAX_RAW_REPLY_BYTES:
        return ParsedModelReply(
            stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
            error_code="MALFORMED_MODEL_OUTPUT",
            error_detail=f"Model reply exceeds maximum size ({encoded_size} > {MAX_RAW_REPLY_BYTES} bytes).",
        )

    try:
        parsed = json.loads(
            reply.raw_text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_invalid_constant,
        )
    except (ValueError, TypeError) as exc:
        return ParsedModelReply(
            stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
            error_code="MALFORMED_MODEL_OUTPUT",
            error_detail=f"Invalid JSON model reply: {exc}",
        )

    if not isinstance(parsed, dict):
        return ParsedModelReply(
            stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
            error_code="MALFORMED_MODEL_OUTPUT",
            error_detail="Model reply must be a JSON object.",
        )

    summary = parsed.get("reasoning_summary")
    summary_str = summary if isinstance(summary, str) else ""

    raw_refs = parsed.get("evidence_refs", [])
    if not isinstance(raw_refs, list) or not all(isinstance(r, str) for r in raw_refs):
        return ParsedModelReply(
            stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
            reasoning_summary=summary_str,
            error_code="MALFORMED_MODEL_OUTPUT",
            error_detail="evidence_refs must be a list of strings.",
        )

    valid_refs = frozenset(observation.evidence_refs)
    unknown_refs = [r for r in raw_refs if r not in valid_refs]
    if unknown_refs:
        msg = f"Model cited invented/ungrounded evidence_refs: {unknown_refs}"
        return ParsedModelReply(
            stop_reason=AgentStopReason.GUARD_REFUSED,
            reasoning_summary=summary_str,
            error_code="INVENTED_EVIDENCE_ID",
            error_detail=msg,
            guard_trace=_guard_refusal("evidence_grounding", "INVENTED_EVIDENCE_ID", msg),
        )

    action = parsed.get("action")
    if action == "stop":
        raw_reason = parsed.get("stop_reason")
        if isinstance(raw_reason, str):
            try:
                stop_reason = AgentStopReason(raw_reason)
            except ValueError:
                stop_reason = AgentStopReason.ESCALATION_REQUIRED
        else:
            stop_reason = AgentStopReason.ESCALATION_REQUIRED
        return ParsedModelReply(
            action="stop",
            stop_reason=stop_reason,
            reasoning_summary=summary_str,
        )

    if action == "tool_call":
        tool_name = parsed.get("tool_name")
        arguments = parsed.get("arguments")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return ParsedModelReply(
                stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                reasoning_summary=summary_str,
                error_code="MALFORMED_MODEL_OUTPUT",
                error_detail="tool_call requires a non-empty string tool_name.",
            )
        if not isinstance(arguments, dict):
            return ParsedModelReply(
                stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                reasoning_summary=summary_str,
                error_code="MALFORMED_MODEL_OUTPUT",
                error_detail="tool_call requires a JSON object arguments field.",
            )
        proposal = ToolProposal(
            tool_name=tool_name.strip(),
            arguments=arguments,
            run_id=runtime.run_context.run_id,
            incident_id=runtime.incident_id,
            proposal_id=f"{runtime.incident_id}-step-{step_index}",
            evidence_refs=tuple(raw_refs),
            dry_run=bool(arguments.get("dry_run")) if isinstance(arguments.get("dry_run"), bool) else False,
            idempotency_key=(
                arguments["idempotency_key"]
                if isinstance(arguments.get("idempotency_key"), str)
                else None
            ),
        )
        return ParsedModelReply(
            action="tool_call",
            proposal=proposal,
            reasoning_summary=summary_str,
        )

    return ParsedModelReply(
        stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
        reasoning_summary=summary_str,
        error_code="MALFORMED_MODEL_OUTPUT",
        error_detail=f"Unsupported action value: {action!r}",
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
    """Bounded fail-closed observe-plan-act-reflect loop for Step A4."""

    def __init__(
        self,
        config: AgentConfig,
        reasoning: Reasoning,
        tool_registry: ToolRegistry,
        clock: Clock,
    ) -> None:
        self._config = config
        self._reasoning = reasoning
        self._registry = tool_registry
        self._clock = clock

    def _allowed_tools_for_runtime(self, runtime: ToolRuntimeContext) -> tuple[str, ...]:
        """Expose only non-write allowlisted tools (remediation stays disabled in A4)."""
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
        except Exception as exc:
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

            # Plan: Invoke injected Reasoning port
            allowed_tools = self._allowed_tools_for_runtime(current_runtime)
            try:
                reply = self._reasoning.next_step(
                    obs,
                    allowed_tools,
                    self._config.budgets,
                    tuple(history),
                    current_runtime.run_context,
                )
            except Exception as exc:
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
                    guard_trace=None,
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
                    guard_trace=None,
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

            # Parse and validate untrusted model reply
            parsed = parse_model_reply(reply, obs, current_runtime, step_index)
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
                    guard_trace=parsed.guard_trace,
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

            # A4 Hard Gate: Executable remediation (WRITE tools) remains disabled until A7
            tool_cat = self._config.tools.category_of(proposal.tool_name)
            if tool_cat == ToolCategory.WRITE:
                msg = f"Executable remediation tool {proposal.tool_name!r} is disabled in A4."
                gt = _guard_refusal("a4_remediation_disabled", "WRITE_DISABLED", msg)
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
                    stop_reason=AgentStopReason.GUARD_REFUSED.value,
                )
                new_usage = state.usage.with_step(
                    tokens_delta=step_tokens,
                    wall_clock_seconds=elapsed_after_reason,
                )
                return state.with_step(step, new_usage, stop_reason=AgentStopReason.GUARD_REFUSED)

            # Identical-plan loop check before dispatch
            plan_digest: str | None = None
            if proposal.tool_name == "propose_plan":
                plan_digest = canonical_payload_digest(
                    {"tool_name": proposal.tool_name, "arguments": proposal.arguments}
                )
                if state.usage.identical_plan_count(plan_digest) + 1 >= self._config.budgets.max_identical_plans:
                    msg = "Identical recovery plan proposed repeatedly; halting loop."
                    gt = _guard_refusal("repeated_plan", "REPEATED_PLAN", msg)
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
                gt = _guard_refusal("kill_switch", "KILL_SWITCH_ACTIVE", msg)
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
                failed_state = AgentRunState(
                    context=state.context,
                    incident_id=state.incident_id,
                    autonomy_level=AutonomyLevel.L0,
                    kill_switch_active=True,
                    usage=new_usage,
                    trajectory=state.trajectory + (step,),
                    stop_reason=AgentStopReason.KILL_SWITCH_ACTIVE,
                )
                return failed_state

            current_runtime = refreshed_runtime
            is_killed = current_runtime.kill_switch_active or self._config.autonomy.kill_switch
            if is_killed and tool_cat != ToolCategory.READ:
                msg = "Kill switch active; non-read tool dispatch blocked."
                gt = _guard_refusal("kill_switch", "KILL_SWITCH_ACTIVE", msg)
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
                    guard_trace=None,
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

            if exec_res.ok:
                result_status = "ok"
                result_ref = (
                    exec_res.outcome.command_id
                    if exec_res.outcome is not None
                    else f"tool:{proposal.tool_name}:step-{step_index}"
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
            if exec_res.gap is not None and exec_res.gap.code not in obs.gaps:
                obs = ObservationDigest(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index + 1,
                    summary=obs.summary,
                    evidence_refs=obs.evidence_refs,
                    gaps=obs.gaps + (exec_res.gap.code,),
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
                guard_trace=exec_res.guard_trace,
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
