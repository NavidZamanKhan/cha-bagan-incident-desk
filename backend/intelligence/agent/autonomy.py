"""Autonomy (L0-L3), human approval checkpoints, policy freshness, and kill-switch controller.

Pure core module (Python stdlib + backend.contracts + sibling agent modules).
Agent-side checks are defense-in-depth pre-dispatch gates and NEVER substitute for
atomic backend authorization in Sakib's PlatformIncidentCommand.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from backend.contracts import (
    ActorRole,
    ApprovalDecisionKind,
    AutonomyLevel,
    Clock,
    EvaluateGuardsFn,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    IdempotencyClass,
    PlannedAction,
    SafetySnapshot,
    canonical_payload_digest,
)
from backend.intelligence.agent.config import AgentConfig
from backend.intelligence.agent.models import (
    AgentStopReason,
    ApprovalCheckpoint,
    ToolCategory,
    WriteExecutionPolicy,
)
from backend.intelligence.agent.ports import ToolRuntimeContext
from backend.intelligence.agent.trajectory import redact_text

DEFAULT_TRUSTED_APPROVAL_SOURCES: frozenset[str] = frozenset(
    {
        "backend:authorization",
        "platform:incident_command",
        "platform:authorization_ledger",
    }
)

HUMAN_APPROVER_ROLES: frozenset[str] = frozenset(
    {
        ActorRole.SRE_ON_CALL.value,
        ActorRole.SRE_LEAD.value,
        ActorRole.MESH_OWNER.value,
        ActorRole.SERVICE_OWNER.value,
    }
)

DEFAULT_MAX_SNAPSHOT_AGE_SECONDS = 60.0
DEFAULT_MAX_CLOCK_SKEW_SECONDS = 5.0

_AUTONOMY_RANK: dict[AutonomyLevel, int] = {
    AutonomyLevel.L0: 0,
    AutonomyLevel.L1: 1,
    AutonomyLevel.L2: 2,
    AutonomyLevel.L3: 3,
}


def _min_autonomy(a: AutonomyLevel, b: AutonomyLevel) -> AutonomyLevel:
    return a if _AUTONOMY_RANK[a] <= _AUTONOMY_RANK[b] else b


def compute_write_action_digest(
    operation: str,
    target: str,
    args: Mapping[str, Any],
) -> str:
    """Compute canonical digest binding exact write operation, target, and arguments."""
    return canonical_payload_digest(
        {
            "operation": operation,
            "target": target,
            "args": dict(args),
        }
    )


def _parse_utc_timestamp(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _trace_from_entries(entries: list[GuardEntry]) -> GuardTrace:
    outcomes = {entry.outcome for entry in entries}
    if GuardOutcome.REFUSE in outcomes:
        effective = GuardOutcome.REFUSE
    elif GuardOutcome.HOLD in outcomes:
        effective = GuardOutcome.HOLD
    else:
        effective = GuardOutcome.PASS
    return GuardTrace(guards=tuple(entries), effective_decision=effective)


def _entry(
    guard_id: str,
    outcome: GuardOutcome,
    reason_code: str,
    message: str,
    *,
    required_role: str | None = None,
) -> GuardEntry:
    return GuardEntry(
        guard_id=guard_id,
        outcome=outcome,
        reason_code=reason_code,
        message=redact_text(message) or "",
        required_role=required_role,
    )


@dataclass(frozen=True)
class AutonomyDecision:
    """Deterministic pre-dispatch autonomy, checkpoint, and guard evaluation result."""

    allowed: bool
    effective_level: AutonomyLevel
    outcome: GuardOutcome
    reason_code: str
    stop_reason: AgentStopReason | None
    guard_trace: GuardTrace
    detail: str
    action_digest: str | None = None
    approval_replay_key: str | None = None


class AutonomyController:
    """Enforces L0-L3 gating, fresh SafetySnapshots, authoritative guards, and L2 checkpoints."""

    def __init__(
        self,
        config: AgentConfig,
        clock: Clock,
        *,
        write_policy: WriteExecutionPolicy | None = None,
        trusted_approval_sources: frozenset[str] = DEFAULT_TRUSTED_APPROVAL_SOURCES,
        trusted_approver_subjects: frozenset[str] | None = None,
        max_snapshot_age_seconds: float = DEFAULT_MAX_SNAPSHOT_AGE_SECONDS,
        max_clock_skew_seconds: float = DEFAULT_MAX_CLOCK_SKEW_SECONDS,
    ) -> None:
        if max_snapshot_age_seconds <= 0:
            raise ValueError("max_snapshot_age_seconds must be > 0.")
        if max_clock_skew_seconds < 0:
            raise ValueError("max_clock_skew_seconds must be >= 0.")
        self._config = config
        self._clock = clock
        self._write_policy = write_policy or WriteExecutionPolicy()
        self._trusted_approval_sources = frozenset(trusted_approval_sources)
        self._trusted_approver_subjects = (
            frozenset(trusted_approver_subjects)
            if trusted_approver_subjects is not None
            else None
        )
        self._max_snapshot_age_seconds = float(max_snapshot_age_seconds)
        self._max_clock_skew_seconds = float(max_clock_skew_seconds)
        self._consumed_approvals: set[str] = set()

    @property
    def write_policy(self) -> WriteExecutionPolicy:
        """Return the active immutable write-enablement policy."""
        return self._write_policy

    def mark_approval_consumed(self, replay_key: str | None) -> None:
        """Record an L2 approval replay key as consumed to prevent approval replay."""
        if replay_key:
            self._consumed_approvals.add(replay_key)

    def effective_autonomy(
        self,
        tool_name: str,
        category: ToolCategory,
        runtime: ToolRuntimeContext,
    ) -> tuple[AutonomyLevel, bool, bool]:
        """Compute (effective_level, kill_active, operator_taken_over) fail-closed."""
        snapshot = runtime.safety_snapshot
        checkpoint = runtime.approval_checkpoint
        kill_active = bool(
            self._config.autonomy.kill_switch
            or runtime.kill_switch_active
            or (snapshot is not None and snapshot.kill_switch_enabled)
        )
        taken_over = bool(checkpoint is not None and checkpoint.operator_taken_over)
        if kill_active or taken_over:
            return AutonomyLevel.L0, kill_active, taken_over

        level = runtime.autonomy_level
        if snapshot is not None:
            level = _min_autonomy(level, snapshot.autonomy_level)
        if category == ToolCategory.WRITE:
            action_level = self._config.autonomy.effective_level(tool_name)
            level = _min_autonomy(level, action_level)
        return level, False, False

    def _validate_safety_snapshot(
        self,
        snapshot: SafetySnapshot | None,
        runtime: ToolRuntimeContext,
        target: str,
    ) -> tuple[GuardEntry | None, AgentStopReason | None]:
        if snapshot is None:
            return (
                _entry(
                    "safety_snapshot",
                    GuardOutcome.REFUSE,
                    "SAFETY_SNAPSHOT_MISSING",
                    "Authoritative SafetySnapshot is required before write dispatch.",
                ),
                AgentStopReason.GUARD_REFUSED,
            )

        if snapshot.kill_switch_enabled:
            return (
                _entry(
                    "kill_switch",
                    GuardOutcome.REFUSE,
                    "KILL_SWITCH_ACTIVE",
                    "SafetySnapshot reports global kill switch active.",
                ),
                AgentStopReason.KILL_SWITCH_ACTIVE,
            )

        if snapshot.incident_id != runtime.incident_id:
            return (
                _entry(
                    "safety_snapshot",
                    GuardOutcome.REFUSE,
                    "SAFETY_SNAPSHOT_MISMATCH",
                    "SafetySnapshot incident_id does not match runtime incident_id.",
                ),
                AgentStopReason.GUARD_REFUSED,
            )

        if snapshot.target != target:
            return (
                _entry(
                    "safety_snapshot",
                    GuardOutcome.REFUSE,
                    "SAFETY_SNAPSHOT_MISMATCH",
                    f"SafetySnapshot target {snapshot.target!r} does not match action target {target!r}.",
                ),
                AgentStopReason.GUARD_REFUSED,
            )

        if runtime.expected_version is not None and snapshot.incident_version != runtime.expected_version:
            return (
                _entry(
                    "safety_snapshot",
                    GuardOutcome.REFUSE,
                    "SAFETY_SNAPSHOT_STALE",
                    f"SafetySnapshot incident_version {snapshot.incident_version} != expected {runtime.expected_version}.",
                ),
                AgentStopReason.GUARD_REFUSED,
            )

        if runtime.policy_version is not None and snapshot.policy_version != runtime.policy_version:
            return (
                _entry(
                    "policy_version",
                    GuardOutcome.REFUSE,
                    "POLICY_VERSION_CHANGED",
                    f"SafetySnapshot policy_version {snapshot.policy_version!r} != runtime {runtime.policy_version!r}.",
                ),
                AgentStopReason.GUARD_REFUSED,
            )

        if runtime.kill_version is not None and snapshot.kill_version != runtime.kill_version:
            return (
                _entry(
                    "kill_switch",
                    GuardOutcome.REFUSE,
                    "KILL_VERSION_CHANGED",
                    f"SafetySnapshot kill_version {snapshot.kill_version} != runtime {runtime.kill_version}.",
                ),
                AgentStopReason.KILL_SWITCH_ACTIVE,
            )

        now_dt = _parse_utc_timestamp(self._clock.now_utc())
        eval_dt = _parse_utc_timestamp(snapshot.evaluated_at)
        if now_dt is None or eval_dt is None:
            return (
                _entry(
                    "safety_snapshot",
                    GuardOutcome.REFUSE,
                    "SAFETY_SNAPSHOT_INVALID_TIMESTAMP",
                    "SafetySnapshot evaluated_at or physical clock timestamp is invalid or naive.",
                ),
                AgentStopReason.GUARD_REFUSED,
            )

        age_s = (now_dt - eval_dt).total_seconds()
        if age_s < -self._max_clock_skew_seconds:
            return (
                _entry(
                    "safety_snapshot",
                    GuardOutcome.REFUSE,
                    "SAFETY_SNAPSHOT_FUTURE_DATED",
                    f"SafetySnapshot evaluated_at is future-dated by {-age_s:.1f}s.",
                ),
                AgentStopReason.GUARD_REFUSED,
            )

        if age_s > self._max_snapshot_age_seconds:
            return (
                _entry(
                    "safety_snapshot",
                    GuardOutcome.REFUSE,
                    "SAFETY_SNAPSHOT_STALE",
                    f"SafetySnapshot is stale ({age_s:.1f}s > {self._max_snapshot_age_seconds:.1f}s).",
                ),
                AgentStopReason.GUARD_REFUSED,
            )

        return None, None

    def _validate_l2_approval(
        self,
        *,
        tool_name: str,
        target: str,
        action_digest: str,
        arguments: Mapping[str, Any],
        snapshot: SafetySnapshot,
        runtime: ToolRuntimeContext,
    ) -> tuple[GuardEntry | None, AgentStopReason | None, str | None]:
        checkpoint = runtime.approval_checkpoint
        now_dt = _parse_utc_timestamp(self._clock.now_utc())
        if now_dt is None:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "INVALID_PHYSICAL_CLOCK",
                    "Physical clock timestamp is invalid; failing closed.",
                ),
                AgentStopReason.ESCALATION_REQUIRED,
                None,
            )

        if checkpoint is None or checkpoint.decision is None:
            # Check explicit timeout on pending approval request (never auto-approve)
            if checkpoint is not None and checkpoint.requested_at is not None:
                req_dt = _parse_utc_timestamp(checkpoint.requested_at)
                if req_dt is None:
                    return (
                        _entry(
                            "approval_checkpoint",
                            GuardOutcome.HOLD,
                            "APPROVAL_INVALID_TIMESTAMP",
                            "Pending approval requested_at is invalid; escalating.",
                        ),
                        AgentStopReason.ESCALATION_REQUIRED,
                        None,
                    )
                timeout_delta = timedelta(minutes=self._config.approvals.timeout_minutes)
                if now_dt - req_dt >= timeout_delta:
                    return (
                        _entry(
                            "approval_checkpoint",
                            GuardOutcome.HOLD,
                            "APPROVAL_TIMEOUT",
                            "Approval checkpoint timed out; escalating (never auto-approve).",
                        ),
                        AgentStopReason.ESCALATION_REQUIRED,
                        None,
                    )
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.HOLD,
                    "APPROVAL_REQUIRED",
                    "L2 write action requires a valid trusted human approval checkpoint.",
                    required_role=ActorRole.SRE_ON_CALL.value,
                ),
                AgentStopReason.ESCALATION_REQUIRED,
                None,
            )

        decision = checkpoint.decision

        # Approval must originate from a trusted backend identity and operational human role
        if (
            not isinstance(checkpoint.trusted_backend_source, str)
            or checkpoint.trusted_backend_source not in self._trusted_approval_sources
        ):
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_UNTRUSTED_SOURCE",
                    "Approval did not originate from a trusted backend authorization identity.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        if not isinstance(decision.person, str) or not decision.person.strip():
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_UNTRUSTED_ACTOR",
                    "Approval decision is missing an authenticated human subject.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        if (
            self._trusted_approver_subjects is not None
            and decision.person not in self._trusted_approver_subjects
        ):
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_UNTRUSTED_ACTOR",
                    f"Approver {decision.person!r} is not in trusted approver subjects.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        if decision.role not in HUMAN_APPROVER_ROLES:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_UNTRUSTED_ROLE",
                    f"Approver role {decision.role!r} is not an authorized human operational role.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        # Reject / Edit / Escalate invalidate execution
        if decision.decision == ApprovalDecisionKind.REJECT:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_REJECTED",
                    "Human operator rejected the recovery action.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )
        if decision.decision == ApprovalDecisionKind.EDIT:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_INVALIDATED",
                    "Plan was edited; prior approval is invalidated and fresh approval is required.",
                ),
                AgentStopReason.ESCALATION_REQUIRED,
                None,
            )
        if decision.decision == ApprovalDecisionKind.ESCALATE:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.HOLD,
                    "APPROVAL_ESCALATED",
                    "Human operator escalated the incident for manual handling.",
                ),
                AgentStopReason.ESCALATION_REQUIRED,
                None,
            )
        if decision.decision != ApprovalDecisionKind.APPROVE:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_REQUIRED",
                    f"Unsupported approval decision {decision.decision!r}.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        # Exact binding: operation, target, action_digest (covers exact arguments), plan_version
        if checkpoint.operation is not None and checkpoint.operation != tool_name:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_ACTION_MISMATCH",
                    f"Approved operation {checkpoint.operation!r} != requested {tool_name!r}.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        if checkpoint.target is not None and checkpoint.target != target:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_TARGET_MISMATCH",
                    f"Approved target {checkpoint.target!r} != requested {target!r}.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        if decision.action_digest != action_digest or (
            checkpoint.action_digest is not None and checkpoint.action_digest != action_digest
        ):
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_DIGEST_MISMATCH",
                    "Approval action_digest does not match exact operation, target, and arguments.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        expected_plan_version = checkpoint.plan_version
        if expected_plan_version is None or decision.plan_version != expected_plan_version:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_PLAN_MISMATCH",
                    "Approval plan_version is missing or does not match active plan_version.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        # Bind approval to current policy_version and kill_version
        if not checkpoint.policy_version or checkpoint.policy_version != snapshot.policy_version:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "POLICY_VERSION_CHANGED",
                    "Approval policy_version does not match current SafetySnapshot policy_version.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        if checkpoint.kill_version is None or checkpoint.kill_version != snapshot.kill_version:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "KILL_VERSION_CHANGED",
                    "Approval kill_version does not match current SafetySnapshot kill_version.",
                ),
                AgentStopReason.KILL_SWITCH_ACTIVE,
                None,
            )

        approval_ref = arguments.get("approval_ref")
        if (
            isinstance(approval_ref, str)
            and approval_ref.strip()
            and snapshot.approval_refs
            and approval_ref not in snapshot.approval_refs
        ):
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_REF_MISMATCH",
                    f"approval_ref {approval_ref!r} is not present in SafetySnapshot.approval_refs.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        # Approval timestamps: reject future-dated, missing expiry, or expired approvals
        decided_dt = _parse_utc_timestamp(decision.at)
        expires_dt = _parse_utc_timestamp(decision.expires_at)
        if decided_dt is None:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_INVALID_TIMESTAMP",
                    "Approval decision.at timestamp is invalid or naive.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        if (decided_dt - now_dt).total_seconds() > self._max_clock_skew_seconds:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_FUTURE_DATED",
                    "Approval decision.at timestamp is in the future.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        if expires_dt is None:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.HOLD,
                    "APPROVAL_EXPIRY_MISSING",
                    "Approval decision requires an explicit timezone-aware expires_at timestamp.",
                ),
                AgentStopReason.ESCALATION_REQUIRED,
                None,
            )

        max_window = timedelta(minutes=self._config.approvals.timeout_minutes)
        effective_expiry = min(expires_dt, decided_dt + max_window)
        if now_dt >= effective_expiry:
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.HOLD,
                    "APPROVAL_EXPIRED",
                    "Approval has expired; escalating for fresh human approval (never auto-approve).",
                ),
                AgentStopReason.ESCALATION_REQUIRED,
                None,
            )

        # Approval replay protection (same incident/plan/digest/decision cannot be replayed)
        replay_key = canonical_payload_digest(
            {
                "incident_id": runtime.incident_id,
                "plan_version": decision.plan_version,
                "action_digest": action_digest,
                "person": decision.person,
                "at": decision.at,
            }
        )
        if (
            action_digest in checkpoint.consumed_digests
            or replay_key in checkpoint.consumed_digests
            or replay_key in self._consumed_approvals
        ):
            return (
                _entry(
                    "approval_checkpoint",
                    GuardOutcome.REFUSE,
                    "APPROVAL_REPLAYED",
                    "Approval has already been consumed and cannot be replayed.",
                ),
                AgentStopReason.GUARD_REFUSED,
                None,
            )

        return None, None, replay_key

    def evaluate_dispatch(
        self,
        *,
        tool_name: str,
        category: ToolCategory,
        arguments: Mapping[str, Any],
        runtime: ToolRuntimeContext,
        reversible: bool = False,
        idempotency_class: IdempotencyClass = IdempotencyClass.NON_IDEMPOTENT,
        planned_action: PlannedAction | None = None,
        evaluate_guards: EvaluateGuardsFn | None = None,
    ) -> AutonomyDecision:
        """Evaluate autonomy, kill switch, policy freshness, guards, and approval before dispatch."""
        effective, kill_active, taken_over = self.effective_autonomy(tool_name, category, runtime)

        if category == ToolCategory.READ:
            entry = _entry(
                "autonomy_policy",
                GuardOutcome.PASS,
                "READ_ALLOWED",
                f"Read tool {tool_name!r} allowed at effective autonomy {effective.value}.",
            )
            return AutonomyDecision(
                allowed=True,
                effective_level=effective,
                outcome=GuardOutcome.PASS,
                reason_code="READ_ALLOWED",
                stop_reason=None,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
            )

        if kill_active:
            entry = _entry(
                "kill_switch",
                GuardOutcome.REFUSE,
                "KILL_SWITCH_ACTIVE",
                "Global or incident kill switch is active; non-read dispatch forced to L0.",
            )
            return AutonomyDecision(
                allowed=False,
                effective_level=AutonomyLevel.L0,
                outcome=GuardOutcome.REFUSE,
                reason_code="KILL_SWITCH_ACTIVE",
                stop_reason=AgentStopReason.KILL_SWITCH_ACTIVE,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
            )

        if taken_over:
            entry = _entry(
                "autonomy_policy",
                GuardOutcome.REFUSE,
                "OPERATOR_TAKEN_OVER",
                "Human operator has taken over incident control; non-read agent tools blocked.",
            )
            return AutonomyDecision(
                allowed=False,
                effective_level=AutonomyLevel.L0,
                outcome=GuardOutcome.REFUSE,
                reason_code="OPERATOR_TAKEN_OVER",
                stop_reason=AgentStopReason.AUTONOMY_RESTRICTED,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
            )

        if effective == AutonomyLevel.L0:
            entry = _entry(
                "autonomy_policy",
                GuardOutcome.REFUSE,
                "AUTONOMY_RESTRICTED",
                "Effective autonomy L0 permits read-only tools only.",
            )
            return AutonomyDecision(
                allowed=False,
                effective_level=AutonomyLevel.L0,
                outcome=GuardOutcome.REFUSE,
                reason_code="AUTONOMY_RESTRICTED",
                stop_reason=AgentStopReason.AUTONOMY_RESTRICTED,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
            )

        if category == ToolCategory.PROPOSE:
            # Verify policy/kill version consistency if snapshot is attached
            if runtime.safety_snapshot is not None:
                if (
                    runtime.policy_version is not None
                    and runtime.safety_snapshot.policy_version != runtime.policy_version
                ):
                    entry = _entry(
                        "policy_version",
                        GuardOutcome.REFUSE,
                        "POLICY_VERSION_CHANGED",
                        "Runtime policy_version drifted from SafetySnapshot policy_version.",
                    )
                    return AutonomyDecision(
                        allowed=False,
                        effective_level=effective,
                        outcome=GuardOutcome.REFUSE,
                        reason_code="POLICY_VERSION_CHANGED",
                        stop_reason=AgentStopReason.GUARD_REFUSED,
                        guard_trace=_trace_from_entries([entry]),
                        detail=entry.message,
                    )
                if (
                    runtime.kill_version is not None
                    and runtime.safety_snapshot.kill_version != runtime.kill_version
                ):
                    entry = _entry(
                        "kill_switch",
                        GuardOutcome.REFUSE,
                        "KILL_VERSION_CHANGED",
                        "Runtime kill_version drifted from SafetySnapshot kill_version.",
                    )
                    return AutonomyDecision(
                        allowed=False,
                        effective_level=effective,
                        outcome=GuardOutcome.REFUSE,
                        reason_code="KILL_VERSION_CHANGED",
                        stop_reason=AgentStopReason.KILL_SWITCH_ACTIVE,
                        guard_trace=_trace_from_entries([entry]),
                        detail=entry.message,
                    )
            entry = _entry(
                "autonomy_policy",
                GuardOutcome.PASS,
                "PROPOSE_ALLOWED",
                f"Proposal tool {tool_name!r} allowed at effective autonomy {effective.value}.",
            )
            return AutonomyDecision(
                allowed=True,
                effective_level=effective,
                outcome=GuardOutcome.PASS,
                reason_code="PROPOSE_ALLOWED",
                stop_reason=None,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
            )

        # ToolCategory.WRITE
        if effective == AutonomyLevel.L1:
            entry = _entry(
                "autonomy_policy",
                GuardOutcome.REFUSE,
                "AUTONOMY_RESTRICTED",
                "Effective autonomy L1 permits proposals only; write dispatch is blocked.",
            )
            return AutonomyDecision(
                allowed=False,
                effective_level=effective,
                outcome=GuardOutcome.REFUSE,
                reason_code="AUTONOMY_RESTRICTED",
                stop_reason=AgentStopReason.AUTONOMY_RESTRICTED,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
            )

        if not self._write_policy.allow_write_dispatch:
            entry = _entry(
                "write_policy",
                GuardOutcome.REFUSE,
                "WRITE_DISABLED",
                f"Executable write tool {tool_name!r} is disabled by WriteExecutionPolicy.",
            )
            return AutonomyDecision(
                allowed=False,
                effective_level=effective,
                outcome=GuardOutcome.REFUSE,
                reason_code="WRITE_DISABLED",
                stop_reason=AgentStopReason.GUARD_REFUSED,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
            )

        # L3 reversibility & idempotency check
        if effective == AutonomyLevel.L3 and (
            not reversible or idempotency_class != IdempotencyClass.IDEMPOTENT
        ):
            entry = _entry(
                "autonomy_policy",
                GuardOutcome.REFUSE,
                "L3_REQUIRES_REVERSIBLE_IDEMPOTENT",
                "L3 permits only reversible, idempotent, allowlisted actions.",
            )
            return AutonomyDecision(
                allowed=False,
                effective_level=effective,
                outcome=GuardOutcome.REFUSE,
                reason_code="L3_REQUIRES_REVERSIBLE_IDEMPOTENT",
                stop_reason=AgentStopReason.GUARD_REFUSED,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
            )

        target = str(arguments.get("target") or "")
        action_args = arguments.get("args") if isinstance(arguments.get("args"), Mapping) else {}
        action_digest = compute_write_action_digest(tool_name, target, action_args)

        # Mandatory fresh, matching SafetySnapshot for BOTH L2 and L3
        snap_entry, snap_stop = self._validate_safety_snapshot(
            runtime.safety_snapshot, runtime, target
        )
        if snap_entry is not None:
            return AutonomyDecision(
                allowed=False,
                effective_level=effective,
                outcome=snap_entry.outcome,
                reason_code=snap_entry.reason_code,
                stop_reason=snap_stop or AgentStopReason.GUARD_REFUSED,
                guard_trace=_trace_from_entries([snap_entry]),
                detail=snap_entry.message,
                action_digest=action_digest,
            )
        assert runtime.safety_snapshot is not None
        snapshot = runtime.safety_snapshot

        if effective == AutonomyLevel.L3 and snapshot.emergency_change:
            entry = _entry(
                "emergency_hold",
                GuardOutcome.HOLD,
                "EMERGENCY_HOLD",
                "SafetySnapshot indicates an active emergency change; L3 execution held for human review.",
            )
            return AutonomyDecision(
                allowed=False,
                effective_level=effective,
                outcome=GuardOutcome.HOLD,
                reason_code="EMERGENCY_HOLD",
                stop_reason=AgentStopReason.GUARD_REFUSED,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
                action_digest=action_digest,
            )

        # Mandatory authoritative evaluate_guards PASS for BOTH L2 and L3 (fail closed if missing)
        if evaluate_guards is None or planned_action is None:
            entry = _entry(
                "domain_guards",
                GuardOutcome.REFUSE,
                "GUARD_UNAVAILABLE",
                "Authoritative evaluate_guards function is required for L2/L3 write dispatch.",
            )
            return AutonomyDecision(
                allowed=False,
                effective_level=effective,
                outcome=GuardOutcome.REFUSE,
                reason_code="GUARD_UNAVAILABLE",
                stop_reason=AgentStopReason.GUARD_REFUSED,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
                action_digest=action_digest,
            )

        try:
            guard_trace = evaluate_guards(planned_action, snapshot, dict(runtime.policy))
        except Exception as exc:
            entry = _entry(
                "domain_guards",
                GuardOutcome.REFUSE,
                "GUARD_EVALUATION_ERROR",
                f"evaluate_guards raised {type(exc).__name__}; failing closed.",
            )
            return AutonomyDecision(
                allowed=False,
                effective_level=effective,
                outcome=GuardOutcome.REFUSE,
                reason_code="GUARD_EVALUATION_ERROR",
                stop_reason=AgentStopReason.GUARD_REFUSED,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
                action_digest=action_digest,
            )

        if not isinstance(guard_trace, GuardTrace) or bool(getattr(guard_trace, "simulated", False)):
            entry = _entry(
                "domain_guards",
                GuardOutcome.REFUSE,
                "GUARD_NOT_AUTHORITATIVE",
                "Simulated or invalid GuardTrace cannot authorize L2/L3 write dispatch.",
            )
            return AutonomyDecision(
                allowed=False,
                effective_level=effective,
                outcome=GuardOutcome.REFUSE,
                reason_code="GUARD_NOT_AUTHORITATIVE",
                stop_reason=AgentStopReason.GUARD_REFUSED,
                guard_trace=_trace_from_entries([entry]),
                detail=entry.message,
                action_digest=action_digest,
            )

        if guard_trace.effective_decision != GuardOutcome.PASS:
            return AutonomyDecision(
                allowed=False,
                effective_level=effective,
                outcome=guard_trace.effective_decision,
                reason_code="GUARD_REFUSED",
                stop_reason=AgentStopReason.GUARD_REFUSED,
                guard_trace=guard_trace,
                detail="Authoritative safety guards did not PASS for write dispatch.",
                action_digest=action_digest,
            )

        entries: list[GuardEntry] = list(guard_trace.guards)
        replay_key: str | None = None

        # L2 requires trusted, unexpired, non-replayed human approval bound to exact action/versions
        if effective == AutonomyLevel.L2:
            app_entry, app_stop, replay_key = self._validate_l2_approval(
                tool_name=tool_name,
                target=target,
                action_digest=action_digest,
                arguments=arguments,
                snapshot=snapshot,
                runtime=runtime,
            )
            if app_entry is not None:
                entries.append(app_entry)
                return AutonomyDecision(
                    allowed=False,
                    effective_level=effective,
                    outcome=app_entry.outcome,
                    reason_code=app_entry.reason_code,
                    stop_reason=app_stop or AgentStopReason.GUARD_REFUSED,
                    guard_trace=_trace_from_entries(entries),
                    detail=app_entry.message,
                    action_digest=action_digest,
                )

        entries.append(
            _entry(
                "autonomy_policy",
                GuardOutcome.PASS,
                f"{effective.value}_PRECHECK_PASSED",
                (
                    f"Agent-side {effective.value} pre-dispatch checks passed for {tool_name!r}; "
                    "deferring final atomic authorization to backend IncidentCommand."
                ),
            )
        )
        return AutonomyDecision(
            allowed=True,
            effective_level=effective,
            outcome=GuardOutcome.PASS,
            reason_code=f"{effective.value}_PRECHECK_PASSED",
            stop_reason=None,
            guard_trace=_trace_from_entries(entries),
            detail=entries[-1].message,
            action_digest=action_digest,
            approval_replay_key=replay_key,
        )
