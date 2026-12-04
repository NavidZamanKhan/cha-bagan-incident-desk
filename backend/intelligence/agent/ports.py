"""Injected contract ports and trusted runtime context for the bounded agent."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from backend.contracts import (
    Actor,
    ActorRole,
    AttributeFn,
    AutonomyLevel,
    Clock,
    CorrelateFn,
    EvaluateGuardsFn,
    IncidentCommand,
    PlanRecoveryFn,
    Queries,
    RunContext,
    SafetySnapshot,
)
from backend.intelligence.agent.models import ApprovalCheckpoint


class AgentDependencyError(ValueError):
    """Raised when injected dependencies violate trust or contract boundaries."""


@dataclass(frozen=True)
class AgentDependencies:
    """Trusted injected ports for agent execution (never holds raw Remediation/AuditStore)."""

    queries: Queries
    incident_command: IncidentCommand
    clock: Clock
    agent_actor: Actor = field(
        default_factory=lambda: Actor(subject="agent-local", role=ActorRole.AGENT)
    )
    correlate: CorrelateFn | None = None
    attribute: AttributeFn | None = None
    plan_recovery: PlanRecoveryFn | None = None
    evaluate_guards: EvaluateGuardsFn | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.queries, Queries):
            raise AgentDependencyError("queries must be an instance of backend.contracts.Queries.")
        if not isinstance(self.incident_command, IncidentCommand):
            raise AgentDependencyError(
                "incident_command must implement backend.contracts.IncidentCommand."
            )
        if not isinstance(self.clock, Clock):
            raise AgentDependencyError("clock must implement backend.contracts.Clock.")
        if not isinstance(self.agent_actor, Actor):
            raise AgentDependencyError("agent_actor must be an Actor.")
        if self.agent_actor.role != ActorRole.AGENT:
            raise AgentDependencyError(
                f"agent_actor role must be ActorRole.AGENT, got {self.agent_actor.role!r}."
            )
        if not self.agent_actor.subject or not self.agent_actor.subject.strip():
            raise AgentDependencyError("agent_actor.subject must be a non-empty string.")


@dataclass(frozen=True)
class ToolRuntimeContext:
    """Trusted runtime state passed to ToolRegistry (never supplied by model arguments)."""

    run_context: RunContext
    incident_id: str
    autonomy_level: AutonomyLevel = AutonomyLevel.L0
    kill_switch_active: bool = True
    expected_version: int | None = None
    safety_snapshot: SafetySnapshot | None = None
    policy: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    policy_version: str | None = None
    kill_version: int | None = None
    approval_checkpoint: ApprovalCheckpoint | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.run_context, RunContext):
            raise AgentDependencyError("run_context must be a RunContext.")
        if not isinstance(self.incident_id, str) or not self.incident_id.strip():
            raise AgentDependencyError("incident_id must be a non-empty string.")
        if not isinstance(self.autonomy_level, AutonomyLevel):
            raise AgentDependencyError("autonomy_level must be an AutonomyLevel.")
        if not isinstance(self.kill_switch_active, bool):
            raise AgentDependencyError("kill_switch_active must be a boolean.")
        if not isinstance(self.policy, Mapping):
            raise AgentDependencyError("policy must be a mapping.")
        if self.policy_version is not None and (
            not isinstance(self.policy_version, str) or not self.policy_version.strip()
        ):
            raise AgentDependencyError("policy_version must be a non-empty string when provided.")
        if self.kill_version is not None and (
            isinstance(self.kill_version, bool)
            or not isinstance(self.kill_version, int)
            or self.kill_version < 0
        ):
            raise AgentDependencyError("kill_version must be a non-negative integer when provided.")
        if self.approval_checkpoint is not None and not isinstance(
            self.approval_checkpoint, ApprovalCheckpoint
        ):
            raise AgentDependencyError("approval_checkpoint must be an ApprovalCheckpoint.")
        object.__setattr__(self, "policy", MappingProxyType(dict(self.policy)))
