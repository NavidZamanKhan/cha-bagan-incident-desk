import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import type { ApprovalRequest, GuardTrace, PlannedAction, RecoveryPlan } from "../api/index.ts";
import type {
  ActionableRefusalGuide,
  RecoveryMutationState,
  RecoveryPlanPanelProps,
} from "../state/f78Contracts.ts";
import {
  RecoveryController,
  buildGuardTraceRefusalGuide,
  createInitialRecoveryState,
  describeIdempotencyClass,
  describeRecoveryLadder,
  formatRedactedActionArgs,
  shortenDigest,
} from "../state/recoveryStore.ts";
import { formatNullableText } from "./IncidentBadges.tsx";
import { EmptyState, ErrorBanner, StatusBadge } from "./StatusStates.tsx";

interface FlattenedPlanAction {
  key: string;
  plan: RecoveryPlan;
  action: PlannedAction;
}

const APPROVAL_DECISION_OPTIONS: ReadonlyArray<{
  value: ApprovalRequest["decision"];
  label: string;
  hint: string;
}> = [
  {
    value: "approve",
    label: "Approve",
    hint: "Authorize this exact plan version and action digest for fenced admission.",
  },
  {
    value: "reject",
    label: "Reject",
    hint: "Decline this proposed action and keep current system configuration intact.",
  },
  {
    value: "edit",
    label: "Request edit",
    hint: "Describe the change you need in the rationale. Any revised action needs its own approval.",
  },
  {
    value: "correct",
    label: "Record correction",
    hint: "Record a human correction to the proposed remediation or attribution assumptions.",
  },
];

function approvalStateTone(
  state: RecoveryPlan["approval_state"],
): "success" | "warning" | "critical" | "neutral" {
  switch (state) {
    case "approved":
      return "success";
    case "pending":
    case "edited":
      return "warning";
    case "rejected":
    case "expired":
      return "critical";
    case "not_required":
    default:
      return "neutral";
  }
}

function isBlockingGuardTrace(guardTrace: GuardTrace | null | undefined): boolean {
  if (!guardTrace) {
    return false;
  }
  if (guardTrace.effective_decision === "hold" || guardTrace.effective_decision === "refuse") {
    return true;
  }
  return guardTrace.guards.some((g) => g.outcome === "hold" || g.outcome === "refuse");
}

function RefusalGuideCard({
  guide,
  headingPrefix,
}: {
  guide: ActionableRefusalGuide;
  headingPrefix?: string;
}) {
  const isCritical =
    guide.code === "KILL_SWITCH_ACTIVE" ||
    guide.code === "FORBIDDEN" ||
    guide.code === "GUARD_REFUSED";

  return (
    <div
      className={`f7-refusal-card ${isCritical ? "f7-refusal-card--critical" : "f7-refusal-card--warning"}`}
      role="alert"
    >
      <div className="f7-refusal-card-head">
        <div className="f7-refusal-card-title-group">
          <span className="f7-refusal-eyebrow">
            {headingPrefix ?? "Safety Refusal Guide"}
          </span>
          <h4 className="f7-refusal-title">{guide.title}</h4>
        </div>
        <div className="f7-badge-row">
          <StatusBadge
            label={guide.code}
            tone={isCritical ? "critical" : "warning"}
            prefix="Code"
          />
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
              <li key={`step-${idx}-${guide.code}`}>{step}</li>
            ))}
          </ol>
        </div>
      ) : null}
    </div>
  );
}

export function RecoveryPlanPanel({
  client,
  mode,
  incident,
  killSwitch,
  platformHealth,
  onStateChanged,
  onInspectEvidenceRef,
  snapshotUnavailable = false,
}: RecoveryPlanPanelProps & {
  onInspectEvidenceRef?: (ref: string) => void;
  snapshotUnavailable?: boolean;
}) {
  const controllerRef = useRef<RecoveryController | null>(null);
  const [mutationState, setMutationState] = useState<RecoveryMutationState>(() =>
    createInitialRecoveryState(),
  );

  useEffect(() => {
    const controller = new RecoveryController(client, mode, incident.incident_id, {
      onStateChanged,
    });
    controllerRef.current = controller;
    setMutationState(controller.getState());
    const unsubscribe = controller.subscribe(setMutationState);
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
    controllerRef.current?.setContext(client, mode, incident.incident_id);
  }, [client, mode, incident.incident_id]);

  const flattenedActions = useMemo<FlattenedPlanAction[]>(() => {
    const items: FlattenedPlanAction[] = [];
    for (const plan of incident.plans) {
      for (const action of plan.actions) {
        items.push({
          key: `${plan.plan_id}:v${plan.version}:${action.id}:${action.digest}`,
          plan,
          action,
        });
      }
    }
    return items;
  }, [incident.plans]);

  const [selectedActionKey, setSelectedActionKey] = useState<string>(
    flattenedActions[0]?.key ?? "",
  );
  const [decision, setDecision] = useState<ApprovalRequest["decision"]>("approve");
  const [rationale, setRationale] = useState<string>("");
  const [confirmedApproval, setConfirmedApproval] = useState<string | null>(null);

  // Reset form binding safely whenever incident or available actions change.
  useEffect(() => {
    const stillValid = flattenedActions.some((item) => item.key === selectedActionKey);
    if (!stillValid) {
      setSelectedActionKey(flattenedActions[0]?.key ?? "");
    }
  }, [flattenedActions, selectedActionKey]);

  useEffect(() => {
    setConfirmedApproval(null);
    setRationale("");
    setDecision("approve");
  }, [incident.incident_id, selectedActionKey, incident.version]);

  const selectedEntry = useMemo(
    () => flattenedActions.find((item) => item.key === selectedActionKey) ?? flattenedActions[0] ?? null,
    [flattenedActions, selectedActionKey],
  );

  const killSwitchActive = Boolean(killSwitch?.kill_enabled);
  const durableStoreMissing =
    mode === "live" && platformHealth?.durable_store !== true;
  const approvalUnavailable = durableStoreMissing || snapshotUnavailable;
  const previewUnavailable = mode === "live" || killSwitchActive || snapshotUnavailable || killSwitch === null;
  const approvalBinding = selectedEntry ? `${incident.incident_id}:${incident.version}:${selectedEntry.key}:${decision}` : null;
  const approvalConfirmed = approvalBinding !== null && confirmedApproval === approvalBinding;

  const trimmedRationale = rationale.trim();
  const canSubmitApproval =
    selectedEntry !== null &&
    approvalConfirmed &&
    trimmedRationale.length > 0 &&
    !approvalUnavailable &&
    !mutationState.submittingApproval;

  const handleApprovalSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!selectedEntry || !canSubmitApproval) {
      return;
    }
    await controllerRef.current?.submitApproval(
      incident.incident_id,
      {
        decision,
        action_digest: selectedEntry.action.digest,
        plan_version: selectedEntry.plan.version,
        rationale: trimmedRationale,
      },
      incident.version,
    );
  };

  const handleDryRunAction = async () => {
    if (!selectedEntry || previewUnavailable || mutationState.submittingAction) {
      return;
    }
    await controllerRef.current?.executeAction(
      incident.incident_id,
      {
        target: selectedEntry.action.target,
        action_digest: selectedEntry.action.digest,
        plan_version: selectedEntry.plan.version,
        dry_run: true,
        args: selectedEntry.action.args,
      },
      incident.version,
    );
  };

  const handleRetryApproval = async () => {
    if (!approvalUnavailable) {
      await controllerRef.current?.retryLastApproval(incident.incident_id, incident.version);
    }
  };

  const handleRetryAction = async () => {
    if (previewUnavailable) {
      return;
    }
    await controllerRef.current?.retryLastAction(incident.incident_id, incident.version);
  };

  return (
    <section className="panel f7-section-card" aria-label="Recovery plans and human approval">
      <div className="section-header-row">
        <div>
          <h3 className="section-title">Recovery Plans &amp; Human Approval</h3>
          <p className="section-subtitle">
            Review proposed recovery ladder actions, active safety guards, and submit explicitly bound
            human decisions with If-Match optimistic locking.
          </p>
        </div>
        <div className="f7-badge-row">
          <StatusBadge label={`v${incident.version}`} tone="neutral" prefix="If-Match" />
          <StatusBadge
            label={`${incident.plans.length} plan${incident.plans.length === 1 ? "" : "s"}`}
            tone="info"
          />
          <StatusBadge label="Real Remediation Disabled" tone="warning" />
        </div>
      </div>

      {killSwitchActive ? (
        <div className="f7-policy-banner f7-policy-banner--critical" role="status">
          <strong>Global Kill Switch Active (L0):</strong> Automated and fenced action execution is
          disabled across all incidents. Human review and read-only evidence triage remain available.
        </div>
      ) : null}

      {durableStoreMissing ? (
        <div className="f7-policy-banner f7-policy-banner--warning" role="status">
          <strong>Non-Durable Backend Store ({formatNullableText(platformHealth?.store_mode)}):</strong>{" "}
          Live approvals require a confirmed durable PostgreSQL store.
        </div>
      ) : null}

      {incident.plans.length === 0 ? (
        <EmptyState
          title="No Recovery Plans Proposed Yet"
          description={`Incident ${incident.incident_id} is currently in lifecycle ${incident.lifecycle} with zero proposed recovery plans. Plans appear after backend attribution and planning complete.`}
        />
      ) : (
        <div className="f7-recovery-body">
          <div className="f7-plans-list">
            {incident.plans.map((plan) => (
              <article
                key={`${plan.plan_id}-v${plan.version}`}
                className="f7-plan-card"
                aria-label={`Recovery plan ${plan.plan_id} version ${plan.version}`}
              >
                <header className="f7-plan-header">
                  <div className="f7-plan-title-group">
                    <h4 className="f7-plan-title mono">{plan.plan_id}</h4>
                    <span className="f7-plan-meta">
                      Plan v{plan.version} · Proposer: <span className="mono">{plan.proposer}</span> ·
                      Policy: <span className="mono">{plan.policy_version}</span>
                    </span>
                  </div>
                  <StatusBadge
                    label={plan.approval_state}
                    tone={approvalStateTone(plan.approval_state)}
                    prefix="Approval"
                  />
                </header>

                {plan.actions.length === 0 ? (
                  <p className="state-description">No planned actions attached to this plan version.</p>
                ) : (
                  <div className="f7-actions-stack">
                    {plan.actions.map((action) => {
                      const actionKey = `${plan.plan_id}:v${plan.version}:${action.id}`;
                      const isSelected = selectedEntry?.key === actionKey;
                      const ladderDesc = describeRecoveryLadder(action.ladder_level);
                      const idempDesc = describeIdempotencyClass(action.idempotency_class);
                      const guardDecision = action.guards?.effective_decision ?? null;
                      const guardBlocked = isBlockingGuardTrace(action.guards);
                      const proactiveGuide = buildGuardTraceRefusalGuide(action.guards);

                      return (
                        <div
                          key={actionKey}
                          className={`f7-action-card ${isSelected ? "f7-action-card--selected" : ""}`}
                        >
                          <div className="f7-action-card-top">
                            <div className="f7-action-headline">
                              <div className="f7-action-ladder-row">
                                <strong className="f7-action-ladder-label">{ladderDesc.label}</strong>
                                <span className="action-chip mono">{action.ladder_level}</span>
                              </div>
                              <p className="f7-action-ladder-explain">{ladderDesc.explanation}</p>
                            </div>

                            <div className="f7-action-select-col">
                              <button
                                type="button"
                                className={isSelected ? "btn-primary" : "btn-secondary"}
                                onClick={() => setSelectedActionKey(actionKey)}
                                aria-pressed={isSelected}
                              >
                                {isSelected ? "Selected for Review" : "Select Action"}
                              </button>
                            </div>
                          </div>

                          <div className="f7-badge-row">
                            <StatusBadge
                              label={guardDecision ? guardDecision.toUpperCase() : "Unknown"}
                              category="gate"
                              prefix="Guard"
                            />
                            <StatusBadge
                              label={idempDesc.label}
                              tone={idempDesc.tone}
                              prefix="Idempotency"
                            />
                            <StatusBadge
                              label={action.reversible ? "Reversible" : "Non-Reversible"}
                              tone={action.reversible ? "success" : "critical"}
                            />
                            <StatusBadge
                              label={
                                action.requires_approval ? "Approval Required" : "No Approval Gate"
                              }
                              tone={action.requires_approval ? "warning" : "neutral"}
                            />
                          </div>

                          <dl className="f7-action-summary-grid">
                            <div className="meta-item">
                              <dt>Operation &amp; Target</dt>
                              <dd className="mono">
                                {action.operation} → {action.target}
                              </dd>
                            </div>
                            <div className="meta-item">
                              <dt>Blast Radius</dt>
                              <dd className="mono">{formatNullableText(action.radius)}</dd>
                            </div>
                            <div className="meta-item">
                              <dt>Expected Effect</dt>
                              <dd>{formatNullableText(action.expected_effect)}</dd>
                            </div>
                            <div className="meta-item">
                              <dt>Undo / Rollback Plan</dt>
                              <dd>{formatNullableText(action.undo_description)}</dd>
                            </div>
                            <div className="meta-item">
                              <dt>Precondition</dt>
                              <dd>{formatNullableText(action.precondition)}</dd>
                            </div>
                            <div className="meta-item">
                              <dt>Idempotency Note</dt>
                              <dd>{idempDesc.explanation}</dd>
                            </div>
                          </dl>

                          {proactiveGuide ? (
                            <RefusalGuideCard
                              guide={proactiveGuide}
                              headingPrefix="Active Safety Guard Hold / Refusal"
                            />
                          ) : null}

                          <div className="f7-disclosure-stack">
                            {action.guards ? (
                              <details
                                key={`${actionKey}-guards-${guardBlocked ? "open" : "closed"}`}
                                className="f7-details"
                                open={guardBlocked}
                              >
                                <summary className="f7-details-summary">
                                  <span>
                                    Guard Trace Details ({action.guards.guards.length} check
                                    {action.guards.guards.length === 1 ? "" : "s"})
                                  </span>
                                  <StatusBadge
                                    label={action.guards.effective_decision.toUpperCase()}
                                    category="gate"
                                    prefix="Effective"
                                  />
                                </summary>
                                <div className="f7-details-body">
                                  <ul className="f7-guard-list">
                                    {action.guards.guards.map((guard, gIdx) => (
                                      <li
                                        key={`${guard.guard_id}-${guard.reason_code}-${gIdx}`}
                                        className="f7-guard-row"
                                      >
                                        <div className="f7-guard-row-head">
                                          <span className="mono f7-guard-id">{guard.guard_id}</span>
                                          <div className="f7-badge-row">
                                            <StatusBadge
                                              label={guard.outcome.toUpperCase()}
                                              category="gate"
                                            />
                                            <span className="action-chip mono">
                                              {guard.reason_code}
                                            </span>
                                            {guard.required_role ? (
                                              <StatusBadge
                                                label={guard.required_role}
                                                tone="info"
                                                prefix="Role"
                                              />
                                            ) : null}
                                          </div>
                                        </div>
                                        <p className="f7-guard-message">{guard.message}</p>
                                        {guard.evidence_refs.length > 0 ? (
                                          <div className="f7-evidence-refs-row">
                                            <span className="f7-mini-label">Evidence:</span>
                                            {guard.evidence_refs.map((ref) => (
                                              <button key={ref} type="button" className="action-chip mono f9-clickable-ref"
                                                onClick={() => onInspectEvidenceRef?.(ref)}>
                                                {ref}
                                              </button>
                                            ))}
                                          </div>
                                        ) : null}
                                      </li>
                                    ))}
                                  </ul>
                                </div>
                              </details>
                            ) : null}

                            <details className="f7-details">
                              <summary className="f7-details-summary">
                                <span>Technical Digest, Args JSON &amp; Evidence Refs</span>
                                <span className="mono f7-digest-preview">
                                  {shortenDigest(action.digest)}
                                </span>
                              </summary>
                              <div className="f7-details-body">
                                <div className="kv-list">
                                  <div className="kv-row">
                                    <span className="kv-label">Action ID</span>
                                    <span className="kv-value mono">{action.id}</span>
                                  </div>
                                  <div className="kv-row">
                                    <span className="kv-label">Action Digest</span>
                                    <span className="kv-value mono">{action.digest}</span>
                                  </div>
                                  <div className="kv-row">
                                    <span className="kv-label">Evidence Refs</span>
                                    <span className="kv-value mono">
                                      {action.evidence_refs.length > 0
                                        ? action.evidence_refs.join(", ")
                                        : "None"}
                                    </span>
                                  </div>
                                </div>
                                <div className="f7-code-wrap">
                                  <div className="f7-mini-label">Raw Action Arguments (Redacted)</div>
                                  <pre className="f7-code-block mono">
                                    {formatRedactedActionArgs(action.args)}
                                  </pre>
                                </div>
                              </div>
                            </details>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </article>
            ))}
          </div>

          {selectedEntry ? (
            <div className="f7-controls-grid">
              {/* Operator Approval Form */}
              <form className="f7-control-card" onSubmit={handleApprovalSubmit}>
                <div className="f7-control-card-head">
                  <h4 className="summary-card-title">Operator Approval Decision</h4>
                  <StatusBadge
                    label={`Plan v${selectedEntry.plan.version}`}
                    tone="info"
                    prefix="Bound"
                  />
                </div>

                <div className="f7-binding-strip mono">
                  <span>Plan: {selectedEntry.plan.plan_id} (v{selectedEntry.plan.version})</span>
                  <span>Digest: {shortenDigest(selectedEntry.action.digest)}</span>
                  <span>If-Match: v{incident.version}</span>
                </div>

                <div className="form-field">
                  <label className="form-label" htmlFor={`f7-decision-${incident.incident_id}`}>
                    Decision
                  </label>
                  <select
                    id={`f7-decision-${incident.incident_id}`}
                    className="form-select"
                    value={decision}
                    disabled={mutationState.submittingApproval}
                    onChange={(e) => {
                      setDecision(e.target.value as ApprovalRequest["decision"]);
                      setConfirmedApproval(null);
                    }}
                  >
                    {APPROVAL_DECISION_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                  <span className="form-hint">
                    {APPROVAL_DECISION_OPTIONS.find((opt) => opt.value === decision)?.hint}
                  </span>
                </div>

                <div className="form-field">
                  <label className="form-label" htmlFor={`f7-rationale-${incident.incident_id}`}>
                    Audit Rationale (Required)
                  </label>
                  <textarea
                    id={`f7-rationale-${incident.incident_id}`}
                    className="form-input f7-textarea"
                    rows={3}
                    required
                    aria-required="true"
                    disabled={mutationState.submittingApproval}
                    value={rationale}
                    onChange={(e) => setRationale(e.target.value)}
                    placeholder="Document why you are approving, rejecting, editing, or correcting this action..."
                  />
                </div>

                <label className="f7-confirm-checkbox">
                  <input
                    type="checkbox"
                    checked={approvalConfirmed}
                    disabled={mutationState.submittingApproval}
                    onChange={(e) => setConfirmedApproval(e.target.checked ? approvalBinding : null)}
                  />
                  <span>
                    I confirm submitting <strong className="mono">{decision}</strong> bound to{" "}
                    <strong className="mono">plan_version={selectedEntry.plan.version}</strong>,{" "}
                    <strong className="mono">
                      digest {shortenDigest(selectedEntry.action.digest)}
                    </strong>
                    , with <strong className="mono">If-Match v{incident.version}</strong>.
                  </span>
                </label>

                <div className="form-actions">
                  <button
                    type="submit"
                    className="btn-primary"
                    disabled={!canSubmitApproval}
                  >
                    {mutationState.submittingApproval
                      ? "Submitting Decision..."
                      : `Submit ${decision.charAt(0).toUpperCase() + decision.slice(1)} Decision`}
                  </button>
                </div>

                {mutationState.approvalSuccessMessage ? (
                  <div className="f7-success-banner" role="status">
                    {mutationState.approvalSuccessMessage}
                  </div>
                ) : null}

                {mutationState.approvalRefusalGuide ? (
                  <RefusalGuideCard
                    guide={mutationState.approvalRefusalGuide}
                    headingPrefix="Approval Refusal Guide"
                  />
                ) : null}

                {mutationState.approvalError ? (
                  <div className="launch-error-block">
                    <ErrorBanner
                      error={mutationState.approvalError.error}
                      message={mutationState.approvalError.message}
                      detail={mutationState.approvalError.detail}
                    />
                    {mutationState.lastApprovalIdempotencyKey && mutationState.lastApprovalVersion === incident.version ? (
                      <div className="retry-banner-actions">
                        <span className="retry-key-label mono">
                          Idempotency-Key: {mutationState.lastApprovalIdempotencyKey}
                        </span>
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={approvalUnavailable || mutationState.submittingApproval}
                          onClick={handleRetryApproval}
                        >
                          Retry Approval with Same Key
                        </button>
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </form>

              {/* Dry-Run Preview / Fenced Action Card */}
              <div className="f7-control-card">
                <div className="f7-control-card-head">
                  <h4 className="summary-card-title">Action Preview</h4>
                  {mode === "mock" ? <StatusBadge label="Fixture replay" tone="info" /> : null}
                </div>

                <div className="f7-policy-banner f7-policy-banner--warning">
                  {mode === "mock"
                    ? "Preview the fixture's action admission outcome. This only reads the simulated result."
                    : "Live preview is unavailable because the action endpoint reserves external effects."}
                </div>

                <div className="kv-list">
                  <div className="kv-row">
                    <span className="kv-label">Target</span>
                    <span className="kv-value mono">{selectedEntry.action.target}</span>
                  </div>
                  <div className="kv-row">
                    <span className="kv-label">Plan Version</span>
                    <span className="kv-value mono">v{selectedEntry.plan.version}</span>
                  </div>
                  <div className="kv-row">
                    <span className="kv-label">Action Digest</span>
                    <span className="kv-value mono">
                      {shortenDigest(selectedEntry.action.digest)}
                    </span>
                  </div>
                  <div className="kv-row">
                    <span className="kv-label">If-Match Version</span>
                    <span className="kv-value mono">v{incident.version}</span>
                  </div>
                </div>

                {mode === "mock" && previewUnavailable ? (
                  <p className="f7-disabled-reason">
                    Preview requires a current incident and a confirmed inactive kill switch.
                  </p>
                ) : null}

                {mode === "mock" ? <div className="form-actions">
                  <button
                    type="button"
                    className="btn-secondary"
                    disabled={previewUnavailable || mutationState.submittingAction}
                    onClick={handleDryRunAction}
                  >
                    {mutationState.submittingAction
                      ? "Evaluating Fenced Admission..."
                      : "Run Dry-Run Preview (Fenced)"}
                  </button>
                </div> : null}

                {mutationState.actionSuccessMessage ? (
                  <div className="f7-success-banner" role="status">
                    {mutationState.actionSuccessMessage}
                  </div>
                ) : null}

                {mutationState.actionRefusalGuide ? (
                  <RefusalGuideCard
                    guide={mutationState.actionRefusalGuide}
                    headingPrefix="Action Admission Refused"
                  />
                ) : null}

                {mutationState.actionError ? (
                  <div className="launch-error-block">
                    <ErrorBanner
                      error={mutationState.actionError.error}
                      message={mutationState.actionError.message}
                      detail={mutationState.actionError.detail}
                    />
                      {mutationState.lastActionIdempotencyKey && mutationState.lastActionVersion === incident.version ? (
                      <div className="retry-banner-actions">
                        <span className="retry-key-label mono">
                          Idempotency-Key: {mutationState.lastActionIdempotencyKey}
                        </span>
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={previewUnavailable || mutationState.submittingAction}
                          onClick={handleRetryAction}
                        >
                          Retry Action with Same Key
                        </button>
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </div>
            </div>
          ) : null}
        </div>
      )}
    </section>
  );
}
