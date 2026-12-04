/**
 * Frozen Steps F7, F8, and F9 shared TypeScript contracts owned exclusively by the coordinator.
 * Workers MUST import these exact interfaces and MUST NOT modify this file.
 */

import type {
  DataSourceMode,
  DeskApiClient,
  ErrorBody,
  EventEnvelope,
  IncidentClosure,
  IncidentView,
  KillSwitchState,
  LivezResponse,
  Outcome,
  PlatformHealth,
  PostIncidentReview,
  ReadyzResponse,
  CalibrationSummary,
  Verification,
} from "../api/index.ts";

/* ---------- Step F7: Approvals, Recovery, Verification & Closure Contracts ---------- */

export interface ActionableRefusalGuide {
  code: string;
  title: string;
  whyBlocked: string;
  stateRetained: string;
  requiredRole: string | null;
  nextSteps: readonly string[];
}

export interface RecoveryMutationState {
  submittingApproval: boolean;
  approvalError: ErrorBody | null;
  approvalRefusalGuide: ActionableRefusalGuide | null;
  approvalSuccessMessage: string | null;
  lastApprovalIdempotencyKey: string | null;
  lastApprovalVersion: number | null;
  lastApprovalRequest: {
    decision: "approve" | "reject" | "edit" | "correct";
    action_digest: string;
    plan_version: number;
    rationale: string;
  } | null;
  lastApprovalOutcome: Outcome | null;

  submittingAction: boolean;
  actionError: ErrorBody | null;
  actionRefusalGuide: ActionableRefusalGuide | null;
  actionSuccessMessage: string | null;
  lastActionIdempotencyKey: string | null;
  lastActionVersion: number | null;
  lastActionRequest: {
    target: string;
    action_digest: string;
    plan_version: number;
    dry_run: boolean;
    args: Record<string, unknown>;
  } | null;
  lastActionOutcome: Outcome | null;
}

export interface VerificationClosureState {
  submittingVerification: boolean;
  verificationError: ErrorBody | null;
  verificationResult: Verification | null;
  lastVerificationIdempotencyKey: string | null;

  submittingClosure: boolean;
  closureError: ErrorBody | null;
  closureRefusalGuide: ActionableRefusalGuide | null;
  closureResult: IncidentClosure | null;
  lastClosureIdempotencyKey: string | null;
  lastClosureVersion: number | null;
  lastClosureRationale: string | null;
}

export interface RecoveryPlanPanelProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  incident: IncidentView;
  killSwitch: KillSwitchState | null;
  platformHealth: PlatformHealth | null;
  onStateChanged?: () => void;
}

export interface VerificationClosurePanelProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  incident: IncidentView;
  platformHealth: PlatformHealth | null;
  onStateChanged?: () => void;
}

/* ---------- Step F8: Audit Timeline, Review/Learning & Platform Health Contracts ---------- */

export interface AuditTimelineState {
  events: EventEnvelope[];
  loading: boolean;
  error: ErrorBody | null;
}

export interface ReviewLearningState {
  review: PostIncidentReview | null;
  loadingReview: boolean;
  reviewError: ErrorBody | null;
  reviewUnavailableReason: string | null;

  evaluation: CalibrationSummary | null;
  loadingEvaluation: boolean;
  evaluationError: ErrorBody | null;
  evaluationUnavailableReason: string | null;
}

export interface PlatformProbeState {
  livez: LivezResponse | null;
  readyz: ReadyzResponse | null;
  health: PlatformHealth | null;
  killSwitch: KillSwitchState | null;
  loading: boolean;
  error: ErrorBody | null;
  lastCheckedAt: string | null;
}

export interface AuditTimelineProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  entityId: string | null;
}

export interface ReviewLearningPageProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  incidents: readonly IncidentView[];
  selectedIncidentId: string | null;
  onSelectIncident: (incidentId: string) => void;
}

export interface PlatformHealthPageProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  health: PlatformHealth | null;
  killSwitch: KillSwitchState | null;
  onRefreshBootstrap?: () => void;
}

/* ---------- Step F9: Lifecycle Stepper & Triage Brief Contracts (Coordinator) ---------- */

export type LifecycleStageKey =
  | "collect"
  | "observe"
  | "correlate"
  | "attribute"
  | "decide"
  | "remediate"
  | "verify"
  | "learn";

export type StageVisualStatus = "success" | "waiting" | "blocked" | "failed" | "unknown";

export interface LifecycleStageStep {
  key: LifecycleStageKey;
  label: string;
  status: StageVisualStatus;
  statusText: string;
  detail: string;
}
