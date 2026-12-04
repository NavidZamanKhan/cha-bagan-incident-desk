import { useEffect, useState, type FormEvent } from "react";
import type { RunReading, ScenarioSummary } from "../api/index.ts";
import { formatNullableMetric, formatNullableText } from "../components/IncidentBadges.tsx";
import {
  DegradedBadge,
  EmptyState,
  ErrorBanner,
  LoadingState,
  StatusBadge,
} from "../components/StatusStates.tsx";
import { useScenarioLauncher } from "../hooks/useDeskData.ts";
import type { ScenariosPageProps } from "../state/f3Contracts.ts";

const RUN_READINGS: readonly { value: RunReading; label: string }[] = [
  { value: "corrected", label: "corrected (default)" },
  { value: "part1", label: "part1" },
  { value: "advanced", label: "advanced" },
  { value: "fault", label: "fault" },
  { value: "supplement", label: "supplement" },
];

function parseOptionalSeed(raw: string): { valid: boolean; value: number | null } {
  const trimmed = raw.trim();
  if (trimmed.length === 0) {
    return { valid: true, value: null };
  }
  if (!/^-?\d+$/.test(trimmed)) {
    return { valid: false, value: null };
  }
  const parsed = Number(trimmed);
  if (!Number.isSafeInteger(parsed)) {
    return { valid: false, value: null };
  }
  return { valid: true, value: parsed };
}

export function ScenariosPage({ client, mode, onOpenIncident }: ScenariosPageProps) {
  const { state, reloadCatalog, launchScenario, retryLastLaunch, refreshActiveRun } =
    useScenarioLauncher(client, mode);

  const scenarios: readonly ScenarioSummary[] = state.catalog?.scenarios ?? [];

  const [datasetRef, setDatasetRef] = useState<string>("");
  const [reading, setReading] = useState<RunReading>("corrected");
  const [seedInput, setSeedInput] = useState<string>("");

  useEffect(() => {
    if (scenarios.length === 0) {
      setDatasetRef("");
      return;
    }
    const stillExists = scenarios.some((item) => item.dataset_ref === datasetRef);
    if (!stillExists) {
      setDatasetRef(scenarios[0].dataset_ref);
    }
  }, [scenarios, datasetRef]);

  const parsedSeed = parseOptionalSeed(seedInput);
  const selectedScenario = scenarios.find((item) => item.dataset_ref === datasetRef) ?? null;

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (state.launching || !datasetRef || !parsedSeed.valid) {
      return;
    }
    void launchScenario({
      dataset_ref: datasetRef,
      reading,
      seed: parsedSeed.value,
    });
  };

  const activeRun = state.activeRun;
  const suppressed = state.suppressedObservation;

  return (
    <div className="scenarios-page">
      <section className="panel scenario-launcher-panel" aria-labelledby="scenario-launcher-heading">
        <div className="section-header-row">
          <div>
            <h2 id="scenario-launcher-heading" className="section-title">
              Scenario Catalog &amp; Replay Launcher
            </h2>
            <p className="section-subtitle">
              Catalog source:{" "}
              <span className="mono">{mode === "mock" ? "MOCK MODE" : "LIVE API"}</span>
              {state.catalog ? (
                <>
                  {" "}
                  &middot; Default reading:{" "}
                  <span className="mono">{formatNullableText(state.catalog.reading)}</span>
                </>
              ) : null}
            </p>
          </div>
          <button
            type="button"
            className="btn-secondary"
            disabled={state.loadingCatalog}
            onClick={() => void reloadCatalog()}
          >
            {state.loadingCatalog ? "Reloading Catalog..." : "Reload Catalog"}
          </button>
        </div>

        {state.loadingCatalog && !state.catalog ? (
          <LoadingState label="Loading scenario catalog..." />
        ) : null}

        {state.catalogError ? (
          <ErrorBanner
            error={state.catalogError.error}
            message={state.catalogError.message}
            detail={state.catalogError.detail}
            onRetry={() => void reloadCatalog()}
          />
        ) : null}

        {!state.loadingCatalog && !state.catalogError && scenarios.length === 0 ? (
          <EmptyState
            title="No scenarios available"
            description="The backend catalog returned no runnable scenarios for the active data mode."
            action={
              <button
                type="button"
                className="btn-secondary"
                onClick={() => void reloadCatalog()}
              >
                Reload Catalog
              </button>
            }
          />
        ) : null}

        {scenarios.length > 0 ? (
          <>
            <div className="scenario-catalog-grid" role="list" aria-label="Available scenarios">
              {scenarios.map((scenario) => {
                const isSelected = scenario.dataset_ref === datasetRef;
                return (
                  <button
                    key={scenario.dataset_ref}
                    type="button"
                    role="listitem"
                    className={
                      isSelected
                        ? "scenario-catalog-item scenario-catalog-item--selected"
                        : "scenario-catalog-item"
                    }
                    aria-pressed={isSelected}
                    disabled={state.launching}
                    onClick={() => setDatasetRef(scenario.dataset_ref)}
                  >
                    <div className="scenario-catalog-item-head">
                      <span className="mono scenario-id-tag">{scenario.id}</span>
                      {isSelected ? <StatusBadge label="Selected" tone="info" /> : null}
                    </div>
                    <div className="scenario-catalog-title">{scenario.title}</div>
                    <div className="mono scenario-dataset-ref">{scenario.dataset_ref}</div>
                  </button>
                );
              })}
            </div>

            <form className="scenario-form" onSubmit={handleSubmit} noValidate>
              <div className="form-field form-field--wide">
                <label htmlFor="scenario-dataset-select" className="form-label">
                  Scenario Dataset (<span className="mono">dataset_ref</span>)
                </label>
                <select
                  id="scenario-dataset-select"
                  className="form-select mono"
                  value={datasetRef}
                  disabled={state.launching}
                  onChange={(event) => setDatasetRef(event.target.value)}
                >
                  {scenarios.map((scenario) => (
                    <option key={scenario.dataset_ref} value={scenario.dataset_ref}>
                      {scenario.id} — {scenario.title} ({scenario.dataset_ref})
                    </option>
                  ))}
                </select>
                {selectedScenario ? (
                  <span className="form-hint">
                    Selected: <strong>{selectedScenario.title}</strong>
                  </span>
                ) : null}
              </div>

              <div className="form-field">
                <label htmlFor="scenario-reading-select" className="form-label">
                  Reading
                </label>
                <select
                  id="scenario-reading-select"
                  className="form-select"
                  value={reading}
                  disabled={state.launching}
                  onChange={(event) => setReading(event.target.value as RunReading)}
                >
                  {RUN_READINGS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </div>

              <div className="form-field">
                <label htmlFor="scenario-seed-input" className="form-label">
                  Seed (optional integer)
                </label>
                <input
                  id="scenario-seed-input"
                  type="number"
                  step={1}
                  inputMode="numeric"
                  className="form-input mono tabular-nums"
                  placeholder="Default"
                  value={seedInput}
                  disabled={state.launching}
                  aria-invalid={!parsedSeed.valid}
                  onChange={(event) => setSeedInput(event.target.value)}
                />
                {!parsedSeed.valid ? (
                  <span className="form-error" role="alert">
                    Seed must be a whole integer or left blank.
                  </span>
                ) : null}
              </div>

              <div className="form-actions">
                <button
                  type="submit"
                  className="btn-primary"
                  disabled={state.launching || !datasetRef || !parsedSeed.valid}
                >
                  {state.launching ? "Launching Run..." : "Launch Run"}
                </button>
              </div>
            </form>
          </>
        ) : null}

        {state.launchError ? (
          <div className="launch-error-block">
            <ErrorBanner
              error={state.launchError.error}
              message={state.launchError.message}
              detail={state.launchError.detail}
            />
            {state.lastLaunchIdempotencyKey !== null ? (
              <div className="retry-banner-actions">
                <span className="retry-key-label">
                  Idempotency-Key:{" "}
                  <code className="mono">{state.lastLaunchIdempotencyKey}</code>
                </span>
                <button
                  type="button"
                  className="btn-secondary"
                  disabled={state.launching}
                  onClick={() => void retryLastLaunch()}
                >
                  {state.launching
                    ? "Retrying..."
                    : "Retry with Same Idempotency Key"}
                </button>
              </div>
            ) : null}
          </div>
        ) : null}
      </section>

      <section className="panel run-status-card" aria-labelledby="run-status-heading">
        <div className="section-header-row">
          <div>
            <h2 id="run-status-heading" className="section-title">
              Active Replay Run Status
            </h2>
            <p className="section-subtitle">
              Backend run execution state is displayed verbatim without client-side recomputation.
            </p>
          </div>
          {activeRun ? (
            <button
              type="button"
              className="btn-secondary"
              disabled={state.launching}
              onClick={() => void refreshActiveRun()}
            >
              {state.pollingRun ? "Polling..." : "Refresh Run Status"}
            </button>
          ) : null}
        </div>

        {state.runError ? (
          <ErrorBanner
            error={state.runError.error}
            message={state.runError.message}
            detail={state.runError.detail}
            onRetry={() => void refreshActiveRun()}
          />
        ) : null}

        {state.activeRunOutcome === "idle" && !activeRun ? (
          <EmptyState
            title="No run launched yet"
            description="Select a scenario from the catalog and click Launch Run to track processing, incident creation, or suppressed observations."
          />
        ) : null}

        {activeRun ? (
          <div className="run-status-body">
            <div className="run-status-badges">
              <StatusBadge label={activeRun.status} category="processing" prefix="Run Status" />
              {state.activeRunOutcome === "processing" ? (
                <StatusBadge
                  label={state.pollingRun ? "Processing & Polling" : "Processing"}
                  tone="info"
                  prefix="Outcome"
                />
              ) : null}
              {state.activeRunOutcome === "incident_created" ? (
                <StatusBadge label="Incident Created" tone="success" prefix="Outcome" />
              ) : null}
              {state.activeRunOutcome === "suppressed" ? (
                <StatusBadge label="Suppressed / No Page" tone="warning" prefix="Outcome" />
              ) : null}
              {state.activeRunOutcome === "failed" ? (
                <StatusBadge label="Failed" tone="critical" prefix="Outcome" />
              ) : null}
              {activeRun.replayed ? <StatusBadge label="Replayed" tone="neutral" /> : null}
              {activeRun.provisional ? <StatusBadge label="Provisional" tone="warning" /> : null}
            </div>

            {activeRun.status === "degraded" ? (
              <DegradedBadge
                status="Run Completed Degraded"
                reason={activeRun.detail ?? "Backend reported degraded telemetry during this run."}
              />
            ) : null}

            {state.activeRunOutcome === "processing" ? (
              <div className="run-outcome-banner run-outcome-banner--processing" role="status">
                <strong>Run is actively processing ({activeRun.status}).</strong>
                <p className="run-outcome-text">
                  Waiting for backend completion before determining whether an incident is created
                  or suppressed. Polling <span className="mono">GET /api/v1/runs/{activeRun.id}</span>
                  ...
                </p>
              </div>
            ) : null}

            {state.activeRunOutcome === "incident_created" && activeRun.incident_id ? (
              <div className="run-outcome-banner run-outcome-banner--created" role="status">
                <div>
                  <strong>Incident Created</strong>
                  <p className="run-outcome-text">
                    Backend created incident{" "}
                    <code className="mono">{activeRun.incident_id}</code> for run{" "}
                    <code className="mono">{activeRun.id}</code>.
                  </p>
                </div>
                <button
                  type="button"
                  className="btn-primary"
                  onClick={() => {
                    if (activeRun.incident_id) {
                      onOpenIncident(activeRun.incident_id);
                    }
                  }}
                >
                  Open in Command Desk
                </button>
              </div>
            ) : null}

            {state.activeRunOutcome === "suppressed" ? (
              <div className="run-outcome-banner run-outcome-banner--suppressed" role="status">
                <div className="run-outcome-header">
                  <strong>Suppressed / No-Page Outcome</strong>
                  <span className="mono">incident_id: null</span>
                </div>
                <p className="run-outcome-text">
                  This completed run did not open an incident (<span className="mono">incident_id: null</span>).
                </p>
                {suppressed ? (
                  <div className="suppressed-observation-box">
                    <div className="kv-list">
                      <div className="kv-row">
                        <span className="kv-label">Decision</span>
                        <span className="kv-value mono">
                          {formatNullableText(suppressed.decision)}
                        </span>
                      </div>
                      <div className="kv-row">
                        <span className="kv-label">SLI Quality</span>
                        <span className="kv-value">
                          <StatusBadge label={suppressed.sli.quality} category="quality" />
                        </span>
                      </div>
                      <div className="kv-row">
                        <span className="kv-label">SLI Coverage</span>
                        <span className="kv-value mono tabular-nums">
                          {formatNullableMetric(suppressed.sli.coverage)}
                        </span>
                      </div>
                      <div className="kv-row">
                        <span className="kv-label">SLI Counts (good / bad / total)</span>
                        <span className="kv-value mono tabular-nums">
                          {formatNullableMetric(suppressed.sli.good)} /{" "}
                          {formatNullableMetric(suppressed.sli.bad)} /{" "}
                          {formatNullableMetric(suppressed.sli.total)}
                        </span>
                      </div>
                      <div className="kv-row">
                        <span className="kv-label">Exclusions Applied</span>
                        <span className="kv-value mono tabular-nums">
                          {suppressed.sli.exclusions.length}
                        </span>
                      </div>
                    </div>

                    {suppressed.gaps.length > 0 ? (
                      <div className="suppressed-gaps">
                        <DegradedBadge
                          status="Observation Gaps"
                          reason={`${suppressed.gaps.length} gap${suppressed.gaps.length === 1 ? "" : "s"} reported by backend`}
                        />
                        <ul className="gaps-list">
                          {suppressed.gaps.map((gap) => (
                            <li key={gap} className="mono">
                              {gap}
                            </li>
                          ))}
                        </ul>
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <p className="run-outcome-note">
                    No supplementary suppressed-observation record was returned by the backend for
                    this run.
                  </p>
                )}
              </div>
            ) : null}

            {state.activeRunOutcome === "failed" ? (
              <div className="run-outcome-banner run-outcome-banner--failed" role="alert">
                <strong>Run Failed</strong>
                <p className="run-outcome-text">
                  Backend reported run failure for <code className="mono">{activeRun.id}</code>.
                  Detail: {formatNullableText(activeRun.detail)}
                </p>
              </div>
            ) : null}

            <dl className="detail-meta-grid">
              <div className="meta-item">
                <dt>Run ID</dt>
                <dd className="mono">{activeRun.id}</dd>
              </div>
              <div className="meta-item">
                <dt>Dataset Ref</dt>
                <dd className="mono">{activeRun.dataset_ref}</dd>
              </div>
              <div className="meta-item">
                <dt>Reading</dt>
                <dd className="mono">{activeRun.reading}</dd>
              </div>
              <div className="meta-item">
                <dt>Seed</dt>
                <dd className="mono tabular-nums">{formatNullableMetric(activeRun.seed)}</dd>
              </div>
              <div className="meta-item">
                <dt>Clock Mode</dt>
                <dd className="mono">{activeRun.clock_mode}</dd>
              </div>
              <div className="meta-item">
                <dt>Adapter Profile</dt>
                <dd className="mono">{formatNullableText(activeRun.adapter_profile)}</dd>
              </div>
              <div className="meta-item">
                <dt>Config Version</dt>
                <dd className="mono">{formatNullableText(activeRun.config_version)}</dd>
              </div>
              <div className="meta-item">
                <dt>Incident ID</dt>
                <dd className="mono">
                  {activeRun.incident_id ? activeRun.incident_id : "null"}
                </dd>
              </div>
            </dl>
          </div>
        ) : null}
      </section>
    </div>
  );
}
