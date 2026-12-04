/**
 * Frozen Steps F4, F5, and F6 shared TypeScript contracts owned exclusively by the coordinator.
 * Workers MUST import these exact interfaces and MUST NOT modify this file.
 */

import type {
  Attribution,
  AutonomyLevel,
  DataSourceMode,
  DeskApiClient,
  ErrorBody,
  ErrorBudget,
  EvidenceRef,
  ImpactSummary,
  IncidentView,
  InvestigateResponse,
  KillSwitchState,
  PlatformHealth,
  RecoveryPlan,
  Scope,
  Severity,
  SliEvaluation,
  TrajectoryStep,
} from "../api/index.ts";

/* ---------- Step F4: SLO, Impact & Topology Contracts ---------- */

export type TopologyProvenance = "observed" | "inferred";

export interface TopologyNode {
  id: string;
  label: string;
  kind: "route" | "service" | "target" | "infrastructure";
  provenance: TopologyProvenance;
  sourceLabel: string;
  degraded: boolean;
}

export interface TopologyEdge {
  id: string;
  fromId: string;
  toId: string;
  relation: string;
  provenance: TopologyProvenance;
  evidenceNote: string;
}

export interface TopologyGraphView {
  nodes: TopologyNode[];
  edges: TopologyEdge[];
  affectedRoutes: string[];
}

export interface SliPanelProps {
  sliSummary: SliEvaluation | null | undefined;
  budget: ErrorBudget | null | undefined;
  sliRefs: readonly string[];
  gaps: readonly string[];
}

export interface ImpactPanelProps {
  impact: ImpactSummary | null;
  scope: Scope;
  severity: Severity;
  severityReason: string;
}

export interface TopologyViewProps {
  scope: Scope;
  attribution: Attribution | null;
  plans: readonly RecoveryPlan[];
  degradedSources: readonly string[];
}

/* ---------- Step F5: Evidence Explorer, Attribution & Config Diff Contracts ---------- */

export interface EvidenceLookupEntry {
  ref: string;
  loading: boolean;
  data: EvidenceRef | null;
  error: ErrorBody | null;
}

export interface EvidenceExplorerProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  incident: IncidentView;
}

export interface AttributionPanelProps {
  attribution: Attribution | null;
  incidentId: string;
  version: number;
  mode: DataSourceMode;
}

/* ---------- Step F6: AI Trajectory, Autonomy & Guardrail Controls Contracts ---------- */

export interface TrajectoryState {
  steps: TrajectoryStep[];
  loading: boolean;
  error: ErrorBody | null;
  investigating: boolean;
  investigateError: ErrorBody | null;
  lastInvestigation: InvestigateResponse | null;
  investigateUnavailableReason: string | null;
}

export interface AutonomyControlState {
  confirmedAutonomyLevel: AutonomyLevel | null;
  submittingAutonomy: boolean;
  autonomyError: ErrorBody | null;
  lastAutonomyIdempotencyKey: string | null;
  lastAutonomyTargetLevel: AutonomyLevel | null;
  autonomySuccessMessage: string | null;
  submittingKillSwitch: boolean;
  killSwitchError: ErrorBody | null;
  lastKillSwitchIdempotencyKey: string | null;
  lastKillSwitchPayload: { enabled: boolean; rationale: string } | null;
  killSwitchSuccessMessage: string | null;
}

export interface TrajectoryPanelProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  incidentId: string;
  onInvestigationComplete?: () => void;
}

export interface AutonomyControlsProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  incident: IncidentView;
  killSwitch: KillSwitchState | null;
  platformHealth: PlatformHealth | null;
  onStateChanged?: () => void;
}
