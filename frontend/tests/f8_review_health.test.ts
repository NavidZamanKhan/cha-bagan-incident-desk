import test from "node:test";
import assert from "node:assert/strict";

import {
  API_ENDPOINT_CATALOG,
  ApiError,
  HttpDeskApiClient,
  MockDeskApiClient,
  type CalibrationSummary,
  type DeskApiClient,
  type EventEnvelope,
  type KillSwitchState,
  type LivezResponse,
  type PageResponse,
  type PlatformHealth,
  type PostIncidentReview,
  type ReadyzResponse,
  type RequestOptions,
} from "../src/api/index.ts";
import {
  AuditTimelineController,
  PlatformHealthController,
  ReviewLearningController,
  createInitialAuditTimelineState,
  createInitialReviewLearningState,
  describeAuditEvent,
  filterAuditEvents,
  formatPirAsMarkdown,
  getApiCapabilityRows,
  getAuditFilterOptions,
  redactAuditPayload,
} from "../src/state/reviewHealthStore.ts";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (err: unknown) => void;
}

function createDeferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (err: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeEvent(overrides: Partial<EventEnvelope> = {}): EventEnvelope {
  return {
    event_id: "ev-1",
    stream_id: "inc-1",
    stream_version: 1,
    event_type: "incident_detected",
    schema_version: 1,
    occurred_at: "2026-12-04T10:00:00Z",
    recorded_at: "2026-12-04T10:00:01Z",
    actor: { subject: "system", role: "system" },
    entity_id: "inc-1",
    correlation_id: "corr-1",
    causation_id: null,
    run_id: "run-1",
    payload: {},
    evidence_refs: [],
    ...overrides,
  };
}

test("1) AuditTimelineController loads, sorts, filters by event type/actor, and handles error states", async () => {
  const mock = new MockDeskApiClient();
  const controller = new AuditTimelineController(mock, "mock", "mock-inc-F");

  try {
    assert.deepEqual(controller.getState(), createInitialAuditTimelineState());

    const eventsF = await controller.loadHistory();
    assert.ok(eventsF !== null);
    assert.equal(eventsF.length, 1);
    assert.equal(eventsF[0]?.event_type, "action_refused");
    assert.equal(controller.getState().loading, false);
    assert.equal(controller.getState().error, null);

    // Multi-event client with unsorted stream_version -> sorted ascending + filterable
    const unsortedEvents: EventEnvelope[] = [
      makeEvent({
        event_id: "ev-3",
        stream_version: 3,
        event_type: "incident_closed",
        actor: { subject: "alice", role: "sre_lead" },
        occurred_at: "2026-12-04T10:15:00Z",
        payload: { rationale: "Recovery verified over hold window." },
      }),
      makeEvent({
        event_id: "ev-1",
        stream_version: 1,
        event_type: "incident_detected",
        actor: { subject: "system", role: "system" },
        occurred_at: "2026-12-04T10:00:00Z",
        payload: { severity: "SEV-1" },
      }),
      makeEvent({
        event_id: "ev-2",
        stream_version: 2,
        event_type: "approval_recorded",
        actor: { subject: "bob", role: "sre_on_call" },
        occurred_at: "2026-12-04T10:05:00Z",
        payload: { decision: "approve", plan_version: 1 },
      }),
    ];

    const customClient = {
      mode: "live" as const,
      getHistory: async (): Promise<PageResponse<EventEnvelope>> => ({
        items: unsortedEvents,
        next_cursor: null,
      }),
    } as unknown as DeskApiClient;

    controller.setContext(customClient, "live", "inc-sorted");
    const sorted = await controller.loadHistory();
    assert.deepEqual(
      sorted?.map((e) => e.stream_version),
      [1, 2, 3],
    );

    const options = getAuditFilterOptions(controller.getState().events);
    assert.deepEqual(options.eventTypes, [
      "approval_recorded",
      "incident_closed",
      "incident_detected",
    ]);
    assert.deepEqual(options.actors, ["alice", "bob", "system"]);

    controller.setFilters({ eventType: "approval_recorded" });
    assert.equal(controller.getFilteredEvents().length, 1);
    assert.equal(controller.getFilteredEvents()[0]?.event_id, "ev-2");

    controller.setFilters({ eventType: "ALL", actor: "alice" });
    assert.equal(controller.getFilteredEvents().length, 1);
    assert.equal(controller.getFilteredEvents()[0]?.event_id, "ev-3");

    const byRole = filterAuditEvents(controller.getState().events, {
      eventType: "ALL",
      actor: "sre_on_call",
    });
    assert.equal(byRole.length, 1);
    assert.equal(byRole[0]?.actor.subject, "bob");

    controller.resetFilters();
    assert.equal(controller.getFilteredEvents().length, 3);

    // Error state on 404 from unknown entity
    controller.setContext(mock, "mock", "does-not-exist");
    const missing = await controller.loadHistory();
    assert.equal(missing, null);
    assert.equal(controller.getState().loading, false);
    assert.equal(controller.getState().error?.error, "UNKNOWN_ENTITY");
  } finally {
    controller.dispose();
  }
});

test("2) AuditTimelineController discards stale responses across entity/mode switch (race-safe)", async () => {
  const slowHistory = createDeferred<PageResponse<EventEnvelope>>();
  let aborted = false;

  const slowClient = {
    mode: "mock" as const,
    getHistory: (_id: string, options?: RequestOptions) => {
      options?.signal?.addEventListener("abort", () => {
        aborted = true;
      });
      return slowHistory.promise;
    },
  } as unknown as DeskApiClient;

  const fastClient = {
    mode: "live" as const,
    getHistory: async (id: string): Promise<PageResponse<EventEnvelope>> => ({
      items: [makeEvent({ event_id: `${id}:fresh`, entity_id: id, stream_version: 1 })],
      next_cursor: null,
    }),
  } as unknown as DeskApiClient;

  const controller = new AuditTimelineController(slowClient, "mock", "inc-old");
  try {
    const stalePromise = controller.loadHistory();
    assert.equal(controller.getState().loading, true);

    controller.setContext(fastClient, "live", "inc-new");
    assert.equal(aborted, true);
    assert.deepEqual(controller.getState().events, []);

    const fresh = await controller.loadHistory();
    assert.equal(fresh?.length, 1);
    assert.equal(controller.getState().events[0]?.event_id, "inc-new:fresh");

    // Resolve stale response AFTER new data landed -> MUST be ignored
    slowHistory.resolve({
      items: [makeEvent({ event_id: "inc-old:stale", entity_id: "inc-old", stream_version: 9 })],
      next_cursor: null,
    });
    const staleOut = await stalePromise;
    assert.equal(staleOut, null);
    assert.equal(controller.getState().events.length, 1);
    assert.equal(controller.getState().events[0]?.event_id, "inc-new:fresh");
  } finally {
    controller.dispose();
  }
});

test("3) describeAuditEvent maps approval, refusal, verification, closure, failure, and unknown events to plain English", () => {
  const approval = describeAuditEvent(
    makeEvent({
      event_type: "approval_recorded",
      actor: { subject: "nadia", role: "sre_lead" },
      payload: { decision: "approve", plan_version: 2, rationale: "Checked blast radius." },
    }),
  );
  assert.equal(approval.tone, "success");
  assert.equal(approval.toneLabel, "Succeeded");
  assert.equal(approval.actorLabel, "nadia (SRE Lead)");
  assert.match(approval.title, /Approval/i);
  assert.match(approval.summary, /plan v2/i);
  assert.match(approval.summary, /Checked blast radius/);

  const rejectedApproval = describeAuditEvent(
    makeEvent({
      event_type: "approval_recorded",
      actor: { subject: "nadia", role: "sre_lead" },
      payload: { decision: "reject", rationale: "Wait for canary." },
    }),
  );
  assert.equal(rejectedApproval.tone, "blocked");
  assert.equal(rejectedApproval.toneLabel, "Blocked");

  const refusal = describeAuditEvent(
    makeEvent({
      event_type: "action_refused",
      actor: { subject: "agent-local", role: "agent" },
      payload: {
        guard: "human_recency",
        prior_state: "AWAITING_APPROVAL",
        effect_count: 0,
      },
    }),
  );
  assert.equal(refusal.tone, "blocked");
  assert.equal(refusal.toneLabel, "Blocked");
  assert.equal(refusal.actorLabel, "agent-local (Agent)");
  assert.match(refusal.summary, /human recency/i);
  assert.match(refusal.summary, /AWAITING_APPROVAL/);
  assert.match(refusal.summary, /No external effect/i);

  const verifPass = describeAuditEvent(
    makeEvent({
      event_type: "verification_recorded",
      payload: { disposition: "pass" },
    }),
  );
  assert.equal(verifPass.tone, "success");
  assert.equal(verifPass.toneLabel, "Succeeded");

  const verifFail = describeAuditEvent(
    makeEvent({
      event_type: "verification_recorded",
      payload: { disposition: "fail", remaining_gap: "503 rate still elevated" },
    }),
  );
  assert.equal(verifFail.tone, "failure");
  assert.equal(verifFail.toneLabel, "Failed");
  assert.match(verifFail.summary, /503 rate still elevated/);

  const verifHold = describeAuditEvent(
    makeEvent({
      event_type: "verification_recorded",
      payload: { disposition: "hold" },
    }),
  );
  assert.equal(verifHold.tone, "waiting");
  assert.equal(verifHold.toneLabel, "Waiting");

  const closed = describeAuditEvent(
    makeEvent({
      event_type: "incident_closed",
      actor: { subject: "sara", role: "service_owner" },
      payload: { rationale: "All SLO tiers green." },
    }),
  );
  assert.equal(closed.tone, "success");
  assert.equal(closed.title, "Incident Closed");
  assert.equal(closed.actorLabel, "sara (Service Owner)");

  const unknown = describeAuditEvent(
    makeEvent({
      event_type: "custom_mesh_probe_note",
      actor: { subject: "system", role: "system" },
      payload: { raw_code: 99, nested: { a: 1 } },
    }),
  );
  assert.equal(unknown.tone, "unknown");
  assert.equal(unknown.toneLabel, "Unknown");
  assert.equal(unknown.title, "Custom Mesh Probe Note");
  assert.ok(!unknown.summary.includes("{"));

  const redacted = redactAuditPayload({
    guard: "human_recency",
    api_key: "secret-123",
    nested: { authorization: "Bearer abc", safe: true },
  });
  assert.deepEqual(redacted, {
    guard: "human_recency",
    api_key: "[REDACTED]",
    nested: { authorization: "[REDACTED]", safe: true },
  });
});

test("4) ReviewLearningController loads mock PIR + calibration AND handles live 501 honestly without inventing data", async () => {
  // 4a) Mock mode load
  const mock = new MockDeskApiClient();
  const mockCtrl = new ReviewLearningController(mock, "mock", "mock-inc-A");
  try {
    assert.deepEqual(mockCtrl.getState(), createInitialReviewLearningState());
    await mockCtrl.loadAll();

    const s = mockCtrl.getState();
    assert.equal(s.loadingReview, false);
    assert.equal(s.loadingEvaluation, false);
    assert.equal(s.reviewError, null);
    assert.equal(s.reviewUnavailableReason, null);
    assert.equal(s.evaluationError, null);
    assert.equal(s.evaluationUnavailableReason, null);
    assert.equal(s.review?.incident_id, "mock-inc-A");
    assert.ok((s.review?.evidence_refs.length ?? 0) > 0);
    assert.equal(s.evaluation?.labelled_runs, 0);
    assert.equal(s.evaluation?.metrics.status, "mock_uncalibrated");
  } finally {
    mockCtrl.dispose();
  }

  // 4b) Live mode: /review and /evaluation return HTTP 501 NOT_IMPLEMENTED, while /history works!
  const liveHttpClient = new HttpDeskApiClient({
    baseUrl: "http://127.0.0.1:8000",
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/review")) {
        return jsonResponse(
          {
            error: "NOT_IMPLEMENTED",
            message: "PIR endpoint not yet implemented.",
            detail: "Pending backend PIR route wiring.",
          },
          501,
        );
      }
      if (url.endsWith("/evaluation")) {
        return jsonResponse(
          {
            error: "NOT_IMPLEMENTED",
            message: "Evaluation endpoint not yet implemented.",
            detail: "Pending backend calibration summary route.",
          },
          501,
        );
      }
      if (url.includes("/api/v1/history/")) {
        return jsonResponse({
          items: [
            makeEvent({
              event_id: "live-ev-1",
              entity_id: "inc-live-1",
              event_type: "incident_detected",
              payload: { severity: "SEV-1" },
            }),
          ],
          next_cursor: null,
        });
      }
      return jsonResponse({ error: "UNKNOWN_ENTITY", message: "missing", detail: "missing" }, 404);
    },
  });

  const liveReviewCtrl = new ReviewLearningController(liveHttpClient, "live", "inc-live-1");
  const liveAuditCtrl = new AuditTimelineController(liveHttpClient, "live", "inc-live-1");
  try {
    await Promise.all([liveReviewCtrl.loadAll(), liveAuditCtrl.loadHistory()]);

    const rState = liveReviewCtrl.getState();
    assert.equal(rState.review, null);
    assert.equal(rState.evaluation, null);
    assert.equal(rState.reviewError?.error, "NOT_IMPLEMENTED");
    assert.equal(rState.evaluationError?.error, "NOT_IMPLEMENTED");
    assert.ok(rState.reviewUnavailableReason?.includes("501"));
    assert.ok(rState.reviewUnavailableReason?.includes("No synthetic metrics or narratives"));
    assert.ok(rState.evaluationUnavailableReason?.includes("501"));

    // Confirm audit trail remained fully functional in live mode!
    const aState = liveAuditCtrl.getState();
    assert.equal(aState.error, null);
    assert.equal(aState.events.length, 1);
    assert.equal(aState.events[0]?.event_id, "live-ev-1");
  } finally {
    liveReviewCtrl.dispose();
    liveAuditCtrl.dispose();
  }

  // 4c) Race-safety on ReviewLearningController across mode switch
  const slowReview = createDeferred<PostIncidentReview>();
  const slowEval = createDeferred<CalibrationSummary>();
  const slowClient = {
    mode: "live" as const,
    getReview: () => slowReview.promise,
    getEvaluation: () => slowEval.promise,
  } as unknown as DeskApiClient;

  const raceCtrl = new ReviewLearningController(slowClient, "live", "inc-slow");
  try {
    const staleAll = raceCtrl.loadAll();
    raceCtrl.setContext(mock, "mock", "mock-inc-A");
    await raceCtrl.loadAll();

    slowReview.resolve({
      incident_id: "inc-slow",
      run_id: "run-slow",
      timeline_event_ids: [],
      impact: null,
      budget: null,
      causal_narrative: "STALE NARRATIVE",
      gaps: [],
      actions: [],
      verification: null,
      evidence_refs: [],
    });
    slowEval.resolve({ labelled_runs: 99, metrics: { brier_score: 0.01 } });
    await staleAll;

    assert.equal(raceCtrl.getState().review?.incident_id, "mock-inc-A");
    assert.equal(raceCtrl.getState().evaluation?.labelled_runs, 0);
  } finally {
    raceCtrl.dispose();
  }
});

test("5) formatPirAsMarkdown produces strictly evidence-grounded Markdown without fabricated claims", () => {
  const review: PostIncidentReview = {
    incident_id: "inc-A-42",
    run_id: "run-A-42",
    timeline_event_ids: ["ev-10", "ev-11"],
    impact: {
      observed: "Checkout 503 UO elevated for 4 minutes",
      potential: "Full checkout failure if pool stays exhausted",
      users_failed_requests: 412,
      merchant_count: 6,
      attempts: 1236,
      amplification: 3.0,
    },
    budget: {
      horizon_s: 2592000,
      allowance: 1000,
      spent: 412,
      remaining: 588,
      basis: "measured",
    },
    causal_narrative:
      "DestinationRule/ledger-service maxPendingRequests tightened from 1024 to 16 in git rev a41f9c2.",
    gaps: ["trace_sampling_partial"],
    actions: [
      {
        command_id: "cmd-7",
        status: "applied",
        effect_key: "revert-pr",
        target: "DestinationRule/ledger-service",
        applied_at: "2026-12-04T10:08:00Z",
      },
    ],
    verification: {
      id: "ver-7",
      action_ref: "cmd-7",
      cause_removed: true,
      symptom_resolved: true,
      hold_start: "2026-12-04T10:08:00Z",
      hold_end: "2026-12-04T10:13:00Z",
      coverage: 0.99,
      sli_refs: ["sli-post-1"],
      remaining_gap: null,
      disposition: "pass",
    },
    evidence_refs: ["ev-met-1", "ev-chg-1"],
  };

  const events: EventEnvelope[] = [
    makeEvent({
      event_id: "ev-10",
      stream_version: 1,
      event_type: "incident_detected",
      occurred_at: "2026-12-04T10:00:00Z",
      payload: { severity: "SEV-1" },
    }),
  ];

  const md = formatPirAsMarkdown(review, { events });
  assert.match(md, /^# Post-Incident Review: inc-A-42/);
  assert.match(md, /## Executive Summary/);
  assert.match(md, /Checkout 503 UO elevated for 4 minutes/);
  assert.match(md, /Failed User Requests:\*\* 412/);
  assert.match(md, /## Verified Timeline/);
  assert.match(md, /2026-12-04T10:00:00Z/);
  // ev-11 was not in loaded events -> MUST NOT invent a timestamp for it
  assert.match(md, /Event `ev-11` \(detailed envelope not loaded\)/);
  assert.match(md, /## Root Cause & Evidence References/);
  assert.match(md, /`ev-met-1`/);
  assert.match(md, /`ev-chg-1`/);
  assert.match(md, /## Recovery Actions & Verification Outcome/);
  assert.match(md, /`cmd-7`/);
  assert.match(md, /Disposition:\*\* pass/);
  assert.match(md, /## Action Items & Follow-Ups/);
  assert.match(md, /`trace_sampling_partial`/);

  // Sparse / unverified review -> never invents verification pass or impact
  const sparseReview: PostIncidentReview = {
    incident_id: "inc-sparse",
    run_id: "run-sparse",
    timeline_event_ids: [],
    impact: null,
    budget: null,
    causal_narrative: "",
    gaps: [],
    actions: [],
    verification: null,
    evidence_refs: [],
  };
  const sparseMd = formatPirAsMarkdown(sparseReview);
  assert.match(sparseMd, /No impact summary recorded/);
  assert.match(sparseMd, /No timeline events recorded/);
  assert.match(sparseMd, /No causal narrative recorded yet/);
  assert.match(sparseMd, /No external recovery actions applied/);
  assert.match(sparseMd, /Verification not yet recorded/);
});

test("6) PlatformHealthController handles 4-probe partial failures via Promise.allSettled, race guards, and API_ENDPOINT_CATALOG", async () => {
  const partialClient = {
    mode: "live" as const,
    getLivez: async (): Promise<LivezResponse> => ({ status: "ok", service: "incident-desk" }),
    getReadyz: async (): Promise<ReadyzResponse> => {
      throw new ApiError({
        status: 503,
        code: "STORE_UNAVAILABLE",
        message: "Database connection unavailable.",
        detail: "PostgreSQL pool timed out.",
      });
    },
    getPlatformHealth: async (): Promise<PlatformHealth> => ({
      status: "ok",
      durable_store: false,
      telemetry_mode: "replay",
      kill_switch_enabled: true,
      store_mode: "in-memory",
      alerts: [{ code: "NON_DURABLE_STORE", severity: "warning", detail: "Running in-memory." }],
    }),
    getKillSwitch: async (): Promise<KillSwitchState> => ({
      kill_enabled: true,
      version: 4,
      store_mode: "in-memory",
    }),
  } as unknown as DeskApiClient;

  const controller = new PlatformHealthController(partialClient, "live");
  try {
    const state = await controller.refreshProbes();
    assert.ok(state !== null);
    assert.equal(state.loading, false);
    assert.ok(state.lastCheckedAt !== null);

    // 3 probes succeeded cleanly despite /readyz failing
    assert.equal(state.livez?.status, "ok");
    assert.equal(state.probes.livez.status, "healthy");
    assert.equal(state.probes.livez.statusText, "Healthy");

    assert.equal(state.readyz, null);
    assert.equal(state.probes.readyz.status, "blocked");
    assert.equal(state.probes.readyz.statusText, "Unreachable");
    assert.equal(state.probes.readyz.error?.error, "STORE_UNAVAILABLE");

    assert.equal(state.health?.store_mode, "in-memory");
    assert.equal(state.probes.health.status, "degraded");

    assert.equal(state.killSwitch?.kill_enabled, true);
    assert.equal(state.probes.killSwitch.status, "blocked");
    assert.match(state.probes.killSwitch.statusText, /Active/i);

    assert.equal(state.error?.error, "STORE_UNAVAILABLE");

    // Verify API_ENDPOINT_CATALOG exposure
    const rows = controller.getCapabilityRows();
    assert.equal(rows.length, Object.keys(API_ENDPOINT_CATALOG).length);
    const livezRow = rows.find((r) => r.key === "livez");
    const reviewRow = rows.find((r) => r.key === "review");
    const evalRow = rows.find((r) => r.key === "evaluation");
    assert.equal(livezRow?.status, "implemented");
    assert.equal(livezRow?.statusLabel, "Live");
    assert.equal(reviewRow?.status, "pending_backend");
    assert.equal(reviewRow?.statusLabel, "Pending Backend");
    assert.equal(evalRow?.status, "pending_backend");
    assert.equal(getApiCapabilityRows().length, rows.length);

    // Race safety: slow probe refresh discarded after setContext to MockDeskApiClient
    const slowLivez = createDeferred<LivezResponse>();
    const slowClient = {
      mode: "live" as const,
      getLivez: () => slowLivez.promise,
      getReadyz: async () => ({ status: "ready" }),
      getPlatformHealth: async () => ({
        status: "ok",
        durable_store: true,
        telemetry_mode: "live",
        kill_switch_enabled: false,
        alerts: [],
      }),
      getKillSwitch: async () => ({ kill_enabled: false, version: 9 }),
    } as unknown as DeskApiClient;

    controller.setContext(slowClient, "live");
    const staleRefresh = controller.refreshProbes();

    const mock = new MockDeskApiClient();
    controller.setContext(mock, "mock");
    const mockState = await controller.refreshProbes();
    assert.equal(mockState?.health?.telemetry_mode, "mock");

    slowLivez.resolve({ status: "ok", service: "stale-live-service" });
    const staleResult = await staleRefresh;
    assert.equal(staleResult, null);
    assert.equal(controller.getState().health?.telemetry_mode, "mock");
    assert.equal(controller.getState().livez?.service, "cha-bagan-incident-desk (MOCK MODE)");
  } finally {
    controller.dispose();
  }
});
