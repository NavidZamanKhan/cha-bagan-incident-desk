/**
 * Canonical TypeScript API DTOs aligned with docs/contracts/openapi.yaml (v0.1.0-rev2)
 * and backend/contracts/. Never recompute backend metrics, guards, or severity in the UI.
 */

export type DataSourceMode = "mock" | "live";

export type LifecycleState =
  | "DETECTED"
  | "ATTRIBUTING"
  | "ATTRIBUTED"
  | "NEEDS_REVIEW"
  | "PLANNING"
  | "AWAITING_APPROVAL"
  | "EXECUTING"
  | "VERIFYING"
  | "RESOLVED"
  | "ESCALATED";

export type ProcessingStatus = "queued" | "running" | "degraded" | "failed" | "completed";

export type HumanDecisionState = "pending" | "confirmed" | "edited" | "rejected" | "taken_over";

export type AutonomyLevel = "L0" | "L1" | "L2" | "L3";

export type Severity = "SEV-1" | "SEV-2" | "SEV-3" | "UNATTRIBUTED";

export type RunReading = "part1" | "corrected" | "advanced" | "fault" | "supplement";

export type RunStatus = "queued" | "running" | "completed" | "degraded" | "failed";

export type ClockMode = "replay" | "live";

export type ChangeSource = "git" | "gitops" | "k8s_audit" | "feature_flag";

export type SliMethod = "occurrences" | "timeslices";

export type BudgetBasis = "measured" | "partial" | "projected";

export type IdempotencyClass = "idempotent" | "non_idempotent" | "irreversible";

export type RecoveryLadder =
  | "retry_with_backoff"
  | "refresh"
  | "circuit_break"
  | "fall_back"
  | "roll_back"
  | "quarantine"
  | "escalate";

export type GuardOutcome = "pass" | "hold" | "refuse";

export type DataQuality = "measured" | "partial" | "projected" | "unavailable";

export type EvidenceKind =
  | "request"
  | "metric"
  | "log"
  | "span"
  | "change"
  | "controller"
  | "operator";

export type JoinMethod = "exact" | "aggregate" | "temporal_semantic";

export type AttributionDecision = "proposed" | "confirmed" | "abstained";

export type ApprovalDecisionKind = "approve" | "edit" | "reject" | "escalate";

export type ApprovalState =
  | "pending"
  | "approved"
  | "rejected"
  | "edited"
  | "expired"
  | "not_required";

export type ReceiptStatus = "pending" | "applied" | "refused" | "failed" | "unknown" | "compensated";

export type VerificationDisposition = "pass" | "hold" | "fail" | "unknown";

export type ActorRole =
  | "sre_on_call"
  | "sre_lead"
  | "mesh_owner"
  | "service_owner"
  | "manager"
  | "agent"
  | "system";

export interface ErrorBody {
  error: string;
  message: string;
  detail: string;
}

export interface TimeWindow {
  start: string;
  end: string;
  step_s?: number | null;
}

export interface Scope {
  environment: string;
  service?: string | null;
  route?: string | null;
  merchant?: string | null;
  pod?: string | null;
  reporter?: string | null;
  cluster?: string | null;
  subset?: string | null;
}

export interface Actor {
  subject: string;
  role: ActorRole;
}

export interface LivezResponse {
  status: string;
  service?: string;
}

export interface ReadyzResponse {
  status: string;
  database?: string;
  mode?: string;
}

export interface ScenarioSummary {
  id: string;
  title: string;
  dataset_ref: string;
}

export interface ScenarioCatalogResponse {
  reading: string;
  scenarios: ScenarioSummary[];
}

export interface Run {
  id: string;
  dataset_ref: string;
  reading: RunReading;
  seed?: number | null;
  source_hash: string;
  clock_mode: ClockMode;
  original_window: TimeWindow;
  mapped_window: TimeWindow;
  adapter_profile: string;
  config_version: string;
  status: RunStatus;
}

export interface RunResponse extends Run {
  incident_id?: string | null;
  provisional?: boolean;
  replayed?: boolean;
  detail?: string;
  pipeline?: Record<string, unknown>;
  store_mode?: string;
}

export interface EvidenceRef {
  id: string;
  run_id: string;
  kind: EvidenceKind;
  entity_ref: string;
  source_ref: string;
  raw_digest: string;
  observed_at?: string | null;
  window?: TimeWindow | null;
  adapter: string;
  join_method?: JoinMethod | null;
  quality: DataQuality;
  raw?: Record<string, unknown>;
  provenance?: string;
}

export interface ErrorBudget {
  horizon_s: number;
  allowance: number | null;
  spent: number | null;
  remaining: number | null;
  basis: BudgetBasis;
}

export interface ExclusionSummary {
  rule: string;
  removed_total: number;
  removed_bad: number;
}

export interface SliTierEvaluation {
  tier_name: string;
  short_window_s: number;
  long_window_s: number;
  good_short: number | null;
  bad_short: number | null;
  total_short: number | null;
  burn_short: number | null;
  good_long: number | null;
  bad_long: number | null;
  total_long: number | null;
  burn_long: number | null;
  threshold: number;
  page_decision: boolean | null;
  action?: string | null;
}

export interface SliEvaluation {
  id: string;
  scope: Scope;
  objective: number;
  method: SliMethod;
  window: TimeWindow;
  good: number | null;
  bad: number | null;
  total: number | null;
  unit: string;
  coverage: number | null;
  quality: DataQuality;
  config_version: string;
  exclusions: ExclusionSummary[];
  tiers: SliTierEvaluation[];
  budget?: ErrorBudget | null;
}

export interface FieldFinding {
  entity: string;
  field: string;
  previous: string | null;
  current: string | null;
  change_ref: string;
  evidence_refs: string[];
}

export interface CauseCandidate {
  id: string;
  mechanism: string;
  entity: string;
  field?: string | null;
  previous?: string | null;
  current?: string | null;
  change_ref?: string | null;
  fields: FieldFinding[];
  score?: number | null;
  support: string[];
  against: string[];
  missing: Record<string, unknown>[];
}

export interface CandidateSet {
  candidates: CauseCandidate[];
  ranking_version: string;
  ranking_basis: string;
}

export interface Attribution {
  id: string;
  decision: AttributionDecision;
  ranked_candidates: CandidateSet;
  findings: FieldFinding[];
  reason: string;
  alternative?: string | null;
  reviewer?: string | null;
  correction_ref?: string | null;
}

export interface GuardEntry {
  guard_id: string;
  outcome: GuardOutcome;
  reason_code: string;
  message: string;
  evidence_refs: string[];
  required_role?: string | null;
}

export interface GuardTrace {
  guards: GuardEntry[];
  effective_decision: GuardOutcome;
}

export interface PlannedAction {
  id: string;
  ladder_level: RecoveryLadder;
  operation: string;
  target: string;
  args: Record<string, unknown>;
  idempotency_class: IdempotencyClass;
  reversible: boolean;
  undo_description: string;
  radius: string;
  expected_effect: string;
  precondition: string;
  requires_approval: boolean;
  evidence_refs: string[];
  digest: string;
  guards?: GuardTrace | null;
}

export interface RecoveryPlan {
  plan_id: string;
  version: number;
  incident_id: string;
  actions: PlannedAction[];
  proposer: string;
  policy_version: string;
  approval_state: ApprovalState;
}

export interface EffectReceipt {
  command_id: string;
  status: ReceiptStatus;
  effect_key: string;
  target: string;
  before?: Record<string, unknown> | null;
  after?: Record<string, unknown> | null;
  provider_ref?: string | null;
  applied_at?: string | null;
  evidence_refs?: string[];
}

export interface Verification {
  id: string;
  action_ref: string;
  cause_removed: boolean | null;
  symptom_resolved: boolean | null;
  hold_start: string | null;
  hold_end: string | null;
  coverage: number | null;
  sli_refs: string[];
  sync_ref?: string | null;
  remaining_gap?: string | null;
  disposition: VerificationDisposition;
}

export interface IncidentClosure {
  verified_ref: string;
  actor: Actor;
  at: string;
  rationale: string;
  incident_budget?: ErrorBudget | null;
  config_version: string;
}

export interface ImpactSummary {
  observed: string;
  potential: string;
  users_failed_requests: number | null;
  merchant_count?: number | null;
  attempts: number | null;
  amplification?: number | null;
}

export interface IncidentView {
  incident_id: string;
  run_id: string;
  as_of: string;
  version: number;
  lifecycle: LifecycleState;
  processing: ProcessingStatus;
  decision: HumanDecisionState;
  severity: Severity;
  severity_reason: string;
  scope: Scope;
  impact: ImpactSummary | null;
  sli_refs: string[];
  attribution: Attribution | null;
  plans: RecoveryPlan[];
  verification: Verification | null;
  budget: ErrorBudget | null;
  gaps: string[];
  degraded_sources: string[];
  allowed_actions: string[];
  sli_summary?: SliEvaluation | null;
  provenance?: string;
  telemetry_source?: string;
}

export interface PageResponse<T> {
  items: T[];
  next_cursor: string | null;
}

export interface SuppressedObservation {
  run_id: string;
  incident_id: null;
  decision: string;
  sli: SliEvaluation;
  gaps: string[];
  allowed_actions: string[];
}

export interface EventEnvelope {
  event_id: string;
  stream_id: string;
  stream_version: number;
  event_type: string;
  schema_version: number;
  occurred_at: string;
  recorded_at: string;
  actor: Actor;
  entity_id: string;
  correlation_id: string;
  causation_id?: string | null;
  run_id: string;
  payload: Record<string, unknown>;
  evidence_refs: string[];
}

export interface TrajectoryStep {
  step_id: string;
  run_id: string;
  incident_id: string;
  step_index: number;
  input_digest: string;
  reasoning_summary: string;
  tool_name: string | null;
  arguments: Record<string, unknown>;
  result_ref: string | null;
  error: string | null;
  guard_trace: GuardTrace | null;
  duration_ms: number;
  input_tokens?: number | null;
  output_tokens?: number | null;
  stop_reason?: string | null;
  event_id?: string;
  stream_version?: number;
  recorded_at?: string;
}

export interface Outcome {
  command_id: string;
  status: ReceiptStatus;
  version?: number | null;
  receipt?: EffectReceipt | null;
  guard_trace?: GuardTrace | null;
  error?: string | null;
  detail?: string | null;
  replayed?: boolean;
}

export interface KillSwitchState {
  kill_enabled: boolean;
  version: number;
  store_mode?: string;
}

export interface PlatformAlert {
  code?: string;
  severity?: string;
  detail?: string;
  [key: string]: unknown;
}

export interface PlatformHealth {
  status: string;
  durable_store: boolean;
  telemetry_mode: string;
  kill_switch_enabled: boolean;
  alerts: PlatformAlert[];
  store_mode?: string;
  worker_health?: Record<string, unknown>;
  worker_status?: string;
  workers_active?: number;
  workers_stale?: number;
  outbox_pending?: number;
  outbox_ambiguous?: number;
}

export interface InvestigateStepSummary {
  step_id: string;
  step_index: number;
  tool_name: string | null;
  stop_reason: string | null;
  persisted: boolean;
}

export interface InvestigateResponse {
  incident_id: string;
  run_id: string;
  stop_reason: string;
  kill_switch_active: boolean;
  autonomy_level: AutonomyLevel;
  budget_used: Record<string, unknown>;
  proposal_refs: string[];
  trajectory_count: number;
  steps: InvestigateStepSummary[];
  real_remediation_enabled: boolean;
  reasoning_adapter?: string | null;
  reasoning_model?: string | null;
  fallback_used?: boolean;
  provider_failures?: string[];
  causal_explanation?: string | null;
  recommended_actions?: Record<string, unknown>[];
  question?: string | null;
  focus?: string;
  requested_by?: string | null;
  learning_review?: Record<string, unknown> | null;
}

export type InvestigateFocus = "all" | "metrics" | "logs" | "traces" | "changes";

export interface InvestigateRequest {
  question?: string | null;
  focus?: InvestigateFocus;
}

export interface SyntheticCatalogService {
  id: string;
  edge_service: string;
  mechanisms: string[];
}

export interface SyntheticCatalogMechanism {
  id: string;
  label?: string;
  description?: string;
  [key: string]: unknown;
}

export interface SyntheticCatalog {
  provenance: string;
  supported_services: SyntheticCatalogService[];
  mechanisms: SyntheticCatalogMechanism[];
  limits: Record<string, Record<string, unknown>>;
}

export interface SyntheticIncidentRequest {
  target_service: string;
  mechanism: string;
  request_volume: number;
  failure_rate: number;
  duration_s: number;
  seed?: number | null;
}

export interface SyntheticIncidentResponse {
  id: string;
  incident_id: string;
  dataset_ref: string;
  status: string;
  provenance: string;
  telemetry_source: string;
  provisional: boolean;
  replayed: boolean;
  parameters: Record<string, unknown>;
  sli_summary: Record<string, unknown> | null;
  impact_summary: Record<string, unknown> | null;
  pipeline: Record<string, unknown>;
  learning_review: Record<string, unknown> | null;
  store_mode?: string;
}

export interface IncidentBrief {
  incident_id: string;
  run_id: string;
  provenance: string;
  generated_by: string;
  as_of: string;
  version: number;
  problem: string;
  impact: string;
  cause: string;
  uncertainty: string[];
  next_action: string;
  evidence_refs: string[];
  learning_review?: Record<string, unknown> | null;
}

export interface IncidentRecommendationItem {
  advisory_status: string;
  execution_authorized: boolean;
  real_remediation_enabled: boolean;
  execution_blockers: string[];
  required_roles: string[];
  operator_guidance: string;
  action: Record<string, unknown>;
  guard_trace?: Record<string, unknown>;
  effective_decision?: string | null;
}

export interface IncidentRecommendationsResponse {
  incident_id: string;
  run_id: string;
  provenance: string;
  real_remediation_enabled: boolean;
  kill_switch_active: boolean;
  autonomy_level: AutonomyLevel;
  recommendations: IncidentRecommendationItem[];
}

export interface AnalyticsTimeSeriesPoint {
  timestamp: string;
  total: number;
  errors: number;
  error_rate: number;
  p95_latency_ms: number | null;
}

export interface AnalyticsTopologyNode {
  id: string;
  label: string;
  role: string;
}

export interface AnalyticsTopologyEdge {
  source: string;
  target: string;
  observation_type: string;
  evidence_refs: string[];
  error_count?: number;
  change_ref?: string;
  rationale?: string;
}

export interface IncidentAnalytics {
  incident_id: string;
  run_id: string;
  provenance: string;
  sli_summary: Record<string, unknown>;
  impact_summary: Record<string, unknown>;
  time_series: AnalyticsTimeSeriesPoint[];
  topology: {
    nodes: AnalyticsTopologyNode[];
    edges: AnalyticsTopologyEdge[];
  };
  gaps: string[];
}

export interface LearningReviewOption {
  ref: string;
  gap: string;
  question: string;
  evidence_refs: string[];
}

export interface LearningReview {
  options: LearningReviewOption[];
  selected_ref: string | null;
  correction_ref: string | null;
  contradictory_evidence: boolean;
}

export interface LearningDecisionResponse {
  incident_id: string;
  run_id: string;
  incident_version: number;
  learning_review: LearningReview | null;
}

export interface ReviewCorrectionRequest {
  before_ref: string;
  after_ref: string;
  rationale: string;
  evidence_refs: string[];
  supersedes?: string | null;
}

export interface ReviewCorrection {
  id: string;
  reviewer: string;
  rationale: string;
  version: number;
  valid_from: string;
  before: Record<string, unknown>;
  after: Record<string, unknown>;
  scope: Record<string, unknown>;
  evidence_refs: string[];
  feature_signature: string;
  supersedes: string | null;
}

export interface CorrectionItem {
  event_id: string;
  run_id: string;
  recorded_at: string;
  actor: Record<string, unknown>;
  proposal_ref: string;
  correction?: Record<string, unknown>;
  evidence_refs?: string[];
}

export interface PostIncidentReview {
  incident_id: string;
  run_id: string;
  timeline_event_ids: string[];
  corrections?: ReviewCorrection[];
  impact: ImpactSummary | null;
  budget: ErrorBudget | null;
  causal_narrative: string;
  gaps: string[];
  actions: EffectReceipt[];
  verification: Verification | null;
  evidence_refs: string[];
}

export interface CalibrationSummary {
  labelled_runs: number;
  metrics: Record<string, unknown>;
}

/* ---------- Request Payload Types ---------- */

export interface StartRunRequest {
  dataset_ref: string;
  reading?: RunReading;
  seed?: number | null;
}

export interface ApprovalRequest {
  decision: "approve" | "reject" | "edit" | "correct";
  action_digest: string;
  plan_version: number;
  rationale?: string;
  expires_at?: string | null;
}

export interface ControlRequest {
  level: AutonomyLevel;
}

export interface TransitionRequest {
  lifecycle: LifecycleState;
  rationale?: string;
}

export interface KillSwitchRequest {
  enabled: boolean;
  rationale?: string;
}

export interface ActionRequest {
  target: string;
  action_digest: string;
  plan_version: number;
  dry_run?: boolean;
  args?: Record<string, unknown>;
}

export interface RequestOptions {
  signal?: AbortSignal;
  timeoutMs?: number;
}
