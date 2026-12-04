"""Per-incident and platform-wide budget, timeout, and reliability controls.

Pure core module (Python stdlib + backend.contracts + sibling agent modules).

Design invariants:
- Physical monotonic time (`Clock.monotonic_elapsed()`) strictly governs wall-clock
  deadlines and the supplementary 1-hour action sliding window, independent of
  simulated incident event time.
- Local hourly action counts (`PlatformActionWindow`) are supplementary safeguards
  only; Sakib's durable, transactional backend action admission remains authoritative
  across processes and concurrent incidents.
- Missing or invalid authoritative quota metadata (`SafetySnapshot.recent_action_count_1h`)
  fails closed for write actions.
- Unknown LLM token usage (`None`) is never silently treated as zero; a conservative
  byte-derived upper bound is charged against `max_tokens` while preserving honest
  `None` token fields in `TrajectoryStep`.
- Ambiguous external write outcomes (`ReceiptStatus.UNKNOWN` or uncertain errors)
  halt immediately for human reconciliation and are never automatically retried,
  even when the action is nominally idempotent.
"""

from collections.abc import Mapping
from dataclasses import dataclass
import json
import math
from typing import Any

from backend.contracts import (
    AgentBudget,
    Clock,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    Outcome,
    RawModelReply,
    ReceiptStatus,
    SafetySnapshot,
    canonical_payload_digest,
)
from backend.intelligence.agent.models import AgentStopReason, BudgetUsage, ToolCategory
from backend.intelligence.agent.trajectory import redact_text

HOUR_WINDOW_SECONDS = 3600.0
BYTES_PER_CONSERVATIVE_TOKEN = 1
CONSERVATIVE_INPUT_OVERHEAD_TOKENS = 256

# Deterministic offline adapters that invoke no LLM (token meter is genuinely N/A)
_NON_LLM_ADAPTERS: frozenset[str] = frozenset({"rules", "llm:fallback:rules", "llm:degraded"})

AMBIGUOUS_EFFECT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "UNCERTAIN_OUTCOME",
        "AMBIGUOUS_EFFECT",
        "EFFECT_STATUS_UNKNOWN",
        "RECONCILIATION_REQUIRED",
        "TIMEOUT_UNCERTAIN",
        "PROVIDER_TIMEOUT",
    }
)


def _budget_guard(
    guard_id: str,
    outcome: GuardOutcome,
    reason_code: str,
    message: str,
) -> GuardTrace:
    return GuardTrace(
        guards=(
            GuardEntry(
                guard_id=guard_id,
                outcome=outcome,
                reason_code=reason_code,
                message=redact_text(message) or "",
            ),
        ),
        effective_decision=outcome,
    )


def estimate_conservative_tokens(text: str) -> int:
    """Return a guaranteed byte-level upper-bound token estimate (>= 1) for unmetered text.

    Byte-level BPE tokenizers emit at most 1 token per UTF-8 byte in the worst case
    (dense punctuation, base64, or multi-byte Unicode).
    """
    encoded_len = len(text.encode("utf-8", errors="replace"))
    return max(1, math.ceil(encoded_len / BYTES_PER_CONSERVATIVE_TOKEN))


def compute_step_token_charge(
    reply: RawModelReply,
    *,
    input_chars_estimate: int,
) -> tuple[int | None, bool, str | None]:
    """Compute conservative token charge for budget enforcement without mutating raw usage.

    Returns (tokens_charged, was_estimated, error_detail).
    Never silently treats unknown LLM token usage as zero.
    """
    in_tok = reply.usage.input_tokens
    out_tok = reply.usage.output_tokens

    if in_tok is not None and (isinstance(in_tok, bool) or not isinstance(in_tok, int) or in_tok < 0):
        return None, False, f"Invalid negative or non-integer input_tokens: {in_tok!r}."
    if out_tok is not None and (
        isinstance(out_tok, bool) or not isinstance(out_tok, int) or out_tok < 0
    ):
        return None, False, f"Invalid negative or non-integer output_tokens: {out_tok!r}."

    # Offline deterministic rules / degraded stop replies invoke no LLM
    if reply.adapter in _NON_LLM_ADAPTERS and in_tok is None and out_tok is None:
        return 0, False, None

    estimated = False
    if in_tok is None:
        estimated = True
        charged_in = (
            CONSERVATIVE_INPUT_OVERHEAD_TOKENS
            + max(1, math.ceil(max(1, input_chars_estimate) / BYTES_PER_CONSERVATIVE_TOKEN))
        )
    else:
        charged_in = in_tok

    if out_tok is None:
        estimated = True
        raw_str = reply.raw_text if isinstance(reply.raw_text, str) else ""
        charged_out = estimate_conservative_tokens(raw_str)
    else:
        charged_out = out_tok

    return charged_in + charged_out, estimated, None


def compute_plan_digest(tool_name: str, category: ToolCategory, arguments: Mapping[str, Any]) -> str | None:
    """Compute canonical digest for repeated-plan detection on plan & write proposals."""
    if tool_name == "propose_plan":
        return canonical_payload_digest({"tool_name": tool_name, "arguments": dict(arguments)})
    if category == ToolCategory.WRITE:
        # Exclude idempotency_key so regenerating a key cannot mask a repeated identical write plan
        normalized = {k: v for k, v in arguments.items() if k != "idempotency_key"}
        return canonical_payload_digest({"tool_name": tool_name, "arguments": normalized})
    return None


@dataclass(frozen=True)
class BudgetCheckResult:
    """Structured result of a pre-reasoning, post-reasoning, or pre-dispatch budget check."""

    exceeded: bool
    stop_reason: AgentStopReason | None = None
    reason_code: str = "BUDGET_OK"
    guard_trace: GuardTrace | None = None
    remaining_wall_clock_s: float = 0.0
    plan_digest: str | None = None
    detail: str = ""


class PlatformActionWindow:
    """Supplementary in-process rolling 1-hour physical-clock counter for dispatched writes.

    NOTE: This local counter is a supplementary safeguard only. Sakib's durable,
    transactional backend action admission remains authoritative across multiple
    processes and concurrent incidents.
    """

    def __init__(self, window_seconds: float = HOUR_WINDOW_SECONDS) -> None:
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0.")
        self._window_seconds = float(window_seconds)
        self._timestamps: list[float] = []

    def _prune(self, now_mono: float) -> None:
        cutoff = now_mono - self._window_seconds
        self._timestamps = [ts for ts in self._timestamps if ts > cutoff]

    def local_count(self, now_mono: float) -> int:
        """Return count of locally dispatched writes inside the physical rolling window."""
        self._prune(now_mono)
        return len(self._timestamps)

    def record(self, now_mono: float) -> None:
        """Record a locally dispatched write at physical monotonic timestamp now_mono."""
        self._prune(now_mono)
        self._timestamps.append(float(now_mono))


class BudgetTracker:
    """Physical-clock budget, timeout, hourly-quota, and ambiguous-effect reliability tracker."""

    def __init__(
        self,
        budgets: AgentBudget,
        clock: Clock,
        *,
        platform_window: PlatformActionWindow | None = None,
    ) -> None:
        self._budgets = budgets
        self._clock = clock
        self._start_mono = float(clock.monotonic_elapsed())
        self._platform_window = platform_window or PlatformActionWindow()
        self._estimated_tokens_total = 0
        self._estimated_token_steps = 0
        self._ambiguous_effect_halted = False

    @property
    def budgets(self) -> AgentBudget:
        return self._budgets

    @property
    def estimated_tokens_total(self) -> int:
        """Total conservative tokens charged on steps with unknown LLM token usage."""
        return self._estimated_tokens_total

    @property
    def estimated_token_steps(self) -> int:
        """Count of steps where unknown LLM token usage required conservative estimation."""
        return self._estimated_token_steps

    def elapsed_seconds(self) -> float:
        """Physical monotonic seconds elapsed since run start."""
        return max(0.0, float(self._clock.monotonic_elapsed()) - self._start_mono)

    def remaining_wall_clock_seconds(self) -> float:
        """Remaining physical monotonic wall-clock budget in seconds (>= 0.0)."""
        return max(0.0, float(self._budgets.max_wall_clock_seconds) - self.elapsed_seconds())

    def record_estimated_tokens(self, tokens: int) -> None:
        """Track conservatively estimated tokens for audit/telemetry."""
        if tokens > 0:
            self._estimated_tokens_total += tokens
            self._estimated_token_steps += 1

    def record_write_dispatch(self) -> None:
        """Record a non-dry-run write dispatch in the supplementary local 1-hour window."""
        self._platform_window.record(float(self._clock.monotonic_elapsed()))

    def effective_actions_1h(
        self, safety_snapshot: SafetySnapshot | None
    ) -> tuple[int | None, str | None, str | None]:
        """Resolve effective 1h action count from authoritative snapshot + local safeguard.

        Returns (effective_count, error_code, error_detail).
        Fails closed when authoritative quota info is missing or invalid.
        """
        if safety_snapshot is None:
            return (
                None,
                "SAFETY_SNAPSHOT_MISSING",
                "SAFETY_SNAPSHOT_MISSING: Authoritative SafetySnapshot quota information is missing; failing closed.",
            )
        snap_count = safety_snapshot.recent_action_count_1h
        if isinstance(snap_count, bool) or not isinstance(snap_count, int) or snap_count < 0:
            return (
                None,
                "ACTION_QUOTA_UNAVAILABLE",
                f"ACTION_QUOTA_UNAVAILABLE: Authoritative SafetySnapshot.recent_action_count_1h is invalid ({snap_count!r}); failing closed.",
            )
        local_count = self._platform_window.local_count(float(self._clock.monotonic_elapsed()))
        return max(snap_count, local_count), None, None

    def check_pre_reasoning(self, usage: BudgetUsage) -> BudgetCheckResult:
        """Check physical wall-clock, step, and token limits before calling Reasoning."""
        remaining = self.remaining_wall_clock_seconds()
        if remaining <= 0.0:
            msg = (
                f"Physical wall-clock budget exhausted ({self.elapsed_seconds():.2f}s >= "
                f"{self._budgets.max_wall_clock_seconds}s); escalating."
            )
            return BudgetCheckResult(
                exceeded=True,
                stop_reason=AgentStopReason.TIMEOUT,
                reason_code="WALL_CLOCK_TIMEOUT",
                guard_trace=_budget_guard("budget_guard", GuardOutcome.HOLD, "WALL_CLOCK_TIMEOUT", msg),
                remaining_wall_clock_s=0.0,
                detail=msg,
            )

        if usage.steps >= self._budgets.max_agent_steps:
            msg = f"Maximum agent step budget reached ({usage.steps}/{self._budgets.max_agent_steps}); escalating."
            return BudgetCheckResult(
                exceeded=True,
                stop_reason=AgentStopReason.BUDGET_EXHAUSTED,
                reason_code="MAX_AGENT_STEPS",
                guard_trace=_budget_guard("budget_guard", GuardOutcome.HOLD, "MAX_AGENT_STEPS", msg),
                remaining_wall_clock_s=remaining,
                detail=msg,
            )

        if usage.tokens >= self._budgets.max_tokens:
            msg = f"Maximum token budget reached ({usage.tokens}/{self._budgets.max_tokens}); escalating."
            return BudgetCheckResult(
                exceeded=True,
                stop_reason=AgentStopReason.BUDGET_EXHAUSTED,
                reason_code="MAX_TOKENS",
                guard_trace=_budget_guard("budget_guard", GuardOutcome.HOLD, "MAX_TOKENS", msg),
                remaining_wall_clock_s=remaining,
                detail=msg,
            )

        return BudgetCheckResult(exceeded=False, remaining_wall_clock_s=remaining)

    def check_post_reasoning(
        self,
        usage: BudgetUsage,
        *,
        pending_tokens: int,
        token_error: str | None = None,
    ) -> BudgetCheckResult:
        """Check physical wall-clock and token budget immediately after Reasoning returns."""
        remaining = self.remaining_wall_clock_seconds()
        if token_error is not None:
            return BudgetCheckResult(
                exceeded=True,
                stop_reason=AgentStopReason.BUDGET_EXHAUSTED,
                reason_code="INVALID_TOKEN_USAGE",
                guard_trace=_budget_guard("budget_guard", GuardOutcome.REFUSE, "INVALID_TOKEN_USAGE", token_error),
                remaining_wall_clock_s=remaining,
                detail=token_error,
            )

        if remaining <= 0.0:
            msg = (
                f"Physical wall-clock budget exhausted during reasoning ({self.elapsed_seconds():.2f}s >= "
                f"{self._budgets.max_wall_clock_seconds}s); halting before tool dispatch."
            )
            return BudgetCheckResult(
                exceeded=True,
                stop_reason=AgentStopReason.TIMEOUT,
                reason_code="WALL_CLOCK_TIMEOUT",
                guard_trace=_budget_guard("budget_guard", GuardOutcome.HOLD, "WALL_CLOCK_TIMEOUT", msg),
                remaining_wall_clock_s=0.0,
                detail=msg,
            )

        if usage.tokens + pending_tokens > self._budgets.max_tokens:
            msg = (
                f"Token budget exceeded ({usage.tokens + pending_tokens} > {self._budgets.max_tokens}); "
                "halting before tool dispatch."
            )
            return BudgetCheckResult(
                exceeded=True,
                stop_reason=AgentStopReason.BUDGET_EXHAUSTED,
                reason_code="MAX_TOKENS",
                guard_trace=_budget_guard("budget_guard", GuardOutcome.HOLD, "MAX_TOKENS", msg),
                remaining_wall_clock_s=remaining,
                detail=msg,
            )

        return BudgetCheckResult(exceeded=False, remaining_wall_clock_s=remaining)

    def check_pre_dispatch(
        self,
        usage: BudgetUsage,
        *,
        tool_name: str,
        category: ToolCategory,
        arguments: Mapping[str, Any],
        pending_tokens: int,
        safety_snapshot: SafetySnapshot | None,
    ) -> BudgetCheckResult:
        """Check all execution budgets, identical plans, and hourly write quotas before dispatch."""
        remaining = self.remaining_wall_clock_seconds()
        if remaining <= 0.0:
            msg = (
                f"Physical wall-clock budget exhausted before tool dispatch ({self.elapsed_seconds():.2f}s >= "
                f"{self._budgets.max_wall_clock_seconds}s)."
            )
            return BudgetCheckResult(
                exceeded=True,
                stop_reason=AgentStopReason.TIMEOUT,
                reason_code="WALL_CLOCK_TIMEOUT",
                guard_trace=_budget_guard("budget_guard", GuardOutcome.HOLD, "WALL_CLOCK_TIMEOUT", msg),
                remaining_wall_clock_s=0.0,
                detail=msg,
            )

        if usage.tool_calls >= self._budgets.max_tool_calls:
            msg = f"Maximum tool call budget reached ({usage.tool_calls}/{self._budgets.max_tool_calls})."
            return BudgetCheckResult(
                exceeded=True,
                stop_reason=AgentStopReason.BUDGET_EXHAUSTED,
                reason_code="MAX_TOOL_CALLS",
                guard_trace=_budget_guard("budget_guard", GuardOutcome.HOLD, "MAX_TOOL_CALLS", msg),
                remaining_wall_clock_s=remaining,
                detail=msg,
            )

        if usage.tokens + pending_tokens > self._budgets.max_tokens:
            msg = f"Token budget exceeded before dispatch ({usage.tokens + pending_tokens} > {self._budgets.max_tokens})."
            return BudgetCheckResult(
                exceeded=True,
                stop_reason=AgentStopReason.BUDGET_EXHAUSTED,
                reason_code="MAX_TOKENS",
                guard_trace=_budget_guard("budget_guard", GuardOutcome.HOLD, "MAX_TOKENS", msg),
                remaining_wall_clock_s=remaining,
                detail=msg,
            )

        plan_digest = compute_plan_digest(tool_name, category, arguments)
        if (
            plan_digest is not None
            and usage.identical_plan_count(plan_digest) + 1 >= self._budgets.max_identical_plans
        ):
            msg = (
                f"Identical plan/action repeated ({usage.identical_plan_count(plan_digest) + 1} >= "
                f"{self._budgets.max_identical_plans}); halting loop and escalating."
            )
            return BudgetCheckResult(
                exceeded=True,
                stop_reason=AgentStopReason.REPEATED_PLAN,
                reason_code="REPEATED_PLAN",
                guard_trace=_budget_guard("repeated_plan", GuardOutcome.REFUSE, "REPEATED_PLAN", msg),
                remaining_wall_clock_s=remaining,
                plan_digest=plan_digest,
                detail=msg,
            )

        if category == ToolCategory.WRITE:
            if self._ambiguous_effect_halted:
                msg = "Prior external write had an ambiguous outcome; reconciliation required before further writes."
                return BudgetCheckResult(
                    exceeded=True,
                    stop_reason=AgentStopReason.ESCALATION_REQUIRED,
                    reason_code="AMBIGUOUS_EFFECT_RECONCILIATION_REQUIRED",
                    guard_trace=_budget_guard(
                        "reliability_guard",
                        GuardOutcome.HOLD,
                        "AMBIGUOUS_EFFECT_RECONCILIATION_REQUIRED",
                        msg,
                    ),
                    remaining_wall_clock_s=remaining,
                    plan_digest=plan_digest,
                    detail=msg,
                )

            is_dry_run = arguments.get("dry_run") is True
            if not is_dry_run:
                effective_1h, quota_code, quota_err = self.effective_actions_1h(safety_snapshot)
                if quota_err is not None or effective_1h is None:
                    code = quota_code or "ACTION_QUOTA_UNAVAILABLE"
                    msg = quota_err or "Authoritative hourly action quota unavailable; failing closed."
                    return BudgetCheckResult(
                        exceeded=True,
                        stop_reason=AgentStopReason.GUARD_REFUSED,
                        reason_code=code,
                        guard_trace=_budget_guard("budget_guard", GuardOutcome.REFUSE, code, msg),
                        remaining_wall_clock_s=remaining,
                        plan_digest=plan_digest,
                        detail=msg,
                    )
                if effective_1h >= self._budgets.max_actions_per_hour:
                    msg = (
                        f"Hourly action limit reached ({effective_1h}/{self._budgets.max_actions_per_hour}); "
                        "halting before write dispatch (backend admission remains authoritative)."
                    )
                    return BudgetCheckResult(
                        exceeded=True,
                        stop_reason=AgentStopReason.BUDGET_EXHAUSTED,
                        reason_code="ACTION_RATE_LIMIT_EXCEEDED",
                        guard_trace=_budget_guard(
                            "budget_guard", GuardOutcome.REFUSE, "ACTION_RATE_LIMIT_EXCEEDED", msg
                        ),
                        remaining_wall_clock_s=remaining,
                        plan_digest=plan_digest,
                        detail=msg,
                    )

        return BudgetCheckResult(
            exceeded=False,
            remaining_wall_clock_s=remaining,
            plan_digest=plan_digest,
        )

    def check_ambiguous_effect(
        self,
        *,
        category: ToolCategory,
        outcome: Outcome | None,
        error_code: str | None,
    ) -> BudgetCheckResult | None:
        """Detect ambiguous external write outcomes (never auto-retry without reconciliation).

        Applies to ALL write actions, including nominally idempotent ones.
        """
        if category != ToolCategory.WRITE:
            return None

        ambiguous = False
        if outcome is not None:
            if outcome.status == ReceiptStatus.UNKNOWN:
                ambiguous = True
            elif outcome.receipt is not None and outcome.receipt.status == ReceiptStatus.UNKNOWN:
                ambiguous = True
        if error_code in AMBIGUOUS_EFFECT_ERROR_CODES:
            ambiguous = True

        if not ambiguous:
            return None

        self._ambiguous_effect_halted = True
        msg = (
            "External write returned an ambiguous/UNKNOWN outcome; halting immediately for "
            "reconciliation and human review (automatic retry is disabled even for idempotent actions)."
        )
        return BudgetCheckResult(
            exceeded=True,
            stop_reason=AgentStopReason.ESCALATION_REQUIRED,
            reason_code="AMBIGUOUS_EFFECT_RECONCILIATION_REQUIRED",
            guard_trace=_budget_guard(
                "reliability_guard",
                GuardOutcome.HOLD,
                "AMBIGUOUS_EFFECT_RECONCILIATION_REQUIRED",
                msg,
            ),
            remaining_wall_clock_s=self.remaining_wall_clock_seconds(),
            detail=msg,
        )


def estimate_input_payload_chars(summary: str, gaps: tuple[str, ...], history: tuple[str, ...]) -> int:
    """Return UTF-8 byte length of input payload sent to Reasoning for conservative token upper bound."""
    serialized = json.dumps(
        {"summary": summary, "gaps": list(gaps), "history": list(history)},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return len(serialized.encode("utf-8", errors="replace"))
