import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  ApiError,
  MockDeskApiClient,
  type ActionRequest,
  type ApprovalRequest,
  type DeskApiClient,
  type GuardTrace,
  type IdempotencyClass,
  type IncidentClosure,
  type IncidentView,
  type Outcome,
  type RecoveryLadder,
  type RequestOptions,
  type Verification,
} from "../src/api/index.ts";
import {
  RecoveryController,
  VerificationClosureController,
  buildActionableRefusalGuide,
  buildGuardTraceRefusalGuide,
  canCloseIncident,
  describeIdempotencyClass,
  describeRecoveryLadder,
  formatRedactedActionArgs,
} from "../src/state/recoveryStore.ts";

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

function createStubLiveClient(overrides: Partial<DeskApiClient> = {}): DeskApiClient {
  const mock = new MockDeskApiClient();
  const base: DeskApiClient = {
    mode: "live",
    getLivez: (opts) => mock.getLivez(opts),
    getReadyz: (opts) => mock.getReadyz(opts),
    getPlatformHealth: (opts) => mock.getPlatformHealth(opts),
    listScenarios: (opts) => mock.listScenarios(opts),
    startRun: (req, key, opts) => mock.startRun(req, key, opts),
    getRun: (id, opts) => mock.getRun(id, opts),
    listIncidents: (opts) => mock.listIncidents(opts),
    getIncident: (id, opts) => mock.getIncident(id, opts),
    getHistory: (id, opts) => mock.getHistory(id, opts),
    getTrajectory: (id, opts) => mock.getTrajectory(id, opts),
    investigateIncident: (id, opts) => mock.investigateIncident(id, opts),
    getEvidence: (ref, opts) => mock.getEvidence(ref, opts),
    getKillSwitch: (opts) => mock.getKillSwitch(opts),
    setKillSwitch: (req, ifMatch, key, opts) => mock.setKillSwitch(req, ifMatch, key, opts),
    setControl: (id, req, ifMatch, key, opts) => mock.setControl(id, req, ifMatch, key, opts),
    submitApproval: (id, req, ifMatch, key, opts) => mock.submitApproval(id, req, ifMatch, key, opts),
    transitionIncident: (id, req, ifMatch, key, opts) =>
      mock.transitionIncident(id, req, ifMatch, key, opts),
    executeAction: (id, req, ifMatch, key, opts) => mock.executeAction(id, req, ifMatch, key, opts),
    requestVerification: (id, payload, key, opts) =>
      mock.requestVerification(id, payload, key, opts),
    closeIncident: (id, payload, ifMatch, key, opts) =>
      mock.closeIncident(id, payload, ifMatch, key, opts),
    getReview: (id, opts) => mock.getReview(id, opts),
    getEvaluation: (opts) => mock.getEvaluation(opts),
  };
  return { ...base, ...overrides };
}

async function getScenarioFIncident(): Promise<IncidentView> {
  const mock = new MockDeskApiClient();
  return mock.getIncident("mock-inc-F");
}

function withVerification(
  base: IncidentView,
  verification: Verification | null,
  lifecycle: IncidentView["lifecycle"] = "VERIFYING",
): IncidentView {
  return {
    ...structuredClone(base),
    lifecycle,
    verification,
  };
}

describe("F7 plain-English helpers & safety refusal guides", () => {
  it("describes every RecoveryLadder level in plain English", () => {
    const levels: RecoveryLadder[] = [
      "retry_with_backoff",
      "refresh",
      "circuit_break",
      "fall_back",
      "roll_back",
      "quarantine",
      "escalate",
    ];
    for (const level of levels) {
      const desc = describeRecoveryLadder(level);
      assert.ok(desc.label.trim().length > 0, `label missing for ${level}`);
      assert.ok(desc.explanation.trim().length > 10, `explanation missing for ${level}`);
    }
    assert.equal(describeRecoveryLadder("roll_back").label, "Roll Back Config Change");
    assert.match(describeRecoveryLadder("roll_back").explanation, /GitOps PR/i);
    assert.equal(describeRecoveryLadder("escalate").label, "Escalate to Human Owner");
  });

  it("describes every IdempotencyClass with expected tone", () => {
    const expected: Record<IdempotencyClass, "success" | "warning" | "critical"> = {
      idempotent: "success",
      non_idempotent: "warning",
      irreversible: "critical",
    };
    for (const [cls, tone] of Object.entries(expected) as Array<
      [IdempotencyClass, "success" | "warning" | "critical"]
    >) {
      const desc = describeIdempotencyClass(cls);
      assert.equal(desc.tone, tone);
      assert.ok(desc.label.trim().length > 0);
      assert.ok(desc.explanation.trim().length > 10);
    }
  });

  it("builds actionable refusal guides with zero unsafe bypass recommendations", () => {
    const codes = [
      "RECENT_HUMAN_CHANGE",
      "EMERGENCY_HOLD",
      "CONTROLLER_CONFLICT",
      "SYNC_WINDOW",
      "APPROVAL_REQUIRED",
      "VERIFICATION_REQUIRED",
      "KILL_SWITCH_ACTIVE",
      "STALE_VERSION",
      "FORBIDDEN",
      "IDEMPOTENCY_CONFLICT",
      "UNKNOWN_POLICY_REFUSAL",
    ];
    const unsafePattern =
      /\b(bypass|disable\s+kill\s*switch|turn\s+off\s+kill\s*switch|override\s+safety|skip\s+verification|force\s+revert|force\s+close)\b/i;

    const sampleGuardTrace: GuardTrace = {
      effective_decision: "hold",
      guards: [
        {
          guard_id: "human_recency",
          outcome: "hold",
          reason_code: "RECENT_HUMAN_CHANGE",
          message: "Identified human committed target change 22 minutes ago",
          evidence_refs: ["mock-ev-F-chg"],
          required_role: "mesh_owner",
        },
      ],
    };

    for (const code of codes) {
      const guide = buildActionableRefusalGuide(
        {
          error: code,
          message: `Refused with ${code}`,
          detail: "Prior state preserved; zero external effects.",
        },
        code === "RECENT_HUMAN_CHANGE" ? sampleGuardTrace : null,
      );

      assert.equal(guide.code, code);
      assert.ok(guide.title.length > 0);
      assert.ok(guide.whyBlocked.length > 10);
      assert.match(guide.stateRetained, /retained|unchanged|preserved|remains open/i);
      assert.ok(guide.nextSteps.length >= 2);

      const combinedText = [guide.title, guide.whyBlocked, guide.stateRetained, ...guide.nextSteps].join(
        " ",
      );
      assert.equal(
        unsafePattern.test(combinedText),
        false,
        `Refusal guide for ${code} must never recommend bypassing safety controls`,
      );
    }

    const withGuard = buildActionableRefusalGuide(
      {
        error: "RECENT_HUMAN_CHANGE",
        message: "Rollback requires human review.",
        detail: "Recent human emergency change; prior incident state retained; no effect applied.",
      },
      sampleGuardTrace,
    );
    assert.equal(withGuard.requiredRole, "mesh_owner");
  });

  it("builds proactive refusal guide for blocking GuardTrace and null for passing GuardTrace", async () => {
    const scenarioF = await getScenarioFIncident();
    const actionGuards = scenarioF.plans[0]?.actions[0]?.guards;
    assert.ok(actionGuards);

    const guide = buildGuardTraceRefusalGuide(actionGuards);
    assert.ok(guide !== null);
    assert.equal(guide.code, "RECENT_HUMAN_CHANGE");
    assert.equal(guide.requiredRole, "sre_on_call");

    const passing: GuardTrace = {
      effective_decision: "pass",
      guards: [
        {
          guard_id: "human_recency",
          outcome: "pass",
          reason_code: "NO_RECENT_HUMAN_CHANGE",
          message: "No recent human edits found.",
          evidence_refs: [],
        },
      ],
    };
    assert.equal(buildGuardTraceRefusalGuide(passing), null);
  });

  it("redacts sensitive keys in action args JSON", () => {
    const json = formatRedactedActionArgs({
      revision: "a41f9c2",
      api_key: "super-secret-value",
      nested: { auth_header: "Bearer xyz", safe: 42 },
    });
    assert.match(json, /\[REDACTED\]/);
    assert.doesNotMatch(json, /super-secret-value/);
    assert.doesNotMatch(json, /Bearer xyz/);
    assert.match(json, /a41f9c2/);
  });
});

describe("F7 RecoveryController approval binding, idempotency & non-optimistic state", () => {
  it("binds exact plan_version, action_digest, If-Match, locks duplicates, and stays non-optimistic until applied", async () => {
    const deferred = createDeferred<Outcome>();
    const calls: Array<{
      incidentId: string;
      req: ApprovalRequest;
      ifMatch: number;
      key: string;
    }> = [];

    const client = createStubLiveClient({
      submitApproval: async (incidentId, req, ifMatch, key) => {
        calls.push({ incidentId, req, ifMatch, key });
        return deferred.promise;
      },
    });

    let stateChangedCount = 0;
    const controller = new RecoveryController(client, "live", "mock-inc-F", {
      onStateChanged: () => {
        stateChangedCount += 1;
      },
    });

    const req: ApprovalRequest = {
      decision: "approve",
      action_digest: "sha256:mock-plan-F-act-1",
      plan_version: 1,
      rationale: "Verified with emergency change owner; safe to proceed.",
    };

    const first = controller.submitApproval("mock-inc-F", req, 6);
    // Duplicate submission while first is in flight must be ignored.
    const duplicate = await controller.submitApproval("mock-inc-F", req, 6);
    assert.equal(duplicate, null);
    assert.equal(calls.length, 1);

    // Strictly non-optimistic while in flight.
    assert.equal(controller.getState().submittingApproval, true);
    assert.equal(controller.getState().lastApprovalOutcome, null);
    assert.equal(stateChangedCount, 0);

    deferred.resolve({
      command_id: "cmd-approve-1",
      status: "applied",
      version: 7,
    });

    const outcome = await first;
    assert.equal(outcome?.status, "applied");
    assert.equal(stateChangedCount, 1);
    assert.equal(controller.getState().submittingApproval, false);
    assert.equal(controller.getState().approvalError, null);
    assert.equal(controller.getState().lastApprovalIdempotencyKey, null);
    assert.ok(controller.getState().approvalSuccessMessage?.includes("Plan v1"));

    assert.equal(calls[0]?.incidentId, "mock-inc-F");
    assert.equal(calls[0]?.ifMatch, 6);
    assert.equal(calls[0]?.req.plan_version, 1);
    assert.equal(calls[0]?.req.action_digest, "sha256:mock-plan-F-act-1");
    assert.match(calls[0]?.key ?? "", /^approve-/);

    controller.dispose();
  });

  it("never auto-retries on failure and reuses the exact same Idempotency-Key on explicit manual retry", async () => {
    const keys: string[] = [];
    const expiries: Array<string | null | undefined> = [];
    let attempt = 0;

    const client = createStubLiveClient({
      submitApproval: async (_incidentId, req, _ifMatch, key) => {
        attempt += 1;
        keys.push(key);
        expiries.push(req.expires_at);
        if (attempt === 1) {
          throw new ApiError({
            status: 503,
            code: "SOURCE_UNAVAILABLE",
            message: "Temporary store outage.",
            detail: "Database temporarily unavailable.",
          });
        }
        return {
          command_id: `cmd-${key}`,
          status: "applied",
          version: 7,
          replayed: true,
        };
      },
    });

    let stateChangedCount = 0;
    const controller = new RecoveryController(client, "live", "mock-inc-F", {
      onStateChanged: () => {
        stateChangedCount += 1;
      },
    });

    const first = await controller.submitApproval(
      "mock-inc-F",
      {
        decision: "reject",
        action_digest: "sha256:mock-plan-F-act-1",
        plan_version: 1,
        rationale: "Keep emergency config active.",
        expires_at: "2026-12-05T01:00:00Z",
      },
      6,
    );

    assert.equal(first, null);
    assert.equal(attempt, 1, "Must be strictly single-attempt (zero auto-retry)");
    assert.equal(stateChangedCount, 0);
    assert.equal(controller.getState().approvalError?.error, "SOURCE_UNAVAILABLE");

    const preservedKey = controller.getState().lastApprovalIdempotencyKey;
    assert.ok(preservedKey && preservedKey.startsWith("approve-"));

    assert.equal(await controller.retryLastApproval("mock-inc-F", 7), null);
    assert.equal(attempt, 1, "A retry cannot bind an approval to a changed incident version");
    const retried = await controller.retryLastApproval("mock-inc-F", 6);
    assert.equal(retried?.status, "applied");
    assert.equal(attempt, 2);
    assert.equal(keys[0], keys[1], "Manual retry must reuse exact same Idempotency-Key");
    assert.deepEqual(expiries, ["2026-12-05T01:00:00Z", "2026-12-05T01:00:00Z"]);
    assert.equal(stateChangedCount, 1);
    assert.equal(controller.getState().lastApprovalIdempotencyKey, null);

    controller.dispose();
  });

  it("blocks empty rationale without calling backend", async () => {
    let called = false;
    const client = createStubLiveClient({
      submitApproval: async () => {
        called = true;
        return { command_id: "cmd-1", status: "applied" };
      },
    });
    const controller = new RecoveryController(client, "live", "mock-inc-F");
    const result = await controller.submitApproval(
      "mock-inc-F",
      {
        decision: "approve",
        action_digest: "sha256:mock-plan-F-act-1",
        plan_version: 1,
        rationale: "   ",
      },
      6,
    );
    assert.equal(result, null);
    assert.equal(called, false);
    assert.equal(controller.getState().approvalError?.error, "RATIONALE_REQUIRED");
    controller.dispose();
  });
});

describe("F7 RecoveryController.executeAction & Scenario F 409 refusal", () => {
  it("converts Scenario F 409 RECENT_HUMAN_CHANGE into an actionable refusal guide preserving state untouched", async () => {
    const mockClient = new MockDeskApiClient();
    let stateChangedCount = 0;
    const controller = new RecoveryController(mockClient, "mock", "mock-inc-F", {
      onStateChanged: () => {
        stateChangedCount += 1;
      },
    });

    const outcome = await controller.executeAction(
      "mock-inc-F",
      {
        target: "DestinationRule/ledger-service",
        action_digest: "sha256:mock-plan-F-act-1",
        plan_version: 1,
        args: { revision: "mock-chg-F-emg" },
      },
      6,
    );

    assert.equal(outcome, null);
    assert.equal(stateChangedCount, 0);

    const st = controller.getState();
    assert.equal(st.actionError?.error, "RECENT_HUMAN_CHANGE");
    assert.ok(st.actionRefusalGuide !== null);
    assert.equal(st.actionRefusalGuide.code, "RECENT_HUMAN_CHANGE");
    assert.match(st.actionRefusalGuide.whyBlocked, /recent|human|emergency/i);
    assert.match(st.actionRefusalGuide.stateRetained, /unchanged|retained|no configuration|no external effect/i);
    assert.ok(st.actionRefusalGuide.nextSteps.length >= 2);
    assert.equal(st.lastActionRequest?.dry_run, true, "dry_run must default to true");
    assert.ok(st.lastActionIdempotencyKey?.startsWith("action-"));

    // Verify incident in MockDeskApiClient stayed completely untouched at version 6.
    const untouched = await mockClient.getIncident("mock-inc-F");
    assert.equal(untouched.version, 6);
    assert.equal(untouched.lifecycle, "AWAITING_APPROVAL");

    controller.dispose();
  });

  it("defaults dry_run: true, locks duplicate action calls, and reuses Idempotency-Key on retryLastAction", async () => {
    const captured: Array<{ req: ActionRequest; key: string }> = [];
    let attempt = 0;

    const client = createStubLiveClient({
      executeAction: async (_id, req, _ifMatch, key) => {
        attempt += 1;
        captured.push({ req, key });
        if (attempt === 1) {
          throw new ApiError({
            status: 409,
            code: "SYNC_WINDOW",
            message: "Sync window active.",
            detail: "Controller sync in progress.",
          });
        }
        return { command_id: `cmd-${key}`, status: "applied", version: 7 };
      },
    });

    const controller = new RecoveryController(client, "live", "mock-inc-F");
    const first = await controller.executeAction(
      "mock-inc-F",
      {
        target: "DestinationRule/ledger-service",
        action_digest: "sha256:mock-plan-F-act-1",
        plan_version: 1,
      },
      6,
    );
    assert.equal(first, null);
    assert.equal(captured[0]?.req.dry_run, true);
    assert.equal(controller.getState().actionRefusalGuide?.code, "SYNC_WINDOW");

    const second = await controller.retryLastAction("mock-inc-F", 6);
    assert.equal(second?.status, "applied");
    assert.equal(captured[0]?.key, captured[1]?.key);

    controller.dispose();
  });
});

describe("F7 canCloseIncident & VerificationClosureController", () => {
  it("blocks closure when verification is null or Scenario M (cause removed, symptom persists)", async () => {
    const base = await getScenarioFIncident();

    // Null verification
    const noVerif = canCloseIncident(withVerification(base, null));
    assert.equal(noVerif.allowed, false);
    assert.equal(noVerif.verifiedRef, null);
    assert.match(noVerif.reason, /verification/i);

    // Scenario M: cause_removed=true, symptom_resolved=false, disposition="hold"
    const scenarioM = withVerification(base, {
      id: "ver-M-1",
      action_ref: "act-M-1",
      cause_removed: true,
      symptom_resolved: false,
      hold_start: "2026-12-02T20:06:00Z",
      hold_end: "2026-12-02T20:11:00Z",
      coverage: 1.0,
      sli_refs: ["sli-M-post"],
      remaining_gap: "Downstream error rate still 8.4% after config revert",
      disposition: "hold",
    });
    const mResult = canCloseIncident(scenarioM);
    assert.equal(mResult.allowed, false);
    assert.equal(mResult.verifiedRef, null);
    assert.equal(
      mResult.reason,
      "Cause removed, but customer symptom persists — incident must remain held; do not close or loop revert.",
    );

    // Incomplete null verdict
    const unknownVerdict = withVerification(base, {
      id: "ver-U-1",
      action_ref: "act-U-1",
      cause_removed: true,
      symptom_resolved: null,
      hold_start: "2026-12-02T20:06:00Z",
      hold_end: null,
      coverage: null,
      sli_refs: [],
      disposition: "unknown",
    });
    assert.equal(canCloseIncident(unknownVerdict).allowed, false);

    // Non-passing disposition even if booleans are true
    const holdDisposition = withVerification(base, {
      id: "ver-H-1",
      action_ref: "act-H-1",
      cause_removed: true,
      symptom_resolved: true,
      hold_start: "2026-12-02T20:06:00Z",
      hold_end: "2026-12-02T20:11:00Z",
      coverage: 0.7,
      sli_refs: ["sli-1"],
      disposition: "hold",
    });
    assert.equal(canCloseIncident(holdDisposition).allowed, false);

    // Passing dual-verdict verification permits closure
    const passing = withVerification(base, {
      id: "ver-pass-1",
      action_ref: "act-pass-1",
      cause_removed: true,
      symptom_resolved: true,
      hold_start: "2026-12-02T20:06:00Z",
      hold_end: "2026-12-02T20:11:00Z",
      coverage: 1.0,
      sli_refs: ["sli-pass-1"],
      disposition: "pass",
    });
    const passResult = canCloseIncident(passing);
    assert.equal(passResult.allowed, true);
    assert.equal(passResult.verifiedRef, "ver-pass-1");
  });

  it("enforces closure gate, sends If-Match & Idempotency-Key, supports same-key manual retry, and reports 501 verification honestly", async () => {
    const base = await getScenarioFIncident();
    const unverified = withVerification(base, null);
    const verified = withVerification(base, {
      id: "ver-pass-42",
      action_ref: "act-42",
      cause_removed: true,
      symptom_resolved: true,
      hold_start: "2026-12-02T20:06:00Z",
      hold_end: "2026-12-02T20:11:00Z",
      coverage: 1.0,
      sli_refs: ["sli-42"],
      disposition: "pass",
    });

    // 1. MockDeskApiClient requestVerification surfaces 501 without fabricating verification.
    const mockClient = new MockDeskApiClient();
    const mockVc = new VerificationClosureController(mockClient, "mock", unverified.incident_id, {
      incident: unverified,
    });
    const verResult = await mockVc.requestVerification(unverified.incident_id, {});
    assert.equal(verResult, null);
    assert.equal(mockVc.getState().verificationResult, null);
    assert.equal(mockVc.getState().verificationError?.error, "ENDPOINT_UNAVAILABLE");
    assert.ok(mockVc.getState().lastVerificationIdempotencyKey?.startsWith("verify-"));
    mockVc.dispose();

    // 2. Closure blocked locally without backend call when verification is missing.
    const closureCalls: Array<{
      incidentId: string;
      payload: Record<string, unknown>;
      ifMatch: number;
      key: string;
    }> = [];
    let attempt = 0;

    const liveClient = createStubLiveClient({
      closeIncident: async (incidentId, payload, ifMatch, key): Promise<IncidentClosure> => {
        attempt += 1;
        closureCalls.push({ incidentId, payload, ifMatch, key });
        if (attempt === 1) {
          throw new ApiError({
            status: 503,
            code: "SOURCE_UNAVAILABLE",
            message: "Store temporarily unavailable.",
            detail: "Retry with same key.",
          });
        }
        return {
          verified_ref: String(payload.verified_ref),
          actor: { subject: "sre-demo", role: "sre_on_call" },
          at: "2026-12-02T20:12:00Z",
          rationale: String(payload.rationale),
          config_version: "slo-v1",
        };
      },
    });

    let stateChanged = 0;
    const vc = new VerificationClosureController(liveClient, "live", unverified.incident_id, {
      incident: unverified,
      onStateChanged: () => {
        stateChanged += 1;
      },
    });

    const blocked = await vc.closeIncident(unverified.incident_id, "Trying to close early", 6);
    assert.equal(blocked, null);
    assert.equal(closureCalls.length, 0, "Blocked closure must not call backend");
    assert.equal(vc.getState().closureError?.error, "VERIFICATION_REQUIRED");
    assert.equal(vc.getState().closureRefusalGuide?.code, "VERIFICATION_REQUIRED");

    // 3. Switch to verified incident -> first attempt fails -> manual retry reuses exact same key.
    vc.setIncident(verified);
    const failedAttempt = await vc.closeIncident(
      verified.incident_id,
      "Cause removed and SLI green for 5m hold window.",
      verified.version,
    );
    assert.equal(failedAttempt, null);
    assert.equal(closureCalls.length, 1);
    assert.equal(stateChanged, 0);
    assert.equal(closureCalls[0]?.ifMatch, verified.version);
    assert.equal(closureCalls[0]?.payload.verified_ref, "ver-pass-42");

    const savedKey = vc.getState().lastClosureIdempotencyKey;
    assert.ok(savedKey?.startsWith("close-"));

    const retried = await vc.retryLastClosure(verified.incident_id, verified.version);
    assert.ok(retried !== null);
    assert.equal(retried.verified_ref, "ver-pass-42");
    assert.equal(closureCalls.length, 2);
    assert.equal(closureCalls[0]?.key, closureCalls[1]?.key);
    assert.equal(stateChanged, 1);
    assert.equal(vc.getState().lastClosureIdempotencyKey, null);

    vc.dispose();
  });
});

describe("F7 context switches abort in-flight requests and discard stale responses", () => {
  it("RecoveryController.setContext aborts in-flight approval and discards late response", async () => {
    const deferred = createDeferred<Outcome>();
    let observedAborted = false;

    const clientA = createStubLiveClient({
      submitApproval: async (_id, _req, _ifMatch, _key, options?: RequestOptions) => {
        options?.signal?.addEventListener("abort", () => {
          observedAborted = true;
        });
        return deferred.promise;
      },
    });
    const clientB = new MockDeskApiClient();

    let stateChanged = 0;
    const controller = new RecoveryController(clientA, "live", "mock-inc-F", {
      onStateChanged: () => {
        stateChanged += 1;
      },
    });

    const pending = controller.submitApproval(
      "mock-inc-F",
      {
        decision: "approve",
        action_digest: "sha256:mock-plan-F-act-1",
        plan_version: 1,
        rationale: "Approving before mode switch.",
      },
      6,
    );

    assert.equal(controller.getState().submittingApproval, true);

    // Switch mode & incident before request resolves.
    controller.setContext(clientB, "mock", "mock-inc-A");
    assert.equal(observedAborted, true, "In-flight approval request should be aborted on context switch");
    assert.equal(controller.getState().submittingApproval, false);
    assert.equal(controller.getState().lastApprovalIdempotencyKey, null);

    // Resolve stale promise from clientA -> must be completely ignored.
    deferred.resolve({ command_id: "stale-cmd", status: "applied", version: 99 });
    const resolved = await pending;
    assert.equal(resolved, null);
    assert.equal(stateChanged, 0);
    assert.equal(controller.getState().lastApprovalOutcome, null);
    assert.equal(controller.getState().approvalSuccessMessage, null);

    controller.dispose();
  });

  it("VerificationClosureController.setContext aborts in-flight closure and discards late response", async () => {
    const base = await getScenarioFIncident();
    const verified = withVerification(base, {
      id: "ver-pass-99",
      action_ref: "act-99",
      cause_removed: true,
      symptom_resolved: true,
      hold_start: "2026-12-02T20:06:00Z",
      hold_end: "2026-12-02T20:11:00Z",
      coverage: 1.0,
      sli_refs: ["sli-99"],
      disposition: "pass",
    });

    const deferred = createDeferred<IncidentClosure>();
    let observedAborted = false;

    const clientA = createStubLiveClient({
      closeIncident: async (_id, _payload, _ifMatch, _key, options?: RequestOptions) => {
        options?.signal?.addEventListener("abort", () => {
          observedAborted = true;
        });
        return deferred.promise;
      },
    });
    const clientB = new MockDeskApiClient();

    let stateChanged = 0;
    const vc = new VerificationClosureController(clientA, "live", verified.incident_id, {
      incident: verified,
      onStateChanged: () => {
        stateChanged += 1;
      },
    });

    const pending = vc.closeIncident(verified, "Verified recovery complete.", verified.version);
    assert.equal(vc.getState().submittingClosure, true);

    vc.setContext(clientB, "mock", "mock-inc-A", null);
    assert.equal(observedAborted, true);
    assert.equal(vc.getState().submittingClosure, false);
    assert.equal(vc.getState().closureResult, null);

    deferred.resolve({
      verified_ref: "ver-pass-99",
      actor: { subject: "sre-demo", role: "sre_on_call" },
      at: "2026-12-02T20:15:00Z",
      rationale: "Stale close",
      config_version: "slo-v1",
    });

    const resolved = await pending;
    assert.equal(resolved, null);
    assert.equal(stateChanged, 0);
    assert.equal(vc.getState().closureResult, null);

    vc.dispose();
  });
});
