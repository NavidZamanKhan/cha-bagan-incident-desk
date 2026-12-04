import type { ImpactPanelProps } from "../state/f456Contracts.ts";
import { formatRatioOrUnknown } from "../state/sliViewModel.ts";
import {
  SeverityIndicator,
  formatNullableMetric,
  formatNullableText,
} from "./IncidentBadges.tsx";
import { EmptyState } from "./StatusStates.tsx";

function renderValue(formatted: string, mono = true) {
  if (formatted === "Unknown") {
    return <span className="f4-unknown-value">Unknown</span>;
  }
  return <span className={mono ? "mono tabular-nums" : undefined}>{formatted}</span>;
}

export function ImpactPanel({
  impact,
  scope,
  severity,
  severityReason,
}: ImpactPanelProps) {
  return (
    <section className="f4-panel" aria-labelledby="f4-impact-heading">
      <header className="f4-panel-header">
        <div className="f4-panel-title-group">
          <h3 id="f4-impact-heading" className="f4-panel-title">
            Customer &amp; Service Impact
          </h3>
          <p className="f4-panel-subtitle">
            Backend-assessed severity, user-visible failure counters, and affected scope.
          </p>
        </div>
        <SeverityIndicator severity={severity} reason={severityReason} />
      </header>

      {impact === null ? (
        <EmptyState
          title="Impact summary unavailable"
          description="No backend customer impact summary is currently reported for this incident."
        />
      ) : (
        <>
          <div className="f4-impact-narratives">
            <article className="f4-narrative-card">
              <h4 className="f4-narrative-label">Observed Impact</h4>
              <p className="f4-narrative-text">
                {renderValue(formatNullableText(impact.observed), false)}
              </p>
            </article>
            <article className="f4-narrative-card">
              <h4 className="f4-narrative-label">Potential Impact</h4>
              <p className="f4-narrative-text">
                {renderValue(formatNullableText(impact.potential), false)}
              </p>
            </article>
          </div>

          <dl className="f4-impact-metrics">
            <div className="f4-stat-box">
              <dt>Users Failed Requests</dt>
              <dd>{renderValue(formatNullableMetric(impact.users_failed_requests))}</dd>
            </div>
            <div className="f4-stat-box">
              <dt>Merchant Count</dt>
              <dd>{renderValue(formatNullableMetric(impact.merchant_count))}</dd>
            </div>
            <div className="f4-stat-box">
              <dt>Attempts</dt>
              <dd>{renderValue(formatNullableMetric(impact.attempts))}</dd>
            </div>
            <div className="f4-stat-box">
              <dt>Amplification</dt>
              <dd>{renderValue(formatRatioOrUnknown(impact.amplification, "x"))}</dd>
            </div>
          </dl>
        </>
      )}

      <section className="f4-subcard" aria-labelledby="f4-impact-scope-heading">
        <div className="f4-subcard-header">
          <h4 id="f4-impact-scope-heading" className="f4-subcard-title">
            Affected Scope Summary
          </h4>
        </div>
        <dl className="f4-meta-grid">
          <div className="f4-stat-box">
            <dt>Environment</dt>
            <dd>{renderValue(formatNullableText(scope.environment))}</dd>
          </div>
          <div className="f4-stat-box">
            <dt>Service</dt>
            <dd>{renderValue(formatNullableText(scope.service))}</dd>
          </div>
          <div className="f4-stat-box">
            <dt>Route</dt>
            <dd>{renderValue(formatNullableText(scope.route))}</dd>
          </div>
          <div className="f4-stat-box">
            <dt>Merchant</dt>
            <dd>{renderValue(formatNullableText(scope.merchant))}</dd>
          </div>
          <div className="f4-stat-box">
            <dt>Cluster</dt>
            <dd>{renderValue(formatNullableText(scope.cluster))}</dd>
          </div>
          <div className="f4-stat-box">
            <dt>Subset</dt>
            <dd>{renderValue(formatNullableText(scope.subset))}</dd>
          </div>
          <div className="f4-stat-box">
            <dt>Pod</dt>
            <dd>{renderValue(formatNullableText(scope.pod))}</dd>
          </div>
          <div className="f4-stat-box">
            <dt>Reporter</dt>
            <dd>{renderValue(formatNullableText(scope.reporter))}</dd>
          </div>
        </dl>
      </section>
    </section>
  );
}
