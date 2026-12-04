/**
 * Pure Step F4 view-model helpers (zero JSX) for SLI formatting and topology provenance.
 * Strictly preserves backend values verbatim: NEVER recomputes SLI, burn rate, severity,
 * error budget, or impact, and NEVER coerces `null` to `0` or fabricates topology edges.
 */

import type { Attribution, RecoveryPlan, Scope } from "../api/index.ts";
import type {
  TopologyEdge,
  TopologyGraphView,
  TopologyNode,
} from "./f456Contracts.ts";

export interface PageDecisionView {
  label: "Page" | "No Page" | "Unknown";
  tone: "critical" | "success" | "neutral";
}

function normalizeText(value: string | null | undefined): string | null {
  if (typeof value !== "string") {
    return null;
  }
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function isEntityDegraded(
  entityLabel: string,
  degradedSources: readonly string[],
): boolean {
  const normalizedEntity = entityLabel.trim().toLowerCase();
  if (!normalizedEntity) {
    return false;
  }
  return degradedSources.some((source) => {
    const normalizedSource = source.trim().toLowerCase();
    if (!normalizedSource) {
      return false;
    }
    return (
      normalizedSource === normalizedEntity ||
      normalizedSource.endsWith(`/${normalizedEntity}`) ||
      normalizedSource.endsWith(`:${normalizedEntity}`) ||
      normalizedSource.includes(normalizedEntity)
    );
  });
}

/**
 * Formats a window duration in seconds (e.g. 300 -> "5m", 3600 -> "1h", 21600 -> "6h",
 * 2592000 -> "30d"). Non-finite, negative, or nullish inputs return "Unknown".
 */
export function formatWindowSeconds(seconds: number | null | undefined): string {
  if (
    seconds === null ||
    seconds === undefined ||
    !Number.isFinite(seconds) ||
    seconds < 0
  ) {
    return "Unknown";
  }

  if (seconds === 0) {
    return "0s";
  }

  const wholeSeconds = Math.floor(seconds);
  if (wholeSeconds !== seconds) {
    return `${seconds}s`;
  }

  const parts: string[] = [];
  let remaining = wholeSeconds;

  const days = Math.floor(remaining / 86400);
  if (days > 0) {
    parts.push(`${days}d`);
    remaining %= 86400;
  }

  const hours = Math.floor(remaining / 3600);
  if (hours > 0) {
    parts.push(`${hours}h`);
    remaining %= 3600;
  }

  const minutes = Math.floor(remaining / 60);
  if (minutes > 0) {
    parts.push(`${minutes}m`);
    remaining %= 60;
  }

  if (remaining > 0) {
    parts.push(`${remaining}s`);
  }

  return parts.join(" ");
}

/**
 * Maps backend `page_decision` (`boolean | null`) to an explicit display label and tone.
 * Never coerces `null` to `false` ("No Page").
 */
export function formatPageDecision(
  decision: boolean | null | undefined,
): PageDecisionView {
  if (decision === true) {
    return { label: "Page", tone: "critical" };
  }
  if (decision === false) {
    return { label: "No Page", tone: "success" };
  }
  return { label: "Unknown", tone: "neutral" };
}

/**
 * Displays a backend numeric metric/ratio verbatim without client-side recomputation.
 * Strictly preserves `null` / `undefined` / non-finite values as `"Unknown"` (never `"0"`).
 */
export function formatRatioOrUnknown(
  value: number | null | undefined,
  suffix?: string,
): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "Unknown";
  }
  return suffix ? `${value}${suffix}` : String(value);
}

interface InferredTargetMeta {
  fromAttribution: boolean;
  fromPlan: boolean;
}

/**
 * Builds a provenance-annotated topology graph strictly from backend-reported data.
 * - Observed nodes/edges come ONLY from explicit `scope` fields.
 * - Inferred nodes/edges come ONLY from explicit backend `attribution` findings/candidates
 *   or `plans[].actions[].target` entities differing from `scope.service`.
 * - Never fabricates connections when backend entities or relationships are absent.
 */
export function buildTopologyGraph(
  scope: Scope,
  attribution: Attribution | null,
  plans: readonly RecoveryPlan[],
  degradedSources: readonly string[],
): TopologyGraphView {
  const nodes: TopologyNode[] = [];
  const nodeIds = new Set<string>();
  const edges: TopologyEdge[] = [];
  const edgeKeys = new Set<string>();

  const addNode = (node: TopologyNode): void => {
    if (nodeIds.has(node.id)) {
      return;
    }
    nodeIds.add(node.id);
    nodes.push(node);
  };

  const addEdge = (edge: TopologyEdge): void => {
    const key = `${edge.fromId}|${edge.relation}|${edge.toId}|${edge.provenance}`;
    if (edgeKeys.has(key)) {
      return;
    }
    edgeKeys.add(key);
    edges.push(edge);
  };

  const route = normalizeText(scope.route);
  const service = normalizeText(scope.service);
  const subset = normalizeText(scope.subset);
  const pod = normalizeText(scope.pod);
  const cluster = normalizeText(scope.cluster);

  const affectedRoutes: string[] = route ? [route] : [];

  const routeNodeId = route ? `route:${route}` : null;
  const serviceNodeId = service ? `service:${service}` : null;
  const subsetNodeId = subset ? `subset:${subset}` : null;
  const podNodeId = pod ? `pod:${pod}` : null;
  const clusterNodeId = cluster ? `cluster:${cluster}` : null;

  if (route && routeNodeId) {
    addNode({
      id: routeNodeId,
      label: route,
      kind: "route",
      provenance: "observed",
      sourceLabel: "scope",
      degraded: isEntityDegraded(route, degradedSources),
    });
  }

  if (service && serviceNodeId) {
    addNode({
      id: serviceNodeId,
      label: service,
      kind: "service",
      provenance: "observed",
      sourceLabel: "scope",
      degraded: isEntityDegraded(service, degradedSources),
    });
  }

  if (subset && subsetNodeId) {
    addNode({
      id: subsetNodeId,
      label: subset,
      kind: "infrastructure",
      provenance: "observed",
      sourceLabel: "scope",
      degraded: isEntityDegraded(subset, degradedSources),
    });
  }

  if (pod && podNodeId) {
    addNode({
      id: podNodeId,
      label: pod,
      kind: "infrastructure",
      provenance: "observed",
      sourceLabel: "scope",
      degraded: isEntityDegraded(pod, degradedSources),
    });
  }

  if (cluster && clusterNodeId) {
    addNode({
      id: clusterNodeId,
      label: cluster,
      kind: "infrastructure",
      provenance: "observed",
      sourceLabel: "scope",
      degraded: isEntityDegraded(cluster, degradedSources),
    });
  }

  // Observed edges strictly from explicitly co-reported scope fields
  if (routeNodeId && serviceNodeId) {
    addEdge({
      id: `edge:observed:${routeNodeId}->${serviceNodeId}`,
      fromId: routeNodeId,
      toId: serviceNodeId,
      relation: "observed_route_target",
      provenance: "observed",
      evidenceNote: "Observed in backend scope (scope.route -> scope.service)",
    });
  }

  if (serviceNodeId && subsetNodeId) {
    addEdge({
      id: `edge:observed:${serviceNodeId}->${subsetNodeId}`,
      fromId: serviceNodeId,
      toId: subsetNodeId,
      relation: "observed_service_subset",
      provenance: "observed",
      evidenceNote: "Observed in backend scope (scope.service -> scope.subset)",
    });
  }

  if (serviceNodeId && podNodeId) {
    addEdge({
      id: `edge:observed:${serviceNodeId}->${podNodeId}`,
      fromId: serviceNodeId,
      toId: podNodeId,
      relation: "observed_service_pod",
      provenance: "observed",
      evidenceNote: "Observed in backend scope (scope.service -> scope.pod)",
    });
  }

  if (serviceNodeId && clusterNodeId) {
    addEdge({
      id: `edge:observed:${serviceNodeId}->${clusterNodeId}`,
      fromId: serviceNodeId,
      toId: clusterNodeId,
      relation: "observed_cluster_member",
      provenance: "observed",
      evidenceNote: "Observed in backend scope (scope.service -> scope.cluster)",
    });
  }

  // Inferred target entities strictly from backend attribution and recovery plans
  const inferredTargets = new Map<string, InferredTargetMeta>();

  const recordInferredTarget = (
    rawEntity: string | null | undefined,
    source: "attribution" | "plan",
  ): void => {
    const entity = normalizeText(rawEntity);
    if (!entity) {
      return;
    }
    if (service && entity === service) {
      return;
    }
    const existing = inferredTargets.get(entity) ?? {
      fromAttribution: false,
      fromPlan: false,
    };
    if (source === "attribution") {
      existing.fromAttribution = true;
    } else {
      existing.fromPlan = true;
    }
    inferredTargets.set(entity, existing);
  };

  if (attribution) {
    for (const finding of attribution.findings) {
      recordInferredTarget(finding.entity, "attribution");
    }
    for (const candidate of attribution.ranked_candidates.candidates) {
      recordInferredTarget(candidate.entity, "attribution");
      for (const fieldFinding of candidate.fields) {
        recordInferredTarget(fieldFinding.entity, "attribution");
      }
    }
  }

  for (const plan of plans) {
    for (const action of plan.actions) {
      recordInferredTarget(action.target, "plan");
    }
  }

  for (const [entity, meta] of inferredTargets.entries()) {
    const targetNodeId = `target:${entity}`;
    const sourceParts: string[] = [];
    if (meta.fromAttribution) {
      sourceParts.push("attribution");
    }
    if (meta.fromPlan) {
      sourceParts.push("recovery_plan");
    }

    addNode({
      id: targetNodeId,
      label: entity,
      kind: "target",
      provenance: "inferred",
      sourceLabel: sourceParts.join(", "),
      degraded: isEntityDegraded(entity, degradedSources),
    });

    // Only connect inferred targets to an explicitly observed scope.service anchor
    if (serviceNodeId) {
      if (meta.fromAttribution) {
        addEdge({
          id: `edge:inferred:attribution:${serviceNodeId}->${targetNodeId}`,
          fromId: serviceNodeId,
          toId: targetNodeId,
          relation: "inferred_attribution_target",
          provenance: "inferred",
          evidenceNote: "Referenced by backend attribution candidate",
        });
      }
      if (meta.fromPlan) {
        addEdge({
          id: `edge:inferred:plan:${serviceNodeId}->${targetNodeId}`,
          fromId: serviceNodeId,
          toId: targetNodeId,
          relation: "inferred_plan_target",
          provenance: "inferred",
          evidenceNote: "Targeted by backend recovery plan",
        });
      }
    }
  }

  return {
    nodes,
    edges,
    affectedRoutes,
  };
}
