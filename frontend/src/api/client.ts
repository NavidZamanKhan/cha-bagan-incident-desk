/**
 * Typed HTTP API client, canonical ErrorBody parser, endpoint availability catalog,
 * and non-overlapping polling helper (zero WebSockets, zero automatic mutation retries).
 */

import type {
  ActionRequest,
  ApprovalRequest,
  CalibrationSummary,
  ControlRequest,
  CorrectionItem,
  DataSourceMode,
  ErrorBody,
  EventEnvelope,
  EvidenceRef,
  IncidentAnalytics,
  IncidentBrief,
  IncidentClosure,
  IncidentRecommendationsResponse,
  IncidentView,
  InvestigateRequest,
  InvestigateResponse,
  KillSwitchRequest,
  KillSwitchState,
  LearningDecisionResponse,
  LivezResponse,
  Outcome,
  PageResponse,
  PlatformHealth,
  PostIncidentReview,
  ReadyzResponse,
  RequestOptions,
  ReviewCorrection,
  ReviewCorrectionRequest,
  RunResponse,
  ScenarioCatalogResponse,
  StartRunRequest,
  SuppressedObservation,
  SyntheticCatalog,
  SyntheticIncidentRequest,
  SyntheticIncidentResponse,
  TrajectoryStep,
  TransitionRequest,
  Verification,
} from "./types.ts";
import {
  ResponseValidationError,
  isCanonicalErrorBody,
  validateCorrectionsPage,
  validateReviewCorrection,
  validateEvidenceRef,
  validateHistoryPage,
  validateIncidentAnalytics,
  validateIncidentBrief,
  validateIncidentPage,
  validateIncidentRecommendations,
  validateIncidentView,
  validateInvestigateResponse,
  validateKillSwitchState,
  validateLearningDecision,
  validateLivez,
  validateOutcome,
  validatePlatformHealth,
  validateReadyz,
  validateRunResponse,
  validateScenarioCatalog,
  validateSyntheticCatalog,
  validateSyntheticIncidentResponse,
  validateTrajectoryPage,
  validateVerification,
} from "./validators.ts";

export type EndpointImplementationStatus = "implemented" | "pending_backend";

export interface EndpointMetadata {
  method: "GET" | "POST" | "PUT" | "PATCH";
  path: string;
  status: EndpointImplementationStatus;
  note: string;
}

/**
 * Explicit catalog distinguishing live FastAPI routes currently implemented on playground
 * from OpenAPI contract endpoints still pending backend implementation.
 */
export const API_ENDPOINT_CATALOG: Readonly<Record<string, EndpointMetadata>> = Object.freeze({
  livez: { method: "GET", path: "/livez", status: "implemented", note: "Process liveness probe" },
  readyz: { method: "GET", path: "/readyz", status: "implemented", note: "Store readiness probe" },
  scenarios: { method: "GET", path: "/api/v1/scenarios", status: "implemented", note: "Corrected fixture catalog" },
  startRun: { method: "POST", path: "/api/v1/runs", status: "implemented", note: "Idempotent replay intake" },
  getRun: { method: "GET", path: "/api/v1/runs/{run_id}", status: "implemented", note: "Run status and pipeline progress" },
  listIncidents: { method: "GET", path: "/api/v1/incidents", status: "implemented", note: "Projected incident list" },
  getIncident: { method: "GET", path: "/api/v1/incidents/{id}", status: "implemented", note: "Canonical IncidentView" },
  getHistory: { method: "GET", path: "/api/v1/history/{entity_id}", status: "implemented", note: "Ordered audit events" },
  getTrajectory: { method: "GET", path: "/api/v1/incidents/{id}/trajectory", status: "implemented", note: "Recorded AgentLoop steps" },
  investigate: { method: "POST", path: "/api/v1/incidents/{id}/investigate", status: "implemented", note: "Bounded agent investigation (503 if unmounted)" },
  getEvidence: { method: "GET", path: "/api/v1/evidence/{ref}", status: "implemented", note: "Fixture metric evidence lookup" },
  getKillSwitch: { method: "GET", path: "/api/v1/controls/kill-switch", status: "implemented", note: "Global L0 kill-switch state" },
  setKillSwitch: { method: "PUT", path: "/api/v1/controls/kill-switch", status: "implemented", note: "Requires trusted backend actor & If-Match" },
  setControl: { method: "POST", path: "/api/v1/incidents/{id}/control", status: "implemented", note: "Autonomy level control (durable store required)" },
  submitApproval: { method: "POST", path: "/api/v1/incidents/{id}/approvals", status: "implemented", note: "Human decision bound to plan_version & action_digest" },
  transition: { method: "PATCH", path: "/api/v1/incidents/{id}", status: "implemented", note: "Lifecycle transition with preconditions" },
  executeAction: { method: "POST", path: "/api/v1/incidents/{id}/actions", status: "implemented", note: "Live route reserves effects; a read-only preview is unavailable" },
  platform: { method: "GET", path: "/api/v1/platform", status: "implemented", note: "Platform health, kill switch, and worker state" },
  session: { method: "POST", path: "/api/v1/session", status: "implemented", note: "Checks the bearer token; returns subject and role" },
  attribution: { method: "POST", path: "/api/v1/incidents/{id}/attribution", status: "pending_backend", note: "OpenAPI contract route; pending backend wiring" },
  verification: { method: "POST", path: "/api/v1/incidents/{id}/verification", status: "implemented", note: "Dual-verdict verification check (cause_removed + symptom_resolved)" },
  closure: { method: "POST", path: "/api/v1/incidents/{id}/closure", status: "implemented", note: "Gated incident closure requiring passing verification & If-Match" },
  review: { method: "GET", path: "/api/v1/incidents/{id}/review", status: "implemented", note: "Post-incident review document" },
  corrections: { method: "POST", path: "/api/v1/incidents/{id}/learning/corrections", status: "implemented", note: "Operator review corrections" },
  getCorrections: { method: "GET", path: "/api/v1/incidents/{id}/corrections", status: "implemented", note: "List operator review corrections" },
  learning: { method: "GET", path: "/api/v1/incidents/{id}/learning", status: "implemented", note: "Learning and review decision state" },
  evaluation: { method: "GET", path: "/api/v1/evaluation", status: "implemented", note: "Calibration summary metrics" },
  syntheticCatalog: { method: "GET", path: "/api/v1/synthetic/catalog", status: "implemented", note: "Synthetic generator catalog & bounds" },
  generateSyntheticIncident: { method: "POST", path: "/api/v1/synthetic/incidents", status: "implemented", note: "Generate synthetic incident (202 Accepted)" },
  getBrief: { method: "GET", path: "/api/v1/incidents/{id}/brief", status: "implemented", note: "Structured incident brief" },
  getRecommendations: { method: "GET", path: "/api/v1/incidents/{id}/recommendations", status: "implemented", note: "Advisory recovery recommendations" },
  getAnalytics: { method: "GET", path: "/api/v1/incidents/{id}/analytics", status: "implemented", note: "Incident SLI time-series and topology" },
});

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly detail: string;
  readonly aborted: boolean;
  readonly endpointUnavailable: boolean;
  readonly rawBody: unknown;

  constructor(params: {
    status: number;
    code: string;
    message: string;
    detail: string;
    aborted?: boolean;
    endpointUnavailable?: boolean;
    rawBody?: unknown;
  }) {
    super(params.message);
    this.name = "ApiError";
    this.status = params.status;
    this.code = params.code;
    this.detail = params.detail;
    this.aborted = Boolean(params.aborted);
    this.endpointUnavailable = Boolean(params.endpointUnavailable);
    this.rawBody = params.rawBody;
  }

  toErrorBody(): ErrorBody {
    return {
      error: this.code,
      message: this.message,
      detail: this.detail,
    };
  }
}

export function parseErrorBody(raw: unknown, status: number): ErrorBody {
  if (isCanonicalErrorBody(raw)) {
    return { error: raw.error, message: raw.message, detail: raw.detail };
  }
  if (typeof raw === "object" && raw !== null) {
    const rec = raw as Record<string, unknown>;
    if (isCanonicalErrorBody(rec.detail)) {
      return {
        error: rec.detail.error,
        message: rec.detail.message,
        detail: rec.detail.detail,
      };
    }
    if (typeof rec.detail === "string" && rec.detail.trim().length > 0) {
      return {
        error: status === 404 ? "UNKNOWN_ENTITY" : `HTTP_${status}`,
        message: `Request failed with HTTP ${status}.`,
        detail: rec.detail,
      };
    }
  }
  if (typeof raw === "string" && raw.trim().length > 0) {
    return {
      error: `HTTP_${status}`,
      message: `Request failed with HTTP ${status}.`,
      detail: raw.slice(0, 300),
    };
  }
  return {
    error: status === 0 ? "NETWORK_ERROR" : `HTTP_${status}`,
    message: status === 0 ? "Network request failed." : `Request failed with HTTP ${status}.`,
    detail:
      status === 0
        ? "Unable to reach the backend API server."
        : `Server returned HTTP ${status} without a structured ErrorBody.`,
  };
}

export function generateIdempotencyKey(prefix: string): string {
  const clean = prefix.replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 32) || "cmd";
  const rand =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  return `${clean}-${rand}`;
}

function requireIdempotencyKey(idempotencyKey: string, actionLabel: string): string {
  const trimmed = idempotencyKey.trim();
  if (!trimmed || trimmed.length > 256) {
    throw new ApiError({
      status: 400,
      code: "INVALID_IDEMPOTENCY_KEY",
      message: `${actionLabel} requires an explicit Idempotency-Key.`,
      detail: "Supply a non-empty idempotency key (<= 256 chars) and reuse it only for intentional retries.",
    });
  }
  return trimmed;
}

export interface DeskApiClient {
  readonly mode: DataSourceMode;
  getLivez(options?: RequestOptions): Promise<LivezResponse>;
  getReadyz(options?: RequestOptions): Promise<ReadyzResponse>;
  getPlatformHealth(options?: RequestOptions): Promise<PlatformHealth>;
  listScenarios(options?: RequestOptions): Promise<ScenarioCatalogResponse>;
  startRun(
    req: StartRunRequest,
    idempotencyKey?: string,
    options?: RequestOptions,
  ): Promise<RunResponse>;
  getRun(runId: string, options?: RequestOptions): Promise<RunResponse>;
  listIncidents(options?: RequestOptions): Promise<PageResponse<IncidentView>>;
  getIncident(incidentId: string, options?: RequestOptions): Promise<IncidentView>;
  getSuppressedObservation?(runId: string, options?: RequestOptions): Promise<SuppressedObservation>;
  getHistory(entityId: string, options?: RequestOptions): Promise<PageResponse<EventEnvelope>>;
  getTrajectory(incidentId: string, options?: RequestOptions): Promise<PageResponse<TrajectoryStep>>;
  investigateIncident(
    incidentId: string,
    req?: InvestigateRequest,
    options?: RequestOptions,
  ): Promise<InvestigateResponse>;
  getSyntheticCatalog(options?: RequestOptions): Promise<SyntheticCatalog>;
  generateSyntheticIncident(
    req: SyntheticIncidentRequest,
    idempotencyKey?: string,
    options?: RequestOptions,
  ): Promise<SyntheticIncidentResponse>;
  getIncidentBrief(incidentId: string, options?: RequestOptions): Promise<IncidentBrief>;
  getIncidentRecommendations(
    incidentId: string,
    options?: RequestOptions,
  ): Promise<IncidentRecommendationsResponse>;
  getIncidentAnalytics(incidentId: string, options?: RequestOptions): Promise<IncidentAnalytics>;
  getLearningDecision(incidentId: string, options?: RequestOptions): Promise<LearningDecisionResponse>;
  getCorrections(incidentId: string, options?: RequestOptions): Promise<PageResponse<CorrectionItem>>;
  submitCorrection(
    incidentId: string,
    req: ReviewCorrectionRequest,
    ifMatch: number | undefined,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<ReviewCorrection>;
  getEvidence(ref: string, options?: RequestOptions): Promise<EvidenceRef>;
  getKillSwitch(options?: RequestOptions): Promise<KillSwitchState>;
  setKillSwitch(
    req: KillSwitchRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome>;
  setControl(
    incidentId: string,
    req: ControlRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome>;
  submitApproval(
    incidentId: string,
    req: ApprovalRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome>;
  transitionIncident(
    incidentId: string,
    req: TransitionRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome>;
  executeAction(
    incidentId: string,
    req: ActionRequest,
    ifMatch: number | undefined,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome>;
  requestVerification(
    incidentId: string,
    payload: Record<string, unknown>,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Verification>;
  closeIncident(
    incidentId: string,
    payload: Record<string, unknown>,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<IncidentClosure>;
  getReview(incidentId: string, options?: RequestOptions): Promise<PostIncidentReview>;
  getEvaluation(options?: RequestOptions): Promise<CalibrationSummary>;
}

export interface HttpClientOptions {
  baseUrl?: string;
  defaultTimeoutMs?: number;
  fetchImpl?: typeof fetch;
  /** Returns the in-memory session token, if signed in. Sent as Authorization: Bearer. */
  getAuthToken?: () => string | null;
}

export class HttpDeskApiClient implements DeskApiClient {
  readonly mode: DataSourceMode = "live";
  private readonly baseUrl: string;
  private readonly defaultTimeoutMs: number;
  private readonly fetchImpl: typeof fetch;
  private readonly getAuthToken: () => string | null;

  constructor(options: HttpClientOptions = {}) {
    this.baseUrl = (options.baseUrl ?? "").replace(/\/+$/, "");
    this.defaultTimeoutMs = options.defaultTimeoutMs ?? 15_000;
    this.fetchImpl = options.fetchImpl ?? globalThis.fetch.bind(globalThis);
    this.getAuthToken = options.getAuthToken ?? (() => null);
  }

  private async request<T>(
    method: "GET" | "POST" | "PUT" | "PATCH",
    path: string,
    validate: (raw: unknown) => T,
    params: {
      body?: unknown;
      ifMatch?: number;
      idempotencyKey?: string;
      endpointKey?: keyof typeof API_ENDPOINT_CATALOG;
      options?: RequestOptions;
    } = {},
  ): Promise<T> {
    // Strictly single-attempt dispatch: NEVER auto-retry requests (especially mutations).
    const url = `${this.baseUrl}${path}`;
    const timeoutMs = params.options?.timeoutMs ?? this.defaultTimeoutMs;
    const controller = new AbortController();
    let timedOut = false;

    const externalSignal = params.options?.signal;
    const onExternalAbort = () => controller.abort();
    if (externalSignal) {
      if (externalSignal.aborted) {
        throw new ApiError({
          status: 0,
          code: "REQUEST_ABORTED",
          message: "Request was cancelled.",
          detail: "Caller aborted the request before dispatch.",
          aborted: true,
        });
      }
      externalSignal.addEventListener("abort", onExternalAbort, { once: true });
    }

    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);

    const headers: Record<string, string> = { Accept: "application/json" };
    const token = this.getAuthToken();
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    let serializedBody: string | undefined;
    if (params.body !== undefined) {
      headers["Content-Type"] = "application/json";
      serializedBody = JSON.stringify(params.body);
    }
    if (params.ifMatch !== undefined) {
      headers["If-Match"] = String(params.ifMatch);
    }
    if (params.idempotencyKey !== undefined) {
      headers["Idempotency-Key"] = params.idempotencyKey;
    }

    let response: Response;
    try {
      response = await this.fetchImpl(url, {
        method,
        headers,
        body: serializedBody,
        signal: controller.signal,
      });
    } catch (err: unknown) {
      if (externalSignal?.aborted && !timedOut) {
        throw new ApiError({
          status: 0,
          code: "REQUEST_ABORTED",
          message: "Request was cancelled.",
          detail: "In-flight request aborted by mode switch or navigation.",
          aborted: true,
        });
      }
      if (timedOut) {
        throw new ApiError({
          status: 504,
          code: "REQUEST_TIMEOUT",
          message: `Request timed out after ${timeoutMs}ms.`,
          detail: `${method} ${path} exceeded client timeout budget.`,
        });
      }
      const msg = err instanceof Error ? err.message : String(err);
      throw new ApiError({
        status: 0,
        code: "NETWORK_ERROR",
        message: "Live backend unreachable.",
        detail: `${method} ${path} failed: ${msg}`,
      });
    } finally {
      clearTimeout(timer);
      if (externalSignal) {
        externalSignal.removeEventListener("abort", onExternalAbort);
      }
    }

    const contentType = response.headers.get("content-type") ?? "";
    const text = await response.text();
    let parsed: unknown = null;
    if (text.length > 0) {
      if (contentType.includes("application/json") || text.trim().startsWith("{") || text.trim().startsWith("[")) {
        try {
          parsed = JSON.parse(text);
        } catch {
          if (response.ok) {
            throw new ApiError({
              status: response.status,
              code: "INVALID_RESPONSE_JSON",
              message: "Backend returned malformed JSON.",
              detail: `${method} ${path} returned HTTP ${response.status} with unparseable JSON.`,
              rawBody: text.slice(0, 300),
            });
          }
          parsed = text;
        }
      } else {
        parsed = text;
      }
    }

    if (!response.ok) {
      const errBody = parseErrorBody(parsed, response.status);
      const meta = params.endpointKey ? API_ENDPOINT_CATALOG[params.endpointKey] : undefined;
      const isRouteMissing =
        response.status === 405 ||
        response.status === 501 ||
        (response.status === 404 &&
          (meta?.status === "pending_backend" || errBody.detail.trim() === "Not Found")) ||
        (response.status === 503 && errBody.error === "SOURCE_UNAVAILABLE");
      throw new ApiError({
        status: response.status,
        code: isRouteMissing && response.status === 404 ? "ENDPOINT_UNAVAILABLE" : errBody.error,
        message:
          isRouteMissing && response.status === 404
            ? `Endpoint ${method} ${path} is not yet available on the live backend.`
            : errBody.message,
        detail: errBody.detail,
        endpointUnavailable: isRouteMissing,
        rawBody: parsed,
      });
    }

    try {
      return validate(parsed);
    } catch (err: unknown) {
      if (err instanceof ResponseValidationError) {
        throw new ApiError({
          status: response.status,
          code: "INVALID_RESPONSE_SCHEMA",
          message: "Backend response failed runtime contract validation.",
          detail: err.message,
          rawBody: parsed,
        });
      }
      throw err;
    }
  }

  getLivez(options?: RequestOptions): Promise<LivezResponse> {
    return this.request("GET", "/livez", validateLivez, { endpointKey: "livez", options });
  }

  getReadyz(options?: RequestOptions): Promise<ReadyzResponse> {
    return this.request("GET", "/readyz", validateReadyz, { endpointKey: "readyz", options });
  }

  getPlatformHealth(options?: RequestOptions): Promise<PlatformHealth> {
    return this.request("GET", "/api/v1/platform", validatePlatformHealth, {
      endpointKey: "platform",
      options,
    });
  }

  listScenarios(options?: RequestOptions): Promise<ScenarioCatalogResponse> {
    return this.request("GET", "/api/v1/scenarios", validateScenarioCatalog, {
      endpointKey: "scenarios",
      options,
    });
  }

  async startRun(
    req: StartRunRequest,
    idempotencyKey?: string,
    options?: RequestOptions,
  ): Promise<RunResponse> {
    if (req.seed != null) {
      throw new ApiError({
        status: 400,
        code: "INVALID_FIELD",
        message: "Custom replay seeds are unavailable.",
        detail: "The live API uses the seed recorded in the selected fixture catalog.",
      });
    }
    const key =
      idempotencyKey !== undefined ? requireIdempotencyKey(idempotencyKey, "startRun") : undefined;
    return this.request("POST", "/api/v1/runs", validateRunResponse, {
      body: { dataset_ref: req.dataset_ref, reading: req.reading },
      idempotencyKey: key,
      endpointKey: "startRun",
      options,
    });
  }

  getRun(runId: string, options?: RequestOptions): Promise<RunResponse> {
    return this.request("GET", `/api/v1/runs/${encodeURIComponent(runId)}`, validateRunResponse, {
      endpointKey: "getRun",
      options,
    });
  }

  listIncidents(options?: RequestOptions): Promise<PageResponse<IncidentView>> {
    return this.request("GET", "/api/v1/incidents", validateIncidentPage, {
      endpointKey: "listIncidents",
      options,
    });
  }

  getIncident(incidentId: string, options?: RequestOptions): Promise<IncidentView> {
    return this.request(
      "GET",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}`,
      validateIncidentView,
      { endpointKey: "getIncident", options },
    );
  }

  getHistory(entityId: string, options?: RequestOptions): Promise<PageResponse<EventEnvelope>> {
    return this.request(
      "GET",
      `/api/v1/history/${encodeURIComponent(entityId)}`,
      validateHistoryPage,
      { endpointKey: "getHistory", options },
    );
  }

  getTrajectory(
    incidentId: string,
    options?: RequestOptions,
  ): Promise<PageResponse<TrajectoryStep>> {
    return this.request(
      "GET",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/trajectory`,
      validateTrajectoryPage,
      { endpointKey: "getTrajectory", options },
    );
  }

  investigateIncident(
    incidentId: string,
    req?: InvestigateRequest,
    options?: RequestOptions,
  ): Promise<InvestigateResponse> {
    const body = req && (req.question?.trim() || (req.focus && req.focus !== "all"))
      ? {
          ...(req.question?.trim() ? { question: req.question.trim() } : {}),
          focus: req.focus ?? "all",
        }
      : undefined;
    return this.request(
      "POST",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/investigate`,
      validateInvestigateResponse,
      {
        body,
        endpointKey: "investigate",
        options: { ...options, timeoutMs: options?.timeoutMs ?? 60_000 },
      },
    );
  }

  getSyntheticCatalog(options?: RequestOptions): Promise<SyntheticCatalog> {
    return this.request("GET", "/api/v1/synthetic/catalog", validateSyntheticCatalog, {
      endpointKey: "syntheticCatalog",
      options,
    });
  }

  generateSyntheticIncident(
    req: SyntheticIncidentRequest,
    idempotencyKey?: string,
    options?: RequestOptions,
  ): Promise<SyntheticIncidentResponse> {
    return this.request(
      "POST",
      "/api/v1/synthetic/incidents",
      validateSyntheticIncidentResponse,
      {
        body: req,
        idempotencyKey,
        endpointKey: "generateSyntheticIncident",
        options: { ...options, timeoutMs: options?.timeoutMs ?? 30_000 },
      },
    );
  }

  getIncidentBrief(incidentId: string, options?: RequestOptions): Promise<IncidentBrief> {
    return this.request(
      "GET",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/brief`,
      validateIncidentBrief,
      { endpointKey: "getBrief", options },
    );
  }

  getIncidentRecommendations(
    incidentId: string,
    options?: RequestOptions,
  ): Promise<IncidentRecommendationsResponse> {
    return this.request(
      "GET",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/recommendations`,
      validateIncidentRecommendations,
      { endpointKey: "getRecommendations", options },
    );
  }

  getIncidentAnalytics(incidentId: string, options?: RequestOptions): Promise<IncidentAnalytics> {
    return this.request(
      "GET",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/analytics`,
      validateIncidentAnalytics,
      { endpointKey: "getAnalytics", options },
    );
  }

  getLearningDecision(incidentId: string, options?: RequestOptions): Promise<LearningDecisionResponse> {
    return this.request(
      "GET",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/learning`,
      validateLearningDecision,
      { endpointKey: "learning", options },
    );
  }

  getCorrections(incidentId: string, options?: RequestOptions): Promise<PageResponse<CorrectionItem>> {
    return this.request(
      "GET",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/corrections`,
      validateCorrectionsPage,
      { endpointKey: "getCorrections", options },
    );
  }

  submitCorrection(
    incidentId: string,
    req: ReviewCorrectionRequest,
    ifMatch: number | undefined,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<ReviewCorrection> {
    return this.request(
      "POST",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/learning/corrections`,
      validateReviewCorrection,
      {
        body: req,
        ifMatch,
        idempotencyKey: requireIdempotencyKey(idempotencyKey, "submitCorrection"),
        endpointKey: "corrections",
        options,
      },
    );
  }

  getEvidence(ref: string, options?: RequestOptions): Promise<EvidenceRef> {
    return this.request(
      "GET",
      `/api/v1/evidence/${encodeURIComponent(ref)}`,
      validateEvidenceRef,
      { endpointKey: "getEvidence", options },
    );
  }

  getKillSwitch(options?: RequestOptions): Promise<KillSwitchState> {
    return this.request("GET", "/api/v1/controls/kill-switch", validateKillSwitchState, {
      endpointKey: "getKillSwitch",
      options,
    });
  }

  async setKillSwitch(
    req: KillSwitchRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome> {
    return this.request("PUT", "/api/v1/controls/kill-switch", validateOutcome, {
      body: req,
      ifMatch,
      idempotencyKey: requireIdempotencyKey(idempotencyKey, "setKillSwitch"),
      endpointKey: "setKillSwitch",
      options,
    });
  }

  async setControl(
    incidentId: string,
    req: ControlRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome> {
    return this.request(
      "POST",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/control`,
      validateOutcome,
      {
        body: req,
        ifMatch,
        idempotencyKey: requireIdempotencyKey(idempotencyKey, "setControl"),
        endpointKey: "setControl",
        options,
      },
    );
  }

  async submitApproval(
    incidentId: string,
    req: ApprovalRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome> {
    return this.request(
      "POST",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/approvals`,
      validateOutcome,
      {
        body: req,
        ifMatch,
        idempotencyKey: requireIdempotencyKey(idempotencyKey, "submitApproval"),
        endpointKey: "submitApproval",
        options,
      },
    );
  }

  async transitionIncident(
    incidentId: string,
    req: TransitionRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome> {
    return this.request(
      "PATCH",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}`,
      validateOutcome,
      {
        body: req,
        ifMatch,
        idempotencyKey: requireIdempotencyKey(idempotencyKey, "transitionIncident"),
        endpointKey: "transition",
        options,
      },
    );
  }

  async executeAction(
    _incidentId: string,
    _req: ActionRequest,
    _ifMatch: number | undefined,
    _idempotencyKey: string,
    _options?: RequestOptions,
  ): Promise<Outcome> {
    throw new ApiError({
      status: 501,
      code: "ENDPOINT_UNAVAILABLE",
      message: "Live action preview is unavailable.",
      detail: "The live action route reserves external effects and has no dry-run option.",
      endpointUnavailable: true,
    });
  }

  async requestVerification(
    incidentId: string,
    payload: Record<string, unknown>,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Verification> {
    return this.request(
      "POST",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/verification`,
      validateVerification,
      {
        body: payload,
        idempotencyKey: requireIdempotencyKey(idempotencyKey, "requestVerification"),
        endpointKey: "verification",
        options,
      },
    );
  }

  async closeIncident(
    incidentId: string,
    payload: Record<string, unknown>,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<IncidentClosure> {
    return this.request(
      "POST",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/closure`,
      (raw) => {
        if (typeof raw !== "object" || raw === null || typeof (raw as Record<string, unknown>).verified_ref !== "string") {
          throw new ResponseValidationError("closure", "missing verified_ref");
        }
        return raw as IncidentClosure;
      },
      {
        body: payload,
        ifMatch,
        idempotencyKey: requireIdempotencyKey(idempotencyKey, "closeIncident"),
        endpointKey: "closure",
        options,
      },
    );
  }

  getReview(incidentId: string, options?: RequestOptions): Promise<PostIncidentReview> {
    return this.request(
      "GET",
      `/api/v1/incidents/${encodeURIComponent(incidentId)}/review`,
      (raw) => {
        if (typeof raw !== "object" || raw === null || typeof (raw as Record<string, unknown>).incident_id !== "string") {
          throw new ResponseValidationError("review", "missing incident_id");
        }
        return raw as PostIncidentReview;
      },
      { endpointKey: "review", options },
    );
  }

  getEvaluation(options?: RequestOptions): Promise<CalibrationSummary> {
    return this.request(
      "GET",
      "/api/v1/evaluation",
      (raw) => {
        if (typeof raw !== "object" || raw === null) {
          throw new ResponseValidationError("evaluation", "expected object");
        }
        return raw as CalibrationSummary;
      },
      { endpointKey: "evaluation", options },
    );
  }
}

export interface PollerHandle {
  start(): void;
  stop(): void;
  isRunning(): boolean;
}

/**
 * Non-overlapping chained setTimeout poller (never uses WebSockets).
 * Waits for each async tick to settle before scheduling the next interval.
 */
export function createPoller(
  task: (signal: AbortSignal) => Promise<void>,
  intervalMs: number,
  options: { immediate?: boolean; onError?: (err: unknown) => void } = {},
): PollerHandle {
  let running = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let controller: AbortController | null = null;

  const scheduleNext = () => {
    if (!running) return;
    timer = setTimeout(() => {
      void runTick();
    }, intervalMs);
  };

  const runTick = async () => {
    if (!running) return;
    controller = new AbortController();
    try {
      await task(controller.signal);
    } catch (err: unknown) {
      if (!controller.signal.aborted && options.onError) {
        options.onError(err);
      }
    } finally {
      if (running) {
        scheduleNext();
      }
    }
  };

  return {
    start() {
      if (running) return;
      running = true;
      if (options.immediate !== false) {
        void runTick();
      } else {
        scheduleNext();
      }
    },
    stop() {
      running = false;
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      if (controller !== null) {
        controller.abort();
        controller = null;
      }
    },
    isRunning() {
      return running;
    },
  };
}
