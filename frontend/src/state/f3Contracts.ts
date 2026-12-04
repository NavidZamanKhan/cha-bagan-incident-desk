/**
 * Frozen Step F3 shared TypeScript contracts owned exclusively by the coordinator.
 * Workers import these types and MUST NOT modify this file.
 */

import type {
  DataSourceMode,
  DeskApiClient,
  ErrorBody,
  HumanDecisionState,
  IncidentView,
  KillSwitchState,
  LifecycleState,
  PlatformHealth,
  ProcessingStatus,
  RunReading,
  RunResponse,
  ScenarioCatalogResponse,
  Severity,
  SuppressedObservation,
} from "../api/index.ts";

/* ---------- Run Outcome Classification ---------- */

/**
 * Explicitly distinguishes an in-progress run from a completed suppressed run
 * (incident_id === null), a failed run, and an incident-producing run.
 */
export type RunOutcomeKind =
  | "idle"
  | "processing"
  | "incident_created"
  | "suppressed"
  | "failed";

/* ---------- Shared Filter & State Shapes (Agent 3 -> Agent 1) ---------- */

export interface IncidentFilters {
  severity: Severity | "ALL";
  lifecycle: LifecycleState | "ALL";
  query: string;
}

export interface LaunchScenarioInput {
  dataset_ref: string;
  reading: RunReading;
  seed: number | null;
}

export interface ScenarioLauncherState {
  catalog: ScenarioCatalogResponse | null;
  loadingCatalog: boolean;
  catalogError: ErrorBody | null;
  launching: boolean;
  launchError: ErrorBody | null;
  lastLaunchInput: LaunchScenarioInput | null;
  lastLaunchIdempotencyKey: string | null;
  activeRun: RunResponse | null;
  activeRunOutcome: RunOutcomeKind;
  suppressedObservation: SuppressedObservation | null;
  pollingRun: boolean;
  runError: ErrorBody | null;
}

export interface IncidentDeskState {
  incidents: IncidentView[];
  loadingList: boolean;
  listError: ErrorBody | null;
  selectedIncidentId: string | null;
  activeIncident: IncidentView | null;
  loadingDetail: boolean;
  detailError: ErrorBody | null;
  filters: IncidentFilters;
  lastUpdatedAt: string | null;
}

export interface UseScenarioLauncherResult {
  state: ScenarioLauncherState;
  reloadCatalog: () => Promise<void>;
  launchScenario: (input: LaunchScenarioInput) => Promise<RunResponse | null>;
  retryLastLaunch: () => Promise<RunResponse | null>;
  refreshActiveRun: () => Promise<void>;
}

export interface UseIncidentDeskResult {
  state: IncidentDeskState;
  filteredIncidents: IncidentView[];
  setFilters: (patch: Partial<IncidentFilters>) => void;
  resetFilters: () => void;
  refreshNow: () => Promise<void>;
}

/* ---------- Reusable Component Props (Agent 2 -> Agent 1) ---------- */

export interface SeverityIndicatorProps {
  severity: Severity | null | undefined;
  reason?: string | null;
  compact?: boolean;
}

export interface IncidentStatusStripProps {
  lifecycle: LifecycleState | null | undefined;
  processing: ProcessingStatus | null | undefined;
  decision: HumanDecisionState | null | undefined;
}

export interface GapsAndDegradationNoticeProps {
  gaps: readonly string[];
  degradedSources: readonly string[];
}

export interface AllowedActionsListProps {
  actions: readonly string[];
}

export interface IncidentCardProps {
  incident: IncidentView;
  selected: boolean;
  onSelect: (incidentId: string) => void;
}

export interface IncidentListProps {
  incidents: readonly IncidentView[];
  selectedIncidentId: string | null;
  loading: boolean;
  error: ErrorBody | null;
  onSelect: (incidentId: string) => void;
  onRetry?: () => void;
  emptyTitle?: string;
  emptyDescription?: string;
}

/* ---------- Page Component Props (Agent 1 -> Orchestrator App.tsx) ---------- */

export interface ScenariosPageProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  onOpenIncident: (incidentId: string) => void;
}

export interface IncidentDeskPageProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  selectedIncidentId: string | null;
  onSelectIncident: (incidentId: string | null) => void;
  onNavigateScenarios: () => void;
  killSwitch?: KillSwitchState | null;
  platformHealth?: PlatformHealth | null;
  onControlStateChanged?: () => void;
}
