import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { createDeskApiClient } from "../src/api/index.ts";
import {
  buildIncidentTriageBrief,
  deriveLifecycleStages,
  parsePipelineSnapshot,
} from "../src/state/triageViewModel.ts";

describe("Step F9 Command-Center Triage View Model", () => {
  it("derives all 8 lifecycle stages in exact order for Scenario A mock incident", async () => {
    const client = createDeskApiClient("mock");
    const page = await client.listIncidents();
    assert.ok(page.items.length > 0);
    const incA = page.items.find((item) => item.incident_id.includes("A")) ?? page.items[0];

    const stages = deriveLifecycleStages(incA, { kill_enabled: false, version: 1 });
    assert.deepEqual(
      stages.map((s) => s.key),
      ["collect", "observe", "correlate", "attribute", "decide", "remediate", "verify", "learn"],
    );
    assert.equal(stages[0].status, "success");
    // mock-inc-A has sli_summary.quality === "partial", so Observe honestly reports waiting/"Partial"
    assert.equal(stages[1].status, "waiting");
    assert.equal(stages[1].statusText, "Partial");
    assert.equal(stages[2].status, "success");
    assert.equal(stages[3].status, "waiting");
    assert.equal(stages[3].statusText, "Proposed");

    const brief = buildIncidentTriageBrief(incA, { kill_enabled: false, version: 1 });
    assert.ok(brief.problemSummary.length > 0);
    assert.ok(brief.customerImpactSummary.length > 0);
    assert.ok(brief.recommendedAction.headline.length > 0);
    assert.ok(brief.recommendedAction.ctaLabel.length > 0);
  });

  it("highlights safety refusal and never suggests bypassing controls when a guard refuses", async () => {
    const client = createDeskApiClient("mock");
    const page = await client.listIncidents();
    const base = structuredClone(page.items[0]);
    base.lifecycle = "AWAITING_APPROVAL";
    base.plans = [
      {
        plan_id: "PLN-REFUSE-1",
        version: 1,
        incident_id: base.incident_id,
        proposer: "agent",
        policy_version: "v1",
        approval_state: "pending",
        actions: [
          {
            id: "ACT-1",
            ladder_level: "roll_back",
            operation: "rollback_mesh",
            target: "mesh-gateway",
            args: {},
            idempotency_class: "idempotent",
            reversible: true,
            undo_description: "Re-apply mesh config",
            radius: "cluster",
            expected_effect: "Restore timeouts",
            precondition: "Approved",
            requires_approval: true,
            evidence_refs: ["EV-1"],
            digest: "sha256:abc",
            guards: {
              effective_decision: "refuse",
              guards: [
                {
                  guard_id: "G-ROLE",
                  outcome: "refuse",
                  reason_code: "ROLE_REQUIRED",
                  message: "Mesh rollback requires mesh_owner role.",
                  evidence_refs: ["EV-1"],
                  required_role: "mesh_owner",
                },
              ],
            },
          },
        ],
      },
    ];

    const brief = buildIncidentTriageBrief(base, { kill_enabled: false, version: 1 });
    assert.equal(brief.recommendedAction.status, "blocked");
    assert.equal(brief.recommendedAction.targetTab, "approvals_recovery");
    assert.match(brief.recommendedAction.explanation, /mesh_owner/i);
    assert.doesNotMatch(brief.recommendedAction.explanation, /bypass/i);
    assert.equal(
      brief.lifecycleSteps.find((s) => s.key === "decide")?.status,
      "blocked",
    );
  });

  it("halts decide and remediate cleanly when global L0 kill switch is active", async () => {
    const client = createDeskApiClient("mock");
    const page = await client.listIncidents();
    const brief = buildIncidentTriageBrief(page.items[0], { kill_enabled: true, version: 3 });

    assert.equal(brief.recommendedAction.status, "blocked");
    assert.match(brief.recommendedAction.statusLabel, /Kill Switch/i);
    assert.equal(brief.lifecycleSteps.find((s) => s.key === "decide")?.status, "blocked");
    assert.equal(brief.lifecycleSteps.find((s) => s.key === "remediate")?.status, "blocked");
  });

  it("honestly surfaces live-profile correlator unavailability without inventing root cause", async () => {
    const client = createDeskApiClient("mock");
    const page = await client.listIncidents();
    const liveLike = structuredClone(page.items[0]);
    liveLike.lifecycle = "DETECTED";
    liveLike.attribution = null;
    liveLike.plans = [];
    liveLike.verification = null;
    liveLike.gaps = ["CORRELATOR_UNAVAILABLE: Evidence engine correlator pending integration."];

    const brief = buildIncidentTriageBrief(liveLike, { kill_enabled: false, version: 1 });
    assert.equal(brief.lifecycleSteps.find((s) => s.key === "correlate")?.status, "blocked");
    assert.equal(brief.lifecycleSteps.find((s) => s.key === "attribute")?.status, "blocked");
    assert.equal(brief.recommendedAction.targetTab, "trajectory_controls");
    assert.match(brief.rootCauseSummary, /correlator/i);
  });

  it("overlays backend run pipeline stages for live incidents without overriding recorded facts", async () => {
    const client = createDeskApiClient("mock");
    const page = await client.listIncidents();
    const live = structuredClone(page.items[0]);
    live.lifecycle = "DETECTED";
    live.attribution = null;
    live.plans = [];
    live.verification = null;
    live.sli_summary = null;
    live.sli_refs = [];
    live.gaps = ["SIGNAL_ENGINE_PENDING"];
    live.degraded_sources = ["contract-doubles"];

    const pipeline = parsePipelineSnapshot({
      stages: [
        { stage: "collect", status: "complete", source: "fixture", reason: null },
        { stage: "observe", status: "complete", source: "integrated", reason: null },
        { stage: "correlate", status: "stopped", source: "integrated", reason: "CORRELATOR_UNAVAILABLE" },
        { stage: "attribute", status: "blocked", source: null, reason: null },
        { stage: "bogus", status: "complete" },
      ],
      termination_reason: "CORRELATOR_UNAVAILABLE",
      remediation_enabled: false,
    });
    assert.ok(pipeline);
    assert.equal(pipeline.stages.length, 4, "unknown stage keys are dropped");
    assert.equal(pipeline.remediationEnabled, false);

    const brief = buildIncidentTriageBrief(live, { kill_enabled: false, version: 0 }, null, pipeline);
    assert.equal(brief.lifecycleSource, "backend_pipeline");
    const byKey = Object.fromEntries(brief.lifecycleSteps.map((s) => [s.key, s]));
    assert.equal(byKey.collect.status, "success");
    assert.equal(byKey.observe.status, "success");
    assert.equal(byKey.correlate.status, "blocked");
    assert.match(byKey.correlate.detail, /CORRELATOR_UNAVAILABLE/);
    assert.equal(byKey.attribute.status, "blocked");
    // Stages with no pipeline record keep incident-derived status.
    assert.equal(byKey.verify.status, "unknown");
    assert.equal(brief.recommendedAction.targetTab, "trajectory_controls");
    assert.match(brief.rootCauseSummary, /correlator/i);

    assert.equal(parsePipelineSnapshot(null), null);
    assert.equal(parsePipelineSnapshot({ stages: "nope" }), null);
  });

  it("directs operator to closure when dual-verdict verification passes and to PIR when resolved", async () => {
    const client = createDeskApiClient("mock");
    const page = await client.listIncidents();
    const verified = structuredClone(page.items[0]);
    verified.lifecycle = "VERIFYING";
    verified.verification = {
      id: "VER-1",
      action_ref: "ACT-1",
      cause_removed: true,
      symptom_resolved: true,
      hold_start: "2026-01-01T00:00:00Z",
      hold_end: "2026-01-01T00:05:00Z",
      coverage: 0.99,
      sli_refs: ["SLI-1"],
      disposition: "pass",
    };

    const briefVer = buildIncidentTriageBrief(verified, { kill_enabled: false, version: 1 });
    assert.equal(briefVer.recommendedAction.status, "success");
    assert.equal(briefVer.recommendedAction.targetTab, "approvals_recovery");
    assert.equal(briefVer.lifecycleSteps.find((s) => s.key === "verify")?.status, "success");

    const resolved = structuredClone(verified);
    resolved.lifecycle = "RESOLVED";
    const briefRes = buildIncidentTriageBrief(resolved, { kill_enabled: false, version: 1 });
    assert.equal(briefRes.recommendedAction.targetSection, "review");
    assert.equal(briefRes.lifecycleSteps.find((s) => s.key === "learn")?.status, "waiting");
  });
});
