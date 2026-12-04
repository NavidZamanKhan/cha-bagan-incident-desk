"""Core DTOs for signals, evidence, attribution, safety, agent, and desk views."""

from dataclasses import dataclass, field
from typing import Any

from backend.contracts.common import Actor, Scope, TimeWindow
from backend.contracts.enums import (
    ActionOperation,
    ApprovalDecisionKind,
    ApprovalState,
    AttributionDecision,
    AutonomyLevel,
    BudgetBasis,
    ChangeEffectKind,
    ChangeSource,
    DataQuality,
    EvidenceKind,
    GraphEdgeBasis,
    GraphEdgeRelation,
    GraphNodeKind,
    GuardOutcome,
    HumanDecisionState,
    IdempotencyClass,
    JoinMethod,
    LifecycleState,
    ProcessingStatus,
    ReceiptStatus,
    RecoveryLadder,
    Severity,
    SliMethod,
    VerificationDisposition,
)


# ---------------------------------------------------------------------------
# Query specs & normalized evidence / telemetry models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QueryRef:
    """Drill-down query provenance for an EvidenceRef or EvidenceJoin."""

    backend: str
    template: str
    parameters: dict[str, Any] = field(default_factory=dict)
    original_window: TimeWindow | None = None
    mapped_window: TimeWindow | None = None
    selector: str | None = None
    result_fingerprint: str | None = None
    drilldown_url: str | None = None


@dataclass(frozen=True)
class EvidenceRef:
    """Run-scoped canonical evidence reference (Contract §5 Rev 2)."""

    id: str
    run_id: str
    kind: EvidenceKind
    entity_ref: str
    source_ref: str
    raw_digest: str
    adapter: str
    quality: DataQuality
    observed_at: str | None = None
    window: TimeWindow | None = None
    query_ref: QueryRef | None = None
    join_method: JoinMethod | None = None


@dataclass(frozen=True)
class QuerySpec:
    """Metrics query specification."""

    metric_name: str
    scope: Scope
    window: TimeWindow
    aggregations: tuple[str, ...] = ()


@dataclass(frozen=True)
class FilterSpec:
    """Logs query specification."""

    scope: Scope
    query: str | None = None
    severity: str | None = None
    limit: int = 100


@dataclass(frozen=True)
class TraceSpec:
    """Traces query specification."""

    scope: Scope
    service: str | None = None
    min_duration_ms: float | None = None
    limit: int = 100


@dataclass(frozen=True)
class RequestObservation:
    """Normalized request row (compact fixture or live equivalent)."""

    id: str
    run_id: str
    source_ref: str
    offset_s: int
    observed_at: str
    service: str
    route: str
    status_code: int
    latency_ms: float
    attempt: int = 1
    is_canary: bool = False
    mesh_rejected: bool = False
    response_flags: tuple[str, ...] = ()
    reporter: str | None = None
    merchant: str | None = None


@dataclass(frozen=True)
class MetricPoint:
    """Single metric sample point."""

    timestamp: str
    value: float | None


@dataclass(frozen=True)
class MetricSeries:
    """Normalized metric series with explicit grain and coverage."""

    name: str
    series_type: str
    labels: dict[str, str]
    points: tuple[MetricPoint, ...]
    source_grain_s: int
    coverage: float | None = None


@dataclass(frozen=True)
class SeriesSet:
    """Collection of metric series for a QuerySpec."""

    series: tuple[MetricSeries, ...]
    window: TimeWindow
    quality: DataQuality


@dataclass(frozen=True)
class Exemplar:
    """Metric exemplar linking a sample to a trace ID."""

    timestamp: str
    value: float
    trace_id: str | None = None
    labels: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ExemplarSet:
    """Collection of metric exemplars."""

    exemplars: tuple[Exemplar, ...]
    window: TimeWindow


@dataclass(frozen=True)
class LogRecord:
    """Normalized log entry."""

    id: str
    run_id: str
    source_ref: str
    observed_at: str
    severity: str
    body: str
    reporter: str | None = None
    trace_id: str | None = None
    request_id: str | None = None
    response_flags: tuple[str, ...] = ()
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SpanRecord:
    """Normalized distributed trace span."""

    trace_id: str
    span_id: str
    kind: str
    service: str
    start_time: str
    duration_ms: float
    parent_span_id: str | None = None
    status_code: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TraceRef:
    """Trace lookup summary."""

    trace_id: str
    root_service: str | None = None
    duration_ms: float | None = None
    has_error: bool = False


@dataclass(frozen=True)
class TraceGraph:
    """Reconstructed trace span graph (explicitly preserves orphan spans)."""

    trace_id: str
    spans: tuple[SpanRecord, ...]
    orphan_span_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChangeRecord:
    """Normalized configuration change event (Contract §5 Rev 2)."""

    id: str
    run_id: str
    source: ChangeSource
    effect_kind: ChangeEffectKind
    operation: str
    target: str
    source_ref: str
    asset_path: str | None = None
    field_path: str | None = None
    previous_value: str | None = None
    current_value: str | None = None
    committed_at: str | None = None
    merged_at: str | None = None
    synced_at: str | None = None
    observed_at: str | None = None
    author: str | None = None
    revision: str | None = None
    change_record_id: str | None = None
    signature: str | None = None
    is_emergency: bool = False


@dataclass(frozen=True)
class SourceReceipt:
    """Per-source retrieval receipt for composite ChangeEvent queries."""

    source: ChangeSource
    ok: bool
    count: int | None = None
    gap_code: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class ChangePageWithSourceReceipts:
    """Paginated ChangeRecord list paired with per-source receipts."""

    items: tuple[ChangeRecord, ...]
    receipts: tuple[SourceReceipt, ...]
    next_cursor: str | None = None


@dataclass(frozen=True)
class Revision:
    """Detailed revision record for a repository or config target."""

    revision: str
    source: ChangeSource
    target: str
    author: str | None = None
    message: str | None = None
    committed_at: str | None = None
    changes: tuple[ChangeRecord, ...] = ()


# ---------------------------------------------------------------------------
# Signals / SLI / Impact (Tahmid)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExclusionSummary:
    """Counts removed by a deterministic SLI exclusion rule."""

    rule: str
    removed_total: int
    removed_bad: int


@dataclass(frozen=True)
class CounterfactualSummary:
    """Counterfactual SLI evaluation without a given exclusion or factor."""

    label: str
    good: int | None
    bad: int | None
    total: int | None
    rate: float | None


@dataclass(frozen=True)
class SliTierEvaluation:
    """Single multi-window burn-rate tier evaluation."""

    tier_name: str
    short_window_s: int
    long_window_s: int
    good_short: int | None
    bad_short: int | None
    total_short: int | None
    burn_short: float | None
    good_long: int | None
    bad_long: int | None
    total_long: int | None
    burn_long: float | None
    threshold: float
    page_decision: bool | None
    action: str | None = None


@dataclass(frozen=True)
class ErrorBudget:
    """Error budget accounting over configured horizon."""

    horizon_s: int
    allowance: float | None
    spent: float | None
    remaining: float | None
    basis: BudgetBasis


@dataclass(frozen=True)
class SliEvaluation:
    """Canonical SLI evaluation DTO (Contract §5)."""

    id: str
    scope: Scope
    objective: float
    method: SliMethod
    window: TimeWindow
    good: int | None
    bad: int | None
    total: int | None
    unit: str
    coverage: float | None
    quality: DataQuality
    config_version: str
    exclusions: tuple[ExclusionSummary, ...] = ()
    counterfactuals: tuple[CounterfactualSummary, ...] = ()
    tiers: tuple[SliTierEvaluation, ...] = ()
    budget: ErrorBudget | None = None


@dataclass(frozen=True)
class ImpactSummary:
    """Measured customer impact metrics (Contract §5)."""

    observed: str
    potential: str
    users_failed_requests: int | None
    attempts: int | None
    merchant_count: int | None = None
    amplification: float | None = None


@dataclass(frozen=True)
class ImpactAssessment:
    """Output of measure_impact (severity is independent of lifecycle)."""

    severity: Severity
    severity_reason: str
    impact: ImpactSummary
    affected_routes: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Evidence & Causal Attribution Seam (Akib — Revision 2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Anomaly:
    """Detected symptom or explicitly requested investigation input."""

    id: str
    run_id: str
    scope: Scope
    window: TimeWindow
    observed_at: str
    reason_code: str
    quality: DataQuality
    sli_evaluation: SliEvaluation | None = None
    signal_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class GraphNode:
    """Observed or declared topology node."""

    id: str
    kind: GraphNodeKind
    entity_ref: str
    label: str
    evidence_refs: tuple[str, ...] = ()
    service: str | None = None
    namespace: str | None = None


@dataclass(frozen=True)
class GraphEdge:
    """Topology edge connecting two existing GraphNode IDs."""

    id: str
    source_id: str
    target_id: str
    relation: GraphEdgeRelation
    basis: GraphEdgeBasis
    evidence_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class DependencyGraph:
    """Observed and declared dependency graph."""

    nodes: tuple[GraphNode, ...] = ()
    edges: tuple[GraphEdge, ...] = ()


@dataclass(frozen=True)
class EvidenceJoin:
    """Explicit join record between two run-scoped EvidenceRefs."""

    left_id: str
    right_id: str
    method: JoinMethod
    matched_fields: tuple[str, ...]
    reason: str
    query_ref: QueryRef | None = None


@dataclass(frozen=True)
class EvidenceGap:
    """Missing, incompatible, or failed investigation evidence record."""

    code: str
    source: str
    detail: str
    retryable: bool
    related_refs: tuple[str, ...] = ()
    query_ref: QueryRef | None = None


@dataclass(frozen=True)
class Contradiction:
    """Contradictory evidence retained visibly across ranking."""

    id: str
    claim: str
    evidence_refs: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class EvidenceBundle:
    """Correlated evidence output of correlate(anomaly, queries, context)."""

    id: str
    run_id: str
    window: TimeWindow
    evidence: tuple[EvidenceRef, ...] = ()
    joins: tuple[EvidenceJoin, ...] = ()
    missing: tuple[EvidenceGap, ...] = ()
    contradictions: tuple[Contradiction, ...] = ()
    graph: DependencyGraph = field(default_factory=DependencyGraph)
    affected_routes: tuple[str, ...] = ()


@dataclass(frozen=True)
class FieldFinding:
    """Single field-level configuration change finding."""

    entity: str
    field: str
    previous: str | None
    current: str | None
    change_ref: str
    evidence_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class RankingFeature:
    """Feature used in deterministic ordinal ranking (not a probability)."""

    name: str
    value: Any
    evidence_refs: tuple[str, ...] = ()
    contribution: float | None = None


@dataclass(frozen=True)
class CauseCandidate:
    """Ranked causal hypothesis candidate."""

    id: str
    mechanism: str
    entity: str
    field: str | None = None
    previous: str | None = None
    current: str | None = None
    change_ref: str | None = None
    fields: tuple[FieldFinding, ...] = ()
    score: float | None = None
    features: tuple[RankingFeature, ...] = ()
    support: tuple[str, ...] = ()
    against: tuple[str, ...] = ()
    missing: tuple[EvidenceGap, ...] = ()


@dataclass(frozen=True)
class CandidateSet:
    """Ordered candidate ranking output embedded in Attribution."""

    candidates: tuple[CauseCandidate, ...]
    ranking_version: str
    ranking_basis: str


@dataclass(frozen=True)
class Attribution:
    """Canonical attribution output of attribute(bundle, changes, precedents, context)."""

    id: str
    decision: AttributionDecision
    ranked_candidates: CandidateSet
    findings: tuple[FieldFinding, ...]
    reason: str
    alternative: str | None = None
    reviewer: str | None = None
    correction_ref: str | None = None


# ---------------------------------------------------------------------------
# Safety, Recovery, Verification & Closure (Tahmid & Sakib)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuardEntry:
    """Single evaluated safety guard result."""

    guard_id: str
    outcome: GuardOutcome
    reason_code: str
    message: str
    evidence_refs: tuple[str, ...] = ()
    required_role: str | None = None


@dataclass(frozen=True)
class GuardTrace:
    """Ordered safety guard trace plus effective gate decision."""

    guards: tuple[GuardEntry, ...]
    effective_decision: GuardOutcome


@dataclass(frozen=True)
class SafetySnapshot:
    """Authoritative safety context assembled by Sakib for guard evaluation."""

    incident_id: str
    incident_version: int
    target: str
    target_revision: str | None
    controller_state: str | None
    actor: Actor
    autonomy_level: AutonomyLevel
    kill_switch_enabled: bool
    kill_version: int
    policy_version: str
    evaluated_at: str
    human_change_at: str | None = None
    emergency_change: bool = False
    approval_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    recent_action_count_1h: int = 0


@dataclass(frozen=True)
class PlannedAction:
    """Single typed action on a versioned recovery plan."""

    id: str
    ladder_level: RecoveryLadder
    operation: ActionOperation
    target: str
    args: dict[str, Any]
    idempotency_class: IdempotencyClass
    reversible: bool
    undo_description: str
    radius: str
    expected_effect: str
    precondition: str
    requires_approval: bool
    evidence_refs: tuple[str, ...]
    digest: str
    guards: GuardTrace | None = None


@dataclass(frozen=True)
class RecoveryPlan:
    """Versioned recovery plan."""

    plan_id: str
    version: int
    incident_id: str
    actions: tuple[PlannedAction, ...]
    proposer: str
    policy_version: str
    approval_state: ApprovalState


@dataclass(frozen=True)
class HumanDecision:
    """Recorded human approval/edit/rejection/escalation decision."""

    person: str
    role: str
    at: str
    rationale: str
    plan_version: int
    action_digest: str
    decision: ApprovalDecisionKind
    expires_at: str | None = None


@dataclass(frozen=True)
class EffectReceipt:
    """Outcome receipt for an executed, replayed, or refused action."""

    command_id: str
    status: ReceiptStatus
    effect_key: str
    target: str
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    provider_ref: str | None = None
    applied_at: str | None = None
    evidence_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiffAndGuards:
    """Dry-run remediation preview result."""

    target: str
    diff: dict[str, Any]
    guards: GuardTrace


@dataclass(frozen=True)
class EffectState:
    """Downstream effect lookup result for crash reconciliation."""

    effect_key: str
    status: ReceiptStatus
    provider_ref: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class SyncObservation:
    """Controller sync status for target revision."""

    target: str
    desired_sha: str
    applied_sha: str | None
    synced: bool | None
    observed_at: str
    detail: str | None = None


@dataclass(frozen=True)
class ReceiptOrReview:
    """Undo result: either a compensation receipt or a review hold."""

    receipt: EffectReceipt | None = None
    review_required: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class Verification:
    """Independent post-action recovery verification (Contract §4, §5)."""

    id: str
    action_ref: str
    cause_removed: bool | None
    symptom_resolved: bool | None
    hold_start: str | None
    hold_end: str | None
    coverage: float | None
    sli_refs: tuple[str, ...]
    disposition: VerificationDisposition
    sync_ref: str | None = None
    remaining_gap: str | None = None


@dataclass(frozen=True)
class IncidentClosure:
    """Authoritative server-computed incident closure."""

    verified_ref: str
    actor: Actor
    at: str
    rationale: str
    incident_budget: ErrorBudget | None
    config_version: str


# ---------------------------------------------------------------------------
# Agent, Learning, PIR, Notification & IncidentView (Navid & Sakib)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenUsage:
    """Token accounting (null when adapter has no token meter)."""

    input_tokens: int | None = None
    output_tokens: int | None = None


@dataclass(frozen=True)
class RawModelReply:
    """Untrusted raw reply returned by the Reasoning port."""

    raw_text: str
    adapter: str
    model: str
    usage: TokenUsage = field(default_factory=TokenUsage)
    latency_ms: float | None = None


@dataclass(frozen=True)
class ToolProposal:
    """Code-validated typed tool proposal emitted by agent reasoning."""

    tool_name: str
    arguments: dict[str, Any]
    run_id: str
    incident_id: str
    proposal_id: str
    evidence_refs: tuple[str, ...] = ()
    dry_run: bool = False
    idempotency_key: str | None = None


@dataclass(frozen=True)
class AgentBudget:
    """Per-incident and platform execution budgets."""

    max_agent_steps: int
    max_tool_calls: int
    max_tokens: int
    max_wall_clock_seconds: float
    max_identical_plans: int
    max_actions_per_hour: int


@dataclass(frozen=True)
class ObservationDigest:
    """Sanitized observation digest passed into the Reasoning port."""

    run_id: str
    incident_id: str
    step_index: int
    summary: str
    evidence_refs: tuple[str, ...] = ()
    gaps: tuple[str, ...] = ()


@dataclass(frozen=True)
class TrajectoryStep:
    """Recorded agent trajectory step (Contract §3)."""

    step_id: str
    run_id: str
    incident_id: str
    step_index: int
    input_digest: str
    reasoning_summary: str
    tool_name: str | None
    arguments: dict[str, Any]
    result_ref: str | None
    error: str | None
    guard_trace: GuardTrace | None
    duration_ms: float
    input_tokens: int | None = None
    output_tokens: int | None = None
    stop_reason: str | None = None


@dataclass(frozen=True)
class Correction:
    """Approved human correction precedent (Contract §5)."""

    id: str
    scope: Scope
    before: dict[str, Any]
    after: dict[str, Any]
    evidence_refs: tuple[str, ...]
    reviewer: str
    rationale: str
    feature_signature: str
    version: int
    valid_from: str
    supersedes: str | None = None


@dataclass(frozen=True)
class Precedents:
    """Immutable snapshot of approved non-superseded corrections (Contract §5 Rev 2)."""

    corrections: tuple[Correction, ...] = ()
    version: str = "v1"


@dataclass(frozen=True)
class PostIncidentReview:
    """Generated PIR citing verified timeline, impact, budget, and corrections."""

    incident_id: str
    run_id: str
    timeline_event_ids: tuple[str, ...]
    impact: ImpactSummary | None
    budget: ErrorBudget | None
    causal_narrative: str
    gaps: tuple[str, ...]
    actions: tuple[EffectReceipt, ...]
    verification: Verification | None
    corrections: tuple[Correction, ...] = ()
    evidence_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class DomainNotice:
    """Outbound operator notification payload."""

    notice_id: str
    incident_id: str
    run_id: str
    severity: Severity
    title: str
    body: str
    evidence_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeliveryReceipt:
    """Notification delivery receipt."""

    delivery_key: str
    status: ReceiptStatus
    delivered_at: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class CommandRequest:
    """Typed command routed through IncidentCommand.handle."""

    command_type: str
    incident_id: str | None
    run_id: str | None
    target: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    dry_run: bool = False


@dataclass(frozen=True)
class Outcome:
    """Result returned by IncidentCommand.handle."""

    command_id: str
    status: ReceiptStatus
    version: int | None = None
    receipt: EffectReceipt | None = None
    guard_trace: GuardTrace | None = None
    error: str | None = None
    detail: str | None = None
    replayed: bool = False


@dataclass(frozen=True)
class IncidentView:
    """Canonical desk read model projected from ordered events (Contract §5)."""

    incident_id: str
    run_id: str
    as_of: str
    version: int
    lifecycle: LifecycleState
    processing: ProcessingStatus
    decision: HumanDecisionState
    severity: Severity
    severity_reason: str
    scope: Scope
    impact: ImpactSummary | None
    sli_refs: tuple[str, ...] = ()
    attribution: Attribution | None = None
    plans: tuple[RecoveryPlan, ...] = ()
    verification: Verification | None = None
    budget: ErrorBudget | None = None
    gaps: tuple[str, ...] = ()
    degraded_sources: tuple[str, ...] = ()
    allowed_actions: tuple[str, ...] = ()
