import type { PlatformHealth, ReadyzResponse } from "@/api/index.ts";

/**
 * Anti-corruption layer for GET /api/v1/platform and GET /readyz.
 * Rule from the backend handoff: if a value is missing or null, it is UNKNOWN.
 * Never turn "not reported" into "healthy".
 */

export type Health = "ok" | "warn" | "bad" | "unknown" | "off";

export interface ComponentStatus {
  id: string;
  name: string;
  health: Health;
  value: string;
  note: string;
}

export interface PlatformSloView {
  objective: number | null;
  availability: number | null;
  burnRate: number | null;
  pageThreshold: number | null;
  budgetRemaining: number | null;
  totalRequests: number | null;
  status: string | null;
}

export interface QueueView {
  workerStatus: string | null;
  workersActive: number | null;
  workersStale: number | null;
  workersTotal: number | null;
  outboxPending: number | null;
  outboxLeased: number | null;
  outboxFailed: number | null;
  outboxAmbiguous: number | null;
  oldestAgeSeconds: number | null;
}

export interface AlertView {
  code: string;
  severity: string;
  detail: string;
}

export interface ArchitectureStatus {
  overall: string | null;
  components: ComponentStatus[];
  queue: QueueView;
  slo: PlatformSloView;
  alerts: AlertView[];
  alertSummary: { active: number | null; cleared: number | null; notificationsFailed: number | null };
  adapters: { name: string; value: string; known: boolean }[];
}

type Rec = Record<string, unknown>;
const rec = (v: unknown): Rec | null => (v && typeof v === "object" && !Array.isArray(v) ? (v as Rec) : null);
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const str = (v: unknown): string | null => (typeof v === "string" && v.trim() ? v : null);
const bool = (v: unknown): boolean | null => (typeof v === "boolean" ? v : null);

const UNKNOWN = "UNKNOWN";

export function parseArchitectureStatus(platform: PlatformHealth | null, readyz: ReadyzResponse | null): ArchitectureStatus {
  const p = rec(platform) ?? {};
  const telemetry = rec(p.telemetry) ?? {};
  const deadman = rec(p.deadman) ?? {};
  const slo = rec(p.platform_slo) ?? {};
  const summary = rec(p.alert_summary) ?? {};

  const workerStatus = str(p.worker_status);
  const storeMode = str(p.store_mode);
  const traceDelivery = str(telemetry.trace_delivery);
  const collectorReachable = bool(telemetry.collector_reachable);
  const metricsEndpoint = bool(telemetry.metrics_endpoint_available);
  const deadmanStatus = str(deadman.status);
  const killOn = bool(p.kill_switch_enabled);
  const outboxAmbiguous = num(p.outbox_ambiguous);
  const outboxFailed = num(p.outbox_failed);

  const components: ComponentStatus[] = [
    {
      id: "api",
      name: "Platform API",
      health: platform ? "ok" : "bad",
      value: platform ? `Answering (${str(p.status) ?? UNKNOWN})` : "Not answering",
      note: "Means the API replied. It does not prove every dependency works.",
    },
    {
      id: "database",
      name: "Database",
      health: readyz?.database === "connected" ? "ok" : readyz ? "bad" : "unknown",
      value: readyz?.database ? `${readyz.database}${storeMode ? `, ${storeMode}` : ""}` : UNKNOWN,
      note: storeMode === "postgres" ? "Data survives restarts." : storeMode ? "In memory: data is lost on restart." : "Store mode not reported.",
    },
    {
      id: "worker",
      name: "Worker",
      health: workerStatus === "healthy" ? "ok" : workerStatus === "stale" ? "bad" : workerStatus ? "warn" : "unknown",
      value: workerStatus ?? UNKNOWN,
      note: "Runs queued actions outside the API request.",
    },
    {
      id: "outbox",
      name: "Action queue (outbox)",
      health: outboxAmbiguous ? "bad" : outboxFailed ? "warn" : outboxAmbiguous === 0 ? "ok" : "unknown",
      value: num(p.outbox_pending) == null ? UNKNOWN : `${num(p.outbox_pending)} waiting`,
      note: "An unclear result needs a human to reconcile it.",
    },
    {
      id: "collector",
      name: "Telemetry delivery (collector)",
      health: traceDelivery === "disabled" ? "off" : collectorReachable === true ? "ok" : collectorReachable === false ? "bad" : "unknown",
      value: traceDelivery === "disabled" ? "Disabled" : collectorReachable == null ? UNKNOWN : collectorReachable ? "Reachable" : "Unreachable",
      note: `Trace delivery: ${traceDelivery ?? UNKNOWN}.`,
    },
    {
      id: "metrics",
      name: "Own metrics endpoint",
      health: metricsEndpoint === true ? "ok" : metricsEndpoint === false ? "bad" : "unknown",
      value: metricsEndpoint == null ? UNKNOWN : metricsEndpoint ? "Available" : "Unavailable",
      note: "Prometheus can scrape the platform itself.",
    },
    {
      id: "deadman",
      name: "Dead-man switch",
      health: deadmanStatus === "healthy" || deadmanStatus === "ok" ? "ok" : deadmanStatus === "unmonitored" ? "warn" : deadmanStatus ? "bad" : "unknown",
      value: deadmanStatus === "unmonitored" ? "Not monitored" : deadmanStatus ?? UNKNOWN,
      note: "Unmonitored is not the same as healthy.",
    },
    {
      id: "kill",
      name: "Global kill switch",
      health: killOn == null ? "unknown" : killOn ? "warn" : "ok",
      value: killOn == null ? UNKNOWN : killOn ? "On: AI is read-only (L0)" : "Off",
      note: "On is the safe demo setting.",
    },
    {
      id: "replicas",
      name: "API replicas behind the load balancer",
      health: "unknown",
      value: UNKNOWN,
      note: "The API does not report per-replica request success.",
    },
    {
      id: "sync",
      name: "GitOps controller sync",
      health: "unknown",
      value: UNKNOWN,
      note: "No trusted applied-revision signal yet, so live closure stays blocked.",
    },
  ];

  return {
    overall: str(p.status),
    components,
    queue: {
      workerStatus,
      workersActive: num(p.workers_active),
      workersStale: num(p.workers_stale),
      workersTotal: num(p.workers_total),
      outboxPending: num(p.outbox_pending),
      outboxLeased: num(p.outbox_leased),
      outboxFailed,
      outboxAmbiguous,
      oldestAgeSeconds: num(p.oldest_outbox_age_seconds),
    },
    slo: {
      objective: num(slo.objective),
      availability: num(slo.availability_sli),
      burnRate: num(slo.burn_rate),
      pageThreshold: num(slo.page_threshold),
      budgetRemaining: num(slo.budget_remaining_ratio),
      totalRequests: num(slo.total_requests),
      status: str(slo.status),
    },
    alerts: (Array.isArray(p.alerts) ? p.alerts : []).map((a) => {
      const r = rec(a) ?? {};
      return { code: str(r.code) ?? UNKNOWN, severity: str(r.severity) ?? UNKNOWN, detail: str(r.detail) ?? "" };
    }),
    alertSummary: {
      active: num(summary.active_count),
      cleared: num(summary.cleared_count),
      notificationsFailed: num(summary.notifications_failed),
    },
    adapters: [
      { name: "Store", value: storeMode ?? UNKNOWN, known: storeMode != null },
      { name: "Telemetry", value: str(p.telemetry_mode) ?? UNKNOWN, known: str(p.telemetry_mode) != null },
      { name: "Pipeline profile", value: UNKNOWN, known: false },
      { name: "Reasoning (AI)", value: UNKNOWN, known: false },
      { name: "Remediation", value: UNKNOWN, known: false },
    ],
  };
}
