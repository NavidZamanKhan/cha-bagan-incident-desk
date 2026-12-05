"""Bounded observe-plan-act-reflect agent loop (pure stdlib + backend.contracts).

Elapsed-time checks bound transitions before reasoning, after reasoning, and
immediately before tool dispatch using physical monotonic time. They cannot
preemptively interrupt a blocking adapter call; adapter-level timeouts are
enforced inside external adapters.

All untrusted model inputs and replies pass through the authoritative A6
guardrails (`backend.intelligence.agent.guardrails`), preserving original
observations and evidence bundles unmodified for auditability.
"""

from collections.abc import Callable
from dataclasses import replace
import json
from typing import Any

from backend.contracts import (
    AgentBudget,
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
from backend.intelligence.agent.autonomy import AutonomyController
from backend.intelligence.agent.budgets import (
    BudgetTracker,
    PlatformActionWindow,
    compute_step_token_charge,
    estimate_input_payload_chars,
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
    WriteExecutionPolicy,
)
from backend.intelligence.agent.ports import ToolRuntimeContext
from backend.intelligence.agent.tools import DEFAULT_TOOL_SPECS, ToolExecutionResult, ToolRegistry
from backend.intelligence.agent.trajectory import build_trajectory_step

_RUNTIME_STEP_SCHEMA = "runtime_step_result.v1"

def _read_evidence_refs(value: Any, run_id: str) -> tuple[str, ...]:
    """Admit source references only from typed read results bound to this run."""
    refs: list[str] = []
    if isinstance(value, SeriesSet) and value.quality is not DataQuality.UNAVAILABLE:
        refs.extend(
            series.labels.get("source_ref", "")
            for series in value.series
            if series.labels.get("run_id") == run_id
        )
    elif isinstance(value, Page):
        refs.extend(
            item.source_ref
            for item in value.items
            if getattr(item, "run_id", None) == run_id
            and isinstance(getattr(item, "source_ref", None), str)
        )
    elif isinstance(value, ChangePageWithSourceReceipts):
        refs.extend(item.source_ref for item in value.items if item.run_id == run_id)
    elif isinstance(value, Revision):
        refs.extend(item.source_ref for item in value.changes if item.run_id == run_id)
    elif isinstance(value, TraceGraph):
        refs.extend(
            span.attributes.get("source_ref", "")
            for span in value.spans
            if span.attributes.get("run_id") == run_id
        )
    return tuple(dict.fromkeys(ref for ref in refs if isinstance(ref, str) and ref.strip()))


_TERMINAL_STOP_BY_ERROR: dict[str, AgentStopReason] = {
    "KILL_SWITCH_ACTIVE": AgentStopReason.KILL_SWITCH_ACTIVE,
    "KILL_VERSION_CHANGED": AgentStopReason.KILL_SWITCH_ACTIVE,
    "OPERATOR_TAKEN_OVER": AgentStopReason.AUTONOMY_RESTRICTED,
    "AUTONOMY_RESTRICTED": AgentStopReason.AUTONOMY_RESTRICTED,
    "APPROVAL_REQUIRED": AgentStopReason.ESCALATION_REQUIRED,
    "APPROVAL_TIMEOUT": AgentStopReason.ESCALATION_REQUIRED,
    "APPROVAL_EXPIRED": AgentStopReason.ESCALATION_REQUIRED,
    "APPROVAL_EXPIRY_MISSING": AgentStopReason.ESCALATION_REQUIRED,
    "APPROVAL_INVALID_TIMESTAMP": AgentStopReason.ESCALATION_REQUIRED,
    "APPROVAL_INVALIDATED": AgentStopReason.ESCALATION_REQUIRED,
    "APPROVAL_ESCALATED": AgentStopReason.ESCALATION_REQUIRED,
    "APPROVAL_REJECTED": AgentStopReason.GUARD_REFUSED,
    "APPROVAL_REPLAYED": AgentStopReason.GUARD_REFUSED,
    "APPROVAL_UNTRUSTED_SOURCE": AgentStopReason.GUARD_REFUSED,
    "APPROVAL_UNTRUSTED_ACTOR": AgentStopReason.GUARD_REFUSED,
    "APPROVAL_UNTRUSTED_ROLE": AgentStopReason.GUARD_REFUSED,
    "APPROVAL_ACTION_MISMATCH": AgentStopReason.GUARD_REFUSED,
    "APPROVAL_TARGET_MISMATCH": AgentStopReason.GUARD_REFUSED,
    "APPROVAL_DIGEST_MISMATCH": AgentStopReason.GUARD_REFUSED,
    "APPROVAL_PLAN_MISMATCH": AgentStopReason.GUARD_REFUSED,
    "APPROVAL_REF_MISMATCH": AgentStopReason.GUARD_REFUSED,
    "APPROVAL_FUTURE_DATED": AgentStopReason.GUARD_REFUSED,
    "POLICY_VERSION_CHANGED": AgentStopReason.GUARD_REFUSED,
    "SAFETY_SNAPSHOT_MISSING": AgentStopReason.GUARD_REFUSED,
    "SAFETY_SNAPSHOT_MISMATCH": AgentStopReason.GUARD_REFUSED,
    "SAFETY_SNAPSHOT_STALE": AgentStopReason.GUARD_REFUSED,
    "SAFETY_SNAPSHOT_FUTURE_DATED": AgentStopReason.GUARD_REFUSED,
    "SAFETY_SNAPSHOT_INVALID_TIMESTAMP": AgentStopReason.GUARD_REFUSED,
    "GUARD_UNAVAILABLE": AgentStopReason.GUARD_REFUSED,
    "GUARD_EVALUATION_ERROR": AgentStopReason.GUARD_REFUSED,
    "GUARD_NOT_AUTHORITATIVE": AgentStopReason.GUARD_REFUSED,
    "GUARD_REFUSED": AgentStopReason.GUARD_REFUSED,
    "EMERGENCY_HOLD": AgentStopReason.GUARD_REFUSED,
    "L3_REQUIRES_REVERSIBLE_IDEMPOTENT": AgentStopReason.GUARD_REFUSED,
    "WRITE_DISABLED": AgentStopReason.GUARD_REFUSED,
    "FORBIDDEN": AgentStopReason.GUARD_REFUSED,
}

_REFUSAL_ERROR_CODES: frozenset[str] = frozenset(_TERMINAL_STOP_BY_ERROR.keys()) | frozenset(
    {
        "AUTONOMY_ESCALATION",
        "TOOL_NOT_ALLOWED",
        "OUT_OF_POLICY_ACTION",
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


def _summarize_read_result(value: Any, run_id: str) -> str | None:
    """Build a bounded, run-scoped factual summary of a READ tool result for model grounding."""
    parts: list[str] = []
    if isinstance(value, SeriesSet) and value.quality is not DataQuality.UNAVAILABLE:
        for series in value.series[:4]:
            if series.labels.get("run_id") != run_id:
                continue
            pts = [p.value for p in series.points if p.value is not None]
            val_txt = str(pts[-1]) if pts else "null"
            lbls = {
                k: v
                for k, v in series.labels.items()
                if k not in ("run_id", "source_ref")
            }
            parts.append(f"{series.name}{lbls}={val_txt}")
    elif isinstance(value, Page):
        for item in value.items[:3]:
            if getattr(item, "run_id", None) != run_id:
                continue
            svc = getattr(item, "service", "") or ""
            lvl = getattr(item, "severity", "") or ""
            flags = getattr(item, "response_flags", None) or ""
            body = str(getattr(item, "body", "") or "")[:120]
            parts.append(f"[{lvl} {svc} flags={flags}] {body}")
    elif isinstance(value, ChangePageWithSourceReceipts):
        for item in value.items[:3]:
            if item.run_id != run_id:
                continue
            parts.append(
                f"{item.source.value}:{item.target}:{item.field_path or ''} "
                f"{item.previous_value}->{item.current_value} rev={item.revision}"
            )
    elif isinstance(value, Revision):
        for item in value.changes[:3]:
            if item.run_id != run_id:
                continue
            parts.append(
                f"{item.target}:{item.field_path or ''} "
                f"{item.previous_value}->{item.current_value} rev={item.revision}"
            )
    elif isinstance(value, TraceGraph):
        for span in value.spans[:4]:
            if span.attributes.get("run_id") != run_id:
                continue
            code = span.attributes.get("http.response.status_code", span.status_code or "")
            flags = span.attributes.get("response_flags", "")
            parts.append(f"{span.service}({span.kind})={code} flags={flags}")
    if not parts:
        return None
    joined = "; ".join(parts)
    return joined[:480]


def _format_step_result(
    step_index: int,
    tool_name: str,
    status: str,
    *,
    error_code: str | None = None,
    evidence_excerpt: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "schema": _RUNTIME_STEP_SCHEMA,
        "step_index": step_index,
        "tool_name": tool_name,
        "status": status,
    }
    if error_code is not None:
        payload["error_code"] = error_code
    if evidence_excerpt:
        payload["evidence_excerpt"] = evidence_excerpt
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
        autonomy_controller: AutonomyController | None = None,
        write_policy: WriteExecutionPolicy | None = None,
        platform_action_window: PlatformActionWindow | None = None,
    ) -> None:
        resolved_policy = write_policy or tool_registry.write_policy
        if resolved_policy != tool_registry.write_policy:
            raise ValueError("AgentLoop write_policy conflicts with ToolRegistry.write_policy.")

        resolved_autonomy = autonomy_controller or tool_registry.autonomy_controller
        if resolved_autonomy.write_policy != resolved_policy:
            raise ValueError(
                "AgentLoop write_policy conflicts with AutonomyController.write_policy."
            )

        resolved_guardrails = guardrails or AgentGuardrails(config, write_policy=resolved_policy)
        if resolved_guardrails.write_policy != resolved_policy:
            raise ValueError("AgentLoop write_policy conflicts with AgentGuardrails.write_policy.")

        self._config = config
        self._reasoning = reasoning
        self._registry = tool_registry
        self._clock = clock
        self._write_policy = resolved_policy
        self._autonomy = resolved_autonomy
        self._guardrails = resolved_guardrails
        self._platform_window = platform_action_window or PlatformActionWindow()

    @property
    def write_policy(self) -> WriteExecutionPolicy:
        """Return the single consistent write-enablement policy across loop, guardrails, and registry."""
        return self._write_policy

    def _allowed_tools_for_runtime(self, runtime: ToolRuntimeContext) -> tuple[str, ...]:
        """Expose only tools permitted by effective autonomy and WriteExecutionPolicy."""
        names: list[str] = []
        for tool_name in self._registry.allowed_tool_names():
            cat = self._config.tools.category_of(tool_name)
            if cat is None:
                continue
            effective, kill_active, taken_over = self._autonomy.effective_autonomy(
                tool_name, cat, runtime
            )
            if cat == ToolCategory.READ:
                names.append(tool_name)
                continue
            if kill_active or taken_over or effective == AutonomyLevel.L0:
                continue
            if cat == ToolCategory.PROPOSE:
                names.append(tool_name)
                continue
            if cat == ToolCategory.WRITE:
                if self._write_policy.allow_write_dispatch and effective in (
                    AutonomyLevel.L2,
                    AutonomyLevel.L3,
                ):
                    names.append(tool_name)
        return tuple(names)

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
        tracker = BudgetTracker(
            self._config.budgets,
            self._clock,
            platform_window=self._platform_window,
        )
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
            elapsed_s = tracker.elapsed_seconds()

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
            pre_check = tracker.check_pre_reasoning(state.usage)
            if pre_check.exceeded and pre_check.stop_reason is not None:
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=f"Halted before reasoning due to {pre_check.stop_reason.value}.",
                    tool_name=None,
                    arguments=None,
                    result_ref=None,
                    error=pre_check.detail or pre_check.stop_reason.value.upper(),
                    guard_trace=pre_check.guard_trace,
                    duration_ms=0.0,
                    stop_reason=pre_check.stop_reason.value,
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
                    stop_reason=pre_check.stop_reason,
                )

            # Input Guardrail: Sanitize ALL model-facing untrusted data (observation + previous_results)
            input_guard = self._guardrails.prepare_inputs(obs, tuple(history))
            input_trace = input_guard.guard_trace

            # Propagate the remaining physical execution budget into EVERY reasoning request
            remaining_s = tracker.remaining_wall_clock_seconds()
            step_budget = AgentBudget(
                max_agent_steps=self._config.budgets.max_agent_steps,
                max_tool_calls=self._config.budgets.max_tool_calls,
                max_tokens=self._config.budgets.max_tokens,
                max_wall_clock_seconds=remaining_s,
                max_identical_plans=self._config.budgets.max_identical_plans,
                max_actions_per_hour=self._config.budgets.max_actions_per_hour,
            )
            existing_deadline = current_runtime.run_context.deadline_s
            effective_deadline = (
                min(float(existing_deadline), remaining_s)
                if existing_deadline is not None
                else remaining_s
            )
            step_context = replace(current_runtime.run_context, deadline_s=effective_deadline)

            # Plan: Invoke injected Reasoning port with sanitized inputs and remaining budget
            allowed_tools = self._allowed_tools_for_runtime(current_runtime)
            try:
                reply = self._reasoning.next_step(
                    input_guard.sanitized_observation,
                    allowed_tools,
                    step_budget,
                    input_guard.sanitized_history,
                    step_context,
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
                new_usage = state.usage.with_step(wall_clock_seconds=tracker.elapsed_seconds())
                return state.with_step(step, new_usage, stop_reason=AgentStopReason.ESCALATION_REQUIRED)

            in_tok = reply.usage.input_tokens
            out_tok = reply.usage.output_tokens
            input_chars = estimate_input_payload_chars(
                input_guard.sanitized_observation.summary,
                input_guard.sanitized_observation.gaps,
                input_guard.sanitized_history,
            )
            charged_tokens, was_estimated, tok_err = compute_step_token_charge(
                reply, input_chars_estimate=input_chars
            )
            step_tokens = charged_tokens or 0
            if was_estimated and step_tokens > 0:
                tracker.record_estimated_tokens(step_tokens)

            after_reason_mono = self._clock.monotonic_elapsed()
            elapsed_after_reason = tracker.elapsed_seconds()

            # Checkpoint 2: Budget & timeout check IMMEDIATELY AFTER reasoning (before any tool)
            post_check = tracker.check_post_reasoning(
                state.usage,
                pending_tokens=step_tokens,
                token_error=tok_err,
            )
            if post_check.exceeded and post_check.stop_reason is not None:
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=f"Halted after reasoning due to {post_check.stop_reason.value}.",
                    tool_name=None,
                    arguments=None,
                    result_ref=None,
                    error=post_check.detail or post_check.stop_reason.value.upper(),
                    guard_trace=merge_guard_traces(input_trace, post_check.guard_trace),
                    duration_ms=(after_reason_mono - step_start_mono) * 1000.0,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    stop_reason=post_check.stop_reason.value,
                )
                new_usage = state.usage.with_step(
                    tokens_delta=step_tokens,
                    wall_clock_seconds=elapsed_after_reason,
                )
                return state.with_step(step, new_usage, stop_reason=post_check.stop_reason)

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
            assert tool_cat is not None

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
                    wall_clock_seconds=tracker.elapsed_seconds(),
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
            is_killed = bool(
                current_runtime.kill_switch_active
                or self._config.autonomy.kill_switch
                or (
                    current_runtime.safety_snapshot is not None
                    and current_runtime.safety_snapshot.kill_switch_enabled
                )
            )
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
                    wall_clock_seconds=tracker.elapsed_seconds(),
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
                    wall_clock_seconds=tracker.elapsed_seconds(),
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

            # Checkpoint 3: Budget, timeout, repeated-plan & hourly-quota check IMMEDIATELY BEFORE dispatch
            pre_dispatch_mono = self._clock.monotonic_elapsed()
            dispatch_check = tracker.check_pre_dispatch(
                state.usage,
                tool_name=proposal.tool_name,
                category=tool_cat,
                arguments=proposal.arguments,
                pending_tokens=step_tokens,
                safety_snapshot=current_runtime.safety_snapshot,
            )
            plan_digest = dispatch_check.plan_digest
            if dispatch_check.exceeded and dispatch_check.stop_reason is not None:
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=(
                        parsed.reasoning_summary
                        or f"Halted before tool dispatch due to {dispatch_check.stop_reason.value}."
                    ),
                    tool_name=proposal.tool_name,
                    arguments=proposal.arguments,
                    result_ref=None,
                    error=dispatch_check.detail or dispatch_check.stop_reason.value.upper(),
                    guard_trace=merge_guard_traces(input_trace, dispatch_check.guard_trace),
                    duration_ms=(pre_dispatch_mono - step_start_mono) * 1000.0,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    stop_reason=dispatch_check.stop_reason.value,
                )
                new_usage = state.usage.with_step(
                    tokens_delta=step_tokens,
                    wall_clock_seconds=tracker.elapsed_seconds(),
                    plan_digest=plan_digest,
                )
                return state.with_step(step, new_usage, stop_reason=dispatch_check.stop_reason)

            # Act: Dispatch strictly through A2/A7 ToolRegistry
            exec_res: ToolExecutionResult = self._registry.execute(proposal, current_runtime)
            end_mono = self._clock.monotonic_elapsed()
            elapsed_end = tracker.elapsed_seconds()
            read_refs = (
                _read_evidence_refs(exec_res.value, current_runtime.run_context.run_id)
                if exec_res.ok and tool_cat == ToolCategory.READ
                else ()
            )

            # Reliability Guard: Never auto-retry ambiguous external effects without reconciliation
            ambiguous_check = tracker.check_ambiguous_effect(
                category=tool_cat,
                outcome=exec_res.outcome,
                error_code=exec_res.error_code,
            )
            if ambiguous_check is not None:
                if proposal.arguments.get("dry_run") is not True:
                    tracker.record_write_dispatch()
                step = build_trajectory_step(
                    run_id=obs.run_id,
                    incident_id=obs.incident_id,
                    step_index=step_index,
                    input_digest=input_digest,
                    reasoning_summary=parsed.reasoning_summary,
                    tool_name=proposal.tool_name,
                    arguments=proposal.arguments,
                    result_ref=None,
                    error=ambiguous_check.detail,
                    guard_trace=merge_guard_traces(
                        input_trace,
                        rechecked.guard_trace,
                        exec_res.guard_trace,
                        ambiguous_check.guard_trace,
                    ),
                    duration_ms=(end_mono - step_start_mono) * 1000.0,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    stop_reason=AgentStopReason.ESCALATION_REQUIRED.value,
                )
                new_usage = state.usage.with_step(
                    tool_calls_delta=1,
                    tokens_delta=step_tokens,
                    wall_clock_seconds=elapsed_end,
                    actions_delta=0 if proposal.arguments.get("dry_run") is True else 1,
                    plan_digest=plan_digest,
                )
                return AgentRunState(
                    context=state.context,
                    incident_id=state.incident_id,
                    autonomy_level=current_runtime.autonomy_level,
                    kill_switch_active=is_killed,
                    usage=new_usage,
                    trajectory=state.trajectory + (step,),
                    stop_reason=AgentStopReason.ESCALATION_REQUIRED,
                )

            actions_delta = 0
            if exec_res.ok:
                result_status = "ok"
                result_ref = (
                    exec_res.outcome.command_id
                    if exec_res.outcome is not None
                    else (read_refs[0] if read_refs else f"tool:{proposal.tool_name}:step-{step_index}")
                )
                error_text = None
                if tool_cat == ToolCategory.WRITE and proposal.arguments.get("dry_run") is not True:
                    tracker.record_write_dispatch()
                    actions_delta = 1
            elif exec_res.error_code in _REFUSAL_ERROR_CODES:
                result_status = "refused"
                result_ref = None
                error_text = f"{exec_res.error_code}: {exec_res.error_detail or 'refused'}"
            else:
                result_status = "failed"
                result_ref = None
                error_text = f"{exec_res.error_code or 'TOOL_FAILED'}: {exec_res.error_detail or 'failed'}"

            # Update runtime history and observation gaps from validated tool results ONLY
            excerpt = (
                _summarize_read_result(exec_res.value, current_runtime.run_context.run_id)
                if exec_res.ok and tool_cat == ToolCategory.READ
                else None
            )
            history.append(
                _format_step_result(
                    step_index,
                    proposal.tool_name,
                    result_status,
                    error_code=exec_res.error_code,
                    evidence_excerpt=excerpt,
                )
            )
            admitted_read_refs = read_refs if evidence_bundle is None else ()
            next_refs = tuple(dict.fromkeys((*obs.evidence_refs, *admitted_read_refs)))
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
            terminal_stop = (
                _TERMINAL_STOP_BY_ERROR.get(exec_res.error_code or "")
                if not exec_res.ok
                else None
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
                stop_reason=terminal_stop.value if terminal_stop is not None else None,
            )
            new_usage = state.usage.with_step(
                tool_calls_delta=1,
                tokens_delta=step_tokens,
                wall_clock_seconds=elapsed_end,
                actions_delta=actions_delta,
                plan_digest=plan_digest,
            )
            if terminal_stop is not None:
                return AgentRunState(
                    context=state.context,
                    incident_id=state.incident_id,
                    autonomy_level=(
                        AutonomyLevel.L0
                        if terminal_stop == AgentStopReason.KILL_SWITCH_ACTIVE
                        else current_runtime.autonomy_level
                    ),
                    kill_switch_active=(
                        True if terminal_stop == AgentStopReason.KILL_SWITCH_ACTIVE else is_killed
                    ),
                    usage=new_usage,
                    trajectory=state.trajectory + (step,),
                    stop_reason=terminal_stop,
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
