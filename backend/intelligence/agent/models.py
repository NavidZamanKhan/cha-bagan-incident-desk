"""Core immutable models and fail-closed state for the bounded agent loop."""

from dataclasses import dataclass, field
from enum import Enum

from backend.contracts import AutonomyLevel, HumanDecision, RunContext, TrajectoryStep


class ToolCategory(str, Enum):
    """Allowlisted tool categories aligned with agent configuration."""

    READ = "read"
    PROPOSE = "propose"
    WRITE = "write"


class AgentStopReason(str, Enum):
    """Explicit named stop reasons for bounded agent termination."""

    COMPLETED = "completed"
    KILL_SWITCH_ACTIVE = "kill_switch_active"
    AUTONOMY_RESTRICTED = "autonomy_restricted"
    BUDGET_EXHAUSTED = "budget_exhausted"
    TIMEOUT = "timeout"
    REPEATED_PLAN = "repeated_plan"
    GUARD_REFUSED = "guard_refused"
    MALFORMED_MODEL_OUTPUT = "malformed_model_output"
    INVALID_CONFIG = "invalid_config"
    ESCALATION_REQUIRED = "escalation_required"


@dataclass(frozen=True)
class WriteExecutionPolicy:
    """Single authoritative agent-side write-enablement policy (real remediation locked off)."""

    allow_write_dispatch: bool = False
    allow_real_remediation: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.allow_write_dispatch, bool):
            raise ValueError("allow_write_dispatch must be a boolean.")
        if not isinstance(self.allow_real_remediation, bool):
            raise ValueError("allow_real_remediation must be a boolean.")
        if self.allow_real_remediation:
            raise ValueError(
                "Real external remediation is disabled and cannot be enabled by agent policy."
            )


@dataclass(frozen=True)
class ApprovalCheckpoint:
    """Trusted backend-sourced human approval state bound to an exact action and policy version."""

    plan_version: int | None = None
    action_digest: str | None = None
    operation: str | None = None
    target: str | None = None
    policy_version: str | None = None
    kill_version: int | None = None
    requested_at: str | None = None
    decision: HumanDecision | None = None
    trusted_backend_source: str | None = None
    consumed_digests: frozenset[str] = frozenset()
    operator_taken_over: bool = False

    def __post_init__(self) -> None:
        if self.plan_version is not None and (
            isinstance(self.plan_version, bool)
            or not isinstance(self.plan_version, int)
            or self.plan_version <= 0
        ):
            raise ValueError("ApprovalCheckpoint.plan_version must be a positive integer.")
        if self.kill_version is not None and (
            isinstance(self.kill_version, bool)
            or not isinstance(self.kill_version, int)
            or self.kill_version < 0
        ):
            raise ValueError("ApprovalCheckpoint.kill_version must be a non-negative integer.")
        if not isinstance(self.operator_taken_over, bool):
            raise ValueError("ApprovalCheckpoint.operator_taken_over must be a boolean.")
        object.__setattr__(self, "consumed_digests", frozenset(self.consumed_digests))


@dataclass(frozen=True)
class BudgetUsage:
    """Immutable per-incident and hourly budget consumption counters."""

    steps: int = 0
    tool_calls: int = 0
    tokens: int = 0
    wall_clock_seconds: float = 0.0
    actions_this_hour: int = 0
    plan_digests: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.steps < 0 or self.tool_calls < 0 or self.tokens < 0 or self.actions_this_hour < 0:
            raise ValueError("BudgetUsage integer counters cannot be negative.")
        if self.wall_clock_seconds < 0.0:
            raise ValueError("BudgetUsage wall_clock_seconds cannot be negative.")
        object.__setattr__(self, "plan_digests", tuple(self.plan_digests))

    def with_step(
        self,
        *,
        tool_calls_delta: int = 0,
        tokens_delta: int = 0,
        wall_clock_seconds: float | None = None,
        actions_delta: int = 0,
        plan_digest: str | None = None,
    ) -> "BudgetUsage":
        """Return a new BudgetUsage incremented for one completed step."""
        new_digests = (
            self.plan_digests + (plan_digest,) if plan_digest is not None else self.plan_digests
        )
        return BudgetUsage(
            steps=self.steps + 1,
            tool_calls=self.tool_calls + tool_calls_delta,
            tokens=self.tokens + tokens_delta,
            wall_clock_seconds=(
                wall_clock_seconds if wall_clock_seconds is not None else self.wall_clock_seconds
            ),
            actions_this_hour=self.actions_this_hour + actions_delta,
            plan_digests=new_digests,
        )

    def identical_plan_count(self, digest: str) -> int:
        """Count how many times a plan digest has already appeared in this run."""
        return sum(1 for item in self.plan_digests if item == digest)


@dataclass(frozen=True)
class AgentRunState:
    """Immutable fail-closed agent execution state for a single incident run."""

    context: RunContext
    incident_id: str
    autonomy_level: AutonomyLevel = AutonomyLevel.L0
    kill_switch_active: bool = True
    usage: BudgetUsage = field(default_factory=BudgetUsage)
    trajectory: tuple[TrajectoryStep, ...] = ()
    stop_reason: AgentStopReason | None = None

    def __post_init__(self) -> None:
        if not self.incident_id or not self.incident_id.strip():
            raise ValueError("AgentRunState requires a non-empty incident_id.")
        object.__setattr__(self, "trajectory", tuple(self.trajectory))

    def effective_autonomy(self) -> AutonomyLevel:
        """Return L0 when kill_switch_active is True; otherwise configured level."""
        if self.kill_switch_active:
            return AutonomyLevel.L0
        return self.autonomy_level

    def with_step(
        self,
        step: TrajectoryStep,
        usage: BudgetUsage,
        stop_reason: AgentStopReason | None = None,
    ) -> "AgentRunState":
        """Return an updated immutable AgentRunState with an appended TrajectoryStep."""
        return AgentRunState(
            context=self.context,
            incident_id=self.incident_id,
            autonomy_level=self.autonomy_level,
            kill_switch_active=self.kill_switch_active,
            usage=usage,
            trajectory=self.trajectory + (step,),
            stop_reason=stop_reason,
        )
