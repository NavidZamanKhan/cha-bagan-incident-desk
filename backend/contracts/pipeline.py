"""Typed in-process stage seam Protocols (Contract §3 Rev 2)."""

from typing import Any, Protocol, runtime_checkable

from backend.contracts.common import Actor, RunContext, TimeWindow
from backend.contracts.events import EventEnvelope
from backend.contracts.models import (
    AgentBudget,
    Anomaly,
    Attribution,
    ChangeRecord,
    CommandRequest,
    EvidenceBundle,
    GuardTrace,
    ImpactAssessment,
    IncidentView,
    ObservationDigest,
    Outcome,
    PlannedAction,
    Precedents,
    RecoveryPlan,
    RequestObservation,
    SafetySnapshot,
    SliEvaluation,
    SyncObservation,
    ToolProposal,
    TrajectoryStep,
    Verification,
    EffectReceipt,
)
from backend.contracts.ports import Queries


@runtime_checkable
class NormalizeRequestsFn(Protocol):
    """Tahmid: source rows + window + context -> normalized observations + gaps."""

    def __call__(
        self,
        rows: tuple[dict[str, Any], ...],
        window: TimeWindow,
        context: RunContext,
    ) -> tuple[tuple[RequestObservation, ...], tuple[str, ...]]: ...


@runtime_checkable
class EvaluateSliFn(Protocol):
    """Tahmid: normalized population + window + SLO policy -> SliEvaluation."""

    def __call__(
        self,
        observations: tuple[RequestObservation, ...],
        window: TimeWindow,
        policy: dict[str, Any],
        context: RunContext,
    ) -> SliEvaluation: ...


@runtime_checkable
class MeasureImpactFn(Protocol):
    """Tahmid: affected routes + normalized populations -> ImpactAssessment."""

    def __call__(
        self,
        affected_routes: tuple[str, ...],
        observations: tuple[RequestObservation, ...],
        sli: SliEvaluation,
        context: RunContext,
    ) -> ImpactAssessment: ...


@runtime_checkable
class CorrelateFn(Protocol):
    """Akib: correlate(Anomaly, Queries, RunContext) -> EvidenceBundle."""

    def __call__(
        self,
        anomaly: Anomaly,
        queries: Queries,
        context: RunContext,
    ) -> EvidenceBundle: ...


@runtime_checkable
class AttributeFn(Protocol):
    """Akib: attribute(EvidenceBundle, ChangeRecord[], Precedents, RunContext) -> Attribution."""

    def __call__(
        self,
        bundle: EvidenceBundle,
        changes: tuple[ChangeRecord, ...],
        precedents: Precedents,
        context: RunContext,
    ) -> Attribution: ...


@runtime_checkable
class AgentNextStepFn(Protocol):
    """Navid: validated typed tool proposal or stop reason + TrajectoryStep."""

    def __call__(
        self,
        observation: ObservationDigest,
        allowed_tools: tuple[str, ...],
        budget: AgentBudget,
        context: RunContext,
    ) -> tuple[ToolProposal | None, TrajectoryStep]: ...


@runtime_checkable
class PlanRecoveryFn(Protocol):
    """Tahmid: attribution + impact + policy + safety snapshot -> RecoveryPlan."""

    def __call__(
        self,
        attribution: Attribution,
        impact: ImpactAssessment,
        policy: dict[str, Any],
        snapshot: SafetySnapshot,
        candidate_actions: tuple[PlannedAction, ...] = (),
    ) -> RecoveryPlan: ...


@runtime_checkable
class EvaluateGuardsFn(Protocol):
    """Tahmid: action + snapshot + policy -> GuardTrace."""

    def __call__(
        self,
        action: PlannedAction,
        snapshot: SafetySnapshot,
        policy: dict[str, Any],
    ) -> GuardTrace: ...


@runtime_checkable
class VerifyRecoveryFn(Protocol):
    """Tahmid: effect receipt + sync observation + post-effect SLI samples -> Verification."""

    def __call__(
        self,
        receipt: EffectReceipt,
        sync_observation: SyncObservation | None,
        post_effect_sli: tuple[SliEvaluation, ...],
        policy: dict[str, Any],
    ) -> Verification: ...


@runtime_checkable
class HandleCommandFn(Protocol):
    """Sakib: typed command + trusted actor + version + key -> Outcome."""

    def __call__(
        self,
        command: CommandRequest,
        actor: Actor,
        expected_version: int | None,
        idempotency_key: str,
    ) -> Outcome: ...


@runtime_checkable
class ProjectIncidentFn(Protocol):
    """Sakib: ordered events -> IncidentView."""

    def __call__(self, events: tuple[EventEnvelope, ...]) -> IncidentView: ...
