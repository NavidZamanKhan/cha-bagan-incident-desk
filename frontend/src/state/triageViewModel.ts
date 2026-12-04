/**
 * Pure TypeScript Command-Center Triage View Model (Coordinator Step F9).
 * Derives the 8-stage Incident Lifecycle Indicator and plain-English "At a Glance"
 * triage brief strictly from backend-authoritative IncidentView and KillSwitchState.
 *
 * ZERO React/DOM imports so Node native `--test` runs directly.
 * NEVER fabricates live data, never coerces null to 0, never suggests bypassing safety controls.
 */

import type {
  IncidentView,
  KillSwitchState,
  PlatformHealth,
  RecoveryPlan,
} from "../api/index.ts";
import type {
  LifecycleStageKey,
  LifecycleStageStep,
  StageVisualStatus,
} from "./f78Contracts.ts";
import { canCloseIncident, describeRecoveryLadder } from "./recoveryStore.ts";

export type DeskTargetTab =
  | "overview"
  | "slo_topology"
  | "evidence_attribution"
  | "trajectory_controls"
  | "approvals_recovery";

export interface RecommendedNextAction {
  status: StageVisualStatus;
  statusLabel: string;
  headline: string;
  explanation: string;
  ctaLabel: string;
  targetTab?: DeskTargetTab;
  targetSection?: "review" | "platform";
  safetyNote?: string;
}

export interface IncidentTriageBriefModel {
  problemSummary: string;
  customerImpactSummary: string;
  rootCauseSummary: string;
  rootCauseSubtext: string | null;
  recommendedAction: RecommendedNextAction;
  lifecycleSteps: readonly LifecycleStageStep[];
  completedStageCount: number;
  lifecycleSource: "backend_pipeline" | "incident_view";
}

/** Backend run pipeline stage record (RunResponse.pipeline.stages[]), parsed defensively. */
export interface PipelineStageRecord {
  stage: LifecycleStageKey;
  status: string;
  source: string | null;
  reason: string | null;
}

export interface PipelineSnapshot {
  stages: PipelineStageRecord[];
  terminationReason: string | null;
  remediationEnabled: boolean | null;
}

const STAGE_KEYS: readonly LifecycleStageKey[] = [
  "collect",
  "observe",
  "correlate",
  "attribute",
  "decide",
  "remediate",
  "verify",
  "learn",
];

/** Parse RunResponse.pipeline without trusting its shape; returns null when absent/malformed. */
export function parsePipelineSnapshot(raw: unknown): PipelineSnapshot | null {
  if (typeof raw !== "object" || raw === null) return null;
  const rec = raw as Record<string, unknown>;
  if (!Array.isArray(rec.stages)) return null;
  const stages: PipelineStageRecord[] = [];
  for (const item of rec.stages) {
    if (typeof item !== "object" || item === null) continue;
    const s = item as Record<string, unknown>;
    if (typeof s.stage !== "string" || typeof s.status !== "string") continue;
    if (!(STAGE_KEYS as readonly string[]).includes(s.stage)) continue;
    stages.push({
      stage: s.stage as LifecycleStageKey,
      status: s.status,
      source: typeof s.source === "string" ? s.source : null,
      reason: typeof s.reason === "string" ? s.reason : null,
    });
  }
  if (stages.length === 0) return null;
  return {
    stages,
    terminationReason: typeof rec.termination_reason === "string" ? rec.termination_reason : null,
    remediationEnabled:
      typeof rec.remediation_enabled === "boolean" ? rec.remediation_enabled : null,
  };
}

function overlayPipelineStage(
  base: LifecycleStageStep,
  record: PipelineStageRecord,
  killActive: boolean,
): LifecycleStageStep {
  const sourceNote = record.source ? ` (source: ${record.source})` : "";
  switch (record.status) {
    case "complete":
    case "completed":
      return { ...base, status: "success", statusText: "Complete", detail: `Backend pipeline completed this stage${sourceNote}.` };
    case "simulated":
      return { ...base, status: "waiting", statusText: "Simulated", detail: `Backend recorded a simulated stage${sourceNote}.` };
    case "running":
    case "pending":
    case "queued":
      return { ...base, status: "waiting", statusText: record.status === "running" ? "Running" : "Pending", detail: `Backend pipeline stage is ${record.status}${sourceNote}.` };
    case "failed":
      return { ...base, status: "failed", statusText: "Failed", detail: record.reason ? `Stage failed: ${record.reason}.` : "Backend reported stage failure." };
    case "stopped":
      return {
        ...base,
        status: "blocked",
        statusText: "Stopped",
        detail: record.reason === "CORRELATOR_UNAVAILABLE"
          ? "Live evidence correlator is not connected on this backend profile (CORRELATOR_UNAVAILABLE)."
          : `Backend stopped here${record.reason ? `: ${record.reason}` : ""}.`,
      };
    case "blocked":
      if (killActive && (record.stage === "decide" || record.stage === "remediate")) {
        return { ...base, status: "blocked", statusText: "Halted (L0)", detail: "Blocked upstream and by the active global kill switch." };
      }
      return { ...base, status: "blocked", statusText: "Blocked", detail: record.reason ? `Blocked: ${record.reason}.` : "Waiting on an earlier stage that did not complete." };
    default:
      return { ...base, status: "unknown", statusText: "Unknown", detail: `Backend reported unrecognised status "${record.status}".` };
  }
}

function getLatestPlan(incident: IncidentView): RecoveryPlan | null {
  if (incident.plans.length === 0) return null;
  return incident.plans[incident.plans.length - 1] ?? null;
}

function planHasRefusal(plan: RecoveryPlan | null): boolean {
  if (!plan) return false;
  return plan.actions.some((action) => action.guards?.effective_decision === "refuse");
}

function planHasHold(plan: RecoveryPlan | null): boolean {
  if (!plan) return false;
  return plan.actions.some((action) => action.guards?.effective_decision === "hold");
}

function findFirstSafetyReason(plan: RecoveryPlan | null): {
  reasonCode: string;
  message: string;
  requiredRole: string | null;
  outcome: "hold" | "refuse";
} | null {
  const guards = plan?.actions.flatMap((action) => action.guards?.guards ?? []) ?? [];
  const guard = guards.find((item) => item.outcome === "refuse") ?? guards.find((item) => item.outcome === "hold");
  if (!guard || guard.outcome === "pass") return null;
  return { reasonCode: guard.reason_code, message: guard.message, requiredRole: guard.required_role ?? null, outcome: guard.outcome };
}

function hasCorrelatorGap(gaps: readonly string[]): boolean {
  return gaps.some((g) => {
    const upper = g.toUpperCase();
    return upper.includes("CORRELATOR") || upper.includes("CORRELATION_UNAVAILABLE");
  });
}

function formatScopeLabel(incident: IncidentView): string {
  const parts: string[] = [];
  if (incident.scope.service) parts.push(incident.scope.service);
  if (incident.scope.route) parts.push(incident.scope.route);
  if (parts.length === 0 && incident.scope.environment) {
    parts.push(incident.scope.environment);
  }
  return parts.length > 0 ? parts.join(" · ") : "Unspecified scope";
}

function humanizeMechanism(mechanism: string): string {
  if (mechanism === "http1_pending_overflow") return "upstream connection pool overflow";
  return mechanism
    .replace(/[_-]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

export function deriveLifecycleStages(
  incident: IncidentView,
  killSwitch: KillSwitchState | null = null,
  pipeline: PipelineSnapshot | null = null,
): LifecycleStageStep[] {
  const base = deriveLifecycleStagesFromIncident(incident, killSwitch);
  if (!pipeline) return base;
  const killActive = Boolean(killSwitch?.kill_enabled);
  return base.map((step) => {
    // Incident-level facts recorded after the pipeline (approvals, verification, resolution)
    // take precedence over an upstream "blocked" pipeline marker.
    if (step.status === "success" || step.status === "failed" ||
      ((step.key === "decide" || step.key === "remediate") && killActive) ||
      (step.key === "verify" && incident.verification !== null)) return step;
    const record = pipeline.stages.find((s) => s.stage === step.key);
    return record ? overlayPipelineStage(step, record, killActive) : step;
  });
}

function deriveLifecycleStagesFromIncident(
  incident: IncidentView,
  killSwitch: KillSwitchState | null = null,
): LifecycleStageStep[] {
  const latestPlan = getLatestPlan(incident);
  const killActive = Boolean(killSwitch?.kill_enabled);
  const correlatorUnavailable = hasCorrelatorGap(incident.gaps);
  const hasRefusal = planHasRefusal(latestPlan);
  const hasHold = planHasHold(latestPlan);

  // 1. Collect
  const collectStep: LifecycleStageStep = (() => {
    if (incident.degraded_sources.length > 0 && !incident.sli_summary && incident.sli_refs.length === 0) {
      return {
        key: "collect",
        label: "Collect",
        status: "blocked",
        statusText: "Degraded",
        detail: `Sources degraded: ${incident.degraded_sources.join(", ")}.`,
      };
    }
    if (incident.run_id && (incident.sli_summary || incident.sli_refs.length > 0)) {
      return {
        key: "collect",
        label: "Collect",
        status: "success",
        statusText: "Complete",
        detail:
          incident.degraded_sources.length > 0
            ? `Collected with degraded sources (${incident.degraded_sources.join(", ")}).`
            : `Telemetry collected for run ${incident.run_id}.`,
      };
    }
    if (incident.run_id) {
      return {
        key: "collect",
        label: "Collect",
        status: "waiting",
        statusText: "Active",
        detail: `Run ${incident.run_id} recorded; awaiting telemetry refs.`,
      };
    }
    return {
      key: "collect",
      label: "Collect",
      status: "unknown",
      statusText: "Unknown",
      detail: "Collection status not reported by backend.",
    };
  })();

  // 2. Observe
  const observeStep: LifecycleStageStep = (() => {
    const quality = incident.sli_summary?.quality ?? null;
    if (quality === "measured") {
      return {
        key: "observe",
        label: "Observe",
        status: "success",
        statusText: "Measured",
        detail: `SLI measured (${incident.sli_summary?.tiers.length ?? 0} burn-rate tiers).`,
      };
    }
    if (quality === "partial" || quality === "projected") {
      return {
        key: "observe",
        label: "Observe",
        status: "waiting",
        statusText: quality === "partial" ? "Partial" : "Projected",
        detail: `SLI data quality is ${quality}; check coverage before deciding.`,
      };
    }
    if (quality === "unavailable") {
      return {
        key: "observe",
        label: "Observe",
        status: "blocked",
        statusText: "Unavailable",
        detail: "SLI metrics are unavailable; severity cannot be computed from missing data.",
      };
    }
    if (incident.sli_refs.length > 0) {
      return {
        key: "observe",
        label: "Observe",
        status: "success",
        statusText: "Observed",
        detail: `${incident.sli_refs.length} SLI reference(s) attached.`,
      };
    }
    return {
      key: "observe",
      label: "Observe",
      status: "unknown",
      statusText: "Unknown",
      detail: "No SLI evaluation attached yet.",
    };
  })();

  // 3. Correlate
  const correlateStep: LifecycleStageStep = (() => {
    if (correlatorUnavailable && !incident.attribution) {
      return {
        key: "correlate",
        label: "Correlate",
        status: "blocked",
        statusText: "Unavailable",
        detail: "Live evidence correlator is not yet wired on this backend profile.",
      };
    }
    if (incident.attribution !== null) {
      return {
        key: "correlate",
        label: "Correlate",
        status: "success",
        statusText: "Correlated",
        detail: `${incident.attribution.findings.length} config/change finding(s) correlated.`,
      };
    }
    if (incident.lifecycle === "DETECTED" || incident.lifecycle === "ATTRIBUTING") {
      return {
        key: "correlate",
        label: "Correlate",
        status: "waiting",
        statusText: "Waiting",
        detail: "Awaiting cross-signal correlation.",
      };
    }
    return {
      key: "correlate",
      label: "Correlate",
      status: "unknown",
      statusText: "Unknown",
      detail: "Correlation output not present.",
    };
  })();

  // 4. Attribute
  const attributeStep: LifecycleStageStep = (() => {
    const decision = incident.attribution?.decision ?? null;
    if (decision === "confirmed") {
      const top = incident.attribution?.ranked_candidates.candidates[0];
      return {
        key: "attribute",
        label: "Attribute",
        status: "success",
        statusText: "Confirmed",
        detail: top ? `Confirmed cause: ${top.entity}.` : "Root cause confirmed.",
      };
    }
    if (decision === "proposed") {
      const top = incident.attribution?.ranked_candidates.candidates[0];
      return {
        key: "attribute",
        label: "Attribute",
        status: "waiting",
        statusText: "Proposed",
        detail: top
          ? `Top candidate ${top.entity} proposed (awaiting human confirmation).`
          : "Root cause proposed.",
      };
    }
    if (decision === "abstained" || incident.lifecycle === "NEEDS_REVIEW") {
      return {
        key: "attribute",
        label: "Attribute",
        status: "blocked",
        statusText: "Abstained",
        detail: incident.attribution?.reason || "Insufficient evidence; abstained for human review.",
      };
    }
    if (correlatorUnavailable) {
      return {
        key: "attribute",
        label: "Attribute",
        status: "blocked",
        statusText: "Blocked",
        detail: "Blocked until evidence correlation is available.",
      };
    }
    if (incident.lifecycle === "ATTRIBUTING") {
      return {
        key: "attribute",
        label: "Attribute",
        status: "waiting",
        statusText: "In Progress",
        detail: "Attribution analysis is in progress.",
      };
    }
    return {
      key: "attribute",
      label: "Attribute",
      status: "unknown",
      statusText: "Not Run",
      detail: "No causal attribution recorded yet.",
    };
  })();

  // 5. Decide
  const decideStep: LifecycleStageStep = (() => {
    if (killActive) {
      return {
        key: "decide",
        label: "Decide",
        status: "blocked",
        statusText: "Halted (L0)",
        detail: "Global kill switch is active; automated proposals and writes are halted.",
      };
    }
    if (hasRefusal || incident.lifecycle === "ESCALATED") {
      return {
        key: "decide",
        label: "Decide",
        status: "blocked",
        statusText: "Refused",
        detail: "Safety guard refused action or incident escalated for authorized owner.",
      };
    }
    if (latestPlan) {
      if (latestPlan.approval_state === "approved" || latestPlan.approval_state === "not_required") {
        return {
          key: "decide",
          label: "Decide",
          status: "success",
          statusText: "Approved",
          detail: `Plan v${latestPlan.version} approved (${latestPlan.actions.length} action(s)).`,
        };
      }
      if (latestPlan.approval_state === "rejected" || incident.decision === "rejected") {
        return {
          key: "decide",
          label: "Decide",
          status: "failed",
          statusText: "Rejected",
          detail: `Plan v${latestPlan.version} was rejected by operator.`,
        };
      }
      if (latestPlan.approval_state === "expired") {
        return {
          key: "decide",
          label: "Decide",
          status: "blocked",
          statusText: "Expired",
          detail: `Plan v${latestPlan.version} approval window expired.`,
        };
      }
      return {
        key: "decide",
        label: "Decide",
        status: hasHold ? "blocked" : "waiting",
        statusText: hasHold ? "On Hold" : "Needs Approval",
        detail: hasHold
          ? `Plan v${latestPlan.version} held by safety guard.`
          : `Plan v${latestPlan.version} awaiting human approval.`,
      };
    }
    if (incident.lifecycle === "AWAITING_APPROVAL" || incident.lifecycle === "PLANNING") {
      return {
        key: "decide",
        label: "Decide",
        status: "waiting",
        statusText: "Planning",
        detail: "Recovery decision is pending.",
      };
    }
    return {
      key: "decide",
      label: "Decide",
      status: "unknown",
      statusText: "No Plan",
      detail: "No recovery plan proposed yet.",
    };
  })();

  // 6. Remediate
  const remediateStep: LifecycleStageStep = (() => {
    if (incident.verification !== null && incident.verification.action_ref) {
      return {
        key: "remediate",
        label: "Remediate",
        status: "success",
        statusText: "Action cited",
        detail: `Verification cites action ${incident.verification.action_ref}.`,
      };
    }
    if (killActive || hasRefusal) {
      return {
        key: "remediate",
        label: "Remediate",
        status: "blocked",
        statusText: "Blocked",
        detail: killActive
          ? "Blocked by active L0 global kill switch."
          : "Blocked by safety guard refusal.",
      };
    }
    if (incident.lifecycle === "EXECUTING") {
      return {
        key: "remediate",
        label: "Remediate",
        status: "waiting",
        statusText: "Executing",
        detail: "Action execution in progress (real external remediation disabled).",
      };
    }
    if (hasHold) {
      return { key: "remediate", label: "Remediate", status: "blocked", statusText: "On Hold", detail: "A recovery safety check is holding this action." };
    }
    if (latestPlan && latestPlan.approval_state === "approved") {
      return {
        key: "remediate",
        label: "Remediate",
        status: "waiting",
        statusText: "Approved",
        detail: "Plan approval recorded. No action receipt is reported.",
      };
    }
    if (latestPlan) {
      return {
        key: "remediate",
        label: "Remediate",
        status: "waiting",
        statusText: "Waiting",
        detail: "Waiting for plan approval before execution.",
      };
    }
    return {
      key: "remediate",
      label: "Remediate",
      status: "unknown",
      statusText: "Not Started",
      detail: "No remediation action admitted yet.",
    };
  })();

  // 7. Verify
  const verifyStep: LifecycleStageStep = (() => {
    const disposition = incident.verification?.disposition ?? null;
    if (disposition === "pass" && incident.verification?.cause_removed === true && incident.verification.symptom_resolved === true) {
      return {
        key: "verify",
        label: "Verify",
        status: "success",
        statusText: "Passed",
        detail: "Both cause removal and symptom resolution verified.",
      };
    }
    if (disposition === "fail") {
      return {
        key: "verify",
        label: "Verify",
        status: "failed",
        statusText: "Failed",
        detail: incident.verification?.remaining_gap || "Verification failed; closure blocked.",
      };
    }
    if (disposition === "hold") {
      return {
        key: "verify",
        label: "Verify",
        status: "blocked",
        statusText: "Held",
        detail: incident.verification?.remaining_gap || "Dual-verdict hold active; do not close yet.",
      };
    }
    if (disposition === "unknown" || disposition === "pass") {
      return {
        key: "verify",
        label: "Verify",
        status: "unknown",
        statusText: "Unknown",
        detail: incident.verification?.remaining_gap || "Verification metrics incomplete or unknown.",
      };
    }
    if (incident.lifecycle === "VERIFYING") {
      return {
        key: "verify",
        label: "Verify",
        status: "waiting",
        statusText: "Verifying",
        detail: "Awaiting post-action cause and symptom verification.",
      };
    }
    return {
      key: "verify",
      label: "Verify",
      status: "unknown",
      statusText: "Not Verified",
      detail: "Verification has not run yet.",
    };
  })();

  // 8. Learn
  const learnStep: LifecycleStageStep = (() => {
    if (incident.lifecycle === "RESOLVED") {
      return {
        key: "learn",
        label: "Learn",
        status: "waiting",
        statusText: "Ready",
        detail: "Incident resolved. Review and learning are available where supported by the backend.",
      };
    }
    return {
      key: "learn",
      label: "Learn",
      status: "waiting",
      statusText: "After Closure",
      detail: "Post-incident review and learning finalize after verified closure.",
    };
  })();

  return [
    collectStep,
    observeStep,
    correlateStep,
    attributeStep,
    decideStep,
    remediateStep,
    verifyStep,
    learnStep,
  ];
}

export function buildIncidentTriageBrief(
  incident: IncidentView,
  killSwitch: KillSwitchState | null = null,
  platformHealth: PlatformHealth | null = null,
  pipeline: PipelineSnapshot | null = null,
): IncidentTriageBriefModel {
  const lifecycleSteps = deriveLifecycleStages(incident, killSwitch, pipeline);
  const completedStageCount = lifecycleSteps.filter((s) => s.status === "success").length;

  const scopeLabel = formatScopeLabel(incident);
  const latestPlan = getLatestPlan(incident);
  const topCandidate = incident.attribution?.ranked_candidates.candidates[0] ?? null;
  const refusal = findFirstSafetyReason(latestPlan);
  const killActive = Boolean(killSwitch?.kill_enabled);
  const correlatorUnavailable =
    hasCorrelatorGap(incident.gaps) ||
    pipeline?.terminationReason === "CORRELATOR_UNAVAILABLE" ||
    Boolean(pipeline?.stages.some((s) => s.reason === "CORRELATOR_UNAVAILABLE"));

  // 1. Problem summary (plain English first)
  const tier = incident.sli_summary?.tiers.find((item) => item.burn_short != null);
  const problemSummary = tier
    ? `${incident.severity} on ${scopeLabel}. Short-window burn is ${tier.burn_short?.toLocaleString()}× against a ${tier.threshold}× threshold.`
    : `${incident.severity} on ${scopeLabel}. ${incident.severity_reason}`;

  // 2. Customer impact summary (never coerce null to 0)
  const customerImpactSummary = (() => {
    if (!incident.impact) {
      return "Customer impact not reported by backend yet.";
    }
    const base = incident.impact.observed || "Observed impact not specified.";
    const failed =
      incident.impact.users_failed_requests !== null &&
      incident.impact.users_failed_requests !== undefined
        ? `${incident.impact.users_failed_requests.toLocaleString()} failed user requests`
        : null;
    const merchants =
      incident.impact.merchant_count !== null && incident.impact.merchant_count !== undefined
        ? `${incident.impact.merchant_count.toLocaleString()} merchant(s)`
        : null;
    const extras = [failed && !base.includes(incident.impact.users_failed_requests?.toString() ?? "") ? failed : null, merchants].filter(Boolean).join(", ");
    return extras ? `${base} (${extras}).` : base;
  })();

  // 3. Root cause summary
  const rootCauseSummary = (() => {
    if (!incident.attribution) {
      if (correlatorUnavailable) {
        return "Root cause unavailable — live evidence correlator is not connected on this backend profile.";
      }
      return "Root cause not yet attributed.";
    }
    if (incident.attribution.decision === "abstained") {
      return `Abstained from attributing a single root cause: ${incident.attribution.reason}`;
    }
    if (topCandidate) {
      const mech = humanizeMechanism(topCandidate.mechanism);
      const changeDetail =
        topCandidate.field && topCandidate.previous !== undefined && topCandidate.current !== undefined
          ? ` (${topCandidate.field.split(".").at(-1)}: ${topCandidate.previous ?? "Unknown"} → ${topCandidate.current ?? "Unknown"})`
          : "";
      return `${topCandidate.entity} — ${mech}${changeDetail}`;
    }
    return incident.attribution.reason || "Attribution present without ranked candidates.";
  })();

  const rootCauseSubtext = (() => {
    if (!incident.attribution) return null;
    const decisionLabel =
      incident.attribution.decision === "confirmed"
        ? "Confirmed attribution"
        : incident.attribution.decision === "proposed"
          ? "Proposed candidate (relative ranking, requires review)"
          : "Abstained (insufficient evidence)";
    const reason = topCandidate && incident.attribution.decision !== "abstained" ? incident.attribution.reason : null;
    return [decisionLabel, reason].filter(Boolean).join(". ");
  })();

  // 4. Recommended Next Action (strictly backend-derived; NEVER suggests bypassing safety controls)
  const recommendedAction: RecommendedNextAction = (() => {
    if (incident.lifecycle === "RESOLVED") {
      return {
        status: "success",
        statusLabel: "Resolved",
        headline: "Review Post-Incident Report and audit timeline",
        explanation:
          "This incident is resolved. Inspect the verified audit trail, export the grounded PIR markdown, and check calibration outcomes.",
        ctaLabel: "Open Evaluation & Review",
        targetSection: "review",
      };
    }

    if (incident.verification) {
      const gate = canCloseIncident(incident);
      if (gate.allowed && platformHealth?.durable_store !== false) {
        return {
          status: "success",
          statusLabel: "Verification Passed",
          headline: "Review verified recovery for closure",
          explanation: "The incident record confirms cause removal and symptom resolution. Review the closure gate and record operator rationale if authorized.",
          ctaLabel: "Review Closure",
          targetTab: "approvals_recovery",
        };
      }
      return {
        status: incident.verification.disposition === "fail" ? "failed" : "blocked",
        statusLabel: "Closure Locked",
        headline: "Review the recovery verification record",
        explanation: gate.allowed
          ? "Both verdicts passed. Closure requires a durable backend store."
          : incident.verification.remaining_gap || gate.reason,
        ctaLabel: "Review Verification",
        targetTab: "approvals_recovery",
      };
    }

    if (refusal || planHasHold(latestPlan) || planHasRefusal(latestPlan) || incident.lifecycle === "ESCALATED") {
      const roleHint = refusal?.requiredRole ? ` Required role: ${refusal.requiredRole}.` : "";
      const held = refusal?.outcome === "hold" || (!refusal && planHasHold(latestPlan));
      return {
        status: "blocked",
        statusLabel: held ? "Action on Hold" : "Action Refused",
        headline: "Review the safety check and contact the authorized owner",
        explanation: refusal
          ? `${refusal.message} (${refusal.reasonCode}).${roleHint}`
          : "Review the evidence and recovery policy before proceeding.",
        ctaLabel: "Inspect Safety & Recovery",
        targetTab: "approvals_recovery",
      };
    }

    if (killActive) {
      return {
        status: "blocked",
        statusLabel: "Blocked (L0 Kill Switch)",
        headline: "Run a read-only investigation while the kill switch is active",
        explanation:
          "The global kill switch pauses automated changes. You can still inspect evidence and run bounded investigation.",
        ctaLabel: "Open AI Investigation",
        targetTab: "trajectory_controls",
      };
    }

    if (latestPlan && latestPlan.approval_state === "approved") {
      return {
        status: "waiting",
        statusLabel: "Approval Recorded",
        headline: "Review the approved recovery plan",
        explanation: `The backend recorded approval for plan v${latestPlan.version}. Review the action and its safety checks.`,
        ctaLabel: "Open Approvals & Recovery",
        targetTab: "approvals_recovery",
      };
    }

    if (latestPlan && (latestPlan.approval_state === "pending" || incident.lifecycle === "AWAITING_APPROVAL")) {
      const firstAction = latestPlan.actions[0];
      const actionDesc = firstAction
        ? `${describeRecoveryLadder(firstAction.ladder_level).label} on ${firstAction.target}`
        : `plan v${latestPlan.version}`;
      return {
        status: "waiting",
        statusLabel: "Action Required",
        headline: `Review and decide on proposed recovery plan (${actionDesc})`,
        explanation:
          "Verify the root cause evidence and config diff, then explicitly Approve, Edit, or Reject the version-bound recovery plan.",
        ctaLabel: "Review & Approve Plan",
        targetTab: "approvals_recovery",
        safetyNote: "Approval is strictly bound to plan_version, action_digest, and If-Match version.",
      };
    }

    if (incident.attribution?.decision === "abstained" || incident.lifecycle === "NEEDS_REVIEW") {
      return {
        status: "blocked",
        statusLabel: "Needs Human Review",
        headline: "Inspect missing evidence and run bounded AI investigation",
        explanation:
          "The engine abstained from confirming a single root cause due to missing or ambiguous evidence. Review gaps before proposing any recovery.",
        ctaLabel: "Inspect Evidence & Gaps",
        targetTab: "evidence_attribution",
      };
    }

    if (!incident.attribution && correlatorUnavailable) {
      return {
        status: "waiting",
        statusLabel: "Investigate (Live Profile)",
        headline: "Run bounded AI investigation on available SLI and telemetry signals",
        explanation:
          "Real SLI observation is complete, while the live evidence correlator is still pending backend wiring. Run the bounded read-only AI agent to inspect available evidence.",
        ctaLabel: "Open AI Trajectory & Investigate",
        targetTab: "trajectory_controls",
        safetyNote:
          platformHealth && !platformHealth.durable_store
            ? "Live API is running in non-durable memory mode; read-only investigation works cleanly."
            : undefined,
      };
    }

    if (incident.attribution && !latestPlan) {
      return {
        status: "waiting",
        statusLabel: "Review Root Cause",
        headline: "Verify root cause evidence and inspect AI investigation trajectory",
        explanation:
          "Causal candidates are available without an active recovery plan yet. Review supporting evidence and field diffs before deciding next steps.",
        ctaLabel: "Inspect Evidence & Root Cause",
        targetTab: "evidence_attribution",
      };
    }

    return {
      status: "waiting",
      statusLabel: "Triage",
      headline: "Inspect SLO burn rates and run bounded AI investigation",
      explanation:
        "Review customer impact, burn-rate tiers, and run a read-only agent investigation to gather grounded evidence.",
      ctaLabel: "Inspect SLO & Impact",
      targetTab: "slo_topology",
    };
  })();

  return {
    problemSummary,
    customerImpactSummary,
    rootCauseSummary,
    rootCauseSubtext,
    recommendedAction,
    lifecycleSteps,
    completedStageCount,
    lifecycleSource: pipeline ? "backend_pipeline" : "incident_view",
  };
}
