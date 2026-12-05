/**
 * Contract-faithful offline mock API client reusing approved JSON fixtures directly
 * from docs/contracts/mocks/ to eliminate duplication and contract drift.
 *
 * Clearly reports telemetry_mode="mock". Never recomputes SLI, severity, or guards locally.
 */

import scenarioAJson from "../../../docs/contracts/mocks/scenario_a_incident.json" with { type: "json" };
import scenarioBSuppressedJson from "../../../docs/contracts/mocks/scenario_b_suppressed.json" with { type: "json" };
import scenarioFJson from "../../../docs/contracts/mocks/scenario_f_incident.json" with { type: "json" };
import scenarioFRefusalJson from "../../../docs/contracts/mocks/scenario_f_refusal_409.json" with { type: "json" };

import { ApiError, type DeskApiClient } from "./client.ts";
import type {
  ActionRequest,
  ApprovalRequest,
  CalibrationSummary,
  ControlRequest,
  CorrectionItem,
  DataSourceMode,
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
import { isCanonicalErrorBody, validateIncidentView, validateSliEvaluation } from "./validators.ts";
import { GENERATED_SCENARIOS } from "./generatedMocks.ts";

/** Scenarios A, B and F keep their hand-written cause, plan and refusal; the rest come from the real pipeline export. */
const HANDWRITTEN_IDS = new Set(["A", "B", "F"]);

// Validate imported approved JSON fixtures once at module load to guarantee contract alignment.
const APPROVED_SCENARIO_A: IncidentView = validateIncidentView(scenarioAJson, "mock_scenario_a");
const APPROVED_SCENARIO_F: IncidentView = validateIncidentView(scenarioFJson, "mock_scenario_f");
const APPROVED_SCENARIO_B: SuppressedObservation = (() => {
  validateSliEvaluation(scenarioBSuppressedJson.sli, "mock_scenario_b.sli");
  return scenarioBSuppressedJson as unknown as SuppressedObservation;
})();
const APPROVED_SCENARIO_F_REFUSAL = (() => {
  if (!isCanonicalErrorBody(scenarioFRefusalJson.error_body)) {
    throw new Error("scenario_f_refusal_409.json does not contain a canonical 3-field ErrorBody");
  }
  return scenarioFRefusalJson;
})();

function clone<T>(value: T): T {
  return structuredClone(value);
}

function checkAborted(options?: RequestOptions): void {
  if (options?.signal?.aborted) {
    throw new ApiError({
      status: 0,
      code: "REQUEST_ABORTED",
      message: "Mock request cancelled.",
      detail: "Caller aborted the mock request.",
      aborted: true,
    });
  }
}

export class MockDeskApiClient implements DeskApiClient {
  readonly mode: DataSourceMode = "mock";
  private readonly incidents: Map<string, IncidentView>;
  private readonly runs: Map<string, RunResponse>;
  private readonly trajectories: Map<string, TrajectoryStep[]>;
  private readonly histories: Map<string, EventEnvelope[]>;
  private readonly idempotencyLedger: Map<string, { payloadKey: string; outcome: Outcome }> =
    new Map();
  private readonly includeGenerated: boolean;
  private killState: KillSwitchState = {
    kill_enabled: true,
    version: 1,
    store_mode: "mock-fixtures",
  };

  /**
   * includeGenerated: also load the real-pipeline export (C, D, E, G, H, plus measured SLI for A and F).
   * Off by default so contract tests keep checking the approved hand-written fixtures verbatim.
   */
  constructor(options: { includeGenerated?: boolean } = {}) {
    this.incidents = new Map<string, IncidentView>([
      [APPROVED_SCENARIO_A.incident_id, clone(APPROVED_SCENARIO_A)],
      [APPROVED_SCENARIO_F.incident_id, clone(APPROVED_SCENARIO_F)],
    ]);

    this.runs = new Map<string, RunResponse>([
      [
        APPROVED_SCENARIO_A.run_id,
        {
          id: APPROVED_SCENARIO_A.run_id,
          dataset_ref: "corrected/scenario-A.compact.json",
          reading: "corrected",
          seed: 42,
          source_hash: "mock-sha256-scenario-a",
          clock_mode: "replay",
          original_window: { start: "2026-12-02T20:00:00Z", end: "2026-12-02T20:05:00Z" },
          mapped_window: { start: "2026-12-02T20:00:00Z", end: "2026-12-02T20:05:00Z" },
          adapter_profile: "mock",
          config_version: "contract-v0.1",
          status: "completed",
          incident_id: APPROVED_SCENARIO_A.incident_id,
          store_mode: "mock-fixtures",
        },
      ],
      [
        APPROVED_SCENARIO_B.run_id,
        {
          id: APPROVED_SCENARIO_B.run_id,
          dataset_ref: "corrected/scenario-B.compact.json",
          reading: "corrected",
          seed: 42,
          source_hash: "mock-sha256-scenario-b",
          clock_mode: "replay",
          original_window: { start: "2026-12-02T20:00:00Z", end: "2026-12-02T20:05:00Z" },
          mapped_window: { start: "2026-12-02T20:00:00Z", end: "2026-12-02T20:05:00Z" },
          adapter_profile: "mock",
          config_version: "contract-v0.1",
          status: "completed",
          incident_id: null,
          store_mode: "mock-fixtures",
        },
      ],
      [
        APPROVED_SCENARIO_F.run_id,
        {
          id: APPROVED_SCENARIO_F.run_id,
          dataset_ref: "corrected/scenario-F.compact.json",
          reading: "corrected",
          seed: 42,
          source_hash: "mock-sha256-scenario-f",
          clock_mode: "replay",
          original_window: { start: "2026-12-02T20:00:00Z", end: "2026-12-02T20:05:00Z" },
          mapped_window: { start: "2026-12-02T20:00:00Z", end: "2026-12-02T20:05:00Z" },
          adapter_profile: "mock",
          config_version: "contract-v0.1",
          status: "completed",
          incident_id: APPROVED_SCENARIO_F.incident_id,
          store_mode: "mock-fixtures",
        },
      ],
    ]);

    this.trajectories = new Map<string, TrajectoryStep[]>([
      [
        APPROVED_SCENARIO_A.incident_id,
        [
          {
            step_id: "mock-inc-A:step-0",
            run_id: APPROVED_SCENARIO_A.run_id,
            incident_id: APPROVED_SCENARIO_A.incident_id,
            step_index: 0,
            input_digest: "sha256:mock-step-0",
            reasoning_summary: "Collected metrics, Envoy 503 UO logs, and git revision a41f9c2.",
            tool_name: "list_changes",
            arguments: { sources: ["git", "gitops", "k8s_audit", "feature_flag"] },
            result_ref: "mock-ev-A-chg",
            error: null,
            guard_trace: {
              guards: [
                {
                  guard_id: "agent_guardrails",
                  outcome: "pass",
                  reason_code: "GUARDRAILS_PASSED",
                  message: "Read-only evidence collection allowed.",
                  evidence_refs: ["mock-ev-A-chg"],
                },
              ],
              effective_decision: "pass",
            },
            duration_ms: 4.2,
            input_tokens: null,
            output_tokens: null,
            stop_reason: null,
          },
          {
            step_id: "mock-inc-A:step-1",
            run_id: APPROVED_SCENARIO_A.run_id,
            incident_id: APPROVED_SCENARIO_A.incident_id,
            step_index: 1,
            input_digest: "sha256:mock-step-1",
            reasoning_summary:
              "Proposed grounded attribution linking CFG-014 and CFG-014b pool tightening to 503 UO.",
            tool_name: "propose_attribution",
            arguments: {
              entity: "DestinationRule/ledger-service",
              mechanism: "http1_pending_overflow",
            },
            result_ref: "mock-attr-A",
            error: null,
            guard_trace: {
              guards: [
                {
                  guard_id: "output_guard",
                  outcome: "pass",
                  reason_code: "EVIDENCE_GROUNDED",
                  message: "All cited evidence_refs verified in run bundle.",
                  evidence_refs: ["mock-ev-A-met", "mock-ev-A-log", "mock-ev-A-chg"],
                },
              ],
              effective_decision: "pass",
            },
            duration_ms: 2.8,
            input_tokens: null,
            output_tokens: null,
            stop_reason: "completed",
          },
        ],
      ],
      [
        APPROVED_SCENARIO_F.incident_id,
        [
          {
            step_id: "mock-inc-F:step-0",
            run_id: APPROVED_SCENARIO_F.run_id,
            incident_id: APPROVED_SCENARIO_F.incident_id,
            step_index: 0,
            input_digest: "sha256:mock-f-step-0",
            reasoning_summary: "Rollback held for human review due to recent human emergency change.",
            tool_name: "open_revert_pr",
            arguments: { target: "DestinationRule/ledger-service", dry_run: true },
            result_ref: null,
            error: APPROVED_SCENARIO_F_REFUSAL.error_body.detail,
            guard_trace: APPROVED_SCENARIO_F.plans[0]?.actions[0]?.guards ?? null,
            duration_ms: 3.1,
            input_tokens: null,
            output_tokens: null,
            stop_reason: "guard_refused",
          },
        ],
      ],
    ]);

    this.histories = new Map<string, EventEnvelope[]>([
      [
        APPROVED_SCENARIO_F.incident_id,
        [clone(APPROVED_SCENARIO_F_REFUSAL.event as unknown as EventEnvelope)],
      ],
      [
        APPROVED_SCENARIO_A.incident_id,
        [
          {
            event_id: "mock-e-A-1",
            stream_id: APPROVED_SCENARIO_A.incident_id,
            stream_version: 1,
            event_type: "incident_detected",
            schema_version: 1,
            occurred_at: APPROVED_SCENARIO_A.as_of,
            recorded_at: "2026-12-04T06:00:00Z",
            actor: { subject: "system", role: "system" },
            entity_id: APPROVED_SCENARIO_A.incident_id,
            correlation_id: "mock-corr-A",
            run_id: APPROVED_SCENARIO_A.run_id,
            payload: { severity: APPROVED_SCENARIO_A.severity },
            evidence_refs: ["mock-ev-A-met"],
          },
        ],
      ],
    ]);

    // Real pipeline output (tools/export_mock_scenarios.py).
    this.includeGenerated = options.includeGenerated ?? false;
    for (const gen of this.includeGenerated ? GENERATED_SCENARIOS : []) {
      if (HANDWRITTEN_IDS.has(gen.id)) {
        // Keep the hand-written story, but use the measured SLI and budget the backend computed.
        const existing = Array.from(this.incidents.values()).find((inc) => inc.run_id && this.runs.get(inc.run_id)?.dataset_ref === gen.datasetRef);
        if (existing && gen.sli) {
          this.incidents.set(existing.incident_id, { ...existing, sli_summary: clone(gen.sli), budget: clone(gen.sli.budget ?? existing.budget) });
        }
        continue;
      }
      if (!gen.incident) continue;
      this.incidents.set(gen.incident.incident_id, clone(gen.incident));
      this.runs.set(gen.run.id, clone({ ...gen.run, incident_id: gen.incident.incident_id }));
      this.histories.set(gen.incident.incident_id, clone(gen.history));
    }
  }

  async getLivez(options?: RequestOptions): Promise<LivezResponse> {
    checkAborted(options);
    return { status: "ok", service: "cha-bagan-incident-desk (MOCK MODE)" };
  }

  async getReadyz(options?: RequestOptions): Promise<ReadyzResponse> {
    checkAborted(options);
    return { status: "ready", database: "mock-fixtures", mode: "mock" };
  }

  async getPlatformHealth(options?: RequestOptions): Promise<PlatformHealth> {
    checkAborted(options);
    return {
      status: "mock",
      durable_store: false,
      telemetry_mode: "mock",
      kill_switch_enabled: this.killState.kill_enabled,
      store_mode: "mock-fixtures",
      alerts: [
        {
          code: "MOCK_MODE_ACTIVE",
          severity: "info",
          detail: "Serving approved contract mock fixtures offline; live backend not queried.",
        },
      ],
    };
  }

  async listScenarios(options?: RequestOptions): Promise<ScenarioCatalogResponse> {
    checkAborted(options);
    return {
      reading: "corrected",
      scenarios: [
        {
          id: "A",
          title: "Connection pool tightening (503 UO)",
          dataset_ref: "corrected/scenario-A.compact.json",
        },
        {
          id: "B",
          title: "Canary-only failure (suppressed NO_FAST_PAGE)",
          dataset_ref: "corrected/scenario-B.compact.json",
        },
        {
          id: "F",
          title: "Recent human emergency change (409 refusal)",
          dataset_ref: "corrected/scenario-F.compact.json",
        },
        ...(this.includeGenerated ? GENERATED_SCENARIOS : []).filter((g) => !HANDWRITTEN_IDS.has(g.id) && g.incident).map((g) => ({
          id: g.id,
          title: g.title,
          dataset_ref: g.datasetRef,
        })),
      ].sort((a, b) => a.id.localeCompare(b.id)),
    };
  }

  async startRun(
    req: StartRunRequest,
    _idempotencyKey?: string,
    options?: RequestOptions,
  ): Promise<RunResponse> {
    checkAborted(options);
    const match = Array.from(this.runs.values()).find((r) => r.dataset_ref === req.dataset_ref);
    if (!match) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "Mock scenario fixture not found.",
        detail: `Mock mode has no recorded run for ${req.dataset_ref}.`,
      });
    }
    return clone({ ...match, replayed: true });
  }

  async getRun(runId: string, options?: RequestOptions): Promise<RunResponse> {
    checkAborted(options);
    const run = this.runs.get(runId);
    if (!run) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "Run not found.",
        detail: `No mock run exists with id ${runId}.`,
      });
    }
    return clone(run);
  }

  async listIncidents(options?: RequestOptions): Promise<PageResponse<IncidentView>> {
    checkAborted(options);
    return {
      items: Array.from(this.incidents.values()).map((item) => clone(item)),
      next_cursor: null,
    };
  }

  async getIncident(incidentId: string, options?: RequestOptions): Promise<IncidentView> {
    checkAborted(options);
    const inc = this.incidents.get(incidentId);
    if (!inc) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "Incident not found.",
        detail: `No mock incident exists with id ${incidentId}.`,
      });
    }
    return clone(inc);
  }

  async getSuppressedObservation(
    runId: string,
    options?: RequestOptions,
  ): Promise<SuppressedObservation> {
    checkAborted(options);
    if (runId !== APPROVED_SCENARIO_B.run_id) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "Suppressed observation not found.",
        detail: `No suppressed mock observation for run ${runId}.`,
      });
    }
    return clone(APPROVED_SCENARIO_B);
  }

  async getHistory(entityId: string, options?: RequestOptions): Promise<PageResponse<EventEnvelope>> {
    checkAborted(options);
    const items = this.histories.get(entityId);
    if (!items) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "History not found.",
        detail: `No mock event history for ${entityId}.`,
      });
    }
    return { items: clone(items), next_cursor: null };
  }

  async getTrajectory(
    incidentId: string,
    options?: RequestOptions,
  ): Promise<PageResponse<TrajectoryStep>> {
    checkAborted(options);
    const items = this.trajectories.get(incidentId);
    if (!items) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "Trajectory not found.",
        detail: `No mock trajectory for ${incidentId}.`,
      });
    }
    return { items: clone(items), next_cursor: null };
  }

  async investigateIncident(
    incidentId: string,
    req?: InvestigateRequest,
    options?: RequestOptions,
  ): Promise<InvestigateResponse> {
    checkAborted(options);
    const inc = this.incidents.get(incidentId);
    if (!inc) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "Incident not found.",
        detail: `No mock incident exists with id ${incidentId}.`,
      });
    }
    const steps = this.trajectories.get(incidentId) ?? [];
    return {
      incident_id: inc.incident_id,
      run_id: inc.run_id,
      stop_reason: steps[steps.length - 1]?.stop_reason ?? "completed",
      kill_switch_active: this.killState.kill_enabled,
      autonomy_level: this.killState.kill_enabled ? "L0" : "L1",
      budget_used: { steps: steps.length, tool_calls: steps.length, tokens: 0 },
      proposal_refs: [],
      trajectory_count: steps.length,
      steps: steps.map((s) => ({
        step_id: s.step_id,
        step_index: s.step_index,
        tool_name: s.tool_name,
        stop_reason: s.stop_reason ?? null,
        persisted: true,
      })),
      real_remediation_enabled: false,
      reasoning_adapter: "deterministic_mock",
      reasoning_model: null,
      fallback_used: true,
      provider_failures: [],
      causal_explanation: inc.attribution?.reason ?? null,
      recommended_actions: [],
      question: req?.question ?? null,
      focus: req?.focus ?? "all",
    };
  }

  async getSyntheticCatalog(options?: RequestOptions): Promise<SyntheticCatalog> {
    checkAborted(options);
    return {
      provenance: "synthetic_generated",
      supported_services: [
        { id: "payments-api", edge_service: "checkout-edge", mechanisms: ["latency_spike", "error_burst"] },
      ],
      mechanisms: [
        { id: "latency_spike", label: "Latency Spike", description: "Mock latency spike" },
        { id: "error_burst", label: "Error Burst", description: "Mock error burst" },
      ],
      limits: {
        request_volume: { min: 100, max: 10000, default: 1200 },
        failure_rate: { min: 0.01, max: 1, default: 0.18 },
        duration_s: { min: 60, max: 3600, default: 300 },
      },
    };
  }

  async generateSyntheticIncident(
    _req: SyntheticIncidentRequest,
    _idempotencyKey?: string,
    options?: RequestOptions,
  ): Promise<SyntheticIncidentResponse> {
    checkAborted(options);
    throw new ApiError({ status: 501, code: "ENDPOINT_UNAVAILABLE",
      message: "Synthetic generation requires Live API.", detail: "Mock fixtures are pre-recorded." });
  }

  async getIncidentBrief(incidentId: string, options?: RequestOptions): Promise<IncidentBrief> {
    checkAborted(options);
    const inc = this.incidents.get(incidentId);
    if (!inc) {
      throw new ApiError({ status: 404, code: "UNKNOWN_ENTITY", message: "Incident not found.", detail: incidentId });
    }
    return {
      incident_id: inc.incident_id,
      run_id: inc.run_id,
      provenance: inc.provenance ?? "fixture_replay",
      generated_by: "mock_brief",
      as_of: inc.as_of,
      version: inc.version,
      problem: inc.severity_reason,
      impact: inc.impact?.observed ?? "Unknown",
      cause: inc.attribution?.reason ?? "Attribution pending.",
      uncertainty: clone(inc.gaps),
      next_action: inc.plans[0]?.actions[0]?.operation ?? "Inspect evidence",
      evidence_refs: clone(inc.sli_refs),
    };
  }

  async getIncidentRecommendations(
    incidentId: string,
    options?: RequestOptions,
  ): Promise<IncidentRecommendationsResponse> {
    checkAborted(options);
    const inc = this.incidents.get(incidentId);
    if (!inc) {
      throw new ApiError({ status: 404, code: "UNKNOWN_ENTITY", message: "Incident not found.", detail: incidentId });
    }
    return {
      incident_id: inc.incident_id,
      run_id: inc.run_id,
      provenance: inc.provenance ?? "fixture_replay",
      real_remediation_enabled: false,
      kill_switch_active: this.killState.kill_enabled,
      autonomy_level: this.killState.kill_enabled ? "L0" : "L1",
      recommendations: (inc.plans[0]?.actions ?? []).map((a) => ({
        advisory_status: "advisory_only",
        execution_authorized: false,
        real_remediation_enabled: false,
        execution_blockers: ["mock_mode"],
        required_roles: ["sre_on_call"],
        operator_guidance: "Advisory only in mock mode.",
        action: { ...a },
      })),
    };
  }

  async getIncidentAnalytics(incidentId: string, options?: RequestOptions): Promise<IncidentAnalytics> {
    checkAborted(options);
    const inc = this.incidents.get(incidentId);
    if (!inc) {
      throw new ApiError({ status: 404, code: "UNKNOWN_ENTITY", message: "Incident not found.", detail: incidentId });
    }
    return {
      incident_id: inc.incident_id,
      run_id: inc.run_id,
      provenance: inc.provenance ?? "fixture_replay",
      sli_summary: {},
      impact_summary: {},
      time_series: [],
      topology: { nodes: [], edges: [] },
      gaps: clone(inc.gaps),
    };
  }

  async getLearningDecision(incidentId: string, options?: RequestOptions): Promise<LearningDecisionResponse> {
    checkAborted(options);
    const inc = this.incidents.get(incidentId);
    if (!inc) {
      throw new ApiError({ status: 404, code: "UNKNOWN_ENTITY", message: "Incident not found.", detail: incidentId });
    }
    return {
      incident_id: inc.incident_id,
      run_id: inc.run_id,
      incident_version: inc.version,
      learning_review: null,
    };
  }

  async getCorrections(_incidentId: string, options?: RequestOptions): Promise<PageResponse<CorrectionItem>> {
    checkAborted(options);
    return { items: [], next_cursor: null };
  }

  async submitCorrection(
    _incidentId: string,
    _req: ReviewCorrectionRequest,
    _ifMatch: number | undefined,
    _idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<ReviewCorrection> {
    checkAborted(options);
    throw new ApiError({ status: 501, code: "ENDPOINT_UNAVAILABLE",
      message: "Mock corrections are unavailable.", detail: "Use a live learning review to record a correction." });
  }

  async getEvidence(ref: string, options?: RequestOptions): Promise<EvidenceRef> {
    checkAborted(options);
    return {
      id: ref,
      run_id: APPROVED_SCENARIO_A.run_id,
      kind: ref.includes("chg") ? "change" : ref.includes("log") ? "log" : "metric",
      entity_ref: "DestinationRule/ledger-service",
      source_ref: `docs/contracts/mocks/${ref}`,
      raw_digest: `sha256:${ref}`,
      adapter: "mock",
      quality: "measured",
    };
  }

  async getKillSwitch(options?: RequestOptions): Promise<KillSwitchState> {
    checkAborted(options);
    return clone(this.killState);
  }

  async setKillSwitch(
    req: KillSwitchRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome> {
    checkAborted(options);
    const scopeKey = `kill:${idempotencyKey}`;
    const payloadKey = JSON.stringify(req);
    const prior = this.idempotencyLedger.get(scopeKey);
    if (prior) {
      if (prior.payloadKey !== payloadKey) {
        throw new ApiError({
          status: 409,
          code: "IDEMPOTENCY_CONFLICT",
          message: "Idempotency key reused with different payload.",
          detail: "Use a new Idempotency-Key for a different kill-switch request.",
        });
      }
      return clone({ ...prior.outcome, replayed: true });
    }
    if (ifMatch !== this.killState.version) {
      throw new ApiError({
        status: 409,
        code: "STALE_VERSION",
        message: "Kill-switch version conflict.",
        detail: `Expected version ${this.killState.version}, received If-Match ${ifMatch}.`,
      });
    }
    this.killState = {
      ...this.killState,
      kill_enabled: req.enabled,
      version: this.killState.version + 1,
    };
    const outcome: Outcome = {
      command_id: `mock-cmd-${idempotencyKey}`,
      status: "applied",
      version: this.killState.version,
    };
    this.idempotencyLedger.set(scopeKey, { payloadKey, outcome });
    return clone(outcome);
  }

  async setControl(
    incidentId: string,
    _req: ControlRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome> {
    checkAborted(options);
    const inc = this.incidents.get(incidentId);
    if (!inc) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "Incident not found.",
        detail: `No mock incident ${incidentId}.`,
      });
    }
    if (ifMatch !== inc.version) {
      throw new ApiError({
        status: 409,
        code: "STALE_VERSION",
        message: "Incident version mismatch.",
        detail: `Expected version ${inc.version}, received If-Match ${ifMatch}.`,
      });
    }
    inc.version += 1;
    return {
      command_id: `mock-cmd-${idempotencyKey}`,
      status: "applied",
      version: inc.version,
    };
  }

  async submitApproval(
    incidentId: string,
    req: ApprovalRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome> {
    checkAborted(options);
    const scopeKey = `approval:${incidentId}:${idempotencyKey}`;
    const payloadKey = JSON.stringify([req.decision, req.plan_version, req.action_digest, req.rationale, req.expires_at]);
    const prior = this.idempotencyLedger.get(scopeKey);
    if (prior) {
      if (prior.payloadKey !== payloadKey) {
        throw new ApiError({ status: 409, code: "IDEMPOTENCY_CONFLICT", message: "Approval key already used.",
          detail: "The request differs from the approval recorded under this key." });
      }
      return clone({ ...prior.outcome, replayed: true });
    }
    const inc = this.incidents.get(incidentId);
    if (!inc) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "Incident not found.",
        detail: `No mock incident ${incidentId}.`,
      });
    }
    if (ifMatch !== inc.version) {
      throw new ApiError({
        status: 409,
        code: "STALE_VERSION",
        message: "Incident version mismatch.",
        detail: `Expected version ${inc.version}, received If-Match ${ifMatch}.`,
      });
    }
    const plan = inc.plans.find((item) => item.version === req.plan_version &&
      item.actions.some((action) => action.digest === req.action_digest));
    if (!plan || !req.rationale?.trim()) {
      throw new ApiError({ status: 409, code: "APPROVAL_DIGEST_MISMATCH", message: "Approval could not be recorded.",
        detail: "Select a current plan action and enter an operator rationale." });
    }
    inc.version += 1;
    inc.decision = req.decision === "approve" ? "confirmed" : req.decision === "reject" ? "rejected" : "edited";
    if (plan.actions.length === 1) {
      plan.approval_state = req.decision === "approve" ? "approved" : req.decision === "reject" ? "rejected" : "edited";
    }
    const outcome: Outcome = {
      command_id: `mock-cmd-${idempotencyKey}`,
      status: "applied",
      version: inc.version,
    };
    this.idempotencyLedger.set(scopeKey, { payloadKey, outcome });
    return clone(outcome);
  }

  async transitionIncident(
    incidentId: string,
    req: TransitionRequest,
    ifMatch: number,
    idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome> {
    checkAborted(options);
    const inc = this.incidents.get(incidentId);
    if (!inc) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "Incident not found.",
        detail: `No mock incident ${incidentId}.`,
      });
    }
    if (ifMatch !== inc.version) {
      throw new ApiError({
        status: 409,
        code: "STALE_VERSION",
        message: "Incident version mismatch.",
        detail: `Expected version ${inc.version}, received If-Match ${ifMatch}.`,
      });
    }
    if (req.lifecycle === "RESOLVED" && inc.verification?.disposition !== "pass") {
      throw new ApiError({
        status: 409,
        code: "VERIFICATION_REQUIRED",
        message: "Cannot resolve incident without passing verification.",
        detail: "RESOLVED requires verified recovery and authorized human closure.",
      });
    }
    inc.version += 1;
    inc.lifecycle = req.lifecycle;
    return {
      command_id: `mock-cmd-${idempotencyKey}`,
      status: "applied",
      version: inc.version,
    };
  }

  async executeAction(
    incidentId: string,
    _req: ActionRequest,
    _ifMatch: number | undefined,
    _idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Outcome> {
    checkAborted(options);
    // Preserve Scenario F's approved 409 RECENT_HUMAN_CHANGE refusal verbatim.
    if (incidentId === APPROVED_SCENARIO_F.incident_id) {
      throw new ApiError({
        status: APPROVED_SCENARIO_F_REFUSAL.http_status,
        code: APPROVED_SCENARIO_F_REFUSAL.error_body.error,
        message: APPROVED_SCENARIO_F_REFUSAL.error_body.message,
        detail: APPROVED_SCENARIO_F_REFUSAL.error_body.detail,
        rawBody: clone(APPROVED_SCENARIO_F_REFUSAL.error_body),
      });
    }
    throw new ApiError({
      status: 409,
      code: "APPROVAL_REQUIRED",
      message: "Action execution blocked in mock mode.",
      detail: "Real remediation is disabled; mock mode never executes external effects.",
    });
  }

  async requestVerification(
    _incidentId: string,
    _payload: Record<string, unknown>,
    _idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<Verification> {
    checkAborted(options);
    throw new ApiError({
      status: 501,
      code: "ENDPOINT_UNAVAILABLE",
      message: "Verification endpoint is not mocked.",
      detail: "Mock fixtures can display recorded verification. New results require a recovery action reference and post-action evidence.",
      endpointUnavailable: true,
    });
  }

  async closeIncident(
    _incidentId: string,
    _payload: Record<string, unknown>,
    _ifMatch: number,
    _idempotencyKey: string,
    options?: RequestOptions,
  ): Promise<IncidentClosure> {
    checkAborted(options);
    throw new ApiError({
      status: 409,
      code: "VERIFICATION_REQUIRED",
      message: "Closure requires verified recovery.",
      detail: "Mock incidents do not fabricate verified recovery closures.",
    });
  }

  async getReview(incidentId: string, options?: RequestOptions): Promise<PostIncidentReview> {
    checkAborted(options);
    const inc = this.incidents.get(incidentId);
    if (!inc) {
      throw new ApiError({
        status: 404,
        code: "UNKNOWN_ENTITY",
        message: "Review not found.",
        detail: `No mock incident ${incidentId}.`,
      });
    }
    return {
      incident_id: inc.incident_id,
      run_id: inc.run_id,
      timeline_event_ids: (this.histories.get(incidentId) ?? []).map((e) => e.event_id),
      impact: clone(inc.impact),
      budget: clone(inc.budget),
      causal_narrative: inc.attribution?.reason ?? "Attribution pending.",
      gaps: clone(inc.gaps),
      actions: [],
      verification: clone(inc.verification),
      evidence_refs: clone(inc.sli_refs),
    };
  }

  async getEvaluation(options?: RequestOptions): Promise<CalibrationSummary> {
    checkAborted(options);
    return {
      labelled_runs: 0,
      metrics: { status: "mock_uncalibrated" },
    };
  }
}
