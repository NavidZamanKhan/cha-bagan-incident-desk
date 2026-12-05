/**
 * Pure TypeScript Step F6 state store and controllers for AI Trajectory,
 * GuardTrace inspection, Incident Autonomy Control, and Global Kill Switch.
 *
 * Zero JSX and zero React imports so Node v26 native TypeScript tests import directly.
 *
 * Safety invariants:
 * - Strictly non-optimistic: confirmed autonomy & kill-switch state NEVER update
 *   before backend confirmation (`outcome.status === "applied"`).
 * - Zero local recomputation of guard traces, outcomes, or backend availability.
 * - Single-attempt mutations ONLY (zero auto-retries), duplicate-submit locked,
 *   preserving Idempotency-Key exclusively for explicit operator manual retry.
 * - Monotonic sequence counters + contextEpoch + AbortController discard stale
 *   responses across incident or mode switches.
 */

import {
  ApiError,
  generateIdempotencyKey,
  type AutonomyLevel,
  type DataSourceMode,
  type DeskApiClient,
  type ErrorBody,
  type GuardTrace,
  type IncidentView,
  type InvestigateResponse,
  type KillSwitchState,
  type Outcome,
  type PlatformHealth,
  type RecoveryLadder,
  type TrajectoryStep,
} from "../api/index.ts";
import { normalizeApiError } from "./deskStore.ts";
import type { AutonomyControlState, TrajectoryState } from "./f456Contracts.ts";

export interface ControlAvailabilityEntry {
  enabled: boolean;
  reason: string | null;
}

export interface LiveControlAvailability {
  incidentControl: ControlAvailabilityEntry;
  killSwitch: ControlAvailabilityEntry;
}

export interface IncidentActionGuardSummary {
  plan_id: string;
  plan_version: number;
  approval_state: string;
  action_id: string;
  operation: string;
  target: string;
  ladder_level: RecoveryLadder;
  guards: GuardTrace;
}

const SENSITIVE_KEY_PATTERN =
  /(?:token|secret|password|passwd|api[_-]?key|authorization|auth_header|credential|private[_-]?key)/i;

export function createInitialTrajectoryState(): TrajectoryState {
  return {
    steps: [],
    loading: false,
    error: null,
    investigating: false,
    investigateError: null,
    lastInvestigation: null,
    investigateUnavailableReason: null,
  };
}

export function createInitialAutonomyControlState(
  confirmedAutonomyLevel: AutonomyLevel | null = null,
): AutonomyControlState {
  return {
    confirmedAutonomyLevel,
    submittingAutonomy: false,
    autonomyError: null,
    lastAutonomyIdempotencyKey: null,
    lastAutonomyTargetLevel: null,
    autonomySuccessMessage: null,
    submittingKillSwitch: false,
    killSwitchError: null,
    lastKillSwitchIdempotencyKey: null,
    lastKillSwitchPayload: null,
    killSwitchSuccessMessage: null,
  };
}

/**
 * Evaluates backend-reported control availability for Incident Autonomy Control
 * and Global Kill Switch without fabricating capabilities.
 */
export function getLiveControlAvailability(
  mode: DataSourceMode,
  platformHealth: PlatformHealth | null,
  killSwitch: KillSwitchState | null,
): LiveControlAvailability {
  let incidentControl: ControlAvailabilityEntry = {
    enabled: true,
    reason: null,
  };
  let killSwitchAvailability: ControlAvailabilityEntry = {
    enabled: true,
    reason: null,
  };

  if (mode === "live" && platformHealth !== null && !platformHealth.durable_store) {
    const storeMode =
      typeof platformHealth.store_mode === "string" && platformHealth.store_mode.trim().length > 0
        ? platformHealth.store_mode.trim()
        : "unknown";
    incidentControl = {
      enabled: false,
      reason: `Incident autonomy control requires durable PostgreSQL store (current backend store_mode: ${storeMode})`,
    };
  }

  if (mode === "live" && killSwitch === null) {
    killSwitchAvailability = {
      enabled: false,
      reason: "Global kill-switch state/version unavailable from backend",
    };
  } else if (killSwitch === null) {
    killSwitchAvailability = {
      enabled: false,
      reason: "Global kill-switch state/version not yet loaded",
    };
  }

  return {
    incidentControl,
    killSwitch: killSwitchAvailability,
  };
}

/**
 * Extracts read-only guard traces attached to recovery plan actions on an IncidentView.
 * Never recomputes or modifies backend GuardTrace outcomes.
 */
export function extractIncidentActionGuards(
  incident: IncidentView,
): IncidentActionGuardSummary[] {
  const summaries: IncidentActionGuardSummary[] = [];
  for (const plan of incident.plans) {
    for (const action of plan.actions) {
      if (action.guards) {
        summaries.push({
          plan_id: plan.plan_id,
          plan_version: plan.version,
          approval_state: plan.approval_state,
          action_id: action.id,
          operation: action.operation,
          target: action.target,
          ladder_level: action.ladder_level,
          guards: action.guards,
        });
      }
    }
  }
  return summaries;
}

function redactValue(value: unknown, depth = 0): unknown {
  if (depth > 8 || value === null || value === undefined) {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactValue(item, depth + 1));
  }
  if (typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
      if (SENSITIVE_KEY_PATTERN.test(key)) {
        out[key] = "[REDACTED]";
      } else {
        out[key] = redactValue(entry, depth + 1);
      }
    }
    return out;
  }
  return value;
}

/**
 * Defense-in-depth redaction for TrajectoryStep.arguments before displaying JSON.
 */
export function redactStepArguments(
  args: Record<string, unknown>,
): Record<string, unknown> {
  return redactValue(args, 0) as Record<string, unknown>;
}

export function formatRedactedArgumentsJson(args: Record<string, unknown>): string {
  try {
    return JSON.stringify(redactStepArguments(args), null, 2);
  } catch {
    return "{}";
  }
}

function extractInvestigateUnavailableReason(err: unknown): string | null {
  if (err instanceof ApiError && (err.status === 503 || err.endpointUnavailable)) {
    const detail = err.detail.trim();
    const message = err.message.trim();
    if (detail.length > 0 && message.length > 0 && detail !== message) {
      return `${message} — ${detail}`;
    }
    if (detail.length > 0) {
      return detail;
    }
    if (message.length > 0) {
      return message;
    }
    return `Bounded investigation unavailable (HTTP ${err.status}).`;
  }
  return null;
}

function outcomeToNonAppliedError(
  outcome: Outcome,
  actionLabel: string,
): ErrorBody {
  const code =
    typeof outcome.error === "string" && outcome.error.trim().length > 0
      ? outcome.error.trim()
      : `OUTCOME_${outcome.status.toUpperCase()}`;

  const firstNonPassGuard = outcome.guard_trace?.guards.find((g) => g.outcome !== "pass");
  const detail =
    typeof outcome.detail === "string" && outcome.detail.trim().length > 0
      ? outcome.detail.trim()
      : firstNonPassGuard
        ? `${firstNonPassGuard.reason_code}: ${firstNonPassGuard.message}`
        : `Backend returned command outcome status "${outcome.status}" without applying changes.`;

  return {
    error: code,
    message: `${actionLabel} was not applied (status: ${outcome.status}).`,
    detail,
  };
}

export class TrajectoryController {
  private client: DeskApiClient;
  private mode: DataSourceMode;
  private incidentId: string | null;
  private state: TrajectoryState;
  private readonly listeners: Set<(state: TrajectoryState) => void>;

  private contextEpoch: number;
  private loadSeq: number;
  private investigateSeq: number;
  private loadAbort: AbortController | null;
  private investigateAbort: AbortController | null;
  private disposed: boolean;

  constructor(
    client: DeskApiClient,
    mode: DataSourceMode,
    incidentId: string | null = null,
  ) {
    this.client = client;
    this.mode = mode;
    this.incidentId = incidentId;
    this.state = createInitialTrajectoryState();
    this.listeners = new Set();

    this.contextEpoch = 0;
    this.loadSeq = 0;
    this.investigateSeq = 0;
    this.loadAbort = null;
    this.investigateAbort = null;
    this.disposed = false;
  }

  getState(): TrajectoryState {
    return this.state;
  }

  getMode(): DataSourceMode {
    return this.mode;
  }

  getIncidentId(): string | null {
    return this.incidentId;
  }

  isDisposed(): boolean {
    return this.disposed;
  }

  subscribe(listener: (state: TrajectoryState) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private emit(): void {
    if (this.disposed) {
      return;
    }
    const snapshot = this.state;
    for (const listener of this.listeners) {
      listener(snapshot);
    }
  }

  private patchState(patch: Partial<TrajectoryState>): void {
    this.state = { ...this.state, ...patch };
    this.emit();
  }

  private abortAll(): void {
    this.loadAbort?.abort();
    this.loadAbort = null;
    this.investigateAbort?.abort();
    this.investigateAbort = null;
  }

  /**
   * Switches client, mode, or incidentId: aborts all in-flight requests, bumps contextEpoch
   * and sequence counters, and resets state so stale responses NEVER leak across contexts.
   */
  setContext(
    nextClient: DeskApiClient,
    nextMode: DataSourceMode,
    nextIncidentId: string | null,
  ): void {
    if (this.disposed) {
      return;
    }
    if (
      nextClient === this.client &&
      nextMode === this.mode &&
      nextIncidentId === this.incidentId
    ) {
      return;
    }
    this.abortAll();
    this.contextEpoch += 1;
    this.loadSeq += 1;
    this.investigateSeq += 1;
    this.client = nextClient;
    this.mode = nextMode;
    this.incidentId = nextIncidentId;
    this.state = createInitialTrajectoryState();
    this.emit();
  }

  async loadTrajectory(targetIncidentId?: string): Promise<TrajectoryStep[] | null> {
    if (this.disposed) {
      return null;
    }
    if (targetIncidentId !== undefined && targetIncidentId !== this.incidentId) {
      this.setContext(this.client, this.mode, targetIncidentId);
    }
    const id = this.incidentId;
    if (!id) {
      return null;
    }

    this.loadAbort?.abort();
    const ac = new AbortController();
    this.loadAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.loadSeq;
    const client = this.client;

    this.patchState({
      loading: true,
      error: null,
    });

    try {
      const page = await client.getTrajectory(id, { signal: ac.signal });
      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.loadSeq ||
        ac.signal.aborted
      ) {
        return null;
      }
      const chronological = [...page.items].sort((a, b) => a.step_index - b.step_index);
      this.patchState({
        steps: chronological,
        loading: false,
        error: null,
      });
      return chronological;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.loadSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ loading: false });
        return null;
      }
      this.patchState({
        loading: false,
        error: normalized,
      });
      return null;
    }
  }

  async investigate(
    targetIncidentId?: string,
    request?: import("../api/types.ts").InvestigateRequest,
  ): Promise<InvestigateResponse | null> {
    if (this.disposed) {
      return null;
    }
    if (targetIncidentId !== undefined && targetIncidentId !== this.incidentId) {
      this.setContext(this.client, this.mode, targetIncidentId);
    }
    const id = this.incidentId;
    if (!id || this.state.investigating) {
      return null;
    }

    this.investigateAbort?.abort();
    const ac = new AbortController();
    this.investigateAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.investigateSeq;
    const client = this.client;

    this.patchState({
      investigating: true,
      investigateError: null,
      investigateUnavailableReason: null,
    });

    try {
      // Strictly single-attempt bounded investigation dispatch.
      const result = await client.investigateIncident(id, request, {
        signal: ac.signal,
        timeoutMs: 60_000,
      });
      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.investigateSeq ||
        ac.signal.aborted
      ) {
        return null;
      }
      this.patchState({
        investigating: false,
        investigateError: null,
        investigateUnavailableReason: null,
        lastInvestigation: result,
      });

      // Reload persisted trajectory steps on success (never fabricate steps locally).
      if (!this.disposed && epoch === this.contextEpoch) {
        await this.loadTrajectory(id);
      }
      return result;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.investigateSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ investigating: false });
        return null;
      }
      const unavailableReason = extractInvestigateUnavailableReason(err);
      this.patchState({
        investigating: false,
        investigateError: normalized,
        investigateUnavailableReason: unavailableReason,
      });
      return null;
    }
  }

  dispose(): void {
    this.disposed = true;
    this.abortAll();
    this.listeners.clear();
  }
}

export interface AutonomyControlControllerOptions {
  initialConfirmedLevel?: AutonomyLevel | null;
  onStateChanged?: () => void;
}

export class AutonomyControlController {
  private client: DeskApiClient;
  private mode: DataSourceMode;
  private incidentId: string | null;
  private onStateChanged?: () => void;
  private state: AutonomyControlState;
  private readonly listeners: Set<(state: AutonomyControlState) => void>;

  private contextEpoch: number;
  private autonomySeq: number;
  private killSwitchSeq: number;
  private autonomyAbort: AbortController | null;
  private killSwitchAbort: AbortController | null;
  private disposed: boolean;

  constructor(
    client: DeskApiClient,
    mode: DataSourceMode,
    incidentId: string | null = null,
    options: AutonomyControlControllerOptions = {},
  ) {
    this.client = client;
    this.mode = mode;
    this.incidentId = incidentId;
    this.onStateChanged = options.onStateChanged;
    this.state = createInitialAutonomyControlState(options.initialConfirmedLevel ?? null);
    this.listeners = new Set();

    this.contextEpoch = 0;
    this.autonomySeq = 0;
    this.killSwitchSeq = 0;
    this.autonomyAbort = null;
    this.killSwitchAbort = null;
    this.disposed = false;
  }

  getState(): AutonomyControlState {
    return this.state;
  }

  getMode(): DataSourceMode {
    return this.mode;
  }

  getIncidentId(): string | null {
    return this.incidentId;
  }

  isDisposed(): boolean {
    return this.disposed;
  }

  setOnStateChanged(callback?: () => void): void {
    this.onStateChanged = callback;
  }

  subscribe(listener: (state: AutonomyControlState) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private emit(): void {
    if (this.disposed) {
      return;
    }
    const snapshot = this.state;
    for (const listener of this.listeners) {
      listener(snapshot);
    }
  }

  private patchState(patch: Partial<AutonomyControlState>): void {
    this.state = { ...this.state, ...patch };
    this.emit();
  }

  private abortAll(): void {
    this.autonomyAbort?.abort();
    this.autonomyAbort = null;
    this.killSwitchAbort?.abort();
    this.killSwitchAbort = null;
  }

  /**
   * Switches client, mode, or incidentId: aborts in-flight mutations, bumps contextEpoch
   * and sequence counters, and resets state cleanly so stale responses are discarded.
   */
  setContext(
    nextClient: DeskApiClient,
    nextMode: DataSourceMode,
    nextIncidentId: string | null,
    initialConfirmedLevel: AutonomyLevel | null = null,
  ): void {
    if (this.disposed) {
      return;
    }
    if (
      nextClient === this.client &&
      nextMode === this.mode &&
      nextIncidentId === this.incidentId
    ) {
      return;
    }
    this.abortAll();
    this.contextEpoch += 1;
    this.autonomySeq += 1;
    this.killSwitchSeq += 1;
    this.client = nextClient;
    this.mode = nextMode;
    this.incidentId = nextIncidentId;
    this.state = createInitialAutonomyControlState(initialConfirmedLevel);
    this.emit();
  }

  async setControl(
    incidentId: string,
    level: AutonomyLevel,
    ifMatch: number,
  ): Promise<Outcome | null> {
    if (this.disposed || this.state.submittingAutonomy) {
      return null;
    }
    const idempotencyKey = generateIdempotencyKey("ctrl");
    return this.executeControl(incidentId, level, ifMatch, idempotencyKey);
  }

  async retryLastControl(
    incidentId: string,
    ifMatch: number,
  ): Promise<Outcome | null> {
    if (this.disposed || this.state.submittingAutonomy) {
      return null;
    }
    const key = this.state.lastAutonomyIdempotencyKey;
    const targetLevel = this.state.lastAutonomyTargetLevel;
    if (key === null || targetLevel === null) {
      return null;
    }
    return this.executeControl(incidentId, targetLevel, ifMatch, key);
  }

  private async executeControl(
    incidentId: string,
    level: AutonomyLevel,
    ifMatch: number,
    idempotencyKey: string,
  ): Promise<Outcome | null> {
    if (this.disposed || this.state.submittingAutonomy) {
      return null;
    }

    this.autonomyAbort?.abort();
    const ac = new AbortController();
    this.autonomyAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.autonomySeq;
    const client = this.client;

    // Strictly NON-OPTIMISTIC: confirmedAutonomyLevel MUST remain unchanged while pending.
    this.patchState({
      submittingAutonomy: true,
      autonomyError: null,
      autonomySuccessMessage: null,
      lastAutonomyIdempotencyKey: idempotencyKey,
      lastAutonomyTargetLevel: level,
    });

    try {
      const outcome = await client.setControl(
        incidentId,
        { level },
        ifMatch,
        idempotencyKey,
        { signal: ac.signal },
      );

      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.autonomySeq ||
        ac.signal.aborted
      ) {
        return null;
      }

      if (outcome.status === "applied") {
        const versionSuffix =
          outcome.version !== null && outcome.version !== undefined
            ? ` (v${outcome.version})`
            : "";
        const replaySuffix = outcome.replayed ? " [replayed]" : "";
        this.patchState({
          confirmedAutonomyLevel: level,
          submittingAutonomy: false,
          autonomyError: null,
          lastAutonomyIdempotencyKey: null,
          lastAutonomyTargetLevel: null,
          autonomySuccessMessage: `Autonomy level confirmed as ${level}${versionSuffix}${replaySuffix}.`,
        });
        this.onStateChanged?.();
        return outcome;
      }

      // Non-applied outcome (refused/failed/pending/unknown): keep confirmedAutonomyLevel untouched!
      this.patchState({
        submittingAutonomy: false,
        autonomyError: outcomeToNonAppliedError(outcome, `Autonomy level change to ${level}`),
        autonomySuccessMessage: null,
      });
      return outcome;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.autonomySeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ submittingAutonomy: false });
        return null;
      }
      // Keep confirmedAutonomyLevel untouched and preserve Idempotency-Key for explicit retry.
      this.patchState({
        submittingAutonomy: false,
        autonomyError: normalized,
        autonomySuccessMessage: null,
      });
      return null;
    }
  }

  async setKillSwitch(
    enabled: boolean,
    rationale: string,
    ifMatch: number,
  ): Promise<Outcome | null> {
    if (this.disposed || this.state.submittingKillSwitch) {
      return null;
    }
    const trimmedRationale = rationale.trim();
    if (trimmedRationale.length === 0) {
      this.patchState({
        killSwitchError: {
          error: "RATIONALE_REQUIRED",
          message: "Operator rationale is required to change the global kill switch.",
          detail: "Enter a non-empty audit rationale before submitting a kill-switch mutation.",
        },
        killSwitchSuccessMessage: null,
      });
      return null;
    }
    const idempotencyKey = generateIdempotencyKey("kill");
    return this.executeKillSwitch(enabled, trimmedRationale, ifMatch, idempotencyKey);
  }

  async retryLastKillSwitch(ifMatch: number): Promise<Outcome | null> {
    if (this.disposed || this.state.submittingKillSwitch) {
      return null;
    }
    const key = this.state.lastKillSwitchIdempotencyKey;
    const payload = this.state.lastKillSwitchPayload;
    if (key === null || payload === null) {
      return null;
    }
    return this.executeKillSwitch(payload.enabled, payload.rationale, ifMatch, key);
  }

  private async executeKillSwitch(
    enabled: boolean,
    rationale: string,
    ifMatch: number,
    idempotencyKey: string,
  ): Promise<Outcome | null> {
    if (this.disposed || this.state.submittingKillSwitch) {
      return null;
    }

    this.killSwitchAbort?.abort();
    const ac = new AbortController();
    this.killSwitchAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.killSwitchSeq;
    const client = this.client;

    // Strictly NON-OPTIMISTIC: displayed kill-switch state remains at last backend-confirmed prop.
    this.patchState({
      submittingKillSwitch: true,
      killSwitchError: null,
      killSwitchSuccessMessage: null,
      lastKillSwitchIdempotencyKey: idempotencyKey,
      lastKillSwitchPayload: { enabled, rationale },
    });

    try {
      const outcome = await client.setKillSwitch(
        { enabled, rationale },
        ifMatch,
        idempotencyKey,
        { signal: ac.signal },
      );

      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.killSwitchSeq ||
        ac.signal.aborted
      ) {
        return null;
      }

      if (outcome.status === "applied") {
        const versionSuffix =
          outcome.version !== null && outcome.version !== undefined
            ? ` (v${outcome.version})`
            : "";
        const replaySuffix = outcome.replayed ? " [replayed]" : "";
        const stateLabel = enabled ? "ACTIVE — L0" : "INACTIVE";
        this.patchState({
          submittingKillSwitch: false,
          killSwitchError: null,
          lastKillSwitchIdempotencyKey: null,
          lastKillSwitchPayload: null,
          killSwitchSuccessMessage: `Global kill switch confirmed ${stateLabel}${versionSuffix}${replaySuffix}.`,
        });
        this.onStateChanged?.();
        return outcome;
      }

      // Non-applied outcome: do NOT trigger onStateChanged or claim confirmation.
      this.patchState({
        submittingKillSwitch: false,
        killSwitchError: outcomeToNonAppliedError(
          outcome,
          `Global kill-switch change (${enabled ? "enable" : "disable"})`,
        ),
        killSwitchSuccessMessage: null,
      });
      return outcome;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.killSwitchSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ submittingKillSwitch: false });
        return null;
      }
      // Preserve Idempotency-Key & payload for explicit operator manual retry.
      this.patchState({
        submittingKillSwitch: false,
        killSwitchError: normalized,
        killSwitchSuccessMessage: null,
      });
      return null;
    }
  }

  dispose(): void {
    this.disposed = true;
    this.abortAll();
    this.listeners.clear();
  }
}
