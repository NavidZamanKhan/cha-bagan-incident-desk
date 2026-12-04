import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { EventEnvelope, IncidentView } from "../api/index.ts";
import { AuditTimeline } from "../components/AuditTimeline.tsx";
import {
  SeverityIndicator,
  formatNullableMetric,
  formatNullableText,
} from "../components/IncidentBadges.tsx";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  StatusBadge,
  type BadgeTone,
} from "../components/StatusStates.tsx";
import type { ReviewLearningPageProps, ReviewLearningState } from "../state/f78Contracts.ts";
import {
  ReviewLearningController,
  createInitialReviewLearningState,
  formatPirAsMarkdown,
} from "../state/reviewHealthStore.ts";
import "../styles/f8_review_health.css";

export type { ReviewLearningPageProps };

function formatBooleanLabel(value: boolean | null | undefined): string {
  if (value === true) return "Yes";
  if (value === false) return "No";
  return "Unknown";
}

function resolveVerificationTone(disposition: string | null | undefined): BadgeTone {
  switch ((disposition ?? "").toLowerCase()) {
    case "pass":
      return "success";
    case "fail":
      return "critical";
    case "hold":
      return "warning";
    default:
      return "neutral";
  }
}

function resolveReceiptTone(status: string): BadgeTone {
  switch (status.toLowerCase()) {
    case "applied":
    case "compensated":
      return "success";
    case "refused":
    case "failed":
      return "critical";
    case "pending":
      return "warning";
    default:
      return "neutral";
  }
}

interface ParsedMetricDisplay {
  key: string;
  label: string;
  valueText: string;
  hint: string;
}

const KNOWN_METRIC_DESCRIPTIONS: Readonly<Record<string, { label: string; hint: string }>> =
  Object.freeze({
    brier_score: {
      label: "Brier Score",
      hint: "0.00 is perfect; lower means confidence estimates closely match actual outcomes.",
    },
    accuracy: {
      label: "Attribution Accuracy",
      hint: "Share of labelled incidents where the top proposed root cause matched verified ground truth.",
    },
    calibration_error: {
      label: "Calibration Error (ECE)",
      hint: "Average gap between stated confidence and observed correctness; closer to 0.00 is better.",
    },
    ece: {
      label: "Expected Calibration Error",
      hint: "Average gap between stated confidence and observed correctness; closer to 0.00 is better.",
    },
    precision: {
      label: "Alert Precision",
      hint: "Share of paged incidents confirmed as genuine user-impacting failures.",
    },
    recall: {
      label: "Incident Recall",
      hint: "Share of true incidents detected and surfaced without false suppression.",
    },
    false_page_rate: {
      label: "False Page Rate",
      hint: "Share of alerts that did not correspond to real service impact; lower is better.",
    },
  });

function formatMetricValue(key: string, value: unknown): string {
  if (value === null || value === undefined) {
    return "Unknown";
  }
  if (typeof value === "number" && Number.isFinite(value)) {
    const lower = key.toLowerCase();
    if (
      (lower.includes("accuracy") ||
        lower.includes("precision") ||
        lower.includes("recall") ||
        lower.includes("rate")) &&
      value >= 0 &&
      value <= 1
    ) {
      return `${(value * 100).toFixed(1)}%`;
    }
    return Number.isInteger(value) ? String(value) : value.toFixed(3);
  }
  if (typeof value === "boolean") {
    return value ? "Yes" : "No";
  }
  if (typeof value === "string") {
    return value.trim() || "Unknown";
  }
  try {
    return JSON.stringify(value);
  } catch {
    return "Unknown";
  }
}

function extractEvaluationMetricCards(metrics: Record<string, unknown>): ParsedMetricDisplay[] {
  const cards: ParsedMetricDisplay[] = [];
  for (const [key, value] of Object.entries(metrics)) {
    if (key === "status" && typeof value === "string") {
      continue;
    }
    const known = KNOWN_METRIC_DESCRIPTIONS[key.toLowerCase()];
    const label =
      known?.label ??
      key
        .replace(/[_-]+/g, " ")
        .replace(/\b\w/g, (ch) => ch.toUpperCase());
    const hint = known?.hint ?? "Reported directly by backend evaluation summary.";
    cards.push({
      key,
      label,
      valueText: formatMetricValue(key, value),
      hint,
    });
  }
  return cards;
}

export function ReviewLearningPage({
  client,
  mode,
  incidents,
  selectedIncidentId,
  onSelectIncident,
}: ReviewLearningPageProps) {
  const effectiveIncidentId = useMemo(() => {
    if (incidents.some((incident) => incident.incident_id === selectedIncidentId)) {
      return selectedIncidentId;
    }
    return incidents[0]?.incident_id ?? null;
  }, [selectedIncidentId, incidents]);

  const selectedIncident: IncidentView | null = useMemo(() => {
    if (!effectiveIncidentId) return null;
    return incidents.find((inc) => inc.incident_id === effectiveIncidentId) ?? null;
  }, [incidents, effectiveIncidentId]);

  const controllerRef = useRef<ReviewLearningController | null>(null);
  const [state, setState] = useState<ReviewLearningState>(() =>
    createInitialReviewLearningState(),
  );
  const [loadedAuditEvents, setLoadedAuditEvents] = useState<EventEnvelope[]>([]);
  const [copyStatus, setCopyStatus] = useState<string | null>(null);

  useEffect(() => {
    const controller = new ReviewLearningController(client, mode, effectiveIncidentId);
    controllerRef.current = controller;

    const unsubscribe = controller.subscribe((next) => {
      setState(next);
    });
    setState(controller.getState());
    setCopyStatus(null);
    setLoadedAuditEvents([]);
    void controller.loadAll(effectiveIncidentId ?? undefined);

    return () => {
      unsubscribe();
      controller.dispose();
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
    };
  }, [client, mode, effectiveIncidentId]);

  const pirMarkdown = useMemo(() => {
    if (!state.review) return "";
    return formatPirAsMarkdown(state.review, {
      incident: selectedIncident,
      events: loadedAuditEvents,
    });
  }, [state.review, selectedIncident, loadedAuditEvents]);

  const handleCopyMarkdown = useCallback(async () => {
    if (!pirMarkdown) return;
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(pirMarkdown);
        setCopyStatus("Copied evidence-grounded PIR Markdown to clipboard.");
      } else {
        setCopyStatus(
          "Clipboard API unavailable in this browser context. Expand the Markdown preview below to copy manually.",
        );
      }
    } catch {
      setCopyStatus(
        "Unable to write to clipboard automatically. Expand the Markdown preview below to copy manually.",
      );
    }
  }, [pirMarkdown]);

  const handleRefreshAll = () => {
    setCopyStatus(null);
    void controllerRef.current?.loadAll(effectiveIncidentId ?? undefined);
  };

  const metricCards = useMemo(() => {
    if (!state.evaluation) return [];
    return extractEvaluationMetricCards(state.evaluation.metrics);
  }, [state.evaluation]);

  const evaluationStatusString =
    state.evaluation && typeof state.evaluation.metrics.status === "string"
      ? state.evaluation.metrics.status
      : null;

  return (
    <div className="f8-page">
      {/* Incident Selector Bar */}
      <section className="panel f8-selector-bar" aria-label="Incident review selector">
        <div className="f8-selector-main">
          <div className="form-field f8-selector-field">
            <label htmlFor="f8-incident-selector" className="form-label">
              Incident Under Review
            </label>
            {incidents.length > 0 ? (
              <select
                id="f8-incident-selector"
                className="form-select"
                value={effectiveIncidentId ?? ""}
                onChange={(e) => {
                  if (e.target.value) {
                    onSelectIncident(e.target.value);
                  }
                }}
              >
                {incidents.map((inc) => (
                  <option key={inc.incident_id} value={inc.incident_id}>
                    {inc.incident_id} — {inc.severity} ({inc.lifecycle})
                    {inc.scope.service ? ` · ${inc.scope.service}` : ""}
                  </option>
                ))}
              </select>
            ) : (
              <p className="f8-muted-note">
                Launch a scenario or select a source with recorded incidents to review.
              </p>
            )}
          </div>

          {selectedIncident ? (
            <div className="f8-selected-summary">
              <SeverityIndicator severity={selectedIncident.severity} compact />
              <StatusBadge label={selectedIncident.lifecycle} category="lifecycle" prefix="Lifecycle" />
              <StatusBadge label={selectedIncident.decision} category="decision" prefix="Decision" />
              <span className="f8-muted-inline mono">Run: {selectedIncident.run_id}</span>
            </div>
          ) : null}
        </div>

        <div className="f8-header-actions">
          <button
            type="button"
            className="btn-secondary"
            disabled={state.loadingReview || state.loadingEvaluation}
            onClick={handleRefreshAll}
          >
            {state.loadingReview || state.loadingEvaluation ? "Refreshing..." : "Refresh Review & Calibration"}
          </button>
        </div>
      </section>

      {/* Post-Incident Review (PIR) Summary Card */}
      <section className="panel f8-panel" aria-labelledby="f8-pir-heading">
        <div className="section-header-row">
          <div>
            <h2 id="f8-pir-heading" className="section-title">
              Post-Incident Review (PIR)
            </h2>
            <p className="section-subtitle">
              Strictly evidence-grounded incident summary from{" "}
              <code className="mono">GET /api/v1/incidents/&#123;id&#125;/review</code>
            </p>
          </div>

          <div className="f8-header-actions">
            {state.review ? (
              <button
                type="button"
                className="btn-primary"
                onClick={() => void handleCopyMarkdown()}
              >
                Copy PIR Markdown
              </button>
            ) : null}
          </div>
        </div>

        <div className="f8-live-region" role="status" aria-live="polite">
          {copyStatus ? <div className="f8-info-banner">{copyStatus}</div> : null}
        </div>

        {!effectiveIncidentId ? (
          <EmptyState
            title="Select an incident to inspect its Post-Incident Review"
            description="Choose an incident from the selector bar above to load its PIR summary and audit timeline."
          />
        ) : null}

        {effectiveIncidentId && state.loadingReview && !state.review ? (
          <LoadingState label={`Loading post-incident review for ${effectiveIncidentId}...`} />
        ) : null}

        {effectiveIncidentId && state.reviewUnavailableReason ? (
          <div className="f8-pending-card" role="status">
            <div className="f8-pending-head">
              <StatusBadge label="Post-incident report unavailable" tone="warning" />
            </div>
            <p className="f8-pending-text">{state.reviewUnavailableReason}</p>
            <p className="f8-muted-note">
              You can still inspect the recorded incident events in the audit timeline below.
            </p>
          </div>
        ) : null}

        {effectiveIncidentId && !state.reviewUnavailableReason && state.reviewError ? (
          <ErrorBanner
            error={state.reviewError.error}
            message={state.reviewError.message}
            detail={state.reviewError.detail}
            onRetry={() => void controllerRef.current?.loadReview(effectiveIncidentId)}
          />
        ) : null}

        {effectiveIncidentId ? <p className="f8-muted-note">Recording review corrections is unavailable on this backend.</p> : null}

        {effectiveIncidentId && state.review ? (
          <div className="f8-pir-body">
            {/* Executive Impact & Budget */}
            <div className="f8-pir-grid">
              <div className="f8-subcard">
                <h3 className="f8-subcard-title">Executive Impact</h3>
                {state.review.impact ? (
                  <dl className="f8-kv-grid">
                    <div>
                      <dt>Observed Impact</dt>
                      <dd>{formatNullableText(state.review.impact.observed)}</dd>
                    </div>
                    <div>
                      <dt>Potential Impact</dt>
                      <dd>{formatNullableText(state.review.impact.potential)}</dd>
                    </div>
                    <div>
                      <dt>Failed User Requests</dt>
                      <dd className="mono tabular-nums">
                        {formatNullableMetric(state.review.impact.users_failed_requests)}
                      </dd>
                    </div>
                    <div>
                      <dt>Total Attempts</dt>
                      <dd className="mono tabular-nums">
                        {formatNullableMetric(state.review.impact.attempts)}
                      </dd>
                    </div>
                    <div>
                      <dt>Retry Amplification</dt>
                      <dd className="mono tabular-nums">
                        {formatNullableMetric(state.review.impact.amplification, "x")}
                      </dd>
                    </div>
                    <div>
                      <dt>Affected Merchants</dt>
                      <dd className="mono tabular-nums">
                        {formatNullableMetric(state.review.impact.merchant_count)}
                      </dd>
                    </div>
                  </dl>
                ) : (
                  <p className="f8-muted-note">No impact summary recorded for this incident.</p>
                )}
              </div>

              <div className="f8-subcard">
                <h3 className="f8-subcard-title">Recovery &amp; Verification Status</h3>
                {state.review.verification ? (
                  <div className="f8-verification-box">
                    <div className="f8-status-row">
                      <StatusBadge
                        label={state.review.verification.disposition}
                        tone={resolveVerificationTone(state.review.verification.disposition)}
                        prefix="Disposition"
                      />
                      <span className="f8-muted-inline mono tabular-nums">
                        Coverage: {formatNullableMetric(state.review.verification.coverage)}
                      </span>
                    </div>
                    <dl className="f8-kv-grid">
                      <div>
                        <dt>Cause Removed</dt>
                        <dd>{formatBooleanLabel(state.review.verification.cause_removed)}</dd>
                      </div>
                      <div>
                        <dt>Symptom Resolved</dt>
                        <dd>{formatBooleanLabel(state.review.verification.symptom_resolved)}</dd>
                      </div>
                      <div>
                        <dt>Hold Window</dt>
                        <dd className="mono">
                          {state.review.verification.hold_start ?? "Unknown"} →{" "}
                          {state.review.verification.hold_end ?? "Unknown"}
                        </dd>
                      </div>
                      {state.review.verification.remaining_gap ? (
                        <div>
                          <dt>Remaining Gap</dt>
                          <dd>{state.review.verification.remaining_gap}</dd>
                        </div>
                      ) : null}
                    </dl>
                  </div>
                ) : (
                  <div className="f8-verification-box">
                    <StatusBadge label="Verification Not Recorded" tone="warning" />
                    <p className="f8-muted-note">
                      Post-recovery verification has not been completed yet. Closure requires
                      verified recovery and authorized human sign-off.
                    </p>
                  </div>
                )}

                <div className="f8-actions-summary">
                  <span className="f8-sub-label">Recorded Effect Receipts</span>
                  {state.review.actions.length > 0 ? (
                    <ul className="f8-receipt-list">
                      {state.review.actions.map((receipt) => (
                        <li key={receipt.command_id} className="f8-receipt-item">
                          <StatusBadge
                            label={receipt.status}
                            tone={resolveReceiptTone(receipt.status)}
                          />
                          <code className="mono">{receipt.target}</code>
                          <span className="f8-muted-inline mono">
                            cmd: {receipt.command_id}
                          </span>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="f8-muted-note">No recovery action receipts recorded.</p>
                  )}
                </div>
              </div>
            </div>

            {/* Root Cause & Evidence Citations */}
            <div className="f8-subcard">
              <h3 className="f8-subcard-title">Root Cause Narrative &amp; Evidence Citations</h3>
              <p className="f8-narrative">
                {formatNullableText(state.review.causal_narrative)}
              </p>

              <div className="f8-ref-row">
                <span className="f8-sub-label">Cited Evidence References</span>
                {state.review.evidence_refs.length > 0 ? (
                  <div className="f8-ref-list">
                    {state.review.evidence_refs.map((ref, idx) => (
                      <code key={`${ref}-${idx}`} className="f8-ref-chip mono">
                        {ref}
                      </code>
                    ))}
                  </div>
                ) : (
                  <span className="f8-muted-inline">None recorded.</span>
                )}
              </div>
            </div>

            {/* Follow-up Action Items & Gaps */}
            <div className="f8-subcard">
              <h3 className="f8-subcard-title">Recorded Gaps &amp; Follow-Up Action Items</h3>
              {state.review.gaps.length > 0 ||
              state.review.verification?.remaining_gap ||
              state.review.verification?.disposition !== "pass" ? (
                <ul className="f8-action-items">
                  {state.review.gaps.map((gap, idx) => (
                    <li key={`gap-${idx}-${gap}`}>
                      Address telemetry/evidence gap: <code className="mono">{gap}</code>
                    </li>
                  ))}
                  {state.review.verification?.remaining_gap ? (
                    <li>
                      Resolve verification gap: {state.review.verification.remaining_gap}
                    </li>
                  ) : null}
                  {!state.review.verification ||
                  state.review.verification.disposition !== "pass" ? (
                    <li>
                      Complete post-recovery verification and authorized human closure before
                      resolving.
                    </li>
                  ) : null}
                </ul>
              ) : (
                <p className="f8-muted-note">
                  No open telemetry gaps or pending verification follow-ups recorded.
                </p>
              )}
            </div>

            {/* Progressive Disclosure Markdown Preview */}
            <details className="f8-details">
              <summary className="f8-details-summary">
                Preview generated PIR Markdown ({pirMarkdown.split("\n").length} lines)
              </summary>
              <div className="f8-details-body">
                <pre className="f8-json-block mono">{pirMarkdown}</pre>
              </div>
            </details>
          </div>
        ) : null}
      </section>

      {/* Live Audit Timeline (Works in live mode even when /review is 501!) */}
      <AuditTimeline
        client={client}
        mode={mode}
        entityId={effectiveIncidentId}
        onEventsLoaded={setLoadedAuditEvents}
      />

      {/* Calibration & Learning Evaluation Section */}
      <section className="panel f8-panel" aria-labelledby="f8-calibration-heading">
        <div className="section-header-row">
          <div>
            <h2 id="f8-calibration-heading" className="section-title">
              Calibration &amp; Learning Evaluation
            </h2>
            <p className="section-subtitle">
              Outcome accuracy and confidence calibration from{" "}
              <code className="mono">GET /api/v1/evaluation</code>
            </p>
          </div>
          {state.evaluation ? (
            <StatusBadge
              label={`${state.evaluation.labelled_runs} Labelled Run${state.evaluation.labelled_runs === 1 ? "" : "s"}`}
              tone={state.evaluation.labelled_runs > 0 ? "success" : "neutral"}
            />
          ) : null}
        </div>

        {/* Plain-English Calibration Guide */}
        <div className="f8-explainer-grid">
          <div className="f8-explainer-card">
            <h3 className="f8-subcard-title">What is Brier Score?</h3>
            <p className="f8-muted-note">
              Brier score measures how accurate confidence probabilities are against real outcomes
              (from <strong>0.00</strong> = perfect to <strong>1.00</strong> = worst). Lower is
              better — an overconfident wrong guess is penalized heavily.
            </p>
          </div>
          <div className="f8-explainer-card">
            <h3 className="f8-subcard-title">What is Calibration?</h3>
            <p className="f8-muted-note">
              A system is well-calibrated when an 80% confidence attribution is actually right
              about 80% of the time across human-verified labelled incidents. Calibration prevents
              false certainty during high-stakes triage.
            </p>
          </div>
        </div>

        {state.loadingEvaluation && !state.evaluation ? (
          <LoadingState label="Loading calibration & evaluation summary..." />
        ) : null}

        {state.evaluationUnavailableReason ? (
          <div className="f8-pending-card" role="status">
            <div className="f8-pending-head">
              <StatusBadge label="Calibration metrics unavailable" tone="warning" />
            </div>
            <p className="f8-pending-text">{state.evaluationUnavailableReason}</p>
          </div>
        ) : null}

        {!state.evaluationUnavailableReason && state.evaluationError ? (
          <ErrorBanner
            error={state.evaluationError.error}
            message={state.evaluationError.message}
            detail={state.evaluationError.detail}
            onRetry={() => void controllerRef.current?.loadEvaluation()}
          />
        ) : null}

        {state.evaluation ? (
          <div className="f8-eval-body">
            {state.evaluation.labelled_runs === 0 ||
            evaluationStatusString === "mock_uncalibrated" ? (
              <div className="f8-pending-card" role="status">
                <div className="f8-pending-head">
                  <StatusBadge label="Uncalibrated" tone="warning" />
                  {evaluationStatusString ? (
                    <code className="f8-ref-chip mono">{evaluationStatusString}</code>
                  ) : null}
                </div>
                <p className="f8-pending-text">
                  No human-labelled evaluation runs have been scored yet (
                  <strong className="mono tabular-nums">
                    labelled_runs: {state.evaluation.labelled_runs}
                  </strong>
                  ). Accuracy and Brier metrics require scored runs.
                </p>
              </div>
            ) : null}

            {metricCards.length > 0 ? (
              <div className="f8-metric-grid">
                {metricCards.map((metric) => (
                  <article key={metric.key} className="f8-metric-card">
                    <div className="f8-metric-label">{metric.label}</div>
                    <div className="f8-metric-value mono tabular-nums">{metric.valueText}</div>
                    <p className="f8-muted-note">{metric.hint}</p>
                  </article>
                ))}
              </div>
            ) : null}

            <details className="f8-details">
              <summary className="f8-details-summary">Raw evaluation summary payload</summary>
              <div className="f8-details-body">
                <pre className="f8-json-block mono">
                  {JSON.stringify(state.evaluation, null, 2)}
                </pre>
              </div>
            </details>
          </div>
        ) : null}
      </section>
    </div>
  );
}
