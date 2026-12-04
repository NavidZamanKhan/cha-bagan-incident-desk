import test from "node:test";
import assert from "node:assert/strict";

import scenarioAJson from "../../docs/contracts/mocks/scenario_a_incident.json" with { type: "json" };
import scenarioFJson from "../../docs/contracts/mocks/scenario_f_incident.json" with { type: "json" };

import {
  API_ENDPOINT_CATALOG,
  HttpDeskApiClient,
  MockDeskApiClient,
  validateIncidentView,
  type DeskApiClient,
  type EvidenceRef,
  type IncidentView,
  type RequestOptions,
} from "../src/api/index.ts";
import {
  EvidenceLookupController,
  RELATIVE_RANKING_SCORE_LABEL,
  collectConfigDiffs,
  collectIncidentEvidenceRefs,
  filterEvidenceRefs,
  formatRelativeRankingScore,
  getAttributionActionAvailability,
} from "../src/state/evidenceViewModel.ts";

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

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeEvidence(overrides: Partial<EvidenceRef> = {}): EvidenceRef {
  return {
    id: "ev-test-1",
    run_id: "run-live-1",
    kind: "change",
    entity_ref: "DestinationRule/ledger-service",
    source_ref: "git:a41f9c2",
    raw_digest: "sha256:abc123",
    observed_at: "2026-12-02T20:01:00Z",
    adapter: "git_adapter",
    join_method: "exact",
    quality: "measured",
    provenance: "git commit a41f9c2",
    raw: { field: "maxConnections", previous: 200, current: 20 },
    ...overrides,
  };
}

const SCENARIO_A: IncidentView = validateIncidentView(scenarioAJson, "test_scenario_a");
const SCENARIO_F: IncidentView = validateIncidentView(scenarioFJson, "test_scenario_f");

test("1) collectIncidentEvidenceRefs and collectConfigDiffs on approved Scenario A and Scenario F fixtures", () => {
  // Scenario A: exact ordered unique refs, zero fabricated IDs
  const refsA = collectIncidentEvidenceRefs(SCENARIO_A);
  assert.deepEqual(refsA, ["mock-sli-A", "mock-ev-A-chg", "mock-ev-A-met", "mock-ev-A-log"]);

  // Scenario A: exact deduplicated CFG-014 / CFG-014b diffs (200 -> 20, 1024 -> 10)
  assert.ok(SCENARIO_A.attribution?.reason.includes("CFG-014"));
  const diffsA = collectConfigDiffs(SCENARIO_A.attribution);
  assert.equal(diffsA.length, 2);
  assert.deepEqual(diffsA[0], {
    entity: "DestinationRule/ledger-service",
    field: "trafficPolicy.connectionPool.tcp.maxConnections",
    previous: "200",
    current: "20",
    change_ref: "a41f9c2",
    evidence_refs: ["mock-ev-A-chg"],
  });
  assert.deepEqual(diffsA[1], {
    entity: "DestinationRule/ledger-service",
    field: "trafficPolicy.connectionPool.http.http1MaxPendingRequests",
    previous: "1024",
    current: "10",
    change_ref: "a41f9c2",
    evidence_refs: ["mock-ev-A-chg"],
  });

  // Scenario F: deduplicates across sli_refs, findings, support, and plans[].actions[].evidence_refs
  const refsF = collectIncidentEvidenceRefs(SCENARIO_F);
  assert.deepEqual(refsF, ["mock-sli-F", "mock-ev-F-chg"]);

  const diffsF = collectConfigDiffs(SCENARIO_F.attribution);
  assert.equal(diffsF.length, 1);
  assert.deepEqual(diffsF[0], {
    entity: "DestinationRule/ledger-service",
    field: "trafficPolicy.connectionPool.tcp.maxConnections",
    previous: "200",
    current: "20",
    change_ref: "mock-chg-F-emg",
    evidence_refs: ["mock-ev-F-chg"],
  });

  // Null attribution and nullable previous/current diff values preserved verbatim
  assert.deepEqual(collectConfigDiffs(null), []);
  const synthetic = structuredClone(SCENARIO_A);
  assert.ok(synthetic.attribution !== null);
  synthetic.attribution.ranked_candidates.candidates[0]!.against = ["mock-ev-A-contra"];
  synthetic.attribution.findings.push({
    entity: "FeatureFlag/checkout-retry",
    field: "enabled",
    previous: null,
    current: "true",
    change_ref: "flag-rev-9",
    evidence_refs: ["mock-ev-flag-9"],
  });
  const syntheticRefs = collectIncidentEvidenceRefs(synthetic);
  assert.ok(syntheticRefs.includes("mock-ev-A-contra"));
  assert.ok(syntheticRefs.includes("mock-ev-flag-9"));

  const syntheticDiffs = collectConfigDiffs(synthetic.attribution);
  assert.equal(syntheticDiffs.length, 3);
  assert.equal(syntheticDiffs[2]?.previous, null);
  assert.equal(syntheticDiffs[2]?.current, "true");
});

test("2) formatRelativeRankingScore renders plain score (never '%') and 'Unknown' for null/undefined", () => {
  assert.equal(formatRelativeRankingScore(0.96), "0.96");
  assert.equal(formatRelativeRankingScore(0.95), "0.95");
  assert.equal(formatRelativeRankingScore(0), "0.00");
  assert.equal(formatRelativeRankingScore(1), "1.00");
  assert.equal(formatRelativeRankingScore(0.5), "0.50");

  for (const sample of [0, 0.25, 0.96, 1]) {
    const formatted = formatRelativeRankingScore(sample);
    assert.equal(formatted.includes("%"), false, `must never contain '%': ${formatted}`);
  }

  assert.equal(formatRelativeRankingScore(null), "Unknown");
  assert.equal(formatRelativeRankingScore(undefined), "Unknown");
  assert.equal(formatRelativeRankingScore(Number.NaN), "Unknown");
  assert.equal(formatRelativeRankingScore(Number.POSITIVE_INFINITY), "Unknown");
  assert.ok(RELATIVE_RANKING_SCORE_LABEL.toLowerCase().includes("relative ranking score"));
  assert.ok(RELATIVE_RANKING_SCORE_LABEL.toLowerCase().includes("not a calibrated probability"));
});

test("3) getAttributionActionAvailability reports unavailable with backend catalog reason for pending_backend", () => {
  assert.equal(API_ENDPOINT_CATALOG.attribution.status, "pending_backend");

  const liveAvailability = getAttributionActionAvailability("live");
  assert.equal(liveAvailability.available, false);
  assert.equal(liveAvailability.status, "pending_backend");
  assert.ok(liveAvailability.reason.includes("POST /api/v1/incidents/{id}/attribution"));
  assert.ok(liveAvailability.reason.includes(API_ENDPOINT_CATALOG.attribution.note));

  const mockAvailability = getAttributionActionAvailability("mock");
  assert.equal(mockAvailability.available, false);
  assert.equal(mockAvailability.status, "pending_backend");
  assert.ok(mockAvailability.reason.includes("POST /api/v1/incidents/{id}/attribution"));
  assert.ok(mockAvailability.reason.includes(API_ENDPOINT_CATALOG.attribution.note));
});

test("4) filterEvidenceRefs filters case-insensitively without mutating source list", () => {
  const source = ["mock-sli-A", "mock-ev-A-chg", "mock-ev-A-met", "mock-ev-A-log"];
  assert.deepEqual(filterEvidenceRefs(source, ""), source);
  assert.deepEqual(filterEvidenceRefs(source, "  CHG "), ["mock-ev-A-chg"]);
  assert.deepEqual(filterEvidenceRefs(source, "mock-ev-a"), [
    "mock-ev-A-chg",
    "mock-ev-A-met",
    "mock-ev-A-log",
  ]);
  assert.deepEqual(filterEvidenceRefs(source, "does-not-exist"), []);
  assert.equal(source.length, 4);
});

test("5) EvidenceLookupController fetches and caches mock evidence via MockDeskApiClient", async () => {
  const mock = new MockDeskApiClient();
  let getEvidenceCalls = 0;
  const wrappedClient: DeskApiClient = {
    ...mock,
    mode: "mock",
    async getEvidence(ref: string, options?: RequestOptions): Promise<EvidenceRef> {
      getEvidenceCalls += 1;
      return mock.getEvidence(ref, options);
    },
  };

  const controller = new EvidenceLookupController(wrappedClient, "mock", SCENARIO_A.incident_id);
  try {
    const chg = await controller.inspectRef("mock-ev-A-chg");
    assert.ok(chg !== null);
    assert.equal(chg.id, "mock-ev-A-chg");
    assert.equal(chg.kind, "change");
    assert.equal(getEvidenceCalls, 1);

    const met = await controller.inspectRef("mock-ev-A-met");
    assert.ok(met !== null);
    assert.equal(met.id, "mock-ev-A-met");
    assert.equal(met.kind, "metric");
    assert.equal(getEvidenceCalls, 2);

    // Re-selecting cached ref returns cached data without redundant fetch
    const cachedChg = await controller.inspectRef("mock-ev-A-chg");
    assert.equal(cachedChg?.id, "mock-ev-A-chg");
    assert.equal(getEvidenceCalls, 2);
    assert.equal(controller.getState().selectedRef, "mock-ev-A-chg");

    // Calling setContext with identical client/mode/incidentId preserves cached state
    controller.setContext(wrappedClient, "mock", SCENARIO_A.incident_id);
    assert.equal(controller.getState().selectedRef, "mock-ev-A-chg");
    assert.equal(controller.getActiveEntry()?.data?.id, "mock-ev-A-chg");

    // Force refresh dispatches a fresh request
    await controller.inspectRef("mock-ev-A-chg", { force: true });
    assert.equal(getEvidenceCalls, 3);
  } finally {
    controller.dispose();
  }
});

test("6) EvidenceLookupController rejects stale responses after rapid ref switch and incident switch", async () => {
  const refADeferred = createDeferred<EvidenceRef>();
  const refBDeferred = createDeferred<EvidenceRef>();
  const signalsByRef = new Map<string, AbortSignal | undefined>();

  const mockBase = new MockDeskApiClient();
  const slowClient: DeskApiClient = {
    ...mockBase,
    mode: "live",
    async getEvidence(ref: string, options?: RequestOptions): Promise<EvidenceRef> {
      signalsByRef.set(ref, options?.signal);
      if (ref === "ev-slow-A") {
        // Deliberately ignore AbortSignal to verify monotonic requestSeq rejects late responses
        return refADeferred.promise;
      }
      if (ref === "ev-fast-B") {
        return refBDeferred.promise;
      }
      return makeEvidence({ id: ref });
    },
  };

  const controller = new EvidenceLookupController(slowClient, "live", "inc-1");
  try {
    const pA = controller.inspectRef("ev-slow-A");
    const pB = controller.inspectRef("ev-fast-B");

    // Switching to ev-fast-B must abort ev-slow-A's per-ref AbortController
    assert.equal(signalsByRef.get("ev-slow-A")?.aborted, true);
    assert.equal(signalsByRef.get("ev-fast-B")?.aborted, false);
    assert.equal(controller.getState().selectedRef, "ev-fast-B");

    // Resolve B first, then resolve stale A late
    refBDeferred.resolve(makeEvidence({ id: "ev-fast-B", kind: "metric" }));
    const resB = await pB;
    assert.equal(resB?.id, "ev-fast-B");

    refADeferred.resolve(makeEvidence({ id: "ev-slow-A", kind: "log" }));
    const resA = await pA;
    assert.equal(resA, null, "stale response for superseded ref must be discarded");
    assert.equal(controller.getState().selectedRef, "ev-fast-B");
    assert.equal(controller.getEntry("ev-slow-A"), null);
    assert.equal(controller.getActiveEntry()?.data?.id, "ev-fast-B");

    // Now test incident switch aborting and discarding in-flight request
    const inc1Deferred = createDeferred<EvidenceRef>();
    let inc1Signal: AbortSignal | undefined;
    const switchClient: DeskApiClient = {
      ...mockBase,
      mode: "live",
      async getEvidence(_ref: string, options?: RequestOptions): Promise<EvidenceRef> {
        inc1Signal = options?.signal;
        return inc1Deferred.promise;
      },
    };
    controller.setContext(switchClient, "live", "inc-1");
    const pendingInc1 = controller.inspectRef("ev-inc-1");
    assert.equal(inc1Signal?.aborted, false);

    // Switch to inc-2 while inc-1 fetch is in flight
    controller.setContext(switchClient, "live", "inc-2");
    assert.equal(inc1Signal?.aborted, true);
    assert.equal(controller.getIncidentId(), "inc-2");
    assert.equal(controller.getState().selectedRef, null);
    assert.deepEqual(controller.getState().entries, {});

    // Late resolution from inc-1 must be discarded by contextEpoch
    inc1Deferred.resolve(makeEvidence({ id: "ev-inc-1" }));
    const staleInc1Result = await pendingInc1;
    assert.equal(staleInc1Result, null);
    assert.equal(controller.getEntry("ev-inc-1"), null);
    assert.equal(controller.getState().selectedRef, null);
  } finally {
    controller.dispose();
  }
});

test("7) EvidenceLookupController rejects stale responses across live <-> mock mode switch and preserves live errors without fallback", async () => {
  const liveDeferred = createDeferred<EvidenceRef>();
  let liveSignal: AbortSignal | undefined;
  const mockBase = new MockDeskApiClient();

  const slowLiveClient: DeskApiClient = {
    ...mockBase,
    mode: "live",
    async getEvidence(_ref: string, options?: RequestOptions): Promise<EvidenceRef> {
      liveSignal = options?.signal;
      return liveDeferred.promise;
    },
  };

  const controller = new EvidenceLookupController(slowLiveClient, "live", SCENARIO_A.incident_id);
  try {
    const pendingLive = controller.inspectRef("mock-ev-A-chg");
    assert.equal(liveSignal?.aborted, false);

    // Switch live -> mock while live request is in flight
    controller.setContext(mockBase, "mock", SCENARIO_A.incident_id);
    assert.equal(liveSignal?.aborted, true);
    assert.equal(controller.getMode(), "mock");
    assert.equal(controller.getState().selectedRef, null);

    // Late live response must be discarded after mode switch
    liveDeferred.resolve(makeEvidence({ id: "mock-ev-A-chg", adapter: "stale_live_adapter" }));
    const staleResult = await pendingLive;
    assert.equal(staleResult, null);
    assert.equal(controller.getEntry("mock-ev-A-chg"), null);

    // Switch mock -> live with HttpDeskApiClient returning 404 and 503 errors: never falls back to mock
    const liveErrorClient = new HttpDeskApiClient({
      baseUrl: "http://127.0.0.1:8000",
      fetchImpl: async (input) => {
        const url = String(input);
        if (url.includes("missing-ref")) {
          return jsonResponse(
            {
              error: "UNKNOWN_ENTITY",
              message: "Evidence reference not found.",
              detail: "No evidence record for ref missing-ref.",
            },
            404,
          );
        }
        return jsonResponse(
          {
            error: "SOURCE_UNAVAILABLE",
            message: "Telemetry backend unavailable.",
            detail: "Evidence store returned 503.",
          },
          503,
        );
      },
    });

    controller.setContext(liveErrorClient, "live", SCENARIO_A.incident_id);
    const missingResult = await controller.inspectRef("missing-ref");
    assert.equal(missingResult, null);
    const missingEntry = controller.getActiveEntry();
    assert.ok(missingEntry !== null);
    assert.equal(missingEntry.loading, false);
    assert.equal(missingEntry.data, null);
    assert.equal(missingEntry.error?.error, "UNKNOWN_ENTITY");
    assert.equal(missingEntry.error?.detail, "No evidence record for ref missing-ref.");

    const outageResult = await controller.inspectRef("outage-ref");
    assert.equal(outageResult, null);
    const outageEntry = controller.getActiveEntry();
    assert.ok(outageEntry !== null);
    assert.equal(outageEntry.loading, false);
    assert.equal(outageEntry.data, null);
    assert.equal(outageEntry.error?.error, "SOURCE_UNAVAILABLE");
    assert.equal(outageEntry.error?.detail, "Evidence store returned 503.");
  } finally {
    controller.dispose();
  }
});
