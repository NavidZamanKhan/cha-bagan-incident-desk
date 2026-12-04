/**
 * Pure TypeScript Step F8 state store and controllers for:
 * - Audit Timeline (`AuditTimelineController` + `describeAuditEvent`)
 * - Post-Incident Review & Learning/Calibration (`ReviewLearningController` + `formatPirAsMarkdown`)
 * - Platform Health & Readiness Probes (`PlatformHealthController` + `API_ENDPOINT_CATALOG` view rows)
 *
 * Zero React/DOM/JSX imports so Node v26 native `--test` executes this module directly.
 *
 * Safety & honesty invariants:
 * - Never fabricates PIR documents, timestamps, evidence refs, or calibration metrics.
 * - Explicitly detects HTTP 501 / NOT_IMPLEMENTED / pending_backend endpoints and reports
 *   honest unavailability reasons without crashing or hiding implemented views (e.g. Audit Timeline).
 * - Uses monotonic sequence counters + contextEpoch + AbortController so stale async responses
 *   never overwrite newer state across incident switches, mode switches, or manual refreshes.
 */

import {
  API_ENDPOINT_CATALOG,
  ApiError,
  type CalibrationSummary,
  type DataSourceMode,
  type DeskApiClient,
  type EndpointImplementationStatus,
  type EndpointMetadata,
  type ErrorBody,
  type EventEnvelope,
  type IncidentView,
  type KillSwitchState,
  type LivezResponse,
  type PlatformHealth,
  type PostIncidentReview,
  type ReadyzResponse,
} from "../api/index.ts";
import { normalizeApiError } from "./deskStore.ts";
import type {
  AuditTimelineState,
  PlatformProbeState,
  ReviewLearningState,
} from "./f78Contracts.ts";

export { API_ENDPOINT_CATALOG };
export type {
  AuditTimelineState,
  EndpointImplementationStatus,
  EndpointMetadata,
  PlatformProbeState,
  ReviewLearningState,
};

/* ============================================================================
 * 1. Audit Event Plain-English Description & AuditTimelineController
 * ============================================================================ */

export type AuditEventTone = "success" | "failure" | "waiting" | "blocked" | "unknown";

export interface AuditEventDescription {
  title: string;
  summary: string;
  actorLabel: string;
  tone: AuditEventTone;
  toneLabel: string;
}

export interface AuditTimelineFilters {
  eventType: string;
  actor: string;
}

export const DEFAULT_AUDIT_FILTERS: AuditTimelineFilters = Object.freeze({
  eventType: "ALL",
  actor: "ALL",
});

const ACTOR_ROLE_LABELS: Readonly<Record<string, string>> = Object.freeze({
  sre_on_call: "SRE On-Call",
  sre_lead: "SRE Lead",
  mesh_owner: "Mesh Owner",
  service_owner: "Service Owner",
  manager: "Manager",
  agent: "Agent",
  system: "System",
});

const SENSITIVE_KEY_PATTERN =
  /(?:token|secret|password|passwd|api[_-]?key|authorization|auth_header|credential|private[_-]?key)/i;

function readStringField(
  payload: Record<string, unknown>,
  keys: readonly string[],
): string | null {
  for (const key of keys) {
    const value = payload[key];
    if (typeof value === "string") {
      const trimmed = value.trim();
      if (trimmed.length > 0) {
        return trimmed;
      }
    }
  }
  return null;
}

function readNumberField(
  payload: Record<string, unknown>,
  keys: readonly string[],
): number | null {
  for (const key of keys) {
    const value = payload[key];
    if (typeof value === "number" && Number.isFinite(value)) {
      return value;
    }
  }
  return null;
}

function readBooleanField(
  payload: Record<string, unknown>,
  keys: readonly string[],
): boolean | null {
  for (const key of keys) {
    const value = payload[key];
    if (typeof value === "boolean") {
      return value;
    }
  }
  return null;
}

function humanizeToken(raw: string): string {
  const cleaned = raw.replace(/[._-]+/g, " ").trim();
  if (!cleaned) {
    return "Recorded Event";
  }
  return cleaned
    .split(/\s+/)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1).toLowerCase())
    .join(" ");
}

export function formatActorLabel(actor: EventEnvelope["actor"] | null | undefined): string {
  if (!actor) {
    return "Unknown actor";
  }
  const subject = typeof actor.subject === "string" && actor.subject.trim().length > 0
    ? actor.subject.trim()
    : "unknown";
  const roleKey = typeof actor.role === "string" ? actor.role.trim().toLowerCase() : "";
  const roleLabel = ACTOR_ROLE_LABELS[roleKey] ?? (roleKey ? humanizeToken(roleKey) : "Unknown role");

  if (subject.toLowerCase() === roleKey || subject.toLowerCase() === roleLabel.toLowerCase()) {
    return roleLabel;
  }
  return `${subject} (${roleLabel})`;
}

/**
 * Redacts sensitive keys recursively before rendering progressive-disclosure raw payloads.
 */
export function redactAuditPayload(value: unknown, depth = 0): unknown {
  if (depth > 8 || value === null || value === undefined) {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactAuditPayload(item, depth + 1));
  }
  if (typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
      out[key] = SENSITIVE_KEY_PATTERN.test(key)
        ? "[REDACTED]"
        : redactAuditPayload(entry, depth + 1);
    }
    return out;
  }
  return value;
}

/**
 * Translates an EventEnvelope into a plain-English title, human-friendly summary,
 * actor label, and semantic status tone (always paired with explicit toneLabel text).
 * Never surfaces raw JSON as the primary message.
 */
export function describeAuditEvent(event: EventEnvelope): AuditEventDescription {
  const normalizedType = (event.event_type ?? "").trim().toLowerCase();
  const payload = event.payload ?? {};
  const actorLabel = formatActorLabel(event.actor);

  const rationale = readStringField(payload, ["rationale", "reason", "detail", "message"]);
  const guardName = readStringField(payload, ["guard", "guard_id", "reason_code"]);
  const priorState = readStringField(payload, ["prior_state", "previous_lifecycle", "from_state"]);
  const nextState = readStringField(payload, ["lifecycle", "next_state", "to_state"]);
  const effectCount = readNumberField(payload, ["effect_count"]);
  const target = readStringField(payload, ["target", "entity", "operation"]);

  // 1. Guardrail refusals & safety blocks
  if (
    normalizedType.includes("refus") ||
    normalizedType.includes("blocked") ||
    normalizedType.includes("denied")
  ) {
    const parts: string[] = [];
    if (guardName) {
      parts.push(`Blocked by ${humanizeToken(guardName).toLowerCase()} safety guard.`);
    } else {
      parts.push("Action was refused by backend safety guardrails.");
    }
    if (rationale) {
      parts.push(rationale);
    }
    if (priorState) {
      parts.push(`Prior state (${priorState}) was retained.`);
    }
    if (effectCount === 0) {
      parts.push("No external effect was applied.");
    }
    return {
      title: "Action Refused by Safety Guard",
      summary: parts.join(" "),
      actorLabel,
      tone: "blocked",
      toneLabel: "Blocked",
    };
  }

  // 2. Kill switch events
  if (normalizedType.includes("kill_switch") || normalizedType.includes("killswitch")) {
    const enabled =
      readBooleanField(payload, ["kill_enabled", "enabled"]) ??
      (normalizedType.includes("disable") || normalizedType.includes("clear") ? false : true);
    const title = enabled ? "Global Kill Switch Enabled (L0)" : "Global Kill Switch Cleared";
    const base = enabled
      ? "Automated proposals and write actions were halted globally."
      : "Global kill switch was cleared after authorized human confirmation.";
    const summary = rationale ? `${base} Rationale: ${rationale}` : base;
    return {
      title,
      summary,
      actorLabel,
      tone: enabled ? "blocked" : "success",
      toneLabel: enabled ? "Blocked" : "Succeeded",
    };
  }

  // 3. Human approval & decision events
  if (normalizedType.includes("approv") || normalizedType.includes("decision")) {
    const decision = (
      readStringField(payload, ["decision", "approval_state", "action"]) ?? ""
    ).toLowerCase();
    const planVersion = readNumberField(payload, ["plan_version", "version"]);
    const planSuffix = planVersion !== null ? ` for plan v${planVersion}` : "";

    if (
      normalizedType.includes("reject") ||
      decision === "reject" ||
      decision === "rejected"
    ) {
      return {
        title: "Approval Rejected",
        summary: rationale
          ? `Reviewer rejected the recovery proposal${planSuffix}. Rationale: ${rationale}`
          : `Reviewer rejected the recovery proposal${planSuffix}; no automated action was permitted.`,
        actorLabel,
        tone: "blocked",
        toneLabel: "Blocked",
      };
    }

    if (
      normalizedType.includes("edit") ||
      normalizedType.includes("correct") ||
      decision === "edit" ||
      decision === "edited" ||
      decision === "correct"
    ) {
      return {
        title: "Recovery Plan Edited by Reviewer",
        summary: rationale
          ? `Reviewer submitted edits or corrections${planSuffix}. Rationale: ${rationale}`
          : `Reviewer edited the proposed recovery plan${planSuffix}; updated plan requires confirmation.`,
        actorLabel,
        tone: "waiting",
        toneLabel: "Waiting",
      };
    }

    if (
      normalizedType.includes("request") ||
      normalizedType.includes("await") ||
      decision === "pending"
    ) {
      return {
        title: "Human Approval Requested",
        summary: `Recovery proposal${planSuffix} is waiting for an authorized operator decision.`,
        actorLabel,
        tone: "waiting",
        toneLabel: "Waiting",
      };
    }

    return {
      title: "Human Approval Recorded",
      summary: rationale
        ? `Authorized reviewer approved the recovery proposal${planSuffix}. Rationale: ${rationale}`
        : `Authorized reviewer approved the recovery proposal${planSuffix}.`,
      actorLabel,
      tone: "success",
      toneLabel: "Succeeded",
    };
  }

  // 4. Verification events
  if (normalizedType.includes("verif")) {
    const disposition = (
      readStringField(payload, ["disposition", "status", "outcome"]) ?? ""
    ).toLowerCase();
    const remainingGap = readStringField(payload, ["remaining_gap"]);

    if (disposition === "pass" || normalizedType.includes("pass")) {
      return {
        title: "Recovery Verification Passed",
        summary:
          "Post-action verification confirmed the underlying cause was removed and service symptoms resolved.",
        actorLabel,
        tone: "success",
        toneLabel: "Succeeded",
      };
    }
    if (disposition === "fail" || normalizedType.includes("fail")) {
      return {
        title: "Recovery Verification Failed",
        summary: remainingGap
          ? `Verification did not confirm recovery. Remaining gap: ${remainingGap}`
          : rationale
            ? `Verification failed: ${rationale}`
            : "Verification failed to confirm recovery; incident remains open.",
        actorLabel,
        tone: "failure",
        toneLabel: "Failed",
      };
    }
    if (
      disposition === "hold" ||
      normalizedType.includes("hold") ||
      normalizedType.includes("request") ||
      normalizedType.includes("start")
    ) {
      return {
        title: "Verification Holding / In Progress",
        summary: remainingGap
          ? `Verification is holding before closure. Remaining gap: ${remainingGap}`
          : "Waiting for post-recovery hold window and telemetry checks to complete.",
        actorLabel,
        tone: "waiting",
        toneLabel: "Waiting",
      };
    }
    return {
      title: "Verification Status Recorded",
      summary: remainingGap
        ? `Verification outcome is currently unknown. Remaining gap: ${remainingGap}`
        : "Verification check was recorded with an inconclusive or unknown disposition.",
      actorLabel,
      tone: "unknown",
      toneLabel: "Unknown",
    };
  }

  // 5. Incident closure & resolution
  if (
    normalizedType.includes("clos") ||
    normalizedType.includes("resolv")
  ) {
    return {
      title: "Incident Closed",
      summary: rationale
        ? `Incident was closed following verification. Rationale: ${rationale}`
        : "Incident was formally closed after verified recovery.",
      actorLabel,
      tone: "success",
      toneLabel: "Succeeded",
    };
  }

  // 6. Failures & errors
  if (normalizedType.includes("fail") || normalizedType.includes("error")) {
    return {
      title: humanizeToken(event.event_type),
      summary: rationale
        ? `Operation failed: ${rationale}`
        : `Operation failed for ${event.entity_id}; operator investigation is required.`,
      actorLabel,
      tone: "failure",
      toneLabel: "Failed",
    };
  }

  // 7. Escalation & hold states
  if (normalizedType.includes("escalat")) {
    return {
      title: "Incident Escalated",
      summary: rationale
        ? `Incident was escalated for human intervention. Reason: ${rationale}`
        : "Incident was escalated to human responders.",
      actorLabel,
      tone: "blocked",
      toneLabel: "Blocked",
    };
  }

  if (normalizedType.includes("hold")) {
    return {
      title: "Action Held for Review",
      summary: rationale
        ? `Execution is on hold pending review: ${rationale}`
        : "Execution is currently held pending human review.",
      actorLabel,
      tone: "waiting",
      toneLabel: "Waiting",
    };
  }

  // 8. Detection, attribution, planning, execution, transitions, and autonomy controls
  if (normalizedType.includes("detect")) {
    const severity = readStringField(payload, ["severity"]);
    return {
      title: "Incident Detected",
      summary: severity
        ? `Backend opened an incident at severity ${severity} based on SLI burn signals.`
        : "Backend opened an incident from observed service telemetry.",
      actorLabel,
      tone: "waiting",
      toneLabel: "Waiting",
    };
  }

  if (normalizedType.includes("attribut")) {
    if (normalizedType.includes("abstain")) {
      return {
        title: "Attribution Abstained",
        summary: rationale
          ? `Insufficient causal evidence to attribute root cause: ${rationale}`
          : "Evidence engine abstained from root-cause attribution due to incomplete evidence.",
        actorLabel,
        tone: "blocked",
        toneLabel: "Blocked",
      };
    }
    if (normalizedType.includes("confirm")) {
      return {
        title: "Root Cause Confirmed",
        summary: rationale
          ? `Attribution confirmed: ${rationale}`
          : "Root-cause attribution was confirmed with cited evidence.",
        actorLabel,
        tone: "success",
        toneLabel: "Succeeded",
      };
    }
    return {
      title: "Root Cause Proposed",
      summary: rationale
        ? `Candidate root cause proposed: ${rationale}`
        : "Candidate root-cause attribution was proposed for review.",
      actorLabel,
      tone: "waiting",
      toneLabel: "Waiting",
    };
  }

  if (normalizedType.includes("plan")) {
    return {
      title: "Recovery Plan Proposed",
      summary: target
        ? `Recovery plan drafted targeting ${target}; fenced by approval and safety guards.`
        : "Recovery plan drafted and gated by backend policy checks.",
      actorLabel,
      tone: "waiting",
      toneLabel: "Waiting",
    };
  }

  if (normalizedType.includes("applied") || normalizedType.includes("execut")) {
    return {
      title: "Recovery Action Applied",
      summary: target
        ? `Fenced recovery action executed against ${target}.`
        : "Fenced recovery action was recorded by the backend.",
      actorLabel,
      tone: "success",
      toneLabel: "Succeeded",
    };
  }

  if (normalizedType.includes("control") || normalizedType.includes("autonomy")) {
    const level = readStringField(payload, ["level", "autonomy_level"]);
    return {
      title: "Autonomy Level Updated",
      summary: level
        ? `Incident autonomy policy updated to ${level}.`
        : "Incident autonomy control setting was updated.",
      actorLabel,
      tone: "success",
      toneLabel: "Succeeded",
    };
  }

  if (normalizedType.includes("transition")) {
    return {
      title: "Lifecycle State Transitioned",
      summary:
        priorState && nextState
          ? `Incident transitioned from ${priorState} to ${nextState}.`
          : nextState
            ? `Incident transitioned to ${nextState}.`
            : "Incident lifecycle state transitioned.",
      actorLabel,
      tone: "waiting",
      toneLabel: "Waiting",
    };
  }

  // 9. Unknown / unrecognized event type (never dumps raw JSON)
  return {
    title: humanizeToken(event.event_type || "unknown_event"),
    summary: rationale
      ? rationale
      : `Audit event recorded for ${event.entity_id || "this incident"}. Expand technical details to inspect metadata.`,
    actorLabel,
    tone: "unknown",
    toneLabel: "Unknown",
  };
}

export function sortAuditEvents(events: readonly EventEnvelope[]): EventEnvelope[] {
  return [...events].sort((a, b) => {
    if (a.stream_version !== b.stream_version) {
      return a.stream_version - b.stream_version;
    }
    const occCmp = (a.occurred_at ?? "").localeCompare(b.occurred_at ?? "");
    if (occCmp !== 0) {
      return occCmp;
    }
    const recCmp = (a.recorded_at ?? "").localeCompare(b.recorded_at ?? "");
    if (recCmp !== 0) {
      return recCmp;
    }
    return a.event_id.localeCompare(b.event_id);
  });
}

export function filterAuditEvents(
  events: readonly EventEnvelope[],
  filters: AuditTimelineFilters,
): EventEnvelope[] {
  const typeFilter = filters.eventType.trim();
  const actorFilter = filters.actor.trim().toLowerCase();

  return events.filter((event) => {
    if (typeFilter !== "ALL" && typeFilter.length > 0 && event.event_type !== typeFilter) {
      return false;
    }
    if (actorFilter !== "all" && actorFilter.length > 0) {
      const subject = (event.actor?.subject ?? "").trim().toLowerCase();
      const role = (event.actor?.role ?? "").trim().toLowerCase();
      const label = formatActorLabel(event.actor).toLowerCase();
      if (subject !== actorFilter && role !== actorFilter && label !== actorFilter) {
        return false;
      }
    }
    return true;
  });
}

export function getAuditFilterOptions(events: readonly EventEnvelope[]): {
  eventTypes: string[];
  actors: string[];
} {
  const eventTypeSet = new Set<string>();
  const actorSet = new Set<string>();
  for (const event of events) {
    if (event.event_type) {
      eventTypeSet.add(event.event_type);
    }
    if (event.actor?.subject) {
      actorSet.add(event.actor.subject);
    }
  }
  return {
    eventTypes: Array.from(eventTypeSet).sort(),
    actors: Array.from(actorSet).sort(),
  };
}

export function createInitialAuditTimelineState(): AuditTimelineState {
  return {
    events: [],
    loading: false,
    error: null,
  };
}

export class AuditTimelineController {
  private client: DeskApiClient;
  private mode: DataSourceMode;
  private entityId: string | null;
  private state: AuditTimelineState;
  private filters: AuditTimelineFilters;
  private readonly listeners: Set<(state: AuditTimelineState) => void>;

  private contextEpoch: number;
  private loadSeq: number;
  private loadAbort: AbortController | null;
  private disposed: boolean;

  constructor(
    client: DeskApiClient,
    mode: DataSourceMode,
    entityId: string | null = null,
  ) {
    this.client = client;
    this.mode = mode;
    this.entityId = entityId;
    this.state = createInitialAuditTimelineState();
    this.filters = { ...DEFAULT_AUDIT_FILTERS };
    this.listeners = new Set();

    this.contextEpoch = 0;
    this.loadSeq = 0;
    this.loadAbort = null;
    this.disposed = false;
  }

  getState(): AuditTimelineState {
    return this.state;
  }

  getFilters(): AuditTimelineFilters {
    return this.filters;
  }

  getFilteredEvents(): EventEnvelope[] {
    return filterAuditEvents(this.state.events, this.filters);
  }

  getMode(): DataSourceMode {
    return this.mode;
  }

  getEntityId(): string | null {
    return this.entityId;
  }

  isDisposed(): boolean {
    return this.disposed;
  }

  subscribe(listener: (state: AuditTimelineState) => void): () => void {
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

  private patchState(patch: Partial<AuditTimelineState>): void {
    this.state = { ...this.state, ...patch };
    this.emit();
  }

  setFilters(patch: Partial<AuditTimelineFilters>): void {
    if (this.disposed) {
      return;
    }
    this.filters = { ...this.filters, ...patch };
    this.emit();
  }

  resetFilters(): void {
    this.setFilters({ ...DEFAULT_AUDIT_FILTERS });
  }

  /**
   * Switches client, mode, or entityId: aborts in-flight requests, bumps contextEpoch
   * and loadSeq, and resets state so stale responses NEVER leak across contexts.
   */
  setContext(
    nextClient: DeskApiClient,
    nextMode: DataSourceMode,
    nextEntityId: string | null,
  ): void {
    if (this.disposed) {
      return;
    }
    if (
      nextClient === this.client &&
      nextMode === this.mode &&
      nextEntityId === this.entityId
    ) {
      return;
    }
    this.loadAbort?.abort();
    this.loadAbort = null;
    this.contextEpoch += 1;
    this.loadSeq += 1;
    this.client = nextClient;
    this.mode = nextMode;
    this.entityId = nextEntityId;
    this.filters = { ...DEFAULT_AUDIT_FILTERS };
    this.state = createInitialAuditTimelineState();
    this.emit();
  }

  async loadHistory(targetEntityId?: string): Promise<EventEnvelope[] | null> {
    if (this.disposed) {
      return null;
    }
    if (targetEntityId !== undefined && targetEntityId !== this.entityId) {
      this.setContext(this.client, this.mode, targetEntityId);
    }
    const id = this.entityId;
    if (!id) {
      this.patchState({ events: [], loading: false, error: null });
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
      const page = await client.getHistory(id, { signal: ac.signal });
      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.loadSeq ||
        ac.signal.aborted
      ) {
        return null;
      }
      const ordered = sortAuditEvents(page.items);
      this.patchState({
        events: ordered,
        loading: false,
        error: null,
      });
      return ordered;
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

  dispose(): void {
    this.disposed = true;
    this.loadAbort?.abort();
    this.loadAbort = null;
    this.listeners.clear();
  }
}

/* ============================================================================
 * 2. Post-Incident Review & Calibration (`ReviewLearningController` + Markdown)
 * ============================================================================ */

export function createInitialReviewLearningState(): ReviewLearningState {
  return {
    review: null,
    loadingReview: false,
    reviewError: null,
    reviewUnavailableReason: null,

    evaluation: null,
    loadingEvaluation: false,
    evaluationError: null,
    evaluationUnavailableReason: null,
  };
}

/**
 * Detects HTTP 501 / NOT_IMPLEMENTED / ENDPOINT_UNAVAILABLE / pending_backend errors
 * and returns a clear, honest plain-English explanation without inventing data.
 */
export function detectPendingBackendReason(
  err: unknown,
  endpointKey: "review" | "evaluation",
): string | null {
  const catalogEntry = API_ENDPOINT_CATALOG[endpointKey];
  const endpointLabel =
    endpointKey === "review"
      ? "Post-Incident Review (GET /api/v1/incidents/{id}/review)"
      : "Calibration & Evaluation (GET /api/v1/evaluation)";

  if (err instanceof ApiError) {
    const code = err.code.trim().toUpperCase();
    const isPending =
      err.status === 501 ||
      err.status === 405 ||
      err.endpointUnavailable ||
      code === "NOT_IMPLEMENTED" ||
      code === "ENDPOINT_UNAVAILABLE" ||
      code === "PENDING_BACKEND" ||
      (err.status === 404 && catalogEntry?.status === "pending_backend");

    if (!isPending) {
      return null;
    }
    const detail = err.detail.trim();
    const fallbackNote = catalogEntry?.note ?? "Endpoint pending backend implementation.";
    return `${endpointLabel} is not yet implemented on the live backend (HTTP ${err.status}, ${code}). ${detail || fallbackNote} No synthetic metrics or narratives are fabricated.`;
  }

  if (typeof err === "object" && err !== null) {
    const rec = err as Record<string, unknown>;
    const status = typeof rec.status === "number" ? rec.status : null;
    const rawCode =
      typeof rec.code === "string"
        ? rec.code
        : typeof rec.error === "string"
          ? rec.error
          : "";
    const code = rawCode.trim().toUpperCase();
    const isPending =
      status === 501 ||
      rec.endpointUnavailable === true ||
      code === "NOT_IMPLEMENTED" ||
      code === "ENDPOINT_UNAVAILABLE" ||
      code === "PENDING_BACKEND";

    if (isPending) {
      const detail = typeof rec.detail === "string" ? rec.detail.trim() : "";
      const fallbackNote = catalogEntry?.note ?? "Endpoint pending backend implementation.";
      return `${endpointLabel} is pending backend implementation (${code || `HTTP ${status ?? 501}`}). ${detail || fallbackNote} No synthetic metrics or narratives are fabricated.`;
    }
  }

  return null;
}

export class ReviewLearningController {
  private client: DeskApiClient;
  private mode: DataSourceMode;
  private incidentId: string | null;
  private state: ReviewLearningState;
  private readonly listeners: Set<(state: ReviewLearningState) => void>;

  private contextEpoch: number;
  private reviewSeq: number;
  private evaluationSeq: number;
  private reviewAbort: AbortController | null;
  private evaluationAbort: AbortController | null;
  private disposed: boolean;

  constructor(
    client: DeskApiClient,
    mode: DataSourceMode,
    incidentId: string | null = null,
  ) {
    this.client = client;
    this.mode = mode;
    this.incidentId = incidentId;
    this.state = createInitialReviewLearningState();
    this.listeners = new Set();

    this.contextEpoch = 0;
    this.reviewSeq = 0;
    this.evaluationSeq = 0;
    this.reviewAbort = null;
    this.evaluationAbort = null;
    this.disposed = false;
  }

  getState(): ReviewLearningState {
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

  subscribe(listener: (state: ReviewLearningState) => void): () => void {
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

  private patchState(patch: Partial<ReviewLearningState>): void {
    this.state = { ...this.state, ...patch };
    this.emit();
  }

  setContext(
    nextClient: DeskApiClient,
    nextMode: DataSourceMode,
    nextIncidentId: string | null,
  ): void {
    if (this.disposed) {
      return;
    }
    const clientOrModeChanged = nextClient !== this.client || nextMode !== this.mode;
    const incidentChanged = nextIncidentId !== this.incidentId;
    if (!clientOrModeChanged && !incidentChanged) {
      return;
    }

    if (clientOrModeChanged) {
      this.reviewAbort?.abort();
      this.reviewAbort = null;
      this.evaluationAbort?.abort();
      this.evaluationAbort = null;
      this.contextEpoch += 1;
      this.reviewSeq += 1;
      this.evaluationSeq += 1;
      this.client = nextClient;
      this.mode = nextMode;
      this.incidentId = nextIncidentId;
      this.state = createInitialReviewLearningState();
      this.emit();
      return;
    }

    // Only incidentId changed: abort and reset PIR slice while retaining evaluation slice.
    this.reviewAbort?.abort();
    this.reviewAbort = null;
    this.reviewSeq += 1;
    this.incidentId = nextIncidentId;
    this.patchState({
      review: null,
      loadingReview: false,
      reviewError: null,
      reviewUnavailableReason: null,
    });
  }

  async loadReview(targetIncidentId?: string): Promise<PostIncidentReview | null> {
    if (this.disposed) {
      return null;
    }
    if (targetIncidentId !== undefined && targetIncidentId !== this.incidentId) {
      this.setContext(this.client, this.mode, targetIncidentId);
    }
    const id = this.incidentId;
    if (!id) {
      this.patchState({
        review: null,
        loadingReview: false,
        reviewError: null,
        reviewUnavailableReason: null,
      });
      return null;
    }

    this.reviewAbort?.abort();
    const ac = new AbortController();
    this.reviewAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.reviewSeq;
    const client = this.client;

    this.patchState({
      loadingReview: true,
      reviewError: null,
      reviewUnavailableReason: null,
    });

    try {
      const review = await client.getReview(id, { signal: ac.signal });
      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.reviewSeq ||
        ac.signal.aborted
      ) {
        return null;
      }
      this.patchState({
        review,
        loadingReview: false,
        reviewError: null,
        reviewUnavailableReason: null,
      });
      return review;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.reviewSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ loadingReview: false });
        return null;
      }
      const unavailableReason = detectPendingBackendReason(err, "review");
      this.patchState({
        review: null,
        loadingReview: false,
        reviewError: normalized,
        reviewUnavailableReason: unavailableReason,
      });
      return null;
    }
  }

  async loadEvaluation(): Promise<CalibrationSummary | null> {
    if (this.disposed) {
      return null;
    }

    this.evaluationAbort?.abort();
    const ac = new AbortController();
    this.evaluationAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.evaluationSeq;
    const client = this.client;

    this.patchState({
      loadingEvaluation: true,
      evaluationError: null,
      evaluationUnavailableReason: null,
    });

    try {
      const evaluation = await client.getEvaluation({ signal: ac.signal });
      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.evaluationSeq ||
        ac.signal.aborted
      ) {
        return null;
      }
      this.patchState({
        evaluation,
        loadingEvaluation: false,
        evaluationError: null,
        evaluationUnavailableReason: null,
      });
      return evaluation;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.evaluationSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ loadingEvaluation: false });
        return null;
      }
      const unavailableReason = detectPendingBackendReason(err, "evaluation");
      this.patchState({
        evaluation: null,
        loadingEvaluation: false,
        evaluationError: normalized,
        evaluationUnavailableReason: unavailableReason,
      });
      return null;
    }
  }

  async loadAll(targetIncidentId?: string): Promise<void> {
    if (this.disposed) {
      return;
    }
    await Promise.allSettled([
      this.loadReview(targetIncidentId),
      this.loadEvaluation(),
    ]);
  }

  dispose(): void {
    this.disposed = true;
    this.reviewAbort?.abort();
    this.reviewAbort = null;
    this.evaluationAbort?.abort();
    this.evaluationAbort = null;
    this.listeners.clear();
  }
}

export interface FormatPirOptions {
  incident?: IncidentView | null;
  events?: readonly EventEnvelope[];
}

function formatBoolOrUnknown(value: boolean | null | undefined): string {
  if (value === true) return "Yes";
  if (value === false) return "No";
  return "Unknown";
}

function formatNumOrUnknown(value: number | null | undefined, suffix = ""): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "Unknown";
  }
  return `${value}${suffix}`;
}

/**
 * Formats a backend PostIncidentReview into a clean, strictly evidence-grounded Markdown PIR.
 * Never invents timestamps, evidence references, or recovery outcomes.
 */
export function formatPirAsMarkdown(
  review: PostIncidentReview,
  options: FormatPirOptions = {},
): string {
  const lines: string[] = [];
  const incident = options.incident ?? null;
  const events = options.events ?? [];

  lines.push(`# Post-Incident Review: ${review.incident_id}`);
  lines.push("");
  lines.push(`- **Incident ID:** \`${review.incident_id}\``);
  lines.push(`- **Run ID:** \`${review.run_id}\``);
  if (incident) {
    lines.push(`- **Severity:** ${incident.severity}`);
    lines.push(`- **Lifecycle State:** ${incident.lifecycle}`);
    lines.push(`- **Recorded As Of:** ${incident.as_of}`);
  }

  // Executive Summary & Impact
  lines.push("");
  lines.push("## Executive Summary");
  lines.push("");
  if (review.impact) {
    lines.push(`- **Observed Impact:** ${review.impact.observed || "Unknown"}`);
    lines.push(`- **Potential Impact:** ${review.impact.potential || "Unknown"}`);
    lines.push(
      `- **Failed User Requests:** ${formatNumOrUnknown(review.impact.users_failed_requests)}`,
    );
    lines.push(`- **Total Attempts:** ${formatNumOrUnknown(review.impact.attempts)}`);
    if (review.impact.merchant_count !== undefined && review.impact.merchant_count !== null) {
      lines.push(`- **Affected Merchants:** ${formatNumOrUnknown(review.impact.merchant_count)}`);
    }
    if (review.impact.amplification !== undefined && review.impact.amplification !== null) {
      lines.push(`- **Retry Amplification:** ${formatNumOrUnknown(review.impact.amplification, "x")}`);
    }
  } else {
    lines.push("No impact summary recorded by the backend.");
  }

  if (review.budget) {
    lines.push("");
    lines.push(
      `- **Error Budget (${review.budget.basis}):** spent ${formatNumOrUnknown(review.budget.spent)} / allowance ${formatNumOrUnknown(review.budget.allowance)} (remaining: ${formatNumOrUnknown(review.budget.remaining)}, horizon: ${review.budget.horizon_s}s)`,
    );
  }

  // Verified Timeline
  lines.push("");
  lines.push("## Verified Timeline");
  lines.push("");
  const eventById = new Map<string, EventEnvelope>();
  for (const ev of events) {
    eventById.set(ev.event_id, ev);
  }

  if (review.timeline_event_ids.length > 0) {
    for (const eventId of review.timeline_event_ids) {
      const matched = eventById.get(eventId);
      if (matched) {
        const desc = describeAuditEvent(matched);
        lines.push(
          `- **${matched.occurred_at}** — **${desc.title}** (${desc.toneLabel}) by ${desc.actorLabel}: ${desc.summary} (\`${eventId}\`)`,
        );
      } else {
        lines.push(`- Event \`${eventId}\` (detailed envelope not loaded)`);
      }
    }
  } else if (events.length > 0) {
    for (const ev of sortAuditEvents(events)) {
      const desc = describeAuditEvent(ev);
      lines.push(
        `- **${ev.occurred_at}** — **${desc.title}** (${desc.toneLabel}) by ${desc.actorLabel}: ${desc.summary} (\`${ev.event_id}\`)`,
      );
    }
  } else {
    lines.push("No timeline events recorded.");
  }

  // Root Cause & Evidence References
  lines.push("");
  lines.push("## Root Cause & Evidence References");
  lines.push("");
  lines.push(
    review.causal_narrative && review.causal_narrative.trim().length > 0
      ? review.causal_narrative.trim()
      : "No causal narrative recorded yet.",
  );
  lines.push("");
  lines.push("### Cited Evidence References");
  lines.push("");
  if (review.evidence_refs.length > 0) {
    for (const ref of review.evidence_refs) {
      lines.push(`- \`${ref}\``);
    }
  } else {
    lines.push("- None recorded.");
  }

  // Recovery Actions & Verification Outcome
  lines.push("");
  lines.push("## Recovery Actions & Verification Outcome");
  lines.push("");
  lines.push("### Recorded Actions");
  lines.push("");
  if (review.actions.length > 0) {
    for (const action of review.actions) {
      const appliedAt = action.applied_at ? ` at ${action.applied_at}` : "";
      lines.push(
        `- \`${action.command_id}\` — target \`${action.target}\`, status **${action.status}**${appliedAt}`,
      );
    }
  } else {
    lines.push("- No external recovery actions applied.");
  }

  lines.push("");
  lines.push("### Verification Outcome");
  lines.push("");
  if (review.verification) {
    const v = review.verification;
    lines.push(`- **Disposition:** ${v.disposition}`);
    lines.push(`- **Cause Removed:** ${formatBoolOrUnknown(v.cause_removed)}`);
    lines.push(`- **Symptom Resolved:** ${formatBoolOrUnknown(v.symptom_resolved)}`);
    lines.push(`- **Telemetry Coverage:** ${formatNumOrUnknown(v.coverage)}`);
    if (v.hold_start || v.hold_end) {
      lines.push(`- **Hold Window:** ${v.hold_start ?? "Unknown"} to ${v.hold_end ?? "Unknown"}`);
    }
    if (v.remaining_gap) {
      lines.push(`- **Remaining Gap:** ${v.remaining_gap}`);
    }
  } else {
    lines.push("- Verification not yet recorded.");
  }

  // Follow-up Action Items (strictly grounded in backend gaps & verification state)
  lines.push("");
  lines.push("## Action Items & Follow-Ups");
  lines.push("");
  const actionItems: string[] = [];
  for (const gap of review.gaps) {
    const trimmed = gap.trim();
    if (trimmed.length > 0) {
      actionItems.push(`Address recorded telemetry/evidence gap: \`${trimmed}\``);
    }
  }
  if (review.verification?.remaining_gap && review.verification.remaining_gap.trim().length > 0) {
    actionItems.push(`Resolve verification gap: ${review.verification.remaining_gap.trim()}`);
  }
  if (!review.verification || review.verification.disposition !== "pass") {
    actionItems.push(
      "Complete post-recovery verification and authorized human closure before resolving.",
    );
  }
  if (actionItems.length > 0) {
    for (const item of actionItems) {
      lines.push(`- [ ] ${item}`);
    }
  } else {
    lines.push("- No open gaps or follow-up items recorded.");
  }

  return lines.join("\n");
}

/* ============================================================================
 * 3. Platform Health & Readiness Probes (`PlatformHealthController`)
 * ============================================================================ */

export type ProbeKey = "livez" | "readyz" | "health" | "killSwitch";

export type ProbeVisualStatus = "healthy" | "degraded" | "blocked" | "unknown";

export interface ProbeDiagnostic {
  key: ProbeKey;
  label: string;
  endpointPath: string;
  ok: boolean;
  status: ProbeVisualStatus;
  statusText: string;
  latencyMs: number | null;
  checkedAt: string | null;
  summary: string;
  error: ErrorBody | null;
}

export interface PlatformHealthControllerState extends PlatformProbeState {
  probes: Record<ProbeKey, ProbeDiagnostic>;
}

export interface ApiCapabilityRow {
  key: string;
  method: EndpointMetadata["method"];
  path: string;
  status: EndpointImplementationStatus;
  statusLabel: string;
  note: string;
}

export function getApiCapabilityRows(): ApiCapabilityRow[] {
  return Object.entries(API_ENDPOINT_CATALOG).map(([key, meta]) => ({
    key,
    method: meta.method,
    path: meta.path,
    status: meta.status,
    statusLabel: meta.status === "implemented" ? "Live" : "Pending Backend",
    note: meta.note,
  }));
}

function createInitialProbeDiagnostic(
  key: ProbeKey,
  label: string,
  endpointPath: string,
  summary: string,
): ProbeDiagnostic {
  return {
    key,
    label,
    endpointPath,
    ok: false,
    status: "unknown",
    statusText: "Unknown",
    latencyMs: null,
    checkedAt: null,
    summary,
    error: null,
  };
}

export function createInitialPlatformProbeState(
  seed: { health?: PlatformHealth | null; killSwitch?: KillSwitchState | null } = {},
): PlatformHealthControllerState {
  return {
    livez: null,
    readyz: null,
    health: seed.health ?? null,
    killSwitch: seed.killSwitch ?? null,
    loading: false,
    error: null,
    lastCheckedAt: null,
    probes: {
      livez: createInitialProbeDiagnostic(
        "livez",
        "Process Liveness",
        API_ENDPOINT_CATALOG.livez.path,
        "Checks whether the API process is responsive.",
      ),
      readyz: createInitialProbeDiagnostic(
        "readyz",
        "Store Readiness",
        API_ENDPOINT_CATALOG.readyz.path,
        "Checks whether the backend store and dependencies are ready for traffic.",
      ),
      health: createInitialProbeDiagnostic(
        "health",
        "Platform Health",
        API_ENDPOINT_CATALOG.platform.path,
        "Reports durability, telemetry mode, worker state, and dead-man alerts.",
      ),
      killSwitch: createInitialProbeDiagnostic(
        "killSwitch",
        "Global Kill Switch",
        API_ENDPOINT_CATALOG.getKillSwitch.path,
        "Reports global L0 safety stop posture and concurrency version.",
      ),
    },
  };
}

function nowMs(): number {
  return Date.now();
}

function evaluateLivezProbe(
  res: LivezResponse,
  latencyMs: number,
  checkedAt: string,
): ProbeDiagnostic {
  const normalized = (res.status ?? "").trim().toLowerCase();
  const isOk = normalized === "ok" || normalized === "alive" || normalized === "healthy";
  return {
    key: "livez",
    label: "Process Liveness",
    endpointPath: API_ENDPOINT_CATALOG.livez.path,
    ok: isOk,
    status: isOk ? "healthy" : "degraded",
    statusText: isOk ? "Healthy" : "Degraded",
    latencyMs,
    checkedAt,
    summary: isOk
      ? `API process is alive${res.service ? ` (${res.service})` : ""}.`
      : `API reported non-standard liveness status "${res.status}".`,
    error: null,
  };
}

function evaluateReadyzProbe(
  res: ReadyzResponse,
  latencyMs: number,
  checkedAt: string,
): ProbeDiagnostic {
  const normalized = (res.status ?? "").trim().toLowerCase();
  const isReady = normalized === "ready" || normalized === "ok";
  const dbInfo = res.database ? `Database: ${res.database}` : null;
  const modeInfo = res.mode ? `Mode: ${res.mode}` : null;
  const detailParts = [dbInfo, modeInfo].filter(Boolean).join(" · ");

  return {
    key: "readyz",
    label: "Store Readiness",
    endpointPath: API_ENDPOINT_CATALOG.readyz.path,
    ok: isReady,
    status: isReady ? "healthy" : "degraded",
    statusText: isReady ? "Ready" : "Degraded",
    latencyMs,
    checkedAt,
    summary: isReady
      ? `Backend is ready to serve requests.${detailParts ? ` ${detailParts}.` : ""}`
      : `Backend readiness reported "${res.status}".${detailParts ? ` ${detailParts}.` : ""}`,
    error: null,
  };
}

function evaluateHealthProbe(
  res: PlatformHealth,
  latencyMs: number,
  checkedAt: string,
): ProbeDiagnostic {
  const normalized = (res.status ?? "").trim().toLowerCase();
  const isHealthy = normalized === "ready" || normalized === "ok" || normalized === "healthy";
  const isMock = normalized === "mock" || res.telemetry_mode === "mock";
  const hasAlerts = res.alerts.length > 0;
  const status: ProbeVisualStatus =
    isHealthy && res.durable_store && !hasAlerts
      ? "healthy"
      : isMock
        ? "degraded"
        : normalized === "failed" || normalized === "unhealthy"
          ? "blocked"
          : "degraded";
  const statusText =
    status === "healthy"
      ? "Healthy"
      : isMock
        ? "Mock Mode"
        : status === "blocked"
          ? "Blocked"
          : "Degraded";

  const durability = res.durable_store
    ? `Durable store active (${res.store_mode ?? "postgres"})`
    : `Non-durable store (${res.store_mode ?? "in-memory"})`;
  const alertText = hasAlerts
    ? `${res.alerts.length} active alert${res.alerts.length === 1 ? "" : "s"}`
    : "no active alerts";

  return {
    key: "health",
    label: "Platform Health",
    endpointPath: API_ENDPOINT_CATALOG.platform.path,
    ok: true,
    status,
    statusText,
    latencyMs,
    checkedAt,
    summary: `${durability}; telemetry mode: ${res.telemetry_mode}; ${alertText}.`,
    error: null,
  };
}

function evaluateKillSwitchProbe(
  res: KillSwitchState,
  latencyMs: number,
  checkedAt: string,
): ProbeDiagnostic {
  return {
    key: "killSwitch",
    label: "Global Kill Switch",
    endpointPath: API_ENDPOINT_CATALOG.getKillSwitch.path,
    ok: true,
    status: res.kill_enabled ? "blocked" : "healthy",
    statusText: res.kill_enabled ? "Active (L0 Halted)" : "Inactive (Cleared)",
    latencyMs,
    checkedAt,
    summary: res.kill_enabled
      ? `Global safety stop is ENGAGED (v${res.version}). Automated proposals and writes are halted.`
      : `Global kill switch is cleared (v${res.version}). Real external remediation remains disabled by policy.`,
    error: null,
  };
}

function evaluateFailedProbe(
  key: ProbeKey,
  label: string,
  endpointPath: string,
  err: unknown,
  latencyMs: number,
  checkedAt: string,
): ProbeDiagnostic {
  const normalized = normalizeApiError(err) ?? {
    error: "PROBE_FAILED",
    message: `${label} probe failed.`,
    detail: "Unable to complete health check.",
  };
  return {
    key,
    label,
    endpointPath,
    ok: false,
    status: "blocked",
    statusText: "Unreachable",
    latencyMs,
    checkedAt,
    summary: `${normalized.message} (${normalized.error})`,
    error: normalized,
  };
}

export class PlatformHealthController {
  private client: DeskApiClient;
  private mode: DataSourceMode;
  private state: PlatformHealthControllerState;
  private readonly listeners: Set<(state: PlatformHealthControllerState) => void>;

  private contextEpoch: number;
  private probeSeq: number;
  private probeAbort: AbortController | null;
  private disposed: boolean;

  constructor(
    client: DeskApiClient,
    mode: DataSourceMode,
    seed: { health?: PlatformHealth | null; killSwitch?: KillSwitchState | null } = {},
  ) {
    this.client = client;
    this.mode = mode;
    this.state = createInitialPlatformProbeState(seed);
    this.listeners = new Set();

    this.contextEpoch = 0;
    this.probeSeq = 0;
    this.probeAbort = null;
    this.disposed = false;
  }

  getState(): PlatformHealthControllerState {
    return this.state;
  }

  getMode(): DataSourceMode {
    return this.mode;
  }

  getCapabilityRows(): ApiCapabilityRow[] {
    return getApiCapabilityRows();
  }

  isDisposed(): boolean {
    return this.disposed;
  }

  subscribe(listener: (state: PlatformHealthControllerState) => void): () => void {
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

  private patchState(patch: Partial<PlatformHealthControllerState>): void {
    this.state = { ...this.state, ...patch };
    this.emit();
  }

  setContext(
    nextClient: DeskApiClient,
    nextMode: DataSourceMode,
    seed: { health?: PlatformHealth | null; killSwitch?: KillSwitchState | null } = {},
  ): void {
    if (this.disposed) {
      return;
    }
    if (nextClient === this.client && nextMode === this.mode) {
      return;
    }
    this.probeAbort?.abort();
    this.probeAbort = null;
    this.contextEpoch += 1;
    this.probeSeq += 1;
    this.client = nextClient;
    this.mode = nextMode;
    this.state = createInitialPlatformProbeState(seed);
    this.emit();
  }

  /**
   * Executes all 4 independent probes via Promise.allSettled so a partial failure
   * never blanks out the remaining healthy probes. Race-safe via epoch + seq + AbortController.
   */
  async refreshProbes(): Promise<PlatformHealthControllerState | null> {
    if (this.disposed) {
      return null;
    }

    this.probeAbort?.abort();
    const ac = new AbortController();
    this.probeAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.probeSeq;
    const client = this.client;

    this.patchState({
      loading: true,
      error: null,
    });

    const timed = async <T>(fn: () => Promise<T>): Promise<{ value: T; latencyMs: number }> => {
      const start = nowMs();
      const value = await fn();
      return { value, latencyMs: Math.max(0, nowMs() - start) };
    };

    const startAll = nowMs();
    const [livezRes, readyzRes, healthRes, killRes] = await Promise.allSettled([
      timed(() => client.getLivez({ signal: ac.signal })),
      timed(() => client.getReadyz({ signal: ac.signal })),
      timed(() => client.getPlatformHealth({ signal: ac.signal })),
      timed(() => client.getKillSwitch({ signal: ac.signal })),
    ]);

    if (
      this.disposed ||
      epoch !== this.contextEpoch ||
      seq !== this.probeSeq ||
      ac.signal.aborted
    ) {
      return null;
    }

    const checkedAt = new Date().toISOString();
    const fallbackLatency = Math.max(0, nowMs() - startAll);

    const livez = livezRes.status === "fulfilled" ? livezRes.value.value : null;
    const readyz = readyzRes.status === "fulfilled" ? readyzRes.value.value : null;
    const health = healthRes.status === "fulfilled" ? healthRes.value.value : null;
    const killSwitch = killRes.status === "fulfilled" ? killRes.value.value : null;

    const probes: Record<ProbeKey, ProbeDiagnostic> = {
      livez:
        livezRes.status === "fulfilled"
          ? evaluateLivezProbe(livezRes.value.value, livezRes.value.latencyMs, checkedAt)
          : evaluateFailedProbe(
              "livez",
              "Process Liveness",
              API_ENDPOINT_CATALOG.livez.path,
              livezRes.reason,
              fallbackLatency,
              checkedAt,
            ),
      readyz:
        readyzRes.status === "fulfilled"
          ? evaluateReadyzProbe(readyzRes.value.value, readyzRes.value.latencyMs, checkedAt)
          : evaluateFailedProbe(
              "readyz",
              "Store Readiness",
              API_ENDPOINT_CATALOG.readyz.path,
              readyzRes.reason,
              fallbackLatency,
              checkedAt,
            ),
      health:
        healthRes.status === "fulfilled"
          ? evaluateHealthProbe(healthRes.value.value, healthRes.value.latencyMs, checkedAt)
          : evaluateFailedProbe(
              "health",
              "Platform Health",
              API_ENDPOINT_CATALOG.platform.path,
              healthRes.reason,
              fallbackLatency,
              checkedAt,
            ),
      killSwitch:
        killRes.status === "fulfilled"
          ? evaluateKillSwitchProbe(killRes.value.value, killRes.value.latencyMs, checkedAt)
          : evaluateFailedProbe(
              "killSwitch",
              "Global Kill Switch",
              API_ENDPOINT_CATALOG.getKillSwitch.path,
              killRes.reason,
              fallbackLatency,
              checkedAt,
            ),
    };

    const failedProbes = Object.values(probes).filter((p) => p.error !== null);
    let summaryError: ErrorBody | null = null;
    if (failedProbes.length > 0) {
      const names = failedProbes.map((p) => p.endpointPath).join(", ");
      const firstErr = failedProbes[0]!.error!;
      summaryError =
        failedProbes.length === 1
          ? firstErr
          : {
              error: "PARTIAL_PROBE_FAILURE",
              message: `${failedProbes.length} of 4 platform probes failed (${names}).`,
              detail: failedProbes
                .map((p) => `${p.endpointPath}: ${p.error?.error ?? "ERROR"} — ${p.error?.message ?? ""}`)
                .join("; "),
            };
    }

    const nextState: PlatformHealthControllerState = {
      livez,
      readyz,
      health,
      killSwitch,
      loading: false,
      error: summaryError,
      lastCheckedAt: checkedAt,
      probes,
    };

    this.state = nextState;
    this.emit();
    return nextState;
  }

  dispose(): void {
    this.disposed = true;
    this.probeAbort?.abort();
    this.probeAbort = null;
    this.listeners.clear();
  }
}
