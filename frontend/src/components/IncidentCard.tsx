import type { IncidentCardProps } from "../state/f3Contracts.ts";
import {
  IncidentStatusStrip,
  SeverityIndicator,
  formatNullableMetric,
  formatNullableText,
} from "./IncidentBadges.tsx";

export function IncidentCard({ incident, selected, onSelect }: IncidentCardProps) {
  const service = incident.scope?.service || incident.scope?.environment || "Unknown scope";
  const route = incident.scope?.route ?? null;
  const versionLabel = formatNullableMetric(incident.version);
  const summaryLine =
    incident.impact?.observed ||
    incident.severity_reason ||
    `Run ${formatNullableText(incident.run_id)}`;

  return (
    <button
      type="button"
      className={selected ? "incident-card incident-card--selected" : "incident-card"}
      aria-current={selected ? "true" : undefined}
      onClick={() => onSelect(incident.incident_id)}
    >
      <span className="incident-card-header">
        <strong className="mono">{service}</strong>
        <SeverityIndicator severity={incident.severity} compact />
      </span>

      <span className="incident-card-meta">
        {route ? <span className="mono">{route}</span> : null}
        <span className="mono">{incident.incident_id}</span>
        <span className="mono">v{versionLabel}</span>
      </span>

      <span className="incident-card-summary">{summaryLine}</span>

      <IncidentStatusStrip
        lifecycle={incident.lifecycle}
        processing={incident.processing}
        decision={incident.decision}
      />

      {incident.gaps.length > 0 ||
      incident.degraded_sources.length > 0 ||
      incident.plans.length > 0 ? (
        <span className="incident-card-footer tabular-nums">
          {incident.plans.length > 0 ? <span>Plans: {incident.plans.length}</span> : null}
          {incident.gaps.length > 0 ? <span>Gaps: {incident.gaps.length}</span> : null}
          {incident.degraded_sources.length > 0 ? (
            <span>Degraded: {incident.degraded_sources.length}</span>
          ) : null}
        </span>
      ) : null}
    </button>
  );
}
