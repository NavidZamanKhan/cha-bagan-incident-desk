import { useEffect, useMemo, useRef, useState } from "react";
import type { AutonomyLevel, GuardEntry } from "../api/index.ts";
import {
  AutonomyControlController,
  createInitialAutonomyControlState,
  extractIncidentActionGuards,
  getLiveControlAvailability,
} from "../state/autonomyStore.ts";
import type { AutonomyControlState, AutonomyControlsProps } from "../state/f456Contracts.ts";
import { formatNullableText } from "./IncidentBadges.tsx";
import { DegradedBadge, ErrorBanner, StatusBadge } from "./StatusStates.tsx";
import "../styles/f6_autonomy.css";

const AUTONOMY_LEVEL_OPTIONS: ReadonlyArray<{
  level: AutonomyLevel;
  description: string;
}> = [
  { level: "L0", description: "L0 — Observe only (automated mutations disabled)" },
  { level: "L1", description: "L1 — Bounded investigation & evidence proposals" },
  { level: "L2", description: "L2 — Guarded remediation requiring human approval" },
  { level: "L3", description: "L3 — Policy-fenced bounded autonomous recovery" },
];

function PlanGuardEntryRow({ entry, onInspect }: { entry: GuardEntry; onInspect: (ref: string) => void }) {
  return (
    <li className="f6-guard-item">
      <div className="f6-guard-item-head">
        <span className="f6-guard-id mono">{entry.guard_id}</span>
        <div className="f6-guard-item-badges">
          <StatusBadge label={entry.outcome} category="gate" />
          <span className="f6-reason-chip mono">{entry.reason_code}</span>
        </div>
      </div>
      <p className="f6-guard-message">{entry.message}</p>
      <div className="f6-guard-meta">
        <span>
          Required role:{" "}
          <strong className="mono">{formatNullableText(entry.required_role)}</strong>
        </span>
        <span className="f6-evidence-refs">
          Evidence refs:{" "}
          {entry.evidence_refs.length > 0 ? (
            entry.evidence_refs.map((ref, idx) => (
              <button key={`${ref}-${idx}`} type="button" className="f6-ref-chip mono f9-clickable-ref" onClick={() => onInspect(ref)}>
                {ref}
              </button>
            ))
          ) : (
            <span className="f6-muted-inline">None</span>
          )}
        </span>
      </div>
    </li>
  );
}

export function AutonomyControls({
  client,
  mode,
  incident,
  killSwitch,
  platformHealth,
  onStateChanged,
}: AutonomyControlsProps) {
  const incidentId = incident?.incident_id ?? null;
  const controllerRef = useRef<AutonomyControlController | null>(null);
  const onStateChangedRef = useRef(onStateChanged);
  onStateChangedRef.current = onStateChanged;

  const [state, setState] = useState<AutonomyControlState>(() =>
    createInitialAutonomyControlState(),
  );

  // Explicit operator inputs (never optimistically alter backend-confirmed status).
  const [targetLevel, setTargetLevel] = useState<AutonomyLevel>("L0");
  const [autonomyConfirmed, setAutonomyConfirmed] = useState(false);

  const [killRationale, setKillRationale] = useState("");
  const [killConfirmed, setKillConfirmed] = useState(false);

  useEffect(() => {
    const controller = new AutonomyControlController(client, mode, incidentId, {
      onStateChanged: () => onStateChangedRef.current?.(),
    });
    controllerRef.current = controller;
    const unsubscribe = controller.subscribe(setState);
    setState(controller.getState());

    setAutonomyConfirmed(false);
    setKillConfirmed(false);

    return () => {
      unsubscribe();
      controller.dispose();
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
    };
  }, [client, mode, incidentId]);

  const availability = useMemo(
    () => getLiveControlAvailability(mode, platformHealth, killSwitch),
    [mode, platformHealth, killSwitch],
  );


  const nextKillEnabled = killSwitch ? !killSwitch.kill_enabled : true;
  const trimmedRationale = killRationale.trim();

  const canSubmitKillSwitch =
    availability.killSwitch.enabled &&
    killSwitch !== null &&
    !state.submittingKillSwitch &&
    trimmedRationale.length > 0 &&
    killConfirmed;

  const canSubmitAutonomy =
    availability.incidentControl.enabled &&
    !state.submittingAutonomy &&
    autonomyConfirmed;

  const handleApplyKillSwitch = async () => {
    const controller = controllerRef.current;
    if (!controller || controller.isDisposed() || !canSubmitKillSwitch || killSwitch === null) {
      return;
    }
    const outcome = await controller.setKillSwitch(
      nextKillEnabled,
      trimmedRationale,
      killSwitch.version,
    );
    if (outcome?.status === "applied") {
      setKillConfirmed(false);
      setKillRationale("");
    }
  };

  const handleRetryKillSwitch = async () => {
    const controller = controllerRef.current;
    if (
      !controller ||
      controller.isDisposed() ||
      !availability.killSwitch.enabled ||
      killSwitch === null ||
      state.submittingKillSwitch
    ) {
      return;
    }
    const outcome = await controller.retryLastKillSwitch(killSwitch.version);
    if (outcome?.status === "applied") {
      setKillConfirmed(false);
      setKillRationale("");
    }
  };

  const handleApplyAutonomy = async () => {
    const controller = controllerRef.current;
    if (!incident || !controller || controller.isDisposed() || !canSubmitAutonomy) {
      return;
    }
    const outcome = await controller.setControl(
      incident.incident_id,
      targetLevel,
      incident.version,
    );
    if (outcome?.status === "applied") {
      setAutonomyConfirmed(false);
    }
  };

  const handleRetryAutonomy = async () => {
    const controller = controllerRef.current;
    if (
      !controller ||
      controller.isDisposed() ||
      !incident ||
      !availability.incidentControl.enabled ||
      state.submittingAutonomy
    ) {
      return;
    }
    const outcome = await controller.retryLastControl(incident.incident_id, incident.version);
    if (outcome?.status === "applied") {
      setAutonomyConfirmed(false);
    }
  };

  const killCardToneClass =
    killSwitch === null
      ? "f6-kill-card--unknown"
      : killSwitch.kill_enabled
        ? "f6-kill-card--active"
        : "f6-kill-card--inactive";

  return (
    <section
      className="panel f6-panel f6-autonomy-panel"
      aria-labelledby="f6-autonomy-heading"
    >
      <div className="section-header-row">
        <div>
          <h3 id="f6-autonomy-heading" className="section-title">
            {incident ? "Safety & autonomy controls" : "Global safety controls"}
          </h3>
          <p className="section-subtitle">
            Changes require operator confirmation and backend authorization.
          </p>
        </div>
      </div>

      <div className={incident ? "f6-controls-grid" : undefined}>
        {/* Global Kill Switch Card */}
        <article className={`f6-control-card f6-kill-card ${killCardToneClass}`}>
          <div className="f6-control-card-head">
            <div>
              <h4 className="summary-card-title">Global Kill Switch</h4>
              <p className="f6-card-subtitle">
                Forces global <code className="mono">L0</code> safety posture across all incidents.
              </p>
            </div>
            <div className="f6-status-cluster">
              {killSwitch === null ? (
                <StatusBadge label="Unknown" tone="neutral" prefix="Confirmed" />
              ) : killSwitch.kill_enabled ? (
                <StatusBadge label="ACTIVE — L0" tone="critical" prefix="Confirmed" />
              ) : (
                <StatusBadge label="INACTIVE" tone="success" prefix="Confirmed" />
              )}
              {state.submittingKillSwitch ? (
                <StatusBadge label="Pending backend confirmation" tone="info" />
              ) : null}
            </div>
          </div>

          <div className="kv-list">
            <div className="kv-row">
              <span className="kv-label">Backend Confirmed State</span>
              <span className="kv-value mono">
                {killSwitch === null
                  ? "Unknown"
                  : killSwitch.kill_enabled
                    ? "ACTIVE — L0"
                    : "INACTIVE"}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-label">Confirmed Version (If-Match)</span>
              <span className="kv-value mono tabular-nums">
                {killSwitch !== null ? `v${killSwitch.version}` : "Unknown"}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-label">Store Mode</span>
              <span className="kv-value mono">{formatNullableText(killSwitch?.store_mode)}</span>
            </div>
          </div>

          {!availability.killSwitch.enabled && availability.killSwitch.reason ? (
            <DegradedBadge
              status="Kill Switch Unavailable"
              reason={availability.killSwitch.reason}
            />
          ) : null}

          <div className="f6-control-form">
            <div className="form-field">
              <label htmlFor="f6-kill-rationale" className="form-label">
                Operator Rationale (required for audit trail)
              </label>
              <textarea
                id="f6-kill-rationale"
                className="form-input f6-textarea"
                rows={2}
                placeholder={
                  nextKillEnabled
                    ? "State why global L0 kill switch must be enabled..."
                    : "State authorization & justification to lift global L0 kill switch..."
                }
                disabled={!availability.killSwitch.enabled || state.submittingKillSwitch}
                value={killRationale}
                onChange={(event) => setKillRationale(event.target.value)}
              />
            </div>

            <label className="f6-checkbox-row">
              <input
                type="checkbox"
                checked={killConfirmed}
                disabled={!availability.killSwitch.enabled || state.submittingKillSwitch}
                onChange={(event) => setKillConfirmed(event.target.checked)}
              />
              <span>
                I confirm requesting global kill switch{" "}
                <strong className="mono">
                  {nextKillEnabled ? "ENABLE (ACTIVE — L0)" : "DISABLE (INACTIVE)"}
                </strong>{" "}
                with{" "}
                <code className="mono">
                  If-Match v{killSwitch !== null ? killSwitch.version : "?"}
                </code>
                .
              </span>
            </label>

            <div className="f6-form-footer">
              <button
                type="button"
                className={nextKillEnabled ? "f6-btn-danger" : "btn-primary"}
                disabled={!canSubmitKillSwitch}
                onClick={() => void handleApplyKillSwitch()}
              >
                {state.submittingKillSwitch
                  ? "Submitting Kill Switch..."
                  : `${nextKillEnabled ? "Enable Kill Switch" : "Disable Kill Switch"} (If-Match v${killSwitch !== null ? killSwitch.version : "?"})`}
              </button>
            </div>
          </div>

          {state.killSwitchSuccessMessage ? (
            <div className="f6-success-banner" role="status">
              {state.killSwitchSuccessMessage}
            </div>
          ) : null}

          {state.killSwitchError ? (
            <div className="f6-error-block">
              <ErrorBanner
                error={state.killSwitchError.error}
                message={state.killSwitchError.message}
                detail={state.killSwitchError.detail}
              />
              {state.lastKillSwitchIdempotencyKey &&
              state.lastKillSwitchPayload &&
              availability.killSwitch.enabled &&
              killSwitch !== null ? (
                <div className="retry-banner-actions">
                  <span className="retry-key-label mono">
                    Idempotency-Key: {state.lastKillSwitchIdempotencyKey}
                  </span>
                  <button
                    type="button"
                    className="btn-secondary"
                    disabled={state.submittingKillSwitch}
                    onClick={() => void handleRetryKillSwitch()}
                  >
                    Retry Same Key (If-Match v{killSwitch.version})
                  </button>
                </div>
              ) : null}
            </div>
          ) : null}
        </article>

        {incident ? (
        <article className="f6-control-card">
          <div className="f6-control-card-head">
            <div>
              <h4 className="summary-card-title">Incident Autonomy Level (L0–L3)</h4>
              <p className="f6-card-subtitle">
                Scoped to <code className="mono">{incident.incident_id}</code> (v{incident.version}
                ).
              </p>
            </div>
            <div className="f6-status-cluster">
              <StatusBadge
                label={state.confirmedAutonomyLevel ?? "Unconfirmed"}
                category="autonomy"
                prefix="Confirmed"
              />
              {state.submittingAutonomy ? (
                <StatusBadge label="Pending backend confirmation" tone="info" />
              ) : null}
            </div>
          </div>

          <div className="kv-list">
            <div className="kv-row">
              <span className="kv-label">Confirmed Incident Level</span>
              <span className="kv-value mono">
                {state.confirmedAutonomyLevel ?? "Backend default (not yet mutated)"}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-label">Incident Version (If-Match)</span>
              <span className="kv-value mono tabular-nums">v{incident.version}</span>
            </div>
            <div className="kv-row">
              <span className="kv-label">Effective Kill-Switch Override</span>
              <span className="kv-value mono">
                {killSwitch === null
                  ? "Unknown"
                  : killSwitch.kill_enabled
                    ? "Enforced L0 (Kill Switch ACTIVE)"
                    : "None (Kill Switch INACTIVE)"}
              </span>
            </div>
          </div>

          {!availability.incidentControl.enabled && availability.incidentControl.reason ? (
            <DegradedBadge
              status="Incident Autonomy Control Unavailable"
              reason={availability.incidentControl.reason}
            />
          ) : null}

          <div className="f6-control-form">
            <div className="form-field">
              <label htmlFor="f6-autonomy-level-select" className="form-label">
                Target Autonomy Level
              </label>
              <select
                id="f6-autonomy-level-select"
                className="form-select"
                value={targetLevel}
                disabled={!availability.incidentControl.enabled || state.submittingAutonomy}
                onChange={(event) => {
                  setTargetLevel(event.target.value as AutonomyLevel);
                  setAutonomyConfirmed(false);
                }}
              >
                {AUTONOMY_LEVEL_OPTIONS.map((opt) => (
                  <option key={opt.level} value={opt.level}>
                    {opt.description}
                  </option>
                ))}
              </select>
            </div>

            <label className="f6-checkbox-row">
              <input
                type="checkbox"
                checked={autonomyConfirmed}
                disabled={!availability.incidentControl.enabled || state.submittingAutonomy}
                onChange={(event) => setAutonomyConfirmed(event.target.checked)}
              />
              <span>
                I confirm applying autonomy level <strong className="mono">{targetLevel}</strong> to{" "}
                <code className="mono">{incident.incident_id}</code> with{" "}
                <code className="mono">If-Match v{incident.version}</code>.
              </span>
            </label>

            <div className="f6-form-footer">
              <button
                type="button"
                className="btn-primary"
                disabled={!canSubmitAutonomy}
                onClick={() => void handleApplyAutonomy()}
              >
                {state.submittingAutonomy
                  ? "Applying Autonomy Level..."
                  : `Apply Autonomy Level (If-Match v${incident.version})`}
              </button>
            </div>
          </div>

          {state.autonomySuccessMessage ? (
            <div className="f6-success-banner" role="status">
              {state.autonomySuccessMessage}
            </div>
          ) : null}

          {state.autonomyError ? (
            <div className="f6-error-block">
              <ErrorBanner
                error={state.autonomyError.error}
                message={state.autonomyError.message}
                detail={state.autonomyError.detail}
              />
              {state.lastAutonomyIdempotencyKey &&
              state.lastAutonomyTargetLevel &&
              availability.incidentControl.enabled ? (
                <div className="retry-banner-actions">
                  <span className="retry-key-label mono">
                    Idempotency-Key: {state.lastAutonomyIdempotencyKey} (target{" "}
                    {state.lastAutonomyTargetLevel})
                  </span>
                  <button
                    type="button"
                    className="btn-secondary"
                    disabled={state.submittingAutonomy}
                    onClick={() => void handleRetryAutonomy()}
                  >
                    Retry {state.lastAutonomyTargetLevel} (If-Match v{incident.version})
                  </button>
                </div>
              ) : null}
            </div>
          ) : null}
        </article>
        ) : null}
      </div>

    </section>
  );
}

export function PlanGuardrails({ incident, onInspect }: { incident: NonNullable<AutonomyControlsProps["incident"]>; onInspect: (ref: string) => void }) {
  const actionGuards = extractIncidentActionGuards(incident);
  if (actionGuards.length === 0) return null;
  return (
      <section className="panel f6-panel f6-plan-guards-section" aria-labelledby="f6-plan-guards-heading">
        <div className="f6-plan-guards-head">
          <h4 id="f6-plan-guards-heading" className="detail-section-title">
            Recovery plan safety checks
          </h4>
          <StatusBadge
            label={`${actionGuards.length} guarded action${actionGuards.length === 1 ? "" : "s"}`}
            tone={
              actionGuards.some((item) => item.guards.effective_decision !== "pass")
                ? "warning"
                : "neutral"
            }
          />
        </div>

          <div className="f6-plan-guard-cards">
            {actionGuards.map((item) => (
              <article
                key={`${item.plan_id}-${item.plan_version}-${item.action_id}`}
                className="f6-plan-guard-card"
              >
                <div className="f6-plan-guard-card-head">
                  <div className="f6-plan-guard-meta">
                    <span className="mono">
                      <strong>{item.operation.replaceAll("_", " ")}</strong> → {item.target}
                    </span>
                    <span className="f6-muted-inline mono">
                      plan {item.plan_id} v{item.plan_version} · {item.ladder_level} · approval:{" "}
                      {item.approval_state}
                    </span>
                  </div>
                  <StatusBadge
                    label={item.guards.effective_decision}
                    category="gate"
                    prefix="Effective"
                  />
                </div>

                <ul className="f6-guard-list">
                  {item.guards.guards.map((entry, idx) => (
                    <PlanGuardEntryRow
                      key={`${item.action_id}-${entry.guard_id}-${entry.reason_code}-${idx}`}
                      entry={entry}
                      onInspect={onInspect}
                    />
                  ))}
                </ul>
                {item.guards.effective_decision !== "pass" ? (
                  <p className="f6-muted-note">Review the cited evidence and coordinate with the authorized owner before proposing recovery.</p>
                ) : null}
              </article>
            ))}
          </div>
      </section>
  );
}
