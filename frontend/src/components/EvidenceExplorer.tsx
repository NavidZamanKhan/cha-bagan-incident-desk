import { useEffect, useMemo, useRef, useState } from "react";
import type { EvidenceRef } from "../api/index.ts";
import {
  EvidenceLookupController,
  collectIncidentEvidenceRefs,
  createInitialEvidenceLookupState,
  filterEvidenceRefs,
  type EvidenceLookupState,
} from "../state/evidenceViewModel.ts";
import type { EvidenceExplorerProps } from "../state/f456Contracts.ts";
import { formatNullableText } from "./IncidentBadges.tsx";
import { EmptyState, ErrorBanner, LoadingState, StatusBadge } from "./StatusStates.tsx";
import "../styles/f5_evidence.css";

function formatWindowSummary(evidence: EvidenceRef): string {
  const win = evidence.window;
  if (!win) {
    return "Unknown";
  }
  const base = `${win.start} -> ${win.end}`;
  if (typeof win.step_s === "number" && Number.isFinite(win.step_s)) {
    return `${base} (step ${win.step_s}s)`;
  }
  return base;
}

function formatRawPreview(raw: Record<string, unknown>): string {
  try {
    return JSON.stringify(raw, null, 2);
  } catch {
    return String(raw);
  }
}

export function EvidenceExplorer({
  client,
  mode,
  incident,
  requestedRef = null,
  onRequestedRefHandled,
}: EvidenceExplorerProps & { requestedRef?: string | null; onRequestedRefHandled: () => void }) {
  const incidentRefs = useMemo(() => collectIncidentEvidenceRefs(incident), [incident]);
  const [filterQuery, setFilterQuery] = useState<string>("");

  const controllerRef = useRef<EvidenceLookupController | null>(null);
  if (controllerRef.current === null || controllerRef.current.isDisposed()) {
    controllerRef.current = new EvidenceLookupController(client, mode, incident.incident_id);
  }

  const [lookupState, setLookupState] = useState<EvidenceLookupState>(() =>
    controllerRef.current
      ? controllerRef.current.getState()
      : createInitialEvidenceLookupState(incident.incident_id, mode),
  );

  useEffect(() => {
    let controller = controllerRef.current;
    if (controller === null || controller.isDisposed()) {
      controller = new EvidenceLookupController(client, mode, incident.incident_id);
      controllerRef.current = controller;
    }

    const unsubscribe = controller.subscribe(setLookupState);
    setLookupState(controller.getState());

    return () => {
      unsubscribe();
      controller.dispose();
    };
    // Mount/unmount lifecycle; context switches are handled in the effect below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const firstRef = incidentRefs[0] ?? null;
  const headingRef = useRef<HTMLHeadingElement>(null);
  const handleRequestedRef = useRef(onRequestedRefHandled);
  handleRequestedRef.current = onRequestedRefHandled;

  useEffect(() => {
    const controller = controllerRef.current;
    if (controller !== null && !controller.isDisposed()) {
      controller.setContext(client, mode, incident.incident_id);
    }
    setFilterQuery("");
  }, [client, mode, incident.incident_id]);

  useEffect(() => {
    const controller = controllerRef.current;
    if (!controller || controller.isDisposed()) return;
    if (requestedRef) {
      setFilterQuery("");
      void controller.inspectRef(requestedRef);
      headingRef.current?.focus();
      handleRequestedRef.current();
    } else if (firstRef && controller.getState().selectedRef === null) {
      void controller.inspectRef(firstRef);
    }
  }, [client, mode, incident.incident_id, requestedRef, firstRef]);

  const selectedRef = lookupState.selectedRef;
  const allRefs = selectedRef && !incidentRefs.includes(selectedRef) ? [selectedRef, ...incidentRefs] : incidentRefs;
  const filteredRefs = filterEvidenceRefs(allRefs, filterQuery);
  const activeEntry = selectedRef !== null ? (lookupState.entries[selectedRef] ?? null) : null;
  const inspectedEvidence = activeEntry?.data ?? null;

  const handleSelectRef = (ref: string) => {
    const controller = controllerRef.current;
    if (controller !== null && !controller.isDisposed()) {
      void controller.inspectRef(ref);
    }
  };

  const handleReloadActive = () => {
    const controller = controllerRef.current;
    if (controller !== null && !controller.isDisposed()) {
      void controller.retryActive();
    }
  };

  return (
    <section className="panel f5-panel" aria-label="Evidence Explorer">
      <div className="section-header-row">
        <div>
          <h3 ref={headingRef} tabIndex={-1} className="section-title">Evidence Explorer</h3>
          <p className="section-subtitle">
            Select an evidence reference to inspect its source and provenance.
          </p>
        </div>

        <div className="f5-header-badges">
          <StatusBadge
            label={`${allRefs.length} ref${allRefs.length === 1 ? "" : "s"}`}
            tone={allRefs.length > 0 ? "info" : "neutral"}
          />
        </div>
      </div>

      {allRefs.length === 0 ? (
        <EmptyState
          title="No backend evidence references recorded"
          description="This incident currently reports no SLI, attribution finding, candidate, or recovery plan evidence_refs. References are never synthesized in the UI."
        />
      ) : (
        <div className="f5-explorer-grid">
          <div className="f5-ref-column">
            <div className="form-field">
              <label htmlFor={`evidence-filter-${incident.incident_id}`} className="form-label">
                Filter evidence refs ({filteredRefs.length} / {allRefs.length})
              </label>
              <input
                id={`evidence-filter-${incident.incident_id}`}
                type="search"
                className="form-input mono"
                placeholder="Filter by ref ID..."
                value={filterQuery}
                onChange={(event) => setFilterQuery(event.target.value)}
              />
            </div>

            {filteredRefs.length === 0 ? (
              <div className="f5-inline-empty">
                <p className="state-description">
                  No evidence refs match <span className="mono">{filterQuery}</span>.
                </p>
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={() => setFilterQuery("")}
                >
                  Clear filter
                </button>
              </div>
            ) : (
              <ul className="f5-ref-list" aria-label="Incident evidence references">
                {filteredRefs.map((ref) => {
                  const entry = lookupState.entries[ref];
                  const isSelected = selectedRef === ref;

                  return (
                    <li key={ref}>
                      <button
                        type="button"
                        className={`f5-ref-item${isSelected ? " f5-ref-item--selected" : ""}`}
                        aria-pressed={isSelected}
                        onClick={() => handleSelectRef(ref)}
                      >
                        <span className="f5-ref-id mono">{ref}</span>
                        <span className="f5-ref-status">
                          {entry?.loading ? (
                            <StatusBadge label="Loading" tone="info" />
                          ) : entry?.error ? (
                            <StatusBadge label={entry.error.error} tone="critical" />
                          ) : entry?.data ? (
                            <StatusBadge label={entry.data.kind} tone="success" />
                          ) : (
                            <span className="f5-ref-hint">Inspect</span>
                          )}
                        </span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>

          <div className="f5-inspector-column" aria-live="polite">
            {activeEntry === null ? (
              <EmptyState
                title="Select an evidence reference"
                description="Choose an evidence ID from the list to retrieve its backend provenance, quality classification, digest, and raw payload preview."
              />
            ) : activeEntry.loading ? (
              <LoadingState label={`Fetching evidence ${activeEntry.ref}...`} />
            ) : activeEntry.error ? (
              <ErrorBanner
                error={activeEntry.error.error}
                message={activeEntry.error.message}
                detail={activeEntry.error.detail}
                onRetry={handleReloadActive}
              />
            ) : inspectedEvidence ? (
              <div className="f5-inspector-card">
                <div className="f5-inspector-header">
                  <div className="f5-inspector-title-group">
                    <h4 className="f5-inspector-id mono">{inspectedEvidence.id}</h4>
                    <div className="f5-header-badges">
                      <StatusBadge label={inspectedEvidence.kind} prefix="Kind" tone="info" />
                      <StatusBadge
                        label={inspectedEvidence.quality}
                        category="quality"
                        prefix="Quality"
                      />
                    </div>
                  </div>
                  <button type="button" className="btn-secondary" onClick={handleReloadActive}>
                    Refresh
                  </button>
                </div>

                <dl className="detail-meta-grid f5-meta-grid">
                  <div className="meta-item">
                    <dt>Run ID</dt>
                    <dd className="mono">{formatNullableText(inspectedEvidence.run_id)}</dd>
                  </div>
                  <div className="meta-item">
                    <dt>Entity Ref</dt>
                    <dd className="mono">{formatNullableText(inspectedEvidence.entity_ref)}</dd>
                  </div>
                  <div className="meta-item">
                    <dt>Source Ref</dt>
                    <dd className="mono">{formatNullableText(inspectedEvidence.source_ref)}</dd>
                  </div>
                  <div className="meta-item">
                    <dt>Adapter</dt>
                    <dd className="mono">{formatNullableText(inspectedEvidence.adapter)}</dd>
                  </div>
                  <div className="meta-item">
                    <dt>Join Method</dt>
                    <dd className="mono">{formatNullableText(inspectedEvidence.join_method)}</dd>
                  </div>
                  <div className="meta-item">
                    <dt>Observed At</dt>
                    <dd className="mono tabular-nums">
                      {formatNullableText(inspectedEvidence.observed_at)}
                    </dd>
                  </div>
                  <div className="meta-item">
                    <dt>Raw Digest</dt>
                    <dd className="mono">{formatNullableText(inspectedEvidence.raw_digest)}</dd>
                  </div>
                  <div className="meta-item">
                    <dt>Provenance</dt>
                    <dd>{formatNullableText(inspectedEvidence.provenance)}</dd>
                  </div>
                  {inspectedEvidence.window ? (
                    <div className="meta-item f5-meta-item--wide">
                      <dt>Window</dt>
                      <dd className="mono tabular-nums">
                        {formatWindowSummary(inspectedEvidence)}
                      </dd>
                    </div>
                  ) : null}
                </dl>

                {inspectedEvidence.raw ? (
                  <div className="f5-raw-block">
                    <div className="f5-subheading">Raw Payload Preview</div>
                    <pre className="f5-raw-pre mono">
                      {formatRawPreview(inspectedEvidence.raw)}
                    </pre>
                  </div>
                ) : (
                  <p className="f5-raw-absent">
                    No inline <span className="mono">raw</span> payload returned for this evidence
                    reference.
                  </p>
                )}
              </div>
            ) : null}
          </div>
        </div>
      )}
    </section>
  );
}
