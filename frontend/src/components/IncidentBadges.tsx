import type {
  AllowedActionsListProps,
  GapsAndDegradationNoticeProps,
  IncidentStatusStripProps,
  SeverityIndicatorProps,
} from "../state/f3Contracts.ts";
import { DegradedBadge, StatusBadge } from "./StatusStates.tsx";

export function formatNullableMetric(
  value: number | null | undefined,
  suffix?: string,
): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "Unknown";
  }
  return suffix ? `${value}${suffix}` : String(value);
}

export function formatNullableText(value: string | null | undefined): string {
  if (value === null || value === undefined) {
    return "Unknown";
  }
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : "Unknown";
}

export function SeverityIndicator({
  severity,
  reason,
  compact = false,
}: SeverityIndicatorProps) {
  const normalizedReason = reason?.trim() ?? "";

  return (
    <span className="severity-indicator">
      <StatusBadge label={severity} category="severity" />
      {!compact && normalizedReason.length > 0 ? (
        <span className="severity-reason">{normalizedReason}</span>
      ) : null}
    </span>
  );
}

export function IncidentStatusStrip({
  lifecycle,
  processing,
  decision,
}: IncidentStatusStripProps) {
  return (
    <span className="incident-status-strip">
      <StatusBadge label={lifecycle} category="lifecycle" prefix="Lifecycle" />
      <StatusBadge label={processing} category="processing" prefix="Processing" />
      <StatusBadge label={decision} category="decision" prefix="Decision" />
    </span>
  );
}

export function GapsAndDegradationNotice({
  gaps,
  degradedSources,
}: GapsAndDegradationNoticeProps) {
  const hasGaps = gaps.length > 0;
  const hasDegradedSources = degradedSources.length > 0;

  if (!hasGaps && !hasDegradedSources) {
    return null;
  }

  const statusLabel =
    hasGaps && hasDegradedSources
      ? "Gaps & Degraded Sources"
      : hasGaps
        ? "Telemetry Gaps"
        : "Degraded Sources";

  const summaryParts: string[] = [];
  if (hasGaps) {
    summaryParts.push(`${gaps.length} gap${gaps.length === 1 ? "" : "s"}`);
  }
  if (hasDegradedSources) {
    summaryParts.push(
      `${degradedSources.length} degraded source${degradedSources.length === 1 ? "" : "s"}`,
    );
  }

  return (
    <div className="gaps-notice">
      <DegradedBadge status={statusLabel} reason={summaryParts.join(", ")} />

      {hasGaps ? (
        <div className="gaps-notice-group">
          <div className="gaps-notice-heading">Gaps</div>
          <ul className="gaps-notice-list">
            {gaps.map((gap, index) => (
              <li key={`gap-${index}-${gap}`} className="mono">
                {gap === "LONG_WINDOW_MISSING" ? "Long-window telemetry is unavailable." : gap}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {hasDegradedSources ? (
        <div className="gaps-notice-group">
          <div className="gaps-notice-heading">Degraded Sources</div>
          <ul className="gaps-notice-list">
            {degradedSources.map((source, index) => (
              <li key={`degraded-${index}-${source}`} className="mono">
                {source}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}

export function AllowedActionsList({ actions }: AllowedActionsListProps) {
  if (actions.length === 0) {
    return (
      <div className="allowed-actions-list">
        <span className="state-description">No allowed actions currently reported.</span>
      </div>
    );
  }

  return (
    <div className="allowed-actions-list" aria-label="Allowed actions">
      {actions.map((action, index) => (
        <span key={`action-${index}-${action}`} className="action-chip">
          {action.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase())}
        </span>
      ))}
    </div>
  );
}
