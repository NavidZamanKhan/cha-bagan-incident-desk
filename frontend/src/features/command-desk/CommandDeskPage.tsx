import { useEffect, useMemo, useRef, useState } from "react";
import { useIncidentDesk } from "@/hooks/useDeskData.ts";
import type { IncidentDeskPageProps } from "@/state/f3Contracts.ts";
import { buildIncidentTriageBrief } from "@/state/triageViewModel.ts";
import { Button } from "@/components/shadcn/button";

// Existing, tested control panels. They hold the safety rules, so we open them in dialogs.
import { AutonomyControls } from "@/components/AutonomyControls.tsx";
import { RecoveryPlanPanel } from "@/components/RecoveryPlanPanel.tsx";
import { TrajectoryPanel } from "@/components/TrajectoryPanel.tsx";
import { VerificationClosurePanel } from "@/components/VerificationClosurePanel.tsx";

import { heroSentence, storySteps } from "./lib/story.ts";
import { useIncidentWithSli, usePipeline } from "./hooks/useIncidentExtras.ts";
import { IncidentToolbar } from "./components/top/IncidentToolbar.tsx";
import { IncidentHero } from "./components/top/IncidentHero.tsx";
import { StoryProgress } from "./components/top/StoryProgress.tsx";
import { BrokenSection } from "./components/sections/BrokenSection.tsx";
import { CauseSection } from "./components/sections/CauseSection.tsx";
import { SafetySection } from "./components/sections/SafetySection.tsx";
import { VerifySection } from "./components/sections/VerifySection.tsx";
import { LearnSection } from "./components/sections/LearnSection.tsx";
import { BriefRecommendationsSection } from "./components/sections/BriefRecommendationsSection.tsx";
import { AnalyticsTopologySection } from "./components/sections/AnalyticsTopologySection.tsx";
import { EvidenceDialog } from "./components/sections/EvidenceDialog.tsx";
import { AiTrail } from "./components/rail/AiTrail.tsx";
import { AutonomyCard } from "./components/rail/AutonomyCard.tsx";
import { RecentActivity } from "./components/rail/RecentActivity.tsx";
import { ControlsDialog } from "./components/shared/ControlsDialog.tsx";
import { StateMessage } from "./components/shared/StateMessage.tsx";

type CommandDeskPageProps = IncidentDeskPageProps & {
  onNavigateSection?: (section: "review" | "platform") => void;
  focusIncidentId?: string | null;
};

type OpenControls = "approvals" | "verify" | "ai" | "autonomy" | null;

export function CommandDeskPage({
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
}: CommandDeskPageProps) {
  const { state, refreshNow } = useIncidentDesk(client, mode, selectedIncidentId, onSelectIncident);
  // Live views keep the SLI in history; this attaches it so every section sees the real numbers.
  const incident = useIncidentWithSli(client, state.activeIncident);

  const [controls, setControls] = useState<OpenControls>(null);
  const [evidenceRef, setEvidenceRef] = useState<string | null>(null);

  const headingRef = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (focusIncidentId && focusIncidentId === incident?.incident_id) headingRef.current?.focus();
  }, [focusIncidentId, incident?.incident_id]);

  const pipeline = usePipeline(client, mode, incident?.run_id ?? null);
  const brief = useMemo(
    () => (incident ? buildIncidentTriageBrief(incident, killSwitch, platformHealth, pipeline) : null),
    [incident, killSwitch, platformHealth, pipeline],
  );

  const afterChange = () => {
    onControlStateChanged?.();
    void refreshNow();
  };
  const openEvidence = (ref: string) => {
    setControls(null);
    setEvidenceRef(ref);
  };

  // Nothing at all from the backend: send the user to run a scenario.
  if (!state.loadingList && !state.listError && state.incidents.length === 0) {
    return (
      <StateMessage
        kind="empty"
        title="No incidents yet"
        description="Run a scenario to replay recorded traffic and create an incident."
        action={<Button className="h-11 px-5" onClick={onNavigateScenarios}>Run a scenario</Button>}
        className="mx-auto mt-16 max-w-md"
      />
    );
  }

  return (
    <div className="mx-auto flex w-full max-w-[1220px] flex-col gap-7">
      <IncidentToolbar
        incidents={state.incidents}
        selectedId={state.selectedIncidentId}
        refreshing={state.loadingList || state.loadingDetail}
        onSelect={(id) => onSelectIncident(id)}
        onRefresh={() => void refreshNow()}
        onRunScenario={onNavigateScenarios}
        onInvestigate={() => setControls("ai")}
      />

      {state.listError ? <StateMessage kind="error" title={state.listError.message} description={state.listError.detail} onRetry={() => void refreshNow()} /> : null}
      {state.detailError ? <StateMessage kind="error" title={state.detailError.message} description={state.detailError.detail} onRetry={() => void refreshNow()} /> : null}
      {!incident && (state.loadingList || state.loadingDetail) ? <StateMessage kind="loading" title="Loading incident…" /> : null}
      {!incident && !state.loadingList && !state.loadingDetail && !state.detailError ? (
        <StateMessage kind="empty" title="No incident selected" description="Choose one from the list above." />
      ) : null}

      {incident && brief ? (
        <>
          <IncidentHero
            ref={headingRef}
            incident={incident}
            sentence={heroSentence(incident, brief.problemSummary)}
            subtext={brief.customerImpactSummary}
          />
          <StoryProgress steps={storySteps(brief.lifecycleSteps)} />

          <div className="flex flex-wrap items-start gap-7">
            <div className="flex min-w-0 flex-[999_1_560px] flex-col gap-5">
              <BrokenSection incident={incident} />
              <CauseSection incident={incident} onOpenEvidence={setEvidenceRef} />
              <SafetySection incident={incident} onOpenApprovals={() => setControls("approvals")} />
              <BriefRecommendationsSection
                client={client}
                incidentId={incident.incident_id}
                version={incident.version}
                onOpenEvidence={setEvidenceRef}
              />
              <AnalyticsTopologySection
                client={client}
                incidentId={incident.incident_id}
                version={incident.version}
                onOpenEvidence={setEvidenceRef}
              />
              <VerifySection incident={incident} onOpenVerification={() => setControls("verify")} />
              <LearnSection onOpenReview={onNavigateSection ? () => onNavigateSection("review") : undefined} />
            </div>

            <aside aria-label="AI activity and controls" className="flex min-w-0 flex-[1_1_300px] flex-col gap-5 lg:max-w-[360px]">
              <AiTrail client={client} incidentId={incident.incident_id} version={incident.version} onOpenTrajectory={() => setControls("ai")} />
              <AutonomyCard killSwitch={killSwitch} onManage={() => setControls("autonomy")} />
              <RecentActivity
                client={client}
                incidentId={incident.incident_id}
                version={incident.version}
                onOpenHistory={onNavigateSection ? () => onNavigateSection("review") : undefined}
              />
            </aside>
          </div>

          {/* Controls: the existing panels, unchanged, so every safety rule still applies. */}
          <ControlsDialog
            open={controls === "approvals"}
            onOpenChange={(o) => setControls(o ? "approvals" : null)}
            title="Review and approve the plan"
            description="Approve, edit or reject the exact plan version. The backend re-checks every safety rule before anything runs."
          >
            <RecoveryPlanPanel
              client={client}
              mode={mode}
              incident={incident}
              killSwitch={killSwitch}
              platformHealth={platformHealth}
              snapshotUnavailable={Boolean(state.detailError)}
              onInspectEvidenceRef={openEvidence}
              onStateChanged={afterChange}
            />
          </ControlsDialog>

          <ControlsDialog
            open={controls === "verify"}
            onOpenChange={(o) => setControls(o ? "verify" : null)}
            title="Verify recovery and close"
            description="Both checks must pass before the incident can be closed."
          >
            <VerificationClosurePanel
              client={client}
              mode={mode}
              incident={incident}
              platformHealth={platformHealth}
              snapshotUnavailable={state.loadingDetail || Boolean(state.detailError)}
              onRefresh={() => void refreshNow()}
              onStateChanged={afterChange}
            />
          </ControlsDialog>

          <ControlsDialog
            open={controls === "ai"}
            onOpenChange={(o) => setControls(o ? "ai" : null)}
            title="AI investigation"
            description="Run a bounded investigation and replay every step the AI took."
          >
            <TrajectoryPanel
              client={client}
              mode={mode}
              incidentId={incident.incident_id}
              onInvestigationComplete={() => void refreshNow()}
              onInspectEvidenceRef={openEvidence}
            />
          </ControlsDialog>

          <ControlsDialog
            open={controls === "autonomy"}
            onOpenChange={(o) => setControls(o ? "autonomy" : null)}
            title="Autonomy and kill switch"
            description="Change how much the AI may do for this incident, or stop it everywhere."
          >
            <AutonomyControls
              client={client}
              mode={mode}
              incident={incident}
              killSwitch={killSwitch}
              platformHealth={platformHealth}
              onStateChanged={afterChange}
            />
          </ControlsDialog>

          <EvidenceDialog client={client} evidenceRef={evidenceRef} onClose={() => setEvidenceRef(null)} />
        </>
      ) : null}
    </div>
  );
}
