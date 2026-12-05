/**
 * Runtime contract validators for critical API responses.
 * TypeScript compile-time types cannot guarantee valid runtime payloads.
 */

import type {
  AutonomyLevel,
  DataQuality,
  EffectReceipt,
  ErrorBody,
  EventEnvelope,
  EvidenceKind,
  EvidenceRef,
  GuardOutcome,
  GuardTrace,
  HumanDecisionState,
  IncidentView,
  InvestigateResponse,
  KillSwitchState,
  LifecycleState,
  LivezResponse,
  Outcome,
  PageResponse,
  PlatformHealth,
  ProcessingStatus,
  ReadyzResponse,
  ReceiptStatus,
  RunReading,
  RunResponse,
  RunStatus,
  ScenarioCatalogResponse,
  Severity,
  SliEvaluation,
  TrajectoryStep,
  Verification,
} from "./types.ts";

const LIFECYCLE_STATES: ReadonlySet<string> = new Set<LifecycleState>([
  "DETECTED",
  "ATTRIBUTING",
  "ATTRIBUTED",
  "NEEDS_REVIEW",
  "PLANNING",
  "AWAITING_APPROVAL",
  "EXECUTING",
  "VERIFYING",
  "RESOLVED",
  "ESCALATED",
]);

const PROCESSING_STATUSES: ReadonlySet<string> = new Set<ProcessingStatus>([
  "queued",
  "running",
  "degraded",
  "failed",
  "completed",
]);

const HUMAN_DECISION_STATES: ReadonlySet<string> = new Set<HumanDecisionState>([
  "pending",
  "confirmed",
  "edited",
  "rejected",
  "taken_over",
]);

const SEVERITIES: ReadonlySet<string> = new Set<Severity>([
  "SEV-1",
  "SEV-2",
  "SEV-3",
  "UNATTRIBUTED",
]);

const AUTONOMY_LEVELS: ReadonlySet<string> = new Set<AutonomyLevel>(["L0", "L1", "L2", "L3"]);

const RECEIPT_STATUSES: ReadonlySet<string> = new Set<ReceiptStatus>([
  "pending",
  "applied",
  "refused",
  "failed",
  "unknown",
  "compensated",
]);

const GUARD_OUTCOMES: ReadonlySet<string> = new Set<GuardOutcome>(["pass", "hold", "refuse"]);

const DATA_QUALITIES: ReadonlySet<string> = new Set<DataQuality>([
  "measured",
  "partial",
  "projected",
  "unavailable",
]);

const EVIDENCE_KINDS: ReadonlySet<string> = new Set<EvidenceKind>([
  "request",
  "metric",
  "log",
  "span",
  "change",
  "controller",
  "operator",
]);

const RUN_READINGS: ReadonlySet<string> = new Set<RunReading>([
  "part1",
  "corrected",
  "advanced",
  "fault",
  "supplement",
]);

const RUN_STATUSES: ReadonlySet<string> = new Set<RunStatus>([
  "queued",
  "running",
  "completed",
  "degraded",
  "failed",
]);

export class ResponseValidationError extends Error {
  readonly path: string;

  constructor(path: string, reason: string) {
    super(`Invalid API response at ${path}: ${reason}`);
    this.name = "ResponseValidationError";
    this.path = path;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function expectRecord(value: unknown, path: string): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new ResponseValidationError(path, "expected JSON object");
  }
  return value;
}

function expectString(value: unknown, path: string, allowEmpty = false): string {
  if (typeof value !== "string" || (!allowEmpty && value.trim().length === 0)) {
    throw new ResponseValidationError(path, allowEmpty ? "expected string" : "expected non-empty string");
  }
  return value;
}

function expectBoolean(value: unknown, path: string): boolean {
  if (typeof value !== "boolean") {
    throw new ResponseValidationError(path, "expected boolean");
  }
  return value;
}

function expectInteger(value: unknown, path: string, min?: number): number {
  if (typeof value !== "number" || !Number.isInteger(value) || (min !== undefined && value < min)) {
    throw new ResponseValidationError(
      path,
      min !== undefined ? `expected integer >= ${min}` : "expected integer",
    );
  }
  return value;
}

function expectEnum<T extends string>(value: unknown, allowed: ReadonlySet<string>, path: string): T {
  if (typeof value !== "string" || !allowed.has(value)) {
    throw new ResponseValidationError(
      path,
      `unexpected value ${JSON.stringify(value)}; expected one of [${Array.from(allowed).join(", ")}]`,
    );
  }
  return value as T;
}

function expectArray(value: unknown, path: string): unknown[] {
  if (!Array.isArray(value)) {
    throw new ResponseValidationError(path, "expected array");
  }
  return value;
}

function expectStringArray(value: unknown, path: string): string[] {
  const arr = expectArray(value, path);
  arr.forEach((item, idx) => expectString(item, `${path}[${idx}]`));
  return arr as string[];
}

function expectNullableNumber(value: unknown, path: string): number | null {
  if (value === null) return null;
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new ResponseValidationError(path, "expected finite number or null");
  }
  return value;
}

export function isCanonicalErrorBody(value: unknown): value is ErrorBody {
  if (!isRecord(value)) return false;
  return (
    typeof value.error === "string" &&
    value.error.trim().length > 0 &&
    typeof value.message === "string" &&
    typeof value.detail === "string"
  );
}

export function validateLivez(data: unknown): LivezResponse {
  const obj = expectRecord(data, "livez");
  expectString(obj.status, "livez.status");
  return obj as unknown as LivezResponse;
}

export function validateReadyz(data: unknown): ReadyzResponse {
  const obj = expectRecord(data, "readyz");
  expectString(obj.status, "readyz.status");
  return obj as unknown as ReadyzResponse;
}

export function validatePlatformHealth(data: unknown): PlatformHealth {
  const obj = expectRecord(data, "platform");
  expectString(obj.status, "platform.status");
  expectBoolean(obj.durable_store, "platform.durable_store");
  expectString(obj.telemetry_mode, "platform.telemetry_mode");
  expectBoolean(obj.kill_switch_enabled, "platform.kill_switch_enabled");
  expectArray(obj.alerts, "platform.alerts");
  return obj as unknown as PlatformHealth;
}

export function validateKillSwitchState(data: unknown): KillSwitchState {
  const obj = expectRecord(data, "kill_switch");
  expectBoolean(obj.kill_enabled, "kill_switch.kill_enabled");
  expectInteger(obj.version, "kill_switch.version", 0);
  return obj as unknown as KillSwitchState;
}

export function validateScenarioCatalog(data: unknown): ScenarioCatalogResponse {
  const obj = expectRecord(data, "scenarios");
  expectString(obj.reading, "scenarios.reading");
  const list = expectArray(obj.scenarios, "scenarios.scenarios");
  list.forEach((entry, idx) => {
    const rec = expectRecord(entry, `scenarios.scenarios[${idx}]`);
    expectString(rec.id, `scenarios.scenarios[${idx}].id`);
    expectString(rec.title, `scenarios.scenarios[${idx}].title`);
    expectString(rec.dataset_ref, `scenarios.scenarios[${idx}].dataset_ref`);
  });
  return obj as unknown as ScenarioCatalogResponse;
}

export function validateRunResponse(data: unknown): RunResponse {
  const obj = expectRecord(data, "run");
  expectString(obj.id, "run.id");
  expectString(obj.dataset_ref, "run.dataset_ref");
  expectEnum<RunReading>(obj.reading, RUN_READINGS, "run.reading");
  expectString(obj.source_hash, "run.source_hash");
  expectEnum<RunStatus>(obj.status, RUN_STATUSES, "run.status");
  const origWin = expectRecord(obj.original_window, "run.original_window");
  expectString(origWin.start, "run.original_window.start");
  expectString(origWin.end, "run.original_window.end");
  const mappedWin = expectRecord(obj.mapped_window, "run.mapped_window");
  expectString(mappedWin.start, "run.mapped_window.start");
  expectString(mappedWin.end, "run.mapped_window.end");
  return obj as unknown as RunResponse;
}

export function validateGuardTrace(data: unknown, path = "guard_trace"): GuardTrace {
  const obj = expectRecord(data, path);
  expectEnum<GuardOutcome>(obj.effective_decision, GUARD_OUTCOMES, `${path}.effective_decision`);
  const guards = expectArray(obj.guards, `${path}.guards`);
  guards.forEach((entry, idx) => {
    const g = expectRecord(entry, `${path}.guards[${idx}]`);
    expectString(g.guard_id, `${path}.guards[${idx}].guard_id`);
    expectEnum<GuardOutcome>(g.outcome, GUARD_OUTCOMES, `${path}.guards[${idx}].outcome`);
    expectString(g.reason_code, `${path}.guards[${idx}].reason_code`);
    expectString(g.message, `${path}.guards[${idx}].message`, true);
  });
  return obj as unknown as GuardTrace;
}

export function validateSliEvaluation(data: unknown, path = "sli"): SliEvaluation {
  const obj = expectRecord(data, path);
  expectString(obj.id, `${path}.id`);
  const scope = expectRecord(obj.scope, `${path}.scope`);
  expectString(scope.environment, `${path}.scope.environment`);
  if (typeof obj.objective !== "number" || !Number.isFinite(obj.objective)) {
    throw new ResponseValidationError(`${path}.objective`, "expected finite number");
  }
  expectNullableNumber(obj.good, `${path}.good`);
  expectNullableNumber(obj.bad, `${path}.bad`);
  expectNullableNumber(obj.total, `${path}.total`);
  expectNullableNumber(obj.coverage, `${path}.coverage`);
  expectEnum<DataQuality>(obj.quality, DATA_QUALITIES, `${path}.quality`);
  expectArray(obj.exclusions, `${path}.exclusions`);
  const tiers = expectArray(obj.tiers, `${path}.tiers`);
  tiers.forEach((tier, idx) => {
    const t = expectRecord(tier, `${path}.tiers[${idx}]`);
    expectString(t.tier_name, `${path}.tiers[${idx}].tier_name`);
    expectNullableNumber(t.burn_short, `${path}.tiers[${idx}].burn_short`);
    expectNullableNumber(t.burn_long, `${path}.tiers[${idx}].burn_long`);
    if (t.page_decision !== null && typeof t.page_decision !== "boolean") {
      throw new ResponseValidationError(`${path}.tiers[${idx}].page_decision`, "expected boolean or null");
    }
  });
  return obj as unknown as SliEvaluation;
}

export function validateVerification(data: unknown, path = "verification"): Verification {
  const obj = expectRecord(data, path);
  expectString(obj.id, `${path}.id`);
  expectString(obj.action_ref, `${path}.action_ref`);
  if (obj.cause_removed !== null) expectBoolean(obj.cause_removed, `${path}.cause_removed`);
  if (obj.symptom_resolved !== null) expectBoolean(obj.symptom_resolved, `${path}.symptom_resolved`);
  if (obj.hold_start !== null) expectString(obj.hold_start, `${path}.hold_start`);
  if (obj.hold_end !== null) expectString(obj.hold_end, `${path}.hold_end`);
  expectNullableNumber(obj.coverage, `${path}.coverage`);
  expectStringArray(obj.sli_refs, `${path}.sli_refs`);
  expectEnum(obj.disposition, new Set(["pass", "hold", "fail", "unknown"]), `${path}.disposition`);
  return obj as unknown as Verification;
}

export function validateIncidentView(data: unknown, path = "incident"): IncidentView {
  const obj = expectRecord(data, path);
  expectString(obj.incident_id, `${path}.incident_id`);
  expectString(obj.run_id, `${path}.run_id`);
  expectString(obj.as_of, `${path}.as_of`);
  expectInteger(obj.version, `${path}.version`, 0);
  expectEnum<LifecycleState>(obj.lifecycle, LIFECYCLE_STATES, `${path}.lifecycle`);
  expectEnum<ProcessingStatus>(obj.processing, PROCESSING_STATUSES, `${path}.processing`);
  expectEnum<HumanDecisionState>(obj.decision, HUMAN_DECISION_STATES, `${path}.decision`);
  expectEnum<Severity>(obj.severity, SEVERITIES, `${path}.severity`);
  expectString(obj.severity_reason, `${path}.severity_reason`, true);
  const scope = expectRecord(obj.scope, `${path}.scope`);
  expectString(scope.environment, `${path}.scope.environment`);
  expectStringArray(obj.sli_refs, `${path}.sli_refs`);
  expectArray(obj.plans, `${path}.plans`);
  if (obj.verification !== null) validateVerification(obj.verification, `${path}.verification`);
  expectStringArray(obj.gaps, `${path}.gaps`);
  expectStringArray(obj.degraded_sources, `${path}.degraded_sources`);
  expectStringArray(obj.allowed_actions, `${path}.allowed_actions`);
  if (obj.sli_summary !== undefined && obj.sli_summary !== null) {
    validateSliEvaluation(obj.sli_summary, `${path}.sli_summary`);
  }
  return obj as unknown as IncidentView;
}

export function validateIncidentPage(data: unknown): PageResponse<IncidentView> {
  const obj = expectRecord(data, "incidents");
  const items = expectArray(obj.items, "incidents.items");
  items.forEach((item, idx) => validateIncidentView(item, `incidents.items[${idx}]`));
  if (obj.next_cursor !== null && typeof obj.next_cursor !== "string") {
    throw new ResponseValidationError("incidents.next_cursor", "expected string or null");
  }
  return obj as unknown as PageResponse<IncidentView>;
}

export function validateTrajectoryPage(data: unknown): PageResponse<TrajectoryStep> {
  const obj = expectRecord(data, "trajectory");
  const items = expectArray(obj.items, "trajectory.items");
  items.forEach((item, idx) => {
    const step = expectRecord(item, `trajectory.items[${idx}]`);
    expectString(step.step_id, `trajectory.items[${idx}].step_id`);
    expectInteger(step.step_index, `trajectory.items[${idx}].step_index`, 0);
    expectString(step.reasoning_summary, `trajectory.items[${idx}].reasoning_summary`, true);
    if (step.guard_trace !== undefined && step.guard_trace !== null) {
      validateGuardTrace(step.guard_trace, `trajectory.items[${idx}].guard_trace`);
    }
  });
  return obj as unknown as PageResponse<TrajectoryStep>;
}

export function validateHistoryPage(data: unknown): PageResponse<EventEnvelope> {
  const obj = expectRecord(data, "history");
  const items = expectArray(obj.items, "history.items");
  items.forEach((item, idx) => {
    const ev = expectRecord(item, `history.items[${idx}]`);
    expectString(ev.event_id, `history.items[${idx}].event_id`);
    expectString(ev.stream_id, `history.items[${idx}].stream_id`);
    expectInteger(ev.stream_version, `history.items[${idx}].stream_version`, 1);
    expectString(ev.event_type, `history.items[${idx}].event_type`);
  });
  return obj as unknown as PageResponse<EventEnvelope>;
}

export function validateEvidenceRef(data: unknown): EvidenceRef {
  const obj = expectRecord(data, "evidence");
  expectString(obj.id, "evidence.id");
  expectString(obj.run_id, "evidence.run_id");
  expectEnum<EvidenceKind>(obj.kind, EVIDENCE_KINDS, "evidence.kind");
  expectString(obj.entity_ref, "evidence.entity_ref");
  expectString(obj.source_ref, "evidence.source_ref");
  expectString(obj.raw_digest, "evidence.raw_digest");
  expectString(obj.adapter, "evidence.adapter");
  expectEnum<DataQuality>(obj.quality, DATA_QUALITIES, "evidence.quality");
  return obj as unknown as EvidenceRef;
}

export function validateOutcome(data: unknown): Outcome {
  const obj = expectRecord(data, "outcome");
  expectString(obj.command_id, "outcome.command_id");
  expectEnum<ReceiptStatus>(obj.status, RECEIPT_STATUSES, "outcome.status");
  if (obj.guard_trace !== undefined && obj.guard_trace !== null) {
    validateGuardTrace(obj.guard_trace, "outcome.guard_trace");
  }
  return obj as unknown as Outcome;
}

export function validateEffectReceipt(data: unknown): EffectReceipt {
  const obj = expectRecord(data, "effect_receipt");
  expectString(obj.command_id, "effect_receipt.command_id");
  expectEnum<ReceiptStatus>(obj.status, RECEIPT_STATUSES, "effect_receipt.status");
  expectString(obj.effect_key, "effect_receipt.effect_key");
  expectString(obj.target, "effect_receipt.target");
  return obj as unknown as EffectReceipt;
}

export function validateInvestigateResponse(data: unknown): InvestigateResponse {
  const obj = expectRecord(data, "investigate");
  expectString(obj.incident_id, "investigate.incident_id");
  expectString(obj.run_id, "investigate.run_id");
  expectString(obj.stop_reason, "investigate.stop_reason");
  expectBoolean(obj.kill_switch_active, "investigate.kill_switch_active");
  expectEnum<AutonomyLevel>(obj.autonomy_level, AUTONOMY_LEVELS, "investigate.autonomy_level");
  expectBoolean(obj.real_remediation_enabled, "investigate.real_remediation_enabled");
  expectArray(obj.steps, "investigate.steps");
  return obj as unknown as InvestigateResponse;
}

export function validateSyntheticCatalog(raw: unknown): import("./types.ts").SyntheticCatalog {
  const obj = expectRecord(raw, "synthetic_catalog");
  expectString(obj.provenance, "synthetic_catalog.provenance");
  expectArray(obj.supported_services, "synthetic_catalog.supported_services");
  expectArray(obj.mechanisms, "synthetic_catalog.mechanisms");
  expectRecord(obj.limits, "synthetic_catalog.limits");
  return obj as unknown as import("./types.ts").SyntheticCatalog;
}

export function validateSyntheticIncidentResponse(
  raw: unknown,
): import("./types.ts").SyntheticIncidentResponse {
  const obj = expectRecord(raw, "synthetic_incident");
  expectString(obj.id, "synthetic_incident.id");
  expectString(obj.incident_id, "synthetic_incident.incident_id");
  expectString(obj.provenance, "synthetic_incident.provenance");
  expectBoolean(obj.provisional, "synthetic_incident.provisional");
  return obj as unknown as import("./types.ts").SyntheticIncidentResponse;
}

export function validateIncidentBrief(raw: unknown): import("./types.ts").IncidentBrief {
  const obj = expectRecord(raw, "incident_brief");
  expectString(obj.incident_id, "incident_brief.incident_id");
  expectString(obj.run_id, "incident_brief.run_id");
  expectString(obj.problem, "incident_brief.problem");
  expectString(obj.cause, "incident_brief.cause");
  expectString(obj.next_action, "incident_brief.next_action");
  expectString(obj.impact, "incident_brief.impact");
  expectArray(obj.uncertainty, "incident_brief.uncertainty");
  expectArray(obj.evidence_refs, "incident_brief.evidence_refs");
  return obj as unknown as import("./types.ts").IncidentBrief;
}

export function validateIncidentRecommendations(
  raw: unknown,
): import("./types.ts").IncidentRecommendationsResponse {
  const obj = expectRecord(raw, "recommendations");
  expectString(obj.incident_id, "recommendations.incident_id");
  expectBoolean(obj.real_remediation_enabled, "recommendations.real_remediation_enabled");
  expectBoolean(obj.kill_switch_active, "recommendations.kill_switch_active");
  expectEnum<AutonomyLevel>(obj.autonomy_level, AUTONOMY_LEVELS, "recommendations.autonomy_level");
  expectArray(obj.recommendations, "recommendations.recommendations");
  return obj as unknown as import("./types.ts").IncidentRecommendationsResponse;
}

export function validateIncidentAnalytics(raw: unknown): import("./types.ts").IncidentAnalytics {
  const obj = expectRecord(raw, "analytics");
  expectString(obj.incident_id, "analytics.incident_id");
  expectString(obj.run_id, "analytics.run_id");
  expectArray(obj.time_series, "analytics.time_series");
  const topology = expectRecord(obj.topology, "analytics.topology");
  expectArray(topology.nodes, "analytics.topology.nodes");
  expectArray(topology.edges, "analytics.topology.edges");
  expectArray(obj.gaps, "analytics.gaps");
  return obj as unknown as import("./types.ts").IncidentAnalytics;
}

export function validateLearningDecision(
  raw: unknown,
): import("./types.ts").LearningDecisionResponse {
  const obj = expectRecord(raw, "learning");
  expectString(obj.incident_id, "learning.incident_id");
  expectString(obj.run_id, "learning.run_id");
  expectInteger(obj.incident_version, "learning.incident_version", 1);
  if (obj.learning_review !== null) {
    const review = expectRecord(obj.learning_review, "learning.learning_review");
    expectBoolean(review.contradictory_evidence, "learning.contradictory_evidence");
    for (const key of ["selected_ref", "correction_ref"]) {
      if (review[key] !== null) expectString(review[key], `learning.${key}`);
    }
    expectArray(review.options, "learning.options").forEach((entry, index) => {
      const path = `learning.options[${index}]`;
      const option = expectRecord(entry, path);
      for (const key of ["ref", "gap", "question"]) expectString(option[key], `${path}.${key}`);
      expectArray(option.evidence_refs, `${path}.evidence_refs`)
        .forEach((ref) => expectString(ref, `${path}.evidence_refs`));
    });
  }
  return obj as unknown as import("./types.ts").LearningDecisionResponse;
}

export function validateReviewCorrection(raw: unknown): import("./types.ts").ReviewCorrection {
  const obj = expectRecord(raw, "correction");
  for (const key of ["id", "reviewer", "rationale", "valid_from", "feature_signature"]) {
    expectString(obj[key], `correction.${key}`);
  }
  for (const key of ["before", "after", "scope"]) {
    expectRecord(obj[key], `correction.${key}`);
  }
  expectInteger(obj.version, "correction.version", 1);
  if (obj.supersedes !== null) expectString(obj.supersedes, "correction.supersedes");
  expectArray(obj.evidence_refs, "correction.evidence_refs")
    .forEach((ref, i) => expectString(ref, `correction.evidence_refs[${i}]`));
  return obj as unknown as import("./types.ts").ReviewCorrection;
}

export function validateCorrectionsPage(
  raw: unknown,
): import("./types.ts").PageResponse<import("./types.ts").CorrectionItem> {
  const obj = expectRecord(raw, "corrections");
  expectArray(obj.items, "corrections.items");
  return obj as unknown as import("./types.ts").PageResponse<import("./types.ts").CorrectionItem>;
}
