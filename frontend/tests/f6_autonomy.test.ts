import test from "node:test";
import assert from "node:assert/strict";

import scenarioFJson from "../../docs/contracts/mocks/scenario_f_incident.json" with { type: "json" };

import {
  HttpDeskApiClient,
  MockDeskApiClient,
  type ControlRequest,
  type DeskApiClient,
  type IncidentView,
  type InvestigateResponse,
  type KillSwitchRequest,
  type KillSwitchState,
  type Outcome,
  type PageResponse,
  type PlatformHealth,
  type RequestOptions,
  type TrajectoryStep,
} from "../src/api/index.ts";
import {
  AutonomyControlController,
  TrajectoryController,
  createInitialAutonomyControlState,
  createInitialTrajectoryState,
  extractIncidentActionGuards,
  getLiveControlAvailability,
  redactStepArguments,
} from "../src/state/autonomyStore.ts";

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

function makeStep(overrides: Partial<TrajectoryStep> = {}): TrajectoryStep {
  return {
    step_id: "step-0",
    run_id: "run-1",
    incident_id: "inc-1",
    step_index: 0,
    input_digest: "sha256:test",
    reasoning_summary: "Collected telemetry evidence.",
    tool_name: "list_changes",
    arguments: { sources: ["git"] },
    result_ref: "ev-1",
    error: null,
    guard_trace: null,
    duration_ms: 3.5,
    input_tokens: null,
    output_tokens: null,
    stop_reason: null,
    ...overrides,
  };
}

test("1) TrajectoryController loads Scenario A and Scenario F (guard_refused) trajectories from MockDeskApiClient", async () => {
  const mock = new MockDeskApiClient();
  const controller = new TrajectoryController(mock, "mock", "mock-inc-A");

  try {
    assert.deepEqual(controller.getState(), createInitialTrajectoryState());

    const stepsA = await controller.loadTrajectory();
    assert.ok(stepsA !== null);
    assert.equal(stepsA.length, 2);
    assert.equal(stepsA[0]?.step_index, 0);
    assert.equal(stepsA[1]?.step_index, 1);
    assert.equal(stepsA[0]?.input_tokens, null);
    assert.equal(stepsA[0]?.output_tokens, null);
    assert.equal(stepsA[1]?.stop_reason, "completed");
    assert.equal(stepsA[1]?.guard_trace?.effective_decision, "pass");
    assert.equal(controller.getState().loading, false);
    assert.equal(controller.getState().error, null);

    // Switch to Scenario F -> guard_refused trajectory with RECENT_HUMAN_CHANGE & EMERGENCY_HOLD
    controller.setContext(mock, "mock", "mock-inc-F");
    assert.deepEqual(controller.getState().steps, []);

    const stepsF = await controller.loadTrajectory();
    assert.ok(stepsF !== null);
    assert.equal(stepsF.length, 1);
    assert.equal(stepsF[0]?.stop_reason, "guard_refused");
    assert.equal(stepsF[0]?.guard_trace?.effective_decision, "hold");
    const reasonCodes = (stepsF[0]?.guard_trace?.guards ?? []).map((g) => g.reason_code);
    assert.deepEqual(reasonCodes, ["RECENT_HUMAN_CHANGE", "EMERGENCY_HOLD"]);
    assert.ok(typeof stepsF[0]?.error === "string" && stepsF[0].error.length > 0);
  } finally {
    controller.dispose();
  }
});

test("2) TrajectoryController rejects stale responses across incident switch and mode switch", async () => {
  const slowA = createDeferred<PageResponse<TrajectoryStep>>();
  let abortedSignals = 0;

  const slowMockClient = {
    mode: "mock" as const,
    getTrajectory: (_incidentId: string, options?: RequestOptions) => {
      options?.signal?.addEventListener("abort", () => {
        abortedSignals += 1;
      });
      return slowA.promise;
    },
  } as unknown as DeskApiClient;

  const fastLiveClient = {
    mode: "live" as const,
    getTrajectory: async (incidentId: string): Promise<PageResponse<TrajectoryStep>> => ({
      items: [
        makeStep({
          step_id: `${incidentId}:live-step-0`,
          incident_id: incidentId,
          step_index: 0,
          reasoning_summary: "Live backend step",
        }),
      ],
      next_cursor: null,
    }),
  } as unknown as DeskApiClient;

  const controller = new TrajectoryController(slowMockClient, "mock", "inc-old");
  try {
    // Start slow load for inc-old in mock mode
    const staleLoad = controller.loadTrajectory();
    assert.equal(controller.getState().loading, true);

    // Switch to another incident in live mode BEFORE slowA resolves
    controller.setContext(fastLiveClient, "live", "inc-new");
    assert.equal(abortedSignals, 1);
    assert.equal(controller.getState().steps.length, 0);

    const liveSteps = await controller.loadTrajectory();
    assert.equal(liveSteps?.length, 1);
    assert.equal(controller.getState().steps[0]?.incident_id, "inc-new");

    // Now resolve the stale mock request -> MUST be discarded!
    slowA.resolve({
      items: [
        makeStep({
          step_id: "inc-old:stale-step",
          incident_id: "inc-old",
          reasoning_summary: "Stale step that must not appear",
        }),
      ],
      next_cursor: null,
    });
    const staleResult = await staleLoad;
    assert.equal(staleResult, null);

    // Confirm live steps were NEVER overwritten by stale mock response
    assert.equal(controller.getState().steps.length, 1);
    assert.equal(controller.getState().steps[0]?.step_id, "inc-new:live-step-0");
  } finally {
    controller.dispose();
  }
});

test("3) TrajectoryController enforces duplicate /investigate lock and reloads trajectory on success", async () => {
  const deferredInv = createDeferred<InvestigateResponse>();
  let investigateCalls = 0;
  let trajectoryCalls = 0;

  const client = {
    mode: "live" as const,
    investigateIncident: (_incidentId: string) => {
      investigateCalls += 1;
      return deferredInv.promise;
    },
    getTrajectory: async (incidentId: string): Promise<PageResponse<TrajectoryStep>> => {
      trajectoryCalls += 1;
      return {
        items: [
          makeStep({
            step_id: `${incidentId}:reloaded-1`,
            incident_id: incidentId,
            step_index: 1,
          }),
          makeStep({
            step_id: `${incidentId}:reloaded-0`,
            incident_id: incidentId,
            step_index: 0,
          }),
        ],
        next_cursor: null,
      };
    },
  } as unknown as DeskApiClient;

  const controller = new TrajectoryController(client, "live", "inc-42");
  try {
    const first = controller.investigate();
    assert.equal(controller.getState().investigating, true);

    // Duplicate concurrent click while investigating -> blocked immediately
    const duplicate = await controller.investigate();
    assert.equal(duplicate, null);
    assert.equal(investigateCalls, 1);

    deferredInv.resolve({
      incident_id: "inc-42",
      run_id: "run-42",
      stop_reason: "completed",
      kill_switch_active: true,
      autonomy_level: "L0",
      budget_used: { steps: 2, tool_calls: 2, tokens: 0 },
      proposal_refs: [],
      trajectory_count: 2,
      steps: [],
      real_remediation_enabled: false,
    });

    const result = await first;
    assert.ok(result !== null);
    assert.equal(result.real_remediation_enabled, false);
    assert.equal(controller.getState().investigating, false);
    assert.equal(controller.getState().lastInvestigation?.stop_reason, "completed");
    assert.equal(trajectoryCalls, 1);
    // Chronological sort verified (step_index 0 before 1)
    assert.deepEqual(
      controller.getState().steps.map((s) => s.step_index),
      [0, 1],
    );
  } finally {
    controller.dispose();
  }
});

test("4) TrajectoryController surfaces HTTP 503 unavailable reason cleanly without fabricating steps", async () => {
  let fetchCount = 0;
  const httpClient = new HttpDeskApiClient({
    baseUrl: "http://127.0.0.1:8000",
    fetchImpl: async () => {
      fetchCount += 1;
      return jsonResponse(
        {
          error: "SOURCE_UNAVAILABLE",
          message: "Agent investigation runtime is unmounted.",
          detail: "No LLM/agent provider configured on backend instance.",
        },
        503,
      );
    },
  });

  const controller = new TrajectoryController(httpClient, "live", "inc-503");
  try {
    const res = await controller.investigate();
    assert.equal(res, null);
    assert.equal(fetchCount, 1); // Strictly single attempt

    const state = controller.getState();
    assert.equal(state.investigating, false);
    assert.equal(state.steps.length, 0); // NEVER fabricates steps
    assert.equal(state.lastInvestigation, null);
    assert.equal(state.investigateError?.error, "SOURCE_UNAVAILABLE");
    assert.ok(
      state.investigateUnavailableReason?.includes(
        "No LLM/agent provider configured on backend instance.",
      ),
    );
  } finally {
    controller.dispose();
  }
});

test("5) AutonomyControlController is strictly non-optimistic: pending/refusal/409/403/503 never alter confirmed state", async () => {
  let stateChangedCount = 0;
  const pendingOutcome = createDeferred<Outcome>();

  const pendingClient = {
    mode: "live" as const,
    setControl: () => pendingOutcome.promise,
    setKillSwitch: async () => {
      throw new Error("not used");
    },
  } as unknown as DeskApiClient;

  const controller = new AutonomyControlController(pendingClient, "live", "inc-A", {
    initialConfirmedLevel: "L0",
    onStateChanged: () => {
      stateChangedCount += 1;
    },
  });

  try {
    assert.equal(controller.getState().confirmedAutonomyLevel, "L0");

    // 5a) While request is in flight, confirmedAutonomyLevel MUST remain L0!
    const inFlight = controller.setControl("inc-A", "L2", 5);
    assert.equal(controller.getState().submittingAutonomy, true);
    assert.equal(controller.getState().confirmedAutonomyLevel, "L0");
    assert.equal(stateChangedCount, 0);

    // 5b) Backend returns outcome.status === "refused" -> confirmedAutonomyLevel MUST stay L0!
    pendingOutcome.resolve({
      command_id: "cmd-1",
      status: "refused",
      error: "GUARD_REFUSED",
      detail: "Global kill switch active; cannot elevate above L0.",
    });

    const refused = await inFlight;
    assert.equal(refused?.status, "refused");
    assert.equal(controller.getState().submittingAutonomy, false);
    assert.equal(controller.getState().confirmedAutonomyLevel, "L0");
    assert.equal(controller.getState().autonomyError?.error, "GUARD_REFUSED");
    assert.equal(stateChangedCount, 0);

    // 5c) Backend HTTP 409 STALE_VERSION, 403 FORBIDDEN, 503 -> confirmed level stays L0
    for (const [status, code] of [
      [409, "STALE_VERSION"],
      [403, "FORBIDDEN"],
      [503, "STORE_UNAVAILABLE"],
    ] as const) {
      const errClient = new HttpDeskApiClient({
        baseUrl: "http://127.0.0.1:8000",
        fetchImpl: async () =>
          jsonResponse(
            {
              error: code,
              message: `Backend rejected with ${code}`,
              detail: `HTTP ${status} detail`,
            },
            status,
          ),
      });
      const errCtrl = new AutonomyControlController(errClient, "live", "inc-A", {
        initialConfirmedLevel: "L1",
        onStateChanged: () => {
          stateChangedCount += 1;
        },
      });
      const out = await errCtrl.setControl("inc-A", "L3", 5);
      assert.equal(out, null);
      assert.equal(errCtrl.getState().confirmedAutonomyLevel, "L1");
      assert.equal(errCtrl.getState().autonomyError?.error, code);
      assert.equal(stateChangedCount, 0);
      errCtrl.dispose();
    }

    // 5d) ONLY after backend confirms outcome.status === "applied", confirmedAutonomyLevel updates & onStateChanged fires!
    const mock = new MockDeskApiClient();
    const incA = await mock.getIncident("mock-inc-A");
    const mockCtrl = new AutonomyControlController(mock, "mock", incA.incident_id, {
      initialConfirmedLevel: "L0",
      onStateChanged: () => {
        stateChangedCount += 1;
      },
    });
    const applied = await mockCtrl.setControl(incA.incident_id, "L2", incA.version);
    assert.equal(applied?.status, "applied");
    assert.equal(mockCtrl.getState().confirmedAutonomyLevel, "L2");
    assert.equal(mockCtrl.getState().autonomyError, null);
    assert.equal(stateChangedCount, 1);
    mockCtrl.dispose();
  } finally {
    controller.dispose();
  }
});

test("6) AutonomyControlController prevents duplicate submissions for both setControl and setKillSwitch", async () => {
  const deferredCtrl = createDeferred<Outcome>();
  const deferredKill = createDeferred<Outcome>();
  let ctrlCalls = 0;
  let killCalls = 0;

  const client = {
    mode: "live" as const,
    setControl: () => {
      ctrlCalls += 1;
      return deferredCtrl.promise;
    },
    setKillSwitch: () => {
      killCalls += 1;
      return deferredKill.promise;
    },
  } as unknown as DeskApiClient;

  const controller = new AutonomyControlController(client, "live", "inc-dup");
  try {
    // Empty rationale rejected locally without touching backend
    const missingRationale = await controller.setKillSwitch(false, "   ", 1);
    assert.equal(missingRationale, null);
    assert.equal(killCalls, 0);
    assert.equal(controller.getState().killSwitchError?.error, "RATIONALE_REQUIRED");

    const pCtrl1 = controller.setControl("inc-dup", "L1", 3);
    const pCtrl2 = await controller.setControl("inc-dup", "L2", 3);
    assert.equal(pCtrl2, null);
    assert.equal(ctrlCalls, 1);

    const pKill1 = controller.setKillSwitch(false, "Authorized SRE lead override", 1);
    const pKill2 = await controller.setKillSwitch(false, "Duplicate click", 1);
    assert.equal(pKill2, null);
    assert.equal(killCalls, 1);

    deferredCtrl.resolve({ command_id: "c1", status: "applied", version: 4 });
    deferredKill.resolve({ command_id: "k1", status: "applied", version: 2 });

    await Promise.all([pCtrl1, pKill1]);
    assert.equal(controller.getState().confirmedAutonomyLevel, "L1");
    assert.equal(controller.getState().submittingAutonomy, false);
    assert.equal(controller.getState().submittingKillSwitch, false);
  } finally {
    controller.dispose();
  }
});

test("7) AutonomyControlController single-attempt failure + exact same Idempotency-Key & If-Match forwarding on manual retry", async () => {
  const recorded: Array<{
    url: string;
    method: string;
    ifMatch: string | null;
    idempotencyKey: string | null;
    hasActorSpoofHeader: boolean;
    body: unknown;
  }> = [];

  let controlAttempt = 0;
  let killAttempt = 0;

  const httpClient = new HttpDeskApiClient({
    baseUrl: "http://127.0.0.1:8000",
    fetchImpl: async (input, init) => {
      const url = String(input);
      const headers = new Headers(init?.headers);
      const hasActorSpoofHeader =
        headers.has("X-Actor-Role") ||
        headers.has("X-Actor-Subject") ||
        headers.has("X-Forwarded-User");

      recorded.push({
        url,
        method: init?.method ?? "GET",
        ifMatch: headers.get("If-Match"),
        idempotencyKey: headers.get("Idempotency-Key"),
        hasActorSpoofHeader,
        body: init?.body ? JSON.parse(String(init.body)) : null,
      });

      if (url.endsWith("/control")) {
        controlAttempt += 1;
        if (controlAttempt === 1) {
          return jsonResponse(
            {
              error: "STALE_VERSION",
              message: "Incident version mismatch.",
              detail: "Expected version 8, received If-Match 7.",
            },
            409,
          );
        }
        return jsonResponse({ command_id: "cmd-ctrl-ok", status: "applied", version: 9 }, 200);
      }

      if (url.endsWith("/kill-switch")) {
        killAttempt += 1;
        if (killAttempt === 1) {
          return jsonResponse(
            {
              error: "STALE_VERSION",
              message: "Kill switch version conflict.",
              detail: "Expected version 2, received If-Match 1.",
            },
            409,
          );
        }
        return jsonResponse({ command_id: "cmd-kill-ok", status: "applied", version: 3 }, 200);
      }

      return jsonResponse({ error: "NOT_FOUND", message: "missing", detail: "missing" }, 404);
    },
  });

  let stateChanges = 0;
  const controller = new AutonomyControlController(httpClient, "live", "inc-retry", {
    initialConfirmedLevel: "L0",
    onStateChanged: () => {
      stateChanges += 1;
    },
  });

  try {
    // 7a) Incident autonomy control: fail once -> zero auto-retries -> manual retry uses EXACT same key + updated If-Match
    const firstCtrl = await controller.setControl("inc-retry", "L2", 7);
    assert.equal(firstCtrl, null);
    assert.equal(controlAttempt, 1);
    assert.equal(controller.getState().confirmedAutonomyLevel, "L0");
    assert.equal(stateChanges, 0);

    const savedCtrlKey = controller.getState().lastAutonomyIdempotencyKey;
    assert.ok(savedCtrlKey && savedCtrlKey.startsWith("ctrl-"));
    assert.equal(controller.getState().lastAutonomyTargetLevel, "L2");

    const retryCtrl = await controller.retryLastControl("inc-retry", 8);
    assert.equal(retryCtrl?.status, "applied");
    assert.equal(controlAttempt, 2);
    assert.equal(controller.getState().confirmedAutonomyLevel, "L2");
    assert.equal(controller.getState().lastAutonomyIdempotencyKey, null);
    assert.equal(stateChanges, 1);

    const ctrlCalls = recorded.filter((r) => r.url.endsWith("/control"));
    assert.equal(ctrlCalls.length, 2);
    assert.equal(ctrlCalls[0]?.ifMatch, "7");
    assert.equal(ctrlCalls[1]?.ifMatch, "8");
    assert.equal(ctrlCalls[0]?.idempotencyKey, savedCtrlKey);
    assert.equal(ctrlCalls[1]?.idempotencyKey, savedCtrlKey);
    assert.deepEqual(ctrlCalls[0]?.body as ControlRequest, { level: "L2" });
    assert.equal(ctrlCalls[0]?.hasActorSpoofHeader, false);
    assert.equal(ctrlCalls[1]?.hasActorSpoofHeader, false);

    // 7b) Kill switch: fail once -> zero auto-retries -> manual retry uses EXACT same key + updated If-Match
    const firstKill = await controller.setKillSwitch(false, "SRE lead verified recovery", 1);
    assert.equal(firstKill, null);
    assert.equal(killAttempt, 1);
    assert.equal(stateChanges, 1);

    const savedKillKey = controller.getState().lastKillSwitchIdempotencyKey;
    assert.ok(savedKillKey && savedKillKey.startsWith("kill-"));

    const retryKill = await controller.retryLastKillSwitch(2);
    assert.equal(retryKill?.status, "applied");
    assert.equal(killAttempt, 2);
    assert.equal(controller.getState().lastKillSwitchIdempotencyKey, null);
    assert.equal(stateChanges, 2);

    const killCalls = recorded.filter((r) => r.url.endsWith("/kill-switch"));
    assert.equal(killCalls.length, 2);
    assert.equal(killCalls[0]?.method, "PUT");
    assert.equal(killCalls[0]?.ifMatch, "1");
    assert.equal(killCalls[1]?.ifMatch, "2");
    assert.equal(killCalls[0]?.idempotencyKey, savedKillKey);
    assert.equal(killCalls[1]?.idempotencyKey, savedKillKey);
    assert.deepEqual(killCalls[0]?.body as KillSwitchRequest, {
      enabled: false,
      rationale: "SRE lead verified recovery",
    });
    assert.equal(killCalls[0]?.hasActorSpoofHeader, false);
    assert.equal(killCalls[1]?.hasActorSpoofHeader, false);
  } finally {
    controller.dispose();
  }
});

test("8) AutonomyControlController setContext resets state and discards stale in-flight mutation responses", async () => {
  const slowMutation = createDeferred<Outcome>();
  let aborted = false;
  let stateChanges = 0;

  const clientA = {
    mode: "live" as const,
    setControl: (
      _id: string,
      _req: ControlRequest,
      _ifMatch: number,
      _key: string,
      options?: RequestOptions,
    ) => {
      options?.signal?.addEventListener("abort", () => {
        aborted = true;
      });
      return slowMutation.promise;
    },
  } as unknown as DeskApiClient;

  const clientB = new MockDeskApiClient();
  const controller = new AutonomyControlController(clientA, "live", "inc-1", {
    onStateChanged: () => {
      stateChanges += 1;
    },
  });

  try {
    const stalePromise = controller.setControl("inc-1", "L3", 1);
    assert.equal(controller.getState().submittingAutonomy, true);

    controller.setContext(clientB, "mock", "mock-inc-A");
    assert.equal(aborted, true);
    assert.deepEqual(controller.getState(), createInitialAutonomyControlState());

    slowMutation.resolve({ command_id: "stale", status: "applied", version: 2 });
    const result = await stalePromise;
    assert.equal(result, null);
    assert.equal(controller.getState().confirmedAutonomyLevel, null);
    assert.equal(stateChanges, 0);
  } finally {
    controller.dispose();
  }
});

test("9) getLiveControlAvailability disables unavailable live controls with exact backend reason", () => {
  const nonDurableLiveHealth: PlatformHealth = {
    status: "ok",
    durable_store: false,
    telemetry_mode: "replay",
    kill_switch_enabled: true,
    store_mode: "in-memory",
    alerts: [],
  };
  const durableLiveHealth: PlatformHealth = {
    status: "ok",
    durable_store: true,
    telemetry_mode: "live",
    kill_switch_enabled: true,
    store_mode: "postgres",
    alerts: [],
  };
  const mockHealth: PlatformHealth = {
    status: "mock",
    durable_store: false,
    telemetry_mode: "mock",
    kill_switch_enabled: true,
    store_mode: "mock-fixtures",
    alerts: [],
  };
  const validKill: KillSwitchState = {
    kill_enabled: true,
    version: 3,
    store_mode: "postgres",
  };

  // Live non-durable store + null killSwitch -> BOTH disabled with explicit reasons
  const liveUnavailable = getLiveControlAvailability("live", nonDurableLiveHealth, null);
  assert.equal(liveUnavailable.incidentControl.enabled, false);
  assert.equal(
    liveUnavailable.incidentControl.reason,
    "Incident autonomy control requires durable PostgreSQL store (current backend store_mode: in-memory)",
  );
  assert.equal(liveUnavailable.killSwitch.enabled, false);
  assert.equal(
    liveUnavailable.killSwitch.reason,
    "Global kill-switch state/version unavailable from backend",
  );

  // Live durable store + valid killSwitch -> BOTH enabled
  const liveReady = getLiveControlAvailability("live", durableLiveHealth, validKill);
  assert.equal(liveReady.incidentControl.enabled, true);
  assert.equal(liveReady.incidentControl.reason, null);
  assert.equal(liveReady.killSwitch.enabled, true);
  assert.equal(liveReady.killSwitch.reason, null);

  // Mock mode with durable_store=false + valid killSwitch -> BOTH enabled
  const mockReady = getLiveControlAvailability("mock", mockHealth, validKill);
  assert.equal(mockReady.incidentControl.enabled, true);
  assert.equal(mockReady.incidentControl.reason, null);
  assert.equal(mockReady.killSwitch.enabled, true);
  assert.equal(mockReady.killSwitch.reason, null);
});

test("10) Pure helpers extract Scenario F plan action guards verbatim and redact secret argument keys", () => {
  const scenarioF = scenarioFJson as unknown as IncidentView;
  const guards = extractIncidentActionGuards(scenarioF);
  assert.equal(guards.length, 1);
  assert.equal(guards[0]?.operation, "open_revert_pr");
  assert.equal(guards[0]?.guards.effective_decision, "hold");
  assert.deepEqual(
    guards[0]?.guards.guards.map((g) => g.reason_code),
    ["RECENT_HUMAN_CHANGE", "EMERGENCY_HOLD"],
  );

  const redacted = redactStepArguments({
    target: "DestinationRule/ledger-service",
    api_key: "super-secret-value",
    nested: { authorization: "Bearer xyz", dry_run: true },
  });
  assert.deepEqual(redacted, {
    target: "DestinationRule/ledger-service",
    api_key: "[REDACTED]",
    nested: { authorization: "[REDACTED]", dry_run: true },
  });
});
