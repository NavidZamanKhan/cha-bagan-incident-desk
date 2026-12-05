import test from "node:test";
import assert from "node:assert/strict";

import scenarioAJson from "../../docs/contracts/mocks/scenario_a_incident.json" with { type: "json" };
import scenarioFRefusalJson from "../../docs/contracts/mocks/scenario_f_refusal_409.json" with { type: "json" };

import {
  API_ENDPOINT_CATALOG,
  ApiError,
  HttpDeskApiClient,
  MockDeskApiClient,
  createDeskApiClient,
  createPoller,
  generateIdempotencyKey,
  parseErrorBody,
  resolveDefaultApiMode,
} from "../src/api/index.ts";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

test("generative brief and learning correction use the live wire shapes", async () => {
  const brief = {
    incident_id: "inc-1", run_id: "run-1", provenance: "synthetic_generated",
    generated_by: "deterministic", as_of: "2026-12-05T02:00:00Z", version: 4,
    problem: "Requests failed", impact: "Measured impact", cause: "Attribution unavailable",
    next_action: "Review evidence", uncertainty: ["Trace missing"], evidence_refs: ["ev-1"],
  };
  const correction = {
    id: "corr-1", reviewer: "operator", rationale: "Check the missing trace", version: 5,
    valid_from: brief.as_of, before: { ref: "before" }, after: { ref: "after" },
    scope: { environment: "synthetic-generated" }, evidence_refs: ["ev-1"],
    feature_signature: "evidence-review", supersedes: null,
  };
  const live = new HttpDeskApiClient({ fetchImpl: async (url, init) => {
    if (String(url).endsWith("/brief")) return jsonResponse(brief);
    assert.ok(String(url).endsWith("/incidents/inc-1/learning/corrections"));
    assert.equal(init?.method, "POST");
    assert.equal(new Headers(init?.headers).get("If-Match"), "4");
    assert.equal(new Headers(init?.headers).get("Idempotency-Key"), "corr-key");
    return jsonResponse(correction, 201);
  } });
  assert.equal((await live.getIncidentBrief("inc-1")).problem, brief.problem);
  const request = { before_ref: "before", after_ref: "after", rationale: correction.rationale,
    evidence_refs: correction.evidence_refs };
  assert.deepEqual(await live.submitCorrection("inc-1", request, 4, "corr-key"), correction);
  const invalid = new HttpDeskApiClient({ fetchImpl: async () => jsonResponse({ ...brief, problem: {} }) });
  await assert.rejects(() => invalid.getIncidentBrief("inc-1"), (error) =>
    error instanceof ApiError && error.detail.includes("incident_brief.problem"));
});

test("live action previews never reach the side-effecting admission route", async () => {
  let requests = 0;
  const live = new HttpDeskApiClient({ fetchImpl: async () => {
    requests += 1;
    return jsonResponse({});
  } });
  await assert.rejects(
    live.executeAction("inc-preview", { target: "ledger", action_digest: "sha256:preview", plan_version: 1, dry_run: true }, 3, "preview-key"),
    (error: unknown) => error instanceof ApiError && error.endpointUnavailable,
  );
  assert.equal(requests, 0);
});

test("mock client reuses approved JSON fixtures verbatim, preserves nulls, and deep-clones", async () => {
  const mock = new MockDeskApiClient();
  assert.equal(mock.mode, "mock");

  const page = await mock.listIncidents();
  assert.equal(page.items.length, 2);

  const incA = await mock.getIncident("mock-inc-A");
  assert.equal(incA.incident_id, scenarioAJson.incident_id);
  assert.equal(incA.severity, "SEV-1");
  assert.equal(incA.sli_summary?.tiers[0]?.good_long, null);
  assert.equal(incA.sli_summary?.tiers[0]?.page_decision, null);
  assert.equal(incA.budget?.spent, null);

  // Mutating returned object must NOT mutate internal fixture state
  incA.gaps.push("MUTATED_BY_UI");
  const incAAgain = await mock.getIncident("mock-inc-A");
  assert.deepEqual(incAAgain.gaps, ["LONG_WINDOW_MISSING"]);

  // Scenario B suppressed observation preserved without incident_id
  const suppressed = await mock.getSuppressedObservation("mock-B");
  assert.equal(suppressed.incident_id, null);
  assert.equal(suppressed.decision, "NO_FAST_PAGE");
  assert.equal(suppressed.sli.bad, 18);

  // Scenario F exact 409 RECENT_HUMAN_CHANGE refusal preserved
  await assert.rejects(
    () =>
      mock.executeAction(
        "mock-inc-F",
        { target: "DestinationRule/ledger-service", action_digest: "sha256:x", plan_version: 1 },
        6,
        "idem-f-1",
      ),
    (err: unknown) => {
      assert.ok(err instanceof ApiError);
      assert.equal(err.status, scenarioFRefusalJson.http_status);
      assert.equal(err.code, scenarioFRefusalJson.error_body.error);
      assert.equal(err.message, scenarioFRefusalJson.error_body.message);
      assert.equal(err.detail, scenarioFRefusalJson.error_body.detail);
      return true;
    },
  );

  // Stale If-Match rejected with 409 STALE_VERSION; same key replays safely
  const ks = await mock.getKillSwitch();
  assert.equal(ks.kill_enabled, true);
  await assert.rejects(
    () => mock.setKillSwitch({ enabled: false }, ks.version + 99, "idem-ks-stale"),
    (err: unknown) => err instanceof ApiError && err.status === 409 && err.code === "STALE_VERSION",
  );
  const okKs = await mock.setKillSwitch({ enabled: false }, ks.version, "idem-ks-1");
  assert.equal(okKs.status, "applied");
  const replayedKs = await mock.setKillSwitch({ enabled: false }, ks.version, "idem-ks-1");
  assert.equal(replayedKs.replayed, true);
});

test("runtime validators reject invalid backend response payloads instead of trusting TS casts", async () => {
  const invalidPayloads: Array<{ path: string; body: unknown; call: (c: HttpDeskApiClient) => Promise<unknown> }> = [
    {
      path: "/api/v1/platform",
      body: { status: "ok", durable_store: "yes-not-boolean", telemetry_mode: "live", kill_switch_enabled: false, alerts: [] },
      call: (c) => c.getPlatformHealth(),
    },
    {
      path: "/api/v1/incidents/inc-1",
      body: { ...scenarioAJson, lifecycle: "INVENTED_STATE" },
      call: (c) => c.getIncident("inc-1"),
    },
    {
      path: "/api/v1/controls/kill-switch",
      body: { kill_enabled: true, version: -3 },
      call: (c) => c.getKillSwitch(),
    },
  ];

  for (const item of invalidPayloads) {
    const client = new HttpDeskApiClient({
      baseUrl: "http://localhost:8000",
      fetchImpl: async () => jsonResponse(item.body, 200),
    });
    await assert.rejects(
      () => item.call(client),
      (err: unknown) => err instanceof ApiError && err.code === "INVALID_RESPONSE_SCHEMA",
    );
  }

  // Malformed JSON on 200 OK rejected explicitly
  const badJsonClient = new HttpDeskApiClient({
    fetchImpl: async () =>
      new Response("{truncated json", {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
  });
  await assert.rejects(
    () => badJsonClient.getLivez(),
    (err: unknown) => err instanceof ApiError && err.code === "INVALID_RESPONSE_JSON",
  );
});

test("live mode never falls back to mock, never auto-retries mutations, and preserves headers", async () => {
  let fetchCalls = 0;
  let capturedInit: RequestInit | undefined;
  let capturedUrl = "";

  const failingClient = new HttpDeskApiClient({
    baseUrl: "http://localhost:8000/",
    fetchImpl: async (input, init) => {
      fetchCalls += 1;
      capturedUrl = String(input);
      capturedInit = init;
      return jsonResponse(
        {
          error: "FORBIDDEN",
          message: "Trusted actor required",
          detail: "No verified server-side actor was supplied",
        },
        403,
      );
    },
  });

  assert.equal(failingClient.mode, "live");
  const key = generateIdempotencyKey("approve");

  await assert.rejects(
    () =>
      failingClient.submitApproval(
        "inc-1",
        { decision: "approve", action_digest: "sha256:abc", plan_version: 1, rationale: "ok" },
        4,
        key,
      ),
    (err: unknown) => {
      assert.ok(err instanceof ApiError);
      assert.equal(err.status, 403);
      assert.equal(err.code, "FORBIDDEN");
      return true;
    },
  );

  // Strictly ONE fetch call (zero automatic mutation retries), exact headers, no forged actor headers
  assert.equal(fetchCalls, 1);
  assert.equal(capturedUrl, "http://localhost:8000/api/v1/incidents/inc-1/approvals");
  const headers = capturedInit?.headers as Record<string, string>;
  assert.equal(headers["If-Match"], "4");
  assert.equal(headers["Idempotency-Key"], key);
  assert.equal("X-Actor" in headers, false);
  assert.equal("X-Role" in headers, false);

  // Blank idempotency key rejected before network dispatch
  await assert.rejects(
    () => failingClient.setKillSwitch({ enabled: true }, 1, "   "),
    (err: unknown) => err instanceof ApiError && err.code === "INVALID_IDEMPOTENCY_KEY",
  );
  assert.equal(fetchCalls, 1);

  // Network outage in live mode throws NETWORK_ERROR — NEVER returns mock data
  const offlineClient = new HttpDeskApiClient({
    fetchImpl: async () => {
      throw new TypeError("Failed to fetch");
    },
  });
  await assert.rejects(
    () => offlineClient.listIncidents(),
    (err: unknown) => err instanceof ApiError && err.status === 0 && err.code === "NETWORK_ERROR",
  );
});

test("live mode clearly distinguishes unavailable endpoints and supports request cancellation", async () => {
  assert.equal(API_ENDPOINT_CATALOG.platform.status, "implemented");
  assert.equal(API_ENDPOINT_CATALOG.review.status, "implemented");

  // A route-level 404 from an older backend surfaces ENDPOINT_UNAVAILABLE without fabricating 200
  const pendingClient = new HttpDeskApiClient({
    fetchImpl: async () => jsonResponse({ detail: "Not Found" }, 404),
  });
  await assert.rejects(
    () => pendingClient.getReview("inc-1"),
    (err: unknown) =>
      err instanceof ApiError &&
      err.status === 404 &&
      err.code === "ENDPOINT_UNAVAILABLE" &&
      err.endpointUnavailable === true,
  );

  // 503 SOURCE_UNAVAILABLE on /investigate marks endpointUnavailable=true
  const unavailAgentClient = new HttpDeskApiClient({
    fetchImpl: async () =>
      jsonResponse(
        {
          error: "SOURCE_UNAVAILABLE",
          message: "AgentLoop unavailable",
          detail: "Bounded AgentLoop runner is not configured in this runtime",
        },
        503,
      ),
  });
  await assert.rejects(
    () => unavailAgentClient.investigateIncident("inc-1"),
    (err: unknown) =>
      err instanceof ApiError &&
      err.status === 503 &&
      err.code === "SOURCE_UNAVAILABLE" &&
      err.endpointUnavailable === true,
  );

  // Caller AbortSignal cancels in-flight request cleanly (mode switch safety)
  const controller = new AbortController();
  const slowClient = new HttpDeskApiClient({
    fetchImpl: async (_url, init) =>
      new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(new DOMException("Aborted", "AbortError"));
        });
      }),
  });
  const pending = slowClient.getPlatformHealth({ signal: controller.signal });
  controller.abort();
  await assert.rejects(
    () => pending,
    (err: unknown) => err instanceof ApiError && err.aborted === true && err.code === "REQUEST_ABORTED",
  );
});

test("parseErrorBody, mode factory, and non-overlapping poller behave deterministically", async () => {
  const err502 = parseErrorBody("<html>Bad Gateway</html>", 502);
  assert.equal(err502.error, "HTTP_502");
  assert.match(err502.detail, /Bad Gateway/);

  assert.equal(resolveDefaultApiMode(undefined), "mock");
  assert.equal(resolveDefaultApiMode("live"), "live");
  assert.equal(createDeskApiClient("mock").mode, "mock");
  assert.equal(createDeskApiClient("live").mode, "live");

  // Poller never overlaps slow async ticks and stops cleanly
  let active = 0;
  let maxConcurrent = 0;
  let ticks = 0;
  const poller = createPoller(
    async () => {
      active += 1;
      maxConcurrent = Math.max(maxConcurrent, active);
      ticks += 1;
      await new Promise((r) => setTimeout(r, 25));
      active -= 1;
      if (ticks >= 2) {
        poller.stop();
      }
    },
    10,
  );
  poller.start();
  await new Promise((r) => setTimeout(r, 120));
  assert.equal(poller.isRunning(), false);
  assert.equal(maxConcurrent, 1);
  assert.ok(ticks >= 2);
});
