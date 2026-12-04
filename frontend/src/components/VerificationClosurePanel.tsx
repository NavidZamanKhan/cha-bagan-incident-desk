import { useEffect, useRef, useState, type FormEvent } from "react";
import type { VerificationDisposition } from "../api/index.ts";
import type {
  ActionableRefusalGuide,
  VerificationClosurePanelProps,
  VerificationClosureState,
} from "../state/f78Contracts.ts";
import {
  VerificationClosureController,
  canCloseIncident,
  createInitialVerificationClosureState,
} from "../state/recoveryStore.ts";
import { formatNullableMetric, formatNullableText } from "./IncidentBadges.tsx";
import { ErrorBanner, StatusBadge } from "./StatusStates.tsx";

function triStateVerdict(value: boolean | null | undefined): {
  label: "Yes" | "No" | "Unknown";
  tone: "success" | "critical" | "neutral";
} {
  if (value === true) {
    return { label: "Yes", tone: "success" };
  }
  if (value === false) {
    return { label: "No", tone: "critical" };
  }
  return { label: "Unknown", tone: "neutral" };
}

function dispositionTone(
  disposition: VerificationDisposition | null | undefined,
): "success" | "warning" | "critical" | "neutral" {
  switch (disposition) {
    case "pass":
      return "success";
    case "hold":
      return "warning";
    case "fail":
      return "critical";
    case "unknown":
    default:
      return "neutral";
  }
}

function formatCoverage(coverage: number | null | undefined): string {
  if (coverage === null || coverage === undefined || !Number.isFinite(coverage)) {
    return formatNullableMetric(coverage);
  }
  if (coverage >= 0 && coverage <= 1) {
    return `${(coverage * 100).toFixed(1)}%`;
  }
  return formatNullableMetric(coverage);
}

function ClosureRefusalNotice({ guide }: { guide: ActionableRefusalGuide }) {
  return (
    <div className="f7-refusal-card f7-refusal-card--warning" role="alert">
      <div className="f7-refusal-card-head">
        <div className="f7-refusal-card-title-group">
          <span className="f7-refusal-eyebrow">Closure Gate Refusal Guide</span>
          <h4 className="f7-refusal-title">{guide.title}</h4>
        </div>
        <div className="f7-badge-row">
          <StatusBadge label={guide.code} tone="warning" prefix="Code" />
          {guide.requiredRole ? (
            <StatusBadge label={guide.requiredRole} tone="info" prefix="Required Role" />
          ) : null}
        </div>
      </div>
      <p className="f7-refusal-why">{guide.whyBlocked}</p>
      <div className="f7-state-retained-box">
        <strong>State Retained:</strong> {guide.stateRetained}
      </div>
      {guide.nextSteps.length > 0 ? (
        <div className="f7-refusal-steps">
          <div className="f7-refusal-steps-heading">Safe Next Steps</div>
          <ol className="f7-refusal-steps-list">
            {guide.nextSteps.map((step, idx) => (
              <li key={`closure-step-${idx}`}>{step}</li>
            ))}
          </ol>
        </div>
      ) : null}
    </div>
  );
}

export function VerificationClosurePanel({
  client,
  mode,
  incident,
  platformHealth,
  onStateChanged,
  onRefresh,
  snapshotUnavailable = false,
}: VerificationClosurePanelProps & { onRefresh: () => void; snapshotUnavailable?: boolean }) {
  const controllerRef = useRef<VerificationClosureController | null>(null);
  const [vcState, setVcState] = useState<VerificationClosureState>(() =>
    createInitialVerificationClosureState(),
  );

  useEffect(() => {
    const controller = new VerificationClosureController(client, mode, incident.incident_id, {
      incident,
      onStateChanged,
    });
    controllerRef.current = controller;
    setVcState(controller.getState());
    const unsubscribe = controller.subscribe(setVcState);
    return () => {
      unsubscribe();
      controller.dispose();
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    controllerRef.current?.setOnStateChanged(onStateChanged);
  }, [onStateChanged]);

  useEffect(() => {
    controllerRef.current?.setContext(client, mode, incident.incident_id, incident);
  }, [client, mode, incident]);

  const [closureRationale, setClosureRationale] = useState<string>("");
  const [confirmedClosure, setConfirmedClosure] = useState<string | null>(null);

  useEffect(() => {
    setClosureRationale("");
    setConfirmedClosure(null);
  }, [incident.incident_id, incident.version]);

  const effectiveVerification = incident.verification;
  const eligibility = canCloseIncident(incident);
  const verificationRef = eligibility.verifiedRef;
  const { incident_id: incidentId, version } = incident;
  const closureBinding = verificationRef ? `${incidentId}:${version}:${verificationRef}` : null;
  const closureConfirmed = closureBinding !== null && confirmedClosure === closureBinding;
  const [checkedVerification, setCheckedVerification] = useState<{
    incidentId: string; version: number; ref: string; reason: string | null;
  } | null>(null);
  const canCheckVerification = mode === "live" && platformHealth?.durable_store === true && eligibility.allowed;

  useEffect(() => {
    if (!canCheckVerification || verificationRef === null) return;
    const controller = new AbortController();
    const invalidatingEvents = new Set([
      "verification_failed", "incident_reopened", "plan_proposed", "plan_edited", "attribution_corrected",
    ]);
    void client.getHistory(incidentId, { signal: controller.signal }).then(({ items, next_cursor }) => {
      if (controller.signal.aborted) return;
      const event = items.find((item) => item.stream_id === incidentId && item.event_type === "recovery_verified" &&
        item.stream_version <= version &&
        (item.payload.verification as { id?: string } | undefined)?.id === verificationRef);
      const stale = event && items.some((item) => item.stream_id === incidentId &&
        item.stream_version > event.stream_version && invalidatingEvents.has(item.event_type));
      setCheckedVerification({ incidentId, version, ref: verificationRef, reason: !event || next_cursor
        ? "The complete verification history is unavailable for this incident snapshot."
        : stale ? "A later backend event superseded this verification." : null });
    }).catch(() => {
      if (!controller.signal.aborted) {
        setCheckedVerification({ incidentId, version, ref: verificationRef,
          reason: "Verification history is unavailable. Refresh verification to retry." });
      }
    });
    return () => controller.abort();
  }, [client, canCheckVerification, incidentId, version, verificationRef, snapshotUnavailable]);

  const causeVerdict = triStateVerdict(effectiveVerification?.cause_removed);
  const symptomVerdict = triStateVerdict(effectiveVerification?.symptom_resolved);
  const isScenarioM =
    effectiveVerification?.cause_removed === true &&
    effectiveVerification?.symptom_resolved === false;

  const closureUnavailable = mode === "mock"
    ? "Mock fixtures support reviewing verification records only."
    : platformHealth?.durable_store !== true
      ? "Closure requires a confirmed durable backend store."
      : snapshotUnavailable
        ? "Refresh the incident to confirm its latest verification and version."
        : checkedVerification?.incidentId === incidentId && checkedVerification.version === version &&
          checkedVerification.ref === verificationRef
          ? checkedVerification.reason
          : "Checking the verification against backend audit history.";
  const closureAllowed = eligibility.allowed && closureUnavailable === null && vcState.closureResult === null;

  const trimmedRationale = closureRationale.trim();
  const canSubmitClosure =
    closureAllowed &&
    closureConfirmed &&
    trimmedRationale.length > 0 &&
    !vcState.submittingClosure;

  const handleCloseSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canSubmitClosure) {
      return;
    }
    await controllerRef.current?.closeIncident(
      incident,
      trimmedRationale,
      incident.version,
    );
  };

  const handleRetryClosure = async () => {
    if (closureAllowed) await controllerRef.current?.retryLastClosure(incident, incident.version);
  };

  return (
    <section className="panel f7-section-card" aria-label="Verification and incident closure">
      <div className="section-header-row">
        <div>
          <h3 className="section-title">Dual-Verdict Verification &amp; Closure Gate</h3>
          <p className="section-subtitle">
            Both root cause removal and customer symptom resolution must be verified by the backend
            with a passing disposition before authorized closure is unlocked.
          </p>
        </div>
        <div className="f7-badge-row">
          <StatusBadge
            label={effectiveVerification ? effectiveVerification.disposition.toUpperCase() : "UNVERIFIED"}
            tone={dispositionTone(effectiveVerification?.disposition)}
            prefix="Disposition"
          />
          <StatusBadge
            label={closureAllowed ? "Ready for Closure Review" : "Closure Blocked"}
            tone={closureAllowed ? "success" : "warning"}
          />
        </div>
      </div>

      <div className="f7-vc-grid">
        {/* Dual-Verdict Verification Card */}
        <article className="f7-control-card" aria-label="Dual-verdict verification status">
          <div className="f7-control-card-head">
            <h4 className="summary-card-title">Dual-Verdict Verification</h4>
            <button
              type="button"
              className="btn-secondary"
              onClick={onRefresh}
            >
              Refresh Verification
            </button>
          </div>

          <div className="f7-verdict-tiles">
            <div className={`f7-verdict-tile f7-verdict-tile--${causeVerdict.tone}`}>
              <span className="f7-verdict-tile-label">Cause Removed</span>
              <div className="f7-verdict-tile-badge">
                <StatusBadge label={causeVerdict.label} tone={causeVerdict.tone} />
              </div>
              <p className="f7-verdict-tile-caption">
                {effectiveVerification?.cause_removed === true
                  ? "Backend confirmed target config or fault condition was removed."
                  : effectiveVerification?.cause_removed === false
                    ? "Suspect root cause is still present or unmitigated."
                    : "Awaiting backend verification of root cause removal."}
              </p>
            </div>

            <div className={`f7-verdict-tile f7-verdict-tile--${symptomVerdict.tone}`}>
              <span className="f7-verdict-tile-label">Symptom Resolved</span>
              <div className="f7-verdict-tile-badge">
                <StatusBadge label={symptomVerdict.label} tone={symptomVerdict.tone} />
              </div>
              <p className="f7-verdict-tile-caption">
                {effectiveVerification?.symptom_resolved === true
                  ? "Customer-facing SLI recovered and remained healthy through the hold window."
                  : effectiveVerification?.symptom_resolved === false
                    ? "Customer-facing errors or latency remain elevated."
                    : "Awaiting backend verification of customer symptom recovery."}
              </p>
            </div>
          </div>

          {isScenarioM ? (
            <div className="f7-scenario-m-banner" role="alert">
              <strong>Cause Removed, Customer Symptom Persists (Hold Required):</strong> The suspect
              change was removed, but user-facing symptoms remain unrecovered. Keep this incident
              held, investigate secondary or compounding causes, and do not close or loop-revert.
            </div>
          ) : null}

          {effectiveVerification === null ? (
            <p className="state-description">
              Waiting for a backend verification record. The backend needs a recovery action
              reference and post-action evidence before it can verify recovery.
            </p>
          ) : (
            <>
              <dl className="detail-meta-grid">
                <div className="meta-item">
                  <dt>Disposition</dt>
                  <dd>
                    <StatusBadge
                      label={effectiveVerification.disposition}
                      tone={dispositionTone(effectiveVerification.disposition)}
                    />
                  </dd>
                </div>
                <div className="meta-item">
                  <dt>Hold Window</dt>
                  <dd className="mono">
                    {formatNullableText(effectiveVerification.hold_start)} →{" "}
                    {formatNullableText(effectiveVerification.hold_end)}
                  </dd>
                </div>
                <div className="meta-item">
                  <dt>Coverage</dt>
                  <dd className="mono tabular-nums">
                    {formatCoverage(effectiveVerification.coverage)}
                  </dd>
                </div>
                <div className="meta-item">
                  <dt>Remaining Gap</dt>
                  <dd>{formatNullableText(effectiveVerification.remaining_gap)}</dd>
                </div>
              </dl>

              <details className="f7-details">
                <summary className="f7-details-summary">
                  <span>Verification Technical References</span>
                  <span className="mono f7-digest-preview">{effectiveVerification.id}</span>
                </summary>
                <div className="f7-details-body">
                  <div className="kv-list">
                    <div className="kv-row">
                      <span className="kv-label">Verification ID</span>
                      <span className="kv-value mono">{effectiveVerification.id}</span>
                    </div>
                    <div className="kv-row">
                      <span className="kv-label">Action Ref</span>
                      <span className="kv-value mono">{effectiveVerification.action_ref}</span>
                    </div>
                    <div className="kv-row">
                      <span className="kv-label">Sync Ref</span>
                      <span className="kv-value mono">
                        {formatNullableText(effectiveVerification.sync_ref)}
                      </span>
                    </div>
                    <div className="kv-row">
                      <span className="kv-label">SLI Refs</span>
                      <span className="kv-value mono">
                        {effectiveVerification.sli_refs.length > 0
                          ? effectiveVerification.sli_refs.join(", ")
                          : "None"}
                      </span>
                    </div>
                  </div>
                </div>
              </details>
            </>
          )}

        </article>

        {/* Incident Closure Gate Card */}
        <form
          className="f7-control-card"
          onSubmit={handleCloseSubmit}
          aria-label="Incident closure gate"
        >
          <div className="f7-control-card-head">
            <h4 className="summary-card-title">Incident Closure Gate</h4>
            <StatusBadge
              label={closureAllowed ? "Eligible" : "Locked"}
              tone={closureAllowed ? "success" : "warning"}
            />
          </div>

          <div
            className={`f7-gate-callout ${
              closureAllowed ? "f7-gate-callout--allowed" : "f7-gate-callout--blocked"
            }`}
            role="status"
          >
            <strong>{closureAllowed ? "Verification passed." : "Closure is locked."}</strong>{" "}
            {eligibility.allowed ? closureUnavailable ?? eligibility.reason : eligibility.reason}
          </div>

          <div className="f7-binding-strip mono">
            <span>Incident: {incident.incident_id}</span>
            <span>Verified Ref: {formatNullableText(eligibility.verifiedRef)}</span>
            <span>If-Match: v{incident.version}</span>
          </div>

          <div className="form-field">
            <label className="form-label" htmlFor={`f7-closure-rationale-${incident.incident_id}`}>
              Closure Rationale (Required)
            </label>
            <textarea
              id={`f7-closure-rationale-${incident.incident_id}`}
              className="form-input f7-textarea"
              rows={3}
              required
              aria-required="true"
              disabled={!closureAllowed || vcState.submittingClosure}
              value={closureRationale}
              onChange={(e) => setClosureRationale(e.target.value)}
              placeholder={
                closureAllowed
                  ? "Summarize verified recovery, hold window observation, and follow-up items..."
                  : "Disabled until backend verification passes (cause removed & symptom resolved)."
              }
            />
          </div>

          <label className="f7-confirm-checkbox">
            <input
              type="checkbox"
              checked={closureConfirmed}
              disabled={!closureAllowed || vcState.submittingClosure}
              onChange={(e) => setConfirmedClosure(e.target.checked ? closureBinding : null)}
            />
            <span>
              I confirm closing <strong className="mono">{incident.incident_id}</strong> using{" "}
              <strong className="mono">
                verified_ref={formatNullableText(eligibility.verifiedRef)}
              </strong>{" "}
              and <strong className="mono">If-Match v{incident.version}</strong>.
            </span>
          </label>

          <div className="form-actions">
            <button
              type="submit"
              className="btn-primary"
              disabled={!canSubmitClosure}
            >
              {vcState.submittingClosure ? "Closing Incident..." : "Close Incident"}
            </button>
          </div>

          {vcState.closureResult ? (
            <div className="f7-success-banner" role="status">
              <strong>Incident Closed:</strong> Confirmed at{" "}
              <span className="mono">{vcState.closureResult.at}</span> by{" "}
              <span className="mono">
                {vcState.closureResult.actor.subject} ({vcState.closureResult.actor.role})
              </span>{" "}
              using <span className="mono">{vcState.closureResult.verified_ref}</span>.
            </div>
          ) : null}

          {vcState.closureRefusalGuide ? (
            <ClosureRefusalNotice guide={vcState.closureRefusalGuide} />
          ) : null}

          {vcState.closureError ? (
            <div className="launch-error-block">
              <ErrorBanner
                error={vcState.closureError.error}
                message={vcState.closureError.message}
                detail={vcState.closureError.detail}
              />
              {vcState.lastClosureIdempotencyKey && vcState.lastClosureVersion === incident.version ? (
                <div className="retry-banner-actions">
                  <span className="retry-key-label mono">
                    Idempotency-Key: {vcState.lastClosureIdempotencyKey}
                  </span>
                  <button
                    type="button"
                    className="btn-secondary"
                    disabled={!closureAllowed || vcState.submittingClosure}
                    onClick={handleRetryClosure}
                  >
                    Retry Closure with Same Key
                  </button>
                </div>
              ) : null}
            </div>
          ) : null}
        </form>
      </div>
    </section>
  );
}
