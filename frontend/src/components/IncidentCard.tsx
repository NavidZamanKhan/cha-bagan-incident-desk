import type { IncidentCardProps } from "../state/f3Contracts.ts";
import {
  IncidentStatusStrip,
  SeverityIndicator,
  formatNullableMetric,
  formatNullableText,
} from "./IncidentBadges.tsx";

export function IncidentCard({ incident, selected, onSelect }: IncidentCardProps) {
  const service = formatNullableText(incident.scope?.service);
  const route = formatNullableText(incident.scope?.route);
  const environment = formatNullableText(incident.scope?.environment);
  const asOf = formatNullableText(incident.as_of);
  const versionLabel = formatNullableMetric(incident.version);

  return (
    <button
      type="button"
      className={selected ? "incident-card incident-card--selected" : "incident-card"}
      aria-pressed={selected}
      onClick={() => onSelect(incident.incident_id)}
    >
      <span className="incident-card-header">
        <span className="mono">{incident.incident_id}</span>
        <SeverityIndicator severity={incident.severity} compact />
      </span>

      <span className="incident-card-meta">
        <span>
          Service: <strong className="mono">{service}</strong>
        </span>
        <span>
          Route: <strong className="mono">{route}</strong>
        </span>
        <span>
          Env: <strong className="mono">{environment}</strong>
        </span>
      </span>

      <IncidentStatusStrip
        lifecycle={incident.lifecycle}
        processing={incident.processing}
        decision={incident.decision}
      />

      <span className="incident-card-footer tabular-nums">
        <span className="mono">as_of: {asOf}</span>
        <span className="mono">v{versionLabel}</span>
        <span>Gaps: {incident.gaps.length}</span>
        <span>Degraded: {incident.degraded_sources.length}</span>
        <span>Plans: {incident.plans.length}</span>
      </span>
    </button>
  );
}
