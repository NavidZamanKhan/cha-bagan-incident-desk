import type { ErrorBudget } from "../api/index.ts";
import type { SliPanelProps } from "../state/f456Contracts.ts";
import {
  formatPageDecision,
  formatRatioOrUnknown,
  formatWindowSeconds,
} from "../state/sliViewModel.ts";
import { formatNullableMetric, formatNullableText } from "./IncidentBadges.tsx";
import { EmptyState, StatusBadge } from "./StatusStates.tsx";

function renderMetricCell(formatted: string) {
  return (
    <span
      className={
        formatted === "Unknown"
          ? "f4-unknown-value"
          : "mono tabular-nums"
      }
    >
      {formatted}
    </span>
  );
}

function ErrorBudgetCard({ budget }: { budget: ErrorBudget | null }) {
  return (
    <section className="f4-subcard" aria-labelledby="f4-budget-heading">
      <div className="f4-subcard-header">
        <h4 id="f4-budget-heading" className="f4-subcard-title">
          Error Budget
        </h4>
        {budget ? (
          <StatusBadge label={budget.basis} category="quality" prefix="Basis" />
        ) : (
          <StatusBadge label="Unknown" tone="neutral" prefix="Basis" />
        )}
      </div>

      {budget ? (
        <dl className="f4-budget-grid">
          <div className="f4-stat-box">
            <dt>Horizon</dt>
            <dd className="mono tabular-nums">
              {formatWindowSeconds(budget.horizon_s)}
              <span className="f4-stat-sub">
                ({formatNullableMetric(budget.horizon_s, "s")})
              </span>
            </dd>
          </div>
          <div className="f4-stat-box">
            <dt>Allowance</dt>
            <dd>{renderMetricCell(formatRatioOrUnknown(budget.allowance))}</dd>
          </div>
          <div className="f4-stat-box">
            <dt>Spent</dt>
            <dd>{renderMetricCell(formatRatioOrUnknown(budget.spent))}</dd>
          </div>
          <div className="f4-stat-box">
            <dt>Remaining</dt>
            <dd>{renderMetricCell(formatRatioOrUnknown(budget.remaining))}</dd>
          </div>
        </dl>
      ) : (
        <p className="f4-empty-note">
          No error budget summary reported by backend.
        </p>
      )}
    </section>
  );
}

export function SliPanel({
  sliSummary,
  budget,
  sliRefs,
  gaps,
}: SliPanelProps) {
  const resolvedBudget = budget ?? sliSummary?.budget ?? null;

  if (!sliSummary) {
    const emptyDescription =
      sliRefs.length > 0
        ? `Backend referenced ${sliRefs.length} SLI record${sliRefs.length === 1 ? "" : "s"} (${sliRefs.join(", ")}), but no detailed SLI evaluation payload is embedded on this incident.`
        : "No backend SLI evaluation payload is currently attached to this incident.";

    return (
      <section className="f4-panel" aria-labelledby="f4-sli-heading">
        <header className="f4-panel-header">
          <div className="f4-panel-title-group">
            <h3 id="f4-sli-heading" className="f4-panel-title">
              SLI Evaluation &amp; Multi-Window Burn Rate
            </h3>
            <p className="f4-panel-subtitle">
              Backend-verified SLI counters, burn-rate tiers, exclusions, and error budget.
            </p>
          </div>
          <StatusBadge label={null} category="quality" prefix="Quality" />
        </header>

        <EmptyState
          title="SLI evaluation summary unavailable"
          description={emptyDescription}
        />

        {resolvedBudget ? <ErrorBudgetCard budget={resolvedBudget} /> : null}
      </section>
    );
  }

  return (
    <section className="f4-panel" aria-labelledby="f4-sli-heading">
      <header className="f4-panel-header">
        <div className="f4-panel-title-group">
          <h3 id="f4-sli-heading" className="f4-panel-title">
            SLI Evaluation &amp; Multi-Window Burn Rate
          </h3>
          <p className="f4-panel-subtitle">
            Backend-verified SLI values displayed verbatim without client-side recomputation.
          </p>
        </div>
        <div className="f4-badge-row">
          <StatusBadge
            label={sliSummary.quality}
            category="quality"
            prefix="Quality"
          />
          <StatusBadge
            label={`${sliRefs.length} ref${sliRefs.length === 1 ? "" : "s"}`}
            tone="info"
            prefix="SLI Refs"
          />
        </div>
      </header>

      {gaps.length > 0 ? (
        <div className="f4-inline-notice" role="status">
          <strong>Telemetry Gaps Affecting SLI:</strong>{" "}
          <span className="mono">{gaps.join(", ")}</span>
        </div>
      ) : null}

      <dl className="f4-meta-grid">
        <div className="f4-stat-box">
          <dt>Objective</dt>
          <dd>{renderMetricCell(formatRatioOrUnknown(sliSummary.objective))}</dd>
        </div>
        <div className="f4-stat-box">
          <dt>Method</dt>
          <dd className="mono">{formatNullableText(sliSummary.method)}</dd>
        </div>
        <div className="f4-stat-box">
          <dt>Coverage</dt>
          <dd>{renderMetricCell(formatNullableMetric(sliSummary.coverage))}</dd>
        </div>
        <div className="f4-stat-box">
          <dt>Unit</dt>
          <dd className="mono">{formatNullableText(sliSummary.unit)}</dd>
        </div>
        <div className="f4-stat-box f4-stat-box--wide">
          <dt>Evaluation Window</dt>
          <dd className="mono tabular-nums">
            {formatNullableText(sliSummary.window.start)} &rarr;{" "}
            {formatNullableText(sliSummary.window.end)}
            {sliSummary.window.step_s !== null &&
            sliSummary.window.step_s !== undefined ? (
              <span className="f4-stat-sub">
                (step {formatWindowSeconds(sliSummary.window.step_s)})
              </span>
            ) : null}
          </dd>
        </div>
        <div className="f4-stat-box">
          <dt>Good / Bad / Total</dt>
          <dd className="f4-triple-metric">
            {renderMetricCell(formatNullableMetric(sliSummary.good))}
            <span className="f4-sep">/</span>
            {renderMetricCell(formatNullableMetric(sliSummary.bad))}
            <span className="f4-sep">/</span>
            {renderMetricCell(formatNullableMetric(sliSummary.total))}
          </dd>
        </div>
        <div className="f4-stat-box">
          <dt>SLI Refs Count</dt>
          <dd className="mono tabular-nums">{sliRefs.length}</dd>
        </div>
      </dl>

      <section className="f4-subcard" aria-labelledby="f4-tiers-heading">
        <div className="f4-subcard-header">
          <h4 id="f4-tiers-heading" className="f4-subcard-title">
            Multi-Window Burn-Rate Tiers
          </h4>
          <span className="f4-count-label tabular-nums">
            {sliSummary.tiers.length} tier{sliSummary.tiers.length === 1 ? "" : "s"}
          </span>
        </div>

        <p className="f4-empty-note">
          Plain English: a burn rate (e.g. <span className="mono">142x</span>) means the service is
          consuming its 30-day error budget that many times faster than sustainable.{" "}
          <strong>Unknown (<span className="mono">null</span>)</strong> means unmeasured/missing
          telemetry — never <span className="mono">0</span> or healthy.
        </p>

        {sliSummary.tiers.length === 0 ? (
          <p className="f4-empty-note">
            No burn-rate tiers reported by backend.
          </p>
        ) : (
          <div className="f4-table-wrap">
            <table className="f4-table">
              <thead>
                <tr>
                  <th scope="col">Tier &amp; Windows</th>
                  <th scope="col">Short Burn (good / bad / total)</th>
                  <th scope="col">Long Burn (good / bad / total)</th>
                  <th scope="col">Threshold</th>
                  <th scope="col">Page Decision</th>
                  <th scope="col">Action</th>
                </tr>
              </thead>
              <tbody>
                {sliSummary.tiers.map((tier, index) => {
                  const decision = formatPageDecision(tier.page_decision);
                  const shortBreach =
                    tier.burn_short !== null && tier.burn_short >= tier.threshold;
                  const longBreach =
                    tier.burn_long !== null && tier.burn_long >= tier.threshold;
                  return (
                    <tr key={`${tier.tier_name}-${index}`}>
                      <td className="mono f4-cell-strong">
                        <div>{formatNullableText(tier.tier_name)}</div>
                        <div className="f4-stat-sub tabular-nums">
                          {formatWindowSeconds(tier.short_window_s)} /{" "}
                          {formatWindowSeconds(tier.long_window_s)}
                        </div>
                      </td>
                      <td className="f4-cell-nowrap">
                        <div className={shortBreach ? "f9-burn-breach" : undefined}>
                          {renderMetricCell(formatRatioOrUnknown(tier.burn_short, "x"))}
                        </div>
                        <div className="f4-stat-sub tabular-nums">
                          {renderMetricCell(formatNullableMetric(tier.good_short))}
                          <span className="f4-sep"> / </span>
                          {renderMetricCell(formatNullableMetric(tier.bad_short))}
                          <span className="f4-sep"> / </span>
                          {renderMetricCell(formatNullableMetric(tier.total_short))}
                        </div>
                      </td>
                      <td className="f4-cell-nowrap">
                        <div className={longBreach ? "f9-burn-breach" : undefined}>
                          {renderMetricCell(formatRatioOrUnknown(tier.burn_long, "x"))}
                        </div>
                        <div className="f4-stat-sub tabular-nums">
                          {renderMetricCell(formatNullableMetric(tier.good_long))}
                          <span className="f4-sep"> / </span>
                          {renderMetricCell(formatNullableMetric(tier.bad_long))}
                          <span className="f4-sep"> / </span>
                          {renderMetricCell(formatNullableMetric(tier.total_long))}
                        </div>
                      </td>
                      <td className="f4-cell-nowrap">
                        {renderMetricCell(formatRatioOrUnknown(tier.threshold, "x"))}
                      </td>
                      <td className="f4-cell-nowrap">
                        <StatusBadge
                          label={decision.label}
                          tone={decision.tone}
                        />
                      </td>
                      <td className="mono f4-cell-nowrap">
                        {formatNullableText(tier.action)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <div className="f4-two-col">
        <section className="f4-subcard" aria-labelledby="f4-exclusions-heading">
          <div className="f4-subcard-header">
            <h4 id="f4-exclusions-heading" className="f4-subcard-title">
              Exclusions
            </h4>
            <span className="f4-count-label tabular-nums">
              {sliSummary.exclusions.length} applied
            </span>
          </div>

          {sliSummary.exclusions.length === 0 ? (
            <p className="f4-empty-note">No exclusions applied</p>
          ) : (
            <div className="f4-table-wrap">
              <table className="f4-table">
                <thead>
                  <tr>
                    <th scope="col">Rule</th>
                    <th scope="col">Removed Total</th>
                    <th scope="col">Removed Bad</th>
                  </tr>
                </thead>
                <tbody>
                  {sliSummary.exclusions.map((ex, index) => (
                    <tr key={`${ex.rule}-${index}`}>
                      <td className="mono">{formatNullableText(ex.rule)}</td>
                      <td>
                        {renderMetricCell(
                          formatNullableMetric(ex.removed_total),
                        )}
                      </td>
                      <td>
                        {renderMetricCell(formatNullableMetric(ex.removed_bad))}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        <ErrorBudgetCard budget={resolvedBudget} />
      </div>
    </section>
  );
}
