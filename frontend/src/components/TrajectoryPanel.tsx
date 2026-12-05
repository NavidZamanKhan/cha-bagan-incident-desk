import { useEffect, useRef, useState } from "react";
import type { GuardTrace, InvestigateFocus, InvestigateResponse, TrajectoryStep } from "../api/index.ts";
import {
  TrajectoryController,
  createInitialTrajectoryState,
  formatRedactedArgumentsJson,
} from "../state/autonomyStore.ts";
import type { TrajectoryPanelProps, TrajectoryState } from "../state/f456Contracts.ts";
import { formatNullableMetric, formatNullableText } from "./IncidentBadges.tsx";
import {
  DegradedBadge,
  EmptyState,
  ErrorBanner,
  LoadingState,
  StatusBadge,
  type BadgeTone,
} from "./StatusStates.tsx";
import "../styles/f6_autonomy.css";

function resolveStopReasonTone(stopReason: string | null | undefined): BadgeTone {
  if (!stopReason) {
    return "neutral";
  }
  const normalized = stopReason.trim().toLowerCase();
  if (normalized === "completed") {
    return "success";
  }
  if (
    normalized.includes("refuse") ||
    normalized.includes("kill") ||
    normalized.includes("error") ||
    normalized.includes("fail")
  ) {
    return "critical";
  }
  if (normalized.includes("budget") || normalized.includes("hold") || normalized.includes("limit")) {
    return "warning";
  }
  return "info";
}

function formatBudgetSummary(budgetUsed: Record<string, unknown>): string {
  const entries = Object.entries(budgetUsed);
  if (entries.length === 0) {
    return "Unknown";
  }
  return entries
    .map(([key, value]) => {
      if (value === null || value === undefined) {
        return `${key}: Unknown`;
      }
      if (typeof value === "number" || typeof value === "string" || typeof value === "boolean") {
        return `${key}: ${String(value)}`;
      }
      try {
        return `${key}: ${JSON.stringify(value)}`;
      } catch {
        return `${key}: Unknown`;
      }
    })
    .join(" · ");
}

function GuardTraceDetails({ guardTrace, onInspect }: { guardTrace: GuardTrace; onInspect: (ref: string) => void }) {
  const defaultOpen = guardTrace.effective_decision !== "pass";

  return (
    <details className="f6-guard-details" open={defaultOpen}>
      <summary className="f6-guard-summary">
        <span className="f6-guard-summary-title">GuardTrace</span>
        <StatusBadge label={guardTrace.effective_decision} category="gate" />
        <span className="f6-guard-summary-count tabular-nums">
          {guardTrace.guards.length} guard{guardTrace.guards.length === 1 ? "" : "s"}
        </span>
      </summary>

      {guardTrace.guards.length === 0 ? (
        <p className="f6-muted-note">No individual guard entries recorded in this trace.</p>
      ) : (
        <ul className="f6-guard-list">
          {guardTrace.guards.map((entry, idx) => (
            <li key={`${entry.guard_id}-${entry.reason_code}-${idx}`} className="f6-guard-item">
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
                    entry.evidence_refs.map((ref, refIdx) => (
                      <button key={`${ref}-${refIdx}`} type="button" className="f6-ref-chip mono f9-clickable-ref" onClick={() => onInspect(ref)}>
                        {ref}
                      </button>
                    ))
                  ) : (
                    <span className="f6-muted-inline">None</span>
                  )}
                </span>
              </div>
            </li>
          ))}
        </ul>
      )}
    </details>
  );
}

function TrajectoryStepCard({ step, onInspect }: { step: TrajectoryStep; onInspect: (ref: string) => void }) {
  const redactedArgsJson = formatRedactedArgumentsJson(step.arguments);

  return (
    <li className="f6-step-card">
      <div className="f6-step-head">
        <div className="f6-step-title-row">
          <span className="f6-step-index mono tabular-nums">Step #{step.step_index}</span>
          <span className="f6-step-tool mono">{formatNullableText(step.tool_name)}</span>
        </div>
        <div className="f6-step-badges">
          {step.stop_reason ? (
            <StatusBadge
              label={step.stop_reason}
              prefix="Stop"
              tone={resolveStopReasonTone(step.stop_reason)}
            />
          ) : null}
          {step.guard_trace ? (
            <StatusBadge
              label={step.guard_trace.effective_decision}
              category="gate"
              prefix="Guard"
            />
          ) : null}
        </div>
      </div>

      <p className="f6-step-reasoning">{step.reasoning_summary}</p>

      {step.error ? (
        <div className="f6-step-error" role="alert">
          <strong className="f6-step-error-label">Step Error / Refusal:</strong>{" "}
          <span>{step.error}</span>
        </div>
      ) : null}

      <details className="f6-step-details">
        <summary className="f6-sub-label">
          Inspect step telemetry &amp; redacted arguments ({formatNullableMetric(step.duration_ms, " ms")})
        </summary>
        <dl className="f6-step-metrics">
          <div className="f6-step-metric">
            <dt>Duration</dt>
            <dd className="mono tabular-nums">{formatNullableMetric(step.duration_ms, " ms")}</dd>
          </div>
          <div className="f6-step-metric">
            <dt>Input Tokens</dt>
            <dd className="mono tabular-nums">{formatNullableMetric(step.input_tokens)}</dd>
          </div>
          <div className="f6-step-metric">
            <dt>Output Tokens</dt>
            <dd className="mono tabular-nums">{formatNullableMetric(step.output_tokens)}</dd>
          </div>
          <div className="f6-step-metric">
            <dt>Result Ref</dt>
            <dd className="mono">{formatNullableText(step.result_ref)}</dd>
          </div>
        </dl>

        <div className="f6-step-args">
          <div className="f6-sub-label">Redacted Arguments (JSON)</div>
          <pre className="f6-json-block mono">{redactedArgsJson}</pre>
        </div>
      </details>

      {step.guard_trace ? <GuardTraceDetails guardTrace={step.guard_trace} onInspect={onInspect} /> : null}
    </li>
  );
}

function classifyInvestigationOutcome(
  inv: InvestigateResponse,
  steps: TrajectoryStep[],
): { label: string; tone: BadgeTone; detail: string } {
  const stop = (inv.stop_reason || "").toLowerCase();
  const hasStepError = steps.some((s) => Boolean(s.error));
  if (
    stop.includes("refuse") ||
    stop.includes("malformed") ||
    stop.includes("kill") ||
    stop.includes("error") ||
    (hasStepError && stop !== "completed")
  ) {
    return {
      label: "Guardrail / Model Refusal",
      tone: "critical",
      detail: `Investigation halted (${inv.stop_reason}). Rejected model output or guard refusal is never treated as a completed investigation.`,
    };
  }
  if (inv.fallback_used) {
    return {
      label: "Deterministic Fallback",
      tone: "warning",
      detail: "Model provider was unavailable or declined; deterministic fallback reasoning was used.",
    };
  }
  if (inv.reasoning_adapter?.startsWith("llm:") && stop === "completed") {
    return {
      label: "Genuine AI Reasoning",
      tone: "success",
      detail: `Completed with live model reasoning (${inv.reasoning_model ?? inv.reasoning_adapter}).`,
    };
  }
  return {
    label: `Bounded Stop (${inv.stop_reason})`,
    tone: "info",
    detail: `Investigation ended with stop reason: ${inv.stop_reason}.`,
  };
}

function sumNullableStepMetric(steps: TrajectoryStep[], key: "input_tokens" | "output_tokens" | "duration_ms"): number | null {
  let found = false;
  let total = 0;
  for (const s of steps) {
    const val = s[key];
    if (typeof val === "number" && Number.isFinite(val)) {
      total += val;
      found = true;
    }
  }
  return found ? total : null;
}

export function TrajectoryPanel({
  client,
  mode,
  incidentId,
  onInvestigationComplete,
  onInspectEvidenceRef,
}: TrajectoryPanelProps & { onInspectEvidenceRef: (ref: string) => void }) {
  const controllerRef = useRef<TrajectoryController | null>(null);
  const onCompleteRef = useRef(onInvestigationComplete);
  onCompleteRef.current = onInvestigationComplete;

  const [state, setState] = useState<TrajectoryState>(() => createInitialTrajectoryState());
  const [question, setQuestion] = useState("");
  const [focus, setFocus] = useState<InvestigateFocus>("all");

  useEffect(() => {
    const controller = new TrajectoryController(client, mode, incidentId);
    controllerRef.current = controller;
    const unsubscribe = controller.subscribe(setState);
    setState(controller.getState());
    void controller.loadTrajectory(incidentId);

    return () => {
      unsubscribe();
      controller.dispose();
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
    };
  }, [client, mode, incidentId]);

  const handleRefresh = () => {
    const controller = controllerRef.current;
    if (controller && !controller.isDisposed()) {
      void controller.loadTrajectory(incidentId);
    }
  };

  const handleInvestigate = async () => {
    const controller = controllerRef.current;
    if (!controller || controller.isDisposed() || state.investigating) {
      return;
    }
    const result = await controller.investigate(incidentId, {
      question: question.trim() || null,
      focus,
    });
    if (result !== null) {
      onCompleteRef.current?.();
    }
  };

  const lastInv = state.lastInvestigation;
  const totalInTokens = sumNullableStepMetric(state.steps, "input_tokens");
  const totalOutTokens = sumNullableStepMetric(state.steps, "output_tokens");
  const totalDurationMs = sumNullableStepMetric(state.steps, "duration_ms");
  const outcome = lastInv ? classifyInvestigationOutcome(lastInv, state.steps) : null;

  return (
    <section
      className="panel f6-panel f6-trajectory-panel"
      aria-labelledby="f6-trajectory-heading"
    >
      <div className="section-header-row">
        <div>
          <h3 id="f6-trajectory-heading" className="section-title">
            AI Agent Trajectory &amp; Guard Trace
          </h3>
          <p className="section-subtitle">
            Chronological AgentLoop steps recorded by backend for{" "}
            <code className="mono">{incidentId}</code>.
          </p>
        </div>

        <div className="f6-header-actions">
          <button
            type="button"
            className="btn-secondary"
            disabled={state.loading}
            onClick={handleRefresh}
          >
            {state.loading ? "Refreshing..." : "Refresh Trajectory"}
          </button>
          <button
            type="button"
            className="btn-primary"
            disabled={state.investigating}
            onClick={() => void handleInvestigate()}
          >
            {state.investigating ? "Running Investigation..." : "Run Bounded Investigation"}
          </button>
        </div>
      </div>

      <div className="f6-investigation-controls" style={{ display: "flex", flexWrap: "wrap", gap: "0.75rem", marginBottom: "0.75rem" }}>
        <label style={{ flex: "1 1 260px", display: "flex", flexDirection: "column", gap: "0.25rem", fontSize: "13px" }}>
          <span>Operator question (optional)</span>
          <input
            type="text"
            maxLength={500}
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="e.g. Which downstream change correlates with the p95 latency spike?"
            className="h-9 rounded-lg border border-input bg-background px-2.5 text-[13px]"
          />
        </label>
        <label style={{ flex: "0 0 160px", display: "flex", flexDirection: "column", gap: "0.25rem", fontSize: "13px" }}>
          <span>Evidence focus</span>
          <select
            value={focus}
            onChange={(e) => setFocus(e.target.value as InvestigateFocus)}
            className="h-9 rounded-lg border border-input bg-background px-2.5 text-[13px]"
          >
            <option value="all">All signals</option>
            <option value="metrics">Metrics</option>
            <option value="logs">Logs</option>
            <option value="traces">Traces</option>
            <option value="changes">Changes</option>
          </select>
        </label>
      </div>

      {state.investigateUnavailableReason ? (
        <DegradedBadge
          status="Bounded Investigation Unavailable"
          reason={state.investigateUnavailableReason}
        />
      ) : null}

      {state.investigateError ? (
        <ErrorBanner
          error={state.investigateError.error}
          message={state.investigateError.message}
          detail={state.investigateError.detail}
          onRetry={
            !state.investigating && !state.investigateUnavailableReason
              ? () => void handleInvestigate()
              : undefined
          }
        />
      ) : null}

      {lastInv && outcome ? (
        <div className="f6-investigation-summary" role="status">
          <div className="f6-investigation-summary-head">
            <strong>Last Bounded Investigation Result</strong>
            <div className="f6-investigation-badges">
              <StatusBadge label={outcome.label} tone={outcome.tone} />
              <StatusBadge
                label={lastInv.stop_reason}
                prefix="Stop"
                tone={resolveStopReasonTone(lastInv.stop_reason)}
              />
              <StatusBadge
                label={lastInv.autonomy_level}
                category="autonomy"
                prefix="Autonomy"
              />
              <StatusBadge
                label={lastInv.kill_switch_active ? "ACTIVE" : "INACTIVE"}
                prefix="Kill Switch"
                tone={lastInv.kill_switch_active ? "critical" : "success"}
              />
              <StatusBadge
                label={lastInv.real_remediation_enabled ? "ENABLED" : "DISABLED"}
                prefix="Real Remediation"
                tone={lastInv.real_remediation_enabled ? "warning" : "neutral"}
              />
            </div>
          </div>

          <p style={{ margin: "0.4rem 0 0.65rem", fontSize: "13px" }}>{outcome.detail}</p>

          <div className="kv-list">
            <div className="kv-row">
              <span className="kv-label">Reasoning Adapter / Model</span>
              <span className="kv-value mono">
                {formatNullableText(lastInv.reasoning_adapter)} / {formatNullableText(lastInv.reasoning_model)}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-label">Fallback Used</span>
              <span className="kv-value mono">{String(Boolean(lastInv.fallback_used))}</span>
            </div>
            <div className="kv-row">
              <span className="kv-label">Trajectory Steps Persisted</span>
              <span className="kv-value mono tabular-nums">
                {formatNullableMetric(lastInv.trajectory_count)}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-label">Tokens (In / Out) &amp; Duration</span>
              <span className="kv-value mono tabular-nums">
                {formatNullableMetric(totalInTokens)} / {formatNullableMetric(totalOutTokens)} · {formatNullableMetric(totalDurationMs, " ms")}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-label">Budget Used</span>
              <span className="kv-value mono tabular-nums">
                {formatBudgetSummary(lastInv.budget_used)}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-label">Proposal Refs</span>
              <span className="kv-value mono">
                {lastInv.proposal_refs.length > 0 ? lastInv.proposal_refs.join(", ") : "None"}
              </span>
            </div>
          </div>

          {lastInv.causal_explanation && outcome.tone !== "critical" ? (
            <div style={{ marginTop: "0.75rem", padding: "0.65rem 0.8rem", borderRadius: "8px", background: "var(--secondary, #f4f4f5)" }}>
              <div className="f6-sub-label">Causal Explanation</div>
              <p style={{ margin: "0.25rem 0 0", fontSize: "13px", lineHeight: 1.5 }}>{lastInv.causal_explanation}</p>
            </div>
          ) : null}

          {lastInv.provider_failures && lastInv.provider_failures.length > 0 ? (
            <div className="f6-step-error" style={{ marginTop: "0.65rem" }}>
              <strong>Provider Failures:</strong> {lastInv.provider_failures.join("; ")}
            </div>
          ) : null}

          <p className="f6-safety-disclosure mono">
            real_remediation_enabled: {String(lastInv.real_remediation_enabled)} —{" "}
            {lastInv.real_remediation_enabled
              ? "Backend reported real remediation enabled."
              : "Bounded investigation is proposal/evidence-only and never executes external remediation."}
          </p>
        </div>
      ) : null}

      {state.loading && state.steps.length === 0 ? (
        <LoadingState label="Loading recorded agent trajectory..." />
      ) : null}

      {state.error ? (
        <ErrorBanner
          error={state.error.error}
          message={state.error.message}
          detail={state.error.detail}
          onRetry={handleRefresh}
        />
      ) : null}

      {!state.loading && !state.error && state.steps.length === 0 ? (
        <EmptyState
          title="No trajectory steps recorded"
          description="No bounded investigation steps are currently persisted for this incident. Use Run Bounded Investigation to invoke the backend AgentLoop."
        />
      ) : null}

      {state.steps.length > 0 ? (
        <ol className="f6-timeline" aria-label="Agent trajectory timeline">
          {state.steps.map((step) => (
            <TrajectoryStepCard key={step.step_id} step={step} onInspect={onInspectEvidenceRef} />
          ))}
        </ol>
      ) : null}
    </section>
  );
}
