/**
 * Pure TypeScript Step F3 state store and controllers for Scenario Launcher and Incident Command Desk.
 * Zero JSX and zero React imports so Node v26 native TypeScript tests can import directly.
 *
 * Guarantees:
 * - Zero local recomputation of SLI, severity, guard traces, or outcomes.
 * - Single-attempt mutations with explicit idempotency-key reuse only on user-triggered retry.
 * - Duplicate submission prevention while a launch mutation is in flight.
 * - Monotonic sequence counters + modeEpoch + AbortController stale-response rejection.
 * - Explicit mode separation: live failures NEVER fall back to mock data.
 */

import {
  ApiError,
  ResponseValidationError,
  createPoller,
  generateIdempotencyKey,
  isCanonicalErrorBody,
  type DataSourceMode,
  type DeskApiClient,
  type ErrorBody,
  type IncidentView,
  type PollerHandle,
  type RunResponse,
  type Severity,
  type StartRunRequest,
} from "../api/index.ts";
import type {
  IncidentDeskState,
  IncidentFilters,
  LaunchScenarioInput,
  RunOutcomeKind,
  ScenarioLauncherState,
} from "./f3Contracts.ts";

export const DEFAULT_INCIDENT_FILTERS: IncidentFilters = Object.freeze({
  severity: "ALL",
  lifecycle: "ALL",
  query: "",
});

const SEVERITY_RANK: Readonly<Record<Severity, number>> = Object.freeze({
  "SEV-1": 0,
  "SEV-2": 1,
  "SEV-3": 2,
  UNATTRIBUTED: 3,
});

function isAbortLikeError(err: unknown): boolean {
  if (err instanceof ApiError && err.aborted) {
    return true;
  }
  if (typeof err === "object" && err !== null) {
    const name = (err as { name?: unknown }).name;
    if (name === "AbortError") {
      return true;
    }
  }
  return false;
}

/**
 * Classifies a backend RunResponse into an explicit UI outcome kind.
 * Strictly distinguishes active processing (queued/running) from completed suppressed runs.
 */
export function classifyRunOutcome(run: RunResponse | null): RunOutcomeKind {
  if (run === null) {
    return "idle";
  }
  if (typeof run.incident_id === "string" && run.incident_id.trim().length > 0) {
    return "incident_created";
  }
  if (run.status === "failed") {
    return "failed";
  }
  if (run.status === "queued" || run.status === "running") {
    return "processing";
  }
  if (run.status === "completed" || run.status === "degraded") {
    return "suppressed";
  }
  return "processing";
}

/**
 * Normalizes API/runtime errors into the canonical 3-field ErrorBody.
 * Returns null for intentionally aborted requests (mode switch, selection change, unmount).
 */
export function normalizeApiError(err: unknown): ErrorBody | null {
  if (isAbortLikeError(err)) {
    return null;
  }
  if (err instanceof ApiError) {
    return err.toErrorBody();
  }
  if (err instanceof ResponseValidationError) {
    return {
      error: "INVALID_RESPONSE_SCHEMA",
      message: "Backend response failed runtime contract validation.",
      detail: err.message,
    };
  }
  if (isCanonicalErrorBody(err)) {
    return {
      error: err.error,
      message: err.message,
      detail: err.detail,
    };
  }
  if (err instanceof Error) {
    const msg = err.message.trim();
    return {
      error: "UNEXPECTED_ERROR",
      message: msg.length > 0 ? msg : "Unexpected client error.",
      detail: msg.length > 0 ? msg : err.name,
    };
  }
  return {
    error: "UNEXPECTED_ERROR",
    message: "Unexpected error occurred.",
    detail: String(err),
  };
}

/**
 * Pure backend-field filtering without mutating incidents or recomputing severity/SLI/guards.
 */
export function filterIncidents(
  incidents: readonly IncidentView[],
  filters: IncidentFilters,
): IncidentView[] {
  const query = filters.query.trim().toLowerCase();

  return incidents.filter((incident) => {
    if (filters.severity !== "ALL" && incident.severity !== filters.severity) {
      return false;
    }
    if (filters.lifecycle !== "ALL" && incident.lifecycle !== filters.lifecycle) {
      return false;
    }
    if (query.length === 0) {
      return true;
    }

    const searchableFields: Array<string | null | undefined> = [
      incident.incident_id,
      incident.run_id,
      incident.severity,
      incident.severity_reason,
      incident.lifecycle,
      incident.processing,
      incident.decision,
      incident.scope.environment,
      incident.scope.service,
      incident.scope.route,
      incident.scope.merchant,
      incident.scope.cluster,
      incident.scope.subset,
      incident.scope.pod,
      incident.attribution?.reason,
      incident.impact?.observed,
    ];

    return searchableFields.some(
      (field) => typeof field === "string" && field.toLowerCase().includes(query),
    );
  });
}

/**
 * Pure backend-field sorting: severity rank -> as_of descending -> incident_id ascending.
 * Preserves all incident objects and null values verbatim without mutation.
 */
export function sortIncidents(incidents: readonly IncidentView[]): IncidentView[] {
  return [...incidents].sort((a, b) => {
    const rankA = SEVERITY_RANK[a.severity] ?? 99;
    const rankB = SEVERITY_RANK[b.severity] ?? 99;
    if (rankA !== rankB) {
      return rankA - rankB;
    }

    const timeA = Date.parse(a.as_of);
    const timeB = Date.parse(b.as_of);
    if (Number.isFinite(timeA) && Number.isFinite(timeB) && timeA !== timeB) {
      return timeB - timeA;
    }
    if (a.as_of !== b.as_of) {
      return b.as_of.localeCompare(a.as_of);
    }

    return a.incident_id.localeCompare(b.incident_id);
  });
}

export function createInitialScenarioState(): ScenarioLauncherState {
  return {
    catalog: null,
    loadingCatalog: false,
    catalogError: null,
    launching: false,
    launchError: null,
    lastLaunchInput: null,
    lastLaunchIdempotencyKey: null,
    activeRun: null,
    activeRunOutcome: "idle",
    suppressedObservation: null,
    pollingRun: false,
    runError: null,
  };
}

export function createInitialDeskState(
  selectedIncidentId: string | null = null,
): IncidentDeskState {
  return {
    incidents: [],
    loadingList: false,
    listError: null,
    selectedIncidentId,
    activeIncident: null,
    loadingDetail: false,
    detailError: null,
    filters: { ...DEFAULT_INCIDENT_FILTERS },
    lastUpdatedAt: null,
  };
}

function linkExternalSignal(
  externalSignal: AbortSignal | undefined,
  controller: AbortController,
): () => void {
  if (!externalSignal) {
    return () => {};
  }
  if (externalSignal.aborted) {
    controller.abort();
    return () => {};
  }
  const onAbort = () => controller.abort();
  externalSignal.addEventListener("abort", onAbort, { once: true });
  return () => {
    externalSignal.removeEventListener("abort", onAbort);
  };
}

export interface ScenarioLauncherControllerOptions {
  pollIntervalMs?: number;
}

export class ScenarioLauncherController {
  private client: DeskApiClient;
  private mode: DataSourceMode;
  private readonly pollIntervalMs: number;
  private state: ScenarioLauncherState;
  private readonly listeners: Set<(state: ScenarioLauncherState) => void>;

  private modeEpoch: number;
  private catalogSeq: number;
  private launchSeq: number;
  private runSeq: number;

  private catalogAbort: AbortController | null;
  private launchAbort: AbortController | null;
  private runAbort: AbortController | null;
  private suppressedAbort: AbortController | null;
  private runPoller: PollerHandle | null;
  private disposed: boolean;

  constructor(
    client: DeskApiClient,
    mode: DataSourceMode,
    options: ScenarioLauncherControllerOptions = {},
  ) {
    this.client = client;
    this.mode = mode;
    this.pollIntervalMs = options.pollIntervalMs ?? 1500;
    this.state = createInitialScenarioState();
    this.listeners = new Set();

    this.modeEpoch = 0;
    this.catalogSeq = 0;
    this.launchSeq = 0;
    this.runSeq = 0;

    this.catalogAbort = null;
    this.launchAbort = null;
    this.runAbort = null;
    this.suppressedAbort = null;
    this.runPoller = null;
    this.disposed = false;
  }

  getState(): ScenarioLauncherState {
    return this.state;
  }

  getMode(): DataSourceMode {
    return this.mode;
  }

  isDisposed(): boolean {
    return this.disposed;
  }

  subscribe(listener: (state: ScenarioLauncherState) => void): () => void {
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

  private patchState(patch: Partial<ScenarioLauncherState>): void {
    this.state = { ...this.state, ...patch };
    this.emit();
  }

  private stopRunPoller(): void {
    if (this.runPoller !== null) {
      this.runPoller.stop();
      this.runPoller = null;
    }
  }

  private abortAll(): void {
    this.stopRunPoller();
    this.catalogAbort?.abort();
    this.catalogAbort = null;
    this.launchAbort?.abort();
    this.launchAbort = null;
    this.runAbort?.abort();
    this.runAbort = null;
    this.suppressedAbort?.abort();
    this.suppressedAbort = null;
  }

  /**
   * Switches client/mode immediately: aborts all in-flight requests, stops active pollers,
   * increments modeEpoch and sequence counters, and clears all stale state.
   */
  setClient(nextClient: DeskApiClient, nextMode: DataSourceMode): void {
    if (this.disposed) {
      return;
    }
    this.abortAll();
    this.modeEpoch += 1;
    this.catalogSeq += 1;
    this.launchSeq += 1;
    this.runSeq += 1;
    this.client = nextClient;
    this.mode = nextMode;
    this.state = createInitialScenarioState();
    this.emit();
  }

  async loadCatalog(): Promise<void> {
    if (this.disposed) {
      return;
    }
    this.catalogAbort?.abort();
    const ac = new AbortController();
    this.catalogAbort = ac;

    const epoch = this.modeEpoch;
    const seq = ++this.catalogSeq;
    const client = this.client;

    this.patchState({
      loadingCatalog: true,
      catalogError: null,
    });

    try {
      const catalog = await client.listScenarios({ signal: ac.signal });
      if (this.disposed || epoch !== this.modeEpoch || seq !== this.catalogSeq || ac.signal.aborted) {
        return;
      }
      this.patchState({
        catalog,
        loadingCatalog: false,
        catalogError: null,
      });
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.modeEpoch || seq !== this.catalogSeq) {
        return;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ loadingCatalog: false });
        return;
      }
      // Never auto-switch from live to mock on failure.
      this.patchState({
        loadingCatalog: false,
        catalogError: normalized,
      });
    }
  }

  async launchScenario(input: LaunchScenarioInput): Promise<RunResponse | null> {
    if (this.disposed || this.state.launching) {
      return null;
    }
    const idempotencyKey = generateIdempotencyKey("run");
    return this.executeLaunch(input, idempotencyKey);
  }

  async retryLastLaunch(): Promise<RunResponse | null> {
    if (this.disposed || this.state.launching) {
      return null;
    }
    const lastInput = this.state.lastLaunchInput;
    const lastKey = this.state.lastLaunchIdempotencyKey;
    if (lastInput === null || lastKey === null) {
      return null;
    }
    return this.executeLaunch(lastInput, lastKey);
  }

  private async executeLaunch(
    input: LaunchScenarioInput,
    idempotencyKey: string,
  ): Promise<RunResponse | null> {
    if (this.disposed || this.state.launching) {
      return null;
    }

    this.stopRunPoller();
    this.runAbort?.abort();
    this.runAbort = null;
    this.suppressedAbort?.abort();
    this.suppressedAbort = null;
    this.launchAbort?.abort();

    const ac = new AbortController();
    this.launchAbort = ac;

    const epoch = this.modeEpoch;
    const seq = ++this.launchSeq;
    const runSeqAtLaunch = ++this.runSeq;
    const client = this.client;

    const normalizedInput: LaunchScenarioInput = {
      dataset_ref: input.dataset_ref,
      reading: input.reading,
      seed: input.seed,
    };

    this.patchState({
      launching: true,
      launchError: null,
      lastLaunchInput: normalizedInput,
      lastLaunchIdempotencyKey: idempotencyKey,
      runError: null,
      pollingRun: false,
    });

    const req: StartRunRequest = {
      dataset_ref: normalizedInput.dataset_ref,
      reading: normalizedInput.reading,
      seed: normalizedInput.seed,
    };

    try {
      // Strictly single-attempt mutation dispatch (never auto-retries).
      const run = await client.startRun(req, idempotencyKey, { signal: ac.signal });
      if (this.disposed || epoch !== this.modeEpoch || seq !== this.launchSeq || ac.signal.aborted) {
        return null;
      }

      const outcome = classifyRunOutcome(run);
      this.patchState({
        launching: false,
        launchError: null,
        activeRun: run,
        activeRunOutcome: outcome,
        suppressedObservation: null,
        runError: null,
        pollingRun: outcome === "processing",
      });

      if (outcome === "processing") {
        this.startRunPolling(run.id, epoch);
      } else if (outcome === "suppressed") {
        await this.fetchSuppressedObservation(run.id, epoch, runSeqAtLaunch);
      }

      return run;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.modeEpoch || seq !== this.launchSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ launching: false });
        return null;
      }
      // Preserve lastLaunchInput & lastLaunchIdempotencyKey for intentional user retry.
      this.patchState({
        launching: false,
        launchError: normalized,
      });
      return null;
    }
  }

  private startRunPolling(runId: string, expectedEpoch: number): void {
    this.stopRunPoller();
    const poller = createPoller(
      async (signal) => {
        if (this.disposed || expectedEpoch !== this.modeEpoch) {
          this.stopRunPoller();
          return;
        }
        await this.pollRunOnce(runId, expectedEpoch, signal);
      },
      this.pollIntervalMs,
      { immediate: false },
    );
    this.runPoller = poller;
    this.patchState({ pollingRun: true });
    poller.start();
  }

  async refreshActiveRun(): Promise<void> {
    if (this.disposed || this.state.activeRun === null) {
      return;
    }
    await this.pollRunOnce(this.state.activeRun.id, this.modeEpoch);
  }

  private async pollRunOnce(
    runId: string,
    expectedEpoch: number,
    externalSignal?: AbortSignal,
  ): Promise<void> {
    if (this.disposed || expectedEpoch !== this.modeEpoch) {
      return;
    }
    this.runAbort?.abort();
    const ac = new AbortController();
    this.runAbort = ac;
    const unlink = linkExternalSignal(externalSignal, ac);

    const seq = ++this.runSeq;
    const client = this.client;

    try {
      const run = await client.getRun(runId, { signal: ac.signal });
      if (this.disposed || expectedEpoch !== this.modeEpoch || seq !== this.runSeq || ac.signal.aborted) {
        return;
      }
      const outcome = classifyRunOutcome(run);
      if (outcome !== "processing") {
        this.stopRunPoller();
      }
      this.patchState({
        activeRun: run,
        activeRunOutcome: outcome,
        pollingRun: outcome === "processing" && (this.runPoller?.isRunning() ?? false),
        runError: null,
        suppressedObservation: outcome === "suppressed" ? this.state.suppressedObservation : null,
      });

      if (outcome === "suppressed") {
        await this.fetchSuppressedObservation(run.id, expectedEpoch, seq);
      }
    } catch (err: unknown) {
      if (this.disposed || expectedEpoch !== this.modeEpoch || seq !== this.runSeq) {
        return;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        return;
      }
      this.patchState({
        runError: normalized,
      });
    } finally {
      unlink();
    }
  }

  private async fetchSuppressedObservation(
    runId: string,
    expectedEpoch: number,
    expectedRunSeq: number,
  ): Promise<void> {
    if (this.disposed || expectedEpoch !== this.modeEpoch || expectedRunSeq !== this.runSeq) {
      return;
    }
    const getter = this.client.getSuppressedObservation?.bind(this.client);
    if (!getter) {
      return;
    }
    this.suppressedAbort?.abort();
    const ac = new AbortController();
    this.suppressedAbort = ac;

    try {
      const observation = await getter(runId, { signal: ac.signal });
      if (
        this.disposed ||
        expectedEpoch !== this.modeEpoch ||
        expectedRunSeq !== this.runSeq ||
        ac.signal.aborted
      ) {
        return;
      }
      this.patchState({
        suppressedObservation: observation,
      });
    } catch {
      // Unsupported/404 suppressed observation endpoint is ignored cleanly without fabricating data.
    }
  }

  dispose(): void {
    this.disposed = true;
    this.abortAll();
    this.listeners.clear();
  }
}

export interface IncidentDeskControllerOptions {
  initialSelectedIncidentId?: string | null;
  pollIntervalMs?: number;
}

export class IncidentDeskController {
  private client: DeskApiClient;
  private mode: DataSourceMode;
  private readonly pollIntervalMs: number;
  private state: IncidentDeskState;
  private readonly listeners: Set<(state: IncidentDeskState) => void>;

  private modeEpoch: number;
  private listSeq: number;
  private detailSeq: number;

  private listAbort: AbortController | null;
  private detailAbort: AbortController | null;
  private poller: PollerHandle | null;
  private disposed: boolean;

  constructor(
    client: DeskApiClient,
    mode: DataSourceMode,
    options: IncidentDeskControllerOptions = {},
  ) {
    this.client = client;
    this.mode = mode;
    this.pollIntervalMs = options.pollIntervalMs ?? 5000;
    this.state = createInitialDeskState(options.initialSelectedIncidentId ?? null);
    this.listeners = new Set();

    this.modeEpoch = 0;
    this.listSeq = 0;
    this.detailSeq = 0;

    this.listAbort = null;
    this.detailAbort = null;
    this.poller = null;
    this.disposed = false;
  }

  getState(): IncidentDeskState {
    return this.state;
  }

  getMode(): DataSourceMode {
    return this.mode;
  }

  isDisposed(): boolean {
    return this.disposed;
  }

  getFilteredIncidents(): IncidentView[] {
    return sortIncidents(filterIncidents(this.state.incidents, this.state.filters));
  }

  subscribe(listener: (state: IncidentDeskState) => void): () => void {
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

  private patchState(patch: Partial<IncidentDeskState>): void {
    this.state = { ...this.state, ...patch };
    this.emit();
  }

  private abortAll(): void {
    this.stopPolling();
    this.listAbort?.abort();
    this.listAbort = null;
    this.detailAbort?.abort();
    this.detailAbort = null;
  }

  /**
   * Switches client/mode immediately: aborts all in-flight requests, stops active pollers,
   * increments modeEpoch and sequence counters, and clears all stale incidents/detail/errors.
   */
  setClient(nextClient: DeskApiClient, nextMode: DataSourceMode): void {
    if (this.disposed) {
      return;
    }
    this.abortAll();
    this.modeEpoch += 1;
    this.listSeq += 1;
    this.detailSeq += 1;
    this.client = nextClient;
    this.mode = nextMode;
    this.state = createInitialDeskState(null);
    this.emit();
  }

  setFilters(patch: Partial<IncidentFilters>): void {
    if (this.disposed) {
      return;
    }
    this.patchState({
      filters: {
        ...this.state.filters,
        ...patch,
      },
    });
  }

  resetFilters(): void {
    if (this.disposed) {
      return;
    }
    this.patchState({
      filters: { ...DEFAULT_INCIDENT_FILTERS },
    });
  }

  async loadIncidents(
    options: { background?: boolean; signal?: AbortSignal } = {},
  ): Promise<IncidentView[] | null> {
    if (this.disposed) {
      return null;
    }
    this.listAbort?.abort();
    const ac = new AbortController();
    this.listAbort = ac;
    const unlink = linkExternalSignal(options.signal, ac);

    const epoch = this.modeEpoch;
    const seq = ++this.listSeq;
    const client = this.client;

    if (!options.background || this.state.incidents.length === 0) {
      this.patchState({
        loadingList: true,
        listError: null,
      });
    }

    try {
      const page = await client.listIncidents({ signal: ac.signal });
      if (this.disposed || epoch !== this.modeEpoch || seq !== this.listSeq || ac.signal.aborted) {
        return null;
      }
      const sorted = sortIncidents(page.items);
      this.patchState({
        incidents: sorted,
        loadingList: false,
        listError: null,
        lastUpdatedAt: new Date().toISOString(),
      });
      return sorted;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.modeEpoch || seq !== this.listSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ loadingList: false });
        return null;
      }
      // Never auto-switch from live to mock on failure.
      this.patchState({
        loadingList: false,
        listError: normalized,
      });
      return null;
    } finally {
      unlink();
    }
  }

  /**
   * Selects an incident ID, immediately aborting any in-flight detail request,
   * incrementing detailSeq, clearing stale activeIncident on ID change, and loading detail.
   */
  async selectIncident(
    incidentId: string | null,
    options: { background?: boolean; signal?: AbortSignal } = {},
  ): Promise<IncidentView | null> {
    if (this.disposed) {
      return null;
    }

    this.detailAbort?.abort();
    this.detailAbort = null;

    const epoch = this.modeEpoch;
    const seq = ++this.detailSeq;

    if (incidentId === null) {
      this.patchState({
        selectedIncidentId: null,
        activeIncident: null,
        loadingDetail: false,
        detailError: null,
      });
      return null;
    }

    const switchingId =
      this.state.selectedIncidentId !== incidentId ||
      (this.state.activeIncident !== null && this.state.activeIncident.incident_id !== incidentId);

    if (switchingId || !options.background || this.state.activeIncident === null) {
      this.patchState({
        selectedIncidentId: incidentId,
        activeIncident: switchingId ? null : this.state.activeIncident,
        loadingDetail: true,
        detailError: null,
      });
    }

    const ac = new AbortController();
    this.detailAbort = ac;
    const unlink = linkExternalSignal(options.signal, ac);
    const client = this.client;

    try {
      const incident = await client.getIncident(incidentId, { signal: ac.signal });
      if (
        this.disposed ||
        epoch !== this.modeEpoch ||
        seq !== this.detailSeq ||
        ac.signal.aborted ||
        this.state.selectedIncidentId !== incidentId
      ) {
        return null;
      }
      this.patchState({
        activeIncident: incident,
        loadingDetail: false,
        detailError: null,
        lastUpdatedAt: new Date().toISOString(),
      });
      return incident;
    } catch (err: unknown) {
      if (
        this.disposed ||
        epoch !== this.modeEpoch ||
        seq !== this.detailSeq ||
        this.state.selectedIncidentId !== incidentId
      ) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ loadingDetail: false });
        return null;
      }
      this.patchState({
        loadingDetail: false,
        detailError: normalized,
      });
      return null;
    } finally {
      unlink();
    }
  }

  async refreshNow(
    options: { background?: boolean; signal?: AbortSignal } = {},
  ): Promise<void> {
    if (this.disposed) {
      return;
    }
    const selectedId = this.state.selectedIncidentId;
    const tasks: Promise<unknown>[] = [this.loadIncidents(options)];
    if (selectedId !== null) {
      tasks.push(this.selectIncident(selectedId, options));
    }
    await Promise.all(tasks);
  }

  startPolling(): void {
    if (this.disposed || this.poller?.isRunning()) {
      return;
    }
    const epoch = this.modeEpoch;
    const poller = createPoller(
      async (signal) => {
        if (this.disposed || epoch !== this.modeEpoch) {
          this.stopPolling();
          return;
        }
        await this.refreshNow({ background: true, signal });
      },
      this.pollIntervalMs,
      { immediate: false },
    );
    this.poller = poller;
    poller.start();
  }

  stopPolling(): void {
    if (this.poller !== null) {
      this.poller.stop();
      this.poller = null;
    }
  }

  isPolling(): boolean {
    return this.poller?.isRunning() ?? false;
  }

  dispose(): void {
    this.disposed = true;
    this.abortAll();
    this.listeners.clear();
  }
}
