import test from "node:test";
import assert from "node:assert/strict";

import scenarioAJson from "../../docs/contracts/mocks/scenario_a_incident.json" with { type: "json" };
import scenarioFJson from "../../docs/contracts/mocks/scenario_f_incident.json" with { type: "json" };

import {
  ApiError,
  HttpDeskApiClient,
  MockDeskApiClient,
  ResponseValidationError,
  type DeskApiClient,
  type IncidentView,
  type RequestOptions,
  type RunResponse,
  type StartRunRequest,
} from "../src/api/index.ts";
import {
  DEFAULT_INCIDENT_FILTERS,
  IncidentDeskController,
  ScenarioLauncherController,
  classifyRunOutcome,
  createInitialDeskState,
  createInitialScenarioState,
  filterIncidents,
  normalizeApiError,
  sortIncidents,
} from "../src/state/deskStore.ts";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeRun(overrides: Partial<RunResponse> = {}): RunResponse {
  return {
    id: "run-test-1",
    dataset_ref: "corrected/scenario-A.compact.json",
    reading: "corrected",
    seed: 42,
    source_hash: "sha256:test",
    clock_mode: "replay",
    original_window: { start: "2026-12-02T20:00:00Z", end: "2026-12-02T20:05:00Z" },
    mapped_window: { start: "2026-12-02T20:00:00Z", end: "2026-12-02T20:05:00Z" },
    adapter_profile: "live",
    config_version: "contract-v0.1",
    status: "completed",
    incident_id: null,
    ...overrides,
  };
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

test("a) Scenario catalog load + Scenario A (incident_created) and Scenario B (suppressed + NO_FAST_PAGE) via MockDeskApiClient", async () => {
  const mock = new MockDeskApiClient();
  const controller = new ScenarioLauncherController(mock, "mock", { pollIntervalMs: 10 });

  try {
    assert.deepEqual(controller.getState(), createInitialScenarioState());
    assert.equal(controller.getState().activeRunOutcome, "idle");

    await controller.loadCatalog();
    const afterCatalog = controller.getState();
    assert.equal(afterCatalog.loadingCatalog, false);
    assert.equal(afterCatalog.catalogError, null);
    assert.ok(afterCatalog.catalog !== null);
    assert.equal(afterCatalog.catalog.reading, "corrected");
    assert.equal(afterCatalog.catalog.scenarios.length, 3);

    // Launch Scenario A -> incident_created
    const runA = await controller.launchScenario({
      dataset_ref: "corrected/scenario-A.compact.json",
      reading: "corrected",
      seed: 42,
    });
    assert.ok(runA !== null);
    assert.equal(runA.incident_id, "mock-inc-A");
    const stateA = controller.getState();
    assert.equal(stateA.launching, false);
    assert.equal(stateA.launchError, null);
    assert.equal(stateA.activeRun?.id, runA.id);
    assert.equal(stateA.activeRunOutcome, "incident_created");
    assert.equal(stateA.suppressedObservation, null);
    assert.equal(stateA.pollingRun, false);
    assert.ok(stateA.lastLaunchIdempotencyKey?.startsWith("run-"));

    // Launch Scenario B -> suppressed + NO_FAST_PAGE observation
    const runB = await controller.launchScenario({
      dataset_ref: "corrected/scenario-B.compact.json",
      reading: "corrected",
      seed: 42,
    });
    assert.ok(runB !== null);
    assert.equal(runB.incident_id, null);
    assert.equal(runB.status, "completed");

    const stateB = controller.getState();
    assert.equal(stateB.activeRunOutcome, "suppressed");
    assert.equal(stateB.pollingRun, false);
    assert.ok(stateB.suppressedObservation !== null);
    assert.equal(stateB.suppressedObservation.incident_id, null);
    assert.equal(stateB.suppressedObservation.decision, "NO_FAST_PAGE");
    assert.equal(stateB.suppressedObservation.sli.bad, 18);
  } finally {
    controller.dispose();
  }
});

test("b) classifyRunOutcome distinguishes processing, suppressed, failed, incident_created, and idle + run polling transitions cleanly", async () => {
  assert.equal(classifyRunOutcome(null), "idle");

  // Processing runs MUST NEVER be classified as suppressed
  assert.equal(classifyRunOutcome(makeRun({ status: "queued", incident_id: null })), "processing");
  assert.equal(classifyRunOutcome(makeRun({ status: "running", incident_id: null })), "processing");
  assert.equal(classifyRunOutcome(makeRun({ status: "queued", incident_id: undefined })), "processing");
  assert.equal(classifyRunOutcome(makeRun({ status: "running", incident_id: "" })), "processing");

  // Completed / degraded runs without incident_id -> suppressed
  assert.equal(classifyRunOutcome(makeRun({ status: "completed", incident_id: null })), "suppressed");
  assert.equal(classifyRunOutcome(makeRun({ status: "degraded", incident_id: null })), "suppressed");
  assert.equal(classifyRunOutcome(makeRun({ status: "completed", incident_id: undefined })), "suppressed");

  // Failed runs -> failed (never suppressed)
  assert.equal(classifyRunOutcome(makeRun({ status: "failed", incident_id: null })), "failed");

  // Non-empty incident_id -> incident_created
  assert.equal(
    classifyRunOutcome(makeRun({ status: "completed", incident_id: "inc-42" })),
    "incident_created",
  );
  assert.equal(
    classifyRunOutcome(makeRun({ status: "degraded", incident_id: "inc-42" })),
    "incident_created",
  );

  // Verify ScenarioLauncherController polls queued -> running -> completed (suppressed) and stops polling
  const baseMock = new MockDeskApiClient();
  let getRunCalls = 0;
  const pollingClient: DeskApiClient = Object.assign(
    Object.create(Object.getPrototypeOf(baseMock)) as MockDeskApiClient,
    baseMock,
    {
      mode: "live" as const,
      async startRun(_req: StartRunRequest): Promise<RunResponse> {
        return makeRun({ id: "run-poll-1", status: "queued", incident_id: null });
      },
      async getRun(runId: string): Promise<RunResponse> {
        getRunCalls += 1;
        if (getRunCalls === 1) {
          return makeRun({ id: runId, status: "running", incident_id: null });
        }
        return makeRun({ id: runId, status: "completed", incident_id: null });
      },
      getSuppressedObservation: undefined,
    },
  );

  const controller = new ScenarioLauncherController(pollingClient, "live", { pollIntervalMs: 15 });
  try {
    const initial = await controller.launchScenario({
      dataset_ref: "corrected/scenario-B.compact.json",
      reading: "corrected",
      seed: 7,
    });
    assert.ok(initial !== null);
    assert.equal(controller.getState().activeRunOutcome, "processing");
    assert.equal(controller.getState().pollingRun, true);

    await new Promise((r) => setTimeout(r, 90));
    assert.ok(getRunCalls >= 2);
    assert.equal(controller.getState().activeRunOutcome, "suppressed");
    assert.equal(controller.getState().pollingRun, false);
    assert.equal(controller.getState().suppressedObservation, null);
    assert.equal(controller.getState().runError, null);
  } finally {
    controller.dispose();
  }
});

test("c) Duplicate submission prevention while startRun is pending", async () => {
  const baseMock = new MockDeskApiClient();
  const deferred = createDeferred<RunResponse>();
  let startRunCalls = 0;

  const slowClient: DeskApiClient = Object.assign(
    Object.create(Object.getPrototypeOf(baseMock)) as MockDeskApiClient,
    baseMock,
    {
      async startRun(): Promise<RunResponse> {
        startRunCalls += 1;
        return deferred.promise;
      },
    },
  );

  const controller = new ScenarioLauncherController(slowClient, "mock");
  try {
    const input = {
      dataset_ref: "corrected/scenario-A.compact.json",
      reading: "corrected" as const,
      seed: 42,
    };

    const firstPromise = controller.launchScenario(input);
    assert.equal(controller.getState().launching, true);

    // Second concurrent launchScenario AND retryLastLaunch must immediately return null without calling startRun
    const secondResult = await controller.launchScenario(input);
    const retryResult = await controller.retryLastLaunch();
    assert.equal(secondResult, null);
    assert.equal(retryResult, null);
    assert.equal(startRunCalls, 1);

    const resolvedRun = makeRun({ id: "run-single-1", status: "completed", incident_id: "inc-single" });
    deferred.resolve(resolvedRun);
    const firstResult = await firstPromise;

    assert.equal(firstResult?.id, "run-single-1");
    assert.equal(startRunCalls, 1);
    assert.equal(controller.getState().launching, false);
    assert.equal(controller.getState().activeRunOutcome, "incident_created");
  } finally {
    controller.dispose();
  }
});

test("d) Mutation failure performs zero automatic retries and explicit retryLastLaunch reuses exact same Idempotency-Key", async () => {
  const seenKeys: string[] = [];
  const seenBodies: unknown[] = [];
  let fetchCount = 0;

  const liveClient = new HttpDeskApiClient({
    baseUrl: "http://localhost:8000",
    fetchImpl: async (_input, init) => {
      fetchCount += 1;
      const headers = init?.headers as Record<string, string>;
      seenKeys.push(headers["Idempotency-Key"] ?? "");
      seenBodies.push(JSON.parse(String(init?.body)));

      if (fetchCount === 1) {
        return jsonResponse(
          {
            error: "STORE_UNAVAILABLE",
            message: "Database temporarily unavailable",
            detail: "Replay intake rejected on first attempt.",
          },
          503,
        );
      }

      return jsonResponse(
        makeRun({
          id: "run-retried-1",
          status: "completed",
          incident_id: "inc-retried-1",
          replayed: false,
        }),
        200,
      );
    },
  });

  const controller = new ScenarioLauncherController(liveClient, "live");
  try {
    const input = {
      dataset_ref: "corrected/scenario-A.compact.json",
      reading: "corrected" as const,
      seed: null,
    };

    // First attempt fails -> zero automatic retries
    const first = await controller.launchScenario(input);
    assert.equal(first, null);
    assert.equal(fetchCount, 1);
    assert.equal(seenKeys.length, 1);
    assert.ok(seenKeys[0].startsWith("run-"));

    const errState = controller.getState();
    assert.equal(errState.launching, false);
    assert.equal(errState.launchError?.error, "STORE_UNAVAILABLE");
    assert.equal(errState.lastLaunchIdempotencyKey, seenKeys[0]);
    assert.deepEqual(errState.lastLaunchInput, input);
    assert.equal(controller.getMode(), "live");

    // Explicit user-triggered retry reuses the EXACT same Idempotency-Key
    const retried = await controller.retryLastLaunch();
    assert.ok(retried !== null);
    assert.equal(retried.incident_id, "inc-retried-1");
    assert.equal(fetchCount, 2);
    assert.equal(seenKeys.length, 2);
    assert.equal(seenKeys[1], seenKeys[0]);
    assert.deepEqual(seenBodies, [
      { dataset_ref: input.dataset_ref, reading: input.reading },
      { dataset_ref: input.dataset_ref, reading: input.reading },
    ]);
    assert.equal(controller.getState().launchError, null);
    assert.equal(controller.getState().activeRunOutcome, "incident_created");
  } finally {
    controller.dispose();
  }
});

test("e) Stale response rejection on rapid incident selection change (late resolve AND late reject)", async () => {
  const baseMock = new MockDeskApiClient();
  const incA = structuredClone(scenarioAJson) as unknown as IncidentView;
  const incB = structuredClone(scenarioFJson) as unknown as IncidentView;

  const deferredA = createDeferred<IncidentView>();
  const deferredB = createDeferred<IncidentView>();
  const abortedSignals: Record<string, boolean> = {};

  const racingClient: DeskApiClient = Object.assign(
    Object.create(Object.getPrototypeOf(baseMock)) as MockDeskApiClient,
    baseMock,
    {
      // Intentionally ignore AbortSignal on resolution so we test BOTH AbortController AND detailSeq guards!
      async getIncident(incidentId: string, options?: RequestOptions): Promise<IncidentView> {
        options?.signal?.addEventListener("abort", () => {
          abortedSignals[incidentId] = true;
        });
        if (incidentId === incA.incident_id) {
          return deferredA.promise;
        }
        return deferredB.promise;
      },
    },
  );

  const desk = new IncidentDeskController(racingClient, "live");
  try {
    const reqA = desk.selectIncident(incA.incident_id);
    assert.equal(desk.getState().selectedIncidentId, incA.incident_id);
    assert.equal(desk.getState().loadingDetail, true);

    // Rapidly switch to incB before incA resolves
    const reqB = desk.selectIncident(incB.incident_id);
    assert.equal(abortedSignals[incA.incident_id], true);
    assert.equal(desk.getState().selectedIncidentId, incB.incident_id);
    assert.equal(desk.getState().activeIncident, null);

    // incB resolves first
    deferredB.resolve(incB);
    const resB = await reqB;
    assert.equal(resB?.incident_id, incB.incident_id);
    assert.equal(desk.getState().activeIncident?.incident_id, incB.incident_id);
    assert.equal(desk.getState().loadingDetail, false);

    // Now delayed incA resolves AFTER incB -> MUST be discarded!
    deferredA.resolve(incA);
    const resA = await reqA;
    assert.equal(resA, null);
    assert.equal(desk.getState().selectedIncidentId, incB.incident_id);
    assert.equal(desk.getState().activeIncident?.incident_id, incB.incident_id);
    assert.equal(desk.getState().detailError, null);

    // Also verify a delayed REJECTION for an older selection does not overwrite newer state
    const deferredSlowFail = createDeferred<IncidentView>();
    const deferredFastOk = createDeferred<IncidentView>();
    const failingRaceClient: DeskApiClient = Object.assign(
      Object.create(Object.getPrototypeOf(baseMock)) as MockDeskApiClient,
      baseMock,
      {
        async getIncident(incidentId: string): Promise<IncidentView> {
          if (incidentId === "inc-fail-old") {
            return deferredSlowFail.promise;
          }
          return deferredFastOk.promise;
        },
      },
    );
    desk.setClient(failingRaceClient, "live");
    const pOld = desk.selectIncident("inc-fail-old");
    const pNew = desk.selectIncident(incA.incident_id);
    deferredFastOk.resolve(incA);
    await pNew;
    assert.equal(desk.getState().activeIncident?.incident_id, incA.incident_id);

    deferredSlowFail.reject(
      new ApiError({
        status: 500,
        code: "INTERNAL_ERROR",
        message: "Late failure",
        detail: "Stale error should be discarded.",
      }),
    );
    await pOld;
    assert.equal(desk.getState().activeIncident?.incident_id, incA.incident_id);
    assert.equal(desk.getState().detailError, null);
  } finally {
    desk.dispose();
  }
});

test("f) Mode switch clears stale state, aborts/discards in-flight responses (live <-> mock), and live failure never falls back to mock", async () => {
  const mock = new MockDeskApiClient();
  const baseMock = new MockDeskApiClient();

  // 1. Live -> Mock stale response rejection for IncidentDeskController
  const liveListDeferred = createDeferred<{ items: IncidentView[]; next_cursor: string | null }>();
  let liveAborted = false;
  const slowLiveClient: DeskApiClient = Object.assign(
    Object.create(Object.getPrototypeOf(baseMock)) as MockDeskApiClient,
    baseMock,
    {
      mode: "live" as const,
      async listIncidents(options?: RequestOptions) {
        options?.signal?.addEventListener("abort", () => {
          liveAborted = true;
        });
        return liveListDeferred.promise;
      },
    },
  );

  const desk = new IncidentDeskController(slowLiveClient, "live");
  try {
    const staleLiveLoad = desk.loadIncidents();
    assert.equal(desk.getState().loadingList, true);

    // Switch live -> mock while live request is in flight
    desk.setClient(mock, "mock");
    assert.equal(liveAborted, true);
    assert.equal(desk.getMode(), "mock");
    assert.deepEqual(desk.getState(), createInitialDeskState(null));

    // Load mock data
    await desk.loadIncidents();
    assert.equal(desk.getState().incidents.length, 2);
    await desk.selectIncident("mock-inc-A");
    assert.equal(desk.getState().activeIncident?.incident_id, "mock-inc-A");

    // Late live response resolves with a fake incident -> MUST be rejected by modeEpoch
    const staleInc = {
      ...(structuredClone(scenarioAJson) as unknown as IncidentView),
      incident_id: "stale-live-inc-999",
    };
    liveListDeferred.resolve({ items: [staleInc], next_cursor: null });
    const staleResult = await staleLiveLoad;
    assert.equal(staleResult, null);
    assert.equal(
      desk.getState().incidents.some((i) => i.incident_id === "stale-live-inc-999"),
      false,
    );
    assert.equal(desk.getState().activeIncident?.incident_id, "mock-inc-A");

    // 2. Switch mock -> live with failing live backend: clears stale mock state & NEVER falls back to mock
    const offlineLiveClient = new HttpDeskApiClient({
      baseUrl: "http://localhost:8000",
      fetchImpl: async () => {
        throw new TypeError("Failed to fetch");
      },
    });
    desk.setClient(offlineLiveClient, "live");
    assert.equal(desk.getMode(), "live");
    assert.equal(desk.getState().incidents.length, 0);
    assert.equal(desk.getState().activeIncident, null);
    assert.equal(desk.getState().selectedIncidentId, null);

    await desk.loadIncidents();
    assert.equal(desk.getMode(), "live");
    assert.equal(desk.getState().incidents.length, 0);
    assert.equal(desk.getState().listError?.error, "NETWORK_ERROR");
  } finally {
    desk.dispose();
  }

  // 3. Mode switch stale rejection for ScenarioLauncherController (live -> mock -> failing live)
  const slowCatalogDeferred = createDeferred<{ reading: string; scenarios: [] }>();
  let catalogAborted = false;
  const slowCatalogLive: DeskApiClient = Object.assign(
    Object.create(Object.getPrototypeOf(baseMock)) as MockDeskApiClient,
    baseMock,
    {
      mode: "live" as const,
      async listScenarios(options?: RequestOptions) {
        options?.signal?.addEventListener("abort", () => {
          catalogAborted = true;
        });
        return slowCatalogDeferred.promise;
      },
    },
  );

  const launcher = new ScenarioLauncherController(slowCatalogLive, "live");
  try {
    const staleCatalogReq = launcher.loadCatalog();
    launcher.setClient(mock, "mock");
    assert.equal(catalogAborted, true);
    await launcher.loadCatalog();
    assert.equal(launcher.getState().catalog?.scenarios.length, 3);

    // Late live catalog resolves with 0 scenarios -> MUST NOT overwrite mock catalog
    slowCatalogDeferred.resolve({ reading: "corrected", scenarios: [] });
    await staleCatalogReq;
    assert.equal(launcher.getState().catalog?.scenarios.length, 3);

    // Switch mock -> live with failing backend -> clears stale mock catalog & stays live
    const failingLive = new HttpDeskApiClient({
      fetchImpl: async () => jsonResponse({ error: "BACKEND_DOWN", message: "Down", detail: "503" }, 503),
    });
    launcher.setClient(failingLive, "live");
    assert.equal(launcher.getMode(), "live");
    assert.equal(launcher.getState().catalog, null);
    await launcher.loadCatalog();
    assert.equal(launcher.getMode(), "live");
    assert.equal(launcher.getState().catalog, null);
    assert.equal(launcher.getState().catalogError?.error, "BACKEND_DOWN");
  } finally {
    launcher.dispose();
  }
});

test("g) Pure filtering, sorting, and error normalization preserve backend fields and null values verbatim", () => {
  const incA = structuredClone(scenarioAJson) as unknown as IncidentView;
  const incF = structuredClone(scenarioFJson) as unknown as IncidentView;
  const incSev3: IncidentView = {
    ...structuredClone(incA),
    incident_id: "inc-sev3-new",
    severity: "SEV-3",
    lifecycle: "RESOLVED",
    as_of: "2026-12-03T12:00:00Z",
    scope: { ...incA.scope, service: "billing-service", route: "/v1/invoices", merchant: null },
    impact: null,
    budget: null,
  };
  const incSev1Newer: IncidentView = {
    ...structuredClone(incA),
    incident_id: "inc-sev1-newer",
    severity: "SEV-1",
    as_of: "2026-12-03T10:00:00Z",
  };

  const original = [incSev3, incF, incA, incSev1Newer];
  const originalOrderIds = original.map((i) => i.incident_id);

  // Sorting does not mutate input and orders by severity rank -> as_of desc -> incident_id asc
  const sorted = sortIncidents(original);
  assert.deepEqual(
    original.map((i) => i.incident_id),
    originalOrderIds,
  );
  assert.equal(sorted[0]?.incident_id, "inc-sev1-newer");
  assert.equal(sorted[sorted.length - 1]?.incident_id, "inc-sev3-new");

  // Null values preserved verbatim (never coerced to 0 or "")
  const foundA = sorted.find((i) => i.incident_id === incA.incident_id);
  assert.ok(foundA !== undefined);
  assert.equal(foundA.sli_summary?.tiers[0]?.good_long, null);
  assert.equal(foundA.sli_summary?.tiers[0]?.page_decision, null);
  assert.equal(foundA.budget?.spent, null);

  const foundSev3 = sorted.find((i) => i.incident_id === "inc-sev3-new");
  assert.equal(foundSev3?.scope.merchant, null);
  assert.equal(foundSev3?.impact, null);
  assert.equal(foundSev3?.budget, null);

  // Filtering by severity, lifecycle, and query
  assert.equal(filterIncidents(original, DEFAULT_INCIDENT_FILTERS).length, 4);
  assert.deepEqual(
    filterIncidents(original, { ...DEFAULT_INCIDENT_FILTERS, severity: "SEV-3" }).map(
      (i) => i.incident_id,
    ),
    ["inc-sev3-new"],
  );
  assert.deepEqual(
    filterIncidents(original, { ...DEFAULT_INCIDENT_FILTERS, lifecycle: "RESOLVED" }).map(
      (i) => i.incident_id,
    ),
    ["inc-sev3-new"],
  );
  assert.deepEqual(
    filterIncidents(original, { ...DEFAULT_INCIDENT_FILTERS, query: "INVOICES" }).map(
      (i) => i.incident_id,
    ),
    ["inc-sev3-new"],
  );

  // normalizeApiError returns null for aborted requests and canonical ErrorBody otherwise
  assert.equal(
    normalizeApiError(
      new ApiError({
        status: 0,
        code: "REQUEST_ABORTED",
        message: "Cancelled",
        detail: "Aborted",
        aborted: true,
      }),
    ),
    null,
  );
  assert.equal(normalizeApiError(new DOMException("Aborted", "AbortError")), null);

  const apiErrBody = normalizeApiError(
    new ApiError({
      status: 409,
      code: "RECENT_HUMAN_CHANGE",
      message: "Blocked",
      detail: "Recent manual change",
    }),
  );
  assert.deepEqual(apiErrBody, {
    error: "RECENT_HUMAN_CHANGE",
    message: "Blocked",
    detail: "Recent manual change",
  });

  const validationErrBody = normalizeApiError(new ResponseValidationError("incident.lifecycle", "bad"));
  assert.equal(validationErrBody?.error, "INVALID_RESPONSE_SCHEMA");
  assert.match(validationErrBody?.detail ?? "", /incident\.lifecycle/);

  const genericErrBody = normalizeApiError(new Error("boom"));
  assert.deepEqual(genericErrBody, {
    error: "UNEXPECTED_ERROR",
    message: "boom",
    detail: "boom",
  });
});
