import { useEffect, useMemo, useRef, useState } from "react";
import { formatNullableMetric, formatNullableText } from "../components/IncidentBadges.tsx";
import {
  DegradedBadge,
  ErrorBanner,
  LoadingState,
  StatusBadge,
  type BadgeTone,
} from "../components/StatusStates.tsx";
import type { PlatformHealthPageProps } from "../state/f78Contracts.ts";
import {
  PlatformHealthController,
  createInitialPlatformProbeState,
  getApiCapabilityRows,
  type PlatformHealthControllerState,
  type ProbeDiagnostic,
  type ProbeKey,
  type ProbeVisualStatus,
} from "../state/reviewHealthStore.ts";
import "../styles/f8_review_health.css";

export type { PlatformHealthPageProps };

type CapabilityFilter = "all" | "implemented" | "pending_backend";

function mapProbeStatusToTone(status: ProbeVisualStatus): BadgeTone {
  switch (status) {
    case "healthy":
      return "success";
    case "degraded":
      return "warning";
    case "blocked":
      return "critical";
    case "unknown":
    default:
      return "neutral";
  }
}

function getRawProbePayload(
  state: PlatformHealthControllerState,
  key: ProbeKey,
): unknown {
  switch (key) {
    case "livez":
      return state.livez;
    case "readyz":
      return state.readyz;
    case "health":
      return state.health;
    case "killSwitch":
      return state.killSwitch;
  }
}

const PROBE_ORDER: readonly ProbeKey[] = ["livez", "readyz", "health", "killSwitch"];

export function PlatformHealthPage({
  client,
  mode,
  health: bootstrapHealth,
  killSwitch: bootstrapKillSwitch,
  onRefreshBootstrap,
}: PlatformHealthPageProps) {
  const controllerRef = useRef<PlatformHealthController | null>(null);
  const [state, setState] = useState<PlatformHealthControllerState>(() =>
    createInitialPlatformProbeState({
      health: bootstrapHealth,
      killSwitch: bootstrapKillSwitch,
    }),
  );
  const [capabilityFilter, setCapabilityFilter] = useState<CapabilityFilter>("all");

  useEffect(() => {
    const controller = new PlatformHealthController(client, mode, {
      health: bootstrapHealth,
      killSwitch: bootstrapKillSwitch,
    });
    controllerRef.current = controller;

    const unsubscribe = controller.subscribe((next) => {
      setState(next);
    });
    setState(controller.getState());
    void controller.refreshProbes();

    return () => {
      unsubscribe();
      controller.dispose();
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
    };
  }, [client, mode]);

  const effectiveHealth = state.health ?? bootstrapHealth;
  const effectiveKillSwitch = state.killSwitch ?? bootstrapKillSwitch;

  const capabilityRows = useMemo(() => getApiCapabilityRows(), []);
  const implementedCount = useMemo(
    () => capabilityRows.filter((row) => row.status === "implemented").length,
    [capabilityRows],
  );
  const pendingCount = capabilityRows.length - implementedCount;

  const filteredCapabilities = useMemo(() => {
    if (capabilityFilter === "all") return capabilityRows;
    return capabilityRows.filter((row) => row.status === capabilityFilter);
  }, [capabilityRows, capabilityFilter]);

  const handleRefresh = () => {
    void controllerRef.current?.refreshProbes();
    onRefreshBootstrap?.();
  };

  const killSwitchEnabled =
    effectiveKillSwitch?.kill_enabled ?? effectiveHealth?.kill_switch_enabled ?? null;

  return (
    <div className="f8-page">
      {/* Safety Posture Banner */}
      <section
        className="panel f8-safety-banner"
        aria-labelledby="f8-safety-posture-heading"
      >
        <div className="section-header-row">
          <div>
            <h2 id="f8-safety-posture-heading" className="section-title">
              Safety &amp; Runtime Posture
            </h2>
            <p className="section-subtitle">
              Backend-reported enforcement state. Safety fences cannot be bypassed from the UI.
            </p>
          </div>
          <div className="f8-header-actions">
            <StatusBadge
              label={mode === "mock" ? "MOCK MODE" : "LIVE API"}
              tone={mode === "mock" ? "warning" : "info"}
            />
            <button
              type="button"
              className="btn-primary"
              disabled={state.loading}
              onClick={handleRefresh}
            >
              {state.loading ? "Probing..." : "Refresh Probes"}
            </button>
          </div>
        </div>

        <div className="f8-posture-grid">
          <div className="f8-posture-item f8-posture-item--safe">
            <span className="f8-sub-label">External Remediation</span>
            <div className="f8-posture-value">
              <StatusBadge label="Real External Remediation: Disabled" tone="info" />
            </div>
            <p className="f8-muted-note">
              Action admission runs under strict backend fencing and policy guards; no live
              external cluster mutations are executed.
            </p>
          </div>

          <div className="f8-posture-item">
            <span className="f8-sub-label">Global Kill Switch</span>
            <div className="f8-posture-value">
              {killSwitchEnabled === true ? (
                <StatusBadge
                  label={`Active (L0 Halted${effectiveKillSwitch ? ` · v${effectiveKillSwitch.version}` : ""})`}
                  tone="critical"
                />
              ) : killSwitchEnabled === false ? (
                <StatusBadge
                  label={`Inactive${effectiveKillSwitch ? ` · v${effectiveKillSwitch.version}` : ""}`}
                  tone="success"
                />
              ) : (
                <StatusBadge label="Unknown" tone="neutral" />
              )}
            </div>
            <p className="f8-muted-note">
              {killSwitchEnabled === true
                ? "All autonomous proposals and write commands are currently halted globally."
                : killSwitchEnabled === false
                  ? "Global L0 stop is cleared; per-incident autonomy and human approvals still apply."
                  : "Kill-switch state has not yet been confirmed by the backend."}
            </p>
          </div>

          <div className="f8-posture-item">
            <span className="f8-sub-label">Store &amp; Telemetry Profile</span>
            <div className="f8-posture-value">
              {effectiveHealth ? (
                <StatusBadge
                  label={effectiveHealth.durable_store ? "Durable Store Active" : "Non-Durable Store"}
                  tone={effectiveHealth.durable_store ? "success" : "warning"}
                />
              ) : (
                <StatusBadge label="Unknown" tone="neutral" />
              )}
            </div>
            <p className="f8-muted-note">
              Store mode:{" "}
              <code className="mono">
                {formatNullableText(effectiveHealth?.store_mode ?? effectiveKillSwitch?.store_mode)}
              </code>{" "}
              &middot; Telemetry:{" "}
              <code className="mono">{formatNullableText(effectiveHealth?.telemetry_mode)}</code>
            </p>
          </div>
        </div>
      </section>

      {/* 4 Independent Live Probe Cards */}
      <section className="panel f8-panel" aria-labelledby="f8-probes-heading">
        <div className="section-header-row">
          <div>
            <h2 id="f8-probes-heading" className="section-title">
              Readiness &amp; Health Probes
            </h2>
            <p className="section-subtitle">
              {state.lastCheckedAt ? (
                <>
                  {" "}
                  &middot; Last checked:{" "}
                  <time className="mono tabular-nums" dateTime={state.lastCheckedAt}>
                    {state.lastCheckedAt}
                  </time>
                </>
              ) : null}
            </p>
          </div>
        </div>

        {state.loading && !state.lastCheckedAt ? (
          <LoadingState label="Running platform liveness, readiness, health, and kill-switch probes..." />
        ) : null}

        {state.error ? (
          <ErrorBanner
            error={state.error.error}
            message={state.error.message}
            detail={state.error.detail}
            onRetry={handleRefresh}
          />
        ) : null}

        <div className="f8-probes-grid">
          {PROBE_ORDER.map((probeKey) => {
            const probe: ProbeDiagnostic = state.probes[probeKey];
            const rawPayload = getRawProbePayload(state, probeKey);

            return (
              <article
                key={probe.key}
                className={`f8-probe-card f8-probe-card--${probe.status}`}
              >
                <header className="f8-probe-head">
                  <div>
                    <h3 className="f8-probe-title">{probe.label}</h3>
                    <code className="f8-probe-path mono">GET {probe.endpointPath}</code>
                  </div>
                  <StatusBadge
                    label={probe.statusText}
                    tone={mapProbeStatusToTone(probe.status)}
                  />
                </header>

                <p className="f8-probe-summary">{probe.summary}</p>

                <div className="f8-probe-meta">
                  <span className="tabular-nums">
                    <strong>Latency:</strong>{" "}
                    {probe.latencyMs !== null ? `${probe.latencyMs} ms` : "Unknown"}
                  </span>
                  <span className="mono tabular-nums">
                    {probe.checkedAt ?? "Not checked yet"}
                  </span>
                </div>

                {probe.error ? (
                  <div className="f8-probe-error" role="alert">
                    <strong className="mono">{probe.error.error}</strong>: {probe.error.detail}
                  </div>
                ) : null}

                {rawPayload !== null ? (
                  <details className="f8-details">
                    <summary className="f8-details-summary">Raw probe payload</summary>
                    <div className="f8-details-body">
                      <pre className="f8-json-block mono">
                        {JSON.stringify(rawPayload, null, 2)}
                      </pre>
                    </div>
                  </details>
                ) : null}
              </article>
            );
          })}
        </div>

        {/* Platform Alerts & Worker Diagnostics */}
        {effectiveHealth ? (
          <div className="f8-alerts-section">
            <h3 className="f8-subcard-title">Platform Alerts &amp; Worker Diagnostics</h3>
            {effectiveHealth.alerts.length > 0 ? (
              <ul className="f8-alert-list">
                {effectiveHealth.alerts.map((alert, idx) => (
                  <li key={`${alert.code ?? "alert"}-${idx}`} className="f8-alert-item">
                    <DegradedBadge
                      status={alert.code ?? "PLATFORM_ALERT"}
                      reason={alert.detail ?? "Alert reported by backend platform health endpoint."}
                    />
                    {alert.severity ? (
                      <StatusBadge
                        label={alert.severity}
                        tone={
                          alert.severity.toLowerCase() === "critical"
                            ? "critical"
                            : alert.severity.toLowerCase() === "warning"
                              ? "warning"
                              : "info"
                        }
                      />
                    ) : null}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="f8-muted-note">No active dead-man or platform alerts reported.</p>
            )}

            <dl className="f8-kv-grid">
              <div><dt>Worker status</dt><dd>{formatNullableText(effectiveHealth.worker_status)}</dd></div>
              <div><dt>Active workers</dt><dd>{formatNullableMetric(effectiveHealth.workers_active)}</dd></div>
              <div><dt>Stale workers</dt><dd>{formatNullableMetric(effectiveHealth.workers_stale)}</dd></div>
              <div><dt>Pending outbox jobs</dt><dd>{formatNullableMetric(effectiveHealth.outbox_pending)}</dd></div>
              <div><dt>Jobs needing reconciliation</dt><dd>{formatNullableMetric(effectiveHealth.outbox_ambiguous)}</dd></div>
            </dl>

            {effectiveHealth.worker_health ? (
              <details className="f8-details">
                <summary className="f8-details-summary">Backend worker health details</summary>
                <div className="f8-details-body">
                  <pre className="f8-json-block mono">
                    {JSON.stringify(effectiveHealth.worker_health, null, 2)}
                  </pre>
                </div>
              </details>
            ) : null}
          </div>
        ) : null}
      </section>

      {/* Honest API Capability Matrix */}
      <section className="panel f8-panel" aria-labelledby="f8-capability-heading">
        <div className="section-header-row">
          <div>
            <h2 id="f8-capability-heading" className="section-title">
              API Capability Matrix
            </h2>
            <p className="section-subtitle">
              Honest contract coverage from <code className="mono">API_ENDPOINT_CATALOG</code>:
              distinguishing live backend routes from OpenAPI endpoints pending backend wiring.
            </p>
          </div>

          <div className="f8-header-actions" role="group" aria-label="Filter API capabilities">
            <StatusBadge label={`${implementedCount} Live`} tone="success" />
            <StatusBadge label={`${pendingCount} Pending Backend`} tone="warning" />
          </div>
        </div>

        <div className="f8-cap-filters" role="group" aria-label="Filter endpoints by status">
          <button
            type="button"
            className="btn-secondary"
            aria-pressed={capabilityFilter === "all"}
            onClick={() => setCapabilityFilter("all")}
          >
            All ({capabilityRows.length})
          </button>
          <button
            type="button"
            className="btn-secondary"
            aria-pressed={capabilityFilter === "implemented"}
            onClick={() => setCapabilityFilter("implemented")}
          >
            Live ({implementedCount})
          </button>
          <button
            type="button"
            className="btn-secondary"
            aria-pressed={capabilityFilter === "pending_backend"}
            onClick={() => setCapabilityFilter("pending_backend")}
          >
            Pending Backend ({pendingCount})
          </button>
        </div>

        <div className="f8-table-wrap">
          <table className="f8-cap-table">
            <thead>
              <tr>
                <th scope="col">Method</th>
                <th scope="col">Endpoint</th>
                <th scope="col">Status</th>
                <th scope="col">Backend Capability &amp; Reason</th>
              </tr>
            </thead>
            <tbody>
              {filteredCapabilities.map((row) => (
                <tr key={row.key}>
                  <td>
                    <span className={`f8-method-chip f8-method-chip--${row.method.toLowerCase()} mono`}>
                      {row.method}
                    </span>
                  </td>
                  <td className="mono f8-endpoint-cell">{row.path}</td>
                  <td>
                    <StatusBadge
                      label={row.statusLabel}
                      tone={row.status === "implemented" ? "success" : "warning"}
                    />
                  </td>
                  <td className="f8-note-cell">{row.note}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
