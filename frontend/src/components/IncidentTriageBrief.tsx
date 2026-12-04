import { useEffect, useState } from "react";
import { Ban, Check, CircleHelp, Clock3, X, type LucideIcon } from "lucide-react";
import type {
  DataSourceMode,
  DeskApiClient,
  IncidentView,
  KillSwitchState,
  PlatformHealth,
} from "../api/index.ts";
import type { StageVisualStatus } from "../state/f78Contracts.ts";
import { Button } from "./ui/Button.tsx";
import {
  buildIncidentTriageBrief,
  parsePipelineSnapshot,
  type DeskTargetTab,
  type PipelineSnapshot,
} from "../state/triageViewModel.ts";

export interface IncidentTriageBriefProps {
  client?: DeskApiClient;
  mode?: DataSourceMode;
  incident: IncidentView;
  killSwitch: KillSwitchState | null;
  platformHealth: PlatformHealth | null;
  onSelectTab: (tab: DeskTargetTab) => void;
  onNavigateSection?: (section: "review" | "platform") => void;
}

const STAGE_ICONS: Record<StageVisualStatus, LucideIcon> = {
  success: Check,
  waiting: Clock3,
  blocked: Ban,
  failed: X,
  unknown: CircleHelp,
};

export function IncidentTriageBrief({
  client,
  mode,
  incident,
  killSwitch,
  platformHealth,
  onSelectTab,
  onNavigateSection,
}: IncidentTriageBriefProps) {
  const [pipeline, setPipeline] = useState<PipelineSnapshot | null>(null);
  const [observedRequests, setObservedRequests] = useState<{ bad: number; total: number } | null>(null);
  const runId = incident.run_id;
  const version = incident.version;
  const incidentId = incident.incident_id;
  const hasSli = incident.sli_summary != null;

  useEffect(() => {
    // Live mode only: the run pipeline is the backend's authoritative stage record.
    // Mock fixtures have no run records, so the indicator derives from IncidentView alone.
    setPipeline(null);
    setObservedRequests(null);
    if (!client || mode !== "live" || !runId) return;
    const controller = new AbortController();
    client
      .getRun(runId, { signal: controller.signal })
      .then((run) => {
        if (!controller.signal.aborted) setPipeline(parsePipelineSnapshot(run.pipeline));
      })
      .catch(() => {
        if (!controller.signal.aborted) setPipeline(null);
      });
    if (!hasSli) {
      void client.getHistory(incidentId, { signal: controller.signal }).then(({ items }) => {
        if (controller.signal.aborted) return;
        const observed = items.find((event) => event.run_id === runId &&
          event.stream_version <= version && event.event_type === "indicator_computed" &&
          event.payload?.stage === "observe" && event.payload.source === "integrated");
        const summary = observed?.payload.summary;
        if (typeof summary !== "object" || summary === null) return;
        const { bad, total } = summary as Record<string, unknown>;
        if (typeof bad === "number" && typeof total === "number" && Number.isSafeInteger(bad) &&
          Number.isSafeInteger(total) && bad >= 0 && total >= bad) setObservedRequests({ bad, total });
      }).catch(() => {});
    }
    return () => controller.abort();
  }, [client, mode, runId, version, incidentId, hasSli]);

  const brief = buildIncidentTriageBrief(incident, killSwitch, platformHealth, pipeline);
  const { recommendedAction } = brief;
  const ActionStatusIcon = STAGE_ICONS[recommendedAction.status];

  const handleActionClick = () => {
    if (recommendedAction.targetSection && onNavigateSection) {
      onNavigateSection(recommendedAction.targetSection);
      return;
    }
    if (recommendedAction.targetTab) {
      onSelectTab(recommendedAction.targetTab);
    }
  };

  return (
    <section className="f9-command-brief" aria-label="Incident command brief and lifecycle">
      <div className="f9-glance-grid" aria-label="Incident at a glance">
        <article className="f9-glance-card">
          <span className="f9-glance-label">What Is Happening</span>
          <p className="f9-glance-text">{observedRequests && incident.severity === "UNATTRIBUTED"
            ? `${observedRequests.bad.toLocaleString()} failed requests out of ${observedRequests.total.toLocaleString()} in the replay SLI window. Incident severity is pending.`
            : brief.problemSummary}</p>
        </article>

        <article className="f9-glance-card">
          <span className="f9-glance-label">Customer Impact</span>
          <p className="f9-glance-text">{brief.customerImpactSummary}</p>
          {incident.impact?.potential ? <p className="f9-glance-subtext"><strong>Potential impact</strong> {incident.impact.potential}</p> : null}
        </article>

        <article className="f9-glance-card">
          <span className="f9-glance-label">Likely Root Cause</span>
          <p className="f9-glance-text">{brief.rootCauseSummary}</p>
          {brief.rootCauseSubtext ? (
            <p className="f9-glance-subtext">{brief.rootCauseSubtext}</p>
          ) : null}
        </article>
      </div>
      <div
        className={`f9-next-action f9-next-action--${recommendedAction.status}`}
        role="region"
        aria-label="Recommended next action"
      >
        <div className="f9-next-action-body">
          <div className="f9-next-action-kicker">
            <span className={`f9-stage-status-pill f9-pill--${recommendedAction.status}`}>
              <ActionStatusIcon aria-hidden="true" size={12} />
              {recommendedAction.statusLabel}
            </span>
            <span className="f9-next-action-eyebrow">Recommended Next Action</span>
          </div>
          <h3 className="f9-next-action-headline">{recommendedAction.headline}</h3>
          <p className="f9-next-action-explanation">{recommendedAction.explanation}</p>
          {incident.verification ? (
            <p className="f9-next-action-safety">
              Cause removed: {incident.verification.cause_removed === null ? "Unknown" : incident.verification.cause_removed ? "Yes" : "No"}
              {" · "}
              Symptom resolved: {incident.verification.symptom_resolved === null ? "Unknown" : incident.verification.symptom_resolved ? "Yes" : "No"}
            </p>
          ) : null}
          {recommendedAction.safetyNote ? (
            <p className="f9-next-action-safety">{recommendedAction.safetyNote}</p>
          ) : null}
        </div>
        <div className="f9-next-action-cta">
          <Button variant="primary" onClick={handleActionClick}>
            {recommendedAction.ctaLabel}
          </Button>
        </div>
      </div>

      <div className="f9-stepper-card">
        <div className="f9-stepper-header">
          <h3 className="f9-stepper-title">Incident Lifecycle Progress</h3>
          <span className="f9-stepper-progress mono tabular-nums">
            {brief.completedStageCount} / {brief.lifecycleSteps.length} stages complete ·{" "}
            {brief.lifecycleSource === "backend_pipeline"
              ? "source: backend run pipeline"
              : "source: incident record"}
          </span>
        </div>

        <ol className="f9-lifecycle-stepper" aria-label="Incident lifecycle stages">
          {brief.lifecycleSteps.map((step) => {
            const Icon = STAGE_ICONS[step.status];
            return (
              <li
                key={step.key}
                className={`f9-stage-item f9-stage--${step.status}`}
                title={step.detail}
                aria-label={`${step.label}: ${step.statusText}. ${step.detail}`}
              >
                <div className="f9-stage-top">
                  <Icon className="f9-stage-glyph" aria-hidden="true" size={14} />
                  <span className="f9-stage-label">{step.label}</span>
                </div>
                <span className={`f9-stage-status-pill f9-pill--${step.status}`}>
                  {step.statusText}
                </span>
              </li>
            );
          })}
        </ol>
      </div>

    </section>
  );
}
