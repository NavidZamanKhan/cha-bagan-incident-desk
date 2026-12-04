import { useState } from "react";
import type { LifecycleState, Severity } from "../api/index.ts";
import { AttributionPanel } from "../components/AttributionPanel.tsx";
import { AutonomyControls } from "../components/AutonomyControls.tsx";
import { EvidenceExplorer } from "../components/EvidenceExplorer.tsx";
import { ImpactPanel } from "../components/ImpactPanel.tsx";
import {
  AllowedActionsList,
  GapsAndDegradationNotice,
  IncidentStatusStrip,
  SeverityIndicator,
  formatNullableMetric,
  formatNullableText,
} from "../components/IncidentBadges.tsx";
import { IncidentList } from "../components/IncidentList.tsx";
import { SliPanel } from "../components/SliPanel.tsx";
import { EmptyState, ErrorBanner, LoadingState, StatusBadge } from "../components/StatusStates.tsx";
import { TopologyView } from "../components/TopologyView.tsx";
import { TrajectoryPanel } from "../components/TrajectoryPanel.tsx";
import { useIncidentDesk } from "../hooks/useDeskData.ts";
import type { IncidentDeskPageProps } from "../state/f3Contracts.ts";

type IncidentDetailTab = "overview" | "slo_topology" | "evidence_attribution" | "trajectory_controls";

const DETAIL_TABS: readonly { id: IncidentDetailTab; label: string }[] = [
  { id: "overview", label: "Overview" },
  { id: "slo_topology", label: "SLO, Impact & Topology" },
  { id: "evidence_attribution", label: "Evidence & Root Cause" },
  { id: "trajectory_controls", label: "AI Trajectory & Controls" },
];

const SEVERITY_OPTIONS: readonly (Severity | "ALL")[] = [
  "ALL",
  "SEV-1",
  "SEV-2",
  "SEV-3",
  "UNATTRIBUTED",
];

const LIFECYCLE_OPTIONS: readonly (LifecycleState | "ALL")[] = [
  "ALL",
  "DETECTED",
  "ATTRIBUTING",
  "ATTRIBUTED",
  "NEEDS_REVIEW",
  "PLANNING",
  "AWAITING_APPROVAL",
  "EXECUTING",
  "VERIFYING",
  "RESOLVED",
  "ESCALATED",
];

export function IncidentDeskPage({
  client,
  mode,
  selectedIncidentId,
  onSelectIncident,
  onNavigateScenarios,
  killSwitch = null,
  platformHealth = null,
  onControlStateChanged,
}: IncidentDeskPageProps) {
  const [activeTab, setActiveTab] = useState<IncidentDetailTab>("overview");
  const { state, filteredIncidents, setFilters, resetFilters, refreshNow } = useIncidentDesk(
    client,
    mode,
    selectedIncidentId,
    onSelectIncident,
  );

  const hasActiveFilters =
    state.filters.severity !== "ALL" ||
    state.filters.lifecycle !== "ALL" ||
    state.filters.query.trim().length > 0;

  const showWorkspaceEmpty =
    !state.loadingList && !state.listError && state.incidents.length === 0;

  const incident = state.activeIncident;
  const topCandidate = incident?.attribution?.ranked_candidates.candidates[0] ?? null;

  return (
    <div className="incident-desk-page">
      <section className="panel desk-filter-bar" aria-label="Incident filters and controls">
        <div className="desk-filter-controls">
          <div className="form-field">
            <label htmlFor="desk-severity-filter" className="form-label">
              Severity
            </label>
            <select
              id="desk-severity-filter"
              className="form-select"
              value={state.filters.severity}
              onChange={(event) =>
                setFilters({ severity: event.target.value as Severity | "ALL" })
              }
            >
              {SEVERITY_OPTIONS.map((option) => (
                <option key={option} value={option}>
                  {option === "ALL" ? "All severities" : option}
                </option>
              ))}
            </select>
          </div>

          <div className="form-field">
            <label htmlFor="desk-lifecycle-filter" className="form-label">
              Lifecycle
            </label>
            <select
              id="desk-lifecycle-filter"
              className="form-select"
              value={state.filters.lifecycle}
              onChange={(event) =>
                setFilters({ lifecycle: event.target.value as LifecycleState | "ALL" })
              }
            >
              {LIFECYCLE_OPTIONS.map((option) => (
                <option key={option} value={option}>
                  {option === "ALL" ? "All lifecycle states" : option}
                </option>
              ))}
            </select>
          </div>

          <div className="form-field form-field--search">
            <label htmlFor="desk-query-filter" className="form-label">
              Search
            </label>
            <input
              id="desk-query-filter"
              type="search"
              className="form-input"
              placeholder="Filter by incident ID, service, route, run..."
              value={state.filters.query}
              onChange={(event) => setFilters({ query: event.target.value })}
            />
          </div>

          <div className="desk-filter-actions">
            <button
              type="button"
              className="btn-secondary"
              disabled={state.loadingList && state.incidents.length === 0}
              onClick={() => void refreshNow()}
            >
              {state.loadingList ? "Refreshing..." : "Refresh"}
            </button>
            <button
              type="button"
              className="btn-secondary"
              disabled={!hasActiveFilters}
              onClick={resetFilters}
            >
              Reset Filters
            </button>
          </div>
        </div>

        <div className="desk-filter-meta">
          <span className="tabular-nums">
            Showing <strong>{filteredIncidents.length}</strong> of{" "}
            <strong>{state.incidents.length}</strong> incidents
          </span>
          <span>
            Mode: <strong className="mono">{mode === "mock" ? "MOCK" : "LIVE"}</strong>
          </span>
          <span>
            Last updated:{" "}
            <span className="mono tabular-nums">{formatNullableText(state.lastUpdatedAt)}</span>
          </span>
        </div>
      </section>

      {showWorkspaceEmpty ? (
        <EmptyState
          title="No incidents recorded yet"
          description="No incidents were returned by the backend for the active data mode. Launch a fixture scenario to create an incident or inspect a suppressed observation."
          action={
            <button type="button" className="btn-primary" onClick={onNavigateScenarios}>
              Go to Scenarios &amp; Replay
            </button>
          }
        />
      ) : (
        <div className="desk-grid">
          <aside className="desk-list-pane" aria-label="Incident queue">
            <IncidentList
              incidents={filteredIncidents}
              selectedIncidentId={state.selectedIncidentId}
              loading={state.loadingList}
              error={state.listError}
              onSelect={(id) => onSelectIncident(id)}
              onRetry={() => void refreshNow()}
              emptyTitle={
                hasActiveFilters ? "No incidents match filters" : "No incidents available"
              }
              emptyDescription={
                hasActiveFilters
                  ? "Adjust or reset your severity, lifecycle, or search filters to see matching incidents."
                  : "Launch a scenario to populate the incident queue."
              }
            />
          </aside>

          <section className="desk-detail-pane" aria-label="Active incident overview">
            {state.loadingDetail && !incident ? (
              <LoadingState label="Loading active incident overview..." />
            ) : null}

            {state.detailError && !incident ? (
              <ErrorBanner
                error={state.detailError.error}
                message={state.detailError.message}
                detail={state.detailError.detail}
                onRetry={() => void refreshNow()}
              />
            ) : null}

            {!state.loadingDetail && !state.detailError && !incident ? (
              <EmptyState
                title="No incident selected"
                description="Select an incident from the queue to inspect its backend-verified severity, scope, SLI summary, impact, attribution preview, and allowed actions."
              />
            ) : null}

            {incident ? (
              <div className="panel detail-panel">
                {state.detailError ? (
                  <ErrorBanner
                    error={state.detailError.error}
                    message={state.detailError.message}
                    detail={state.detailError.detail}
                    onRetry={() => void refreshNow()}
                  />
                ) : null}

                <header className="detail-header">
                  <div className="detail-header-top">
                    <div className="detail-title-group">
                      <h2 className="detail-incident-id mono">{incident.incident_id}</h2>
                      <div className="detail-id-meta">
                        <span>
                          Run: <code className="mono">{incident.run_id}</code>
                        </span>
                        <span>
                          As of:{" "}
                          <code className="mono tabular-nums">{incident.as_of}</code>
                        </span>
                        <StatusBadge label={`v${incident.version}`} tone="neutral" />
                        {state.loadingDetail ? (
                          <StatusBadge label="Refreshing" tone="info" />
                        ) : null}
                      </div>
                    </div>

                    <SeverityIndicator
                      severity={incident.severity}
                      reason={incident.severity_reason}
                    />
                  </div>

                  <IncidentStatusStrip
                    lifecycle={incident.lifecycle}
                    processing={incident.processing}
                    decision={incident.decision}
                  />
                </header>

                <GapsAndDegradationNotice
                  gaps={incident.gaps}
                  degradedSources={incident.degraded_sources}
                />

                <div
                  className="desk-detail-tabs"
                  role="tablist"
                  aria-label="Incident workspace views"
                >
                  {DETAIL_TABS.map((tab) => {
                    const selected = activeTab === tab.id;
                    return (
                      <button
                        key={tab.id}
                        type="button"
                        role="tab"
                        aria-selected={selected}
                        className="desk-detail-tab"
                        onClick={() => setActiveTab(tab.id)}
                      >
                        {tab.label}
                      </button>
                    );
                  })}
                </div>

                {activeTab === "overview" ? (
                  <>
                <section className="detail-section" aria-labelledby="scope-heading">
                  <h3 id="scope-heading" className="detail-section-title">
                    Affected Scope
                  </h3>
                  <dl className="detail-meta-grid">
                    <div className="meta-item">
                      <dt>Environment</dt>
                      <dd className="mono">{formatNullableText(incident.scope.environment)}</dd>
                    </div>
                    <div className="meta-item">
                      <dt>Service</dt>
                      <dd className="mono">{formatNullableText(incident.scope.service)}</dd>
                    </div>
                    <div className="meta-item">
                      <dt>Route</dt>
                      <dd className="mono">{formatNullableText(incident.scope.route)}</dd>
                    </div>
                    <div className="meta-item">
                      <dt>Merchant</dt>
                      <dd className="mono">{formatNullableText(incident.scope.merchant)}</dd>
                    </div>
                    <div className="meta-item">
                      <dt>Cluster</dt>
                      <dd className="mono">{formatNullableText(incident.scope.cluster)}</dd>
                    </div>
                    <div className="meta-item">
                      <dt>Subset</dt>
                      <dd className="mono">{formatNullableText(incident.scope.subset)}</dd>
                    </div>
                    <div className="meta-item">
                      <dt>Pod</dt>
                      <dd className="mono">{formatNullableText(incident.scope.pod)}</dd>
                    </div>
                  </dl>
                </section>

                <section className="detail-section" aria-labelledby="summaries-heading">
                  <h3 id="summaries-heading" className="detail-section-title">
                    Backend-Verified Summaries (Read-Only Preview)
                  </h3>
                  <div className="summary-cards-grid">
                    <article className="summary-card">
                      <div className="summary-card-header">
                        <h4 className="summary-card-title">SLI Summary</h4>
                        <StatusBadge
                          label={incident.sli_summary?.quality ?? null}
                          category="quality"
                        />
                      </div>
                      <div className="kv-list">
                        <div className="kv-row">
                          <span className="kv-label">Coverage</span>
                          <span className="kv-value mono tabular-nums">
                            {formatNullableMetric(incident.sli_summary?.coverage)}
                          </span>
                        </div>
                        <div className="kv-row">
                          <span className="kv-label">Tier Count</span>
                          <span className="kv-value mono tabular-nums">
                            {incident.sli_summary
                              ? String(incident.sli_summary.tiers.length)
                              : "Unknown"}
                          </span>
                        </div>
                        <div className="kv-row">
                          <span className="kv-label">Method</span>
                          <span className="kv-value mono">
                            {formatNullableText(incident.sli_summary?.method)}
                          </span>
                        </div>
                        <div className="kv-row">
                          <span className="kv-label">Objective</span>
                          <span className="kv-value mono tabular-nums">
                            {formatNullableMetric(incident.sli_summary?.objective)}
                          </span>
                        </div>
                        <div className="kv-row">
                          <span className="kv-label">SLI Refs</span>
                          <span className="kv-value mono tabular-nums">
                            {incident.sli_refs.length}
                          </span>
                        </div>
                      </div>
                      <p className="roadmap-note">
                        Step F4 panel: full burn-rate tier breakdown, exclusions, and error budget
                        gauges.
                      </p>
                    </article>

                    <article className="summary-card">
                      <div className="summary-card-header">
                        <h4 className="summary-card-title">Impact Summary</h4>
                      </div>
                      <div className="kv-list">
                        <div className="kv-row">
                          <span className="kv-label">Observed</span>
                          <span className="kv-value">
                            {formatNullableText(incident.impact?.observed)}
                          </span>
                        </div>
                        <div className="kv-row">
                          <span className="kv-label">Potential</span>
                          <span className="kv-value">
                            {formatNullableText(incident.impact?.potential)}
                          </span>
                        </div>
                        <div className="kv-row">
                          <span className="kv-label">Users Failed Requests</span>
                          <span className="kv-value mono tabular-nums">
                            {formatNullableMetric(incident.impact?.users_failed_requests)}
                          </span>
                        </div>
                        <div className="kv-row">
                          <span className="kv-label">Attempts</span>
                          <span className="kv-value mono tabular-nums">
                            {formatNullableMetric(incident.impact?.attempts)}
                          </span>
                        </div>
                      </div>
                    </article>

                    <article className="summary-card">
                      <div className="summary-card-header">
                        <h4 className="summary-card-title">Attribution Preview</h4>
                        <StatusBadge
                          label={incident.attribution?.decision ?? null}
                          tone={
                            incident.attribution?.decision === "confirmed"
                              ? "success"
                              : incident.attribution?.decision === "proposed"
                                ? "info"
                                : incident.attribution?.decision === "abstained"
                                  ? "warning"
                                  : "neutral"
                          }
                        />
                      </div>
                      <div className="kv-list">
                        <div className="kv-row">
                          <span className="kv-label">Decision</span>
                          <span className="kv-value mono">
                            {formatNullableText(incident.attribution?.decision)}
                          </span>
                        </div>
                        {topCandidate ? (
                          <>
                            <div className="kv-row">
                              <span className="kv-label">Top Entity</span>
                              <span className="kv-value mono">{topCandidate.entity}</span>
                            </div>
                            <div className="kv-row">
                              <span className="kv-label">Mechanism</span>
                              <span className="kv-value mono">{topCandidate.mechanism}</span>
                            </div>
                            <div className="kv-row">
                              <span className="kv-label">Score</span>
                              <span className="kv-value mono tabular-nums">
                                {formatNullableMetric(topCandidate.score)}
                              </span>
                            </div>
                          </>
                        ) : (
                          <div className="kv-row">
                            <span className="kv-label">Top Candidate</span>
                            <span className="kv-value">Unknown</span>
                          </div>
                        )}
                      </div>
                      <p className="roadmap-note">
                        Step F5 panel: ranked causal candidates, evidence provenance, and field
                        diffs.
                      </p>
                    </article>

                    <article className="summary-card">
                      <div className="summary-card-header">
                        <h4 className="summary-card-title">Recovery Plans &amp; Verification</h4>
                        <StatusBadge
                          label={`${incident.plans.length} plan${incident.plans.length === 1 ? "" : "s"}`}
                          tone={incident.plans.length > 0 ? "info" : "neutral"}
                        />
                      </div>
                      <div className="kv-list">
                        <div className="kv-row">
                          <span className="kv-label">Plans Count</span>
                          <span className="kv-value mono tabular-nums">
                            {incident.plans.length}
                          </span>
                        </div>
                        <div className="kv-row">
                          <span className="kv-label">Latest Approval State</span>
                          <span className="kv-value mono">
                            {formatNullableText(
                              incident.plans[incident.plans.length - 1]?.approval_state,
                            )}
                          </span>
                        </div>
                        <div className="kv-row">
                          <span className="kv-label">Verification Disposition</span>
                          <span className="kv-value mono">
                            {formatNullableText(incident.verification?.disposition)}
                          </span>
                        </div>
                        <div className="kv-row">
                          <span className="kv-label">Budget Basis</span>
                          <span className="kv-value mono">
                            {formatNullableText(incident.budget?.basis)}
                          </span>
                        </div>
                      </div>
                      <p className="roadmap-note">
                        Steps F6–F7 panels: GuardTrace evaluation, human approvals, remediation
                        execution, and agent trajectory replay.
                      </p>
                    </article>
                  </div>
                </section>

                <section className="detail-section" aria-labelledby="allowed-actions-heading">
                  <h3 id="allowed-actions-heading" className="detail-section-title">
                    Allowed Backend Actions (Read-Only)
                  </h3>
                  <AllowedActionsList actions={incident.allowed_actions} />
                </section>
                  </>
                ) : null}

                {activeTab === "slo_topology" ? (
                  <div className="desk-tab-stack" role="tabpanel" aria-label="SLO, Impact and Topology">
                    <SliPanel
                      sliSummary={incident.sli_summary}
                      budget={incident.budget}
                      sliRefs={incident.sli_refs}
                      gaps={incident.gaps}
                    />
                    <ImpactPanel
                      impact={incident.impact}
                      scope={incident.scope}
                      severity={incident.severity}
                      severityReason={incident.severity_reason}
                    />
                    <TopologyView
                      scope={incident.scope}
                      attribution={incident.attribution}
                      plans={incident.plans}
                      degradedSources={incident.degraded_sources}
                    />
                  </div>
                ) : null}

                {activeTab === "evidence_attribution" ? (
                  <div className="desk-tab-stack" role="tabpanel" aria-label="Evidence and Root Cause">
                    <AttributionPanel
                      attribution={incident.attribution}
                      incidentId={incident.incident_id}
                      version={incident.version}
                      mode={mode}
                    />
                    <EvidenceExplorer
                      client={client}
                      mode={mode}
                      incident={incident}
                    />
                  </div>
                ) : null}

                {activeTab === "trajectory_controls" ? (
                  <div className="desk-tab-stack" role="tabpanel" aria-label="AI Trajectory and Controls">
                    <AutonomyControls
                      client={client}
                      mode={mode}
                      incident={incident}
                      killSwitch={killSwitch}
                      platformHealth={platformHealth}
                      onStateChanged={() => {
                        onControlStateChanged?.();
                        void refreshNow();
                      }}
                    />
                    <TrajectoryPanel
                      client={client}
                      mode={mode}
                      incidentId={incident.incident_id}
                      onInvestigationComplete={() => void refreshNow()}
                    />
                  </div>
                ) : null}
              </div>
            ) : null}
          </section>
        </div>
      )}
    </div>
  );
}
