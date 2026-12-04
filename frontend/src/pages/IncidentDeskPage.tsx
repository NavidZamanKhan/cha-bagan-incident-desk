import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import type { LifecycleState, Severity } from "../api/index.ts";
import { AttributionPanel } from "../components/AttributionPanel.tsx";
import { AutonomyControls, PlanGuardrails } from "../components/AutonomyControls.tsx";
import { EvidenceExplorer } from "../components/EvidenceExplorer.tsx";
import { ImpactPanel } from "../components/ImpactPanel.tsx";
import {
  AllowedActionsList,
  GapsAndDegradationNotice,
  IncidentStatusStrip,
  SeverityIndicator,
  formatNullableText,
} from "../components/IncidentBadges.tsx";
import { IncidentList } from "../components/IncidentList.tsx";
import { IncidentTriageBrief } from "../components/IncidentTriageBrief.tsx";
import { RecoveryPlanPanel } from "../components/RecoveryPlanPanel.tsx";
import { SliPanel } from "../components/SliPanel.tsx";
import { EmptyState, ErrorBanner, LoadingState, StatusBadge } from "../components/StatusStates.tsx";
import { TopologyView } from "../components/TopologyView.tsx";
import { TrajectoryPanel } from "../components/TrajectoryPanel.tsx";
import { VerificationClosurePanel } from "../components/VerificationClosurePanel.tsx";
import { useIncidentDesk } from "../hooks/useDeskData.ts";
import type { IncidentDeskPageProps } from "../state/f3Contracts.ts";
import type { DeskTargetTab } from "../state/triageViewModel.ts";

type IncidentDetailTab = DeskTargetTab;

const DETAIL_TABS: readonly { id: IncidentDetailTab; label: string }[] = [
  { id: "overview", label: "Overview" },
  { id: "slo_topology", label: "SLO, Impact & Topology" },
  { id: "evidence_attribution", label: "Evidence & Root Cause" },
  { id: "trajectory_controls", label: "AI Trajectory & Controls" },
  { id: "approvals_recovery", label: "Approvals & Recovery" },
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
  onNavigateSection,
  focusIncidentId,
}: IncidentDeskPageProps & {
  onNavigateSection?: (section: "review" | "platform") => void;
  focusIncidentId?: string | null;
}) {
  const [tabSelection, setTabSelection] = useState<{ incidentId: string; tab: IncidentDetailTab } | null>(null);
  const [evidenceSelection, setEvidenceSelection] = useState<{ incidentId: string; ref: string } | null>(null);
  const tabButtonRefs = useRef<Partial<Record<IncidentDetailTab, HTMLButtonElement | null>>>({});
  const incidentHeadingRef = useRef<HTMLHeadingElement>(null);

  const { state, filteredIncidents, setFilters, resetFilters, refreshNow } = useIncidentDesk(
    client,
    mode,
    selectedIncidentId,
    onSelectIncident,
  );

  const activeIncidentId = state.activeIncident?.incident_id;
  const activeTab = tabSelection && tabSelection.incidentId === activeIncidentId ? tabSelection.tab : "overview";
  const requestedEvidenceRef = evidenceSelection && evidenceSelection.incidentId === activeIncidentId ? evidenceSelection.ref : null;

  useEffect(() => {
    if (focusIncidentId && focusIncidentId === activeIncidentId) incidentHeadingRef.current?.focus();
  }, [activeIncidentId, focusIncidentId]);

  const openTab = (tab: IncidentDetailTab) => {
    if (activeIncidentId) setTabSelection({ incidentId: activeIncidentId, tab });
    tabButtonRefs.current[tab]?.focus();
  };

  const handleInspectEvidenceRef = (ref: string) => {
    if (activeIncidentId) setEvidenceSelection({ incidentId: activeIncidentId, ref });
    openTab("evidence_attribution");
  };

  const handleTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    let nextIndex: number | null = null;
    if (event.key === "ArrowRight") {
      nextIndex = (index + 1) % DETAIL_TABS.length;
    } else if (event.key === "ArrowLeft") {
      nextIndex = (index - 1 + DETAIL_TABS.length) % DETAIL_TABS.length;
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = DETAIL_TABS.length - 1;
    }
    if (nextIndex !== null) {
      event.preventDefault();
      const targetTab = DETAIL_TABS[nextIndex].id;
      openTab(targetTab);
    }
  };

  const hasActiveFilters =
    state.filters.severity !== "ALL" ||
    state.filters.lifecycle !== "ALL" ||
    state.filters.query.trim().length > 0;

  const showWorkspaceEmpty =
    !state.loadingList && !state.listError && state.incidents.length === 0;

  const incident = state.activeIncident;
  const scope = incident ? [
    ["Environment", incident.scope.environment],
    ["Service", incident.scope.service],
    ["Route", incident.scope.route],
    ["Cluster", incident.scope.cluster],
    ["Merchant", incident.scope.merchant],
    ["Subset", incident.scope.subset],
    ["Pod", incident.scope.pod],
    ["Reporter", incident.scope.reporter],
  ].filter(([, value]) => value) : [];

  return (
    <div className="incident-desk-page">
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
            <section className="panel desk-filter-bar" aria-label="Incident filters and controls">
              <div className="desk-filter-controls">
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

                <div className="desk-filter-actions">
                  <button
                    type="button"
                    className="btn-secondary"
                    disabled={state.loadingList && state.incidents.length === 0}
                    onClick={() => void refreshNow()}
                  >
                    {state.loadingList ? "Refreshing..." : "Refresh"}
                  </button>
                  {hasActiveFilters ? (
                    <button type="button" className="btn-secondary" onClick={resetFilters}>Reset Filters</button>
                  ) : null}
                </div>
              </div>

              <div className="desk-filter-meta">
                <span className="tabular-nums">
                  Showing <strong>{filteredIncidents.length}</strong> of{" "}
                  <strong>{state.incidents.length}</strong> incidents
                </span>
                <span>
                  Last updated:{" "}
                  <span className="mono tabular-nums">{formatNullableText(state.lastUpdatedAt)}</span>
                </span>
              </div>
            </section>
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
              <div key={incident.incident_id} className="panel detail-panel">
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
                      <h2 ref={incidentHeadingRef} tabIndex={-1} className="detail-incident-id mono">{incident.incident_id}</h2>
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
                      compact
                    />
                  </div>

                  <IncidentStatusStrip
                    lifecycle={incident.lifecycle}
                    processing={incident.processing}
                    decision={incident.decision}
                  />
                  {scope.length ? (
                    <ul className="desk-scope" aria-label="Affected scope">
                      {scope.map(([label, value]) => <li key={label}><strong>{label}</strong> {value}</li>)}
                    </ul>
                  ) : null}
                </header>

                <div
                  className="desk-detail-tabs"
                  role="tablist"
                  aria-label="Incident workspace views"
                >
                  {DETAIL_TABS.map((tab, index) => {
                    const selected = activeTab === tab.id;
                    return (
                      <button
                        key={tab.id}
                        ref={(el) => {
                          tabButtonRefs.current[tab.id] = el;
                        }}
                        id={`tab-${tab.id}`}
                        type="button"
                        role="tab"
                        aria-selected={selected}
                        aria-controls={`panel-${tab.id}`}
                        tabIndex={selected ? 0 : -1}
                        className="desk-detail-tab"
                        onClick={() => openTab(tab.id)}
                        onKeyDown={(event) => handleTabKeyDown(event, index)}
                      >
                        {tab.label}
                      </button>
                    );
                  })}
                </div>

                {activeTab === "overview" ? (
                  <div
                    id="panel-overview"
                    role="tabpanel"
                    aria-labelledby="tab-overview"
                    className="desk-tab-stack"
                  >
                    <IncidentTriageBrief
                      client={client}
                      mode={mode}
                      incident={incident}
                      killSwitch={killSwitch}
                      platformHealth={platformHealth}
                      onSelectTab={openTab}
                      onNavigateSection={onNavigateSection}
                    />

                    {incident.allowed_actions.length > 0 ? (
                      <section className="detail-section" aria-labelledby="allowed-actions-heading">
                        <h3 id="allowed-actions-heading" className="detail-section-title">Allowed backend actions</h3>
                        <AllowedActionsList actions={incident.allowed_actions} />
                      </section>
                    ) : null}
                  </div>
                ) : null}

                {activeTab === "slo_topology" ? (
                  <div
                    id="panel-slo_topology"
                    className="desk-tab-stack"
                    role="tabpanel"
                    aria-labelledby="tab-slo_topology"
                  >
                    <SliPanel
                      sliSummary={incident.sli_summary}
                      budget={incident.budget}
                      sliRefs={incident.sli_refs}
                      gaps={incident.gaps}
                    />
                    <ImpactPanel impact={incident.impact} />
                    <TopologyView
                      scope={incident.scope}
                      attribution={incident.attribution}
                      plans={incident.plans}
                      degradedSources={incident.degraded_sources}
                    />
                  </div>
                ) : null}

                {activeTab === "evidence_attribution" ? (
                  <div
                    id="panel-evidence_attribution"
                    className="desk-tab-stack"
                    role="tabpanel"
                    aria-labelledby="tab-evidence_attribution"
                  >
                    <AttributionPanel
                      attribution={incident.attribution}
                      incidentId={incident.incident_id}
                      version={incident.version}
                      mode={mode}
                      onInspectEvidenceRef={handleInspectEvidenceRef}
                    />
                    <EvidenceExplorer
                      client={client}
                      mode={mode}
                      incident={incident}
                      requestedRef={requestedEvidenceRef}
                      onRequestedRefHandled={() => setEvidenceSelection(null)}
                    />
                  </div>
                ) : null}

                {activeTab === "trajectory_controls" ? (
                  <div
                    id="panel-trajectory_controls"
                    className="desk-tab-stack"
                    role="tabpanel"
                    aria-labelledby="tab-trajectory_controls"
                  >
                    <PlanGuardrails incident={incident} onInspect={handleInspectEvidenceRef} />
                    <TrajectoryPanel
                      client={client}
                      mode={mode}
                      incidentId={incident.incident_id}
                      onInvestigationComplete={() => void refreshNow()}
                      onInspectEvidenceRef={handleInspectEvidenceRef}
                    />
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
                  </div>
                ) : null}

                {activeTab === "approvals_recovery" ? (
                  <div
                    id="panel-approvals_recovery"
                    className="desk-tab-stack"
                    role="tabpanel"
                    aria-labelledby="tab-approvals_recovery"
                  >
                    <RecoveryPlanPanel
                      onInspectEvidenceRef={handleInspectEvidenceRef}
                      snapshotUnavailable={Boolean(state.detailError)}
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
                    <VerificationClosurePanel
                      onRefresh={() => void refreshNow()}
                      snapshotUnavailable={state.loadingDetail || Boolean(state.detailError)}
                      client={client}
                      mode={mode}
                      incident={incident}
                      platformHealth={platformHealth}
                      onStateChanged={() => {
                        onControlStateChanged?.();
                        void refreshNow();
                      }}
                    />
                  </div>
                ) : null}

                {incident.gaps.length || incident.degraded_sources.length ? (
                  <details className="desk-gap-details">
                    <summary>Data gaps and degraded sources</summary>
                    <GapsAndDegradationNotice gaps={incident.gaps} degradedSources={incident.degraded_sources} />
                  </details>
                ) : null}
              </div>
            ) : null}
          </section>
        </div>
      )}
    </div>
  );
}
