import test from "node:test";
import assert from "node:assert/strict";

import scenarioAJson from "../../docs/contracts/mocks/scenario_a_incident.json" with { type: "json" };
import scenarioFJson from "../../docs/contracts/mocks/scenario_f_incident.json" with { type: "json" };

import type { IncidentView, Scope } from "../src/api/index.ts";
import {
  buildTopologyGraph,
  formatPageDecision,
  formatRatioOrUnknown,
  formatWindowSeconds,
} from "../src/state/sliViewModel.ts";

const scenarioA = scenarioAJson as unknown as IncidentView;
const scenarioF = scenarioFJson as unknown as IncidentView;

test("a) formatWindowSeconds formats standard SLI and error-budget horizons cleanly", () => {
  assert.equal(formatWindowSeconds(300), "5m");
  assert.equal(formatWindowSeconds(3600), "1h");
  assert.equal(formatWindowSeconds(21600), "6h");
  assert.equal(formatWindowSeconds(2592000), "30d");
  assert.equal(formatWindowSeconds(0), "0s");
  assert.equal(formatWindowSeconds(45), "45s");
  assert.equal(formatWindowSeconds(90), "1m 30s");
  assert.equal(formatWindowSeconds(5400), "1h 30m");
  assert.equal(formatWindowSeconds(null), "Unknown");
  assert.equal(formatWindowSeconds(undefined), "Unknown");
  assert.equal(formatWindowSeconds(-5), "Unknown");
  assert.equal(formatWindowSeconds(Number.NaN), "Unknown");
});

test("b) formatPageDecision preserves strict true/false/null semantics without coercing null to false", () => {
  assert.deepEqual(formatPageDecision(true), {
    label: "Page",
    tone: "critical",
  });
  assert.deepEqual(formatPageDecision(false), {
    label: "No Page",
    tone: "success",
  });
  assert.deepEqual(formatPageDecision(null), {
    label: "Unknown",
    tone: "neutral",
  });
  assert.deepEqual(formatPageDecision(undefined), {
    label: "Unknown",
    tone: "neutral",
  });
});

test("c) Scenario A null long-window SLI fields, page_decision, and budget fields render as 'Unknown' (never '0' or 'No Page')", () => {
  const sli = scenarioA.sli_summary;
  assert.ok(sli !== null && sli !== undefined);
  assert.equal(sli.tiers.length, 1);

  const tier = sli.tiers[0];
  assert.equal(formatWindowSeconds(tier.short_window_s), "5m");
  assert.equal(formatWindowSeconds(tier.long_window_s), "1h");

  // Short-window backend values preserved verbatim
  assert.equal(formatRatioOrUnknown(tier.good_short), "25740");
  assert.equal(formatRatioOrUnknown(tier.bad_short), "4260");
  assert.equal(formatRatioOrUnknown(tier.total_short), "30000");
  assert.equal(formatRatioOrUnknown(tier.burn_short, "x"), "142x");
  assert.equal(formatRatioOrUnknown(tier.threshold, "x"), "14.4x");

  // Long-window nulls MUST stay "Unknown", NEVER "0"
  assert.equal(tier.good_long, null);
  assert.equal(tier.bad_long, null);
  assert.equal(tier.total_long, null);
  assert.equal(tier.burn_long, null);
  assert.equal(formatRatioOrUnknown(tier.good_long), "Unknown");
  assert.equal(formatRatioOrUnknown(tier.bad_long), "Unknown");
  assert.equal(formatRatioOrUnknown(tier.total_long), "Unknown");
  assert.equal(formatRatioOrUnknown(tier.burn_long), "Unknown");
  assert.equal(formatRatioOrUnknown(tier.burn_long, "x"), "Unknown");

  // page_decision: null -> "Unknown" (never "No Page")
  assert.equal(tier.page_decision, null);
  assert.deepEqual(formatPageDecision(tier.page_decision), {
    label: "Unknown",
    tone: "neutral",
  });

  // Error budget spent/remaining nulls MUST stay "Unknown" (never "0"), while 0 stays "0"
  assert.equal(formatWindowSeconds(scenarioA.budget?.horizon_s), "30d");
  assert.equal(formatRatioOrUnknown(scenarioA.budget?.allowance), "0.001");
  assert.equal(formatRatioOrUnknown(scenarioA.budget?.spent), "Unknown");
  assert.equal(formatRatioOrUnknown(scenarioA.budget?.remaining), "Unknown");
  assert.equal(formatRatioOrUnknown(0), "0");

  // Impact merchant_count null stays "Unknown"
  assert.equal(formatRatioOrUnknown(scenarioA.impact?.merchant_count), "Unknown");
  assert.equal(formatRatioOrUnknown(scenarioA.impact?.users_failed_requests), "4260");
});

test("d) Scenario A topology separates observed scope relationships from inferred attribution targets", () => {
  const graph = buildTopologyGraph(
    scenarioA.scope,
    scenarioA.attribution,
    scenarioA.plans,
    scenarioA.degraded_sources,
  );

  assert.deepEqual(graph.affectedRoutes, ["/v1/payments/authorize"]);

  const observedNodes = graph.nodes.filter((n) => n.provenance === "observed");
  const inferredNodes = graph.nodes.filter((n) => n.provenance === "inferred");

  assert.deepEqual(
    observedNodes.map((n) => ({ label: n.label, kind: n.kind, sourceLabel: n.sourceLabel })),
    [
      { label: "/v1/payments/authorize", kind: "route", sourceLabel: "scope" },
      { label: "ledger-service", kind: "service", sourceLabel: "scope" },
      { label: "prod-sylhet-1", kind: "infrastructure", sourceLabel: "scope" },
    ],
  );

  // Duplicate findings pointing to DestinationRule/ledger-service are deduplicated into one inferred node
  assert.deepEqual(
    inferredNodes.map((n) => ({ label: n.label, kind: n.kind, sourceLabel: n.sourceLabel })),
    [
      {
        label: "DestinationRule/ledger-service",
        kind: "target",
        sourceLabel: "attribution",
      },
    ],
  );

  // Observed edges: route -> service, service -> cluster
  const observedEdges = graph.edges.filter((e) => e.provenance === "observed");
  assert.equal(observedEdges.length, 2);
  assert.ok(
    observedEdges.some(
      (e) =>
        e.fromId === "route:/v1/payments/authorize" &&
        e.toId === "service:ledger-service" &&
        e.relation === "observed_route_target",
    ),
  );
  assert.ok(
    observedEdges.some(
      (e) =>
        e.fromId === "service:ledger-service" &&
        e.toId === "cluster:prod-sylhet-1" &&
        e.relation === "observed_cluster_member",
    ),
  );

  // Inferred edge: service -> DestinationRule/ledger-service (deduplicated across findings/candidates)
  const inferredEdges = graph.edges.filter((e) => e.provenance === "inferred");
  assert.equal(inferredEdges.length, 1);
  assert.equal(inferredEdges[0]?.fromId, "service:ledger-service");
  assert.equal(inferredEdges[0]?.toId, "target:DestinationRule/ledger-service");
  assert.equal(inferredEdges[0]?.relation, "inferred_attribution_target");
  assert.match(inferredEdges[0]?.evidenceNote ?? "", /attribution/i);
});

test("e) Scenario F topology captures observed cluster membership and inferred attribution + recovery plan targets without fabricating routes", () => {
  const graph = buildTopologyGraph(
    scenarioF.scope,
    scenarioF.attribution,
    scenarioF.plans,
    ["telemetry:ledger-service"],
  );

  // Scenario F has route: null -> zero fabricated routes
  assert.deepEqual(graph.affectedRoutes, []);
  assert.equal(
    graph.nodes.some((n) => n.kind === "route"),
    false,
  );

  // Degraded source marks matching entity node degraded=true
  const serviceNode = graph.nodes.find((n) => n.id === "service:ledger-service");
  assert.equal(serviceNode?.provenance, "observed");
  assert.equal(serviceNode?.degraded, true);

  const clusterNode = graph.nodes.find((n) => n.id === "cluster:prod-sylhet-1");
  assert.equal(clusterNode?.provenance, "observed");
  assert.equal(clusterNode?.degraded, false);

  // DestinationRule/ledger-service appears in BOTH attribution and plans -> single deduplicated node, two provenance-tagged edges
  const targetNodes = graph.nodes.filter((n) => n.provenance === "inferred");
  assert.equal(targetNodes.length, 1);
  assert.equal(targetNodes[0]?.label, "DestinationRule/ledger-service");
  assert.equal(targetNodes[0]?.sourceLabel, "attribution, recovery_plan");

  const inferredEdges = graph.edges.filter((e) => e.provenance === "inferred");
  assert.equal(inferredEdges.length, 2);
  assert.ok(
    inferredEdges.some(
      (e) =>
        e.relation === "inferred_attribution_target" &&
        /attribution/i.test(e.evidenceNote),
    ),
  );
  assert.ok(
    inferredEdges.some(
      (e) =>
        e.relation === "inferred_plan_target" &&
        /recovery plan/i.test(e.evidenceNote),
    ),
  );
});

test("f) Empty scope or partial scope produces zero fabricated edges and never invents service connections", () => {
  const emptyScope: Scope = {
    environment: "prod",
    service: null,
    route: null,
    merchant: null,
    pod: null,
    reporter: null,
    cluster: null,
    subset: null,
  };

  // Completely empty scope with no attribution/plans -> zero nodes, zero edges
  const emptyGraph = buildTopologyGraph(emptyScope, null, [], []);
  assert.deepEqual(emptyGraph.nodes, []);
  assert.deepEqual(emptyGraph.edges, []);
  assert.deepEqual(emptyGraph.affectedRoutes, []);

  // Route-only scope with no service -> route node only, ZERO fabricated edges
  const routeOnlyGraph = buildTopologyGraph(
    { ...emptyScope, route: "/v1/checkout" },
    null,
    [],
    [],
  );
  assert.equal(routeOnlyGraph.nodes.length, 1);
  assert.equal(routeOnlyGraph.nodes[0]?.kind, "route");
  assert.deepEqual(routeOnlyGraph.edges, []);
  assert.deepEqual(routeOnlyGraph.affectedRoutes, ["/v1/checkout"]);

  // Empty scope WITH attribution/plans -> inferred target node listed, but ZERO fabricated edges because scope.service is absent
  const noAnchorGraph = buildTopologyGraph(
    emptyScope,
    scenarioF.attribution,
    scenarioF.plans,
    [],
  );
  assert.equal(noAnchorGraph.nodes.length, 1);
  assert.equal(noAnchorGraph.nodes[0]?.provenance, "inferred");
  assert.deepEqual(noAnchorGraph.edges, []);

  // Attribution target equal to scope.service MUST NOT create a duplicate inferred node or self-loop
  const sameEntityScope: Scope = {
    ...emptyScope,
    service: "DestinationRule/ledger-service",
  };
  const noSelfLoopGraph = buildTopologyGraph(
    sameEntityScope,
    scenarioA.attribution,
    [],
    [],
  );
  assert.equal(noSelfLoopGraph.nodes.length, 1);
  assert.equal(noSelfLoopGraph.nodes[0]?.provenance, "observed");
  assert.deepEqual(noSelfLoopGraph.edges, []);
});

test("g) Observed hosting/membership edges cover subset, pod, cluster, and route cleanly", () => {
  const fullScope: Scope = {
    environment: "prod",
    service: "ledger-service",
    route: "/v1/payments/authorize",
    merchant: "merchant-dhaka-1",
    pod: "ledger-service-7f9b8c-abcde",
    reporter: "destination",
    cluster: "prod-sylhet-1",
    subset: "v2-canary",
  };

  const graph = buildTopologyGraph(fullScope, null, [], []);
  assert.equal(graph.nodes.length, 5);
  assert.ok(graph.nodes.every((n) => n.provenance === "observed"));
  assert.equal(graph.edges.length, 4);
  assert.ok(graph.edges.every((e) => e.provenance === "observed"));

  const relations = graph.edges.map((e) => e.relation).sort();
  assert.deepEqual(relations, [
    "observed_cluster_member",
    "observed_route_target",
    "observed_service_pod",
    "observed_service_subset",
  ]);
});

